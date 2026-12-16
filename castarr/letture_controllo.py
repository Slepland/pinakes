"""«Controlla la serie»: un solo controllo dell'agente su una serie di fumetti, al posto delle quattro azioni di prima
(edizione, completa, ordine, controlla i dati).

In una passata sola l'agente dice:
- se il nome della serie è quello giusto (e quale è, se no);
- quali altre serie dello scaffale sono in realtà la stessa, scritta con un wording diverso («serie sorelle»: i numeri
  sparpagliati in più cartelle), da unire;
- le correzioni ai dati dei singoli albi (numero, titolo, anno, edizione...), anche di quelli delle serie sorelle;
- le uscite reali e i numeri mancanti, contando anche quelli delle serie sorelle.

Pinakes ci aggiunge quello che sa da solo: i doppioni (lo stesso numero due volte) e quali numeri delle serie sorelle
ci sono già nella serie. Pinakes non scarica niente: un plugin può aggiungere ai mancanti dove trovarli (aggancio
«serie.mancanti» del pannello).

L'ultimo controllo di ogni serie resta salvato (kv «controllo_serie:<scaffale>|<serie>»): si riapre anche dopo aver
chiuso la finestra o ricaricato la pagina.
"""

from __future__ import annotations

import difflib
import re
from datetime import UTC, datetime
from pathlib import Path

from castarr.letture_serie import _norm

CAMPI = ("serie", "numero", "titolo", "edizione", "anno", "autore", "editore")
MAX_COPERTINE = 24             # copertine all'agente (~40 KB l'una: la richiesta resta sotto i 2 MB del servizio)
MAX_SORELLE = 12
PAROLE_VUOTE = {"il", "lo", "la", "i", "gli", "le", "l", "un", "una", "uno", "di", "del", "della", "dei", "degli", "delle",
                "dello", "da", "e", "ed", "in", "a", "al", "the", "of", "and", "n", "nr", "num", "vol", "volume", "serie",
                "edizione", "nuova", "speciale"}


def key(categoria: str, serie: str) -> str:
    return f"controllo_serie:{categoria}|{serie}"


def _words(s: str | None) -> set[str]:
    s = _norm_spaces(s)
    return {w for w in s.split() if w not in PAROLE_VUOTE and not w.isdigit() and len(w) > 1}


def _norm_spaces(s: str | None) -> str:
    import unicodedata
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).lower()
    s = re.sub(r"\((19|20)\d\d\)", " ", s)
    return re.sub(r"\W+", " ", s.replace("’", " ").replace("'", " ")).strip()


def simile(a: str, b: str) -> bool:
    """Due nomi di serie che potrebbero essere la stessa: stesso nome normalizzato, nomi molto vicini o
    parole importanti quasi tutte in comune («Almanacco della Paura» / «Almanacco Paura» / «Dylan Dog Almanacco della paura»)."""
    if not a or not b or a == b:
        return False
    na, nb = _norm(a), _norm(b)
    if na and na == nb:
        return True
    if difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8:
        return True
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return False
    comuni = wa & wb
    return len(comuni) >= min(len(wa), len(wb)) and len(comuni) >= max(1, min(2, min(len(wa), len(wb))))


def _albo(r) -> dict:
    """Un albo per l'agente, senza i campi vuoti (la richiesta resta corta: il servizio la taglia a 60000 caratteri)."""
    a = {"id": r["id"], "serie": r["serie"], "numero": r["numero"], "titolo": r["titolo"], "edizione": r["edizione"],
         "anno": r["anno"], "editore": r["editore"], "autore": r["autore"], "pagine": r["pagine"], "file": Path(r["path"]).name}
    return {k: v for k, v in a.items() if v not in (None, "") or k in ("id", "serie", "file")}


def _numkey(numero, edizione="") -> str:
    n = re.sub(r"^0+(?=\d)", "", str(numero or "").strip()).lower()
    return f"{(edizione or '').strip().lower()}|{n}"


def richiesta(db, categoria: str, serie: str) -> dict:
    """I dati per l'agente: gli albi della serie, le serie sorelle candidate con i loro albi, i nomi delle altre serie."""
    from castarr import letture_diario
    rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ? AND COALESCE(serie, '') = ?", (categoria, serie or "")).fetchall()
    if not rows:
        raise ValueError("nessun albo in questa serie")
    nomi = [r["serie"] for r in db.conn.execute(
        "SELECT serie, COUNT(*) AS n FROM letture WHERE categoria = ? AND serie IS NOT NULL AND serie != '' AND serie != ? "
        "GROUP BY serie ORDER BY n DESC", (categoria, serie or ""))]
    cand = [n for n in nomi if simile(serie, n)][:MAX_SORELLE]
    sorelle = []
    for n in cand:
        rs = db.conn.execute("SELECT * FROM letture WHERE categoria = ? AND serie = ?", (categoria, n)).fetchall()
        sorelle.append({"serie": n, "albi": [_albo(r) for r in rs][:120]})
    info = letture_diario.series_info(db, categoria).get(serie) or {}
    return {"serie": serie, "editore": rows[0]["editore"], "totale": info.get("totale"), "stato": info.get("stato"),
            "albi": [_albo(r) for r in rows][:400], "sorelle": sorelle,
            "altre_serie": [n for n in nomi if n not in cand][:400]}


def doppioni(albi: list[dict]) -> list[dict]:
    """Lo stesso numero (della stessa edizione) più di una volta: [{numero, edizione, albi: [{id, serie, file}]}]."""
    by: dict[str, list] = {}
    for a in albi:
        if a.get("numero") in (None, ""):
            continue
        by.setdefault(_numkey(a["numero"], a.get("edizione")), []).append(a)
    out = []
    for lst in by.values():
        if len(lst) > 1:
            out.append({"numero": lst[0]["numero"], "edizione": lst[0].get("edizione") or "",
                        "albi": [{"id": a["id"], "serie": a["serie"], "file": a["file"]} for a in lst]})
    return sorted(out, key=lambda d: (d["edizione"], _sortnum(d["numero"])))


def _sortnum(n) -> float:
    m = re.search(r"\d+(?:\.\d+)?", str(n or ""))
    return float(m.group()) if m else 1e9


def esito(req: dict, res: dict) -> dict:
    """Mette insieme la risposta dell'agente e quello che Pinakes sa da solo; scarta quello che non torna
    (albi che non sono della serie o delle sorelle, campi sconosciuti, serie sorelle inventate)."""
    serie = req["serie"]
    albi = {a["id"]: a for a in req["albi"]}
    sor_by = {s["serie"]: s for s in req["sorelle"]}
    for s in req["sorelle"]:
        for a in s["albi"]:
            albi.setdefault(a["id"], a)

    nome = res.get("nome") if isinstance(res.get("nome"), dict) else {}
    giusto = str(nome.get("giusto") or "").strip()[:200] or serie

    stesse = []
    for s in res.get("stessa_serie") or []:
        n = str((s or {}).get("serie") or "").strip() if isinstance(s, dict) else str(s or "").strip()
        if n in sor_by and n not in {x["serie"] for x in stesse}:
            stesse.append({"serie": n, "perche": str((s or {}).get("perche") or "")[:400] if isinstance(s, dict) else "",
                           "albi": len(sor_by[n]["albi"])})
    # numeri delle sorelle che ci sono già nella serie: unendo diventano doppioni
    mine = {_numkey(a["numero"], a.get("edizione")) for a in req["albi"] if a.get("numero")}
    for s in stesse:
        s["numeri"] = sorted({a["numero"] for a in sor_by[s["serie"]]["albi"] if a.get("numero")}, key=_sortnum)
        s["gia_presenti"] = sorted({a["numero"] for a in sor_by[s["serie"]]["albi"]
                                    if a.get("numero") and _numkey(a["numero"], a.get("edizione")) in mine}, key=_sortnum)

    proposte, rinomina = [], []
    for p in res.get("proposte") or []:
        try:
            pid = int(p.get("id"))
        except (TypeError, ValueError, AttributeError):
            continue
        campo = p.get("campo")
        if campo == "file" and pid in albi:            # i dati sono giusti, è il nome del file che sbaglia
            if pid not in {x["id"] for x in rinomina}:
                rinomina.append({"id": pid, "perche": str(p.get("perche") or "")[:400]})
            continue
        if pid not in albi or campo not in CAMPI:
            continue
        val = p.get("valore")
        val = "" if val is None else str(val)[:300]
        if str(albi[pid].get(campo) or "") == val:
            continue
        proposte.append({"id": pid, "campo": campo, "valore": val, "perche": str(p.get("perche") or "")[:400]})

    uniti = list(req["albi"]) + [a for s in stesse for a in sor_by[s["serie"]]["albi"]]
    presenti = {_numkey(a["numero"]).split("|", 1)[1] for a in uniti if a.get("numero")}
    mancanti = []
    for n in res.get("mancanti") or []:
        k = _numkey(n).split("|", 1)[1]
        if k and k not in presenti and str(n) not in mancanti:
            mancanti.append(str(n).strip()[:20])
    try:
        totale = int(res["totale"]) if res.get("totale") not in (None, "") else req.get("totale")
    except (TypeError, ValueError):
        totale = req.get("totale")
    dove = [{"numeri": str(d.get("numeri") or "")[:100], "fonte": str(d.get("fonte") or "")[:300], "nota": str(d.get("nota") or "")[:300]}
            for d in (res.get("dove") or []) if isinstance(d, dict)]
    return {
        "serie": serie,
        "nome": {"attuale": serie, "giusto": giusto, "cambia": giusto != serie, "perche": str(nome.get("perche") or "")[:600]},
        "stessa_serie": stesse,
        "doppioni": doppioni(uniti),
        "proposte": proposte, "rinomina": rinomina,
        "albi": {str(i): {k: a.get(k) for k in ("serie", "numero", "edizione", "titolo", "anno", "file")} for i, a in albi.items()},
        "totale": totale, "stato": str(res.get("stato") or req.get("stato") or "")[:30],
        "mancanti": sorted(mancanti, key=_sortnum), "dove": dove,
        "note": str(res.get("note") or "")[:1500],
    }


def salva(db, categoria: str, serie: str, risultato: dict | None, errore: str | None = None) -> dict:
    prima = db.get_json(key(categoria, serie)) or {}
    v = {"quando": datetime.now(UTC).isoformat(timespec="seconds"), "risultato": risultato, "errore": errore,
         "indicazioni": prima.get("indicazioni") or []}
    db.set_json(key(categoria, serie), v)
    return v


MAX_INDICAZIONI = 20


def indicazioni(db, categoria: str, serie: str, nuova: str | None = None, azzera: bool = False, chiave: str | None = None) -> list[str]:
    """Le indicazioni che hai dato all'agente per questa serie («il n. 12 è uno speciale», «Almanacco Paura è un'altra
    testata»...): restano col controllo e valgono anche per quelli dopo, finché non le togli.
    chiave: un'altra voce del kv (es. le indicazioni di «Riconosci» di un albo)."""
    chiave = chiave or key(categoria, serie)
    v = db.get_json(chiave) or {}
    lst = [] if azzera else list(v.get("indicazioni") or [])
    t = (nuova or "").strip()[:1000]
    if t and t not in lst:
        lst = (lst + [t])[-MAX_INDICAZIONI:]
    v["indicazioni"] = lst
    db.set_json(chiave, v)
    return lst


def chiave_riconosci(lid: int) -> str:
    return f"riconosci_indicazioni:{int(lid)}"


def testo_indicazioni(lst: list[str]) -> str | None:
    """Le indicazioni come le legge l'agente (campo «testo» della richiesta)."""
    if not lst:
        return None
    return ("Indicazioni di chi usa Pinakes, che conosce la sua collezione: valgono più delle tue deduzioni e del web; "
            "se una contraddice quello che trovi, seguila e spiegalo nelle note.\n- " + "\n- ".join(lst))


def ultimo(db, categoria: str, serie: str) -> dict | None:
    """L'ultimo controllo, senza le proposte già applicate (il dato dell'albo è già quello proposto) né gli albi spariti."""
    v = db.get_json(key(categoria, serie))
    r = (v or {}).get("risultato")
    if r and r.get("proposte"):
        ids = sorted({int(p["id"]) for p in r["proposte"]})
        marks = ",".join("?" * len(ids))
        rows = {x["id"]: x for x in db.conn.execute(f"SELECT * FROM letture WHERE id IN ({marks})", ids)}
        r["proposte"] = [p for p in r["proposte"] if p["id"] in rows and str(rows[p["id"]][p["campo"]] or "") != p["valore"]]
    if r and r.get("rinomina"):                         # i file già rinominati non si propongono più
        ids = [int(x["id"]) for x in r["rinomina"]]
        rows = {x["id"]: Path(x["path"]).name for x in db.conn.execute(
            f"SELECT id, path FROM letture WHERE id IN ({','.join('?' * len(ids))})", ids)}
        albi = r.get("albi") or {}
        r["rinomina"] = [x for x in r["rinomina"] if x["id"] in rows and rows[x["id"]] == (albi.get(str(x["id"])) or {}).get("file")]
    return v


def dopo_unione(db, categoria: str, sorgenti: list[str], dest: str) -> None:
    """Dopo una rinomina o un'unione l'ultimo controllo resta: passa al nome nuovo e toglie quello che è fatto
    (il nome giusto, le serie sorelle già unite), così le altre proposte restano da applicare."""
    for s in sorgenti:
        v = db.get_json(key(categoria, s))
        if v and v.get("risultato") and not db.get_json(key(categoria, dest)):
            db.set_json(key(categoria, dest), v)
        if v is not None:
            db.conn.execute("DELETE FROM kv WHERE key = ?", (key(categoria, s),))
    v = db.get_json(key(categoria, dest))
    r = (v or {}).get("risultato")
    if not r:
        db.commit()
        return
    r["serie"] = dest
    nome = r.get("nome") or {}
    nome["attuale"] = dest
    nome["cambia"] = bool(nome.get("giusto")) and nome["giusto"] != dest
    r["nome"] = nome
    r["stessa_serie"] = [x for x in r.get("stessa_serie") or [] if x.get("serie") not in sorgenti and x.get("serie") != dest]
    for a in list((r.get("albi") or {}).values()) + [x for d in r.get("doppioni") or [] for x in d.get("albi") or []]:
        if a.get("serie") in sorgenti:
            a["serie"] = dest
    db.set_json(key(categoria, dest), v)


def _sospetto(a: dict) -> int:
    """0 se il nome del file non torna con i dati (numero o serie che non ci sono): quegli albi l'agente li guarda prima."""
    f = _norm_spaces(a.get("file"))
    n = re.sub(r"^0+(?=\d)", "", str(a.get("numero") or ""))
    num_ok = not n or re.search(rf"(?<!\d)0*{re.escape(n)}(?!\d)", f) is not None
    serie_ok = not _words(a.get("serie")) or bool(_words(a.get("serie")) & set(f.split()))
    return 0 if not (num_ok and serie_ok) else 1


def copertine(db, settings, req: dict, limite: int = MAX_COPERTINE) -> list[dict]:
    """Le copertine per l'agente ({id, jpeg base64}): prima gli albi col nome del file che non torna, poi gli altri.
    La copertina conta più del nome del file."""
    import base64

    from castarr import letture_copertine
    albi = sorted(req["albi"], key=lambda a: (_sospetto(a), _sortnum(a.get("numero"))))
    out, tot = [], 0
    for a in albi:
        if len(out) >= limite or tot > 1_500_000:      # sotto i 2 MB che accetta anche il servizio agente di prima
            break
        row = db.conn.execute("SELECT * FROM letture WHERE id = ?", (a["id"],)).fetchone()
        try:
            data = letture_copertine.cover(db, settings, row) if row else None
        except Exception:  # noqa: BLE001 - una copertina che non si legge non ferma il controllo
            data = None
        if data and len(data) <= 200 * 1024:
            out.append({"id": a["id"], "jpeg": base64.b64encode(data).decode()})
            tot += len(out[-1]["jpeg"])
    return out


def rinomina_file(db, settings, categoria: str, serie: str, ids: list[int], applica: bool = False) -> dict:
    """I file da rinominare (i dati sono giusti, il nome no): i dati si confermano (fonte «agente», visti sulla copertina)
    e i file prendono il nome del modello del catalogo, come «Sistema i file». Ritorna il piano di letture_ordina."""
    from castarr import letture_ordina
    ids = [int(i) for i in ids]
    if not ids:
        raise ValueError("nessun file scelto")
    if applica:
        marks = ",".join("?" * len(ids))
        db.conn.execute(f"UPDATE letture SET fonte = 'agente' WHERE id IN ({marks}) AND categoria = ? "
                        f"AND COALESCE(fonte, '') NOT IN ({','.join('?' * len(letture_ordina.CONFERMATI))})",
                        (*ids, categoria, *letture_ordina.CONFERMATI))
        db.commit()
        return letture_ordina.plan(db, settings, categoria, serie or None, ids)
    p = letture_ordina.plan(db, settings, categoria, serie or None, ids)
    # in anteprima quelli coi dati «dal nome» si mostrano come se fossero confermati: lo saranno applicando
    nome = [x["id"] for x in p["restano"] if x["perche"].startswith("dati ricavati")]
    if nome:
        save = db.conn.execute(f"SELECT id, fonte FROM letture WHERE id IN ({','.join('?' * len(nome))})", nome).fetchall()
        db.conn.execute(f"UPDATE letture SET fonte = 'agente' WHERE id IN ({','.join('?' * len(nome))})", nome)
        try:
            p = letture_ordina.plan(db, settings, categoria, serie or None, ids)
        finally:
            for r in save:
                db.conn.execute("UPDATE letture SET fonte = ? WHERE id = ?", (r["fonte"], r["id"]))
            db.conn.commit()
    return p


def serie_della_libreria(res: dict, attuale: str | None, esistenti: list[str]) -> str | None:
    """La serie proposta dal riconoscimento, con il nome ESATTO di una serie che c'è già nel catalogo.
    - stesso nome a meno di maiuscole, articoli, trattini: quello del catalogo;
    - l'agente ha lasciato la serie com'era (o niente) ma nelle note o nel titolo c'è una serie del catalogo più precisa
      che la contiene («Dylan Dog» → «Dylan Dog Color Fest»): quella."""
    prop = (res.get("serie") or "").strip() or None
    by = {_norm(n): n for n in esistenti if _norm(n)}
    if prop and _norm(prop) != _norm(attuale):
        return by.get(_norm(prop), prop)
    base = _norm(prop or attuale)
    testo = _norm(" ".join(str(res.get(k) or "") for k in ("note", "titolo", "trama")))
    if base and testo:
        piu = [n for k, n in by.items() if k != base and ((k.startswith(base) and k in testo) or (base + k) in testo)]
        if piu:
            return max(piu, key=len)
    return by.get(_norm(prop), prop) if prop else None
