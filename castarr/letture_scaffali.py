"""Mettere in ordine le serie a fumetti di un catalogo negli scaffali, con l'agente (facoltativo).

La pagina di un catalogo di fumetti mostra prima gli scaffali che hanno sue serie, poi le serie sparse (in nessuno
scaffale). L'agente guarda le serie sparse e gli scaffali che ci sono e propone dove metterle: in uno scaffale che c'è
già o in uno nuovo (con un nome). Niente si applica da solo: chi usa Pinakes sceglie le proposte, poi «Metti negli
scaffali» crea gli scaffali nuovi e ci mette le serie (scaffali per serie: «<catalogo>/<serie>», #12).
"""

from __future__ import annotations

import json

from castarr import scaffali

AGENTE_MAX_CARATTERI = 50000            # il servizio taglia i dati a 60000 caratteri
SERIE_PER_SCAFFALE = 15                 # quante serie di ogni scaffale mostrare all'agente come esempio


def _series(db, categoria: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in db.conn.execute("SELECT serie, editore, autore, anno FROM letture WHERE categoria = ? AND serie IS NOT NULL "
                             "AND tipo = 'fumetto'", (categoria,)):
        e = out.setdefault(r["serie"], {"serie": r["serie"], "albi": 0, "editori": set(), "autori": set(), "anni": set()})
        e["albi"] += 1
        for k, v in (("editori", r["editore"]), ("autori", r["autore"]), ("anni", r["anno"])):
            if v:
                e[k].add(v)
    return out


def _shelves(db, categoria: str) -> list[dict]:
    """Tutti gli scaffali, con le serie di questo catalogo che ci sono dentro."""
    pre = categoria + "/"
    inside: dict[int, list[str]] = {}
    for r in db.conn.execute("SELECT scaffale, ref FROM scaffali_titoli WHERE tipo = 'serie_letture'"):
        if r["ref"].startswith(pre):
            inside.setdefault(r["scaffale"], []).append(r["ref"][len(pre):])
    return [{**s, "serie": sorted(inside.get(s["id"], []), key=str.lower)} for s in scaffali.elenco(db)]


def loose(db, categoria: str) -> list[str]:
    """Le serie del catalogo che non stanno in nessuno scaffale."""
    placed = {x for s in _shelves(db, categoria) for x in s["serie"]}
    return sorted((s for s in _series(db, categoria) if s not in placed), key=str.lower)


def _line(e: dict) -> str:
    bits = [f"{e['albi']} albi"]
    if e["editori"]:
        bits.append("editore: " + ", ".join(sorted(e["editori"]))[:80])
    if e["autori"]:
        bits.append("autori: " + ", ".join(sorted(e["autori"]))[:80])
    if e["anni"]:
        bits.append(f"anni: {min(e['anni'])}–{max(e['anni'])}")
    return f"{e['serie']} | " + " · ".join(bits)


def agent_request(db, categoria: str, nota: str | None = None) -> dict:
    ensure_categoria(db, categoria)
    series = _series(db, categoria)
    shelves = _shelves(db, categoria)
    file = [f"{s['nome']} | " + (f"{s['descrizione']} | " if s["descrizione"] else "")
            + ("serie dentro: " + ", ".join(s["serie"][:SERIE_PER_SCAFFALE]) + (" …" if len(s["serie"]) > SERIE_PER_SCAFFALE else "")
               if s["serie"] else f"{s['titoli']} titoli di altri cataloghi") for s in shelves]
    libreria, size = [], 0
    for name in loose(db, categoria):
        line = _line(series[name])
        size += len(json.dumps(line, ensure_ascii=False)) + 1
        if size > AGENTE_MAX_CARATTERI:
            break
        libreria.append(line)
    testo = (f"Catalogo di fumetti «{categoria}»: metti in ordine negli scaffali le serie sparse (in «libreria»). "
             "Gli scaffali che ci sono già sono in «file».")
    if nota and str(nota).strip():
        testo += f" Richiesta per questo giro: {str(nota).strip()[:500]}"
    return {"serie": categoria, "file": file or ["(nessuno scaffale: proponi tu quelli nuovi)"], "libreria": libreria, "testo": testo}


def agent_proposals(db, categoria: str, answer: dict) -> list[dict]:
    """Le proposte dell'agente, solo per serie sparse vere; uno scaffale che c'è già si riconosce dal nome (maiuscole
    e minuscole non contano), gli altri sono nuovi."""
    free = set(loose(db, categoria))
    names = {s["nome"].lower(): s["nome"] for s in scaffali.elenco(db)}
    out, seen = [], set()
    for p in (answer or {}).get("proposte") or ():
        if not isinstance(p, dict):
            continue
        serie, shelf = str(p.get("serie") or "").strip(), " ".join(str(p.get("scaffale") or "").split())[:80]
        if serie not in free or not shelf or (serie, shelf.lower()) in seen:
            continue
        seen.add((serie, shelf.lower()))
        out.append({"serie": serie, "scaffale": names.get(shelf.lower(), shelf), "nuovo": shelf.lower() not in names,
                    "perche": str(p.get("perche") or "").strip()[:200]})
    return out


def apply(db, categoria: str, voci: list) -> dict:
    """Mette le serie scelte negli scaffali: [{serie, scaffale}]; gli scaffali che non ci sono si creano."""
    ensure_categoria(db, categoria)
    series = _series(db, categoria)
    ids = {s["nome"].lower(): s["id"] for s in scaffali.elenco(db)}
    created, placed = [], 0
    for v in voci or ():
        serie, shelf = str((v or {}).get("serie") or "").strip(), " ".join(str((v or {}).get("scaffale") or "").split())
        if serie not in series or not shelf:
            continue
        if shelf.lower() not in ids:
            s = scaffali.crea(db, shelf)
            ids[s["nome"].lower()] = s["id"]
            created.append(s["nome"])
        scaffali.assegna(db, ids[shelf.lower()], "serie_letture", f"{categoria}/{serie}")
        placed += 1
    return {"messe": placed, "scaffali_nuovi": created}


def ensure_categoria(db, categoria: str) -> None:
    if not categoria or not db.conn.execute("SELECT 1 FROM letture WHERE categoria = ? LIMIT 1", (categoria,)).fetchone():
        raise ValueError("catalogo di fumetti vuoto o sconosciuto")
