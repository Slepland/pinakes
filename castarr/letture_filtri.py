"""Filtri per serie e coda dei file nuovi da confermare (issue #16).

- filtri: per ogni serie, parole da includere o escludere nel nome del file (es. escludere «variant»,
  «preview»). Un file escluso non entra nel catalogo (resta sul disco). kv «letture:filtri»
  {"scaffale|serie": {"includi": [...], "escludi": [...]}}.
- coda: per i cataloghi con «chiedi conferma» (kv «letture:conferma» {scaffale: true}) i file nuovi non
  diventano albi da soli: restano in kv «letture:in_attesa:<scaffale>» finché non dici sì (uno o tutti).
  Quelli rifiutati si ricordano (kv «letture:rifiutati:<scaffale>») e non tornano in coda.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone

FILTRI = "letture:filtri"
CONFERMA = "letture:conferma"


def _norm(s: str) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()
    return re.sub(r"[\W_]+", " ", s).strip()


def _words(x) -> list[str]:
    if isinstance(x, str):
        x = re.split(r"[,;\n]+", x)
    return [w.strip() for w in x or [] if w and w.strip()][:30]


# ------------------------------------------------------------------ filtri

def filters(db, categoria: str) -> dict:
    return {k.partition("|")[2]: v for k, v in (db.get_json(FILTRI) or {}).items() if k.partition("|")[0] == categoria}


def set_filter(db, categoria: str, serie: str, includi=None, escludi=None) -> dict:
    if not serie:
        raise ValueError("manca la serie")
    data = db.get_json(FILTRI) or {}
    f = {"includi": _words(includi), "escludi": _words(escludi)}
    k = f"{categoria}|{serie}"
    if f["includi"] or f["escludi"]:
        data[k] = f
    else:
        data.pop(k, None)
    db.set_json(FILTRI, data)
    return f


class Filter:
    """Per la rilettura: dice se un file va escluso dalla sua serie."""

    def __init__(self, db, categoria: str):
        self.rules = filters(db, categoria)

    def excluded(self, filename: str, serie: str | None) -> bool:
        f = self.rules.get(serie or "")
        if not f:
            return False
        name = _norm(filename)
        if any(_norm(w) and _norm(w) in name for w in f.get("escludi") or []):
            return True
        inc = [_norm(w) for w in f.get("includi") or [] if _norm(w)]
        return bool(inc) and not any(w in name for w in inc)


# ------------------------------------------------------------------ coda da confermare

def asks(db, categoria: str) -> bool:
    return bool((db.get_json(CONFERMA) or {}).get(categoria))


def set_asks(db, categoria: str, on: bool) -> bool:
    data = db.get_json(CONFERMA) or {}
    if on:
        data[categoria] = True
    else:
        data.pop(categoria, None)
    db.set_json(CONFERMA, data)
    return bool(on)


def _qk(categoria: str) -> str:
    return f"letture:in_attesa:{categoria}"


def _rk(categoria: str) -> str:
    return f"letture:rifiutati:{categoria}"


def pending(db, categoria: str) -> list[dict]:
    return db.get_json(_qk(categoria)) or []


def rejected(db, categoria: str) -> set[str]:
    return set(db.get_json(_rk(categoria)) or [])


def enqueue(db, categoria: str, items: list[dict]) -> int:
    """items: [{path, tipo, info, size, mtime}]; quelli già in coda si aggiornano."""
    cur = {x["path"]: x for x in pending(db, categoria)}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for it in items:
        cur[it["path"]] = {**it, "quando": cur.get(it["path"], {}).get("quando") or now}
    db.set_json(_qk(categoria), sorted(cur.values(), key=lambda x: x["path"]))
    return len(cur)


def prune(db, categoria: str, keep: set[str]) -> None:
    """Toglie dalla coda i file che non ci sono più (keep = i percorsi visti nelle cartelle raggiungibili)."""
    cur = pending(db, categoria)
    new = [x for x in cur if x["path"] in keep]
    if len(new) != len(cur):
        db.set_json(_qk(categoria), new)


def decide(db, categoria: str, paths: list[str], accept: bool, insert) -> dict:
    """Sì: insert(item) mette il file nel catalogo. No: si ricorda e non torna in coda."""
    paths = set(paths)
    cur = pending(db, categoria)
    chosen = [x for x in cur if x["path"] in paths]
    if accept:
        for x in chosen:
            insert(x)
    else:
        rej = rejected(db, categoria) | {x["path"] for x in chosen}
        db.set_json(_rk(categoria), sorted(rej))
    db.set_json(_qk(categoria), [x for x in cur if x["path"] not in paths])
    db.commit()
    return {"accettati" if accept else "rifiutati": len(chosen), "in_attesa": len(cur) - len(chosen)}


def unreject(db, categoria: str, path: str) -> None:
    db.set_json(_rk(categoria), sorted(rejected(db, categoria) - {path}))
