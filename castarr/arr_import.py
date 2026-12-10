"""Importa la libreria esistente da Sonarr e Radarr (dai loro database SQLite).

Si prende quello che sanno già: per ogni serie/film l'id TVDB/TMDB, la cartella, se è
seguito, quali episodi erano scelti (passati ai plugin) e quali file ci sono (con la lingua).
Il titolo viene cercato su Trakt per id, così Pinakes parla la stessa lingua di Trakt.

I file già presenti vengono segnati come "già nella collection Trakt", per non
riempire di colpo la tua collection con centinaia di titoli.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from castarr import library
from castarr.config import Settings
from castarr.db import Database
from castarr.trakt import TraktClient, TraktError

# id lingua di Sonarr/Radarr -> ISO 639-2
ARR_LANGUAGES = {1: "eng", 2: "fre", 3: "spa", 4: "ger", 5: "ita", 8: "jpn", 10: "rus",
                 18: "por", 26: "kor", 9: "chi"}


def file_language(raw: str | None, mine: str) -> str | None:
    """La lingua del file: la mia se c'è, altrimenti la prima nota."""
    try:
        ids = json.loads(raw or "[]")
    except ValueError:
        return None
    langs = [ARR_LANGUAGES.get(i) for i in ids if isinstance(i, int)]
    langs = [l for l in langs if l]
    if mine in langs:
        return mine
    return langs[0] if langs else None


@dataclass
class ArrReport:
    shows: int = 0
    movies: int = 0
    episode_files: int = 0
    movie_files: int = 0
    not_found: list[str] = field(default_factory=list)
    unmatched_episodes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _join(folder: str, rel: str | None) -> str | None:
    if not rel:
        return None
    return str(Path(folder.rstrip("/")) / rel.lstrip("/")).replace("\\", "/")


def _lookup(client: TraktClient, kind: str, ids: list[tuple[str, object]]) -> dict | None:
    for id_type, value in ids:
        if value:
            hit = client.lookup(kind, id_type, value)
            if hit:
                return hit
    return None


def import_sonarr(db: Database, client: TraktClient, settings: Settings, path: str,
                  report: ArrReport, dry_run: bool = False,
                  progress: Callable[[str], None] = lambda _: None,
                  pause: float = 0.3) -> None:
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    series = src.execute("SELECT * FROM Series ORDER BY Title").fetchall()
    for s in series:
        label = f"{s['Title']} ({s['Year']})"
        known = db.conn.execute("SELECT * FROM shows WHERE tvdb = ? AND tvdb IS NOT NULL",
                                (s["TvdbId"],)).fetchone() if s["TvdbId"] else None
        if known and db.episodes(known["id"]):
            show = dict(known)   # già importata: niente richieste a Trakt
        else:
            try:
                show = _lookup(client, "show", [("tvdb", s["TvdbId"]), ("tmdb", s["TmdbId"]),
                                                ("imdb", s["ImdbId"])])
            except TraktError as e:
                report.errors.append(f"{label}: {e}")
                continue
            if not show:
                report.not_found.append(f"serie {label}")
                continue
        progress(f"serie: {label}")
        report.shows += 1
        if dry_run:
            continue
        if not known:
            library.add_show(db, client, show, settings.lingua_mia, origine=None)   # lo dice ai plugin qui sotto
            time.sleep(pause)
        db.set_show_path(show["id"], s["Path"].rstrip("/"))
        # seguire = aggiornarne i dati finché non finisce: una serie conclusa non si segue
        db.set_show_monitored(show["id"], bool(s["Monitored"]) and not library.finished(show))
        chosen: dict = {}
        files = {f["Id"]: f for f in src.execute(
            "SELECT Id, RelativePath, Languages FROM EpisodeFiles WHERE SeriesId = ?", (s["Id"],))}
        # anime (Sonarr "SeriesType" 2) e numerazioni diverse: ripiego sul numero assoluto,
        # cioè la posizione dell'episodio contando tutte le stagioni regolari in ordine
        if s_type(s) == 2:  # anime: i file li riassegna tutti questo import (numerazione assoluta)
            db.conn.execute("UPDATE episodes SET file_path = NULL, file_lang = NULL WHERE show_id = ?",
                            (show["id"],))
        ordered = [x for x in db.episodes(show["id"]) if x["season"] > 0]
        cols = {c[1] for c in src.execute("PRAGMA table_info(Episodes)")}
        for e in src.execute("SELECT * FROM Episodes WHERE SeriesId = ?", (s["Id"],)):
            ep = db.episode(show["id"], e["SeasonNumber"], e["EpisodeNumber"])
            absolute = e["AbsoluteEpisodeNumber"] if "AbsoluteEpisodeNumber" in cols else None
            if (ep is None or s_type(s) == 2) and absolute and 0 < absolute <= len(ordered) \
                    and e["SeasonNumber"] > 0:
                ep = ordered[absolute - 1]
            f = files.get(e["EpisodeFileId"]) if e["EpisodeFileId"] else None
            if ep is None:
                if f:
                    report.unmatched_episodes.append(
                        f"{s['Title']} S{e['SeasonNumber']:02d}E{e['EpisodeNumber']:02d}")
                continue
            if (e["SeasonNumber"], e["EpisodeNumber"]) != (ep["season"], ep["number"]):
                db.set_episode_alias(show["id"], e["SeasonNumber"], e["EpisodeNumber"], ep["id"])
            chosen[ep["id"]] = bool(e["Monitored"])
            if f:
                db.set_episode_file(ep["id"], _join(s["Path"], f["RelativePath"]),
                                    file_language(f["Languages"], settings.lingua_mia))
                db.mark_episodes_collected([ep["id"]])
                report.episode_files += 1
        library.new_show(db, show["id"], "sonarr", chosen)   # gli episodi scelti in Sonarr, per i plugin
        db.commit()
    src.close()


def s_type(row) -> int:
    try:
        return int(row["SeriesType"] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


def import_radarr(db: Database, client: TraktClient, settings: Settings, path: str,
                  report: ArrReport, dry_run: bool = False,
                  progress: Callable[[str], None] = lambda _: None,
                  pause: float = 0.3) -> None:
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    rows = src.execute(
        "SELECT v.Path, v.Monitored, v.MovieFileId, m.Title, m.Year, m.TmdbId, m.ImdbId, "
        "f.RelativePath, f.Languages FROM Movies v JOIN MovieMetadata m ON m.Id = v.MovieMetadataId "
        "LEFT JOIN MovieFiles f ON f.Id = v.MovieFileId ORDER BY m.Title").fetchall()
    for r in rows:
        label = f"{r['Title']} ({r['Year']})"
        known = db.conn.execute("SELECT * FROM movies WHERE tmdb = ? AND tmdb IS NOT NULL",
                                (r["TmdbId"],)).fetchone() if r["TmdbId"] else None
        if known:
            movie = dict(known)  # già importato: niente richieste a Trakt
        else:
            try:
                movie = _lookup(client, "movie", [("tmdb", r["TmdbId"]), ("imdb", r["ImdbId"])])
            except TraktError as e:
                report.errors.append(f"{label}: {e}")
                continue
            if not movie:
                report.not_found.append(f"film {label}")
                continue
        progress(f"film: {label}")
        report.movies += 1
        if dry_run:
            continue
        if not known:
            library.add_movie(db, client, movie, settings.lingua_mia)
            time.sleep(pause)
        db.set_movie_path(movie["id"], r["Path"].rstrip("/"))
        db.set_movie_monitored(movie["id"], bool(r["Monitored"]))
        if r["MovieFileId"] and r["RelativePath"]:
            db.set_movie_file(movie["id"], _join(r["Path"], r["RelativePath"]),
                              file_language(r["Languages"], settings.lingua_mia))
            db.mark_movies_collected([movie["id"]])
            report.movie_files += 1
        db.commit()
    src.close()


def sonarr_aliases(db: Database, path: str) -> int:
    """Solo gli alias di numerazione (Sonarr S02E22 = Trakt S01E38) per le serie già in
    Pinakes; non tocca monitoraggio né file. Ritorna quanti alias ha salvato."""
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    cols = {c[1] for c in src.execute("PRAGMA table_info(Episodes)")}
    saved = 0
    for s in src.execute("SELECT * FROM Series"):
        known = db.conn.execute("SELECT id FROM shows WHERE tvdb = ? AND tvdb IS NOT NULL",
                                (s["TvdbId"],)).fetchone() if s["TvdbId"] else None
        if not known:
            continue
        ordered = [x for x in db.episodes(known["id"]) if x["season"] > 0]
        for e in src.execute("SELECT * FROM Episodes WHERE SeriesId = ?", (s["Id"],)):
            ep = db.episode(known["id"], e["SeasonNumber"], e["EpisodeNumber"])
            absolute = e["AbsoluteEpisodeNumber"] if "AbsoluteEpisodeNumber" in cols else None
            if (ep is None or s_type(s) == 2) and absolute and 0 < absolute <= len(ordered) \
                    and e["SeasonNumber"] > 0:
                ep = ordered[absolute - 1]
            if ep and (e["SeasonNumber"], e["EpisodeNumber"]) != (ep["season"], ep["number"]):
                db.set_episode_alias(known["id"], e["SeasonNumber"], e["EpisodeNumber"], ep["id"])
                saved += 1
    db.commit()
    src.close()
    return saved


def import_arr(db: Database, client: TraktClient, settings: Settings,
               sonarr: str | None = None, radarr: str | None = None, dry_run: bool = False,
               progress: Callable[[str], None] = lambda _: None, pause: float = 0.3) -> ArrReport:
    report = ArrReport()
    if sonarr:
        import_sonarr(db, client, settings, sonarr, report, dry_run, progress, pause)
    if radarr:
        import_radarr(db, client, settings, radarr, report, dry_run, progress, pause)
    return report
