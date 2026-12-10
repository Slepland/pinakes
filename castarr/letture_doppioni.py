"""Copie dello stesso fumetto o libro (issue #21 e #8).

- «opera»: la chiave che raggruppa le copie della stessa opera nel catalogo: per i libri titolo + autore
  (normalizzati, senza accenti e punteggiatura), per i fumetti serie + numero. Il pannello mostra una
  sola tessera con «3 copie», e nella scheda si passa da una copia all'altra.
- doppioni: gruppi di copie da sistemare, con la copia da tenere proposta. «identici» = stesso contenuto
  (stessa dimensione e stessa impronta del primo e dell'ultimo MB), «stessa opera» = file diversi
  (altro formato o altra edizione) della stessa opera.
- resolve(): tiene una copia, ci porta lo stato di lettura migliore (letto, pagina, voto) e manda le
  altre nel cestino (letture_cestino), da cui si possono ripristinare.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

from castarr import letture_cestino


def _norm(s: str | None) -> str:
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))
    s = re.sub(r"[’'`´]", "", s.lower())
    return re.sub(r"\W+", " ", s).strip()


def opera(r) -> str:
    if r["tipo"] == "libro":
        t = _norm(r["titolo"]) or _norm(Path(r["path"]).stem)
        return f"l|{t}|{_norm(r['autore'])}"
    if r["serie"] and r["numero"]:
        n = re.sub(r"^0+(?=\d)", "", str(r["numero"]).strip())
        ed = r["edizione"] if "edizione" in r.keys() else None
        return f"f|{_norm(r['serie'])}|{n.lower()}" + (f"|{_norm(ed)}" if ed else "")   # altra edizione: non è un doppione
    return f"id|{r['id']}"


def fingerprint(path: str) -> str | None:
    """Dimensione + SHA-1 del primo e dell'ultimo MB: basta per riconoscere due copie identiche."""
    p = Path(path)
    try:
        size = p.stat().st_size
        h = hashlib.sha1()
        with p.open("rb") as f:
            h.update(f.read(1 << 20))
            if size > 2 << 20:
                f.seek(-(1 << 20), 2)
                h.update(f.read(1 << 20))
        return f"{size}:{h.hexdigest()}"
    except OSError:
        return None


IMPRONTE = "letture:impronte"        # {percorso: [dimensione, impronta]}: i dischi lenti si leggono una volta sola


def _cached(db) -> dict:
    return db.get_json(IMPRONTE) or {}


def _candidates(rows) -> list:
    """Le copie da confrontare: stessa opera e stessa dimensione."""
    by: dict[tuple, list] = {}
    for r in rows:
        by.setdefault((opera(r), r["size"] or -1), []).append(r)
    return [r for lst in by.values() if len(lst) > 1 for r in lst]


def missing(db, categoria: str) -> list[str]:
    """Percorsi da leggere per sapere se le copie sono identiche (impronta mancante o vecchia)."""
    cache = _cached(db)
    rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ?", (categoria,)).fetchall()
    return [r["path"] for r in _candidates(rows) if (cache.get(r["path"]) or [None])[0] != r["size"]]


def fill(db, paths: list[str], progress=lambda m: None) -> int:
    """Legge le impronte mancanti (salvando man mano: si può interrompere)."""
    cache, done = _cached(db), 0
    sizes = {r["path"]: r["size"] for r in db.conn.execute("SELECT path, size FROM letture")}
    for i, p in enumerate(paths, 1):
        progress(f"confronto i file {i}/{len(paths)}")
        fp = fingerprint(p)
        if fp:
            cache[p] = [sizes.get(p), fp]
            done += 1
        if i % 10 == 0:
            db.set_json(IMPRONTE, cache)
    db.set_json(IMPRONTE, {k: v for k, v in cache.items() if k in sizes})
    return done


def _canonical(settings, categoria: str, rows) -> set:
    """Le copie già dove le metterebbe «Sistema i file» (senza toccare il disco)."""
    from castarr import categories, letture_ordina
    cat = next((c for c in categories.all_categories(settings) if c["nome"] == categoria), None)
    if cat is None:
        return set()
    roots = sorted((Path(f) for f in categories.folders(cat)), key=lambda f: -len(str(f)))
    out = set()
    for r in rows:
        if r["fonte"] not in letture_ordina.CONFERMATI:
            continue
        rel = letture_ordina.render(letture_ordina.template_of(settings, r["tipo"], cat), r)
        src = Path(r["path"])
        root = next((f for f in roots if f in src.parents), None)
        if rel and root and str(root / (rel + src.suffix.lower())) == str(src):
            out.add(r["path"])
    return out


def _score(r, canonical: set) -> tuple:
    """Quale copia tenere: già al posto giusto (modello di «Sistema i file»), poi quella letta o iniziata,
    poi quella con i dati confermati, poi il formato migliore, poi il percorso più corto."""
    fmt = {"epub": 3, "cbz": 3, "pdf": 2, "cbr": 2, "azw3": 1, "mobi": 1}.get((r["formato"] or "").lower(), 0)
    return (r["path"] in canonical, bool(r["letto"]), r["pagina_letta"] or 0, r["fonte"] != "nome", fmt, -len(r["path"]))


def groups(db, settings, categoria: str, read: bool = True) -> list[dict]:
    """Con read=False non si legge il disco: si usano solo le impronte già calcolate (vedi missing/fill)."""
    rows = [r for r in db.conn.execute("SELECT * FROM letture WHERE categoria = ? ORDER BY id", (categoria,))]
    if read:
        need = missing(db, categoria)
        if need:
            fill(db, need)
    cache = _cached(db)
    try:
        canonical = _canonical(settings, categoria, rows)
    except Exception:  # noqa: BLE001 - senza modello si sceglie con le altre regole
        canonical = set()

    def fp(r):
        c = cache.get(r["path"])
        return c[1] if c and c[0] == r["size"] else None
    by_opera: dict[str, list] = {}
    for r in rows:
        by_opera.setdefault(opera(r), []).append(r)
    out = []
    for key, lst in by_opera.items():
        if len(lst) < 2:
            continue
        sizes: dict[int, list] = {}
        for r in lst:
            sizes.setdefault(r["size"] or -1, []).append(r)
        same = any(len(v) > 1 and None not in {fp(x) for x in v} and len({fp(x) for x in v}) == 1 for v in sizes.values())
        keep = max(lst, key=lambda r: _score(r, canonical))
        out.append({"opera": key, "tipo": "identici" if same and len(sizes) == 1 else "stessa_opera",
                    "titolo": keep["titolo"] if keep["tipo"] == "libro" else f"{keep['serie']} {keep['numero']}",
                    "tieni": keep["id"],
                    "copie": [{"id": r["id"], "file": Path(r["path"]).name, "cartella": str(Path(r["path"]).parent),
                               "formato": r["formato"], "byte": r["size"], "letto": bool(r["letto"]),
                               "pagina": r["pagina_letta"] or 0, "fonte": r["fonte"]} for r in lst]})
    out.sort(key=lambda g: (g["tipo"] != "identici", g["titolo"] or ""))
    return out


def resolve(db, settings, tieni: int, togli: list[int]) -> dict:
    keep = db.conn.execute("SELECT * FROM letture WHERE id = ?", (int(tieni),)).fetchone()
    if keep is None:
        raise ValueError("la copia da tenere non c'è più")
    others = [db.conn.execute("SELECT * FROM letture WHERE id = ?", (int(x),)).fetchone() for x in togli if int(x) != int(tieni)]
    others = [o for o in others if o is not None]
    letto = max([keep["letto"], *[o["letto"] for o in others]])
    pagina = max([keep["pagina_letta"] or 0, *[o["pagina_letta"] or 0 for o in others]])
    voto = keep["voto"] or next((o["voto"] for o in others if o["voto"]), None)
    db.conn.execute("UPDATE letture SET letto = ?, pagina_letta = ?, voto = ? WHERE id = ?", (letto, pagina, voto, keep["id"]))
    # i dati che mancano alla copia tenuta si prendono dalle altre (prima quelle con dati confermati)
    donors = sorted(others, key=lambda o: o["fonte"] == "nome")
    for col in ("titolo", "autore", "editore", "anno", "trama", "lingua", "serie", "numero"):
        if keep[col] in (None, ""):
            v = next((o[col] for o in donors if o[col] not in (None, "")), None)
            if v is not None:
                db.conn.execute(f"UPDATE letture SET {col} = ? WHERE id = ?", (v, keep["id"]))
    db.commit()
    # le collezioni che contenevano una copia tolta puntano alla copia tenuta
    cols = db.get_json("letture:collezioni") or []
    gone = {o["id"] for o in others}
    for c in cols:
        new = []
        for x in c.get("elementi") or []:
            x = keep["id"] if x in gone else x
            if x not in new:
                new.append(x)
        c["elementi"] = new
    db.set_json("letture:collezioni", cols)
    r = letture_cestino.trash(db, settings, [o["id"] for o in others])
    return {"tenuta": keep["id"], **r}
