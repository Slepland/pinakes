"""File di identità accanto a fumetti e libri (issue #15).

In ogni cartella con albi o libri dai dati confermati (corretti a mano, dall'agente, da ComicVine,
Hardcover, ComicInfo o dai dati dell'epub) Pinakes scrive un piccolo «.pinakes.json»:

    {"pinakes": 1, "file": {"Dylan Dog 001.cbz": {"serie": "Dylan Dog", "numero": "1", ..., "letto": true}}}

Vale anche per gli archivi che non si possono riscrivere (cbr, pdf). Se il database va perso, o lo
scaffale si sposta su un altro Pinakes, la rilettura delle cartelle ritrova serie, numeri, correzioni e
stato di lettura. Si scrive solo quando qualcosa cambia (impronta del contenuto in kv «letture:identita»),
così i dischi lenti non si rileggono a ogni giro.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

NAME = ".pinakes.json"
DATA = ("serie", "edizione", "numero", "ordine", "titolo", "autore", "editore", "anno", "lingua", "fonte")
STATE = ("letto", "pagina_letta", "voto")
CONFERMATI = ("manuale", "agente", "comicvine", "hardcover", "comicinfo", "epub")
KV = "letture:identita"


def _entry(r) -> dict:
    e = {k: r[k] for k in DATA if r[k] not in (None, "")}
    e.update({k: r[k] for k in STATE if r[k]})
    return e


def export(db, settings=None, categoria: str | None = None, folders: set[str] | None = None) -> int:
    """Scrive i file di identità che sono cambiati. Restituisce quanti ne ha scritti."""
    if settings is not None and not getattr(settings, "letture_file_identita", True):
        return 0
    sql, args = "SELECT * FROM letture", []
    if categoria:
        sql, args = sql + " WHERE categoria = ?", [categoria]
    by: dict[str, dict] = {}
    for r in db.conn.execute(sql, args):
        if r["fonte"] not in CONFERMATI and not r["letto"] and not r["pagina_letta"] and not r["voto"]:
            continue
        p = Path(r["path"])
        if folders is not None and str(p.parent) not in folders:
            continue
        by.setdefault(str(p.parent), {})[p.name] = _entry(r)
    done = db.get_json(KV) or {}
    written = 0
    for folder, files in by.items():
        body = json.dumps({"pinakes": 1, "file": dict(sorted(files.items()))}, ensure_ascii=False, indent=1, sort_keys=True)
        h = hashlib.sha1(body.encode()).hexdigest()
        if done.get(folder) == h:
            continue
        target = Path(folder) / NAME
        tmp = target.with_name(NAME + ".tmp")
        try:
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            continue                              # disco in sola lettura o spento: si riprova al prossimo giro
        done[folder] = h
        written += 1
    db.set_json(KV, done)
    return written


class Reader:
    """Legge i file di identità durante la rilettura delle cartelle (una volta per cartella)."""

    def __init__(self):
        self._cache: dict[str, dict] = {}

    def lookup(self, path: Path) -> dict | None:
        folder = str(path.parent)
        if folder not in self._cache:
            try:
                data = json.loads((path.parent / NAME).read_text(encoding="utf-8"))
                self._cache[folder] = data.get("file") or {} if isinstance(data, dict) else {}
            except (OSError, ValueError):
                self._cache[folder] = {}
        e = self._cache[folder].get(path.name)
        return e if isinstance(e, dict) else None


def merge(info: dict, entry: dict) -> dict:
    """I dati confermati del file di identità vincono su quelli ricavati dal nome."""
    out = dict(info)
    for k in DATA:
        if entry.get(k) not in (None, ""):
            out[k] = entry[k]
    if not entry.get("fonte"):
        out["fonte"] = "manuale"
    return out
