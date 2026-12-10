"""Speciali (e episodi) che sono lo stesso film della libreria.

Trakt mette molti film nella stagione 0 di una serie («The History of Trunks» di Dragon Ball Z, i film di Futurama,
«Deadwood: The Movie»...) e a volte un episodio normale è anche un film («Uno studio in rosa» di Sherlock). Se il film
è nel catalogo Film, la serie lo dava «non su disco». Qui episodio e film si collegano, senza toccare i file:

- **auto**: stesso codice IMDb, anno vicino (al più un anno di differenza) e in più titolo simile o durata da film
  (Trakt ha anche codici IMDb sbagliati: «Springfield's Most Wanted», 22 minuti del 1995, punta a «I Simpson - Il
  film» del 2007);
- **proposto**: stesso codice IMDb ma senza altre conferme, oppure senza codice IMDb ma con titolo simile e stesso
  anno (es. «Bardock - The Father of Goku» e «Dragon Ball Z: Bardock - The Father of Goku»): lo conferma chi
  amministra, dalla scheda della serie;
- **confermato** / **rifiutato**: scelte a mano, che il riconoscimento automatico non cambia più.

Nella scheda della serie un episodio collegato a un film su disco è «su disco» con il file del film; i visti valgono
per tutti e due (in Pinakes e su Trakt). Solo i film su disco si collegano.
"""

from __future__ import annotations

import logging
import re
import unicodedata

from castarr.db import Database, now_iso

ATTIVI = ("auto", "confermato")
CONTROLLATE = "film_episodi_letti"      # kv: serie di cui si sono già letti codici IMDb e durate degli episodi
PER_GIRO = 15                            # serie da rileggere da Trakt per ogni giro del ciclo
DURATA_FILM = 40                         # minuti: da qui in su l'episodio è lungo come un film

log = logging.getLogger(__name__)


def norm(t: str | None) -> str:
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def similar(ep_title: str | None, movie_titles: list[str | None], show_title: str | None = None) -> bool:
    """Titolo dell'episodio contenuto in quello del film (o viceversa), anche senza il nome della serie davanti."""
    e = norm(ep_title)
    if len(e) < 6 or re.fullmatch(r"(episode|episodio|special|speciale|pilot|tba)( \d+)?", e):
        return False
    s = norm(show_title)
    for mt in movie_titles:
        m = norm(mt)
        if not m:
            continue
        if s and m.startswith(s + " "):
            m2 = m[len(s) + 1:]
            if m2 and (e == m2 or (len(m2) >= 6 and (m2 in e or e in m2))):
                return True
        if e == m or (len(m) >= 6 and (e in m or m in e)):
            return True
    return False


def _year(ep) -> int | None:
    fa = ep["first_aired"] or ""
    return int(fa[:4]) if fa[:4].isdigit() else None


def _near(a: int | None, b: int | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1


def match(db: Database) -> dict:
    """Cerca i collegamenti nuovi. Non tocca quelli già decisi (a mano o in un giro prima). Ritorna i conti."""
    movies = db.conn.execute("SELECT id, title, title_local, year, imdb FROM movies WHERE file_path IS NOT NULL").fetchall()
    if not movies:
        return {"auto": 0, "proposti": 0}
    by_imdb = {m["imdb"]: m for m in movies if m["imdb"]}
    known = {(r["episodio"], r["film"]) for r in db.conn.execute("SELECT episodio, film FROM episodio_film")}
    linked = {r["episodio"] for r in db.conn.execute("SELECT episodio FROM episodio_film WHERE stato != 'rifiutato'")}
    shows = {r["id"]: r for r in db.conn.execute("SELECT id, title, title_local FROM shows")}
    out = {"auto": 0, "proposti": 0}
    for ep in db.conn.execute("SELECT id, show_id, season, number, title, first_aired, imdb, runtime FROM episodes "
                              "WHERE file_path IS NULL").fetchall():
        if ep["id"] in linked:
            continue
        show = shows.get(ep["show_id"])
        stitles = [show["title"], show["title_local"]] if show else []
        y = _year(ep)
        found = None
        m = by_imdb.get(ep["imdb"]) if ep["imdb"] else None
        if m is not None and _near(y, m["year"]):
            sure = any(similar(ep["title"], [m["title"], m["title_local"]], st) for st in stitles) \
                or (ep["runtime"] or 0) >= DURATA_FILM
            found = (m["id"], "auto" if sure else "proposto")
        elif ep["season"] == 0 or (ep["runtime"] or 0) >= 60:     # per titolo: solo speciali o episodi lunghi
            cands = [mv for mv in movies if _near(y, mv["year"])
                     and any(similar(ep["title"], [mv["title"], mv["title_local"]], st) for st in stitles)]
            if len(cands) == 1:
                found = (cands[0]["id"], "proposto")
        if found and (ep["id"], found[0]) not in known:
            db.conn.execute("INSERT INTO episodio_film(episodio, film, stato) VALUES(?, ?, ?)", (ep["id"], found[0], found[1]))
            out["auto" if found[1] == "auto" else "proposti"] += 1
    return out


def for_show(db: Database, show_id: int) -> dict[int, dict]:
    """episodio -> {film, titolo, anno, file, stato} per gli episodi della serie collegati (o proposti) a un film."""
    out: dict[int, dict] = {}
    for r in db.conn.execute(
            "SELECT ef.episodio, ef.film, ef.stato, m.title, m.title_local, m.year, m.file_path FROM episodio_film ef "
            "JOIN episodes e ON e.id = ef.episodio JOIN movies m ON m.id = ef.film "
            "WHERE e.show_id = ? AND ef.stato != 'rifiutato' ORDER BY ef.stato = 'proposto'", (show_id,)):
        if r["episodio"] in out:
            continue
        out[r["episodio"]] = {"film": r["film"], "titolo": r["title_local"] or r["title"], "anno": r["year"],
                              "file": r["file_path"], "stato": r["stato"]}
    return out


def decide(db: Database, episode_id: int, movie_id: int | None, azione: str) -> None:
    """azione: conferma | rifiuta (una proposta o un collegamento automatico) | collega (a mano: movie_id) | scollega."""
    if azione in ("conferma", "rifiuta"):
        if movie_id is None:
            raise ValueError("manca il film")
        db.conn.execute("UPDATE episodio_film SET stato = ? WHERE episodio = ? AND film = ?",
                        ("confermato" if azione == "conferma" else "rifiutato", episode_id, movie_id))
    elif azione == "collega":
        if movie_id is None or db.movie(movie_id) is None:
            raise ValueError("film non in libreria")
        db.conn.execute("UPDATE episodio_film SET stato = 'rifiutato' WHERE episodio = ? AND film != ?", (episode_id, movie_id))
        db.conn.execute("INSERT OR REPLACE INTO episodio_film(episodio, film, stato) VALUES(?, ?, 'confermato')",
                        (episode_id, movie_id))
    elif azione == "scollega":
        db.conn.execute("UPDATE episodio_film SET stato = 'rifiutato' WHERE episodio = ?", (episode_id,))
    else:
        raise ValueError("azione sconosciuta")
    db.commit()


def candidates(db: Database, episode_id: int, q: str = "") -> list[dict]:
    """I film su disco da scegliere per l'episodio: prima quelli con titolo simile e anno vicino."""
    ep = db.conn.execute("SELECT e.*, s.title AS st, s.title_local AS stl FROM episodes e JOIN shows s ON s.id = e.show_id "
                         "WHERE e.id = ?", (episode_id,)).fetchone()
    if ep is None:
        raise KeyError("episodio")
    y, qn = _year(ep), norm(q)
    rows = []
    for m in db.conn.execute("SELECT id, title, title_local, year FROM movies WHERE file_path IS NOT NULL"):
        names = [m["title"], m["title_local"]]
        if qn and not any(qn in norm(n) for n in names if n):
            continue
        score = (2 if any(similar(ep["title"], names, st) for st in (ep["st"], ep["stl"])) else 0) \
            + (1 if _near(y, m["year"]) else 0) + (1 if any(norm(ep["st"]) and norm(ep["st"]) in norm(n) for n in names if n) else 0)
        rows.append((score, m))
    rows.sort(key=lambda x: (-x[0], (x[1]["title_local"] or x[1]["title"]).lower()))
    return [{"id": m["id"], "titolo": m["title_local"] or m["title"], "anno": m["year"]} for _, m in rows[:40]]


# ------------------------------------------------------------------ visti: valgono per tutti e due

def counterparts(db: Database, tipo: str, rid: int) -> list[tuple[str, int]]:
    if tipo == "film":
        return [("episodio", r[0]) for r in db.conn.execute(
            "SELECT episodio FROM episodio_film WHERE film = ? AND stato IN ('auto', 'confermato')", (rid,))]
    return [("film", r[0]) for r in db.conn.execute(
        "SELECT film FROM episodio_film WHERE episodio = ? AND stato IN ('auto', 'confermato')", (rid,))]


def mirror(db: Database, tipo: str, rid: int, when: str | None = None, profile_id: int | None = None,
           who: str | None = None, visto: bool = True, trakt: bool = True) -> int:
    """Un visto (o un «da vedere») su un film vale anche per gli episodi collegati, e viceversa: in Pinakes, nel
    profilo e (trakt=True) su Trakt. Ritorna quanti titoli ha cambiato."""
    from castarr import profili, trakt_visti
    when = when or now_iso()
    n = 0
    for t, other in counterparts(db, tipo, rid):
        table = "movies" if t == "film" else "episodes"
        if visto:
            n += db.conn.execute(f"UPDATE {table} SET watched_at = COALESCE(watched_at, ?), watched_by = COALESCE(watched_by, ?) "
                                 "WHERE id = ?", (when, who or "Pinakes", other)).rowcount
            if profile_id is not None:
                profili.mark(db, profile_id, t, other, when)
            if trakt:
                trakt_visti.enqueue(db, profile_id, t, other, when)
        elif profile_id is not None:
            db.conn.execute("DELETE FROM visti_profilo WHERE profilo = ? AND tipo = ? AND rid = ?", (profile_id, t, other))
        else:
            n += db.conn.execute(f"UPDATE {table} SET watched_at = NULL, watched_by = NULL WHERE id = ?", (other,)).rowcount
    return n


def sync_watched(db: Database) -> int:
    """Nel ciclo: i visti arrivati da altre strade (Trakt, plugin, prima del collegamento) valgono per tutti e due."""
    from castarr import profili, trakt_visti
    n = 0
    for r in db.conn.execute(
            "SELECT ef.episodio, ef.film, e.watched_at AS ew, e.watched_by AS eb, m.watched_at AS mw, m.watched_by AS mb "
            "FROM episodio_film ef JOIN episodes e ON e.id = ef.episodio JOIN movies m ON m.id = ef.film "
            "WHERE ef.stato IN ('auto', 'confermato')").fetchall():
        if bool(r["ew"]) != bool(r["mw"]):
            t, rid, when, who = ("episodes", r["episodio"], r["mw"], r["mb"]) if r["mw"] else ("movies", r["film"], r["ew"], r["eb"])
            db.conn.execute(f"UPDATE {t} SET watched_at = ?, watched_by = ? WHERE id = ?", (when, who, rid))
            trakt_visti.enqueue(db, None, "episodio" if t == "episodes" else "film", rid, when)
            n += 1
        seen = {(v["profilo"], v["tipo"]): v["quando"] for v in db.conn.execute(
            "SELECT profilo, tipo, quando FROM visti_profilo WHERE (tipo = 'episodio' AND rid = ?) OR (tipo = 'film' AND rid = ?)",
            (r["episodio"], r["film"]))}
        for (pid, tipo), when in list(seen.items()):
            other = "film" if tipo == "episodio" else "episodio"
            if (pid, other) not in seen:
                rid = r["film"] if other == "film" else r["episodio"]
                profili.mark(db, pid, other, rid, when)
                trakt_visti.enqueue(db, pid, other, rid, when)
                n += 1
    db.commit()
    return n


# ------------------------------------------------------------------ il passo del ciclo

def refresh_ids(db: Database, meta, limit: int = PER_GIRO) -> int:
    """Le serie aggiunte prima di questa versione non hanno codici IMDb e durate degli episodi: si rileggono da Trakt,
    poche per giro (solo quelle con un film in libreria che potrebbe esserci dentro: tutte, se ci sono film su disco)."""
    done = set(db.get_json(CONTROLLATE) or [])
    todo = [r["id"] for r in db.conn.execute("SELECT id FROM shows ORDER BY added_at")
            if r["id"] not in done][:limit]
    n = 0
    for sid in todo:
        try:
            for ep in meta.show_episodes(sid):
                db.upsert_episode(ep)
            n += 1
        except Exception:          # la fonte non risponde: si riprova al giro dopo
            log.debug("film_episodi: episodi della serie %s non letti", sid, exc_info=True)
            continue
        done.add(sid)
    db.set_json(CONTROLLATE, sorted(done))
    db.commit()
    return n
