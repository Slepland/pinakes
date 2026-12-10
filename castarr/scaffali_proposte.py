"""Proposte per riempire uno scaffale (issue #60; prima erano le collane, #46).

Uno scaffale raccoglie titoli sparsi della libreria che fanno parte dello stesso gruppo (Dragon Ball: film,
serie TV e fumetti; una saga di romanzi e i suoi film), di qualunque catalogo. Qui c'è quello che serve per riempirlo:
- `base_name`: il nome comune di un titolo («Dragon Ball Movie 3: Il torneo» → «Dragon Ball Movie»),
  per proporre il nome di uno scaffale nuovo dalla scheda di un titolo;
- `propose`: i titoli in libreria che sembrano dello scaffale, per nome (il nome dello scaffale nel titolo,
  lo stesso nome base di un titolo già dentro) e per serie (gli altri libri della stessa serie);
- `agent_request` / `agent_proposals`: la stessa domanda all'agente, che guarda anche autore, anno e numero
  e riconosce i titoli tradotti in modo diverso («La leggenda di Shenron» è il primo film di Dragon Ball).
Niente si applica da solo: l'utente sceglie quali proposte aggiungere.

Cosa può stare su uno scaffale (tipo, ref): film e serie (id), libri (id della lettura),
serie di fumetti intere («<catalogo>/<serie>»).
"""

from __future__ import annotations

import json
import re
import unicodedata

from castarr import scaffali

# Quanti titoli mandare all'agente: il servizio taglia i dati a 60000 caratteri.
AGENTE_MAX_CARATTERI = 50000

_ROMAN = r"(?:i{1,3}|iv|v|vi{1,3}|ix|x)"
_TAIL = re.compile(
    r"(?:\s*[\(\[][^\)\]]*[\)\]]"                                  # (1986), [Extended]
    r"|\s*[:\-–—]\s.*"                                             # sottotitolo
    r"|\s+(?:n\.?|n°|nr\.?|no\.?|vol\.?|volume|parte|part|episodio|capitolo|cap\.?)\s*\d+.*"
    r"|\s+#?\d+(?:\.\d+)?"                                         # numero finale
    r"|\s+" + _ROMAN + r")\s*$", re.I)


def norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def base_name(title) -> str:
    """Il nome comune di un titolo: senza sottotitolo, numero, anno o edizione alla fine."""
    t = " ".join(str(title or "").split())
    while True:
        cut = _TAIL.sub("", t).strip()
        if not cut or cut == t:
            return cut or t
        t = cut


# ------------------------------------------------------------------ la libreria

def library(db, settings) -> list[dict]:
    """Tutto quello che può stare su uno scaffale, di tutti i cataloghi, con titolo, anno, catalogo e immagine."""
    from castarr import categories
    out = []
    for kind, table in (("film", "movies"), ("serie", "shows")):
        for r in db.conn.execute(f"SELECT * FROM {table}"):
            cat, _ = categories.of(settings, kind, r)
            keys = r.keys()
            title = (r["title_local"] if "title_local" in keys else None) or r["title"]
            try:                    # i generi delle fonti di dati (Trakt): il filtro della pagina dello scaffale (#77)
                generi = [str(g).lower() for g in json.loads(r["genres"] or "[]")] if "genres" in keys else []
            except (TypeError, ValueError):
                generi = []
            out.append({"tipo": kind, "ref": str(r["id"]), "titolo": title, "anno": r["year"],
                        "catalogo": cat["nome"] if cat else None, "poster": r["poster"] if "poster" in keys else None,
                        "generi": generi})
    seen: dict[str, dict] = {}
    for r in db.conn.execute("SELECT * FROM letture ORDER BY categoria, serie, ordine"):
        if r["tipo"] == "fumetto" and r["serie"]:
            ref = f"{r['categoria']}/{r['serie']}"
            if ref in seen:
                seen[ref]["albi"] += 1
                continue
            seen[ref] = {"tipo": "serie_letture", "ref": ref, "titolo": r["serie"], "anno": r["anno"],
                         "catalogo": r["categoria"], "editore": r["editore"] or None, "copertina_id": r["id"], "albi": 1}
            out.append(seen[ref])
        else:
            title = r["titolo"] or r["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
            out.append({"tipo": "lettura", "ref": str(r["id"]), "titolo": title, "anno": r["anno"],
                        "catalogo": r["categoria"], "autore": r["autore"] or None, "serie": r["serie"] or None,
                        "numero": r["numero"] or None, "copertina_id": r["id"], "lettura": r["tipo"]})
    return out


def _shelf(db, eid: int):
    scaffali.ensure(db)
    row = db.conn.execute("SELECT * FROM scaffali WHERE id = ?", (eid,)).fetchone()
    if not row:
        raise scaffali.ScaffaleError("scaffale sconosciuto")
    return row


def members(db, settings, eid: int) -> list[dict]:
    """I titoli dello scaffale, con il loro nome (quelli spariti dalla libreria restano, col solo riferimento)."""
    _shelf(db, eid)
    refs = [(r["tipo"], r["ref"]) for r in db.conn.execute(
        "SELECT tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (eid,))]
    if not refs:
        return []
    known = {(x["tipo"], x["ref"]): x for x in library(db, settings)}
    out = [known.get(k) or {"tipo": k[0], "ref": k[1], "titolo": k[1], "anno": None, "catalogo": None, "sparito": True}
           for k in refs]
    return sorted(out, key=lambda x: (x.get("anno") or 9999, norm(x["titolo"])))


def previews(db, settings, n: int = 6) -> dict[int, list[dict]]:
    """Per la pagina Scaffali: i primi titoli di ogni scaffale (per le copertine), con una sola lettura della libreria."""
    scaffali.ensure(db)
    known = {(x["tipo"], x["ref"]): x for x in library(db, settings)}
    out: dict[int, list[dict]] = {}
    for r in db.conn.execute("SELECT scaffale, tipo, ref FROM scaffali_titoli"):
        x = known.get((r["tipo"], r["ref"]))
        if x is not None:
            out.setdefault(r["scaffale"], []).append(x)
    return {k: sorted(v, key=lambda x: (x.get("anno") or 9999, norm(x["titolo"])))[:n] for k, v in out.items()}


def assign_many(db, eid: int, voci, on: bool = True) -> int:
    """Aggiunge (o toglie) più titoli alla volta; ritorna quanti sono cambiati."""
    _shelf(db, eid)
    n = 0
    for v in voci or ():
        tipo, ref = str((v or {}).get("tipo") or ""), str((v or {}).get("ref") or "").strip()
        if tipo not in scaffali.TIPI or not ref:
            raise scaffali.ScaffaleError("voce non valida")
        if on:
            n += db.conn.execute("INSERT OR IGNORE INTO scaffali_titoli(scaffale, tipo, ref) VALUES(?, ?, ?)",
                                 (eid, tipo, ref)).rowcount
        else:
            n += db.conn.execute("DELETE FROM scaffali_titoli WHERE scaffale = ? AND tipo = ? AND ref = ?",
                                 (eid, tipo, ref)).rowcount
    db.commit()
    return n


# ------------------------------------------------------------------ proposte per nome

def _contains(hay: str, needle: str) -> bool:
    return bool(needle) and f" {needle} " in f" {hay} "


def propose(db, settings, eid: int) -> list[dict]:
    """I titoli in libreria che sembrano dello scaffale e non ci sono ancora, dal più probabile."""
    tag = _shelf(db, eid)
    lib = library(db, settings)
    inside = {(r["tipo"], r["ref"]) for r in db.conn.execute(
        "SELECT tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (eid,))}
    mine = [x for x in lib if (x["tipo"], x["ref"]) in inside]
    name = norm(tag["nome"])
    bases = {norm(base_name(x["titolo"])): x["titolo"] for x in mine}
    bases = {b: t for b, t in bases.items() if len(b) >= 3}
    series = {norm(x["serie"]): x["serie"] for x in mine if x.get("serie")}
    out = []
    for x in lib:
        if (x["tipo"], x["ref"]) in inside:
            continue
        t, b = norm(x["titolo"]), norm(base_name(x["titolo"]))
        score, why = 0, ""
        if name and t.startswith(name):
            score, why = 3, f"il titolo comincia con «{tag['nome']}»"
        elif _contains(t, name):
            score, why = 2, f"il titolo contiene «{tag['nome']}»"
        if score < 3 and b in bases:
            score, why = 3, f"stesso nome di «{bases[b]}»"
        elif score < 2 and any(_contains(t, k) for k in bases):
            k = next(k for k in bases if _contains(t, k))
            score, why = 2, f"il titolo contiene «{base_name(bases[k])}»"
        if score < 2 and x.get("serie") and norm(x["serie"]) in series:
            score, why = 2, f"stessa serie («{x['serie']}»)"
        if score:
            out.append({**x, "perche": why, "punti": score})
    out.sort(key=lambda x: (-x["punti"], x.get("anno") or 9999, norm(x["titolo"])))
    return out


def search(db, settings, eid: int, text: str, limit: int = 60) -> list[dict]:
    """Ricerca libera fra i titoli della libreria che non sono sullo scaffale (per aggiungerli a mano)."""
    _shelf(db, eid)
    words = norm(text).split()
    if not words:
        return []
    inside = {(r["tipo"], r["ref"]) for r in db.conn.execute(
        "SELECT tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (eid,))}
    out = [{**x, "perche": ""} for x in library(db, settings)
           if (x["tipo"], x["ref"]) not in inside
           and all(_contains(norm(" ".join(str(x.get(k) or "") for k in ("titolo", "autore", "serie"))), w) or w in norm(x["titolo"])
                   for w in words)]
    out.sort(key=lambda x: (not norm(x["titolo"]).startswith(" ".join(words)), norm(x["titolo"])))
    return out[:limit]


# ------------------------------------------------------------------ l'agente

def _key(x: dict) -> str:
    return f"{x['tipo']}:{x['ref']}"


def _line(x: dict) -> str:
    bits = [x["titolo"]]
    if x.get("anno"):
        bits.append(f"({x['anno']})")
    for k in ("autore", "editore", "serie", "numero"):
        if x.get(k) and not (k == "serie" and x[k] == x["titolo"]):
            bits.append(f"{k}: {x[k]}")
    kind = {"film": "film", "serie": "serie TV", "lettura": "libro", "serie_letture": "serie a fumetti"}[x["tipo"]]
    return f"{_key(x)} | {kind} | " + " · ".join(str(b) for b in bits)


def agent_request(db, settings, eid: int, nota: str | None = None) -> dict:
    """I dati per chiedere all'agente quali altri titoli della libreria (di tutti i cataloghi) sono dello scaffale.
    nota: una richiesta in più per questo giro (es. «anche i fumetti», «niente speciali»)."""
    tag = _shelf(db, eid)
    lib = library(db, settings)
    inside = {(r["tipo"], r["ref"]) for r in db.conn.execute(
        "SELECT tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (eid,))}
    mine = [_line(x) for x in lib if (x["tipo"], x["ref"]) in inside]
    first = {_key(x) for x in propose(db, settings, eid)}
    rest = sorted((x for x in lib if (x["tipo"], x["ref"]) not in inside),
                  key=lambda x: (_key(x) not in first, norm(x["titolo"])))
    libreria, size = [], 0
    for x in rest:
        line = _line(x)
        size += len(json.dumps(line, ensure_ascii=False)) + 1
        if size > AGENTE_MAX_CARATTERI:
            break
        libreria.append(line)
    testo = f"Scaffale «{tag['nome']}»: raccoglie titoli di qualunque tipo (film, serie TV, fumetti, libri)"
    if tag["descrizione"]:
        testo += f". Cosa raccoglie, nelle parole di chi lo usa: {tag['descrizione']}"
    if nota and str(nota).strip():
        testo += f". Richiesta per questo giro: {str(nota).strip()[:500]}"
    return {"serie": tag["nome"], "file": mine or [f"(scaffale vuoto: «{tag['nome']}»)"], "libreria": libreria, "testo": testo}


def agent_proposals(db, settings, eid: int, answer: dict) -> list[dict]:
    """Le proposte dell'agente, solo fra i titoli della libreria che non sono già sullo scaffale."""
    _shelf(db, eid)
    lib = {_key(x): x for x in library(db, settings)}
    inside = {f"{r['tipo']}:{r['ref']}" for r in db.conn.execute(
        "SELECT tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (eid,))}
    out, seen = [], set()
    for p in (answer or {}).get("proposte") or ():
        ref = str((p or {}).get("ref") or "").strip() if isinstance(p, dict) else str(p).strip()
        if ref in lib and ref not in inside and ref not in seen:
            seen.add(ref)
            why = str(p.get("perche") or "").strip()[:200] if isinstance(p, dict) else ""
            out.append({**lib[ref], "perche": why or "proposto dall'agente", "agente": True})
    return out
