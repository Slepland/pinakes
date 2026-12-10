"""TheTVDB come fonte di riserva per le puntate annunciate.

Trakt (e TMDB, da cui Trakt prende i dati) a volte aggiungono una stagione nuova solo a ridosso
della messa in onda: MasterChef Italia 16 esce il 10 dicembre, ma a fine novembre su Trakt non
c'è ancora. TheTVDB (quello che usa Sonarr) di solito ce l'ha da settimane.

Una volta al giorno, per le serie seguite e non concluse, Pinakes chiede a TheTVDB le puntate e
aggiunge quelle che non conosce, con id negativo (-id TheTVDB): così compaiono in «Prossime
uscite» e vengono cercate all'uscita. Quando Trakt le avrà, la riga si aggiorna da sola
(stessa serie, stagione e numero) e prende l'id di Trakt, tenendo file e stato.

Chiave API gratuita (progetti personali, con attribuzione): thetvdb.com → Dashboard → API Keys.
"""

from __future__ import annotations

import time

from castarr.db import TMDB_EPISODE_BASE, Database, is_tvdb_episode
from castarr.net import Http, HttpError

API = "https://api4.thetvdb.com/v4"
TOKEN = "tvdb_token"          # {"t": token, "quando": epoch}: vale un mese, si rinnova prima
CHECKED = "tvdb_controllate"  # {show_id: epoch dell'ultimo controllo}


class TvdbError(RuntimeError):
    pass


class Tvdb:
    def __init__(self, key: str, db: Database | None = None, http: Http | None = None, pin: str | None = None):
        if not key:
            raise TvdbError("serve la chiave TheTVDB (Impostazioni → TheTVDB)")
        self.key, self.db, self.http = key.strip(), db, http or Http(timeout=20)
        self.pin = (pin or "").strip() or None
        self._token: str | None = None

    def _login(self, fresh: bool = False) -> str:
        saved = (self.db.get_json(TOKEN) or {}) if self.db is not None else {}
        if not fresh and saved.get("t") and time.time() - saved.get("quando", 0) < 20 * 86400:
            return saved["t"]
        body = {"apikey": self.key, **({"pin": self.pin} if self.pin else {})}
        r = self.http.post(f"{API}/login", json=body)
        tok = ((r.json() or {}).get("data") or {}).get("token") if r.status == 200 else None
        if not tok:
            hint = "controlla la chiave e il PIN" if self.pin else                 "controlla la chiave; se è una chiave «user-supported» serve anche il PIN dell'abbonamento"
            raise TvdbError(f"accesso a TheTVDB non riuscito (HTTP {r.status}): {hint}")
        if self.db is not None:
            self.db.set_json(TOKEN, {"t": tok, "quando": time.time()})
            self.db.commit()
        return tok

    def _get(self, path: str) -> dict:
        if self._token is None:
            self._token = self._login()
        r = self.http.get(f"{API}{path}", headers={"Authorization": f"Bearer {self._token}"})
        if r.status == 401:                       # token scaduto: si rifà l'accesso, una volta
            self._token = self._login(fresh=True)
            r = self.http.get(f"{API}{path}", headers={"Authorization": f"Bearer {self._token}"})
        if r.status == 404:
            return {}
        if r.status != 200:
            raise TvdbError(f"TheTVDB ha risposto HTTP {r.status} per {path}")
        return r.json() or {}

    def search(self, query: str, limit: int = 10, offset: int = 0) -> list[dict]:
        """Ricerca serie: i risultati grezzi di /search (tvdb_id, name, year, translations...)."""
        from urllib.parse import urlencode
        q = urlencode({"query": query, "type": "series", "limit": limit, "offset": offset})
        return self._get(f"/search?{q}").get("data") or []

    def series(self, tvdb_id: int) -> dict:
        """Scheda completa di una serie, con le traduzioni di titolo e trama ({} se non c'è)."""
        return self._get(f"/series/{int(tvdb_id)}/extended?meta=translations&short=true").get("data") or {}

    def by_remote_id(self, remote: str) -> int | None:
        """L'id TheTVDB di una serie dato un id esterno (IMDb: tt...)."""
        for r in self._get(f"/search/remoteid/{remote}").get("data") or []:
            if (r.get("series") or {}).get("id"):
                return int(r["series"]["id"])
        return None

    def episodes(self, tvdb_id: int) -> list[dict]:
        """Tutte le puntate (ordine «default»): [{id, season, number, title, aired: 'AAAA-MM-GG'|None}]."""
        out, page = [], 0
        while page < 50:
            d = self._get(f"/series/{int(tvdb_id)}/episodes/default?page={page}")
            for e in ((d.get("data") or {}).get("episodes") or []):
                if e.get("seasonNumber") is None or e.get("number") is None:
                    continue
                out.append({"id": e["id"], "season": e["seasonNumber"], "number": e["number"],
                            "title": e.get("name"), "aired": e.get("aired") or None})
            if not (d.get("links") or {}).get("next"):
                break
            page += 1
        return out


def _air_time(db: Database, show_id: int) -> str:
    """L'ora (UTC) a cui va in onda di solito la serie, presa dall'ultima puntata nota da Trakt o
    TMDB (le puntate di TheTVDB hanno solo il giorno: l'ora gliela diamo noi)."""
    r = db.conn.execute("SELECT first_aired FROM episodes WHERE show_id = ? AND (id > 0 OR id <= ?) "
                        "AND first_aired IS NOT NULL ORDER BY first_aired DESC LIMIT 1",
                        (show_id, -TMDB_EPISODE_BASE)).fetchone()
    return r[0][10:] if r and r[0] and len(r[0]) > 10 else "T20:00:00Z"


def fill_show(db: Database, tvdb: Tvdb, show) -> int:
    """Aggiunge (o aggiorna) le puntate che Trakt non ha ancora. Ritorna quante ne ha aggiunte."""
    if not show["tvdb"]:
        return 0
    known = {(r["season"], r["number"]): r for r in db.conn.execute(
        "SELECT id, season, number, first_aired FROM episodes WHERE show_id = ?", (show["id"],))}
    hour = _air_time(db, show["id"])
    added = 0
    for e in tvdb.episodes(show["tvdb"]):
        if e["season"] <= 0:
            continue                                   # speciali: no
        when = f"{e['aired']}{hour}" if e["aired"] else None
        row = known.get((e["season"], e["number"]))
        if row is None:
            db.conn.execute("INSERT INTO episodes(id, show_id, season, number, title, first_aired) "
                            "VALUES(?, ?, ?, ?, ?, ?)", (-int(e["id"]), show["id"], e["season"], e["number"], e["title"], when))
            added += 1
        elif is_tvdb_episode(row["id"]) and when and row["first_aired"] != when:
            db.conn.execute("UPDATE episodes SET first_aired = ?, title = COALESCE(?, title) WHERE id = ?",
                            (when, e["title"], row["id"]))   # data spostata su TheTVDB
    db.commit()
    return added


def refresh(db: Database, tvdb: Tvdb, every: float = 86400) -> dict:
    """Nel ciclo: le serie seguite e non concluse, una volta al giorno ciascuna."""
    checked = db.get_json(CHECKED) or {}
    out = {"serie": 0, "puntate": 0, "errori": []}
    for s in db.conn.execute("SELECT id, title, tvdb FROM shows WHERE monitored = 1 AND tvdb IS NOT NULL "
                             "AND COALESCE(status, '') NOT IN ('ended', 'canceled')").fetchall():
        if time.time() - checked.get(str(s["id"]), 0) < every:
            continue
        try:
            out["puntate"] += fill_show(db, tvdb, s)
            out["serie"] += 1
            checked[str(s["id"])] = time.time()
        except (TvdbError, HttpError) as e:
            out["errori"].append(f"{s['title']}: {e}")
            if "token" in str(e) or "chiave" in str(e):
                break                                  # chiave sbagliata: inutile continuare
    db.set_json(CHECKED, checked)
    db.commit()
    return out
