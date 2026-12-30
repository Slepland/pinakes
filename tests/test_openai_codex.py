import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from castarr import agenti

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "castarr-agent"))
import llm


class DB:
    def __init__(self):
        self.data = {}

    def get_json(self, key):
        return self.data.get(key)

    def set_json(self, key, value):
        self.data[key] = value


SUB = {"nome": "openai", "tipo": "abbonamento", "modello": "gpt-5.4"}


def test_selection_preserves_api_key_without_forwarding_it_to_codex():
    db = DB()
    assert agenti.provider_for_request(db, "openai", None)["tipo"] == "chiave"
    agenti.save_provider(db, "openai", {"chiave": "secret-api-key"})
    mode = agenti.save_provider(db, "openai", {"tipo": "abbonamento"})
    assert mode["stato"] == "non_verificata"
    assert "chiave" not in agenti.provider_for_request(db, "openai", None)
    agenti.save_provider(db, "openai", {"tipo": "chiave"})
    assert agenti.provider_for_request(db, "openai", None)["chiave"] == "secret-api-key"


def test_api_path_unchanged():
    with patch.object(llm, "_http", return_value={"choices": [{"message": {"content": "ok"}}]}) as http:
        assert llm.run({"nome": "openai", "tipo": "chiave", "chiave": "test"}, "prompt", "/unused")[1] == "ok"
        assert http.call_args.args[0] == "https://api.openai.com/v1/chat/completions"
        assert http.call_args.args[2] == "test"


def test_codex_is_disabled_without_dedicated_home(monkeypatch):
    monkeypatch.delenv("AGENT_CODEX_HOME", raising=False)
    with pytest.raises(llm.LLMError, match="AGENT_CODEX_HOME"):
        llm.run(SUB, "prompt", "/unused")


def test_codex_uses_chatgpt_no_api_key_and_ephemeral_sandbox(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "never-forward")
    monkeypatch.setenv("AGENT_API_KEY", "internal-token")
    def cli(cmd, **kwargs):
        assert cmd[0] == "codex"
        assert "forced_login_method=chatgpt" in cmd
        assert {"--ephemeral", "--ignore-user-config", "read-only", "shell_tool", "never"} <= set(cmd)
        assert kwargs["env"]["CODEX_HOME"] == str(tmp_path)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "AGENT_API_KEY" not in kwargs["env"]
        assert kwargs["input"] == "messaggio privato"
        assert "messaggio privato" not in cmd
        assert Path(kwargs["cwd"], "pagina1.jpg").read_bytes() == b"image"
        assert "--image" in cmd
        final = {"type": "item.completed", "item": {"type": "agent_message", "text": "risposta"}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(final), "")
    with patch.object(llm.subprocess, "run", side_effect=cli):
        assert llm.run(SUB, "messaggio privato", "/unused", images=[b"image"])[1] == "risposta"


def test_expired_login_is_sanitized(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_CODEX_HOME", str(tmp_path))
    with patch.object(llm.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "401 unauthorized token=never-echo")):
        result = llm.check(SUB)
    assert result["stato"] == "non_valida"
    assert "never-echo" not in result["messaggio"]


def test_mcp_bridge_only_runs_allowed_read_tools(tmp_path):
    (tmp_path / "pagina.py").write_text("import sys; print(sys.argv[1])")
    bridge = Path(llm.__file__).with_name("codex_tools.py")
    requests = [
        {"method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"method": "tools/list"},
        {"method": "tools/call", "params": {"name": "cerca_web", "arguments": {"argomento": "no"}}},
        {"method": "tools/call", "params": {"name": "pagina", "arguments": {"argomento": "ok"}}},
        {"method": "tools/call", "params": {"name": "../pagina", "arguments": {"argomento": "no"}}},
    ]
    stdin = "\n".join(json.dumps({"jsonrpc": "2.0", "id": i, **r}) for i, r in enumerate(requests))
    out = subprocess.run([sys.executable, str(bridge), str(tmp_path), "pagina", "../pagina"],
                         input=stdin, text=True, capture_output=True, timeout=10, check=True)
    results = [json.loads(line)["result"] for line in out.stdout.splitlines()]
    assert results[0]["protocolVersion"] == "2025-03-26"
    assert [t["name"] for t in results[1]["tools"]] == ["pagina"]
    assert results[2]["isError"] and results[4]["isError"]
    assert results[3]["content"] == [{"type": "text", "text": "ok\n"}]


def test_codex_mcp_config_only_offers_requested_tools(monkeypatch, tmp_path):
    import tomllib
    monkeypatch.setenv("AGENT_CODEX_HOME", str(tmp_path))
    final = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
    with patch.object(llm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(final), "")) as run:
        llm.run(SUB, "prompt", "/unused", tools=["pagina", "../altro"])
    cmd = run.call_args.args[0]
    mcp = tomllib.loads(next(x for x in cmd if x.startswith("mcp_servers.pinakes=")))["mcp_servers"]["pinakes"]
    assert mcp["required"]
    assert mcp["args"][-1:] == ["pagina"]
    assert "disabled" in cmd


def test_codex_quota_does_not_fall_back_to_api(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_CODEX_HOME", str(tmp_path))
    error = subprocess.CompletedProcess([], 1, "", "429 Too Many Requests: private detail")
    with patch.object(llm.subprocess, "run", return_value=error), patch.object(llm, "_http") as http:
        result = llm.check({**SUB, "chiave": "never-fallback"})
    assert result["stato"] == "esaurita"
    assert "private detail" not in result["messaggio"]
    http.assert_not_called()


def test_provider_probe_emits_only_sanitized_event(capsys):
    from types import SimpleNamespace
    from castarr import agente
    provider = {**SUB, "chiave": "secret-api-key"}
    settings = SimpleNamespace(agente={"attivo": True, "url": "http://worker", "chiave": "internal-token"})
    reply = {"stato": "valida", "messaggio": "private provider detail"}
    with patch.object(agente.json, "load", return_value=reply), patch.object(agente.urllib.request, "urlopen"):
        assert agente.prova_provider(settings, provider) == reply
    assert json.loads(capsys.readouterr().out) == {"evento": "codex_prova", "esito": "valida"}
