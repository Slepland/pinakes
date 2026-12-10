"""Gmail facoltativo (issue #27): invio delle email (oggi: al Kindle) con l'account Google di chi lo attiva.

- Il file JSON del client OAuth del progetto Google (quello già usato in casa) si carica dalle impostazioni
  e si salva accanto al database, fuori dal repository, leggibile solo da Pinakes. Non va nei log né nelle
  risposte del pannello: si dice solo se c'è e che tipo di client è.
- Ogni persona che usa Gmail autorizza il proprio account con il consenso di Google; Pinakes tiene il
  «refresh token» di ciascun account e chiede l'accesso solo per mandare email (gmail.send).
- Ritorno dal consenso: con un client «web» Google torna al pannello (l'indirizzo va registrato nel
  progetto); con un client «desktop» (installed) torna a http://127.0.0.1, che dal telefono non si apre:
  si copia l'indirizzo della pagina e lo si incolla nel pannello.
- Senza il file, o senza account collegati, Pinakes funziona come prima (SMTP per il Kindle).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send?uploadType=media"
SCOPES = "openid email https://www.googleapis.com/auth/gmail.send"
# #81: solo i calendari creati da Pinakes (il calendario «Pinakes»), non gli altri calendari dell'account
CAL_SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
LOOPBACK = "http://127.0.0.1"
KV = "gmail"
PENDING_SECONDS = 15 * 60


class GmailError(RuntimeError):
    pass


def _http(method: str, url: str, data: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except OSError as e:
        raise GmailError(f"Google non risponde: {e}") from e


HTTP = _http          # sostituibile nei test


# ------------------------------------------------------------------ il file del client OAuth

def client_path(settings) -> Path:
    return Path(settings.database).resolve().parent / "google_client.json"


def load_client(settings) -> dict | None:
    p = client_path(settings)
    if not p.is_file():
        return None
    try:
        return parse_client(p.read_text(encoding="utf-8"))
    except GmailError:
        return None


def parse_client(text: str) -> dict:
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise GmailError("il file non è un JSON valido") from e
    kind = "web" if "web" in raw else "installed" if "installed" in raw else None
    c = raw.get(kind) if kind else None
    if not isinstance(c, dict) or not c.get("client_id") or not c.get("client_secret"):
        raise GmailError("non sembra il JSON di un client OAuth di Google (manca client_id o client_secret): "
                         "in Google Cloud → API e servizi → Credenziali, il file JSON del client OAuth (dal pulsante accanto al client)")
    return {"tipo": kind, "client_id": c["client_id"], "client_secret": c["client_secret"],
            "redirect_uris": list(c.get("redirect_uris") or [])}


def save_client(settings, text: str) -> dict:
    c = parse_client(text)
    p = client_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, p)
    return {"tipo": c["tipo"]}


def delete_client(settings) -> None:
    client_path(settings).unlink(missing_ok=True)


# ------------------------------------------------------------------ account (refresh token per persona)

def _state(db) -> dict:
    d = db.get_json(KV) or {}
    d.setdefault("account", [])
    d.setdefault("attesa", {})
    return d


def status(db, settings) -> dict:
    c = load_client(settings)
    present = client_path(settings).is_file()
    return {"client": bool(c), "tipo": c["tipo"] if c else None,
            "errore": "il file salvato non è valido: caricane uno nuovo" if present and not c else None,
            "account": [{"email": a["email"], "dal": a.get("dal"), "calendario": CAL_SCOPE in (a.get("scope") or "")}
                        for a in _state(db)["account"]]}


def start(db, settings, back: str | None, calendario: bool = False) -> dict:
    """L'indirizzo del consenso di Google. back = indirizzo del pannello (per i client «web»). calendario: chiede anche
    il permesso per il calendario «Pinakes» (#81)."""
    c = load_client(settings)
    if not c:
        raise GmailError("prima carica il file JSON del client OAuth del progetto Google")
    if c["tipo"] == "web":
        if not back:
            raise GmailError("manca l'indirizzo del pannello")
        redirect, paste = back, False
    else:
        redirect, paste = LOOPBACK, True
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    st = secrets.token_urlsafe(16)
    d = _state(db)
    now = time.time()
    d["attesa"] = {k: v for k, v in d["attesa"].items() if now - v["t"] < PENDING_SECONDS}
    d["attesa"][st] = {"verifier": verifier, "redirect": redirect, "t": now}
    db.set_json(KV, d)
    q = {"client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
         "scope": SCOPES + (" " + CAL_SCOPE if calendario else ""), "include_granted_scopes": "true",
         "access_type": "offline", "prompt": "consent", "state": st,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return {"indirizzo": AUTH_URL + "?" + urllib.parse.urlencode(q), "incolla": paste, "ritorno": redirect}


def _email_from_id_token(tok: str | None) -> str | None:
    try:
        payload = tok.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email")
    except (AttributeError, IndexError, ValueError):
        return None


def finish(db, settings, code: str | None = None, state: str | None = None, url: str | None = None) -> dict:
    """Dopo il consenso: il codice (o l'indirizzo incollato che lo contiene) diventa un account collegato."""
    if url:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url.strip()).query)
        if q.get("error"):
            raise GmailError(f"Google ha risposto: {q['error'][0]}")
        code, state = (q.get("code") or [None])[0], (q.get("state") or [None])[0]
    if not code or not state:
        raise GmailError("nell'indirizzo non c'è il codice di Google: copia tutto l'indirizzo della pagina")
    d = _state(db)
    pend = d["attesa"].pop(state, None)
    if not pend or time.time() - pend["t"] > PENDING_SECONDS:
        db.set_json(KV, d)
        raise GmailError("autorizzazione scaduta o già usata: ricomincia da «Collega un account»")
    c = load_client(settings)
    if not c:
        raise GmailError("manca il file del client OAuth")
    status_code, body = HTTP("POST", TOKEN_URL, urllib.parse.urlencode({
        "code": code, "client_id": c["client_id"], "client_secret": c["client_secret"],
        "redirect_uri": pend["redirect"], "grant_type": "authorization_code", "code_verifier": pend["verifier"]}).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"})
    tok = _json(body)
    if status_code != 200 or not tok.get("refresh_token"):
        raise GmailError("Google non ha dato l'accesso: " + str(tok.get("error_description") or tok.get("error") or status_code))
    email = _email_from_id_token(tok.get("id_token")) or "account Google"
    from castarr.db import now_iso
    d["account"] = [a for a in d["account"] if a["email"] != email] + [
        {"email": email, "refresh": tok["refresh_token"], "dal": now_iso(), "scope": tok.get("scope") or SCOPES}]
    db.set_json(KV, d)
    return {"email": email}


def disconnect(db, email: str) -> dict:
    d = _state(db)
    before = len(d["account"])
    d["account"] = [a for a in d["account"] if a["email"] != email]
    if len(d["account"]) == before:
        raise GmailError("account non collegato")
    db.set_json(KV, d)
    return {"scollegato": email}


def accounts(db) -> list[str]:
    return [a["email"] for a in _state(db)["account"]]


def _json(body: bytes) -> dict:
    try:
        v = json.loads(body or b"{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


# ------------------------------------------------------------------ invio

def access_token(db, settings, email: str) -> str:
    """Un token di accesso fresco per l'account collegato (dal suo refresh token)."""
    acc = next((a for a in _state(db)["account"] if a["email"] == email), None)
    if not acc:
        raise GmailError(f"l'account {email} non è collegato a Pinakes (Impostazioni → Kindle → Gmail)")
    c = load_client(settings)
    if not c:
        raise GmailError("manca il file del client OAuth del progetto Google")
    st, body = HTTP("POST", TOKEN_URL, urllib.parse.urlencode({
        "client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": acc["refresh"],
        "grant_type": "refresh_token"}).encode(), {"Content-Type": "application/x-www-form-urlencoded"})
    tok = _json(body)
    if st != 200 or not tok.get("access_token"):
        err = tok.get("error")
        if err == "invalid_grant":
            raise GmailError(f"l'autorizzazione di {email} non vale più: ricollegalo in Impostazioni")
        raise GmailError("Google non ha dato l'accesso: " + str(tok.get("error_description") or err or st))
    return tok["access_token"]


def has_calendar(db, email: str) -> bool:
    acc = next((a for a in _state(db)["account"] if a["email"] == email), None)
    return bool(acc and CAL_SCOPE in (acc.get("scope") or ""))


def send(db, settings, email: str, raw: bytes) -> None:
    """Manda un messaggio già composto (RFC 822) con l'account Gmail indicato."""
    token = access_token(db, settings, email)
    st, body = HTTP("POST", SEND_URL, raw, {"Authorization": "Bearer " + token, "Content-Type": "message/rfc822"})
    if st not in (200, 201):
        err = _json(body).get("error") or {}
        raise GmailError("invio con Gmail non riuscito: " + str(err.get("message") if isinstance(err, dict) else err or st))
