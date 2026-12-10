"""I file .nfo accanto ai video (Kodi, Jellyfin, Plex, Sonarr, Radarr, tinyMediaManager).

Se ci sono, Pinakes li legge (issue #66: anche gli id nel nome, «Dune (2021) [tmdbid-438631]», e il .plexmatch):
- con una fonte di dati (Trakt, TMDB, TheTVDB) gli id del .nfo propongono l'abbinamento in «Da abbinare»;
- senza fonti, il .nfo basta: film e serie nascono da lì (titolo, anno, trama, generi, episodi), con l'id
  TMDB o TheTVDB scritto nel file. Così, se poi colleghi una fonte, sono gli stessi titoli e si arricchiscono.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from castarr.db import TVDB_SHOW_BASE

ROOTS = {"movie": "film", "tvshow": "serie", "episodedetails": "episodio"}
_ID_RX = (("tmdb", r'<tmdbid>(\d+)</tmdbid>|type="tmdb"[^>]*>(\d+)<|themoviedb\.org/(?:movie|tv)/(\d+)'),
          ("tvdb", r'<tvdbid>(\d+)</tvdbid>|type="tvdb"[^>]*>(\d+)<|thetvdb\.com/\?tab=series&id=(\d+)'),
          ("imdb", r'(tt\d{7,9})'))
POSTERS = ("poster", "folder", "cover", "default")
FANART = ("fanart", "backdrop", "background")
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:500000]
    except OSError:
        return None


def ids_in(text: str) -> list[tuple[str, str]]:
    """Gli id nel testo di un .nfo, i più sicuri prima: [(tmdb|tvdb|imdb, valore)]."""
    out = []
    for kind, rx in _ID_RX:
        m = re.search(rx, text)
        if m:
            out.append((kind, next(g for g in m.groups() if g)))
    return out


def _xml(text: str):
    """La radice XML (anche con un link IMDb scritto dopo, come fanno alcuni programmi)."""
    start = text.find("<")
    for tag in ROOTS:
        end = text.rfind(f"</{tag}>")
        if start >= 0 and end > 0:
            try:
                return ET.fromstring(text[start:end + len(tag) + 3])
            except ET.ParseError:
                return None
    return None


def _int(x) -> int | None:
    try:
        return int(str(x).strip()[:4]) if x not in (None, "") else None
    except ValueError:
        return None


def read(path: Path) -> dict | None:
    """{tipo, titolo, titolo_originale, anno, trama, generi, durata, voto, uscita, stato, eta, ids, stagione, episodio}."""
    text = _text(path)
    if text is None:
        return None
    ids = dict(ids_in(text))
    root = _xml(text)
    if root is None:
        return {"tipo": None, "ids": ids} if ids else None

    def t(tag):
        el = root.find(tag)
        return (el.text or "").strip() if el is not None and el.text else ""
    for el in root.findall("uniqueid"):        # Kodi: <uniqueid type="tmdb">123</uniqueid>
        kind, val = (el.get("type") or "").lower(), (el.text or "").strip()
        if kind in ("tmdb", "tvdb", "imdb") and val:
            ids.setdefault(kind, val)
    for tag, kind in (("tmdbid", "tmdb"), ("tvdbid", "tvdb"), ("imdbid", "imdb"), ("imdb_id", "imdb")):
        if t(tag):
            ids.setdefault(kind, t(tag))
    uscita = t("premiered") or t("aired") or t("releasedate")
    voto = None
    for el in root.iter("rating"):
        v = el.findtext("value") if len(el) else el.text
        try:
            voto = float(v)
            break
        except (TypeError, ValueError):
            continue
    return {"tipo": ROOTS.get(root.tag), "titolo": t("title"), "titolo_originale": t("originaltitle"),
            "anno": _int(t("year")) or _int(uscita[:4]), "trama": t("plot") or t("outline"),
            "generi": [g.text.strip() for g in root.findall("genre") if g.text and g.text.strip()],
            "durata": _int(t("runtime")) if t("runtime").isdigit() else None, "voto": voto,
            "uscita": uscita[:10] or None, "stato": t("status"), "eta": t("mpaa") or None,
            "slogan": t("tagline"), "ids": ids,
            "stagione": _int(t("season")), "episodio": _int(t("episode"))}


def for_entry(entry: Path, tipo: str) -> dict | None:
    """Il .nfo di un titolo: la cartella (tvshow.nfo, movie.nfo, quello del video) o il file sciolto."""
    if entry.is_file():
        cands = [entry.with_suffix(".nfo")]
    else:
        cands = [entry / ("tvshow.nfo" if tipo == "serie" else "movie.nfo")]
        try:
            cands += sorted(p for p in entry.glob("*.nfo") if p.name.lower() not in ("tvshow.nfo", "movie.nfo"))[:6]
        except OSError:
            pass
    best = None
    for c in cands:
        info = read(c) if c.is_file() else None
        if not info or info["tipo"] == "episodio" or info["tipo"] not in (tipo, None):
            continue                               # il .nfo di un episodio non descrive la serie
        if info.get("titolo"):
            return info
        best = best or info
    return best


# id nel nome della cartella o del file, come li capisce Jellyfin: [tvdbid-79168], (tmdb-680), {imdbid-tt12801262}
_NAME_RX = re.compile(r"[\[({]\s*(tvdb|tmdb|imdb)(?:id)?\s*[-=]\s*(tt\d{7,9}|\d+)\s*[\])}]", re.I)
_PLEX_RX = re.compile(r"^\s*(tvdbid|tmdbid|imdbid)\s*:\s*(tt\d{7,9}|\d+)\s*$|^\s*guid\s*:\s*(tvdb|tmdb|imdb)://(tt\d{7,9}|\d+)",
                      re.I | re.M)


def _valid(kind: str, value: str) -> bool:
    return value.startswith("tt") if kind == "imdb" else value.isdigit()


def ids_in_name(name: str) -> dict[str, str]:
    """Gli id scritti nel nome (issue #66): {tvdb|tmdb|imdb: valore}. Pinakes li legge e basta, non rinomina."""
    out: dict[str, str] = {}
    for kind, value in _NAME_RX.findall(name or ""):
        kind = kind.lower()
        if _valid(kind, value):
            out.setdefault(kind, value)
    return out


def plexmatch(folder: Path) -> dict[str, str]:
    """Gli id del .plexmatch di una cartella (TvdbId:, TmdbId:, ImdbId:, guid: tvdb://...)."""
    text = _text(folder / ".plexmatch") if folder.is_dir() else None
    out: dict[str, str] = {}
    for a, b, c, d in _PLEX_RX.findall(text or ""):
        kind, value = ((a[:4], b) if a else (c, d))
        kind = kind.lower()
        if _valid(kind, value):
            out.setdefault(kind, value)
    return out


def identity(entry: Path, tipo: str) -> dict | None:
    """Chi è un titolo, dal più sicuro (issue #66): il .nfo, poi gli id nel nome, poi il .plexmatch.
    Come for_entry, con in «ids» anche quelli del nome e del .plexmatch; None se non c'è niente."""
    info = dict(for_entry(entry, tipo) or {})
    ids = dict(info.get("ids") or {})
    for extra in (ids_in_name(entry.name), plexmatch(entry) if entry.is_dir() else {}):
        for k, v in extra.items():
            ids.setdefault(k, v)
    if not info and not ids:
        return None
    return {**info, "tipo": info.get("tipo"), "ids": ids}


def ids(entry: Path) -> list[tuple[str, str]]:
    """Gli id scritti nei .nfo di una cartella o di un file, i più sicuri prima (per l'import); poi quelli del
    nome e del .plexmatch (issue #66)."""
    if entry.is_dir():
        nfos = sorted(entry.glob("*.nfo"))[:5] + sorted(entry.glob("*/*.nfo"))[:3]
    else:
        nfos = [entry.with_suffix(".nfo")]
    out = []
    for n in nfos:
        text = _text(n)
        if text:
            out += ids_in(text)
    out += list(ids_in_name(entry.name).items())
    if entry.is_dir():
        out += list(plexmatch(entry).items())
    return list(dict.fromkeys(out))


def pinakes_id(tipo: str, info: dict) -> int | None:
    """L'id che il titolo avrebbe arrivando da TMDB o TheTVDB (vedi db.py): film -tmdb, serie -tmdb o -(base+tvdb)."""
    i = info.get("ids") or {}
    if str(i.get("tmdb") or "").isdigit():
        return -int(i["tmdb"])
    if tipo == "serie" and str(i.get("tvdb") or "").isdigit():
        return -(TVDB_SHOW_BASE + int(i["tvdb"]))
    return None


def image(folder: Path, video: Path | None = None, fanart: bool = False) -> Path | None:
    """La locandina (o lo sfondo) salvata accanto al titolo da Kodi, Jellyfin o *arr."""
    names = FANART if fanart else POSTERS
    cands = []
    if video is not None:
        cands += [video.with_name(f"{video.stem}-{n}{e}") for n in names for e in IMAGE_EXTS]
    cands += [folder / f"{n}{e}" for n in names for e in IMAGE_EXTS]
    return next((c for c in cands if c.is_file()), None)


# ------------------------------------------------------------------ libreria senza fonti
# id degli episodi nati dal .nfo: un intervallo tutto loro (db.NFO_EPISODE_BASE), sostituiti dagli id veri se
# poi arriva una fonte (upsert_episode tiene la riga per serie, stagione e numero)
STATI = {"continuing": "returning series", "ended": "ended", "canceled": "canceled", "cancelled": "canceled"}


def _digits(x) -> int | None:
    return int(x) if str(x or "").isdigit() else None


def _sheet(db, kind: str, rid: int, lang: str, info: dict, title: str, poster: str | None) -> None:
    """La scheda del titolo (trama, generi, durata, voto) salvata come se venisse da una fonte: si apre anche
    senza Trakt né TMDB. Se una fonte ha già scritto la sua, resta quella."""
    import json
    import time
    key = f"scheda:{kind}:{rid}:{lang}"
    if db.conn.execute("SELECT 1 FROM meta_cache WHERE key = ?", (key,)).fetchone():
        return
    i = info.get("ids") or {}
    local = info.get("titolo") or ""
    s = {"id": rid, "slug": None, "title": title, "year": info.get("anno"), "overview": info.get("trama") or "",
         "tmdb": _digits(i.get("tmdb")), "tvdb": _digits(i.get("tvdb")), "imdb": i.get("imdb"),
         "poster": poster, "fanart": None, "status": STATI.get((info.get("stato") or "").lower()),
         "certification": info.get("eta"), "rating": info.get("voto"), "votes": None,
         "released" if kind == "movies" else "first_aired": info.get("uscita"),
         "genres": [g.lower() for g in info.get("generi") or []], "runtime": info.get("durata"),
         "tagline": info.get("slogan") or None, "trailer": None, "aired_episodes": None,
         "local_title": "" if local == title else local, "local_overview": "", "releases": [],
         "fonte": "file .nfo", "url": ""}
    db.conn.execute("INSERT OR REPLACE INTO meta_cache (key, saved, value) VALUES (?, ?, ?)",
                    (key, time.time(), json.dumps(s, ensure_ascii=False)))


def _episodes_from_files(db, show_id: int, folder: Path) -> int:
    """Gli episodi che hai su disco (nome SxxEyy o cartella Season xx), con titolo e data dal loro .nfo."""
    from castarr.scanner import VIDEO_EXTS, parse_episode, parse_in_season_dir
    n = 0
    try:
        files = sorted(f for f in folder.rglob("*") if f.is_file() and f.suffix.lower() in VIDEO_EXTS and not f.name.startswith("."))
    except OSError:
        return 0
    for f in files:
        parsed = parse_episode(f.name) or parse_in_season_dir(f)
        if not parsed:
            continue
        ep_nfo = read(f.with_suffix(".nfo")) if f.with_suffix(".nfo").is_file() else None
        for number in parsed.episodes:
            row = db.episode_by_alias(show_id, parsed.season, number)
            if row is None:                      # solo quelli che mancano: gli altri sono di una fonte
                db.upsert_episode({"id": db.new_nfo_episode_id(), "show_id": show_id,
                                   "season": parsed.season, "number": number,
                                   "title": (ep_nfo or {}).get("titolo") if len(parsed.episodes) == 1 else None,
                                   "first_aired": ((ep_nfo or {}).get("uscita") or None) and f"{ep_nfo['uscita']}T00:00:00Z"})
                row = db.episode(show_id, parsed.season, number)
                n += 1
            if row is not None and not row["file_path"]:
                db.set_episode_file(row["id"], str(f).replace("\\", "/"))
    return n


def build(db, settings) -> dict:
    """Senza fonti di dati: film e serie dai .nfo delle cartelle che nessun titolo ha ancora preso, più gli
    episodi nuovi delle serie che ci sono. Servono gli id TMDB (film) o TMDB/TheTVDB (serie) nel .nfo."""
    from castarr import unmatched
    lang = settings.lingua_mia
    out = {"film": 0, "serie": 0, "episodi": 0, "senza_id": 0}
    for v in unmatched.find(db, settings):
        if v.get("titolo"):
            continue                              # cartella di un titolo che c'è già, o sua copia
        entry, tipo = Path(v["percorso"]), v["tipo"]
        info = identity(entry, tipo)
        if not info:
            continue
        rid = pinakes_id(tipo, info)
        if rid is None:
            out["senza_id"] += 1
            continue
        table, kind = ("movies", "movies") if tipo == "film" else ("shows", "shows")
        if (db.movie(rid) if tipo == "film" else db.show(rid)) is not None:
            continue                              # c'è già (un'altra copia): lo dice «Da abbinare»
        i = info["ids"]
        title = info.get("titolo_originale") or info.get("titolo") or v["nome"]
        folder = entry if entry.is_dir() else entry.parent
        video = Path(v["video"]) if v.get("video") else None
        poster = f"/locandina/{tipo}/{rid}" if image(folder if entry.is_dir() else entry.parent, video) else None
        row = {"id": rid, "title": title, "year": info.get("anno") or v.get("anno"), "tmdb": _digits(i.get("tmdb")),
               "imdb": i.get("imdb"), "poster": poster, "rating": info.get("voto"), "certification": info.get("eta"),
               "genres": [g.lower() for g in info.get("generi") or []]}
        if tipo == "film":
            db.upsert_movie({**row, "released": info.get("uscita")})
            if entry.is_dir():
                db.set_movie_path(rid, v["percorso"])
            db.set_movie_file(rid, v["video"])
            db.set_movie_monitored(rid, False)    # c'è già, e senza fonte non si cerca niente
            out["film"] += 1
        else:
            db.upsert_show({**row, "tvdb": _digits(i.get("tvdb")), "status": STATI.get((info.get("stato") or "").lower())})
            db.set_show_monitored(rid, False)     # senza fonte non si sa cosa manca: non si cerca niente
            if entry.is_dir():
                db.set_show_path(rid, v["percorso"])
            out["episodi"] += _episodes_from_files(db, rid, folder)
            out["serie"] += 1
        local = info.get("titolo") or ""
        db.set_title_local(table, rid, "" if local == title else local)
        _sheet(db, kind, rid, lang, info, title, poster)
    # le serie che ci sono già: gli episodi arrivati dopo (senza fonte nessuno li aggiungerebbe)
    for s in db.shows():
        if s["path"] and Path(s["path"]).is_dir():
            out["episodi"] += _episodes_from_files(db, s["id"], Path(s["path"]))
    db.commit()
    return out


def poster_file(db, tipo: str, rid: int, fanart: bool = False) -> Path | None:
    """La locandina locale di un titolo della libreria (per /locandina/...)."""
    row = db.movie(rid) if tipo == "film" else db.show(rid)
    if row is None:
        return None
    video = Path(row["file_path"]) if tipo == "film" and row["file_path"] else None
    folder = Path(row["path"]) if row["path"] else (video.parent if video else None)
    return image(folder, video, fanart) if folder else None
