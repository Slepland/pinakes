"""Cataloghi di serie e film: ognuno ha una cartella, dove finiscono i titoli nuovi.

    scaffali:
      - {nome: Serie TV, tipo: serie, cartella: /library/Serie Tv, predefinita: true}
      - {nome: Cartoni e anime, tipo: serie, cartella: /library/Cartoon And Anime, generi: [anime, animation]}
      - {nome: Film, tipo: film, cartella: /library/Film, predefinita: true}
      - {nome: Ragazzi, tipo: film, cartella: /library/Kids, generi: [animation, children]}
      - {nome: Teatro, tipo: film, cartella: /library/Teatro, parole: [stand-up, one man show]}

Il catalogo di un titolo è, in ordine: quella scelta a mano; quella della cartella in cui
il titolo sta già; la prima con una parola chiave nel titolo (Trakt non ha un genere per gli
spettacoli teatrali o di stand-up: «one man show», il nome di un comico...); la prima
con un genere Trakt in comune; la predefinita del suo tipo.
Senza cataloghi configurati valgono cartella_serie e cartella_film (#33: nessun catalogo in più
deciso da Pinakes: quelli speciali li crea chi li vuole).
"""

from __future__ import annotations

import json
import os
import shutil
from functools import lru_cache
from pathlib import Path

from castarr.config import Settings
from castarr.db import Database

KINDS = {"serie": "shows", "film": "movies"}


def folders(c: dict) -> list[str]:
    """Le cartelle di un catalogo: la principale (dove vanno i titoli nuovi) e le altre."""
    return list(dict.fromkeys(f for f in (c.get("cartella"), *(c.get("altre_cartelle") or ())) if f))


def all_categories(settings: Settings) -> list[dict]:
    if settings.categorie:
        return [dict(c) for c in settings.categorie]
    out = []
    if settings.cartella_serie:
        out.append({"nome": "Serie TV", "tipo": "serie", "cartella": settings.cartella_serie, "predefinita": True})
    if settings.cartella_film:
        out.append({"nome": "Film", "tipo": "film", "cartella": settings.cartella_film, "predefinita": True})
    return out


def _has_word(text: str, word: str) -> bool:
    from castarr.scanner import norm
    t, w = f" {norm(text)} ", f" {norm(word)} "
    return w.strip() != "" and w in t


def _by_words(cats: list[dict], row) -> dict | None:
    texts = []
    for key in ("title", "title_local", "path"):
        try:
            v = row[key]
        except (IndexError, KeyError):
            v = None
        if v:
            texts.append(Path(v).name if key == "path" else v)
    for c in cats:
        if any(_has_word(t, w) for w in c.get("parole") or [] for t in texts):
            return c
    return None


@lru_cache(maxsize=8192)
def _norm(path: str) -> str:
    return str(Path(path))


def _under(path: str, folder: str) -> bool:
    """path è folder o sta dentro folder (come Path, ma con le stringhe: la libreria lo chiede per ogni titolo)."""
    p, f = _norm(str(path)), _norm(str(folder))
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


def _genres(row) -> list[str]:
    try:
        raw = row["genres"]
    except (IndexError, KeyError):
        return []
    try:
        return [g.lower() for g in json.loads(raw or "[]")]
    except ValueError:
        return []


def of(settings: Settings, tipo: str, row) -> tuple[dict | None, str]:
    """(catalogo, perché): scelta | cartella | generi | predefinita."""
    cats = [c for c in all_categories(settings) if c["tipo"] == tipo]
    try:
        chosen = row["category"]
    except (IndexError, KeyError):
        chosen = None
    if chosen:
        hit = next((c for c in cats if c["nome"] == chosen), None)
        if hit:
            return hit, "scelta"
    try:
        path = row["path"]
    except (IndexError, KeyError):
        path = None
    if path:
        # titolo archiviato: conta la cartella equivalente nella cartella principale del suo catalogo
        from castarr import archivi
        path = archivi.to_main(settings, path)
    if path:
        hits = sorted(((c, f) for c in cats for f in folders(c) if _under(path, f)), key=lambda cf: -len(cf[1]))
        if hits:
            return hits[0][0], "cartella"
    hit = _by_words(cats, row)
    if hit:
        return hit, "parole"
    genres = set(_genres(row))
    for c in cats:
        if genres & {g.lower() for g in c.get("generi") or []}:
            return c, "generi"
    default = next((c for c in cats if c.get("predefinita")), cats[0] if cats else None)
    return default, "predefinita"


def folder_for_new(settings: Settings, tipo: str, row) -> Path | None:
    cat, _ = of(settings, tipo, row)
    if not cat:
        return None
    from castarr.cartelle import level_dirs          # alberatura del catalogo (issue #43): iniziale, anno...
    return Path(cat["cartella"]).joinpath(*level_dirs(cat, row))


def set_category(db: Database, settings: Settings, tipo: str, rid: int, nome: str | None,
                 move: bool = False) -> dict:
    """Cambia il catalogo di un titolo. Senza file: i prossimi vanno nella nuova cartella.
    Con file e move=True: sposta la cartella del titolo nella nuovo catalogo."""
    table = KINDS[tipo]
    row = db.conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise KeyError(tipo)
    cats = {c["nome"]: c for c in all_categories(settings) if c["tipo"] == tipo}
    if nome is not None and nome not in cats:
        raise ValueError(f"catalogo sconosciuto: {nome}")
    db.conn.execute(f"UPDATE {table} SET category = ? WHERE id = ?", (nome, rid))
    files = _files(db, tipo, rid)
    result = {"spostati": 0, "cartella": row["path"]}
    target_root = Path(cats[nome]["cartella"]) if nome else None
    if row["path"] and target_root and not _under(row["path"], str(target_root)):
        if not files:
            db.conn.execute(f"UPDATE {table} SET path = NULL WHERE id = ?", (rid,))
            result["cartella"] = None
        elif move:
            src = Path(row["path"])
            dst = _destination(settings, cats[nome], row, src)
            if dst.exists():
                raise ValueError(f"esiste già {dst}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            db.conn.execute(f"UPDATE {table} SET path = ? WHERE id = ?", (str(dst), rid))
            for fid, fpath in files:
                new = str(dst / Path(fpath).relative_to(src)) if _under(fpath, str(src)) else fpath
                db.conn.execute(f"UPDATE {'episodes' if tipo == 'serie' else 'movies'} SET file_path = ? WHERE id = ?",
                                (new, fid))
            result.update({"spostati": len(files), "cartella": str(dst), "da": str(src)})
            # nel registro delle azioni sulla libreria
            from castarr.db import now_iso
            db.conn.execute("INSERT INTO post_watch_log(quando, titolo, azione, da, a, esito) "
                            "VALUES(?, ?, 'scaffale', ?, ?, 'ok')", (now_iso(), row["title"], str(src), str(dst)))
    db.commit()
    return result


def _destination(settings: Settings, cat: dict, row, src: Path) -> Path:
    """Dove va la cartella del titolo nel nuovo catalogo, con la sua alberatura (iniziale, anno...). Un titolo
    archiviato resta in archivio: va nella cartella di archivio del nuovo catalogo (lo stesso NAS, se serve anche
    quel catalogo, altrimenti il suo); se il nuovo catalogo non ha archivio, nella sua cartella principale."""
    from castarr import archivi
    from castarr.cartelle import level_dirs
    main = Path(cat["cartella"]).joinpath(*level_dirs(cat, row)) / src.name
    if not archivi.is_archive_path(settings, str(src)):
        return main
    if not archivi.ready(settings, str(src)):
        raise ValueError("il NAS di archivio non è raggiungibile adesso: riprova quando è acceso")
    here = archivi.name_of(settings, str(src))
    dst = (archivi.target(settings, str(main), here) if here else None) or archivi.target(settings, str(main))
    if dst is not None and not archivi.ready(settings, str(main)):
        raise ValueError("l'archivio del nuovo catalogo non è raggiungibile adesso: riprova quando è acceso")
    return dst or main


def _files(db: Database, tipo: str, rid: int) -> list[tuple[int, str]]:
    if tipo == "serie":
        return [(r[0], r[1]) for r in db.conn.execute(
            "SELECT id, file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (rid,))]
    r = db.conn.execute("SELECT id, file_path FROM movies WHERE id = ? AND file_path IS NOT NULL", (rid,)).fetchone()
    return [(r[0], r[1])] if r else []
