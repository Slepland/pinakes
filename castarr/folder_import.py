"""Import di cartelle già presenti in libreria ("Library Import" di Sonarr/Radarr).

Ogni sottocartella delle cartelle radice che Pinakes non conosce ancora viene
riconosciuta dal nome ("Titolo (Anno)") cercando su Trakt; si accetta solo un
risultato con lo stesso anno (±1) e un titolo compatibile. Poi lo scan abbina i file.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from castarr import library
from castarr.config import Settings
from castarr.db import Database
from castarr.scanner import norm, parse_movie
from castarr.trakt import TraktClient, TraktError


@dataclass
class FolderReport:
    added: list[str] = field(default_factory=list)
    known: int = 0
    unrecognized: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _known_paths(db: Database) -> set[str]:
    rows = db.conn.execute("SELECT path FROM shows WHERE path IS NOT NULL "
                           "UNION SELECT path FROM movies WHERE path IS NOT NULL").fetchall()
    return {r["path"].rstrip("/") for r in rows}


def _known_titles(db: Database, table: str) -> set[tuple[str, int | None]]:
    rows = db.conn.execute(f"SELECT title, title_local, year FROM {table}").fetchall()
    out = set()
    for r in rows:
        for t in (r["title"], r["title_local"]):
            if t:
                out.add((norm(t), r["year"]))
    return out


def _words(text: str) -> set[str]:
    return {w for w in norm(text).split() if len(w) >= 4}


def _pick(results: list[dict], title: str, year: int | None) -> dict | None:
    """Il risultato giusto: stesso anno (±1) e titolo che coincide, o lo contiene ma con
    lunghezza simile (non "The Making of <titolo>"). Se nessuno coincide e c'è un solo
    risultato dell'anno giusto, lo si accetta solo se almeno metà delle parole importanti
    coincide: meglio "non riconosciuta" (da sistemare a mano) che il titolo sbagliato."""
    key = norm(title)
    for r in results:
        if year and r.get("year") and abs(r["year"] - year) > 1:
            continue
        cand = norm(r.get("title") or "")
        if cand == key:
            return r
        short, long_ = sorted((cand, key), key=len)
        if year and len(short) >= 4 and short in long_ and len(short) / max(1, len(long_)) >= 0.7:
            return r
    same_year = [r for r in results if year and r.get("year") == year]
    if len(same_year) == 1:
        mine, theirs = _words(title), _words(same_year[0].get("title") or "")
        common = mine & theirs
        if mine and theirs and len(common) / len(mine) >= 0.5 and len(common) / len(theirs) >= 0.5:
            return same_year[0]
    return None


def import_folders(db: Database, client: TraktClient, settings: Settings,
                   roots: list[tuple[str, str]], dry_run: bool = False,
                   progress: Callable[[str], None] = lambda _: None,
                   pause: float = 0.3) -> FolderReport:
    """roots: [(kind, cartella)] con kind 'show' | 'movie'."""
    report = FolderReport()
    known = _known_paths(db)
    titles = {"show": _known_titles(db, "shows"), "movie": _known_titles(db, "movies")}
    for kind, root in roots:
        base = Path(root)
        if not base.is_dir():
            report.errors.append(f"cartella non raggiungibile: {root}")
            continue
        for folder in sorted(p for p in base.iterdir() if p.is_dir()):
            path = str(folder).replace("\\", "/").rstrip("/")
            title, year = parse_movie(folder.name)
            if path in known or (norm(title), year) in titles[kind]:
                report.known += 1
                continue
            try:
                results = client.search(kind, f"{title} {year}" if year else title, limit=5)
                if not results and year:
                    results = client.search(kind, title, limit=5)
            except TraktError as e:
                report.errors.append(f"{folder.name}: {e}")
                continue
            hit = _pick(results, title, year)
            if not hit:
                report.unrecognized.append(path)
                continue
            label = f"{folder.name} -> {hit['title']} ({hit.get('year')})"
            progress(label)
            report.added.append(label)
            if not dry_run:
                if kind == "show":
                    library.add_show(db, client, hit, settings.lingua_mia, origine="import")
                    if library.finished(hit):
                        db.set_show_monitored(hit["id"], False)  # conclusa: non c'è niente da aggiornare
                    db.set_show_path(hit["id"], path)
                else:
                    library.add_movie(db, client, hit, settings.lingua_mia)
                    db.set_movie_path(hit["id"], path)
                db.commit()
                from castarr import identita          # issue #66
                identita.after_match(db, settings, "serie" if kind == "show" else "film", hit["id"])
                titles[kind].add((norm(hit["title"]), hit.get("year")))
            time.sleep(pause)
    return report
