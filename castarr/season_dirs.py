"""Stagioni sdoppiate: «Stagione 1» e «Season 01» nella stessa serie diventano una cartella sola.

Si tiene la cartella con più file; gli altri file ci vengono spostati (video, sottotitoli,
.nfo, miniature) e il database viene aggiornato (file degli episodi, e i plugin che citano i percorsi
con l'aggancio «file.spostato»). Un file con lo stesso nome già presente non viene sovrascritto: resta dov'è ed è
segnalato. Le cartelle rimaste vuote vengono tolte.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from castarr.db import Database
from castarr.importer import season_number


def _p(path) -> str:
    return str(path).replace("\\", "/")


def _files(d: Path) -> list[Path]:
    try:
        return [f for f in d.iterdir() if f.is_file()]
    except OSError:
        return []


def find(roots: list[str]) -> list[dict]:
    """[{serie, stagione, tieni, unisci: [cartelle]}] per ogni stagione con più cartelle."""
    out = []
    for root in roots:
        try:
            shows = [d for d in Path(root).iterdir() if d.is_dir() and not d.name.startswith(".")]
        except OSError:
            continue
        for show in sorted(shows):
            by_season: dict[int, list[Path]] = {}
            try:
                for d in show.iterdir():
                    n = season_number(d.name) if d.is_dir() else None
                    if n is not None:
                        by_season.setdefault(n, []).append(d)
            except OSError:
                continue
            for n, dirs in sorted(by_season.items()):
                if len(dirs) < 2:
                    continue
                keep = max(dirs, key=lambda d: (len(_files(d)), d.name))
                out.append({"serie": _p(show), "stagione": n, "tieni": _p(keep),
                            "unisci": [_p(d) for d in dirs if d != keep],
                            "file": sum(len(_files(d)) for d in dirs if d != keep)})
    return out


def merge(db: Database, item: dict) -> dict:
    keep = Path(item["tieni"])
    moved, kept_apart = [], []
    for src_dir in map(Path, item["unisci"]):
        for f in _files(src_dir):
            dest = keep / f.name
            if dest.exists():
                kept_apart.append(_p(f))
                continue
            shutil.move(str(f), str(dest))
            moved.append((_p(f), _p(dest)))
        try:
            if not any(src_dir.iterdir()):
                src_dir.rmdir()
        except OSError:
            pass
    for old, new in moved:
        db.conn.execute("UPDATE episodes SET file_path = ? WHERE file_path = ?", (new, old))
        from castarr.plugins import REG
        for fn in REG.hooks("file.spostato"):
            fn(db, old, new)
    if moved:
        from castarr.db import now_iso
        for src_dir in item["unisci"]:
            db.conn.execute("INSERT INTO post_watch_log(quando, titolo, azione, da, a, esito) "
                            "VALUES(?, ?, 'stagione', ?, ?, 'ok')", (now_iso(), Path(item["serie"]).name, src_dir, item["tieni"]))
    db.commit()
    return {"spostati": len(moved), "rimasti": kept_apart}
