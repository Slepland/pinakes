"""Primo avvio, backup e trasloco del database.

Il database (castarr.db) tiene tutto quello che non sta nel file di configurazione: la
libreria con le scelte fatte (cosa segui, categorie scelte a mano, numerazioni corrette,
visti), le impostazioni cambiate dal pannello, le regole e i dati dei plugin.

- Backup: una copia al giorno in <cartella del database>/backup, tenute le ultime 7.
  Buttare castarr.db non le tocca: al primo avvio si può ripartire dall'ultima.
- Esporta/Importa: un file JSON con libreria e scelte (senza cache e registri). Le chiavi e
  le password restano fuori, a meno di chiederle esplicitamente.
- Primo avvio (issue #50): utente e condizioni d'uso, poi il pannello. Il ciclo è acceso da subito. I plugin
  aggiungono allo stato del primo avvio quello che serve a loro (aggancio «avvio.stato»).
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from castarr.db import Database, now_iso

STATE = "primo_avvio"        # {"disclaimer": iso|None}
BACKUP_KEY = "ultimo_backup"
KEEP = 7
FORMAT = "castarr-esportazione"
VERSION = 1

# tabelle esportate: la libreria e le scelte; non i registri (ricerche, ciclo di vita) né le cache
TABLES = ("shows", "movies", "episodes", "episode_alias", "lifecycle_rules")
# chiavi del kv esportate (scelte dell'utente); le altre sono cache o segreti (non lo stato del primo avvio).
# I plugin aggiungono le loro tabelle con l'aggancio «avvio.tabelle»: fn() -> [nomi]
KV_KEYS = ("impostazioni_pannello", "preferenze_titoli", "saghe", "da_abbinare_ignorati", "file_sciolti_ignorati",
           "regole_migrate", "ciclo_automatico", "riduzioni_in_coda")

DISCLAIMER = (
    "Pinakes serve a organizzare una raccolta di film, serie, fumetti e libri di cui possiedi i diritti, o che non "
    "sono protetti dal diritto d'autore. Sei l'unico responsabile di cosa aggiungi, conservi e "
    "condividi con Pinakes e del rispetto delle leggi del tuo paese. Il software è fornito «così "
    "com'è», senza garanzie di alcun tipo; gli autori non rispondono dell'uso che ne viene fatto né "
    "di eventuali danni. Pinakes non contiene né distribuisce contenuti e non include fonti: quelle "
    "le configuri tu.")


# ------------------------------------------------------------------ stato del primo avvio

def state(db: Database) -> dict:
    s = db.get_json(STATE)
    if s is None:
        s = {"disclaimer": None}
        db.set_json(STATE, s)
        db.commit()
    return s


def accept_disclaimer(db: Database) -> dict:
    s = state(db)
    s["disclaimer"] = now_iso()
    db.set_json(STATE, s)
    db.commit()
    return s


def checklist(db: Database, settings) -> dict:
    """Cosa è pronto, per la procedura guidata."""
    from castarr import auth
    from castarr.plugins import REG
    fonti_dati = {"trakt": bool(settings.trakt_client_id), "tmdb": bool(settings.tmdb_api_key),
                  "tvdb": bool(getattr(settings, "tvdb_api_key", None))}
    # issue #43: serve la cartella principale (le sottocartelle dei cataloghi le crea Pinakes); il vecchio modo non c'è più
    roots = [settings.cartella_principale] if settings.cartella_principale else []
    return {**state(db),
            "password": auth.has_password(db),
            "fonti_dati": fonti_dati, "fonti_dati_ok": any(fonti_dati.values()),
            "trakt_collegato": bool(db.get_json("trakt_token")),
            "cartelle": roots, "cartelle_ok": bool(roots) and all(Path(r).is_dir() for r in roots),
            "libreria": {"serie": db.conn.execute("SELECT COUNT(*) FROM shows").fetchone()[0],
                         "film": db.conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]},
            "backup": list_backups(settings.database),
            **{k: v for fn in REG.hooks("avvio.stato") for k, v in (fn(db, settings) or {}).items()}}


# ------------------------------------------------------------------ backup

def backup_dir(db_path: str) -> Path:
    return Path(db_path).resolve().parent / "backup"


def make_backup(db: Database, db_path: str, keep: int = KEEP) -> Path:
    """Copia coerente del database (API di backup di SQLite, anche mentre Pinakes lavora)."""
    d = backup_dir(db_path)
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("castarr-%Y%m%d-%H%M%S")
    out, n = d / f"{stamp}.db", 1
    while out.exists():                  # mai sovrascrivere un backup (es. due nello stesso secondo)
        out, n = d / f"{stamp}-{n}.db", n + 1
    dest = sqlite3.connect(out)
    try:
        db.conn.backup(dest)
    finally:
        dest.close()
    for old in sorted(d.glob("castarr-*.db"), key=lambda f: f.stat().st_mtime)[:-keep]:
        old.unlink(missing_ok=True)
    db.set_json(BACKUP_KEY, time.time())
    db.commit()
    return out


def daily_backup(db: Database, db_path: str, every: float = 20 * 3600) -> Path | None:
    if db_path == ":memory:" or time.time() - float(db.get_json(BACKUP_KEY) or 0) < every:
        return None
    return make_backup(db, db_path)


def list_backups(db_path: str) -> list[dict]:
    if not db_path or db_path == ":memory:":
        return []
    d = backup_dir(db_path)
    out = []
    for f in sorted(d.glob("castarr-*.db"), key=lambda f: f.stat().st_mtime, reverse=True) if d.is_dir() else []:
        st = f.stat()
        out.append({"nome": f.name, "byte": st.st_size,
                    "quando": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime))})
    return out


def restore_backup(db: Database, db_path: str, name: str) -> dict:
    """Rimette un backup al posto del database attuale (prima ne fa uno di quello attuale)."""
    src = backup_dir(db_path) / Path(name).name
    if not src.is_file() or not src.name.startswith("castarr-"):
        raise ValueError(f"backup non trovato: {name}")
    con = sqlite3.connect(src)          # aperto prima: la pulizia dei vecchi backup non lo tocca
    safety = make_backup(db, db_path, keep=KEEP + 1)       # si può sempre tornare indietro
    try:
        con.backup(db.conn)
    finally:
        con.close()
    db.commit()
    return {"ripristinato": src.name, "copia_di_prima": safety.name}


def restore_upload(db: Database, db_path: str, data: bytes) -> dict:
    """Primo avvio con un backup portato da fuori (issue #50): un database di Pinakes (.db) o un file esportato
    (.json). Il .db finisce fra i backup e si ripristina: arrivano anche utenti, condizioni e impostazioni."""
    data = bytes(data or b"")
    if data.lstrip()[:1] == b"{":
        try:
            return {"importato": import_(db, json.loads(data.decode("utf-8")))}
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError("il file non è un'esportazione di Pinakes") from e
    if not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("il file non è un backup di Pinakes (.db) né un'esportazione (.json)")
    d = backup_dir(db_path)
    d.mkdir(parents=True, exist_ok=True)
    out = d / time.strftime("castarr-caricato-%Y%m%d-%H%M%S.db")
    out.write_bytes(data)
    try:
        con = sqlite3.connect(out)
        try:
            con.execute("SELECT 1 FROM kv LIMIT 1")
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        out.unlink(missing_ok=True)
        raise ValueError("il file non è un backup di Pinakes") from e
    return restore_backup(db, db_path, out.name)


# ------------------------------------------------------------------ esporta / importa

def _columns(db: Database, table: str) -> list[str]:
    return [r[1] for r in db.conn.execute(f"PRAGMA table_info({table})")]


def tables() -> list[str]:
    """Le tabelle esportate: quelle della libreria, poi quelle dei plugin (aggancio «avvio.tabelle»)."""
    from castarr.plugins import REG
    return [*TABLES, *(t for fn in REG.hooks("avvio.tabelle") for t in (fn() or ()))]


def export(db: Database, include_secrets: bool = False) -> dict:
    from castarr import settings_store
    data: dict = {"formato": FORMAT, "versione": VERSION, "creato": now_iso(), "tabelle": {}, "kv": {}}
    for t in tables():
        cols = _columns(db, t)
        data["tabelle"][t] = {"colonne": cols,
                              "righe": [list(r) for r in db.conn.execute(f"SELECT {', '.join(cols)} FROM {t}")]}
    for k in KV_KEYS:
        v = db.get_json(k)
        if v is None:
            continue
        if k == "impostazioni_pannello" and not include_secrets:
            v = {n: x for n, x in v.items() if n not in settings_store.SECRET_FIELDS}
            v = _strip_nested_secrets(v)
        data["kv"][k] = v
    data["segreti_inclusi"] = include_secrets
    return data


def _strip_nested_secrets(v: dict) -> dict:
    """Password nei blocchi (cartelle di rete, impostazioni dei plugin): fuori dal file (si rimettono a mano)."""
    secret_words = ("password", "apikey", "api_key", "token", "chiave")
    def clean(x):
        if isinstance(x, dict):
            return {k: ("" if any(w in k.lower() for w in secret_words) else clean(y)) for k, y in x.items()}
        if isinstance(x, list):
            return [clean(y) for y in x]
        return x
    return clean(v)


def import_(db: Database, data: dict) -> dict:
    """Rimette libreria e scelte da un'esportazione. Le righe con lo stesso id vengono
    sostituite; le impostazioni del pannello si uniscono (i segreti già presenti restano)."""
    if not isinstance(data, dict) or data.get("formato") != FORMAT:
        raise ValueError("non è un file esportato da Pinakes")
    state(db)
    counts = {}
    db.conn.execute("PRAGMA foreign_keys = OFF")
    try:
        for t in tables():        # le serie prima degli episodi: l'ordine di TABLES va bene
            block = (data.get("tabelle") or {}).get(t)
            if not block:
                continue
            have = set(_columns(db, t))
            cols = [c for c in block["colonne"] if c in have]       # versioni diverse: solo le colonne comuni
            idx = [block["colonne"].index(c) for c in cols]
            rows = [[r[i] for i in idx] for r in block["righe"]]
            db.conn.executemany(f"INSERT OR REPLACE INTO {t}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", rows)
            counts[t] = len(rows)
        for k, v in (data.get("kv") or {}).items():
            if k not in KV_KEYS:
                continue
            if k == "impostazioni_pannello":
                cur = db.get_json(k) or {}
                merged = {**cur, **{n: x for n, x in v.items() if not (x in ("", None) and cur.get(n))}}
                db.set_json(k, merged)
            else:
                db.set_json(k, v)
        db.commit()
    finally:
        db.conn.execute("PRAGMA foreign_keys = ON")
    return {"importati": counts, "segreti_inclusi": bool(data.get("segreti_inclusi"))}
