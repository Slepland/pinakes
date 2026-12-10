"""Saghe di film (Hunger Games, Harry Potter, Rocky...): le «collezioni» di TMDB.

Trakt non sa quali film appartengono a una saga, TMDB sì (le sue «collezioni»). Serve una chiave API TMDB gratuita (Impostazioni → TMDB).

«Segui la saga»: tutti i film della saga entrano in Libreria monitorati (quelli usciti si
cercano, quelli futuri si seguono fino all'uscita) e il ciclo controlla ogni giorno se ne è
uscito uno nuovo. L'elenco è sempre in ordine di uscita, così sai da quale cominciare.
"""

from __future__ import annotations

import time

from castarr import library
from castarr.db import Database
from castarr.net import Http, HttpError

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/w342"
BACKDROP = "https://image.tmdb.org/t/p/w780"
KEY = "saghe"            # {cid: {"nome", "seguita", "aggiornata"}}
MAP = "tmdb_trakt_film"  # {tmdb_id: trakt_id} (0 = non trovato su Trakt)


class TmdbError(RuntimeError):
    pass


# Generi TMDB (in inglese) -> generi nella forma di Trakt, usati dalle categorie automatiche.
# Quelli doppi delle serie («Sci-Fi & Fantasy») diventano due generi.
_GENRES = {"science fiction": ["science-fiction"], "sci-fi & fantasy": ["science-fiction", "fantasy"],
           "action & adventure": ["action", "adventure"], "war & politics": ["war"], "kids": ["children"],
           "talk": ["talk-show"], "tv movie": []}


def tmdb_genres(items) -> list[str]:
    out: list[str] = []
    for g in items or []:
        name = (g.get("name") or "").strip().lower()
        for slug in _GENRES.get(name, [name.replace(" ", "-")] if name else []):
            if slug not in out:
                out.append(slug)
    return out


def tmdb_language(code: str | None) -> str:
    """'ita' -> 'it-IT' (la lingua delle risposte di TMDB)."""
    from castarr import languages
    two = languages.iso1(code or "") or "it"
    return "en-US" if two == "en" else f"{two}-{two.upper()}"


class Tmdb:
    def __init__(self, key: str, http: Http | None = None, language: str = "it-IT"):
        if not key:
            raise TmdbError("serve la chiave TMDB (Impostazioni → TMDB)")
        self.key, self.http, self.language = key.strip(), http or Http(timeout=20), language

    def _get(self, path: str, params: dict | None = None) -> dict:
        return self._send("GET", path, params)

    def _send(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        params = {"language": self.language, **(params or {})} if method == "GET" else dict(params or {})
        headers = {"Accept": "application/json"}
        if len(self.key) > 40:              # «token di lettura» (v4): va nell'header
            headers["Authorization"] = f"Bearer {self.key}"
        else:                               # «chiave API» (v3): va nell'indirizzo
            params["api_key"] = self.key
        try:
            r = self.http.request(method, API + path, params=params, headers=headers, json=body)
        except HttpError as e:
            raise TmdbError(str(e)) from e
        if r.status == 401 and method != "GET":     # login: token non approvato o scaduto
            try:
                msg = (r.json() or {}).get("status_message")
            except ValueError:
                msg = None
            raise TmdbError(f"TMDB: {msg or 'accesso non approvato'}")
        if r.status == 401:
            raise TmdbError("chiave TMDB non valida")
        if r.status == 404:
            return {}
        if r.status >= 400:
            raise TmdbError(f"TMDB: errore {r.status}")
        return r.json() or {}

    def search_movies(self, query: str) -> list[dict]:
        """Ricerca film su TMDB (anche spettacoli e special che Trakt non ha)."""
        out = []
        for m in (self._get("/search/movie", {"query": query, "include_adult": "false"}).get("results") or [])[:10]:
            out.append({"tmdb_id": m["id"], "titolo": m.get("title") or m.get("original_title"),
                        "titolo_originale": m.get("original_title"), "anno": int(m["release_date"][:4]) if m.get("release_date") else None,
                        "trama": m.get("overview") or "", "poster": IMG + m["poster_path"] if m.get("poster_path") else None})
        return out

    def movie_for_castarr(self, tmdb_id: int) -> dict:
        """Un film di TMDB nella forma che Pinakes usa per i film di Trakt. L'id è negativo
        (-id TMDB): così non si confonde mai con un id Trakt."""
        from castarr import languages
        it = self._get(f"/movie/{int(tmdb_id)}", {"append_to_response": "external_ids"})
        if not it:
            raise TmdbError(f"film TMDB {tmdb_id} non trovato")
        en = self._get(f"/movie/{int(tmdb_id)}", {"language": "en-US"})
        lang = it.get("original_language")
        return {"id": -int(tmdb_id), "slug": f"tmdb-{int(tmdb_id)}", "tmdb": int(tmdb_id),
                "imdb": it.get("imdb_id") or (it.get("external_ids") or {}).get("imdb_id"),
                "title": en.get("title") or it.get("original_title") or it.get("title") or "?",
                "local_title": it.get("title"), "year": int(it["release_date"][:4]) if it.get("release_date") else None,
                "released": it.get("release_date") or None,
                "language": languages.normalize(lang) if lang else None,
                "overview": en.get("overview"), "local_overview": it.get("overview"),
                "poster": IMG + it["poster_path"] if it.get("poster_path") else None,
                "genres": tmdb_genres(en.get("genres")), "fanart": BACKDROP + it["backdrop_path"] if it.get("backdrop_path") else None,
                "runtime": it.get("runtime"), "rating": round(it["vote_average"], 1) if it.get("vote_average") else None,
                "votes": it.get("vote_count"), "certification": None,
                "tagline": it.get("tagline")}

    def movie_collection(self, tmdb_id: int) -> dict | None:
        """La saga di un film: {"id", "nome"} oppure None."""
        c = self._get(f"/movie/{int(tmdb_id)}").get("belongs_to_collection")
        return {"id": c["id"], "nome": c.get("name")} if c else None

    def collection(self, cid: int) -> dict:
        d = self._get(f"/collection/{int(cid)}")
        parts = sorted(d.get("parts") or [], key=lambda p: (p.get("release_date") or "9999", p.get("title") or ""))
        return {"id": int(cid), "nome": d.get("name") or "", "trama": d.get("overview") or "",
                "poster": IMG + d["poster_path"] if d.get("poster_path") else None,
                "film": [{"tmdb": p["id"], "titolo": p.get("title") or p.get("original_title") or "?",
                          "anno": int(p["release_date"][:4]) if p.get("release_date") else None,
                          "uscita": p.get("release_date") or None,
                          "poster": IMG + p["poster_path"] if p.get("poster_path") else None}
                         for p in parts]}


def _trakt_ids(db: Database, trakt, tmdb_ids: list[int]) -> dict[int, int]:
    """L'id in Pinakes di ogni film della saga. Con Trakt: l'id Trakt (cercato e ricordato).
    Senza Trakt (`trakt` è un Metadata senza Trakt): il film già in libreria con quell'id TMDB,
    altrimenti -id TMDB, come tutti i film presi da TMDB."""
    if not getattr(trakt, "ids_are_trakt", True):
        out = {}
        for t in tmdb_ids:
            row = db.conn.execute("SELECT id FROM movies WHERE tmdb = ? OR id = ? ORDER BY id = ? DESC LIMIT 1",
                                  (t, -t, -t)).fetchone()
            out[t] = row["id"] if row else -int(t)
        return out
    known = {int(k): v for k, v in (db.get_json(MAP) or {}).items()}
    for t in tmdb_ids:
        if t not in known:
            hit = trakt.lookup("movie", "tmdb", t)
            known[t] = hit["id"] if hit else 0
    db.set_json(MAP, {str(k): v for k, v in known.items()})
    return known


def _state(db: Database, trakt_id: int | None) -> str | None:
    if not trakt_id:
        return "non_su_trakt"
    m = db.movie(trakt_id)
    if not m:
        return None
    if m["file_path"]:
        return "su_disco"
    return "in_libreria" if m["monitored"] else "non_monitorato"


def describe(db: Database, tmdb: Tmdb, trakt, cid: int) -> dict:
    """La saga con ogni film in ordine di uscita, il suo stato in Pinakes e se è seguita."""
    col = tmdb.collection(cid)
    ids = _trakt_ids(db, trakt, [f["tmdb"] for f in col["film"]])
    for i, f in enumerate(col["film"], 1):
        f["ordine"] = i
        f["trakt_id"] = ids.get(f["tmdb"]) or None
        f["stato"] = _state(db, f["trakt_id"])
    col["seguita"] = bool(((db.get_json(KEY) or {}).get(str(cid)) or {}).get("seguita"))
    col["su_disco"] = sum(1 for f in col["film"] if f["stato"] == "su_disco")
    return col


def for_movie(db: Database, tmdb: Tmdb, trakt, tmdb_id: int) -> dict | None:
    c = tmdb.movie_collection(tmdb_id)
    return describe(db, tmdb, trakt, c["id"]) if c else None


def follow(db: Database, tmdb: Tmdb, trakt, cid: int, on: bool, language: str | None = None) -> dict:
    sagas = db.get_json(KEY) or {}
    col = describe(db, tmdb, trakt, cid)
    if on:
        added = _add_all(db, trakt, col, language)
        sagas[str(cid)] = {"nome": col["nome"], "seguita": True, "aggiornata": time.time()}
    else:
        added = 0
        sagas.pop(str(cid), None)       # smette di seguirla; i film già in libreria restano
    db.set_json(KEY, sagas)
    col = describe(db, tmdb, trakt, cid)
    col["aggiunti"] = added
    return col


def _add_all(db: Database, trakt, col: dict, language: str | None) -> int:
    added = 0
    for f in col["film"]:
        if not f["trakt_id"]:
            continue
        if not db.movie(f["trakt_id"]):
            library.add_movie(db, trakt, trakt.movie(f["trakt_id"]), language)
            added += 1
        db.set_movie_monitored(f["trakt_id"], True)
    db.commit()
    return added


def refresh(db: Database, tmdb: Tmdb, trakt, language: str | None = None, every: float = 86400) -> int:
    """Nel ciclo: una volta al giorno controlla le saghe seguite e aggiunge i film nuovi."""
    sagas = db.get_json(KEY) or {}
    added = 0
    for cid, s in sagas.items():
        if not s.get("seguita") or time.time() - s.get("aggiornata", 0) < every:
            continue
        added += _add_all(db, trakt, describe(db, tmdb, trakt, int(cid)), language)
        s["aggiornata"] = time.time()
    db.set_json(KEY, sagas)
    return added


def followed(db: Database) -> list[dict]:
    return [{"id": int(k), "nome": v.get("nome"), "seguita": True}
            for k, v in (db.get_json(KEY) or {}).items() if v.get("seguita")]


# ------------------------------------------------------------------ tutte le saghe della libreria
COL_OF = "tmdb_saga_di"          # {tmdb_id: [id saga (0 = nessuna), quando]}
OF_DAYS = 90                     # TMDB: i suoi dati non si tengono più di 6 mesi; si ricontrolla ogni 3
COL_CACHE = "tmdb_saghe_cache"   # {id saga: {"t": quando, "d": collection()}}
COL_DAYS = 7


def _state_tmdb(db: Database, tmdb_id: int) -> str | None:
    """Stato in Pinakes di un film della saga, cercato per id TMDB (senza chiedere a Trakt)."""
    m = db.conn.execute("SELECT file_path, monitored FROM movies WHERE tmdb = ? OR id = ? "
                        "ORDER BY file_path IS NULL LIMIT 1", (tmdb_id, -tmdb_id)).fetchone()
    if not m:
        return None
    if m["file_path"]:
        return "su_disco"
    return "in_libreria" if m["monitored"] else "non_monitorato"


def library_collections(db: Database, tmdb: Tmdb, workers: int = 6) -> list[dict]:
    """Le saghe di cui c'è almeno un film in Pinakes, con lo stato di ogni film.
    Le risposte di TMDB restano in memoria (saga di un film: per sempre; saga: 7 giorni)."""
    from concurrent.futures import ThreadPoolExecutor
    ids = {r[0] for r in db.conn.execute("SELECT tmdb FROM movies WHERE tmdb IS NOT NULL")}
    ids |= {-r[0] for r in db.conn.execute("SELECT id FROM movies WHERE id < 0")}
    now = time.time()
    of = {int(k): v for k, v in (db.get_json(COL_OF) or {}).items()
          if isinstance(v, list) and now - v[1] < OF_DAYS * 86400}      # scaduti (o formato vecchio): si richiedono
    todo = [t for t in ids if t not in of]

    def coll_of(t):
        try:
            return t, (tmdb.movie_collection(t) or {}).get("id") or 0
        except (TmdbError, HttpError):
            return t, None          # TMDB non risponde: si riprova la prossima volta
    with ThreadPoolExecutor(workers) as ex:
        for t, cid in ex.map(coll_of, todo):
            if cid is not None:
                of[t] = [cid, now]
    db.set_json(COL_OF, {str(k): v for k, v in of.items()})
    of = {k: v[0] for k, v in of.items()}

    cache = db.get_json(COL_CACHE) or {}
    cids = sorted({c for t, c in of.items() if c and t in ids})
    stale = [c for c in cids if time.time() - (cache.get(str(c)) or {}).get("t", 0) > COL_DAYS * 86400]

    def coll(c):
        try:
            return c, tmdb.collection(c)
        except (TmdbError, HttpError):
            return c, None
    with ThreadPoolExecutor(workers) as ex:
        for c, d in ex.map(coll, stale):
            if d is not None:
                cache[str(c)] = {"t": time.time(), "d": d}
    db.set_json(COL_CACHE, {k: v for k, v in cache.items() if int(k) in set(cids)})   # niente dati TMDB vecchi

    followed_ids = {int(k) for k, v in (db.get_json(KEY) or {}).items() if v.get("seguita")}
    today = time.strftime("%Y-%m-%d")
    out = []
    for c in cids:
        d = (cache.get(str(c)) or {}).get("d")
        if not d:
            continue
        film = []
        for i, f in enumerate(d["film"], 1):
            film.append({**f, "ordine": i, "stato": _state_tmdb(db, f["tmdb"]),
                         "uscito": bool(f.get("uscita")) and f["uscita"] <= today})
        usciti = [f for f in film if f["uscito"]]
        out.append({"id": c, "nome": d["nome"], "poster": d.get("poster"), "trama": d.get("trama"),
                    "film": film, "usciti": len(usciti),
                    "su_disco": sum(1 for f in film if f["stato"] == "su_disco"),
                    "in_castarr": sum(1 for f in film if f["stato"]),
                    "mancanti": sum(1 for f in usciti if f["stato"] != "su_disco"),
                    "seguita": c in followed_ids})
    out.sort(key=lambda x: x["nome"].lower())
    return out
