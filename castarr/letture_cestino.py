"""Cestino di fumetti e libri (issue #14).

«Togli» non cancella: il file va in <cartella del catalogo>/.pinakes-cestino/<quando>/<stesso percorso>,
sullo stesso disco (spostamento istantaneo, niente copie fra NAS). La riga del catalogo si toglie ma
resta salvata nel cestino, così «Ripristina» rimette file e dati (letto, pagina, voto, correzioni).
Dopo i giorni scelti (letture_cestino_giorni, 30) il cestino si svuota da solo, a ogni giro del ciclo.
La rilettura delle cartelle salta le cartelle che iniziano con «.», quindi il cestino non torna in catalogo.
"""

from __future__ import annotations

import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

KEY = "letture:cestino"
DIR = ".pinakes-cestino"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def items(db) -> list[dict]:
    return db.get_json(KEY) or []


def _save(db, lst) -> None:
    db.set_json(KEY, lst)
    db.commit()


def _root_of(settings, path: Path) -> Path:
    from castarr import categories
    roots = sorted((Path(f) for c in categories.all_categories(settings) if c.get("tipo") in ("fumetti", "libri")
                    for f in categories.folders(c)), key=lambda p: -len(str(p)))
    return next((r for r in roots if r in path.parents), path.parent)


def trash(db, settings, ids: list[int]) -> dict:
    lst, done, errors = items(db), 0, []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for lid in ids:
        row = db.conn.execute("SELECT * FROM letture WHERE id = ?", (int(lid),)).fetchone()
        if row is None:
            continue
        src = Path(row["path"])
        root = _root_of(settings, src)
        try:
            rel = src.relative_to(root)
        except ValueError:
            rel = Path(src.name)
        dest = root / DIR / stamp / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.move(str(src), str(dest))
        except OSError as e:
            errors.append(f"{src.name}: {e}")
            continue
        size = dest.stat().st_size if dest.exists() else 0
        lst.append({"id": f"{stamp}-{row['id']}", "nome": src.name, "da": str(src), "a": str(dest), "quando": _now(),
                    "byte": size, "riga": {k: row[k] for k in row.keys()}})
        db.conn.execute("DELETE FROM letture WHERE id = ?", (row["id"],))
        done += 1
    _save(db, lst)
    return {"nel_cestino": done, "errori": errors}


def restore(db, voce: str) -> dict:
    lst = items(db)
    e = next((x for x in lst if x["id"] == voce), None)
    if e is None:
        raise ValueError("non è nel cestino")
    src, dest = Path(e["a"]), Path(e["da"])
    if dest.exists():
        raise ValueError(f"al suo posto c'è già un file: {dest.name}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    row = dict(e["riga"])
    cols = ", ".join(row)
    db.conn.execute(f"INSERT OR REPLACE INTO letture ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    _save(db, [x for x in lst if x["id"] != voce])
    _prune(src.parent)
    return {"ripristinato": dest.name}


def _prune(folder: Path) -> None:
    while DIR in folder.parts:
        try:
            if any(folder.iterdir()):
                return
            folder.rmdir()
        except OSError:
            return
        if folder.name == DIR:
            return
        folder = folder.parent


def delete(db, voce: str | None = None, older_than_days: int | None = None) -> dict:
    """Elimina per sempre una voce, quelle più vecchie di N giorni, o tutto (voce e giorni None)."""
    lst, keep, gone, freed = items(db), [], 0, 0
    limit = time.time() - older_than_days * 86400 if older_than_days is not None else None
    for e in lst:
        old = datetime.fromisoformat(e["quando"]).timestamp() < limit if limit is not None else True
        if (voce is not None and e["id"] != voce) or (voce is None and not old):
            keep.append(e)
            continue
        p = Path(e["a"])
        try:
            if p.exists():
                freed += p.stat().st_size
                p.unlink()
            _prune(p.parent)
        except OSError:
            keep.append(e)
            continue
        gone += 1
    _save(db, keep)
    return {"eliminati": gone, "byte": freed}


def purge(db, settings) -> dict:
    days = int(getattr(settings, "letture_cestino_giorni", 30) or 0)
    return delete(db, older_than_days=days) if days > 0 else {"eliminati": 0, "byte": 0}
