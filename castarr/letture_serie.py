"""Serie di fumetti e libri: rinominare, unire, spostare albi in blocco (issue #6).

- rinominare una serie = spostare tutti i suoi albi in una serie con un altro nome; se quel nome c'è già,
  le due serie si uniscono.
- spostare albi: gli albi scelti vanno in un'altra serie, tenendo il loro numero o rinumerandoli in fila
  da un numero di partenza.
- prima di applicare si guarda l'anteprima: le «collisioni» sono albi che finirebbero con lo stesso numero
  di un albo già presente (spesso sono copie della stessa opera: poi si sistemano con «Doppioni»).
- simili(): serie che probabilmente sono la stessa scritta in modi diversi («Dylan Dog» / «Dylan-Dog» /
  «Dylan Dog (1986)» / «The Walking Dead» / «Walking Dead»).

I dati cambiati a mano diventano fonte «manuale»: la rilettura della cartella non li sovrascrive.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from castarr import letture


def _norm(s: str | None) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()
    s = re.sub(r"\((19|20)\d\d\)|\bvol(ume)?\.?\s*\d+\b", " ", s)       # «(1986)», «vol. 2»
    s = re.sub(r"^(the|il|lo|la|i|gli|le|l)\b\s*|[’'`´]", "", s.strip())
    return re.sub(r"\W+", "", s)


def _label(serie, edizione, numero) -> str:
    return " ".join(x for x in (serie, f"[{edizione}]" if edizione else "", numero or "") if x)


def _num(n) -> str:
    return re.sub(r"^0+(?=\d)", "", str(n or "").strip()).lower()


def series(db, categoria: str) -> list[dict]:
    rows = db.conn.execute("SELECT serie, COUNT(*) AS n FROM letture WHERE categoria = ? AND serie IS NOT NULL AND serie != '' "
                           "GROUP BY serie ORDER BY serie COLLATE NOCASE", (categoria,)).fetchall()
    return [{"serie": r["serie"], "albi": r["n"]} for r in rows]


def simili(db, categoria: str) -> list[dict]:
    """Gruppi di serie con lo stesso nome normalizzato; si propone come nome quella con più albi."""
    by: dict[str, list] = {}
    for s in series(db, categoria):
        k = _norm(s["serie"])
        if k:
            by.setdefault(k, []).append(s)
    out = []
    for lst in by.values():
        if len(lst) > 1:
            lst.sort(key=lambda s: (-s["albi"], len(s["serie"])))
            out.append({"nome": lst[0]["serie"], "serie": lst})
    return sorted(out, key=lambda g: g["nome"].lower())


def _plan(db, categoria: str, ids: list[int], dest: str, start: str | None, edizione: str | None = None) -> dict:
    """Cosa diventerebbe ogni albo: [{id, da, a, numero}] e le collisioni con gli albi già nella serie."""
    dest = (dest or "").strip()
    if not dest:
        raise ValueError("manca il nome della serie")
    if not ids:
        raise ValueError("nessun albo scelto")
    marks = ",".join("?" * len(ids))
    found = {r["id"]: r for r in db.conn.execute(f"SELECT * FROM letture WHERE categoria = ? AND id IN ({marks})", (categoria, *ids))}
    rows = [found[i] for i in dict.fromkeys(ids) if i in found]          # nell'ordine scelto (conta per la rinumerazione)
    moving = {r["id"] for r in rows}
    present: dict[tuple, list] = {}            # (edizione, numero): due edizioni possono avere lo stesso numero
    for r in db.conn.execute("SELECT id, numero, path, edizione FROM letture WHERE categoria = ? AND serie = ?", (categoria, dest)):
        if r["id"] not in moving:
            present.setdefault((r["edizione"] or "", _num(r["numero"])), []).append(r)
    step = None
    if start not in (None, ""):
        try:
            step = float(str(start).replace(",", "."))
        except ValueError:
            raise ValueError("il numero di partenza è un numero (es. 1)") from None
    changes, collisions, seen = [], [], {}
    for r in rows:
        numero = r["numero"]
        if step is not None:
            numero = str(int(step)) if step == int(step) else str(step)
            step += 1
        ed = r["edizione"] if edizione is None else (edizione.strip() or None)
        key = (ed or "", _num(numero)) if _num(numero) else None
        changes.append({"id": r["id"], "file": Path(r["path"]).name, "da": _label(r["serie"] or "Altro", r["edizione"], r["numero"]),
                        "a": _label(dest, ed, numero), "numero": numero, "edizione": ed})
        if key and (key in present or key in seen):
            other = (present.get(key) or [None])[0] or seen[key]
            collisions.append({"id": r["id"], "numero": numero, "con": other["id"],
                               "file": Path(other["path"]).name if other else ""})
        if key:
            seen.setdefault(key, r)
    return {"serie": dest, "cambi": changes, "collisioni": collisions}


def move(db, categoria: str, ids: list[int], dest: str, start: str | None = None, apply: bool = False,
         edizione: str | None = None) -> dict:
    """edizione: None = ognuno tiene la sua, "" = senza edizione, altrimenti quella (issue #7)."""
    p = _plan(db, categoria, [int(i) for i in ids], dest, start, edizione)
    if apply:
        for c in p["cambi"]:
            db.conn.execute("UPDATE letture SET serie = ?, numero = ?, ordine = ?, edizione = ?, fonte = 'manuale' WHERE id = ?",
                            (p["serie"], c["numero"], letture.sort_key(c["numero"]) if c["numero"] else None, c["edizione"], c["id"]))
        db.commit()
    return {**p, "applicato": apply}


def merge(db, categoria: str, sources: list[str], dest: str, apply: bool = False) -> dict:
    """Rinomina (una serie) o unisce (più serie) dentro dest, tenendo i numeri."""
    srcs = [s for s in sources if s and s != dest]
    if not srcs:
        raise ValueError("scegli almeno una serie diversa da quella di destinazione")
    marks = ",".join("?" * len(srcs))
    ids = [r["id"] for r in db.conn.execute(f"SELECT id FROM letture WHERE categoria = ? AND serie IN ({marks})", (categoria, *srcs))]
    out = move(db, categoria, ids, dest, None, apply)
    if apply:                               # la serie vecchia non c'è più: i suoi «mancanti» e desideri passano alla nuova
        for key in ("letture:desideri",):
            data = db.get_json(key) or {}
            if isinstance(data, dict):
                for s in srcs:
                    k = f"{categoria}|{s}"
                    if k in data:
                        data.setdefault(f"{categoria}|{dest}", []).extend(x for x in data.pop(k) if x not in data.get(f"{categoria}|{dest}", []))
                db.set_json(key, data)
        from castarr import letture_controllo       # l'ultimo «Controlla la serie» segue la serie nel nome nuovo
        letture_controllo.dopo_unione(db, categoria, srcs, dest)
        from castarr import scaffali                 # e gli scaffali della serie vecchia passano alla nuova
        scaffali.rinomina_serie_letture(db, categoria, srcs, dest)
    return out
