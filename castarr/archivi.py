"""Archivio per catalogo: ogni catalogo può avere la sua cartella di archivio.

Una coppia (principale, archivio) dice: un file sotto «principale» si archivia sotto «archivio» con
lo stesso percorso relativo. Senza cartella principale le coppie vengono dai cataloghi che hanno una
cartella di archivio (campo «archivio»).

Con la cartella principale (issue #43, cartelle.py) le coppie sono semplicemente (principale, archivio) per ogni
archivio dell'elenco: tutti ripetono la stessa alberatura, e le regole scelgono in quale va un file.
"""

from __future__ import annotations

import os
from pathlib import Path


def _p(x) -> str:
    return str(x).replace("\\", "/").rstrip("/")


def _under(path, folder) -> bool:
    p, f = _p(path), _p(folder)
    return p == f or p.startswith(f + "/")


def pairs(settings) -> list[tuple[str, str]]:
    if getattr(settings, "cartella_principale", None):      # issue #43: ogni archivio ripete la cartella principale
        main = _p(settings.cartella_principale)
        out = []
        for a in settings.archivi:
            if not a.get("cataloghi"):
                out.append((main, _p(a["percorso"])))
                continue
            for c in settings.categorie or ():                # solo per alcuni cataloghi: le loro cartelle
                if c["nome"] in a["cataloghi"] and _under(c["cartella"], main):
                    out.append((_p(c["cartella"]), _p(a["percorso"]) + "/" + _p(c["cartella"])[len(main):].lstrip("/")))
        return list(dict.fromkeys(out))
    out = []
    for c in settings.categorie or ():
        for f in (c.get("cartella"), *(c.get("altre_cartelle") or ())):
            if not f:
                continue
            a = c.get("archivio") if f == c.get("cartella") else None
            if a and not _under(f, a):
                out.append((_p(f), _p(a)))
    return list(dict.fromkeys(out))


def roots(settings) -> list[str]:
    """Le cartelle di archivio (per scandirle e per sapere se un file è archiviato)."""
    return list(dict.fromkeys(a for _, a in pairs(settings)))


def path_of(settings, nome: str | None) -> str | None:
    """Il percorso di un archivio dal suo nome (modello con la cartella principale)."""
    a = next((a for a in getattr(settings, "archivi", ()) or () if a["nome"] == nome), None)
    return _p(a["percorso"]) if a else None


def name_of(settings, path: str) -> str | None:
    """Il nome dell'archivio in cui sta un percorso (o None)."""
    return next((a["nome"] for a in getattr(settings, "archivi", ()) or () if _under(path, a["percorso"])), None)


def target(settings, path: str, archivio: str | None = None) -> Path | None:
    """Dove va archiviato un file (None se è già in archivio o fuori dalle cartelle con archivio).
    archivio: il nome dell'archivio scelto da una regola; senza, il primo."""
    if in_archive(settings, path):
        return None
    dest = path_of(settings, archivio) if archivio else None
    cands = [(m, a) for m, a in pairs(settings) if _under(path, m) and (dest is None or _under(a, dest))]
    best = max(cands, key=lambda x: len(x[0]), default=None)
    if not best:
        return None
    m, a = best
    rel = _p(path)[len(m):].lstrip("/")
    return Path(a) / rel


def is_archive_path(settings, path: str) -> bool:
    """La cartella o il file sta in una cartella di archivio (lei compresa)."""
    return any(_under(path, a) for a in roots(settings))


def in_archive(settings, path: str) -> bool:
    return any(_under(path, a) and _p(path) != a for a in roots(settings))


def to_main(settings, path: str) -> str:
    """Il percorso equivalente nella cartella principale di un file archiviato (o lo stesso)."""
    best = max(((m, a) for m, a in pairs(settings) if _under(path, a)), key=lambda x: len(x[1]), default=None)
    if not best:
        return path
    m, a = best
    rel = _p(path)[len(a):].lstrip("/")
    return _p(Path(m) / rel) if rel else m


def ready(settings, path: str | None = None, archivio: str | None = None) -> bool:
    """La cartella di archivio (quella del file, o almeno una) è accesa e scrivibile?"""
    if archivio and path_of(settings, archivio):
        from castarr.cartelle import archive_ready
        return archive_ready(path_of(settings, archivio))
    if path:
        t = target(settings, path)
        candidates = [a for _, a in pairs(settings) if t is not None and _under(t, a)] or \
                     [a for a in roots(settings) if _under(path, a)]
    else:
        candidates = roots(settings)
    from castarr.cartelle import _network_mount, archive_ready
    for a in candidates:
        base = name_of(settings, a)
        if base is not None:                                  # un archivio dell'elenco: vale il suo stato
            if archive_ready(path_of(settings, base)):
                return True
            continue
        root = Path(a)                                        # vecchio modello: la cartella di archivio del catalogo
        try:
            mount = _network_mount(a)
            if mount is not None and not os.path.ismount(mount):
                continue
            if root.is_dir() and os.access(root, os.W_OK) and (any(root.iterdir()) or any(root.parent.iterdir())):
                return True
        except OSError:
            continue
    return False
