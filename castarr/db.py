"""Database SQLite della libreria (serie, episodi, film, chiavi/valori)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS shows (
    id          INTEGER PRIMARY KEY,          -- id Trakt
    slug        TEXT,
    title       TEXT NOT NULL,
    year        INTEGER,
    tvdb        INTEGER,
    tmdb        INTEGER,
    imdb        TEXT,
    status      TEXT,                         -- returning series | ended | canceled ...
    language    TEXT,                         -- lingua originale (ISO 639-2)
    network     TEXT,
    monitored   INTEGER NOT NULL DEFAULT 1,   -- seguita: i dati si aggiornano finché non è conclusa
    added_at    TEXT NOT NULL,
    refreshed_at TEXT
);
CREATE TABLE IF NOT EXISTS episodes (
    id          INTEGER PRIMARY KEY,          -- id Trakt
    show_id     INTEGER NOT NULL REFERENCES shows(id) ON DELETE CASCADE,
    season      INTEGER NOT NULL,
    number      INTEGER NOT NULL,
    title       TEXT,
    first_aired TEXT,                         -- ISO UTC, es. 2024-03-01T02:00:00Z
    file_path   TEXT,
    file_added_at TEXT,
    collected   INTEGER NOT NULL DEFAULT 0,   -- già inviato alla collection Trakt
    UNIQUE (show_id, season, number)
);
CREATE INDEX IF NOT EXISTS ix_episodes_aired ON episodes(first_aired);
CREATE TABLE IF NOT EXISTS movies (
    id          INTEGER PRIMARY KEY,          -- id Trakt
    slug        TEXT,
    title       TEXT NOT NULL,
    year        INTEGER,
    tmdb        INTEGER,
    imdb        TEXT,
    language    TEXT,
    released    TEXT,                         -- data di uscita (YYYY-MM-DD)
    monitored   INTEGER NOT NULL DEFAULT 1,
    added_at    TEXT NOT NULL,
    file_path   TEXT,
    file_added_at TEXT,
    collected   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Colonne aggiunte dopo la prima versione: (tabella, colonna, definizione)
MIGRATIONS = [
    ("shows", "genres", "TEXT"),            # generi Trakt (JSON), per la categoria automatica
    ("movies", "genres", "TEXT"),
    ("shows", "category", "TEXT"),          # categoria scelta a mano (NULL = automatica)
    ("movies", "category", "TEXT"),
    ("episodes", "watched_at", "TEXT"),     # visto (player di Pinakes o Trakt)
    ("episodes", "watched_by", "TEXT"),
    ("movies", "watched_at", "TEXT"),
    ("movies", "watched_by", "TEXT"),
    ("shows", "after_watch", "TEXT"),       # azione dopo la visione: NULL = predefinita
    ("movies", "after_watch", "TEXT"),
    ("letture", "edizione", "TEXT"),        # fumetti: deluxe, ristampa, altra lingua... (issue #7)
    ("shows", "title_local", "TEXT"),     # titolo nella mia lingua (da Trakt)
    ("movies", "title_local", "TEXT"),
    ("episodes", "file_lang", "TEXT"),    # lingua audio del file su disco
    ("movies", "file_lang", "TEXT"),
    ("shows", "poster", "TEXT"),          # URL locandina (Trakt)
    ("movies", "poster", "TEXT"),
    ("shows", "path", "TEXT"),            # cartella della serie (come in Sonarr)
    ("movies", "path", "TEXT"),           # cartella del film (come in Radarr)
    ("shows", "rating", "REAL"),          # voto Trakt (0-10); -1 = Trakt non lo ha
    ("movies", "rating", "REAL"),
    ("shows", "certification", "TEXT"),   # fascia d'età (PG-13, TV-MA...)
    ("movies", "certification", "TEXT"),
    ("episodes", "imdb", "TEXT"),         # codice IMDb dell'episodio (da Trakt): per riconoscere gli speciali che sono film
    ("episodes", "runtime", "INTEGER"),   # durata in minuti (da Trakt)
]

MORE_SQL = """
-- regole del ciclo di vita: scope predefinita_film|predefinita_serie|serie|stagione|film
CREATE TABLE IF NOT EXISTS lifecycle_rules (
    scope   TEXT NOT NULL,
    ref_id  INTEGER NOT NULL DEFAULT 0,
    season  INTEGER NOT NULL DEFAULT -1,
    regola  TEXT NOT NULL,
    PRIMARY KEY (scope, ref_id, season)
);
-- azioni fatte dopo la visione (elimina / archivia)
CREATE TABLE IF NOT EXISTS post_watch_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    quando  TEXT NOT NULL,
    titolo  TEXT NOT NULL,
    azione  TEXT NOT NULL,
    da      TEXT,
    a       TEXT,
    esito   TEXT
);
-- altra numerazione dello stesso episodio (Sonarr/TVDB, cartelle "Season N" sul NAS)
CREATE TABLE IF NOT EXISTS episode_alias (
    show_id    INTEGER NOT NULL,
    season     INTEGER NOT NULL,
    number     INTEGER NOT NULL,
    episode_id INTEGER NOT NULL,
    PRIMARY KEY (show_id, season, number)
);
-- uno speciale (o un episodio) che è lo stesso film della libreria: stato auto | confermato | proposto | rifiutato
CREATE TABLE IF NOT EXISTS episodio_film (
    episodio INTEGER NOT NULL,
    film     INTEGER NOT NULL,
    stato    TEXT NOT NULL,
    PRIMARY KEY (episodio, film)
);
-- schede dei titoli (trama, generi, voto...) prese dalle fonti: cache locale
CREATE TABLE IF NOT EXISTS letture (
    id INTEGER PRIMARY KEY,
    tipo TEXT NOT NULL,                 -- fumetto | libro
    categoria TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    formato TEXT, serie TEXT, numero TEXT, ordine REAL, titolo TEXT, autore TEXT, editore TEXT,
    anno INTEGER, lingua TEXT, trama TEXT, pagine INTEGER,
    fonte TEXT,                         -- nome | comicinfo | epub | manuale | agente
    size INTEGER, mtime REAL, aggiunto TEXT,
    pagina_letta INTEGER NOT NULL DEFAULT 0, letto INTEGER NOT NULL DEFAULT 0, voto INTEGER
);
CREATE INDEX IF NOT EXISTS letture_cat ON letture (categoria, serie);
-- diario di lettura (statistiche): inizio, pagine avanzate, finito
CREATE TABLE IF NOT EXISTS letture_eventi (
    id INTEGER PRIMARY KEY,
    lettura INTEGER NOT NULL,
    tipo TEXT NOT NULL,                 -- inizio | pagine | finito
    quando TEXT NOT NULL,
    valore INTEGER
);
CREATE INDEX IF NOT EXISTS letture_eventi_quando ON letture_eventi (quando);
-- edizioni di una serie a fumetti: una riga per (catalogo, serie, nome); nome '' = l'edizione senza nome.
-- originale: quella di riferimento (una per serie). numerazione: intercambiabile = il n. 22 è la stessa storia del
-- n. 22 dell'originale (si legge al posto suo), diversa = numeri raggruppati in un altro modo (niente scambio).
CREATE TABLE IF NOT EXISTS edizioni (
    id          INTEGER PRIMARY KEY,
    categoria   TEXT NOT NULL,
    serie       TEXT NOT NULL,
    nome        TEXT NOT NULL DEFAULT '',
    originale   INTEGER NOT NULL DEFAULT 0,
    numerazione TEXT NOT NULL DEFAULT 'diversa',
    posizione   INTEGER NOT NULL DEFAULT 0,      -- ordine di preferenza fra le intercambiabili (più basso = prima)
    UNIQUE (categoria, serie, nome)
);
CREATE TABLE IF NOT EXISTS visti_profilo (
    profilo INTEGER NOT NULL,           -- il profilo dell'utente (castarr/profili.py)
    tipo    TEXT NOT NULL,              -- film | episodio
    rid     INTEGER NOT NULL,
    quando  TEXT NOT NULL,
    PRIMARY KEY (profilo, tipo, rid)
);
CREATE TABLE IF NOT EXISTS meta_cache (
    key   TEXT PRIMARY KEY,
    saved REAL NOT NULL,
    value TEXT NOT NULL
);
"""


# Id dei titoli. Con Trakt sono gli id Trakt (positivi); i titoli presi da altre fonti hanno id
# negativi, in intervalli che non si sovrappongono (vedi castarr/metadata.py):
#   film:     -id TMDB
#   serie:    -id TMDB, oppure -(TVDB_SHOW_BASE + id TheTVDB)
#   episodi:  -id TheTVDB, oppure -(TMDB_EPISODE_BASE + id TMDB)
#   episodi nati dai .nfo (senza fonti): -(NFO_EPISODE_BASE + n), n progressivo
# Ogni id deve stare nei numeri interi esatti di JavaScript (±2^53): oltre, il pannello lo arrotonda (issue #73).
TVDB_SHOW_BASE = 10**9
TMDB_EPISODE_BASE = 10**10
NFO_EPISODE_BASE = 10**15
JS_MAX_ID = 2**53 - 1


def is_tvdb_episode(episode_id: int) -> bool:
    return -TMDB_EPISODE_BASE < episode_id < 0


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_iso(value: str | None) -> str | None:
    """'2024-03-01T02:00:00.000Z' -> '2024-03-01T02:00:00Z' (confrontabile come stringa)."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # 60 s di attesa se un altro lavoro sta scrivendo (ciclo, import, unione): non «database is locked»
        self.conn = sqlite3.connect(self.path, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            # WAL: le pagine leggono mentre il ciclo scrive (prima aspettavano la fine della sua transazione)
            try:
                if self.conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    self.conn.execute("PRAGMA journal_mode = WAL")
                self.conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.OperationalError:
                pass                     # file system che non regge WAL (alcune cartelle di rete): si resta come prima
        self.conn.executescript(SCHEMA)
        self.conn.executescript(MORE_SQL)
        for table, col, decl in MIGRATIONS:
            cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        from castarr.plugins import REG
        for fn in REG.hooks("db.schema"):       # le tabelle dei plugin: le crea il plugin, fn(conn)
            fn(self.conn)
        for (old,) in self.conn.execute("SELECT id FROM episodes WHERE id < ?", (-JS_MAX_ID,)).fetchall():
            self.rekey_episode(old, self.new_nfo_episode_id())     # id troppo grandi per il pannello (issue #73)
        self.conn.commit()

    def new_nfo_episode_id(self) -> int:
        """Un id libero per un episodio nato dal .nfo."""
        low = self.conn.execute("SELECT MIN(id) FROM episodes WHERE id <= ? AND id >= ?",
                                (-NFO_EPISODE_BASE, -JS_MAX_ID)).fetchone()[0]
        return (low if low is not None else -NFO_EPISODE_BASE) - 1

    def _episode_moved(self, old: int, new: int) -> None:
        """Chi cita l'episodio per id lo segue: alias, visti dei profili, punto di riproduzione, plugin."""
        from castarr.plugins import REG
        for fn in REG.hooks("episodio.nuovo_id"):      # i plugin che tengono l'id della puntata
            fn(self, old, new)
        self.conn.execute("UPDATE episode_alias SET episode_id = ? WHERE episode_id = ?", (new, old))
        self.conn.execute("UPDATE OR REPLACE visti_profilo SET rid = ? WHERE tipo = 'episodio' AND rid = ?", (new, old))
        self.conn.execute("UPDATE OR REPLACE episodio_film SET episodio = ? WHERE episodio = ?", (new, old))
        pos = self.get_json("riproduzione") or {}
        moved = {k.rsplit(":", 1)[0] + f":{new}" if k.endswith(f"episodio:{old}") else k: v for k, v in pos.items()}
        if moved != pos:
            self.set_json("riproduzione", moved)

    def rekey_episode(self, old: int, new: int) -> None:
        self._episode_moved(old, new)
        self.conn.execute("UPDATE episodes SET id = ? WHERE id = ?", (new, old))

    def set_title_local(self, table: str, row_id: int, title: str) -> None:
        assert table in ("shows", "movies")
        self.conn.execute(f"UPDATE {table} SET title_local = ? WHERE id = ?", (title, row_id))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        if exc[0] is None:
            self.conn.commit()
        self.close()

    def commit(self) -> None:
        self.conn.commit()

    # ------------------------------------------------------------ kv
    def get_json(self, key: str):
        row = self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_json(self, key: str, value) -> None:
        self.conn.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        self.conn.commit()

    def delete_key(self, key: str) -> None:
        self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        self.conn.commit()

    # ------------------------------------------------------------ serie
    def _save_genres(self) -> None:
        pending = getattr(self, "_pending_genres", None)
        if pending:
            table, rid, genres = pending
            self.conn.execute(f"UPDATE {table} SET genres = ? WHERE id = ?", (genres, rid))
            self._pending_genres = None

    def upsert_show(self, show: dict) -> bool:
        new = self._upsert_show(show)
        self._save_genres()
        return new

    def upsert_movie(self, movie: dict) -> bool:
        new = self._upsert_movie(movie)
        self._save_genres()
        return new

    def _upsert_show(self, show: dict) -> bool:
        """Inserisce o aggiorna una serie. Ritorna True se è nuova."""
        exists = self.conn.execute("SELECT 1 FROM shows WHERE id = ?", (show["id"],)).fetchone()
        if show.get("genres"):
            self._pending_genres = ("shows", show["id"], json.dumps(show["genres"]))
        cols = ("slug", "title", "year", "tvdb", "tmdb", "imdb", "status", "language", "network",
                "poster", "rating", "certification")
        if exists:
            sets = ", ".join(f"{c} = COALESCE(:{c}, {c})" for c in cols)
            self.conn.execute(f"UPDATE shows SET {sets} WHERE id = :id",
                              {c: show.get(c) for c in ("id", *cols)})
            return False
        self.conn.execute(
            "INSERT INTO shows(id, slug, title, year, tvdb, tmdb, imdb, status, language, "
            "network, poster, rating, certification, added_at) VALUES(:id, :slug, :title, :year, :tvdb, :tmdb, "
            ":imdb, :status, :language, :network, :poster, :rating, :certification, :added_at)",
            {**{c: show.get(c) for c in ("id", *cols)}, "added_at": show.get("added_at") or now_iso()},
        )
        return True

    def same_show(self, show: dict) -> int | None:
        """Un'altra scheda della stessa serie, con un altro id (issue #3): stesso id TMDB, TheTVDB o IMDb, oppure
        l'id che la serie avrebbe presa da TMDB o TheTVDB. None se la serie non c'è o c'è già con questo id."""
        if self.conn.execute("SELECT 1 FROM shows WHERE id = ?", (show["id"],)).fetchone():
            return None
        for col in ("tmdb", "tvdb", "imdb"):
            v = show.get(col)
            if v:
                r = self.conn.execute(f"SELECT id FROM shows WHERE {col} = ? AND id != ? ORDER BY id", (v, show["id"])).fetchone()
                if r:
                    return r["id"]
        ids = ([-int(show["tmdb"])] if show.get("tmdb") else []) + \
              ([-(TVDB_SHOW_BASE + int(show["tvdb"]))] if show.get("tvdb") else [])
        for rid in ids:
            if rid != show["id"] and self.conn.execute("SELECT 1 FROM shows WHERE id = ?", (rid,)).fetchone():
                return rid
        return None

    def shows(self, only_monitored: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM shows"
        if only_monitored:
            sql += " WHERE monitored = 1"
        return self.conn.execute(sql + " ORDER BY title").fetchall()

    def show(self, show_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM shows WHERE id = ?", (show_id,)).fetchone()

    def set_show_monitored(self, show_id: int, monitored: bool) -> None:
        self.conn.execute("UPDATE shows SET monitored = ? WHERE id = ?", (int(monitored), show_id))

    def set_show_path(self, show_id: int, path: str | None) -> None:
        self.conn.execute("UPDATE shows SET path = ? WHERE id = ?", (path, show_id))

    def set_movie_monitored(self, movie_id: int, monitored: bool) -> None:
        self.conn.execute("UPDATE movies SET monitored = ? WHERE id = ?", (int(monitored), movie_id))

    def set_movie_path(self, movie_id: int, path: str | None) -> None:
        self.conn.execute("UPDATE movies SET path = ? WHERE id = ?", (path, movie_id))

    def mark_refreshed(self, show_id: int) -> None:
        self.conn.execute("UPDATE shows SET refreshed_at = ? WHERE id = ?", (now_iso(), show_id))

    def upsert_episode(self, ep: dict) -> None:
        # La stessa puntata con un altro id (aggiunta prima da TheTVDB e ora arrivata su Trakt o
        # TMDB, oppure la fonte principale è cambiata): la riga resta (file, stato) e prende l'id
        # nuovo; gli alias e i plugin che la citano si aggiornano.
        old = self.conn.execute("SELECT id FROM episodes WHERE show_id = ? AND season = ? AND number = ? AND id != ?",
                                (ep["show_id"], ep["season"], ep["number"], ep["id"])).fetchone()
        if old is not None and ep["id"]:
            self._episode_moved(old[0], ep["id"])
        # Se Trakt ha rinumerato un episodio, la vecchia riga con lo stesso id va tolta
        # (il file verrà ritrovato dal prossimo scan).
        self.conn.execute(
            "DELETE FROM episodes WHERE id = :id AND NOT "
            "(show_id = :show_id AND season = :season AND number = :number)", ep)
        self.conn.execute(
            "INSERT INTO episodes(id, show_id, season, number, title, first_aired, imdb, runtime) "
            "VALUES(:id, :show_id, :season, :number, :title, :first_aired, :imdb, :runtime) "
            "ON CONFLICT(show_id, season, number) DO UPDATE SET "
            "id = excluded.id, title = excluded.title, first_aired = excluded.first_aired, "
            "imdb = COALESCE(excluded.imdb, episodes.imdb), runtime = COALESCE(excluded.runtime, episodes.runtime)",
            {"imdb": None, "runtime": None, **ep},
        )

    def episodes(self, show_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM episodes WHERE show_id = ? ORDER BY season, number", (show_id,)
        ).fetchall()

    def episode(self, show_id: int, season: int, number: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM episodes WHERE show_id = ? AND season = ? AND number = ?",
            (show_id, season, number),
        ).fetchone()

    def set_episode_alias(self, show_id: int, season: int, number: int, episode_id: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO episode_alias(show_id, season, number, episode_id) "
                          "VALUES(?, ?, ?, ?)", (show_id, season, number, episode_id))

    def episode_by_alias(self, show_id: int, season: int, number: int):
        """L'episodio con quella numerazione: prima l'alias (Sonarr/TVDB), poi quella di Trakt."""
        row = self.conn.execute(
            "SELECT e.* FROM episode_alias a JOIN episodes e ON e.id = a.episode_id "
            "WHERE a.show_id = ? AND a.season = ? AND a.number = ?", (show_id, season, number)).fetchone()
        return row or self.episode(show_id, season, number)

    def set_episode_file(self, episode_id: int, path: str | None,
                         language: str | None = None) -> None:
        self.conn.execute(
            "UPDATE episodes SET file_path = ?, file_added_at = CASE WHEN ? IS NULL THEN NULL "
            "ELSE COALESCE(file_added_at, ?) END, collected = CASE WHEN ? IS NULL THEN 0 "
            "ELSE collected END WHERE id = ?",
            (path, path, now_iso(), path, episode_id),
        )
        if language or path is None:
            self.conn.execute("UPDATE episodes SET file_lang = ? WHERE id = ?",
                              (language, episode_id))

    def episodes_to_collect(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM episodes WHERE file_path IS NOT NULL AND collected = 0 AND id > 0"  # id < 0: da TheTVDB, Trakt non le conosce
        ).fetchall()

    def mark_episodes_collected(self, ids: list[int]) -> None:
        self.conn.executemany("UPDATE episodes SET collected = 1 WHERE id = ?",
                              [(i,) for i in ids])

    # ------------------------------------------------------------ film
    def _upsert_movie(self, movie: dict) -> bool:
        exists = self.conn.execute("SELECT 1 FROM movies WHERE id = ?", (movie["id"],)).fetchone()
        if movie.get("genres"):
            self._pending_genres = ("movies", movie["id"], json.dumps(movie["genres"]))
        cols = ("slug", "title", "year", "tmdb", "imdb", "language", "released", "poster",
                "rating", "certification")
        if exists:
            sets = ", ".join(f"{c} = COALESCE(:{c}, {c})" for c in cols)
            self.conn.execute(f"UPDATE movies SET {sets} WHERE id = :id",
                              {c: movie.get(c) for c in ("id", *cols)})
            return False
        self.conn.execute(
            "INSERT INTO movies(id, slug, title, year, tmdb, imdb, language, released, poster, "
            "rating, certification, added_at) VALUES(:id, :slug, :title, :year, :tmdb, :imdb, :language, :released, "
            ":poster, :rating, :certification, :added_at)",
            {**{c: movie.get(c) for c in ("id", *cols)}, "added_at": now_iso()},
        )
        return True

    def movies(self, only_monitored: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM movies"
        if only_monitored:
            sql += " WHERE monitored = 1"
        return self.conn.execute(sql + " ORDER BY title").fetchall()

    def set_movie_file(self, movie_id: int, path: str | None,
                       language: str | None = None) -> None:
        self.conn.execute(
            "UPDATE movies SET file_path = ?, file_added_at = CASE WHEN ? IS NULL THEN NULL "
            "ELSE COALESCE(file_added_at, ?) END, collected = CASE WHEN ? IS NULL THEN 0 "
            "ELSE collected END WHERE id = ?",
            (path, path, now_iso(), path, movie_id),
        )
        if language or path is None:
            self.conn.execute("UPDATE movies SET file_lang = ? WHERE id = ?",
                              (language, movie_id))

    def movie(self, movie_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,)).fetchone()

    def movies_to_collect(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM movies WHERE file_path IS NOT NULL AND collected = 0"
        ).fetchall()

    def mark_movies_collected(self, ids: list[int]) -> None:
        self.conn.executemany("UPDATE movies SET collected = 1 WHERE id = ?",
                              [(i,) for i in ids])
