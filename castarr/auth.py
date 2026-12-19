"""Accesso al pannello.

Di partenza il pannello non ha password: lo apri e lo usi. Dalla scheda Impostazioni
si imposta (o cambia, o toglie) una password; da quel momento il pannello chiede di
entrare e ricorda l'accesso per 30 giorni con un token di sessione. I 30 giorni ripartono
quando torni (al massimo una scrittura al giorno nel database): chi usa Pinakes almeno una
volta al mese non deve rientrare.

La chiave API (header X-Api-Key) resta per i plugin e per gli script, e
funziona sempre, con o senza password. Se non è nel file di configurazione, Pinakes ne
genera una e la salva nel database: si legge nelle Impostazioni del pannello.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from castarr.db import Database

PASSWORD_KEY = "pannello_password"
SESSIONS_KEY = "pannello_sessioni"
API_KEY = "api_key_generata"
SESSION_DAYS = 30
RENEW_AFTER = 86400        # la scadenza si sposta in avanti al più una volta al giorno
_ITER = 200_000


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITER).hex()


def has_password(db: Database) -> bool:
    return bool((db.get_json(PASSWORD_KEY) or {}).get("hash"))


def check_password(db: Database, password: str) -> bool:
    saved = db.get_json(PASSWORD_KEY) or {}
    if not saved.get("hash"):
        return True
    return hmac.compare_digest(_hash(password, saved["salt"]), saved["hash"])


def set_password(db: Database, password: str | None) -> None:
    """Imposta la password (vuota o None = la toglie) e chiude tutte le sessioni."""
    if password:
        salt = secrets.token_hex(16)
        db.set_json(PASSWORD_KEY, {"salt": salt, "hash": _hash(password, salt)})
    else:
        db.set_json(PASSWORD_KEY, {})
    db.set_json(SESSIONS_KEY, {})
    db.commit()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _expiry(v) -> float:
    return float(v["scade"] if isinstance(v, dict) else v)


def new_session(db: Database, now: float | None = None, user: int | None = None) -> str:
    """user: l'id dell'utente (castarr/utenti.py); None = amministratore (vecchia password)."""
    now = now or time.time()
    token = secrets.token_urlsafe(32)
    sessions = {k: v for k, v in (db.get_json(SESSIONS_KEY) or {}).items() if _expiry(v) > now}
    sessions[_digest(token)] = {"scade": now + SESSION_DAYS * 86400, "utente": user}
    db.set_json(SESSIONS_KEY, sessions)
    db.commit()
    return token


def valid_session(db: Database, token: str, now: float | None = None) -> bool:
    """Vale se non è scaduta; se vale, i 30 giorni ripartono da adesso (rinnovo a ogni ritorno)."""
    if not token:
        return False
    now = now or time.time()
    sessions = db.get_json(SESSIONS_KEY) or {}
    key = _digest(token)
    v = sessions.get(key)
    if not v or _expiry(v) <= now:
        return False
    full = now + SESSION_DAYS * 86400
    if full - _expiry(v) >= RENEW_AFTER:
        sessions[key] = {"scade": full, "utente": v.get("utente") if isinstance(v, dict) else None}
        db.set_json(SESSIONS_KEY, sessions)
        db.commit()
    return True


def session_user(db: Database, token: str) -> int | None:
    """L'id dell'utente della sessione; None = amministratore (o sessione di prima degli utenti)."""
    v = (db.get_json(SESSIONS_KEY) or {}).get(_digest(token)) if token else None
    return v.get("utente") if isinstance(v, dict) else None


def end_user_sessions(db: Database, user: int) -> None:
    """Chiude le sessioni di un utente (eliminato o password cambiata)."""
    s = db.get_json(SESSIONS_KEY) or {}
    db.set_json(SESSIONS_KEY, {k: v for k, v in s.items() if not (isinstance(v, dict) and v.get("utente") == user)})
    db.commit()


def end_session(db: Database, token: str) -> None:
    sessions = db.get_json(SESSIONS_KEY) or {}
    if sessions.pop(_digest(token), None) is not None:
        db.set_json(SESSIONS_KEY, sessions)
        db.commit()


def api_key(db: Database, configured: str | None) -> str:
    """La chiave API: quella del file di configurazione, o una generata e salvata."""
    if configured:
        return configured
    saved = (db.get_json(API_KEY) or {}).get("chiave")
    if not saved:
        saved = secrets.token_hex(24)
        db.set_json(API_KEY, {"chiave": saved})
        db.commit()
    return saved
