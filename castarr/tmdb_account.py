"""Account TMDB: login dal pannello e lettura di watchlist, preferiti e liste personali.

Il login è quello ufficiale di TMDB (v3): Pinakes chiede un «request token», tu lo approvi
sul sito di TMDB (Pinakes non vede la password), poi Pinakes lo scambia con una sessione
che resta salvata nel database.
"""

from __future__ import annotations

import time
import urllib.parse

SESSION_KEY = "tmdb_sessione"     # {"session_id", "account_id", "utente"}
PENDING_KEY = "tmdb_richiesta"    # {"token", "scade"}
AUTH_URL = "https://www.themoviedb.org/authenticate/"
MAX_PAGES = 10                    # 20 titoli a pagina: fino a 200 per lista


def status(db) -> dict:
    s = db.get_json(SESSION_KEY) or {}
    out = {"collegato": bool(s.get("session_id")), "utente": s.get("utente")}
    pending = db.get_json(PENDING_KEY) or {}
    if not out["collegato"] and pending.get("token") and pending.get("scade", 0) > time.time():
        out["indirizzo"] = AUTH_URL + pending["token"]       # approvazione iniziata e non conclusa
    return out


def start(tmdb, db, back: str | None = None) -> dict:
    """Primo passo: il token da approvare e l'indirizzo dove approvarlo."""
    d = tmdb._get("/authentication/token/new")
    token = d.get("request_token")
    if not token:
        raise RuntimeError("TMDB non ha dato il token di accesso")
    db.set_json(PENDING_KEY, {"token": token, "scade": time.time() + 3600})
    db.commit()
    url = AUTH_URL + token
    if back:
        url += "?redirect_to=" + urllib.parse.quote(back, safe="")
    return {"indirizzo": url, "stato": "in_attesa"}


def confirm(tmdb, db, token: str | None = None) -> dict:
    """Secondo passo, dopo l'approvazione su TMDB: si crea la sessione."""
    pending = db.get_json(PENDING_KEY) or {}
    token = token or pending.get("token")
    if not token or (token != pending.get("token")):
        raise ValueError("richiesta di collegamento sconosciuta o scaduta: ricomincia")
    d = tmdb._send("POST", "/authentication/session/new", body={"request_token": token})
    sid = d.get("session_id")
    if not sid:
        raise ValueError("TMDB non ha confermato: hai approvato l'accesso sul sito?")
    acc = tmdb._get("/account", {"session_id": sid})
    db.set_json(SESSION_KEY, {"session_id": sid, "account_id": acc.get("id"),
                              "utente": acc.get("username") or acc.get("name")})
    db.delete_key(PENDING_KEY)
    db.commit()
    return status(db)


def disconnect(tmdb, db) -> dict:
    s = db.get_json(SESSION_KEY) or {}
    if s.get("session_id") and tmdb is not None:
        try:
            tmdb._send("DELETE", "/authentication/session", body={"session_id": s["session_id"]})
        except Exception:  # noqa: BLE001 - la sessione si dimentica comunque
            pass
    db.delete_key(SESSION_KEY)
    db.commit()
    return status(db)


def _pages(tmdb, path: str, params: dict, key: str = "results") -> list[dict]:
    out, p = [], 1
    while p <= MAX_PAGES:
        d = tmdb._get(path, {**params, "page": p})
        out += d.get(key) or []
        if p >= (d.get("total_pages") or 1):
            break
        p += 1
    return out


def user_lists(tmdb, db) -> list[dict]:
    """[{"nome", "id", "elementi": [(kind, oggetto TMDB grezzo), ...]}]: watchlist, preferiti,
    liste personali. kind: movies | shows."""
    s = db.get_json(SESSION_KEY) or {}
    sid, acc = s.get("session_id"), s.get("account_id")
    if not sid or not acc:
        return []
    par = {"session_id": sid, "sort_by": "created_at.desc"}
    out = []
    for nome, lid, what in (("Watchlist TMDB", "tmdb-watchlist", "watchlist"),
                            ("Preferiti TMDB", "tmdb-preferiti", "favorite")):
        items = [("movies", x) for x in _pages(tmdb, f"/account/{acc}/{what}/movies", par)]
        items += [("shows", x) for x in _pages(tmdb, f"/account/{acc}/{what}/tv", par)]
        if items or what == "watchlist":
            out.append({"nome": nome, "id": lid, "elementi": items})
    for lst in _pages(tmdb, f"/account/{acc}/lists", {"session_id": sid}):
        if not lst.get("id"):
            continue
        d = tmdb._get(f"/list/{lst['id']}", {"session_id": sid})
        items = [("movies" if x.get("media_type") == "movie" else "shows", x) for x in d.get("items") or []
                 if x.get("media_type") in ("movie", "tv")]
        out.append({"nome": f"{lst.get('name') or 'Lista'} (TMDB)", "id": f"tmdb-{lst['id']}", "elementi": items})
    return out
