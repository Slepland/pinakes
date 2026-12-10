"""L'identità di un titolo scritta accanto ai suoi file (issue #66).

Dopo un abbinamento l'identità non resta solo nel database: Pinakes scrive un .nfo nel formato di Jellyfin
(che è quello di Kodi), così la ritrova da solo dopo una reinstallazione e la capisce qualsiasi lettore di
libreria.

- Serie: tvshow.nfo nella cartella della serie. Film in cartella: movie.nfo. Film sciolto: <nome del file>.nfo.
- Solo titolo, anno e id (TheTVDB, TMDB, IMDb), come <uniqueid type="..."> e come <tvdbid>, <tmdbid>, <imdbid>.
- Un .nfo che c'è già non si sovrascrive: se ha già gli id non si tocca, se non li ha si aggiungono solo quelli.
  Si riscrive solo un .nfo scritto da Pinakes (ha il segno MARK), per esempio dopo «Riabbina».
- Cartella non scrivibile (un archivio in sola lettura): si salta, non è un errore.

Al contrario, auto_match abbina da solo le cartelle di «Da abbinare» che dicono chi sono (.nfo, id nel nome,
.plexmatch: vedi nfo.identity), cercando l'id nella fonte di dati.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from xml.sax.saxutils import escape

from castarr import nfo

log = logging.getLogger("castarr.identita")
MARK = "<!-- Pinakes: identità del titolo -->"
KV_MISSES = "identita:non_trovati"          # {percorso: quando}: id che la fonte non conosce, si riprova dopo RETRY
RETRY = 3 * 86400
KINDS = ("tvdb", "tmdb", "imdb")


def target(entry: Path, tipo: str) -> Path:
    if entry.is_dir():
        return entry / ("tvshow.nfo" if tipo == "serie" else "movie.nfo")
    return entry.with_suffix(".nfo")


def _clean_ids(ids: dict) -> dict[str, str]:
    out = {}
    for k in KINDS:
        v = str(ids.get(k) or "").strip()
        if v and v not in ("0", "None") and (v.startswith("tt") if k == "imdb" else v.isdigit()):
            out[k] = v
    return out


def _tags(tipo: str, ids: dict[str, str]) -> list[str]:
    first = next(iter(ids))
    default = ' default="true"'
    lines = [f'  <uniqueid type="{k}"{default if k == first else ""}>{v}</uniqueid>' for k, v in ids.items()]
    for k, v in ids.items():
        tag = "imdb_id" if k == "imdb" and tipo == "serie" else f"{k}id"      # come li scrive Jellyfin
        lines.append(f"  <{tag}>{v}</{tag}>")
    return lines


def render(tipo: str, title: str, year, ids: dict[str, str]) -> str:
    root = "tvshow" if tipo == "serie" else "movie"
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', MARK, f"<{root}>",
             f"  <title>{escape(title or '')}</title>"]
    if year:
        lines.append(f"  <year>{int(year)}</year>")
    return "\n".join(lines + _tags(tipo, ids) + [f"</{root}>", ""])


def _save(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.pinakes-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write(entry: Path, tipo: str, title: str, year, ids: dict) -> str:
    """Scrive l'identità accanto ai file. Ritorna: scritto | aggiornato | completato | presente | senza_id |
    non_valido (un .nfo d'altri che non si capisce: non si tocca) | non_scrivibile."""
    ids = _clean_ids(ids)
    if not ids:
        return "senza_id"
    path = target(entry, tipo)
    try:
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            if MARK in text:                                   # l'ha scritto Pinakes: si può aggiornare
                new = render(tipo, title, year, ids)
                if new == text:
                    return "presente"
                _save(path, new)
                return "aggiornato"
            have = (nfo.read(path) or {}).get("ids") or {}
            if any(have.get(k) for k in KINDS):
                return "presente"                              # di un altro programma, con gli id: non si tocca
            root = "tvshow" if tipo == "serie" else "movie"
            end = text.rfind(f"</{root}>")
            if end < 0:
                return "non_valido"
            _save(path, text[:end] + "\n".join(_tags(tipo, ids)) + "\n" + text[end:])
            return "completato"
        _save(path, render(tipo, title, year, ids))
        return "scritto"
    except OSError as e:
        log.info("identità non scritta in %s: %s", path, e)
        return "non_scrivibile"


def _entry(db, tipo: str, rid: int) -> tuple[Path | None, dict | None]:
    row = db.show(rid) if tipo == "serie" else db.movie(rid)
    if row is None:
        return None, None
    if row["path"] and Path(row["path"]).is_dir():
        return Path(row["path"]), row
    if tipo == "film" and row["file_path"] and Path(row["file_path"]).is_file():
        return Path(row["file_path"]), row
    return None, row


def for_title(db, tipo: str, rid: int) -> str:
    entry, row = _entry(db, tipo, rid)
    if entry is None:
        return "senza_cartella"
    ids = {"tmdb": row["tmdb"], "imdb": row["imdb"], "tvdb": row["tvdb"] if tipo == "serie" else None}
    return write(entry, tipo, row["title"], row["year"], ids)


def after_match(db, settings, tipo: str, rid: int) -> str | None:
    """Dopo un abbinamento riuscito. Non fa mai fallire chi la chiama."""
    if not getattr(settings, "scrivi_identita", True):
        return None
    try:
        return for_title(db, tipo, rid)
    except Exception as e:  # noqa: BLE001
        log.warning("identità di %s %s: %s", tipo, rid, e)
        return None


def write_all(db, progress=lambda m: None) -> dict:
    """Una tantum: l'identità per tutto quello che è già abbinato. Non tocca i .nfo che hanno già gli id."""
    out: dict[str, int] = {}
    rows = [("serie", r["id"], r["title"]) for r in db.conn.execute("SELECT id, title FROM shows WHERE path IS NOT NULL")]
    rows += [("film", r["id"], r["title"]) for r in db.conn.execute(
        "SELECT id, title FROM movies WHERE path IS NOT NULL OR file_path IS NOT NULL")]
    for i, (tipo, rid, title) in enumerate(rows):
        progress(f"{i + 1}/{len(rows)} {title}")
        st = for_title(db, tipo, rid)
        out[st] = out.get(st, 0) + 1
    return out


def _tmdb_only(db, meta, tmdb_id) -> dict | None:
    """Un film collegato da TMDB perché Trakt non l'ha: si ritrova con l'id TMDB del .nfo (già in Pinakes o
    preso da TMDB). None se non c'è TMDB o non lo trova."""
    try:
        tmdb_id = int(tmdb_id)
    except (TypeError, ValueError):
        return None
    row = db.conn.execute("SELECT id, title FROM movies WHERE tmdb = ? ORDER BY id > 0 DESC LIMIT 1", (tmdb_id,)).fetchone()
    if row:
        return {"id": row["id"], "title": row["title"]}
    tmdb = getattr(meta, "tmdb", None)
    if tmdb is None:
        return None
    from castarr import library
    try:
        rid = library.add_movie_tmdb(db, tmdb, tmdb_id)
    except Exception:  # noqa: BLE001 - TMDB non lo trova o non risponde: si riprova fra qualche giorno
        return None
    return {"id": rid, "title": db.movie(rid)["title"]}


def auto_match(db, meta, settings, limit: int = 40, progress=lambda m: None, voci: list | None = None) -> dict:
    """Le cartelle di «Da abbinare» che dicono chi sono (.nfo, id nel nome, .plexmatch) si abbinano da sole.
    Un doppione (il titolo ha già i suoi file altrove) resta lì: si sceglie a mano quale copia tenere.
    voci: l'elenco di «Da abbinare» se c'è già (il ciclo usa quello in cache: scorrere le cartelle è lento)."""
    from castarr import unmatched
    out = {"abbinati": 0, "doppioni": 0, "non_trovati": 0, "errori": []}
    misses = {p: t for p, t in (db.get_json(KV_MISSES) or {}).items() if time.time() - t < RETRY}
    todo = [v for v in (unmatched.find(db, settings) if voci is None else voci)
            if not v.get("titolo") and (v.get("nfo") or {}).get("ids") and v["percorso"] not in misses]
    for v in todo[:limit]:
        if not Path(v["percorso"]).exists():
            continue
        tipo, ids = v["tipo"], v["nfo"]["ids"]
        kind = "movie" if tipo == "film" else "show"
        hit = None
        for id_type in ("tmdb", "tvdb", "imdb"):
            if not ids.get(id_type) or (id_type == "tvdb" and tipo == "film"):
                continue
            try:
                hit = meta.lookup(kind, id_type, ids[id_type])
            except Exception:  # noqa: BLE001 - la fonte non lo trova o non risponde: si prova con l'id dopo
                hit = None
            if hit and hit.get("id"):
                break
            hit = None
        if not hit and tipo == "film" and ids.get("tmdb"):
            hit = _tmdb_only(db, meta, ids["tmdb"])      # un film che su Trakt non c'è (spettacoli teatrali...)
        if not hit:
            out["non_trovati"] += 1
            misses[v["percorso"]] = time.time()
            continue
        if unmatched.conflict(db, settings, v["percorso"], tipo, int(hit["id"])):
            out["doppioni"] += 1
            continue
        progress(f"{Path(v['percorso']).name} → {hit.get('title')}")
        try:
            unmatched.link(db, meta, settings, v["percorso"], tipo, int(hit["id"]))
            out["abbinati"] += 1
        except Exception as e:  # noqa: BLE001
            out["errori"].append(f"{Path(v['percorso']).name}: {e}")
    db.set_json(KV_MISSES, misses)
    db.commit()
    return out

