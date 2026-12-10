"""Visti sincronizzati con Trakt (issue #20: il player è quello di Pinakes, Jellyfin non c'è più).

Ogni utente può collegare il suo account Trakt (basta il login: il Client ID è quello di Pinakes). L'account
collegato in Impostazioni → Trakt è di chi l'ha collegato (si può cambiare); senza utenti vale per tutti.

- Invio: quello che finisci nel player (o segni «visto» nella pagina della serie) va in coda; a ogni giro del
  ciclo la coda va su Trakt (/sync/history). Solo per chi ha un account collegato.
- Lettura: a ogni giro Pinakes chiede a Trakt se lo storico è cambiato (/sync/last_activities) e, se sì,
  legge le visioni nuove (/sync/history). Segnano «visto» nel profilo dell'utente (spunte, «Continua a guardare»).
  Per le regole dopo la visione (archivia, elimina) contano solo le visioni da quando l'account è collegato:
  lo storico di anni fa non fa partire niente da solo.
"""

from __future__ import annotations

from castarr import metadata, profili
from castarr.db import Database, now_iso
from castarr.trakt import TOKEN_KEY

CODA = "trakt_visti:coda"
UTENTI = "trakt_visti:utenti"        # {uid: {"da": iso}}: gli account Trakt dei singoli utenti
GLOBALE = "trakt_visti:globale"      # {"utente": uid | None, "da": iso}: di chi è l'account di Pinakes
STATO = "trakt_visti:stato"          # {chiave del token: {"movies": .., "episodes": .., "dal_movies": .., ...}}
PAGINE = 20                          # al massimo 2000 visioni lette per giro e per tipo
PER_INVIO = 200


def user_key(uid: int) -> str:
    return f"trakt_token:u{int(uid)}"


# ------------------------------------------------------------------ account

def owner(db: Database) -> dict:
    """Di chi è l'account Trakt di Pinakes (per i visti). La prima volta: da adesso."""
    g = db.get_json(GLOBALE)
    if g is None:
        g = {"utente": None, "da": now_iso()}
        db.set_json(GLOBALE, g)
    return g


def set_owner(db: Database, uid: int | None) -> None:
    g = owner(db)
    db.set_json(GLOBALE, {"utente": uid, "da": g.get("da") if g.get("utente") == uid else now_iso()})


def accounts(db: Database) -> list[dict]:
    """Gli account con cui sincronizzare: {chiave (del token), utente, profilo, da}."""
    out = []
    for uid, info in (db.get_json(UTENTI) or {}).items():
        if db.get_json(user_key(uid)):
            p = profili.of_user(db, int(uid))
            out.append({"chiave": user_key(uid), "utente": int(uid), "profilo": p["id"] if p else None, "da": info.get("da")})
    if db.get_json(TOKEN_KEY):
        g = owner(db)
        uid = g.get("utente")
        if uid is None or not any(a["utente"] == uid for a in out):     # chi ha il suo account usa quello
            p = profili.of_user(db, uid) if uid is not None else None
            out.append({"chiave": TOKEN_KEY, "utente": uid, "profilo": p["id"] if p else None, "da": g.get("da")})
    return out


def linked_user(db: Database, uid: int) -> None:
    users = db.get_json(UTENTI) or {}
    users[str(uid)] = {"da": now_iso()}
    db.set_json(UTENTI, users)


def unlink_user(db: Database, uid: int) -> None:
    users = db.get_json(UTENTI) or {}
    users.pop(str(uid), None)
    db.set_json(UTENTI, users)
    db.delete_key(user_key(uid))
    st = db.get_json(STATO) or {}
    st.pop(user_key(uid), None)
    db.set_json(STATO, st)


def user_status(db: Database, uid: int | None) -> dict:
    """Per il pannello: il tuo account (o quello di Pinakes, se è tuo)."""
    if uid is None:
        return {"collegato": bool(db.get_json(TOKEN_KEY)), "di_pinakes": True}
    if str(uid) in (db.get_json(UTENTI) or {}) and db.get_json(user_key(uid)):
        return {"collegato": True, "di_pinakes": False}
    mine = bool(db.get_json(TOKEN_KEY)) and (db.get_json(GLOBALE) or {}).get("utente") == uid
    return {"collegato": mine, "di_pinakes": mine}


# ------------------------------------------------------------------ invio

def _owns(acct: dict, profile_id: int | None) -> bool:
    """I visti di quel profilo vanno su quell'account? Senza profilo (pannello senza utenti, chiave API) solo
    sull'account di Pinakes che non è di nessuno."""
    return acct["profilo"] == profile_id and (profile_id is not None or acct["utente"] is None)


def enqueue(db: Database, profile_id: int | None, tipo: str, rid: int, when: str) -> bool:
    """Un visto dal player o dalla pagina della serie: in coda solo se il profilo ha un account Trakt."""
    if not any(_owns(a, profile_id) for a in accounts(db)):
        return False
    q = db.get_json(CODA) or []
    q.append({"p": profile_id, "tipo": tipo, "id": int(rid), "quando": when})
    db.set_json(CODA, q[-2000:])
    return True


def _movie_ids(row) -> dict | None:
    src, ext = metadata.id_source("movie", row["id"])
    if src == "trakt":
        return {"trakt": ext}
    ids = {k: row[k] for k in ("tmdb", "imdb") if row[k]}
    return ids or ({"tmdb": ext} if src == "tmdb" else None)


def _show_ids(row) -> dict | None:
    src, ext = metadata.id_source("show", row["id"])
    if src == "trakt":
        return {"trakt": ext}
    ids = {k: row[k] for k in ("tmdb", "tvdb", "imdb") if row[k]}
    return ids or {src: ext}


def history_body(db: Database, items: list[dict]) -> dict:
    """Il corpo di /sync/history: film per id, episodi come serie → stagione → numero (vale per ogni fonte)."""
    movies, shows = [], {}
    for it in items:
        if it["tipo"] == "film":
            r = db.conn.execute("SELECT id, tmdb, imdb FROM movies WHERE id = ?", (it["id"],)).fetchone()
            ids = _movie_ids(r) if r else None
            if ids:
                movies.append({"ids": ids, "watched_at": it["quando"]})
        elif it["tipo"] == "episodio":
            r = db.conn.execute("SELECT e.season, e.number, s.id, s.tmdb, s.tvdb, s.imdb FROM episodes e "
                                "JOIN shows s ON s.id = e.show_id WHERE e.id = ?", (it["id"],)).fetchone()
            if not r:
                continue
            sh = shows.setdefault(r["id"], {"ids": _show_ids(r), "seasons": {}})
            sh["seasons"].setdefault(r["season"], []).append({"number": r["number"], "watched_at": it["quando"]})
    return {"movies": movies,
            "shows": [{"ids": sh["ids"], "seasons": [{"number": n, "episodes": eps} for n, eps in sorted(sh["seasons"].items())]}
                      for sh in shows.values()]}


def push(db: Database, client, acct: dict) -> int:
    q = db.get_json(CODA) or []
    mine = [x for x in q if _owns(acct, x.get("p"))][:PER_INVIO]
    if not mine:
        return 0
    client.add_history(history_body(db, mine))
    sent = {id(x) for x in mine}
    db.set_json(CODA, [x for x in q if id(x) not in sent])
    return len(mine)


# ------------------------------------------------------------------ lettura

def _find_movie(db: Database, ids: dict) -> int | None:
    if ids.get("trakt") and db.conn.execute("SELECT 1 FROM movies WHERE id = ?", (ids["trakt"],)).fetchone():
        return int(ids["trakt"])
    for col in ("tmdb", "imdb"):
        if ids.get(col):
            r = db.conn.execute(f"SELECT id FROM movies WHERE {col} = ?", (ids[col],)).fetchone()
            if r:
                return r["id"]
    if ids.get("tmdb") and db.conn.execute("SELECT 1 FROM movies WHERE id = ?", (-int(ids["tmdb"]),)).fetchone():
        return -int(ids["tmdb"])
    return None


def _find_show(db: Database, ids: dict) -> int | None:
    if ids.get("trakt") and db.conn.execute("SELECT 1 FROM shows WHERE id = ?", (ids["trakt"],)).fetchone():
        return int(ids["trakt"])
    for col in ("tmdb", "tvdb", "imdb"):
        if ids.get(col):
            r = db.conn.execute(f"SELECT id FROM shows WHERE {col} = ?", (ids[col],)).fetchone()
            if r:
                return r["id"]
    for rid in ([-int(ids["tmdb"])] if ids.get("tmdb") else []) + (
            [metadata.tvdb_show_id(ids["tvdb"])] if ids.get("tvdb") else []):
        if db.conn.execute("SELECT 1 FROM shows WHERE id = ?", (rid,)).fetchone():
            return rid
    return None


def _mark(db: Database, acct: dict, tipo: str, rid: int, when: str) -> bool:
    """Visto da Trakt: nel profilo; per le regole solo se è di dopo il collegamento."""
    table = "movies" if tipo == "film" else "episodes"
    new = False
    if acct["profilo"] is not None:
        if not db.conn.execute("SELECT 1 FROM visti_profilo WHERE profilo = ? AND tipo = ? AND rid = ?",
                               (acct["profilo"], tipo, rid)).fetchone():
            profili.mark(db, acct["profilo"], tipo, rid, when)
            new = True
        from castarr import player        # visto altrove: il punto in cui eri arrivato qui non serve più
        pos = db.get_json(player.KV) or {}
        if pos.pop(player._pkey(tipo, rid, {"id": acct["profilo"]}), None) is not None:
            db.set_json(player.KV, pos)
    if acct.get("da") and when >= acct["da"]:
        new = db.conn.execute(f"UPDATE {table} SET watched_at = ?, watched_by = ? WHERE id = ? AND watched_at IS NULL",
                              (when, "Trakt", rid)).rowcount > 0 or new
    return new


def _iso(t: str | None) -> str | None:
    """Le date di Trakt (2026-12-04T10:00:00.000Z) come quelle di Pinakes (2026-12-04T10:00:00Z)."""
    return t[:19] + "Z" if t and len(t) >= 19 else t


def pull(db: Database, client, acct: dict) -> int:
    act = client.last_activities()
    st = db.get_json(STATO) or {}
    mine = st.setdefault(acct["chiave"], {})
    found = 0
    for kind in ("movies", "episodes"):
        stamp = (act.get(kind) or {}).get("watched_at")
        if not stamp or stamp == mine.get(kind):
            continue
        since, newest = mine.get("dal_" + kind), mine.get("dal_" + kind)
        for page in range(1, PAGINE + 1):
            rows = client.history(kind, since, page)
            for h in rows:
                when = _iso(h.get("watched_at")) or now_iso()
                newest = max(newest or when, when)
                if kind == "movies":
                    rid = _find_movie(db, (h.get("movie") or {}).get("ids") or {})
                    if rid is not None and _mark(db, acct, "film", rid, when):
                        found += 1
                    continue
                sid = _find_show(db, (h.get("show") or {}).get("ids") or {})
                ep = h.get("episode") or {}
                if sid is None:
                    continue
                r = db.conn.execute("SELECT id FROM episodes WHERE show_id = ? AND season = ? AND number = ?",
                                    (sid, ep.get("season"), ep.get("number"))).fetchone()
                if r and _mark(db, acct, "episodio", r["id"], when):
                    found += 1
            if len(rows) < 100:
                break
        mine[kind], mine["dal_" + kind] = stamp, newest
    db.set_json(STATO, st)
    db.commit()
    return found


# ------------------------------------------------------------------ il passo del ciclo

def sync(db: Database, make_client) -> dict:
    """Per ogni account: prima si manda la coda, poi si legge lo storico. make_client(db, chiave) -> TraktClient."""
    out = {"inviati": 0, "letti": 0, "errori": []}
    for acct in accounts(db):
        try:
            client = make_client(db, acct["chiave"])
            out["inviati"] += push(db, client, acct)
            out["letti"] += pull(db, client, acct)
        except Exception as e:  # noqa: BLE001 - un account rotto non ferma gli altri
            who = "account di Pinakes" if acct["chiave"] == TOKEN_KEY else f"utente {acct['utente']}"
            out["errori"].append(f"{who}: {e}")
    db.commit()
    return out
