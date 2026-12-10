"""Grafana Cloud (#85): con un token, Pinakes manda i suoi log allo stack Grafana Cloud (Loki, via OTLP).

Il token si mette nel docker-compose (variabile PINAKES_GRAFANA_TOKEN) o, dopo, in Configurazione → Grafana Cloud
(vince quello della configurazione). Valgono le forme che dà Grafana Cloud nel riquadro «OpenTelemetry»
(Connections → Add new connection → OpenTelemetry (OTLP)):

    123456:glc_eyJvIjoi...                      istanza e token
    Authorization=Basic MTIzNDU2OmdsY19leUp...  la riga OTEL_EXPORTER_OTLP_HEADERS (anche solo la parte dopo «Basic»)

L'indirizzo (https://otlp-gateway-<regione>.grafana.net/otlp) si ricava dalla regione scritta nel token; se serve un
altro indirizzo, si aggiunge dopo uno spazio: «123456:glc_... https://otlp-gateway-prod-eu-west-2.grafana.net/otlp».

Si manda tutto quello che Pinakes scrive sul suo output (lo stesso di «docker logs»): le righe vanno in coda e un
thread le spedisce a blocchi ogni pochi secondi. Il token non compare mai: né nei log (se una riga lo contenesse
verrebbe coperta), né nella pagina (la configurazione lo maschera), né negli errori (lo stato dice solo cosa è andato
storto). Se Grafana non risponde, le righe aspettano in coda (al massimo MAX_CODA, poi si perdono le più vecchie):
Pinakes non si ferma mai per questo.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque

ENV = "PINAKES_GRAFANA_TOKEN"
OGNI = 5.0              # secondi fra un invio e l'altro
BLOCCO = 500            # righe al massimo per invio
MAX_CODA = 20000

_lock = threading.Lock()
_state: dict = {"cred": None, "origine": None, "inviate": 0, "ultimo_invio": None, "errore": None, "perse": 0}
_queue: deque = deque(maxlen=MAX_CODA)
_thread: threading.Thread | None = None
_wake = threading.Event()
_installed = False


class GrafanaError(ValueError):
    pass


def _b64(s: str) -> str:
    s = s.strip()
    return base64.b64decode(s + "=" * (-len(s) % 4), altchars=b"-_" if ("-" in s or "_" in s) else None).decode()


def _region(token: str) -> str | None:
    """La regione dello stack, scritta dentro il token glc_ (JSON in base64: {"o":..,"n":..,"k":..,"m":{"r":..}})."""
    if not token.startswith("glc_"):
        return None
    try:
        return (json.loads(_b64(token[4:])).get("m") or {}).get("r") or None
    except (ValueError, binascii.Error, UnicodeDecodeError, AttributeError):
        return None


def parse(raw: str | None) -> dict | None:
    """Dal testo incollato: {istanza, token, endpoint}. None se vuoto; GrafanaError se non si capisce."""
    raw = (raw or "").strip()
    if not raw:
        return None
    endpoint = None
    parts = raw.split()
    urls = [p for p in parts if p.startswith(("http://", "https://"))]
    if urls:
        endpoint = urls[0].rstrip("/")
        parts = [p for p in parts if p not in urls]
    text = " ".join(parts)
    text = re.sub(r"^(OTEL_EXPORTER_OTLP_HEADERS=)?[\"']?(Authorization=)?(Basic\s*)?", "", text, flags=re.IGNORECASE)
    text = text.strip().strip("\"'").replace("%20", "")
    if ":" not in text:                    # la forma in base64 della riga «Authorization=Basic ...»
        try:
            text = _b64(text)
        except (ValueError, binascii.Error, UnicodeDecodeError) as e:
            raise GrafanaError("non riconosco il token: incolla «istanza:token» o la riga «Authorization=Basic ...»") from e
    istanza, _, token = text.partition(":")
    istanza, token = istanza.strip(), token.strip()
    if not istanza.isdigit() or not token:
        raise GrafanaError("non riconosco il token: serve il numero dell'istanza e il token (es. 123456:glc_...)")
    if endpoint is None:
        region = _region(token)
        if not region:
            raise GrafanaError("dal token non si ricava la regione: aggiungi l'indirizzo OTLP dopo uno spazio "
                               "(es. https://otlp-gateway-prod-eu-west-2.grafana.net/otlp)")
        endpoint = f"https://otlp-gateway-{region}.grafana.net/otlp"
    return {"istanza": istanza, "token": token, "endpoint": endpoint}


def credential(settings) -> tuple[str | None, str | None]:
    """(testo del token, origine): la configurazione vince sul docker-compose."""
    mine = (getattr(settings, "grafana_cloud", None) or "").strip()
    if mine:
        return mine, "configurazione"
    env = (os.environ.get(ENV) or "").strip()
    return (env, "docker") if env else (None, None)


def status() -> dict:
    """Per la pagina: attivo, da dove viene il token, l'indirizzo, quante righe, l'ultimo errore. Mai il token."""
    with _lock:
        c = _state["cred"]
        return {"attivo": c is not None, "origine": _state["origine"], "istanza": c["istanza"] if c else None,
                "endpoint": c["endpoint"] if c else None, "inviate": _state["inviate"], "in_coda": len(_queue),
                "perse": _state["perse"], "ultimo_invio": _state["ultimo_invio"], "errore": _state["errore"]}


def configure(settings) -> dict:
    """Accende, cambia o spegne l'invio secondo le impostazioni (si chiama a ogni cambio di impostazioni)."""
    raw, origine = credential(settings)
    try:
        cred = parse(raw)
        err = None
    except GrafanaError as e:
        cred, err = None, str(e)
    with _lock:
        changed = cred != _state["cred"]
        _state.update(cred=cred, origine=origine if cred else None)
        if err:
            _state["errore"] = err
        elif changed:
            _state["errore"] = None
    if cred is not None:
        _start()
        if changed:
            _sys_print(f"Pinakes: log verso Grafana Cloud attivi (istanza {cred['istanza']}, token da {origine})")
    return status()


# ------------------------------------------------------------------ cattura dell'output

def _sys_print(msg: str) -> None:
    print(msg, flush=True)


class _Tee:
    """Scrive dove scriveva prima e mette le righe complete in coda per Grafana."""

    def __init__(self, inner, livello: str):
        self._inner, self._livello, self._buf = inner, livello, ""

    def write(self, s):
        n = self._inner.write(s)
        if _state["cred"] is not None and s:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    _enqueue(line, self._livello)
        return n

    def flush(self):
        return self._inner.flush()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _enqueue(line: str, livello: str) -> None:
    if len(_queue) == _queue.maxlen:
        _state["perse"] += 1
    _queue.append((time.time_ns(), line, livello))


def _install() -> None:
    global _installed
    if _installed:
        return
    sys.stdout = _Tee(sys.stdout, "INFO")
    sys.stderr = _Tee(sys.stderr, "ERROR")
    _installed = True


def _start() -> None:
    global _thread
    _install()
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_loop, daemon=True, name="pinakes-grafana")
        _thread.start()


def _loop() -> None:
    while True:
        _wake.wait(OGNI)
        _wake.clear()
        if _state["cred"] is None:
            continue
        while _queue and _state["cred"] is not None:
            batch = [_queue.popleft() for _ in range(min(BLOCCO, len(_queue)))]
            if not send(batch):
                for x in reversed(batch):                    # si riprova al giro dopo
                    _queue.appendleft(x)
                break


def payload(batch: list, versione: str | None = None) -> dict:
    """Il corpo OTLP/JSON dei log: service.name «pinakes»."""
    attrs = [{"key": "service.name", "value": {"stringValue": "pinakes"}}]
    if versione:
        attrs.append({"key": "service.version", "value": {"stringValue": versione}})
    return {"resourceLogs": [{"resource": {"attributes": attrs}, "scopeLogs": [{"scope": {"name": "pinakes"}, "logRecords": [
        {"timeUnixNano": str(ts), "severityText": lv, "body": {"stringValue": line}} for ts, line, lv in batch]}]}]}


def send(batch: list, opener=urllib.request.urlopen) -> bool:
    """Manda un blocco di righe. Il token non finisce né nelle righe né nell'errore salvato."""
    cred = _state["cred"]
    if cred is None or not batch:
        return True
    secret = cred["token"]
    batch = [(ts, line.replace(secret, "••••"), lv) for ts, line, lv in batch]
    try:
        from castarr import __version__
    except ImportError:  # pragma: no cover
        __version__ = None
    auth = base64.b64encode(f"{cred['istanza']}:{secret}".encode()).decode()
    req = urllib.request.Request(cred["endpoint"] + "/v1/logs", data=json.dumps(payload(batch, __version__)).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "Authorization": "Basic " + auth})
    try:
        with opener(req, timeout=15) as r:
            ok = 200 <= r.status < 300
            err = None if ok else f"risposta {r.status}"
    except urllib.error.HTTPError as e:
        ok, err = False, f"risposta {e.code}" + (" (token o istanza sbagliati?)" if e.code in (401, 403) else "")
    except Exception as e:  # noqa: BLE001 - Grafana spento o irraggiungibile: Pinakes va avanti
        ok, err = False, type(e).__name__ + ": " + str(e).replace(secret, "••••")
    with _lock:
        if ok:
            _state["inviate"] += len(batch)
            _state["ultimo_invio"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _state["errore"] = None
        else:
            _state["errore"] = err
    return ok


def test(settings, raw: str | None = None) -> dict:
    """La prova dal pannello: manda una riga e dice com'è andata (con il token salvato o con quello appena scritto)."""
    try:
        cred = parse(raw) if raw else parse(credential(settings)[0])
    except GrafanaError as e:
        return {"ok": False, "messaggio": str(e)}
    if cred is None:
        return {"ok": False, "messaggio": "nessun token: mettilo qui o nel docker-compose (" + ENV + ")"}
    with _lock:
        before = _state["cred"]
        _state["cred"] = cred
    try:
        ok = send([(time.time_ns(), "Pinakes: prova di invio a Grafana Cloud", "INFO")])
        msg = "riga di prova arrivata: in Grafana, Explore → Loki → service_name = pinakes" if ok else (_state["errore"] or "errore")
    finally:
        with _lock:
            _state["cred"] = before
    return {"ok": ok, "messaggio": msg}
