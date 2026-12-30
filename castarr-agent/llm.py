"""Provider LLM per gli agenti di Pinakes (issue #31).

Ogni agente può usare un provider e un modello diversi; Pinakes manda nella richiesta
{"provider": {"nome", "modello", "tipo": "abbonamento|chiave", "chiave"}}. Senza, vale quello del servizio
(Anthropic con AGENT_MODEL e il login del CLI). Le chiavi arrivano per richiesta e non si scrivono mai su
disco né nei log.

- anthropic: il CLI «claude -p» (modalità agente con gli strumenti in sola lettura, come prima). Con una chiave
  API la si passa al CLI per quella sola chiamata; con «abbonamento» usa il login già fatto nel container.
- openai con abbonamento: Codex CLI con login ChatGPT nel worker; strumenti in sola lettura via MCP.
- openai con chiave, deepseek, qwen: API compatibili con OpenAI (chat/completions) con «function calling»: gli stessi
  strumenti in sola lettura (gli script in /app/tools) diventano funzioni che il modello può chiamare, con un
  numero massimo di giri. Le immagini (riconoscere un fumetto) vanno solo ai modelli che le leggono.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
}
DEFAULT_MODELS = {"anthropic": "claude-haiku-5-5", "openai": "gpt-5.4-mini", "deepseek": "deepseek-flash", "qwen": "qwen-plus"}
NO_IMAGES = {"deepseek"}
MAX_TURNS = 16
TOOL_DOCS = {
    "pagina": "Legge una pagina web pubblica e ne restituisce il testo. Argomento: l'URL.",
    "cerca_web": "Ricerca web generica: titolo | url dei risultati. Argomento: la query.",
}


class LLMError(RuntimeError):
    pass


def _tool_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
    return ""


# ------------------------------------------------------------------ Anthropic: il CLI «claude»

def _claude(prov, prompt, tools_dir, tools, web, read, timeout, cwd, skill=False):
    allowed = [f"Bash(python3 {tools_dir}/{x}.py:*)" for x in tools] + (["Skill"] if skill else [])
    if web:
        allowed += ["WebSearch", "WebFetch"]
    if read:
        allowed.append("Read(./**)")
    denied = ["Edit", "Write", "NotebookEdit"] + ([] if web else ["WebFetch", "WebSearch"]) + ([] if tools else ["Bash"]) + ([] if read else ["Read"])
    model = prov.get("modello") or os.environ.get("AGENT_MODEL", DEFAULT_MODELS["anthropic"])
    cmd = ["claude", "-p", prompt, "--model", model, "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--allowedTools", *allowed, "--disallowedTools", *denied]
    env = dict(os.environ)
    if prov.get("tipo") == "chiave" and prov.get("chiave"):
        env["ANTHROPIC_API_KEY"] = prov["chiave"]              # solo per questa chiamata
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    outs, final = [], None
    for line in p.stdout.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("type") == "user":
            for c in (m.get("message", {}).get("content") or []):
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    outs.append(_tool_text(c.get("content")))
        elif m.get("type") == "result":
            final = m
    if not final:
        raise LLMError("nessuna risposta dal modello: " + p.stderr[-300:])
    if final.get("is_error"):
        raise LLMError(str(final.get("result") or "errore del modello")[:300])
    return outs, final.get("result") or "", {"modello": model, "turni": final.get("num_turns"),
                                             "costo_usd_nozionale": final.get("total_cost_usd")}


# ------------------------------------------------------------------ OpenAI e compatibili

def _codex(prov, prompt, tools_dir, tools, web, read, timeout, cwd, skill=False):
    home = os.environ.get("AGENT_CODEX_HOME")
    if not home or not Path(home).is_absolute() or not Path(home).is_dir():
        raise LLMError("Codex non abilitato: configura AGENT_CODEX_HOME sul servizio agente")
    model = prov.get("modello") or DEFAULT_MODELS["openai"]
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": cwd, "CODEX_HOME": home}
    cmd = ["codex", "-a", "never", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
           "--skip-git-repo-check", "--sandbox", "read-only", "--disable", "shell_tool",
           "--disable", "unified_exec", "--disable", "plugins", "--disable", "apps",
           "--no-subagents", "--web-search", "disabled",
           "-c", "forced_login_method=chatgpt", "-c", 'cli_auth_credentials_store="file"',
           "--json", "--model=" + model]
    names = [name for name in TOOL_DOCS if name in tools or web]
    if names:
        args = [str(Path(__file__).with_name("codex_tools.py").resolve()), os.path.abspath(tools_dir), *names]
        # Stringhe e array JSON sono anche TOML valido dentro la tabella inline.
        cmd.append("-c")
        cmd.append("mcp_servers.pinakes={command=" + json.dumps(sys.executable, ensure_ascii=False)
                   + ",args=" + json.dumps(args, ensure_ascii=False) + ",required=true,tool_timeout_sec=125}")
    for image in read:
        cmd.extend(["--image", os.path.join(cwd, image)])
    try:
        p = subprocess.run([*cmd, "-"], input=prompt, cwd=cwd, env=env, text=True,
                           encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise LLMError("Codex CLI non installato nel servizio agente") from None
    except subprocess.TimeoutExpired:
        # Non propagare la riga di comando o l'eventuale output parziale.
        raise subprocess.TimeoutExpired("codex", timeout) from None
    final, usage, failed = "", None, False
    for line in p.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message":
                final = item.get("text") or ""
        elif kind == "turn.completed":
            usage = event.get("usage")
        elif kind == "turn.failed":
            failed = True
    if p.returncode or failed or not final:
        diagnostic = (p.stdout + p.stderr).lower()
        if any(s in diagnostic for s in ("401 unauthorized", "not logged in", "missing bearer",
                                         "missing api key", "authentication required", "codex login")):
            raise LLMError("login ChatGPT di Codex assente o scaduto")
        if any(s in diagnostic for s in ("429 too many requests", "usage limit", "insufficient_quota")):
            raise LLMError("limite d'uso Codex raggiunto (quota)")
        raise LLMError("Codex non ha restituito una risposta valida")
    print(json.dumps({"evento": "codex_risposta", "provider": "openai", "esito": "ok"}), flush=True)
    return [], final, {"modello": model, "uso": usage}


def _http(url, body, key, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get("error") or {}
        except ValueError:
            err = {}
        raise LLMError(f"HTTP {e.code}: " + str((err.get("code") or err.get("type") or "") + " " + (err.get("message") or ""))[:300]) from e
    except OSError as e:
        raise LLMError(f"provider non raggiungibile: {e}") from e


def _compat(prov, prompt, tools_dir, tools, web, read, timeout, cwd, skill=False):
    name = prov.get("nome")
    key = prov.get("chiave") or ""
    if not key:
        raise LLMError(f"manca la chiave API di {name}")
    model = prov.get("modello") or DEFAULT_MODELS[name]
    url = BASE_URLS[name] + "/chat/completions"
    names = list(tools) + ([x for x in ("cerca_web", "pagina") if x not in tools] if web else [])
    funcs = [{"type": "function", "function": {"name": x, "description": TOOL_DOCS.get(x, x),
                                               "parameters": {"type": "object", "properties": {"argomento": {"type": "string"}},
                                                              "required": ["argomento"]}}} for x in names]
    content = [{"type": "text", "text": prompt}]
    for f in read or []:
        if name in NO_IMAGES:
            break
        data = base64.b64encode(open(os.path.join(cwd, f), "rb").read()).decode()
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}})
    msgs = [{"role": "user", "content": content if len(content) > 1 else prompt}]
    outs, turns = [], 0
    while True:
        turns += 1
        body = {"model": model, "messages": msgs}
        if funcs and turns < MAX_TURNS:
            body["tools"] = funcs
        r = _http(url, body, key, timeout)
        msg = (r.get("choices") or [{}])[0].get("message") or {}
        calls = msg.get("tool_calls") or []
        if not calls:
            return outs, msg.get("content") or "", {"modello": model, "turni": turns, "uso": r.get("usage")}
        msgs.append({"role": "assistant", "content": msg.get("content"), "tool_calls": calls})
        for c in calls:
            fn = (c.get("function") or {}).get("name")
            try:
                arg = json.loads((c.get("function") or {}).get("arguments") or "{}").get("argomento", "")
            except ValueError:
                arg = ""
            if fn not in names:
                out = "strumento non permesso"
            else:
                try:
                    p = subprocess.run(["python3", f"{tools_dir}/{fn}.py", str(arg)[:500]], capture_output=True,
                                       text=True, timeout=120, cwd=cwd)
                    out = (p.stdout or p.stderr)[-20000:]
                except subprocess.TimeoutExpired:
                    out = "timeout dello strumento"
            outs.append(out)
            msgs.append({"role": "tool", "tool_call_id": c.get("id"), "content": out})


def skill_body(path: str) -> str:
    """Il testo di una skill senza l'intestazione (name/description)."""
    text = open(os.path.join(path, "SKILL.md"), encoding="utf-8").read()
    if text.startswith("---"):
        end = text.find("\n---", 3)
        text = text[end + 4:] if end > 0 else text
    return text.strip()


def run(prov: dict | None, prompt: str, tools_dir: str, tools=(), web=False, images=None, timeout=240, skill: str | None = None):
    """Esegue un agente: (uscite degli strumenti, testo finale, meta). images: [bytes jpeg] da leggere.
    skill: cartella di una skill (SKILL.md). Con Claude è una skill vera, caricata solo quando serve (il prompt resta
    corto); con gli altri provider il suo testo va in testa al prompt (issue #36)."""
    prov = dict(prov or {})
    prov.setdefault("nome", "anthropic")
    if prov["nome"] not in ("anthropic", *BASE_URLS):
        raise LLMError(f"provider sconosciuto: {prov['nome']}")
    with tempfile.TemporaryDirectory() as d:
        files = []
        for i, data in enumerate(images or []):
            name = f"pagina{i + 1}.jpg"
            with open(os.path.join(d, name), "wb") as f:
                f.write(data)
            files.append(name)
        if skill and prov["nome"] == "anthropic":
            import shutil
            shutil.copytree(skill, os.path.join(d, ".claude", "skills", os.path.basename(skill.rstrip("/"))))
        elif skill:
            prompt = skill_body(skill) + "\n\n---\n\n" + prompt
        if prov["nome"] == "anthropic":
            fn = _claude
        elif prov["nome"] == "openai" and prov.get("tipo") == "abbonamento":
            fn = _codex
        else:
            fn = _compat
        return fn(prov, prompt, tools_dir, list(tools), web, files, timeout, d, skill=bool(skill))


def check(prov: dict) -> dict:
    """Prova una credenziale con una chiamata minima (pochi token): {"stato", "messaggio"}.
    stato: valida | non_valida | esaurita | non_raggiungibile | errore."""
    try:
        _, text, meta = run(prov, "Rispondi solo: ok", os.environ.get("AGENT_TOOLS", "/app/tools"), timeout=60)
        return {"stato": "valida", "messaggio": f"risponde ({meta.get('modello')})"}
    except (LLMError, subprocess.TimeoutExpired, OSError) as e:
        m = str(e).lower()
        if any(x in m for x in ("401", "invalid_api_key", "invalid x-api-key", "authentication", "unauthorized", "not logged in", "login")):
            return {"stato": "non_valida", "messaggio": "credenziale non valida o scaduta: " + str(e)[:200]}
        if any(x in m for x in ("insufficient_quota", "quota", "credit", "billing", "429", "rate", "usage limit", "limit reached")):
            return {"stato": "esaurita", "messaggio": "credito o limite d'uso esaurito: " + str(e)[:200]}
        if "non raggiungibile" in m:
            return {"stato": "non_raggiungibile", "messaggio": str(e)[:200]}
        return {"stato": "errore", "messaggio": str(e)[:300]}
