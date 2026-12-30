"""Bridge MCP stdio per i soli strumenti di lettura autorizzati per questa richiesta."""

import json
import sys
import subprocess
from pathlib import Path

from llm import TOOL_DOCS


def handle(message, directory, allowed):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pinakes", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": name, "description": TOOL_DOCS[name],
                           "inputSchema": {"type": "object", "properties": {"argomento": {"type": "string"}},
                                           "required": ["argomento"]}} for name in allowed]}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        arg = arguments.get("argomento") if isinstance(arguments, dict) else None
        if name not in allowed or not isinstance(arg, str):
            return {"isError": True, "content": [{"type": "text", "text": "strumento o argomento non permesso"}]}
        try:
            result = subprocess.run([sys.executable, str(directory / (name + ".py")), arg[:500]],
                                    capture_output=True, text=True, errors="replace", timeout=120)
            if result.returncode == 0:
                return {"content": [{"type": "text", "text": result.stdout[-20000:]}]}
        except (OSError, subprocess.TimeoutExpired):
            pass
        return {"isError": True, "content": [{"type": "text", "text": "strumento non disponibile"}]}
    raise NotImplementedError


def main():
    directory = Path(sys.argv[1])
    allowed = tuple(name for name in TOOL_DOCS if name in sys.argv[2:])
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        response = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            response["result"] = handle(request, directory, allowed)
        except NotImplementedError:
            response["error"] = {"code": -32601, "message": "Method not found"}
        except (AttributeError, TypeError):
            response["error"] = {"code": -32602, "message": "Invalid params"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
