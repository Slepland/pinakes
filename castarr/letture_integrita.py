"""Controllo dell'integrità di fumetti e libri (issue #9).

- .cbz/.zip/.epub: si rilegge tutto l'archivio verificando il CRC di ogni file (zipfile.testzip).
- .cbr/.rar/.cb7/.7z (o cbz che in realtà sono rar): bsdtar estrae tutto senza scrivere niente; un errore
  di lettura o di CRC lo fa fallire.
- .pdf: l'intestazione «%PDF» e la fine «%%EOF» (un pdf troncato a metà non ce l'ha).
- .azw3/.mobi: l'intestazione «BOOKMOBI».

L'ultimo controllo di ogni catalogo resta in kv «letture:integrita:<scaffale>».
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

ZIPS = {".cbz", ".zip", ".epub"}
ARCHIVES = {".cbr", ".rar", ".cb7", ".7z"}


def check(path: str | Path) -> str | None:
    """None se il file è sano, altrimenti il problema in parole semplici."""
    p = Path(path)
    if not p.is_file():
        return "il file non c'è più"
    try:
        if p.stat().st_size == 0:
            return "il file è vuoto"
    except OSError as e:
        return f"non leggibile: {e}"
    ext = p.suffix.lower()
    if ext in ZIPS:
        try:
            with zipfile.ZipFile(p) as z:
                bad = z.testzip()
            return f"archivio rovinato: «{bad}» non corrisponde al suo CRC" if bad else None
        except zipfile.BadZipFile:
            if ext == ".epub":
                return "non è un epub valido (archivio zip rovinato)"
            return _bsdtar(p) or None          # un cbz che in realtà è un rar
        except (OSError, RuntimeError, EOFError, zlib.error, ValueError) as e:
            return f"archivio rovinato: {e}"
    if ext in ARCHIVES:
        return _bsdtar(p)
    if ext == ".pdf":
        try:
            with p.open("rb") as f:
                head = f.read(1024)
                f.seek(max(0, p.stat().st_size - 2048))
                tail = f.read()
        except OSError as e:
            return f"non leggibile: {e}"
        if b"%PDF" not in head:
            return "non è un pdf (manca l'intestazione)"
        if b"%%EOF" not in tail:
            return "pdf troncato (manca la fine del file)"
        return None
    if ext in (".azw3", ".mobi", ".azw"):
        try:
            with p.open("rb") as f:
                head = f.read(80)
        except OSError as e:
            return f"non leggibile: {e}"
        return None if head[60:68] == b"BOOKMOBI" else "non è un libro Kindle valido"
    return None


def _bsdtar(p: Path) -> str | None:
    tar = shutil.which("bsdtar")
    if not tar:
        return None                            # senza strumento non si giudica
    try:
        r = subprocess.run([tar, "-xOf", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
    except subprocess.TimeoutExpired:
        return "troppo lento da leggere (oltre 15 minuti)"
    except OSError as e:
        return f"non leggibile: {e}"
    if r.returncode != 0:
        return "archivio rovinato: " + (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["errore di lettura"])[-1][:200]
    return None


def key(categoria: str) -> str:
    return f"letture:integrita:{categoria}"


def run(db, categoria: str, ids: list[int] | None = None, progress=lambda m: None) -> dict:
    sql, args = "SELECT id, path FROM letture WHERE categoria = ?", [categoria]
    if ids:
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        args += list(ids)
    rows = db.conn.execute(sql + " ORDER BY path", args).fetchall()
    broken = []
    for i, r in enumerate(rows, 1):
        progress(f"controllo {i}/{len(rows)}: {Path(r['path']).name}")
        err = check(r["path"])
        if err:
            broken.append({"id": r["id"], "file": Path(r["path"]).name, "cartella": str(Path(r["path"]).parent), "errore": err})
    out = {"quando": datetime.now(timezone.utc).isoformat(timespec="seconds"), "controllati": len(rows), "guasti": broken}
    if not ids:
        db.set_json(key(categoria), out)
    return out


def last(db, categoria: str) -> dict | None:
    return db.get_json(key(categoria))
