"""Le edizioni di una serie a fumetti (tabella `edizioni`, vedi castarr/db.py).

Ogni edizione ha una riga: catalogo, serie, nome ('' = l'edizione senza nome). Una per serie è l'**originale**, quella
di riferimento. Le altre hanno una numerazione:
- **intercambiabile**: il n. 22 della ristampa è la stessa storia del n. 22 dell'originale (le ristampe di Dylan Dog).
  Si legge al posto dell'originale: un numero che hai solo in ristampa non manca, «Continua a leggere» e il
  successivo nella pagina dell'albo prendono la ristampa quando l'originale non c'è, e un numero letto in una
  edizione conta come letto anche nelle altre del gruppo;
- **diversa**: i numeri non corrispondono (il 22 della raccolta = 44-45 dell'originale): niente scambio.

Gli albi restano legati alla loro edizione con il campo `letture.edizione` (il nome): scansione, agente e rinomine
lavorano come prima. La tabella si allinea agli albi con sync(): nasce una riga per ogni edizione nuova, sparisce
quella rimasta senza albi. L'originale di una serie che non ce l'ha è quella senza nome, se no quella con più albi.
"""

from __future__ import annotations

from castarr.letture_diario import _num

INTERCAMBIABILE, DIVERSA = "intercambiabile", "diversa"
NUMERAZIONI = (INTERCAMBIABILE, DIVERSA)


def nome(ed) -> str:
    return (ed or "").strip()


def numkey(numero) -> str:
    """'022' e '22' sono lo stesso numero."""
    return _num(numero).lower()


def sync(db, categoria: str | None = None, serie: str | None = None) -> None:
    """Allinea la tabella agli albi (tutti, di un catalogo o di una serie)."""
    where, args = "", []
    if categoria is not None:
        where, args = " AND categoria = ?", [categoria]
        if serie is not None:
            where, args = where + " AND serie = ?", [*args, serie]
    have = {(r[0], r[1], nome(r[2])): r[3] for r in db.conn.execute(
        "SELECT categoria, serie, COALESCE(edizione, ''), COUNT(*) FROM letture "
        "WHERE tipo = 'fumetto' AND serie IS NOT NULL AND serie != ''" + where + " GROUP BY 1, 2, 3", args)}
    rows = {(r["categoria"], r["serie"], r["nome"]): r for r in db.conn.execute(
        "SELECT * FROM edizioni WHERE 1 = 1" + where, args)}
    gone = [rows[k]["id"] for k in rows if k not in have]
    new = [k for k in have if k not in rows]
    if gone:
        db.conn.executemany("DELETE FROM edizioni WHERE id = ?", [(i,) for i in gone])
    if new:
        db.conn.executemany("INSERT OR IGNORE INTO edizioni (categoria, serie, nome) VALUES (?, ?, ?)", new)
    if not gone and not new:
        return
    groups: dict = {}
    for (c, s, e), n in have.items():
        groups.setdefault((c, s), {})[e] = n
    with_original = {(r[0], r[1]) for r in db.conn.execute(
        "SELECT categoria, serie FROM edizioni WHERE originale = 1" + where, args)}
    for (c, s), eds in groups.items():
        if (c, s) in with_original:
            continue
        pick = "" if "" in eds else max(eds, key=lambda e: (eds[e], e == "", e))
        db.conn.execute("UPDATE edizioni SET originale = 1 WHERE categoria = ? AND serie = ? AND nome = ?", (c, s, pick))


def _dict(r, albi: int | None = None) -> dict:
    d = {"nome": r["nome"], "originale": bool(r["originale"]), "numerazione": r["numerazione"], "posizione": r["posizione"]}
    if albi is not None:
        d["albi"] = albi
    return d


def _sort(r) -> tuple:
    return (not r["originale"], r["posizione"], r["nome"] == "", r["nome"].lower())


def of(db, categoria: str, serie: str) -> list[dict]:
    """Le edizioni di una serie: prima l'originale, poi in ordine di preferenza."""
    sync(db, categoria, serie)
    counts = {nome(r[0]): r[1] for r in db.conn.execute(
        "SELECT COALESCE(edizione, ''), COUNT(*) FROM letture WHERE categoria = ? AND serie = ? GROUP BY 1", (categoria, serie))}
    rows = db.conn.execute("SELECT * FROM edizioni WHERE categoria = ? AND serie = ?", (categoria, serie)).fetchall()
    return [_dict(r, counts.get(r["nome"], 0)) for r in sorted(rows, key=_sort)]


def all_of(db, categoria: str) -> dict:
    """serie -> [edizioni] delle serie di un catalogo con più di un'edizione (per la pagina del catalogo)."""
    sync(db, categoria)
    out: dict = {}
    for r in sorted(db.conn.execute("SELECT * FROM edizioni WHERE categoria = ?", (categoria,)).fetchall(), key=_sort):
        out.setdefault(r["serie"], []).append(_dict(r))
    return {s: eds for s, eds in out.items() if len(eds) > 1}


def interchangeable(eds: list[dict]) -> list[str]:
    """I nomi delle edizioni che si leggono una al posto dell'altra, in ordine di preferenza (l'originale prima).
    Vuota se la serie non ne ha almeno due."""
    names = [e["nome"] for e in eds if e["originale"] or e["numerazione"] == INTERCAMBIABILE]
    return names if len(names) > 1 else []


def group(db, categoria: str, serie: str, ed) -> list[str]:
    """Le edizioni scambiabili con quella dell'albo, in ordine di preferenza; [ed] se non ce ne sono."""
    rows = db.conn.execute("SELECT * FROM edizioni WHERE categoria = ? AND serie = ?", (categoria, serie)).fetchall()
    names = interchangeable([_dict(r) for r in sorted(rows, key=_sort)])
    return names if nome(ed) in names else [nome(ed)]


def update(db, categoria: str, serie: str, ed: str, *, originale: bool | None = None, numerazione: str | None = None,
           posizione: int | None = None, nuovo_nome: str | None = None) -> list[dict]:
    """Cambia un'edizione: originale (diventa quella di riferimento), numerazione, preferenza o nome. Rinominarla
    cambia l'edizione di tutti i suoi albi (correzione a mano: la scansione non la rimette)."""
    sync(db, categoria, serie)
    ed = nome(ed)
    row = db.conn.execute("SELECT * FROM edizioni WHERE categoria = ? AND serie = ? AND nome = ?", (categoria, serie, ed)).fetchone()
    if row is None:
        raise KeyError("edizione sconosciuta")
    if numerazione is not None:
        if numerazione not in NUMERAZIONI:
            raise ValueError("numerazione: intercambiabile o diversa")
        db.conn.execute("UPDATE edizioni SET numerazione = ? WHERE id = ?", (numerazione, row["id"]))
    if posizione is not None:
        db.conn.execute("UPDATE edizioni SET posizione = ? WHERE id = ?", (int(posizione), row["id"]))
    if originale:
        db.conn.execute("UPDATE edizioni SET originale = (id = ?) WHERE categoria = ? AND serie = ?", (row["id"], categoria, serie))
    if nuovo_nome is not None and nome(nuovo_nome) != ed:
        new = nome(nuovo_nome)[:60]
        if db.conn.execute("SELECT 1 FROM edizioni WHERE categoria = ? AND serie = ? AND nome = ?", (categoria, serie, new)).fetchone():
            raise ValueError(f"la serie ha già l'edizione «{new or 'senza nome'}»: sposta gli albi per unirle")
        db.conn.execute("UPDATE letture SET edizione = ?, fonte = 'manuale' WHERE categoria = ? AND serie = ? "
                        "AND COALESCE(edizione, '') = ?", (new or None, categoria, serie, ed))
        db.conn.execute("UPDATE edizioni SET nome = ? WHERE id = ?", (new, row["id"]))
    return of(db, categoria, serie)


def merged(rows: list, grp: list[str], current=None) -> list:
    """Gli albi di un gruppo di edizioni scambiabili, uno per numero: quello aperto se è di quel numero, se no
    quello dell'edizione preferita. Gli albi senza numero restano tutti."""
    pref = {e: i for i, e in enumerate(grp)}
    best: dict = {}
    for x in rows:
        ed = nome(x["edizione"])
        if ed not in pref:
            continue
        k = numkey(x["numero"]) if x["numero"] else f"id:{x['id']}"
        if current is not None and x["id"] == current["id"]:
            best[k] = (-1, x)
        elif k not in best or pref[ed] < best[k][0]:
            best[k] = (pref[ed], x)
    return [x for _, x in best.values()]


def read_numbers(rows: list, grp: list[str]) -> set[str]:
    """I numeri letti in almeno un'edizione del gruppo."""
    names = set(grp)
    return {numkey(x["numero"]) for x in rows if x["letto"] and x["numero"] and nome(x["edizione"]) in names}
