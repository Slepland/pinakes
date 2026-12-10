"""Ordinare su disco i file di fumetti e libri (issue #5).

Un modello dice dove va ogni file, dentro la cartella principale del suo catalogo, es.
    fumetti: «{editore}/{serie}/{serie} [{numero}][ - {titolo}]»
    libri:   «{autore}/[{serie}/]{titolo}[ ({anno})]»
Le parti fra [ ] spariscono se un loro campo è vuoto. L'estensione resta quella del file.

Non si sposta niente da solo: plan() prepara l'anteprima (da → a, e perché un file resta dov'è),
apply() esegue solo quello che l'utente conferma. Si toccano solo i file con dati confermati
(corretti a mano, dall'agente, da ComicVine/Hardcover, o letti da ComicInfo/epub), mai quelli
ricavati soltanto dal nome del file. Dopo lo spostamento le cartelle rimaste vuote si tolgono.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

DEFAULT = {"fumetto": "{editore}/{serie}/{serie}[ {numero}][ - {titolo}]",
           "libro": "{autore}/[{serie}/]{titolo}[ ({anno})]"}
CONFERMATI = ("manuale", "agente", "comicvine", "hardcover", "comicinfo", "epub")
TOKENS = ("serie", "numero", "titolo", "editore", "autore", "anno", "lettera")
_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _clean(s) -> str:
    s = _BAD.sub(" ", str(s if s is not None else "")).strip()
    s = re.sub(r"\s+", " ", s).strip(" .")         # niente punti o spazi in fondo (Windows/SMB)
    return s[:120]


def _number(n: str | None) -> str:
    if not n:
        return ""
    m = re.fullmatch(r"0*(\d+)(.*)", n.strip())
    return f"{int(m.group(1)):03d}{m.group(2)}" if m else n.strip()


def render(template: str, row) -> str | None:
    """Il percorso relativo (senza estensione) secondo il modello; None se manca un campo obbligatorio."""
    vals = {"serie": row["serie"], "numero": _number(row["numero"]), "titolo": row["titolo"], "editore": row["editore"],
            "autore": row["autore"], "anno": row["anno"]}
    try:
        tipo = row["tipo"]
    except (IndexError, KeyError):
        tipo = None
    from castarr.cartelle import _first              # «lettera»: l'iniziale (della serie, dell'autore per i libri)
    first = (vals["autore"], vals["titolo"]) if tipo == "libro" else (vals["serie"], vals["autore"], vals["titolo"])
    vals["lettera"] = _first(next((x for x in first if x), ""))
    vals = {k: _clean(v) for k, v in vals.items()}

    def optional(m):
        part = m.group(1)
        used = re.findall(r"\{(\w+)\}", part)
        return part if all(vals.get(k) for k in used) else ""
    t = re.sub(r"\[([^\[\]]*)\]", optional, template)
    missing = [k for k in re.findall(r"\{(\w+)\}", t) if not vals.get(k)]
    if missing:
        return None
    out = re.sub(r"\{(\w+)\}", lambda m: vals.get(m.group(1), ""), t)
    parts = [_clean(p) for p in out.replace("\\", "/").split("/")]
    parts = [p for p in parts if p]
    return "/".join(parts) if parts else None


def template_of(settings, tipo: str, cat: dict | None = None) -> str:
    """Il modello del catalogo: dalla sua alberatura (Impostazioni → Cataloghi → il catalogo, issue #43; senza
    alberatura scelta quella predefinita del tipo). Senza catalogo, il predefinito. Il vecchio modello generale
    (letture_modello_fumetti/libri) non si usa più: ogni catalogo ha il suo."""
    if cat is not None:
        from castarr.cartelle import reading_template
        return reading_template(cat)
    return DEFAULT[tipo]


def plan(db, settings, categoria: str, serie: str | None = None, ids: list[int] | None = None) -> dict:
    """{«sposta»: [{id, da, a}], «restano»: [{id, file, perche}], «gia_a_posto»: n} per il catalogo (o una serie)."""
    from castarr import categories
    cat = next((c for c in categories.all_categories(settings) if c["nome"] == categoria), None)
    if cat is None or cat.get("tipo") not in ("fumetti", "libri"):
        raise ValueError("catalogo di fumetti o libri sconosciuto")
    roots = sorted((Path(f) for f in (*categories.folders(cat), *settings.shelf_archives(cat))), key=lambda f: -len(str(f)))
    sql, args = "SELECT * FROM letture WHERE categoria = ?", [categoria]
    if serie is not None:
        sql += " AND serie = ?"
        args.append(serie)
    if ids:
        sql += f" AND id IN ({','.join('?' * len(ids))})"
        args += list(ids)
    moves, stay, ok, taken = [], [], 0, set()
    for r in db.conn.execute(sql + " ORDER BY serie, ordine, numero, titolo", args):
        src = Path(r["path"])
        if r["fonte"] not in CONFERMATI:
            stay.append({"id": r["id"], "file": src.name, "perche": "dati ricavati solo dal nome: confermali prima"})
            continue
        rel = render(template_of(settings, r["tipo"], cat), r)
        if not rel:
            stay.append({"id": r["id"], "file": src.name, "perche": "manca un dato del modello (es. editore o autore)"})
            continue
        root = next((f for f in roots if f in src.parents), Path(cat["cartella"]))   # resta sul suo disco
        dest = root / (rel + src.suffix.lower())
        if str(dest) == str(src):
            ok += 1
            continue
        key = str(dest).lower()
        if key in taken or (dest.exists() and not _same(dest, src)):
            stay.append({"id": r["id"], "file": src.name, "perche": f"c'è già un file con lo stesso nome: {rel}{src.suffix.lower()}"})
            continue
        taken.add(key)
        moves.append({"id": r["id"], "da": str(src), "a": str(dest)})
    return {"cartella": cat["cartella"], "cartelle": [str(f) for f in roots], "sposta": moves, "restano": stay, "gia_a_posto": ok}


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


JUNK = {".ds_store", "thumbs.db", "desktop.ini"}


def _prune(folder: Path, roots: list[Path]) -> None:
    """Toglie le cartelle rimaste vuote (al massimo con file spazzatura del sistema) fino al catalogo."""
    while folder not in roots and any(r in folder.parents for r in roots):
        try:
            entries = list(folder.iterdir())
            if any(x.name.lower() not in JUNK for x in entries):
                return
            for x in entries:
                x.unlink()
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


def apply(db, moves: list[dict], roots: list[str], progress=lambda m: None) -> dict:
    """Esegue gli spostamenti confermati (ricontrollando ognuno). Ritorna {spostati, errori}."""
    rootp = [Path(r) for r in roots]
    done, errors = 0, []
    for i, m in enumerate(moves, 1):
        src, dest = Path(m["da"]), Path(m["a"])
        row = db.conn.execute("SELECT path FROM letture WHERE id = ?", (m["id"],)).fetchone()
        if row is None or row["path"] != str(src) or not src.exists():
            errors.append(f"{src.name}: è cambiato nel frattempo, rifai l'anteprima")
            continue
        if dest.exists() and not _same(dest, src):
            errors.append(f"{src.name}: nel frattempo è comparso {dest.name}")
            continue
        progress(f"{i}/{len(moves)} {dest.name}")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
        except OSError as e:
            errors.append(f"{src.name}: {e}")
            continue
        db.conn.execute("UPDATE letture SET path = ? WHERE id = ?", (str(dest), m["id"]))
        db.commit()
        _prune(src.parent, rootp)
        done += 1
    return {"spostati": done, "errori": errors}
