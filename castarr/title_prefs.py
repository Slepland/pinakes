"""Preferenze di un singolo titolo, che vincono sulle impostazioni generali.

{"serie:150900": {"risoluzione_max": 1080, "lingue_tieni": "mia"}}

- risoluzione_preferita, risoluzione_max: la risoluzione del titolo
- lingue_tieni, rimasterizza, rimasterizza_quando, priorita: la qualità del titolo (castarr/qualita.py)
- i plugin aggiungono i loro campi con l'aggancio «preferenze.campi»: fn(data) -> {campo: valore} già controllati,
  e li mostrano con «preferenze.effettive»: fn(settings, p) -> {campo: valore che vale}
"""

from __future__ import annotations

from castarr.config import Settings
from castarr.db import Database

KEY = "preferenze_titoli"
QUALITY = ("lingue_tieni", "rimasterizza", "rimasterizza_quando", "priorita")      # issue #28/#29


def _key(tipo: str, rid: int) -> str:
    return f"{'film' if tipo in ('film', 'movie', 'movies') else 'serie'}:{int(rid)}"


def all_prefs(db: Database) -> dict:
    return db.get_json(KEY) or {}


def get(db: Database, tipo: str, rid: int, prefs: dict | None = None) -> dict:
    return dict((all_prefs(db) if prefs is None else prefs).get(_key(tipo, rid)) or {})


def clean(data: dict) -> dict:
    out: dict = {}
    for k in ("risoluzione_preferita", "risoluzione_max"):
        v = data.get(k)
        if v not in (None, ""):
            n = int(v)
            if n < 0:
                raise ValueError(f"{k}: non può essere negativo")
            out[k] = n
    from castarr import qualita
    out.update({k: v for k, v in qualita.clean({k: data.get(k) for k in QUALITY}).items()})
    from castarr.plugins import REG
    for fn in REG.hooks("preferenze.campi"):
        out.update(fn(data) or {})
    return out


def set_prefs(db: Database, tipo: str, rid: int, data: dict) -> dict:
    allp = all_prefs(db)
    p = clean(data)
    if p:
        allp[_key(tipo, rid)] = p
    else:
        allp.pop(_key(tipo, rid), None)
    db.set_json(KEY, allp)
    return p


def effective(settings: Settings, p: dict) -> dict:
    """Quello che vale davvero per il titolo (per la scheda)."""
    out = {"risoluzione_preferita": p.get("risoluzione_preferita") or settings.risoluzione_preferita,
           "risoluzione_max": p.get("risoluzione_max") or settings.risoluzione_max}
    from castarr.plugins import REG
    for fn in REG.hooks("preferenze.effettive"):
        out.update(fn(settings, p) or {})
    return out
