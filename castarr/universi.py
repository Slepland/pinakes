"""Universi: liste di visione di un mondo narrativo (Star Wars, MCU, Dragon Ball...), create dall'agente.

L'agente cerca sul web e restituisce i titoli in ordine (di uscita o della storia), con titolo originale
e anno; Pinakes ritrova ogni titolo nella sua fonte di dati (Trakt, altrimenti TMDB) e salva la lista
nel database. Dalla lista si vede lo stato in libreria di ogni titolo e si può volere tutto.
"""

from __future__ import annotations

import time
import unicodedata
from datetime import datetime, timezone

KEY = "universi"
MAX = 50


def _norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return "".join(ch for ch in s if ch.isalnum())


def all_(db) -> list[dict]:
    return db.get_json(KEY) or []


def get(db, uid: int) -> dict | None:
    return next((u for u in all_(db) if u["id"] == uid), None)


def delete(db, uid: int) -> None:
    db.set_json(KEY, [u for u in all_(db) if u["id"] != uid])
    db.commit()


def _best(hits: list[dict], title: str, year: int | None) -> dict | None:
    """Il risultato giusto: stesso titolo (a meno di punteggiatura) e anno vicino; se no, anno uguale."""
    if not hits:
        return None
    t = _norm(title)

    def score(h):
        same = _norm(h.get("title")) == t
        dy = abs((h.get("year") or 0) - year) if year and h.get("year") else 9
        return (same and dy <= 1, dy == 0, same, -dy)
    best = max(hits, key=score)
    s = score(best)
    if s[0] or s[1] or (s[2] and not year):
        return best
    return None


def match(meta, e: dict) -> dict | None:
    """Ritrova un titolo dell'agente nella fonte di dati: titolo originale, poi titolo italiano."""
    kind = "movie" if e["tipo"] == "film" else "show"
    for q in (e.get("titolo"), e.get("titolo_it")):
        if not q:
            continue
        try:
            hits = meta.search(kind, q, limit=8)
        except Exception:  # noqa: BLE001 - fonte giù: il titolo resta «non trovato»
            continue
        hit = _best(hits, q, e.get("anno"))
        if hit:
            return hit
    return None


def create(db, meta, risposta: dict, progress=None) -> dict:
    """Salva la lista che ha dato l'agente, con i titoli ritrovati."""
    out = []
    items = risposta.get("elementi") or []
    for i, e in enumerate(items):
        if progress:
            progress(f"{i + 1}/{len(items)} {e.get('titolo')}")
        hit = match(meta, e)
        keep = None
        if hit:
            keep = {k: hit.get(k) for k in ("id", "slug", "title", "year", "tmdb", "tvdb", "imdb", "poster", "fanart",
                                            "overview", "rating", "certification", "released", "first_aired", "status")}
        out.append({"tipo": e["tipo"], "titolo": e.get("titolo"), "titolo_it": e.get("titolo_it"), "anno": e.get("anno"),
                    "nota": e.get("nota"), "trovato": keep})
    uni = {"id": int(time.time() * 1000), "nome": risposta.get("nome"), "ordine": risposta.get("ordine") or "uscita",
           "creato": datetime.now(timezone.utc).isoformat(timespec="seconds"), "note": risposta.get("note"),
           "elementi": out}
    db.set_json(KEY, ([uni] + all_(db))[:MAX])
    db.commit()
    return uni


DRAFTS = "universi:bozze"     # conversazioni con l'agente per costruire un universo (issue #1)


def drafts(db) -> dict:
    return db.get_json(DRAFTS) or {}


def save_draft(db, d: dict) -> dict:
    cur = drafts(db)
    cur[str(d["id"])] = d
    # al massimo 20 conversazioni aperte: le più vecchie se ne vanno
    keep = sorted(cur.values(), key=lambda x: x.get("aggiornato", ""), reverse=True)[:20]
    db.set_json(DRAFTS, {str(x["id"]): x for x in keep})
    db.commit()
    return d


def drop_draft(db, did) -> None:
    cur = drafts(db)
    cur.pop(str(did), None)
    db.set_json(DRAFTS, cur)
    db.commit()


def summary(u: dict) -> dict:
    found = [e for e in u["elementi"] if e.get("trovato")]
    return {"id": u["id"], "nome": u["nome"], "ordine": u["ordine"], "creato": u["creato"],
            "titoli": len(u["elementi"]), "trovati": len(found),
            "poster": next((e["trovato"].get("poster") for e in found if e["trovato"].get("poster")), None)}
