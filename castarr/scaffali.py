"""Scaffali: raccolte trasversali di quello che hai già (issue #60, rivisto).

Uno scaffale raccoglie titoli della libreria che stanno insieme (Dragon Ball: i film, le serie TV e i fumetti;
Tolkien: i libri e i film; «Natale»...), di qualunque catalogo: non è più legato a un catalogo. Un titolo può
stare su più scaffali, senza duplicare i file. Gli scaffali hanno una voce di menù loro («Scaffali», quando ce
n'è almeno uno) e l'agente aiuta a riempirli con quello che c'è in libreria (scaffali_proposte.py).

Prima c'erano etichette (#25) e collane (#46), che erano già la stessa cosa: `ensure` le porta qui,
una per una, con nome e titoli. Non si perde niente. Gli scaffali di un catalogo (#68) diventano scaffali e
basta; due con lo stesso nome in cataloghi diversi diventano uno solo, con i titoli di tutti e due.

Cosa sta su uno scaffale (tipo, ref):
- «serie», «film»: l'id del titolo;
- «lettura»: l'id di un albo o di un libro;
- «serie_letture»: una serie di fumetti intera, «<catalogo>/<nome della serie>» (vale per tutti i suoi albi).
"""

from __future__ import annotations

TIPI = ("serie", "film", "lettura", "serie_letture")


class ScaffaleError(ValueError):
    pass


def ensure(db) -> None:
    db.conn.executescript("""
CREATE TABLE IF NOT EXISTS scaffali (
    id          INTEGER PRIMARY KEY,
    nome        TEXT NOT NULL,
    descrizione TEXT                   -- cosa raccoglie, in parole tue (la legge anche l'agente)
);
CREATE TABLE IF NOT EXISTS scaffali_titoli (
    scaffale INTEGER NOT NULL REFERENCES scaffali(id) ON DELETE CASCADE,
    tipo     TEXT NOT NULL,
    ref      TEXT NOT NULL,
    PRIMARY KEY (scaffale, tipo, ref)
);
""")
    _migrate(db)
    _drop_catalog(db)


def _drop_catalog(db) -> None:
    """Gli scaffali di un catalogo (#68) diventano trasversali: via la colonna, uniti quelli con lo stesso nome."""
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(scaffali)")}
    if "catalogo" not in cols:
        return
    with db.conn:
        if "descrizione" not in cols:
            db.conn.execute("ALTER TABLE scaffali ADD COLUMN descrizione TEXT")
        keep: dict[str, int] = {}
        for r in db.conn.execute("SELECT id, nome FROM scaffali ORDER BY id").fetchall():
            k = " ".join(str(r[1]).split()).lower()
            if k not in keep:
                keep[k] = r[0]
                continue
            db.conn.execute("INSERT OR IGNORE INTO scaffali_titoli(scaffale, tipo, ref) "
                            "SELECT ?, tipo, ref FROM scaffali_titoli WHERE scaffale = ?", (keep[k], r[0]))
            db.conn.execute("DELETE FROM scaffali_titoli WHERE scaffale = ?", (r[0],))
            db.conn.execute("DELETE FROM scaffali WHERE id = ?", (r[0],))
        db.conn.execute("ALTER TABLE scaffali DROP COLUMN catalogo")


def _migrate(db) -> None:
    """Etichette e collane (le tabelle di prima, issue #25 e #46) diventano scaffali, con gli stessi id."""
    old = {r[0] for r in db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('etichette', 'etichette_titoli')")}
    if not old:
        return
    with db.conn:
        if "etichette" in old:
            cols = {r[1] for r in db.conn.execute("PRAGMA table_info(scaffali)")}
            if "catalogo" in cols:
                db.conn.execute("INSERT OR IGNORE INTO scaffali(id, nome, catalogo) SELECT id, nome, scaffale FROM etichette")
            else:
                db.conn.execute("INSERT OR IGNORE INTO scaffali(id, nome) SELECT id, nome FROM etichette")
        if "etichette_titoli" in old:
            db.conn.execute("INSERT OR IGNORE INTO scaffali_titoli(scaffale, tipo, ref) "
                            "SELECT etichetta, tipo, ref FROM etichette_titoli WHERE etichetta IN (SELECT id FROM scaffali)")
            db.conn.execute("DROP TABLE etichette_titoli")
        if "etichette" in old:
            db.conn.execute("DROP TABLE etichette")


def _clean_name(nome) -> str:
    n = " ".join(str(nome or "").split())[:60]
    if not n:
        raise ScaffaleError("serve un nome")
    return n


def _clean_text(t) -> str | None:
    t = str(t or "").strip()[:500]
    return t or None


def elenco(db) -> list[dict]:
    ensure(db)
    out = []
    for r in db.conn.execute(
            "SELECT s.id, s.nome, s.descrizione, COUNT(t.ref) AS n FROM scaffali s LEFT JOIN scaffali_titoli t ON t.scaffale = s.id "
            "GROUP BY s.id ORDER BY s.nome COLLATE NOCASE"):
        out.append({"id": r["id"], "nome": r["nome"], "descrizione": r["descrizione"], "titoli": r["n"]})
    return out


def _same(db, nome: str, skip: int | None = None) -> bool:
    return db.conn.execute("SELECT 1 FROM scaffali WHERE nome = ? COLLATE NOCASE AND id != ?",
                           (nome, skip or 0)).fetchone() is not None


def crea(db, nome, descrizione=None) -> dict:
    ensure(db)
    nome = _clean_name(nome)
    if _same(db, nome):
        raise ScaffaleError(f"c'è già lo scaffale «{nome}»")
    cur = db.conn.execute("INSERT INTO scaffali(nome, descrizione) VALUES(?, ?)", (nome, _clean_text(descrizione)))
    db.commit()
    return {"id": cur.lastrowid, "nome": nome, "descrizione": _clean_text(descrizione), "titoli": 0}


def modifica(db, sid: int, data: dict) -> dict:
    ensure(db)
    r = db.conn.execute("SELECT * FROM scaffali WHERE id = ?", (sid,)).fetchone()
    if not r:
        raise ScaffaleError("scaffale sconosciuto")
    nome = _clean_name(data["nome"]) if "nome" in data else r["nome"]
    descr = _clean_text(data["descrizione"]) if "descrizione" in data else r["descrizione"]
    if _same(db, nome, sid):
        raise ScaffaleError(f"c'è già lo scaffale «{nome}»")
    db.conn.execute("UPDATE scaffali SET nome = ?, descrizione = ? WHERE id = ?", (nome, descr, sid))
    db.commit()
    return next(s for s in elenco(db) if s["id"] == sid)


def elimina(db, sid: int) -> dict:
    ensure(db)
    db.conn.execute("DELETE FROM scaffali_titoli WHERE scaffale = ?", (sid,))
    if not db.conn.execute("DELETE FROM scaffali WHERE id = ?", (sid,)).rowcount:
        raise ScaffaleError("scaffale sconosciuto")
    db.commit()
    return {"eliminato": sid}


def assegna(db, sid: int, tipo: str, ref, on: bool = True) -> dict:
    ensure(db)
    if tipo not in TIPI:
        raise ScaffaleError("tipo sconosciuto")
    ref = str(ref or "").strip()
    if not ref:
        raise ScaffaleError("manca il titolo")
    if not db.conn.execute("SELECT 1 FROM scaffali WHERE id = ?", (sid,)).fetchone():
        raise ScaffaleError("scaffale sconosciuto")
    if on:
        db.conn.execute("INSERT OR IGNORE INTO scaffali_titoli(scaffale, tipo, ref) VALUES(?, ?, ?)", (sid, tipo, ref))
    else:
        db.conn.execute("DELETE FROM scaffali_titoli WHERE scaffale = ? AND tipo = ? AND ref = ?", (sid, tipo, ref))
    db.commit()
    return {"scaffali": di(db, tipo).get(ref, [])}


def di(db, tipo: str) -> dict[str, list[str]]:
    """ref → nomi degli scaffali, per un tipo."""
    ensure(db)
    out: dict[str, list[str]] = {}
    for r in db.conn.execute("SELECT t.ref, s.nome FROM scaffali_titoli t JOIN scaffali s ON s.id = t.scaffale "
                             "WHERE t.tipo = ? ORDER BY s.nome COLLATE NOCASE", (tipo,)):
        out.setdefault(r["ref"], []).append(r["nome"])
    return out


def ids_di(db, tipo: str, ref) -> list[int]:
    ensure(db)
    return [r[0] for r in db.conn.execute("SELECT scaffale FROM scaffali_titoli WHERE tipo = ? AND ref = ?", (tipo, str(ref)))]
