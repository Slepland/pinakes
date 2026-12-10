"""Qualità e lingue su tre livelli (issue #28 e #29): generale → scaffale → titolo.

Ogni valore si prende dal livello più specifico che lo imposta:
- generale: Impostazioni → Lingue e formato (e Ricerca per le risoluzioni);
- catalogo: la regola «Qualità e lingue» del catalogo (es. gli anime non si rimasterizzano);
- titolo: le preferenze nella scheda del titolo (es. tenere un film in 4K).

I valori:
- risoluzione_preferita: quella che si cerca e a cui si rimasterizza (es. 1080). Se manca si prende la più
  vicina sotto e si cerca ancora la preferita per un po' (upgrade); quelle sopra si accettano e, se la
  rimasterizzazione è accesa, si riportano alla preferita;
- risoluzione_max: sopra questa le release si scartano;
- lingue_tieni: quali tracce audio restano nel file (una sola come prima, mia + inglese + originale,
  solo la mia, solo l'inglese, tutte);
- rimasterizza: convertire il file nel formato del dispositivo e alla risoluzione preferita;
- rimasterizza_quando: «pre_import» (prima di entrare in libreria) o «manuale» (lo chiedi tu,
  da File più grandi o con il passo «rimasterizza» delle regole);
- priorita: «lingua» (la lingua giusta in risoluzione più bassa batte una risoluzione più alta in una
  lingua non voluta) o «risoluzione».
"""

from __future__ import annotations

from dataclasses import replace

LINGUE_TIENI = {
    "una": "una sola traccia (la mia lingua, se no la riserva o l'originale)",
    "mia_eng_originale": "la mia lingua, inglese e originale",
    "solo_mia": "solo la mia lingua",
    "solo_eng": "solo inglese",
    "tutte": "tutte le lingue",
}
QUANDO = {"pre_import": "al pre-import (prima di entrare in libreria)", "manuale": "a mano"}
PRIORITA = {"lingua": "prima la lingua, poi la risoluzione", "risoluzione": "prima la risoluzione, poi la lingua"}
FIELDS = ("risoluzione_preferita", "risoluzione_max", "lingue_tieni", "rimasterizza", "rimasterizza_quando", "priorita")
SHELF_KEY = "qualita_scaffali"


def clean(data: dict) -> dict:
    """Solo i valori impostati e validi (assente o vuoto = eredita dal livello sopra)."""
    out: dict = {}
    for k in ("risoluzione_preferita", "risoluzione_max"):
        v = data.get(k)
        if v not in (None, ""):
            n = int(v)
            if n <= 0:
                raise ValueError(f"{k}: deve essere positiva")
            out[k] = n
    if out.get("risoluzione_preferita") and out.get("risoluzione_max") and out["risoluzione_max"] < out["risoluzione_preferita"]:
        raise ValueError("la risoluzione massima è più bassa della preferita")
    for k, allowed in (("lingue_tieni", LINGUE_TIENI), ("rimasterizza_quando", QUANDO), ("priorita", PRIORITA)):
        v = data.get(k)
        if v not in (None, ""):
            if v not in allowed:
                raise ValueError(f"{k} non valido: {v}")
            out[k] = v
    v = data.get("rimasterizza")
    if v in (True, False):
        out["rimasterizza"] = v
    elif v in ("si", "no"):
        out["rimasterizza"] = v == "si"
    return out


# ------------------------------------------------------------------ cataloghi

def shelves(db) -> dict:
    return db.get_json(SHELF_KEY) or {}


def shelf_get(db, nome: str) -> dict:
    return dict(shelves(db).get(nome) or {})


def shelf_set(db, nome: str, data: dict) -> dict:
    allv = shelves(db)
    v = clean(data)
    if v:
        allv[nome] = v
    else:
        allv.pop(nome, None)
    db.set_json(SHELF_KEY, allv)
    return v


# ------------------------------------------------------------------ quello che vale

def _general(settings) -> dict:
    return {k: getattr(settings, k) for k in FIELDS}


def layered(settings, shelf_vals: dict | None, title_vals: dict | None, shelf_name: str | None = None) -> dict:
    vals, origin = _general(settings), {k: "generale" for k in FIELDS}
    for level, src in ((f"catalogo «{shelf_name}»" if shelf_name else "scaffale", shelf_vals or {}), ("titolo", title_vals or {})):
        for k in FIELDS:
            if k in src:
                vals[k], origin[k] = src[k], level
    if vals["risoluzione_max"] < vals["risoluzione_preferita"]:      # la preferita alzata dal titolo alza anche il tetto
        vals["risoluzione_max"] = vals["risoluzione_preferita"]
    return {"valori": vals, "origine": origin}


def shelf_of(db, settings, tipo: str, rid: int) -> str | None:
    from castarr import categories
    row = db.movie(rid) if tipo == "film" else db.show(rid)
    if row is None:
        return None
    c = categories.of(settings, tipo, row)[0]
    return c["nome"] if c else None


def resolve(db, settings, tipo: str, rid: int) -> dict:
    """Quello che vale per un titolo, con da dove viene ogni valore."""
    from castarr import title_prefs
    tipo = "film" if tipo in ("film", "movie") else "serie"
    shelf = shelf_of(db, settings, tipo, rid)
    own = {k: v for k, v in title_prefs.get(db, tipo, rid).items() if k in FIELDS}
    sv = shelf_get(db, shelf) if shelf else None
    out = layered(settings, sv, own, shelf)
    out["scaffale"] = shelf
    out["ereditate"] = layered(settings, sv, None, shelf)       # senza il titolo: per la scheda
    return out


def settings_for(db, settings, tipo: str, rid: int | None):
    """Le impostazioni con i valori di qualità e lingue del titolo (per import, ricerca e riduzione)."""
    if not rid:
        return settings
    return replace(settings, **resolve(db, settings, tipo, rid)["valori"])


def capped(preset, settings):
    """Il formato con il tetto della risoluzione preferita: quello che sta sopra si riporta alla preferita."""
    h = int(settings.risoluzione_preferita or preset.max_height)
    if h >= preset.max_height or preset.video_target is None:
        return preset
    return replace(preset, max_height=h, max_width=min(preset.max_width, int(h * 16 / 9)))
