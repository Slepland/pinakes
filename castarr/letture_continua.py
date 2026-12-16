"""«Continua a leggere», come «Continua a guardare»: gli albi e i libri iniziati e non finiti, poi il prossimo albo
delle serie che stai leggendo (l'ultimo finito negli ultimi GIORNI giorni). Dalla Home e dalla pagina di un catalogo:
segna letto, ho letto tutta la serie, togli da qui (torna se leggi qualcosa della serie dopo)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from castarr import letture, letture_diario, letture_edizioni

GIORNI = 60                      # una serie letta negli ultimi 60 giorni propone il prossimo albo
NASCOSTI = "letture:continua_nascosti"     # {"cat|serie" o "id:N": iso}: tolti da «Continua a leggere»


def _order(r) -> tuple:
    return (r["ordine"] is None, r["ordine"] or 0, r["numero"] or "", r["titolo"] or "")


def _key(r) -> str | None:
    return f"{r['categoria']}|{r['serie']}" if r["serie"] else None


def _item(r, prossimo: bool, quando: str | None) -> dict:
    d = letture.row_dict(r)
    d.pop("trama", None)
    pages = r["pagine"] or 0
    d.update({"prossimo": prossimo, "quando": quando,
              "progresso": round(min(1.0, (r["pagina_letta"] or 0) / pages), 3) if pages and not prossimo else None})
    return d


def items(db, categoria: str | None = None, now: datetime | None = None) -> list[dict]:
    """Prima gli iniziati (dal più recente), poi il prossimo albo di ogni serie in lettura che non ne ha già uno iniziato."""
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=GIORNI)).isoformat(timespec="seconds")
    where, args = "", []
    if categoria:
        where, args = " AND categoria = ?", [categoria]
    hidden = db.get_json(NASCOSTI) or {}
    last = {r[0]: r[1] for r in db.conn.execute("SELECT lettura, MAX(quando) FROM letture_eventi GROUP BY lettura")}
    out, busy = [], set()
    started = db.conn.execute("SELECT * FROM letture WHERE " + letture_diario.INIZIATO_SQL + where, args).fetchall()
    for r in sorted(started, key=lambda r: last.get(r["id"]) or r["aggiunto"] or "", reverse=True):
        when = last.get(r["id"]) or ""
        h = hidden.get(f"id:{r['id']}")
        if h and h >= when:
            continue                                 # tolto da qui: torna se lo riprendi
        out.append(_item(r, False, when or None))
        if _key(r):
            busy.add(_key(r))
    # le serie in lettura: l'ultimo albo finito di recente, e il primo non letto dopo di lui (stessa edizione, se c'è)
    done = db.conn.execute(
        "SELECT l.*, MAX(e.quando) AS finito_il FROM letture_eventi e JOIN letture l ON l.id = e.lettura "
        "WHERE e.tipo = 'finito' AND e.quando >= ? AND l.serie IS NOT NULL AND l.letto = 1" + where.replace("categoria", "l.categoria")
        + " GROUP BY l.id ORDER BY finito_il DESC", [since, *args]).fetchall()
    seen = set()
    for r in done:
        k = _key(r)
        if k in seen or k in busy:
            continue
        seen.add(k)
        if (hidden.get(k) or "") >= r["finito_il"]:
            continue                                 # tolta da qui: torna se leggi qualcosa della serie dopo
        nxt = _next(db, r)
        if nxt is not None:
            out.append(_item(nxt, True, r["finito_il"]))
    return out


def _next(db, r):
    """Il prossimo albo da leggere dopo r: della sua edizione, o di un'edizione intercambiabile con la sua (l'originale
    prima, poi le ristampe) se la serie ne ha; i numeri già letti in un'altra edizione del gruppo si saltano."""
    rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ? AND serie = ?", (r["categoria"], r["serie"])).fetchall()
    grp = letture_edizioni.group(db, r["categoria"], r["serie"], r["edizione"])
    mine = [x for x in rows if letture_edizioni.nome(x["edizione"]) in grp]
    done = letture_edizioni.read_numbers(mine, grp) if len(grp) > 1 else set()
    todo = [x for x in mine if not x["letto"] and not letture_diario.started(x)
            and not (x["numero"] and letture_edizioni.numkey(x["numero"]) in done)]
    if len(grp) > 1:
        todo = letture_edizioni.merged(todo, grp)
    return min((x for x in todo if _order(x) > _order(r)), key=_order, default=None)


def act(db, lid: int, azione: str) -> dict:
    """letto: segna letto l'albo; serie: segna letti tutti gli albi della serie; togli: non lo propone più (fino alla
    prossima lettura della serie)."""
    r = db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone()
    if r is None:
        raise KeyError("lettura sconosciuta")
    if azione == "nonletto":
        out = letture_diario.unread(db, lid)
        data = dict(db.get_json(NASCOSTI) or {})                 # la serie non ripropone subito il prossimo
        if _key(r):
            data[_key(r)] = letture_diario._now()
        data.pop(f"id:{lid}", None)
        db.set_json(NASCOSTI, data)
        return out
    if azione == "togli":
        data = dict(db.get_json(NASCOSTI) or {})
        data[_key(r) or f"id:{lid}"] = letture_diario._now()
        if _key(r):
            data[f"id:{lid}"] = data[_key(r)]
        db.set_json(NASCOSTI, data)
        return {"tolti": 1}
    if azione not in ("letto", "serie"):
        raise ValueError("azione: letto, serie, togli o nonletto")
    rows = [r] if azione == "letto" or not r["serie"] else db.conn.execute(
        "SELECT * FROM letture WHERE categoria = ? AND serie = ? AND letto = 0", (r["categoria"], r["serie"])).fetchall()
    for x in rows:
        if x["letto"]:
            continue
        letture_diario.record(db, x, {"letto": True})
        db.conn.execute("UPDATE letture SET letto = 1 WHERE id = ?", (x["id"],))
    return {"letti": len([x for x in rows if not x["letto"]])}


def _brief(r) -> dict:
    return {"id": r["id"], "numero": r["numero"], "titolo": r["titolo"], "letto": bool(r["letto"]),
            "iniziato": letture_diario.started(r)}


def neighbours(db, lid: int) -> dict:
    """I collegamenti rapidi della pagina di un albo: il precedente e il successivo nella serie (stessa edizione, se
    la serie ne ha più d'una, o le edizioni intercambiabili con la sua), il primo e l'ultimo, il primo non letto.
    Senza serie: niente."""
    r = db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone()
    if r is None:
        raise KeyError("lettura sconosciuta")
    out = {"categoria": r["categoria"], "serie": r["serie"], "albi": 0, "posizione": None,
           "precedente": None, "successivo": None, "primo": None, "ultimo": None, "da_leggere": None}
    if not r["serie"]:
        return out
    rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ? AND serie = ?", (r["categoria"], r["serie"])).fetchall()
    ed = r["edizione"] if "edizione" in r.keys() else None
    grp = letture_edizioni.group(db, r["categoria"], r["serie"], ed)
    same = [x for x in rows if letture_edizioni.nome(x["edizione"]) in grp]
    done = letture_edizioni.read_numbers(same, grp) if len(grp) > 1 else set()
    if len(grp) > 1:                              # edizioni intercambiabili: un albo per numero, l'originale prima
        same = letture_edizioni.merged(same, grp, r)
    rows = sorted(same or rows, key=_order)
    i = next(k for k, x in enumerate(rows) if x["id"] == r["id"])
    unread = next((x for x in rows if not x["letto"] and x["id"] != r["id"]
                   and not (x["numero"] and letture_edizioni.numkey(x["numero"]) in done)), None)
    out.update({"albi": len(rows), "posizione": i + 1, "edizione": ed,
                "precedente": _brief(rows[i - 1]) if i > 0 else None,
                "successivo": _brief(rows[i + 1]) if i + 1 < len(rows) else None,
                "primo": _brief(rows[0]) if i > 0 else None, "ultimo": _brief(rows[-1]) if i + 1 < len(rows) else None,
                "da_leggere": _brief(unread) if unread else None})
    return out
