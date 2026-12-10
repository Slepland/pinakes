"""Riconoscimento dei file su disco e abbinamento a serie/episodi/film della libreria."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from castarr.db import Database

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".wmv"}
SKIP_MARKERS = (".castarr-tmp", ".originale.", "sample")

_EP_PATTERNS = [
    # S01E02, S01E02E03, S01E02-E03, s01.e02
    re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})(?:(?:[ ._-]*-?[ ._-]*[Ee])(\d{1,3}))?"),
    # 1x02, 1x02-03
    re.compile(r"(?<![0-9])(\d{1,2})x(\d{2,3})(?:-(\d{2,3}))?(?![0-9])"),
]
_SEASON_DIR = re.compile(r"^(season|stagione|series|serie|s)[ ._-]*\d{1,2}$|^specials?$", re.I)
_SEASON_NUM = re.compile(r"^(?:season|stagione|series|serie|s)[ ._-]*(\d{1,2})$", re.I)
# "17 - Titolo.mp4" dentro una cartella "Season 1"
_LEADING_NUM = re.compile(r"^(\d{1,3})(?:\s*[-–.]\s+|\s+-\s*|$)")
_YEAR = re.compile(r"[\s._(\[-]*((?:19|20)\d{2})[)\]]?$")
_MOVIE_YEAR = re.compile(r"[ ._(\[-]+((?:19|20)\d{2})(?=[)\] ._-]|$)")


def norm(text: str) -> str:
    """'The Office (US) - 2005' -> 'the office us 2005'; accenti e punteggiatura rimossi."""
    t = re.sub("['‘’`´]", "", text)   # apostrofi dritti e tipografici: uguali (c'è = c’è)
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    t = t.lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def split_year(name: str) -> tuple[str, int | None]:
    m = _YEAR.search(name)
    if m and m.start() > 0:
        return name[: m.start()], int(m.group(1))
    return name, None


@dataclass
class ParsedEpisode:
    show_guess: str
    season: int
    episodes: list[int]


def parse_episode(filename: str) -> ParsedEpisode | None:
    stem = Path(filename).stem
    for pat in _EP_PATTERNS:
        m = pat.search(stem)
        if not m:
            continue
        season, first = int(m.group(1)), int(m.group(2))
        last = int(m.group(3)) if m.group(3) else first
        eps = list(range(first, last + 1)) if last >= first and last - first < 10 else [first]
        guess = re.sub(r"[._]+", " ", stem[: m.start()]).strip(" -")
        return ParsedEpisode(guess, season, eps)
    return None


_ID_TAG = re.compile(r"[\[({]\s*(?:tvdb|tmdb|imdb)(?:id)?\s*[-=]\s*(?:tt)?\d+\s*[\])}]", re.I)   # [tmdbid-680] (issue #66)


def parse_movie(name: str) -> tuple[str, int | None]:
    stem = Path(name).stem if Path(name).suffix.lower() in VIDEO_EXTS else name
    stem = _ID_TAG.sub(" ", stem).strip()
    # L'anno di uscita è l'ultimo anno plausibile ("Blade Runner 2049 (2017)" -> 2017)
    matches = [m for m in _MOVIE_YEAR.finditer(stem) if stem[: m.start()].strip(" ._-")]
    if matches:
        m = matches[-1]
        title = re.sub(r"[._]+", " ", stem[: m.start()]).strip(" -([")
        return title, int(m.group(1))
    return re.sub(r"[._]+", " ", stem).strip(" -"), None


def _video_files(root: Path):
    for f in root.rglob("*"):
        if (f.is_file() and f.suffix.lower() in VIDEO_EXTS
                and not any(m in f.name.lower() for m in SKIP_MARKERS)):
            yield f


@dataclass
class ScanReport:
    found: int = 0
    new: int = 0
    removed: int = 0
    unmatched: list[str] = field(default_factory=list)
    duplicates: int = 0   # copie di file già presenti altrove: si tiene quello che c'era
    # issue #59: file nuovi di titoli seguiti, arrivati in cartella (in qualunque modo): {tipo, id, titolo, ...}
    arrivals: list[dict] = field(default_factory=list)


class _ShowIndex:
    def __init__(self, shows):
        self.by_name: dict[str, list] = {}
        self.by_name_year: dict[str, object] = {}
        for s in shows:
            local = s["title_local"] if "title_local" in s.keys() else None
            for key in {norm(s["title"]), norm(s["slug"] or ""), norm(local or "")} - {""}:
                self.by_name.setdefault(key, []).append(s)
            for name in {s["title"], local} - {None, ""}:
                title_no_year, _ = split_year(name)
                self.by_name.setdefault(norm(title_no_year), []).append(s)
                if s["year"]:
                    self.by_name_year[f"{norm(title_no_year)} {s['year']}"] = s

    def match(self, name: str):
        if not name:
            return None
        title, year = split_year(name)
        if year and f"{norm(title)} {year}" in self.by_name_year:
            return self.by_name_year[f"{norm(title)} {year}"]
        for key in (norm(name), norm(title)):
            cands = {s["id"]: s for s in self.by_name.get(key, [])}
            if len(cands) == 1:
                return next(iter(cands.values()))
        return None


def _show_for_file(f: Path, root: Path, index: _ShowIndex, parsed: ParsedEpisode):
    for parent in f.relative_to(root).parents:
        if str(parent) == ".":
            break
        if _SEASON_DIR.match(parent.name):
            continue
        show = index.match(parent.name)
        if show:
            return show
    return index.match(parsed.show_guess)


def parse_in_season_dir(f: Path) -> ParsedEpisode | None:
    """File senza SxxEyy ma con il numero davanti, in una cartella "Season N"."""
    m = _SEASON_NUM.match(f.parent.name)
    n = _LEADING_NUM.match(f.stem)
    if m and n:
        return ParsedEpisode("", int(m.group(1)), [int(n.group(1))])
    return None


def _keep_current(current: str | None, new: str) -> bool:
    """Come Sonarr: un episodio ha un file. Se quello che c'è esiste ancora, resta lui."""
    if not current or current == str(new):
        return False
    try:
        return Path(current).exists()
    except OSError:
        return False


def _reachable(root: Path) -> bool:
    """Cartella montata e non vuota: se il NAS è giù non segniamo tutto come mancante."""
    try:
        return root.is_dir() and any(root.iterdir())
    except OSError:
        return False


def scan_shows(db: Database, root: str | Path) -> ScanReport:
    root = Path(root)
    report = ScanReport()
    index = _ShowIndex(db.shows())
    seen: set[int] = set()
    for f in _video_files(root):
        parsed = parse_episode(f.name) or parse_in_season_dir(f)
        show = _show_for_file(f, root, index, parsed) if parsed else None
        if not parsed or not show:
            report.unmatched.append(str(f.relative_to(root)))
            continue
        matched_any = False
        for number in parsed.episodes:
            ep = db.episode_by_alias(show["id"], parsed.season, number)
            if not ep:
                continue
            matched_any = True
            seen.add(ep["id"])
            report.found += 1
            if _keep_current(ep["file_path"], f):
                report.duplicates += 1
                continue
            if ep["file_path"] != str(f):
                if not ep["file_path"]:
                    report.new += 1
                    if show["monitored"]:
                        report.arrivals.append({"tipo": "episodio", "id": ep["id"], "show_id": show["id"],
                                                "titolo": f"{show['title']} {parsed.season}x{number:02d}"})
                db.set_episode_file(ep["id"], str(f))
        if not matched_any:
            report.unmatched.append(str(f.relative_to(root)))
    # File spariti o spostati fuori dalla cartella
    if _reachable(root):
        prefix = str(root).replace("\\", "/").rstrip("/") + "/"
        for row in db.conn.execute("SELECT id, file_path FROM episodes WHERE file_path IS NOT NULL"):
            under = row["file_path"].replace("\\", "/").startswith(prefix)
            if under and row["id"] not in seen and not Path(row["file_path"]).exists():
                db.set_episode_file(row["id"], None)
                report.removed += 1
    db.commit()
    return report


def _names(row) -> set[str]:
    """Titolo originale e titolo italiano (se c'è), normalizzati e senza anno."""
    names = {norm(split_year(row["title"])[0])}
    local = row["title_local"] if "title_local" in row.keys() else None
    if local:
        names.add(norm(split_year(local)[0]))
    return names - {""}


def scan_movies(db: Database, root: str | Path) -> ScanReport:
    root = Path(root)
    report = ScanReport()
    movies = db.movies()
    seen: set[int] = set()
    for f in _video_files(root):
        rel = f.relative_to(root)
        candidates = [f.name] + [p.name for p in rel.parents if str(p) != "."]
        movie = None
        for name in candidates:
            title, year = parse_movie(name)
            hits = [m for m in movies if norm(title) in _names(m)
                    and (year is None or m["year"] is None or abs(m["year"] - year) <= 1)]
            if len(hits) == 1:
                movie = hits[0]
                break
        if not movie:
            report.unmatched.append(str(rel))
            continue
        seen.add(movie["id"])
        report.found += 1
        if _keep_current(movie["file_path"], f):
            report.duplicates += 1
            continue
        if movie["file_path"] != str(f):
            if not movie["file_path"]:
                report.new += 1
                if movie["monitored"]:
                    report.arrivals.append({"tipo": "film", "id": movie["id"], "titolo": movie["title"]})
            db.set_movie_file(movie["id"], str(f))
    if _reachable(root):
        prefix = str(root).replace("\\", "/").rstrip("/") + "/"
        for row in db.conn.execute("SELECT id, file_path FROM movies WHERE file_path IS NOT NULL"):
            under = row["file_path"].replace("\\", "/").startswith(prefix)
            if under and row["id"] not in seen and not Path(row["file_path"]).exists():
                db.set_movie_file(row["id"], None)
                report.removed += 1
    db.commit()
    return report
