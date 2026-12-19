"""Server API HTTP (JSON) per il pannello, i plugin e gli script.

Le chiamate richiedono l'header X-Api-Key (plugin, script) oppure, se il pannello ha una
password, il token di sessione del pannello (header X-Sessione). Senza password il
pannello è aperto (vedi castarr/auth.py). I lavori lunghi sono messi in code eseguite in
background (insieme al ciclo periodico), così il database non riceve scritture concorrenti.

  GET  /api/v1/stato
  GET  /api/v1/calendario?giorni=14&passati=1
  GET  /api/v1/tendenze?tipo=film|serie&limite=20
  GET  /api/v1/attesi?tipo=film|serie&limite=20
  GET  /api/v1/liste   (watchlist e liste personali Trakt)
  GET  /api/v1/scheda?tipo=film|serie&trakt_id=N   (trama in italiano, uscite, generi)
  GET  /api/v1/metadati         (fonti di dati configurate e funzioni disponibili)

«trakt_id» è l'id del titolo in Pinakes: quello di Trakt se Trakt è configurato, altrimenti
negativo (titolo preso da TMDB o TheTVDB, vedi castarr/metadata.py).
  POST /api/v1/richieste        {"tipo": "film"|"serie", "trakt_id": 123}   (in libreria e seguito)
  GET  /api/v1/richieste/<id>
"""

from __future__ import annotations

import hmac
import os
import itertools
import re
import json
import queue
import threading
import subprocess
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from castarr import agente as agente_mod
from castarr import assistente, avvio, letture, metadata, shrink, universi
from castarr import controlli, hardware, media_check, unmatched, languages, network_folders, sagas, title_prefs
from castarr import __version__, auth, categories, notify, titles, library, post_watch, scanner, settings_store
from castarr.config import Settings, apply_timezone
from castarr.db import Database, now_iso
from castarr.panel_api import PanelMixin, Raw, panel_page
from castarr.trakt import TraktAuthError, TraktError

KINDS = {"film": "movies", "serie": "shows"}
AIRED_STATUSES = {"returning series", "ended", "canceled"}


def _released(uscita: str | None, status: str | None = None) -> bool:
    """Uscito da qualche parte (anche solo al cinema), quindi si può cercare."""
    if uscita:
        return uscita[:10] <= date.today().isoformat()
    return (status or "").lower() in AIRED_STATUSES


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ coda lavori

@dataclass
class Job:
    id: int
    kind: str                     # richiesta | ciclo
    label: str
    state: str = "in_coda"        # in_coda | in_corso | fatto | errore
    message: str = ""
    dettagli: dict | None = None               # quello che il lavoro vuole far vedere (anche i plugin)
    created_at: str = field(default_factory=now_iso)
    unione: bool = False                       # unione di copie doppie (il pannello la ritrova)
    rimasti: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"id": self.id, "tipo": self.kind, "descrizione": self.label,
                "stato": self.state, "messaggio": self.message,
                **({"percorsi": self.paths} if getattr(self, "paths", None) else {}),
                "creato": self.created_at}




def _on_disk(db, tipo: str, rid: int) -> dict | None:
    """Cosa c'è già su disco di un titolo in Pinakes (per avvisare di una copia doppia prima di collegare)."""
    if tipo == "film":
        r = db.conn.execute("SELECT file_path FROM movies WHERE id = ?", (rid,)).fetchone()
        if not r or not r[0]:
            return None
        try:
            size = os.path.getsize(r[0])
        except OSError:
            size = None
        return {"file": r[0], "byte": size}
    n = db.conn.execute("SELECT COUNT(*), MIN(file_path) FROM episodes WHERE show_id = ? AND file_path IS NOT NULL",
                        (rid,)).fetchone()
    return {"episodi": n[0], "file": n[1]} if n[0] else None


class Worker:
    """Tre corsie: i lavori lunghi (giro del ciclo, import e conversioni) non fanno aspettare
    quelli veloci (richieste dal ♥, elimina, pulizia, azioni sui file); gli spostamenti di
    file fra i dischi (unione delle copie doppie, anche ore) non fanno aspettare l'import."""
    SLOW = {"ciclo", "import"}
    MOVE = {"sposta"}
    SHRINK = {"riduci"}   # riduzione dei file grandi (ffmpeg, anche ore): corsia sua
    READING = {"letture", "riconosci", "universo"}   # fumetti e libri: rilettura delle cartelle e agente (minuti)
    # lavori a parte dei plugin (es. un giro che legge una fonte esterna): kind «plugin:<id>», corsia loro

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.q_slow: queue.Queue = queue.Queue()
        self.q_move: queue.Queue = queue.Queue()
        self.q_shrink: queue.Queue = queue.Queue()
        self.q_reading: queue.Queue = queue.Queue()
        self.q_plugin: queue.Queue = queue.Queue()
        self.jobs: dict[int, Job] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.on_error = None                     # chiamata quando un lavoro fallisce (notifiche)

    def submit(self, kind: str, label: str, fn: Callable[[Job], None]) -> Job:
        with self._lock:
            job = Job(next(self._ids), kind, label)
            self.jobs[job.id] = job
            # teniamo in memoria solo gli ultimi 200 lavori
            for old in sorted(self.jobs)[:-200]:
                del self.jobs[old]
        (self.q_slow if kind in self.SLOW else self.q_move if kind in self.MOVE
         else self.q_shrink if kind in self.SHRINK else self.q_reading if kind in self.READING
         else self.q_plugin if kind.startswith("plugin:") else self.q).put((job, fn))
        return job

    def run_pending(self) -> None:
        """Esegue i lavori in coda (usato dai test)."""
        for q in (self.q, self.q_slow, self.q_move, self.q_shrink, self.q_reading, self.q_plugin):
            while True:
                try:
                    job, fn = q.get_nowait()
                except queue.Empty:
                    break
                self._execute(job, fn)

    def _execute(self, job: Job, fn) -> None:
        job.state = "in_corso"
        try:
            fn(job)
            if job.state == "in_corso":
                job.state = "fatto"
        except Exception as e:  # noqa: BLE001 - il worker non deve mai morire
            job.state, job.message = "errore", str(e)
            traceback.print_exc()
            if self.on_error:
                try:
                    self.on_error(job)
                except Exception:  # noqa: BLE001
                    pass

    def start(self) -> None:
        def loop(q):
            while True:
                job, fn = q.get()
                self._execute(job, fn)
        self._thread = threading.Thread(target=loop, args=(self.q,), daemon=True, name="castarr-worker")
        self._thread.start()
        threading.Thread(target=loop, args=(self.q_slow,), daemon=True, name="castarr-worker-lento").start()
        threading.Thread(target=loop, args=(self.q_move,), daemon=True, name="castarr-worker-spostamenti").start()
        threading.Thread(target=loop, args=(self.q_shrink,), daemon=True, name="castarr-worker-riduzioni").start()
        threading.Thread(target=loop, args=(self.q_reading,), daemon=True, name="castarr-worker-letture").start()
        threading.Thread(target=loop, args=(self.q_plugin,), daemon=True, name="castarr-worker-plugin").start()


# ------------------------------------------------------------------ servizi

@dataclass
class Services:
    """Dipendenze esterne, sostituibili nei test. extra: quelle dei plugin (nome -> oggetto), che i plugin
    cercano qui prima di costruirsi le loro."""
    trakt: Callable[[Database], object]
    extra: dict = field(default_factory=dict)


def default_services(settings: Settings | Callable[[], Settings]) -> Services:
    """`settings` può essere una funzione: così le modifiche dal pannello valgono subito."""
    from castarr.trakt import TraktClient
    get = settings if callable(settings) else (lambda: settings)
    return Services(trakt=lambda db: TraktClient(get().trakt_client_id, get().trakt_client_secret, db))


class _TTLCache:
    def __init__(self, seconds: float):
        self.seconds, self.data = seconds, {}

    def get(self, key, compute, seconds: float | None = None):
        hit = self.data.get(key)
        if hit and time.monotonic() - hit[0] < (self.seconds if seconds is None else seconds):
            return hit[1]
        value = compute()
        self.data[key] = (time.monotonic(), value)
        return value


# ------------------------------------------------------------------ applicazione

_BUILD: list[str] = []


def _build() -> str:
    """Impronta del codice in esecuzione (i file di castarr/): per capire quale versione gira sul server."""
    if not _BUILD:
        import hashlib
        root = Path(__file__).resolve().parent
        h = hashlib.sha1()
        for f in sorted(root.rglob("*")):
            if f.is_file() and f.suffix in (".py", ".html", ".js", ".css") and "__pycache__" not in f.parts:
                h.update(f.relative_to(root).as_posix().encode() + b"\0" + f.read_bytes())
        _BUILD.append(h.hexdigest()[:10])
    return _BUILD[0]


def _id_ok(s: str) -> bool:
    """Un id di film o episodio: anche negativo (issue #73: gli episodi annunciati da TheTVDB, i film solo su TMDB)."""
    return bool(re.fullmatch(r"-?\d{1,16}", s or ""))     # fino a 2^53: gli episodi dai .nfo (db.py)


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class App(PanelMixin):
    def __init__(self, settings: Settings, services: Services | None = None,
                 worker: Worker | None = None):
        self.base_settings = settings   # il file di configurazione
        self.settings = settings
        with self.db() as db:  # senza api_key nel file: generata e salvata nel database
            self.api_key = auth.api_key(db, settings.api_key)
            try:  # le modifiche fatte dal pannello vincono sul file
                self.settings = settings_store.apply(settings, settings_store.overrides(db))
            except (settings_store.ConfigError, TypeError, ValueError) as e:
                print(f"Pinakes: impostazioni del pannello ignorate ({e})", flush=True)
        from castarr import plugins
        plugins.load_all(self.settings)    # i plugin installati: vedi plugins.py
        self.services = services or default_services(lambda: self.settings)
        with self.db() as db:
            notify.URL_VISTO = db.get_json("url_pannello_visto") or notify.URL_VISTO
            post_watch.migrate_old_rules(db, self.settings)
            self._migrate_rules(db)
            self._base_shelves(db)
        self.worker = worker or Worker()
        self.cache = _TTLCache(600)  # liste Trakt: 10 minuti
        from castarr.media_cache import ImageCache   # copertine su disco, accanto al database
        self.images = ImageCache(Path(self.settings.database).resolve().parent / "cache" / "immagini")
        self.reader = letture.Reader(Path(self.settings.database).resolve().parent / "cache" / "letture-pagine")

    @property
    def settings(self) -> Settings:
        return self._settings

    @settings.setter
    def settings(self, value: Settings) -> None:
        self._settings = value
        apply_timezone(value.fuso_orario)      # #33: il fuso scelto nel pannello vale subito, per tutto Pinakes
        from castarr import grafana
        grafana.configure(value)                 # #85: i log verso Grafana Cloud, se c'è un token

    def _seen_panel_url(self, db, headers: dict) -> None:
        """#86: senza «url_pannello», i link delle notifiche usano l'indirizzo con cui hai aperto il pannello."""
        ref = headers.get("referer") or headers.get("origin") or ""
        m = re.match(r"(https?://[^/]+)", ref)
        if m:
            url = m.group(1)
        elif headers.get("host"):
            url = f"{headers.get('x-forwarded-proto') or 'http'}://{headers['host']}"
        else:
            return
        if url != notify.URL_VISTO:
            notify.URL_VISTO = url
            db.set_json("url_pannello_visto", url)
            db.commit()

    def _base_shelves(self, db) -> None:
        """Issue #50: i cataloghi di base (Serie TV, Film, Fumetti, Libri) ci sono da subito, nella cartella principale
        predefinita (/library) se c'è, usando le cartelle che ci sono già. Una volta sola: se poi li togli, restano tolti."""
        from castarr import cartelle
        from castarr.config import CARTELLA_PRINCIPALE
        s = self.settings
        if s.categorie or s.cartella_principale or s.cartella_serie or s.cartella_film or db.get_json("cataloghi_base"):
            return
        if not Path(CARTELLA_PRINCIPALE).is_dir():
            return                      # niente cartella della libreria (es. fuori da Docker): li crei tu
        try:
            self.settings = settings_store.update(db, self.base_settings, s, cartelle.start(s, None, None))
            cartelle.ensure_tree(self.settings)
            db.set_json("cataloghi_base", True)
            db.commit()
        except (cartelle.CartelleError, settings_store.ConfigError, OSError, ValueError) as e:
            print(f"Pinakes: cataloghi di base non creati ({e})", flush=True)

    def db(self) -> Database:
        return Database(self.settings.database)

    def meta(self, db: Database) -> "metadata.Metadata":
        """Le fonti di dati configurate (Trakt, TMDB, TheTVDB) dietro un'unica interfaccia."""
        return metadata.Metadata.build(db, self.settings, trakt_factory=getattr(self.services, "trakt", None),
                                       tmdb_http=getattr(self, "tmdb_http", None),
                                       tvdb_http=getattr(self, "tvdb_http", None))

    # --------------------------------------------------------------- dispatch
    def handle(self, method: str, path: str, query: dict, headers: dict,
               body: bytes) -> tuple[int, object]:
        if method == "GET" and path.rstrip("/") == "/salute":
            # healthcheck, senza chiave (docker, monitoraggio)
            with self.db() as db:
                return 200, {"ok": True, "app": "castarr", "versione": __version__, "build": _build(),
                             "password": auth.has_password(db)}
        if method == "GET" and path in ("/favicon.ico", "/favicon.svg"):     # icona: pubblica, senza chiave
            from castarr.panel_api import static_file
            return 200, static_file("/static/favicon.svg")
        if method == "GET" and path.startswith("/static/"):
            from castarr.panel_api import static_file
            f = static_file(path)
            return (200, f) if f else (404, {"errore": "file non trovato"})
        if method == "GET" and path.rstrip("/") in ("", "/pannello"):
            return 200, panel_page()
        if method == "GET" and path.rstrip("/") == "/immagine":
            # copertine dalla cache locale (senza chiave: <img> non manda intestazioni;
            # si servono solo immagini di TMDB, Trakt e TheTVDB)
            from castarr.panel_api import Raw
            hit = self.images.get((query.get("u") or [""])[-1])
            return (200, Raw(hit[0], hit[1], max_age=30 * 86400)) if hit else (404, {"errore": "immagine non disponibile"})
        if method == "GET" and path.rstrip("/") == "/calendario.ics":
            # #81: il link di abbonamento (Google, Apple, Outlook lo rileggono da soli): basta la chiave segreta
            from castarr import calendario
            from castarr.panel_api import Raw
            with self.db() as db:
                if not calendario.key_ok(db, (query.get("chiave") or [""])[-1]):
                    return 404, {"errore": "link del calendario non valido (forse è stato cambiato)"}
                text = calendario.ics(db, self.settings)
            return 200, Raw(text.encode(), "text/calendar; charset=utf-8", max_age=0,
                            filename="pinakes.ics" if "file" in query else None)
        if method == "GET" and path.startswith("/locandina/"):
            # locandine salvate accanto ai titoli (Kodi, *arr e simili): per i titoli nati dai .nfo, senza chiave
            # come /immagine; solo le immagini dei titoli della libreria
            m = re.fullmatch(r"/locandina/(film|serie)/(-?\d+)", path.rstrip("/"))
            if m:
                from castarr import nfo
                from castarr.panel_api import Raw
                with self.db() as db:
                    f = nfo.poster_file(db, m.group(1), int(m.group(2)), fanart="sfondo" in query)
                if f is not None:
                    ctype = {".png": "image/png", ".webp": "image/webp"}.get(f.suffix.lower(), "image/jpeg")
                    return 200, Raw(f.read_bytes(), ctype, max_age=86400)
            return 404, {"errore": "immagine non disponibile"}
        if method == "GET" and path.startswith("/gioca/"):
            # video del player integrato (issue #20): link firmato, <video> non manda il token di sessione
            return self.gioca_flusso(path, {k: v[-1] for k, v in query.items()}, headers)
        clean = path.rstrip("/")
        token = headers.get("x-sessione", "")
        from castarr import utenti
        with self.db() as db:
            has_pw, has_users = auth.has_password(db), utenti.any_users(db)
            protected = has_pw or has_users
            by_key = hmac.compare_digest(headers.get("x-api-key", ""), self.api_key)
            allowed = by_key or not protected or auth.valid_session(db, token)
            # accesso da fuori fatto da un proxy (plugin «accesso-proxy», issue #53): il plugin dice chi è (un'email)
            # o rifiuta; il primo accesso crea l'utente senza permessi, poi chi gestisce gli utenti glieli dà
            ext_user = None
            if not by_key and not auth.valid_session(db, token) and protected:   # pannello aperto: non serve
                from castarr.plugins import REG
                for fn in REG.hooks("accesso.esterno"):
                    try:
                        email = fn(self, db, headers)
                    except PermissionError as e:
                        return 403, {"errore": str(e)}
                    if email:
                        ext_user = utenti.ensure_external(db, email)
                        allowed = True
                        break
            # chi è: None = amministratore (chiave API, vecchia password, pannello aperto); altrimenti l'utente
            me = None if by_key or not allowed else (lambda uid: utenti.get(db, uid) if uid is not None else None)(auth.session_user(db, token))
            if ext_user is not None:
                me = ext_user
            elif allowed and not by_key and auth.session_user(db, token) is not None and me is None:
                allowed = False                                  # utente eliminato: la sua sessione non vale più
            # issue #56: niente «chi guarda»; il profilo (visti, ripresa, bambini) è quello dell'utente con cui sei entrato
            from castarr import profili
            prof = profili.for_user(db, me) if allowed and me else None
            prof_token = profili.token(self.api_key, prof["id"]) if prof else ""
            if clean == "/api/v1/accesso" and method == "GET":
                return 200, {"esterno": bool(me and me.get("esterno")), "password": protected, "dentro": allowed, "utenti": has_users,
                             "utente": utenti.public(me) if me else None,
                             "permessi": utenti.permissions(me) if allowed else [], "nomi_permessi": utenti.PERMESSI}
            if clean == "/api/v1/accesso/entra" and method == "POST":
                data = _json(body)
                if data.get("utente"):
                    u = utenti.login(db, str(data["utente"]), str(data.get("password", "")))
                    if u is None:
                        time.sleep(1)
                        return 401, {"errore": "utente o password errati"}
                    return 200, {"token": auth.new_session(db, user=u["id"])}
                if protected and not (has_pw and auth.check_password(db, str(data.get("password", "")))):
                    time.sleep(1)  # rallenta i tentativi
                    return 401, {"errore": "password errata"}
                return 200, {"token": auth.new_session(db)}
            if not allowed:
                return 401, {"errore": "accesso richiesto"}
            if not by_key and not self.settings.url_pannello:
                self._seen_panel_url(db, headers)
            if clean == "/api/v1/accesso/esci" and method == "POST":
                auth.end_session(db, token)
                return 200, {"ok": True}
            if clean == "/api/v1/accesso/password" and method == "POST" and me is not None:
                data = _json(body)                               # un utente cambia la sua password
                if not utenti.login(db, me["nome"], str(data.get("attuale", ""))):
                    return 400, {"errore": "la password attuale non è giusta"}
                try:
                    utenti.save(db, {"password": str(data.get("nuova") or "")}, me["id"], has_pw)
                except utenti.UtentiError as e:
                    return 400, {"errore": str(e)}
                auth.end_user_sessions(db, me["id"])
                return 200, {"password": True, "token": auth.new_session(db, user=me["id"])}
            if clean == "/api/v1/accesso/password" and method == "POST":
                data = _json(body)
                if protected and not by_key and not auth.check_password(db, str(data.get("attuale", ""))):
                    return 400, {"errore": "la password attuale non è giusta"}
                nuova = str(data.get("nuova") or "")
                if nuova and len(nuova) < 6:
                    return 400, {"errore": "la password deve avere almeno 6 caratteri"}
                auth.set_password(db, nuova or None)
                return 200, {"password": bool(nuova), "token": auth.new_session(db) if nuova else None}
        first_run_paths = ("/api/v1/utenti", "/api/v1/backup/ripristina", "/api/v1/backup/carica", "/api/v1/importa-configurazione")
        if clean in first_run_paths and method == "POST" and not protected and utenti.from_outside(headers) \
                and not getattr(self.settings, "primo_utente_da_fuori", False):
            return 403, {"errore": "il primo utente (l'amministratore) si crea dalla rete di casa, non da internet"}
        if clean.startswith("/api/v1/"):                            # permessi dell'utente (castarr/utenti.py)
            need = utenti.required(method, clean.split("/")[3:], _json(body) if method != "GET" and body else {})
            if need and not utenti.can(me, need):
                return 403, {"errore": f"il tuo utente non ha il permesso: {utenti.PERMESSI[need].lower()}"}
        q = {k: v[-1] for k, v in query.items()}
        q["_me"] = me
        q["_profilo"] = prof_token                          # il profilo dell'utente (castarr/profili.py)
        if prof and prof.get("bambino") and method != "GET" and not self._child_may(path):
            return 403, {"errore": "il profilo di un bambino guarda e basta: niente modifiche"}
        try:
            parts = [p for p in path.split("/") if p]
            if parts[:2] != ["api", "v1"] or len(parts) < 3:
                raise ApiError(404, "percorso sconosciuto")
            name, rest = parts[2], parts[3:]
            from castarr.plugins import REG
            if name in REG.routes:                       # le rotte dei plugin
                return REG.routes[name][1](self, method, rest, body, q)
            if name == "plugin":
                return self.plugin_route(method, rest, body)
            if name == "alberatura":                    # cartella principale, archivi e regole (issue #43)
                return self.alberatura(method, rest, q, body)
            if method == "GET" and not rest:
                fn = {"libreria": self.libreria,
                      "impostazioni": self.impostazioni,
                      "ciclo": self.ciclo_stato,
                      "stato": self.stato, "calendario": self.calendario,
                      "tendenze": self.tendenze, "attesi": self.attesi, "in-arrivo": self.in_arrivo, "dove": self.dove,
                      "collegati": self.collegati,
                      "liste": self.liste,
                      "scheda": self.scheda,
                      "richieste": self.richieste,
                      "catalogo": self.catalogo, "cartelle": self.cartelle,
                      "consigliati": self.consigliati, "simili": self.simili, "saga": self.saga, "continua": self.continua,
                      "menu": self.menu}.get(name)
                if fn:
                    return 200, fn(q)
            if name == "calendario" and rest:            # #81: il calendario fuori da Pinakes
                return self.calendario_fuori(method, rest, _json(body) if method == "POST" else {})
            if method == "GET" and name == "richieste" and len(rest) == 1:
                return 200, self.richiesta(int(rest[0]))
            if method == "GET" and name == "serie" and len(rest) == 1:
                return 200, self.serie_episodi_visti(self.serie_dettaglio(int(rest[0])), q)
            if method == "GET" and name == "serie" and len(rest) == 3 and rest[1] == "stagione":
                return 200, self.stagione_dettagli(int(rest[0]), int(rest[2]))
            if method == "POST" and name == "continua" and not rest:     # le azioni rapide della Home
                return 200, self.continua_azione(_json(body), q)
            if method == "POST" and name == "serie" and rest[1:] == ["visto"]:
                return 200, self.segna_visti(int(rest[0]), _json(body), q)
            if name == "serie" and rest[1:] == ["film"]:      # episodi che sono film della libreria
                return 200, self.serie_film(int(rest[0]), method, q, _json(body) if method == "POST" else {})
            if method == "GET" and name == "lavori" and len(rest) == 1:
                return 200, self.lavoro(int(rest[0]))
            if method == "POST":
                data = json.loads(body or b"{}") if body and name != "backup" else {}     # backup/carica: un file
                actions = {("monitora",): self.monitora, ("rimuovi",): self.rimuovi,
                           ("ciclo", "automatico"): self.ciclo_imposta}
                fn = actions.get((name, *rest))
                if fn:
                    return 200, fn(data)
                if name == "importa" and not rest:
                    return 202, self.importa(data)
            if method == "POST" and name == "richieste" and not rest:
                try:
                    data = json.loads(body or b"{}")
                except ValueError as e:
                    raise ApiError(400, "JSON non valido") from e
                return 202, self.nuova_richiesta(data)
            if name == "configurazione":
                return self._configurazione(method, rest, body)
            if method == "POST" and name == "dopo-visione" and rest == ["esegui"]:
                return 202, self.azioni({"azione": "regole"})
            if name == "categoria" and method == "POST" and not rest:
                data = _json(body)
                if data.get("tipo") not in ("serie", "film"):
                    raise ApiError(400, "tipo: serie | film")
                with self.db() as db:
                    try:
                        return 200, categories.set_category(db, self.settings, data["tipo"], int(data["id"]),
                                                            data.get("categoria") or None, bool(data.get("sposta")))
                    except (ValueError, OSError) as e:
                        raise ApiError(400, str(e)) from e
            if name == "titolo":
                return self._titolo(method, rest, q, _json(body))
            if name == "saga" and method == "POST" and rest == ["segui"]:
                return 200, self.saga_segui(_json(body))
            if name == "saghe" and method == "GET" and not rest:
                with self.db() as db:
                    return 200, sagas.followed(db)
            if name == "rete" and method == "GET" and not rest:
                return 200, network_folders.status(self.settings)
            if name == "rete" and method == "POST" and rest in (["monta"], ["smonta"]):
                data = _json(body)
                if rest == ["smonta"]:
                    return 200, network_folders.unmount(str(data.get("nome") or ""))
                f = next((x for x in self.settings.cartelle_rete if x.get("nome") == data.get("nome")), None)
                if f is None:
                    raise ApiError(404, "cartella di rete sconosciuta: salvala prima nelle Impostazioni")
                r = network_folders.mount(f)
                self.cache.data.pop(("controlli",), None)
                return 200, r
            if name == "media" and method == "GET" and rest in (["dettagli"], ["fotogramma"], ["anteprima"]):
                from castarr.panel_api import Raw
                try:
                    f = media_check.check_path(self.settings, q.get("percorso", ""))
                    if rest == ["dettagli"]:
                        return 200, self.cache.get(("media", str(f), f.stat().st_mtime), lambda: media_check.details(f), seconds=3600)
                    if rest == ["fotogramma"]:
                        d = self.cache.get(("media", str(f), f.stat().st_mtime), lambda: media_check.details(f), seconds=3600)
                        return 200, Raw(media_check.frame(f, float(q.get("pos") or 0.5), d["durata"]), "image/jpeg")
                    return 200, Raw(media_check.clip(f, float(q.get("da") or 0)), "video/mp4")
                except (media_check.MediaError, OSError, ValueError) as e:
                    raise ApiError(400, str(e)) from e
            if name == "tmdb" and method == "GET" and rest == ["cerca"]:
                from castarr.sagas import Tmdb, TmdbError
                try:
                    res = Tmdb(self.settings.tmdb_api_key or "").search_movies(q.get("q", ""))
                except TmdbError as e:
                    raise ApiError(400, str(e)) from e
                with self.db() as db:
                    for r in res:
                        row = db.movie(-r["tmdb_id"]) or db.conn.execute(
                            "SELECT * FROM movies WHERE tmdb = ?", (r["tmdb_id"],)).fetchone()
                        r["gia_presente"] = row is not None
                        r["su_disco"] = _on_disk(db, "film", row["id"]) if row is not None else None
                return 200, res
            if name == "primo-avvio":
                with self.db() as db:
                    if method == "POST" and rest == ["disclaimer"]:
                        avvio.accept_disclaimer(db)
                    elif method != "GET" or rest:
                        raise ApiError(404, "percorso sconosciuto")
                    return 200, {**avvio.checklist(db, self.settings), "testo_disclaimer": avvio.DISCLAIMER}
            if name == "backup":
                with self.db() as db:
                    if method == "GET" and not rest:
                        return 200, avvio.list_backups(self.settings.database)
                    if method == "POST" and rest == ["ora"]:
                        return 200, {"creato": avvio.make_backup(db, self.settings.database).name}
                    if method == "POST" and rest == ["ripristina"]:
                        try:
                            r = avvio.restore_backup(db, self.settings.database, str(_json(body).get("nome") or ""))
                        except ValueError as e:
                            raise ApiError(400, str(e)) from e
                        self._reload_after_restore(db)
                        return 200, r
                    if method == "POST" and rest == ["carica"]:
                        # primo avvio (issue #50): un backup .db o un'esportazione .json portati da fuori
                        try:
                            r = avvio.restore_upload(db, self.settings.database, body)
                        except ValueError as e:
                            raise ApiError(400, str(e)) from e
                        self._reload_after_restore(db)
                        return 200, r
                raise ApiError(404, "percorso sconosciuto")
            if name == "esporta" and method == "GET" and not rest:
                with self.db() as db:
                    return 200, avvio.export(db, include_secrets=q.get("segreti") in ("1", "si", "true"))
            if name == "importa-configurazione" and method == "POST" and not rest:
                with self.db() as db:
                    avvio.make_backup(db, self.settings.database) if self.settings.database != ":memory:" else None
                    try:
                        r = avvio.import_(db, _json(body))
                    except ValueError as e:
                        raise ApiError(400, str(e)) from e
                    self._reload_after_restore(db)
                return 200, r
            if name == "trakt" and rest == ["collega"]:
                return 200, self.trakt_collega(method, q)
            if name == "trakt" and rest == ["visti"]:
                return 200, self.trakt_visti_di(method, _json(body))
            if name == "io" and rest[:1] == ["trakt"]:
                return 200, self.io_trakt(method, rest[1:], q)
            if name == "tmdb" and rest and rest[0] == "collega":
                return 200, self.tmdb_collega(method, rest[1:], _json(body))
            if name == "collezioni" and method == "GET" and not rest:
                if q.get("aggiorna"):
                    self.cache.data.pop(("collezioni",), None)
                tmdb = self._tmdb()
                with self.db() as db:
                    try:
                        return 200, self.cache.get(("collezioni",), lambda: sagas.library_collections(db, tmdb), seconds=3600)
                    except sagas.TmdbError as e:
                        raise ApiError(502, str(e)) from e
            if name == "file-grandi" and method == "GET" and not rest:
                limit = max(10, min(500, int(q.get("limite") or 150)))
                if q.get("aggiorna"):
                    self.cache.data.pop(("file_grandi", limit), None)
                with self.db() as db:
                    return 200, self.cache.get(("file_grandi", limit), lambda: shrink.analyze(db, self.settings, limit), seconds=3600)
            if name == "file-grandi" and method == "POST" and rest == ["riduci"]:
                data = _json(body)
                paths = [str(x) for x in (data.get("percorsi") or [])]
                formato = data.get("formato") or None
                if not paths:
                    raise ApiError(400, "nessun file scelto")
                from castarr.presets import PRESETS
                if formato and formato not in PRESETS:
                    raise ApiError(400, f"formato sconosciuto: {formato}")
                with self.db() as db:
                    shrink.queue_add(db, paths, formato)
                return 202, self.submit_shrink(paths, formato).as_dict()
            if name == "da-abbinare" and method == "GET" and not rest:
                if q.get("aggiorna"):
                    self.cache.data.pop(("da_abbinare",), None)
                with self.db() as db:
                    voci = self.cache.get(("da_abbinare",), lambda: unmatched.find(db, self.settings), seconds=900)
                    return 200, {"voci": voci, "ignorati": unmatched.ignored(db)}
            if name == "sciolti":                      # issue #80: file non agganciati
                return self.file_sciolti(method, rest, body, q)
            if name == "riconcilia":                   # tutta la serie: i file su disco contro gli episodi dei dati
                return self.riconcilia_serie(method, rest, body)
            if name == "da-abbinare" and method == "GET" and rest == ["proposta"]:
                # il titolo che dicono gli id del .nfo, cercato nella fonte di dati (stessa forma di metadati/cerca)
                from castarr import nfo
                path, tipo = q.get("percorso") or "", "film" if q.get("tipo") == "film" else "serie"
                info = nfo.for_entry(Path(path), tipo) if path else None
                if not info or not info.get("ids"):
                    return 200, []
                with self.db() as db:
                    meta = self.meta(db)
                    if not meta.sources:
                        return 200, []
                    for id_type in ("tmdb", "tvdb", "imdb"):
                        if not info["ids"].get(id_type) or (id_type == "tvdb" and tipo == "film"):
                            continue
                        try:
                            r = self.cache.get(("nfo_proposta", tipo, id_type, info["ids"][id_type]),
                                               lambda: meta.lookup("movie" if tipo == "film" else "show", id_type, info["ids"][id_type]),
                                               seconds=86400)
                        except Exception:  # noqa: BLE001 - la fonte non lo trova o non risponde: si cerca a mano
                            r = None
                        if r and r.get("id"):
                            have = bool(db.conn.execute(f"SELECT 1 FROM {'movies' if tipo == 'film' else 'shows'} WHERE id = ?",
                                                        (r["id"],)).fetchone())
                            return 200, [{"trakt_id": r["id"], "titolo": r["title"], "anno": r.get("year"),
                                          "trama": (r.get("overview") or "")[:240], "poster": r.get("poster"), "da": id_type,
                                          "gia_presente": have, "su_disco": _on_disk(db, tipo, r["id"]) if have else None}]
                return 200, []
            if name == "da-abbinare" and method == "GET" and rest == ["piano"]:
                with self.db() as db:
                    try:
                        return 200, unmatched.merge_plan(db, self.settings, q.get("percorso", ""), q.get("verso") or "principale")
                    except (OSError, ValueError) as e:
                        raise ApiError(400, str(e)) from e
            if name == "da-abbinare" and method == "GET" and rest == ["doppie"]:
                verso = q.get("verso") or "archivio"

                def plans():
                    with self.db() as db:
                        out = []
                        for v in unmatched.duplicates(db, self.settings):
                            try:
                                out.append(unmatched.merge_plan(db, self.settings, v["percorso"], verso))
                            except (OSError, ValueError) as e:
                                out.append({"percorso": v["percorso"], "titolo": v["titolo"]["titolo"], "errore": str(e)})
                        return out
                if q.get("aggiorna"):
                    self.cache.data.pop(("doppie", verso), None)
                return 200, self.cache.get(("doppie", verso), plans, seconds=600)
            if name == "importa" and rest:
                return self.importa_cartella(method, rest, body, q)
            if name == "da-abbinare" and method == "GET" and rest == ["unioni"]:
                return 200, self.unioni_in_corso()
            if name == "da-abbinare" and method == "POST" and rest in (["unisci"], ["unisci-tutte"]):
                data = _json(body)
                verso = str(data.get("verso") or "principale")
                tieni = data.get("tieni") if data.get("tieni") in ("questa", "altra") else None
                titolo_hint = data.get("titolo") if isinstance(data.get("titolo"), dict) else None
                paths = [str(x) for x in (data.get("percorsi") or [])] if rest == ["unisci-tutte"] else [str(data.get("percorso") or "")]
                paths = [p for p in paths if p]
                if not paths:
                    raise ApiError(400, "nessuna copia doppia scelta")
                busy = self._merging_paths()
                paths = [p for p in paths if p not in busy]
                if not paths:          # già in corso (es. la pagina ricaricata): si riprende quel lavoro
                    job = next((j for j in self._merge_jobs() if j.state in ("in_coda", "in_corso")), None)
                    if job:
                        return 202, job.as_dict()
                    raise ApiError(409, "queste copie doppie si stanno già unendo")
                return 202, self.submit_merge(paths, verso, tieni, titolo_hint).as_dict()
            if name == "da-abbinare" and method == "POST" and rest in (["collega"], ["ignora"], ["sposta"], ["cancella"]):
                data = _json(body)
                path = str(data.get("percorso") or "")
                with self.db() as db:
                    if rest == ["cancella"]:
                        try:
                            r = unmatched.delete(db, self.settings, path)
                        except (OSError, ValueError) as e:
                            raise ApiError(400, str(e)) from e
                    elif rest == ["ignora"]:
                        unmatched.ignore(db, path, data.get("ignora", True) is not False)
                        r = {"ok": True}
                    elif rest == ["sposta"]:
                        try:
                            r = unmatched.move_to_category(db, self.settings, path, str(data.get("categoria") or ""))
                        except (OSError, ValueError) as e:
                            raise ApiError(400, str(e)) from e
                    else:
                        tipo = "film" if data.get("tipo") == "film" else "serie"
                        try:
                            tid = data.get("trakt_id")
                            if data.get("tmdb_id"):     # film che su Trakt non c'è: lo si prende da TMDB
                                from castarr.sagas import Tmdb, TmdbError
                                try:
                                    tid = library.add_movie_tmdb(db, Tmdb(self.settings.tmdb_api_key or ""), int(data["tmdb_id"]))
                                except TmdbError as e:
                                    raise ValueError(str(e)) from e
                                tipo = "film"
                            if not data.get("conferma"):    # doppione? prima si sceglie quale copia tenere
                                c = unmatched.conflict(db, self.settings, path, tipo, int(tid))
                                if c:
                                    return 200, {"doppia": c}
                            r = unmatched.link(db, self.meta(db), self.settings, path, tipo, int(tid))
                        except (KeyError, ValueError) as e:
                            raise ApiError(400, str(e)) from e
                self.cache.data.pop(("da_abbinare",), None)
                self.cache.data.pop(("sciolti",), None)
                return 200, r
            if name == "identita" and method == "POST" and rest == ["scrivi"]:
                # issue #66: una tantum, l'identità (.nfo) per tutto quello che è già abbinato
                def go(job):
                    from castarr import identita
                    with self.db() as db2:
                        r = identita.write_all(db2, progress=lambda m: setattr(job, "message", m))
                    job.dettagli = r
                    nuovi = r.get("scritto", 0) + r.get("completato", 0) + r.get("aggiornato", 0)
                    job.message = (f"identità scritta per {nuovi} {'titolo' if nuovi == 1 else 'titoli'}" + (f", {r['presente']} l'avevano già" if r.get("presente") else "")
                                   + (f", {r['non_scrivibile']} in cartelle in sola lettura" if r.get("non_scrivibile") else ""))
                return 202, self.worker.submit("import", "scrivo l'identità accanto ai file", go).as_dict()
            if name == "voto" and method == "POST" and not rest:
                return 200, self.vota(_json(body))
            if name == "letture":
                return self.letture_route(method, rest, q, body)
            if name == "gioca" and len(rest) >= 2 and _id_ok(rest[1]):
                return self.gioca_route(method, rest, q, body)
            if name == "profili":
                return self.profili_route(method, rest, q, body)
            if name == "scaffali":
                return self.scaffali_route(method, rest, q, body)
            if name == "gmail":
                return self.gmail_route(method, rest, body)
            if name == "utenti":
                return self.utenti_route(method, rest, _json(body) if method == "POST" else {})
            if name == "agenti":
                return self.agenti_route(method, rest, _json(body) if method == "POST" else {})
            if name == "qualita" and rest == ["scaffale"]:
                return 200, self.qualita_scaffale(method, q, _json(body) if method == "POST" else {})
            if name == "universi":
                return self.universi_route(method, rest, body)
            if name == "aiuto" and method == "POST" and rest == ["chat"]:
                return 200, self.aiuto_chat(_json(body))
            if name == "liste" and rest == ["libreria"]:
                with self.db() as db:
                    if method == "POST":
                        sel = [x if x == "watchlist" else int(x) for x in (_json(body).get("liste") or [])
                               if x == "watchlist" or str(x).isdigit()]
                        db.set_json(library.LIBRARY_LISTS, sel)
                        db.commit()
                    chosen = library.library_lists(db)
                    return 200, {"liste": [{"id": x["id"], "nome": x["nome"], "quanti": len(x["elementi"]),
                                            "attiva": x["id"] in chosen} for x in self._trakt_lists(db)]}
            if name == "liste" and method == "GET" and rest == ["titolo"]:
                return 200, self.liste_titolo(q)
            if name == "liste" and method == "POST" and rest == ["elemento"]:
                return 200, self.liste_elemento(_json(body))
            if name == "liste" and method == "POST" and rest == ["nuova"]:
                return 200, self.liste_nuova(_json(body))
            if name == "hardware" and method == "GET" and not rest:
                return 200, self.cache.get(("hardware",), hardware.detect, seconds=600)
            if name == "lingue" and method == "GET" and not rest:
                return 200, languages.catalog()
            if name == "catalogo" and method == "POST" and rest == ["scarta"]:
                return 200, self.catalogo_scarta(_json(body))
            if name == "metadati" and method == "GET" and not rest:
                return 200, metadata.capabilities(self.settings)
            if name in ("trakt", "metadati") and method == "GET" and rest == ["cerca"]:
                # ricerca nella fonte principale (Trakt, altrimenti TMDB o TheTVDB)
                tipo = q.get("tipo", "film")
                if tipo not in KINDS or not (q.get("q") or "").strip():
                    raise ApiError(400, "servono tipo (film|serie) e q")
                with self.db() as db:
                    res = self.meta(db).search("movie" if tipo == "film" else "show", q["q"].strip(), limit=12)
                    out = []
                    for r in res:
                        if not r.get("id"):
                            continue
                        have = bool(db.conn.execute(f"SELECT 1 FROM {'movies' if tipo == 'film' else 'shows'} WHERE id = ?",
                                                    (r["id"],)).fetchone())
                        out.append({"trakt_id": r["id"], "titolo": r["title"], "anno": r.get("year"),
                                    "trama": (r.get("overview") or "")[:240], "poster": r.get("poster"),
                                    "gia_presente": have, "su_disco": _on_disk(db, tipo, r["id"]) if have else None})
                    return 200, out
            if name == "grafana" and method == "GET" and not rest:          # #85: stato dell'invio (mai il token)
                from castarr import grafana
                return 200, grafana.status()
            if name == "grafana" and method == "POST" and rest == ["prova"]:
                from castarr import grafana
                raw = str(_json(body).get("token") or "").strip()
                return 200, grafana.test(self.settings, None if raw == settings_store.MASK else raw or None)
            if name == "webhook" and method == "POST" and rest == ["prova"]:
                return 200, notify.send(self.settings, "importato", "Prova da Pinakes",
                                        "Se leggi questo messaggio il webhook funziona.", wait=True)
            if method == "GET" and name == "regole" and not rest:
                return 200, self.regola(q)
            if method == "POST" and name == "regole" and not rest:
                return 200, self.salva_regola(_json(body))
            if method == "POST" and name == "azioni" and not rest:
                return 202, self.azioni(_json(body))
            if method == "GET" and name == "dopo-visione" and not rest:
                return 200, self.dopo_visione_stato(q)
            if method == "POST" and name == "ciclo" and not rest:
                return 202, self.avvia_ciclo().as_dict()
            raise ApiError(404, "percorso sconosciuto")
        except ApiError as e:
            msg = str(e)
            if e.status == 404 and msg == "percorso sconosciuto":      # dice quale, così si capisce chi l'ha chiesto
                msg += f": {method} {path}"
            return e.status, {"errore": msg}
        except metadata.Unsupported as e:       # funzione che le fonti configurate non hanno
            return 409, {"errore": str(e), "non_disponibile": True}
        except metadata.MetadataError as e:
            return 502, {"errore": str(e), "motivo": "non_risponde"}
        except TraktAuthError as e:             # issue #62: «non collegato» non è «non risponde»
            return 409, {"errore": f"Trakt: {e}", "motivo": "trakt_non_collegato"}
        except TraktError as e:
            return 502, {"errore": f"Trakt: {e}", "motivo": "non_risponde"}
        except (ValueError, KeyError) as e:
            return 400, {"errore": f"parametro non valido: {e}"}

    # --------------------------------------------------------------- dopo la visione
    def _migrate_rules(self, db) -> None:
        """Una volta: le regole di prima (dopo la visione, di archivio) diventano regole dei cataloghi."""
        from castarr import regole
        try:
            r = regole.migrate(db, self.settings)
            if r:
                self.settings = settings_store.update(db, self.base_settings, self.settings, r)
        except Exception as e:  # noqa: BLE001 - le regole si rifanno dal pannello
            print(f"Pinakes: regole di prima non portate nei cataloghi ({e})", flush=True)

    def regola(self, q) -> dict:
        """Le regole di un catalogo (tipo=catalogo, nome) o di una serie o un film (tipo=serie|film, id): le sue
        (None = quelle del catalogo) e quelle del catalogo, con le scelte per l'editor (regole.py)."""
        from castarr import categories, regole
        tipo, s = q.get("tipo"), self.settings
        if tipo in ("catalogo", "scaffale"):
            nome = q.get("nome") or q.get("id") or ""
            cat = next((c for c in s.categorie if c["nome"] == nome), None)
            if cat is None:
                raise ApiError(404, f"catalogo «{nome}» non trovato")
            rules = list(cat.get("regole") or [])
            return {"catalogo": {"nome": nome, "tipo": cat["tipo"], "regole": rules}, "proprie": rules,
                    "descrizione": regole.describe(rules), "scelte": self._rule_choices(s, cat["tipo"], nome)}
        if tipo not in ("serie", "film", "stagione"):
            raise ApiError(400, "tipo: catalogo | serie | film")
        tipo = "serie" if tipo == "stagione" else tipo
        rid = int(q["id"])
        with self.db() as db:
            row = db.movie(rid) if tipo == "film" else db.show(rid)
            if row is None:
                raise ApiError(404, "titolo non trovato")
            cat = categories.of(s, tipo, row)[0]
            own = regole.title_rules(db, tipo, rid)
            summ = regole.summary(db, s, tipo, rid, cat)
        return {"catalogo": {"nome": cat["nome"], "tipo": cat["tipo"], "regole": list(cat.get("regole") or [])} if cat else None,
                **summ, "proprie": own, "scelte": self._rule_choices(s, tipo, cat["nome"] if cat else None)}

    def _rule_choices(self, s, tipo: str, catalogo: str | None) -> dict:
        """Le scelte dell'editor delle regole, con gli scaffali che ci sono (per «se sullo scaffale»)."""
        from castarr import regole, scaffali
        out = regole.choices(s, tipo, catalogo)
        with self.db() as db:
            out["scaffali"] = [x["nome"] for x in scaffali.elenco(db)]
        return out

    def salva_regola(self, data: dict) -> dict:
        """{tipo: catalogo, nome, regole} o {tipo: serie|film, id, regole} (regole null = quelle del catalogo)."""
        from castarr import categories, regole
        tipo, s = data.get("tipo"), self.settings
        try:
            if tipo in ("catalogo", "scaffale"):
                nome = data.get("nome") or data.get("id") or ""
                cats = [dict(c) for c in s.categorie]
                cat = next((c for c in cats if c["nome"] == nome), None)
                if cat is None:
                    raise ApiError(404, f"catalogo «{nome}» non trovato")
                cat["regole"] = regole.clean(data.get("regole") or [], cat["tipo"], list(s.archivi), nome)
                with self.db() as db:
                    self.settings = settings_store.update(db, self.base_settings, s, {"categorie": cats})
                return self.regola({"tipo": "catalogo", "nome": nome})
            if tipo not in ("serie", "film"):
                raise ApiError(400, "tipo: catalogo | serie | film")
            rid = int(data["id"])
            with self.db() as db:
                row = db.movie(rid) if tipo == "film" else db.show(rid)
                if row is None:
                    raise ApiError(404, "titolo non trovato")
                cat = categories.of(s, tipo, row)[0]
                regole.set_title_rules(db, tipo, rid, data.get("regole"), list(s.archivi), cat["nome"] if cat else None)
        except (regole.RegolaError, settings_store.ConfigError) as e:
            raise ApiError(400, str(e)) from e
        return self.regola({"tipo": tipo, "id": rid})

    def azioni(self, data: dict) -> dict:
        """Azione manuale: {tipo: serie|stagione|film|episodio, id, stagione, azione: archivia|elimina|regole}.
        Senza tipo: le regole su tutta la libreria."""
        azione = data.get("azione", "regole")
        if azione not in ("archivia", "elimina", "regole"):
            raise ApiError(400, "azione: archivia | elimina | regole")
        scope = {k: data[k] for k in ("tipo", "id", "stagione") if data.get(k) not in (None, "")} or None
        if scope and scope.get("tipo") not in ("serie", "stagione", "film", "episodio"):
            raise ApiError(400, "tipo: serie | stagione | film | episodio")
        label = {"archivia": "archivia ora", "elimina": "elimina ora", "regole": "applica le regole"}[azione]
        label += f" ({data.get('titolo') or (scope or {}).get('tipo') or 'tutta la libreria'})"

        ratings = self._ratings() if azione == "regole" else None

        def go(job: Job) -> None:
            from castarr import regole
            with self.db() as db:
                if azione == "regole":
                    r = regole.run(db, self.settings, ratings=ratings, scope=scope,
                                   progress=lambda m: setattr(job, "message", m))
                else:
                    r = post_watch.run(db, self.settings, scope=scope, force=azione)
            if r.da_ridurre:
                self.submit_shrink(r.da_ridurre)
            job.message = r.note() or "niente da fare"
        return self.worker.submit("ciclo_vita", label, go).as_dict()

    def alberatura(self, method: str, rest: list, q: dict, body: bytes):
        """Cartella principale unica, migrazione, riordino secondo l'alberatura, regole di archivio (issue #43)."""
        from castarr import cartelle
        s = self.settings
        data = _json(body) if method == "POST" else {}
        try:
            if method == "GET" and not rest:
                from castarr import regole
                with self.db() as db:
                    pronti = [x for x in regole.due(db, s, ratings=self._ratings()) if x["azione"] == "archivia"] \
                        if s.cartella_principale and s.archivi else []
                from castarr.config import CARTELLA_PRINCIPALE
                return 200, {"principale": s.cartella_principale, "proposta": cartelle.proposed_root(s),
                             "predefinita": CARTELLA_PRINCIPALE,
                             "archivi": cartelle.archives_state(s),
                             "scaffali": [{"nome": c["nome"], "tipo": c["tipo"], "cartella": c["cartella"],
                                           "esempio": cartelle.example(c)} for c in s.categorie],
                             "da_archiviare": [{k: x.get(k) for k in ("titolo", "file", "catalogo", "archivio", "regola")} for x in pronti[:300]],
                             "quanti_da_archiviare": len(pronti)}
            if method == "POST" and rest == ["piano"]:
                return 200, cartelle.plan(s, data.get("radice"))
            if method == "POST" and rest == ["segna-archivio"]:     # «È il disco giusto»: un disco nuovo e vuoto
                a = next((a for a in s.archivi if a["nome"] == data.get("nome")), None)
                if a is None:
                    return 404, {"errore": "archivio sconosciuto"}
                cartelle.mark_archive(a["percorso"])
                cartelle.ensure_archive_dirs(s)
                return 200, {"ok": True, "archivi": cartelle.archives_state(s)}
            if method == "POST" and rest in (["inizia"], ["rinomina"]):
                with self.db() as db:
                    if rest == ["inizia"]:
                        r = {"impostazioni": cartelle.start(s, data.get("radice"), data.get("scaffali")), "errori": []}
                    else:
                        r = cartelle.rename(db, s, str(data.get("scaffale") or ""), str(data.get("sottocartella") or ""))
                    self.settings = settings_store.update(db, self.base_settings, self.settings, r["impostazioni"])
                cartelle.ensure_tree(self.settings)
                self.cache.data.clear()
                return 200, {"ok": True, "errori": r["errori"], "principale": self.settings.cartella_principale}
            if method == "POST" and rest == ["migra"]:
                radice = data.get("radice")
                cartelle.plan(s, radice)                      # errori subito, non nel lavoro
                chosen = data.get("sposta")

                def go(job):
                    with self.db() as db:
                        r = cartelle.migrate(db, self.settings, radice, chosen, progress=lambda m: setattr(job, "message", m))
                        self.settings = settings_store.update(db, self.base_settings, self.settings, r["impostazioni"])
                        cartelle.ensure_tree(self.settings)
                        try:
                            letture.scan(db, self.settings)
                        except Exception:  # noqa: BLE001 - la rilettura la rifà il ciclo
                            pass
                    self.cache.data.clear()
                    job.dettagli = {"spostati": r["spostati"], "errori": r["errori"]}
                    job.message = f"cartella principale {self.settings.cartella_principale}: spostati {r['spostati']}" + \
                        (f", problemi {len(r['errori'])}" if r["errori"] else "")
                return 202, self.worker.submit("sposta", "passa alla cartella principale", go).as_dict()
            if rest == ["riordina"]:
                nome = (q.get("scaffale") if method == "GET" else data.get("scaffale")) or ""
                with self.db() as db:
                    p = cartelle.video_plan(db, s, nome)
                if method == "GET":
                    return 200, p
                ok = {int(x) for x in data.get("ids") or []}
                moves = [m for m in p["sposta"] if m["id"] in ok]
                if not moves:
                    raise ApiError(400, "niente da spostare")

                def go(job, moves=moves):
                    with self.db() as db:
                        r = cartelle.video_apply(db, self.settings, nome, moves, progress=lambda m: setattr(job, "message", m))
                    job.dettagli = r
                    job.message = f"spostati {r['spostati']}" + (f", problemi {len(r['errori'])}" if r["errori"] else "")
                return 202, self.worker.submit("sposta", f"riordina «{nome}»", go).as_dict()
            if method == "POST" and rest == ["archivia"]:
                ratings = self._ratings()

                def go(job):
                    from castarr import regole
                    with self.db() as db:
                        r = regole.run(db, self.settings, ratings=ratings, progress=lambda m: setattr(job, "message", m))
                    if r.da_ridurre:
                        self.submit_shrink(r.da_ridurre)
                    job.message = r.note() or "niente da fare"
                return 202, self.worker.submit("ciclo_vita", "applica le regole dei cataloghi", go).as_dict()
        except cartelle.CartelleError as e:
            raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def dopo_visione_stato(self, q) -> dict:
        """Le regole dei cataloghi, cosa fanno adesso e cosa hanno fatto."""
        from castarr import archivi, regole
        s = self.settings
        with self.db() as db:
            prossime = regole.due(db, s, ratings=self._ratings())
            visti = db.conn.execute(
                "SELECT (SELECT COUNT(*) FROM episodes WHERE watched_at IS NOT NULL AND file_path IS NOT NULL) + "
                "(SELECT COUNT(*) FROM movies WHERE watched_at IS NOT NULL AND file_path IS NOT NULL)").fetchone()[0]
            log = [dict(r) for r in db.conn.execute("SELECT * FROM post_watch_log ORDER BY id DESC LIMIT 200")]
        return {"cataloghi": [{"nome": c["nome"], "tipo": c["tipo"], "regole": regole.describe(c.get("regole") or [])}
                              for c in s.categorie],
                "archivi": [{"nome": a["nome"], "acceso": archivi.ready(s, archivio=a["nome"])} for a in s.archivi],
                "visti_su_disco": visti,
                "pronti": [{k: x.get(k) for k in ("titolo", "file", "azione", "regola", "origine", "archivio", "catalogo")}
                           | {"visto": x.get("visto"), "arrivo": (x.get("quando") or {}).get("arrivo")} for x in prossime[:300]],
                "registro": log}

    # --------------------------------------------------------------- impostazioni
    def _configurazione(self, method: str, rest: list, body: bytes):
        with self.db() as db:
            if method == "GET" and not rest:
                return 200, settings_store.describe(self.base_settings, self.settings,
                                                    settings_store.overrides(db))
            data = _json(body)
            extra: dict = {}
            try:
                if method == "POST" and not rest:
                    old = self.settings
                    self.settings = settings_store.update(db, self.base_settings, self.settings,
                                                          data.get("valori") or {})
                    from castarr.plugins import REG
                    changed = set(data.get("valori") or {})
                    for pid, fn in REG.on_settings:      # i plugin reagiscono; quello che rispondono va nella risposta
                        try:
                            r = fn(self, old, self.settings, changed)
                            if isinstance(r, dict):
                                extra.update(r)
                        except Exception as e:  # noqa: BLE001
                            print(f"Pinakes: plugin {pid}: {e}", flush=True)
                elif method == "POST" and rest == ["ripristina"]:
                    self.settings = settings_store.reset(db, self.base_settings, str(data.get("nome")))
                else:
                    raise ApiError(404, "percorso sconosciuto")
            except settings_store.ConfigError as e:
                return 400, {"errore": str(e)}
            self.cache.data.clear()
            if method == "POST":
                from castarr import cartelle
                cartelle.ensure_tree(self.settings)           # scaffali nuovi: la loro cartella c'è subito (issue #43)
                cartelle.ensure_archive_dirs(self.settings)   # e in ogni archivio acceso, quella dei suoi cataloghi
            out = settings_store.describe(self.base_settings, self.settings, settings_store.overrides(db))
            return 200, {**out, **extra}

    def _trakt_for(self, db, key: str):
        """Il client Trakt con il token di un account (quello di Pinakes o di un utente, trakt_visti.py)."""
        c = self.services.trakt(db)
        c.token_key = key
        return c

    def trakt_visti_di(self, method: str, data: dict) -> dict:
        """Di chi sono i visti dell'account Trakt di Pinakes (issue #20): un utente, o nessuno (= di tutti)."""
        from castarr import trakt_visti, utenti
        with self.db() as db:
            if method == "POST":
                uid = data.get("utente")
                if uid is not None and not any(u["id"] == int(uid) for u in utenti.elenco(db)):
                    raise ApiError(400, "utente sconosciuto")
                trakt_visti.set_owner(db, int(uid) if uid is not None else None)
                db.commit()
            g = trakt_visti.owner(db)
            db.commit()
            return {"utente": g.get("utente"), "da": g.get("da"),
                    "utenti": [{"id": u["id"], "nome": u["nome"]} for u in utenti.elenco(db)]}

    def io_trakt(self, method: str, rest: list, q) -> dict:
        """Il tuo account Trakt, per i tuoi visti: basta il login (il Client ID è quello di Pinakes)."""
        from castarr import trakt_visti
        me = q.get("_me")
        uid = me.get("id") if me else None
        if uid is None:
            raise ApiError(400, "senza utenti i visti vanno sull'account di Impostazioni → Trakt")
        links = self.__dict__.setdefault("_io_trakt", {})
        st = links.get(uid) or {}
        if method == "POST" and rest == ["scollega"]:
            with self.db() as db:
                trakt_visti.unlink_user(db, uid)
                db.commit()
            links.pop(uid, None)
            st = {}
        elif method == "POST" and not rest:
            if not self.settings.trakt_client_id:
                raise ApiError(400, "manca il Client ID di Trakt di Pinakes: lo mette chi amministra (Impostazioni → Trakt)")
            key = trakt_visti.user_key(uid)
            with self.db() as db:
                device = self._trakt_for(db, key).start_device_login()
            st = links[uid] = {"codice": device.get("user_code"), "indirizzo": device.get("verification_url"),
                               "stato": "in_attesa", "messaggio": ""}

            def wait() -> None:
                try:
                    with self.db() as db:
                        self._trakt_for(db, key).wait_device_login(device)
                        trakt_visti.linked_user(db, uid)
                        db.commit()
                    st["stato"] = "collegato"
                except Exception as e:  # noqa: BLE001
                    st["stato"], st["messaggio"] = "errore", str(e)
            threading.Thread(target=wait, daemon=True, name="castarr-trakt-io").start()
        elif method != "GET" or rest:
            raise ApiError(404, "percorso sconosciuto")
        with self.db() as db:
            return {**st, **trakt_visti.user_status(db, uid)}

    def trakt_collega(self, method: str, q: dict | None = None) -> dict:
        """Collega l'account Trakt dal pannello (codice da inserire su trakt.tv/activate). I suoi visti sono di chi
        lo collega (trakt_visti.py; si cambia in Impostazioni → Trakt)."""
        st = getattr(self, "_trakt_link", None)
        me = (q or {}).get("_me")
        if method == "POST":
            if not self.settings.trakt_client_id:
                raise ApiError(400, "prima metti il Client ID di Trakt (Impostazioni → Trakt)")
            with self.db() as db:
                device = self.services.trakt(db).start_device_login()
            st = self._trakt_link = {"codice": device.get("user_code"), "indirizzo": device.get("verification_url"),
                                     "stato": "in_attesa", "messaggio": ""}

            def wait() -> None:
                try:
                    with self.db() as db:
                        self.services.trakt(db).wait_device_login(device)
                        from castarr import trakt_visti
                        trakt_visti.set_owner(db, me.get("id") if me else None)
                        db.commit()
                    st["stato"] = "collegato"
                except Exception as e:  # noqa: BLE001
                    st["stato"], st["messaggio"] = "errore", str(e)
            threading.Thread(target=wait, daemon=True, name="castarr-trakt-login").start()
            return st
        with self.db() as db:
            linked = bool(db.get_json("trakt_token"))
        return {**(st or {}), "collegato": linked}

    def tmdb_collega(self, method: str, rest: list[str], data: dict) -> dict:
        """Account TMDB: GET stato; POST {indietro} -> indirizzo da approvare;
        POST conferma {token}; POST scollega."""
        from castarr import tmdb_account
        with self.db() as db:
            if method == "GET":
                return tmdb_account.status(db)
            tmdb = self._tmdb()
            try:
                if rest == ["conferma"]:
                    r = tmdb_account.confirm(tmdb, db, data.get("token") or None)
                elif rest == ["scollega"]:
                    r = tmdb_account.disconnect(tmdb, db)
                elif not rest:
                    return tmdb_account.start(tmdb, db, data.get("indietro") or None)
                else:
                    raise ApiError(404, "percorso sconosciuto")
            except (ValueError, sagas.TmdbError) as e:
                raise ApiError(400, str(e)) from e
        self.cache.data.pop(("user_lists",), None)
        return r

    # ------------------------------------------------ import di una cartella alla volta (importa.py)
    def importa_cartella(self, method: str, rest: list, body: bytes, q: dict | None = None):
        from castarr import importa
        if method == "GET" and rest == ["analisi"]:
            with self.db() as db:
                return 200, db.get_json(importa.KEY) or {}
        if method == "POST" and rest == ["annulla"]:
            with self.db() as db:
                db.set_json(importa.KEY, {})
                db.commit()
            return 200, {"ok": True}
        if method == "GET" and rest == ["doppioni"]:
            q = q or {}
            with self.db() as db:
                return 200, {"gruppi": importa.doppioni(db, self.settings, q.get("percorso") or None, q.get("tieni") or None)}
        data = _json(body)
        if method == "POST" and rest == ["doppioni"]:
            scelte = [x for x in data.get("scelte") or [] if isinstance(x, dict) and x.get("percorso")]
            if not scelte:
                raise ApiError(400, "nessun doppione scelto")

            def gone(job: Job) -> None:
                with self.db() as db:
                    r = importa.elimina_doppioni(db, self.settings, scelte, progress=lambda m: setattr(job, "message", m))
                for k in list(self.cache.data):
                    if k and k[0] in ("da_abbinare", "doppie", "sciolti"):
                        self.cache.data.pop(k, None)
                job.dettagli = r
                job.message = (f"cancellati {r['cancellati']} file doppi ({r['byte'] / 1e9:.1f} GB)"
                               + (f", {r['uniti']} titoli uniti a quelli del catalogo" if r["uniti"] else "")
                               + (f"; problemi {len(r['errori'])}" if r["errori"] else ""))
            return 202, self.worker.submit("sposta", f"elimino {len(scelte)} doppioni", gone).as_dict()
        tipo = data.get("tipo") if data.get("tipo") in importa.TIPI else None
        root = str(data.get("percorso") or "").strip()
        if method == "POST" and rest == ["controlla"]:
            with self.db() as db:
                return 200, importa.check(db, self.settings, str(data.get("voce") or ""), tipo or "serie", int(data["id"]))
        if not root:
            raise ApiError(400, "scegli una cartella")
        if method == "POST" and rest == ["analizza"]:
            def go(job: Job) -> None:
                with self.db() as db:
                    r = importa.analyze(db, self.meta(db), self.settings, root, tipo,
                                        progress=lambda m: setattr(job, "message", m))
                n = {}
                for v in r["voci"]:
                    n[v["stato"]] = n.get(v["stato"], 0) + 1
                job.message = (", ".join(f"{c} {t}" for t, c in r["tipi"].items()) or "niente da importare") + (
                    ": " + ", ".join(f"{k} {c}" for k, c in n.items()) if n else "")
            return 202, self.worker.submit("import", "analizzo " + root.rsplit("/", 1)[-1], go).as_dict()
        if method == "POST" and rest == ["esegui"]:
            with self.db() as db:
                saved = db.get_json(importa.KEY) or {}
            kinds = {v["percorso"]: v.get("tipo") or saved.get("tipo") for v in saved.get("voci") or []} \
                if saved.get("percorso") == importa._p(root) else {}
            scaffali = dict(data.get("scaffali") or {})
            if tipo and data.get("scaffale"):                  # come prima: un tipo solo, un catalogo
                scaffali.setdefault(tipo, data["scaffale"])
            voci = [v for v in data.get("voci") or [] if isinstance(v, dict)]
            groups: dict[str, list[dict]] = {}
            for v in voci:
                t = v.get("tipo") if v.get("tipo") in importa.TIPI else kinds.get(v.get("percorso")) or tipo
                if t:
                    groups.setdefault(t, []).append(v)
            shelves = {}
            for t, vs in groups.items():
                if not any(v.get("azione") in ("importa", "unisci") for v in vs):
                    continue
                shelf = next((c for c in self.settings.categorie if c["nome"] == scaffali.get(t) and c.get("tipo") == t), None)
                if shelf is None:
                    raise ApiError(400, f"scegli un catalogo di {t}")
                shelves[t] = shelf
            if not shelves:
                raise ApiError(400, "niente da importare")
            modo = "aggiungi" if data.get("modo") == "aggiungi" else "sposta"
            skipped: list[str] = []
            if modo == "aggiungi":
                from castarr import categories
                cats = [dict(c) for c in self.settings.categorie]
                changed = False
                for t, shelf in shelves.items():
                    nodes = (saved.get("gruppi") or {}).get(t) or [importa._p(root)]
                    for node in nodes:
                        if not Path(node).is_dir():
                            skipped += [v["percorso"] for v in groups[t] if v.get("percorso") == node]
                            continue
                        if any(importa._p(node) == importa._p(f) or importa._p(node).startswith(importa._p(f) + "/")
                               for f in categories.folders(shelf)):
                            continue
                        for c in cats:
                            if c["nome"] == shelf["nome"]:
                                c["altre_cartelle"] = [*(c.get("altre_cartelle") or []), importa._p(node)]
                                changed = True
                if changed:
                    with self.db() as db:
                        self.settings = settings_store.update(db, self.base_settings, self.settings, {"categorie": cats})
                    self.cache.data.clear()
                    shelves = {t: next(c for c in self.settings.categorie if c["nome"] == sh["nome"]) for t, sh in shelves.items()}

            def go(job: Job) -> None:
                tot = {"importati": 0, "spostati": 0, "uniti": 0, "saltati": 0, "lasciati": 0, "nuovi": 0, "in_attesa": 0,
                       "errori": [f"{Path(x).name}: file sciolto in una cartella mista, per tenerlo dov'è non si può aggiungere; scegli «Sposta»"
                                  for x in skipped]}
                for t, shelf in shelves.items():
                    vs = [v for v in groups[t] if v.get("percorso") not in skipped]
                    with self.db() as db:
                        if t in importa.LETTURE:
                            r = importa.execute_letture(db, self.settings, root, t, shelf, modo, vs,
                                                        progress=lambda m: setattr(job, "message", m))
                        else:
                            r = importa.execute(db, self.meta(db), self.settings, root, t, shelf, modo, vs,
                                                progress=lambda m: setattr(job, "message", m))
                    for k, val in r.items():
                        if k == "errori":
                            tot["errori"] += val
                        elif isinstance(val, int):
                            tot[k] = tot.get(k, 0) + val
                for k in list(self.cache.data):
                    if k and k[0] in ("da_abbinare", "doppie", "sciolti"):
                        self.cache.data.pop(k, None)
                job.dettagli = r = tot
                job.message = (f"importati {r['importati']}" + (f", spostati {r['spostati']}" if r["spostati"] else "")
                               + (f", uniti {r['uniti']}" if r["uniti"] else "") + f", saltati {r['saltati']}"
                               + (f", {r['lasciati']} file uguali già nel catalogo lasciati dove sono" if r.get("lasciati") else "")
                               + (f"; {r['nuovi']} nuovi nel catalogo" if r.get("nuovi") else "")
                               + (f", {r['in_attesa']} da confermare" if r.get("in_attesa") else "")
                               + (f"; {r['non_agganciati']} file non agganciati (vedi «File non agganciati»)"
                                  if r.get("non_agganciati") else "")
                               + (f"; problemi {len(r['errori'])}" if r["errori"] else ""))
            names = ", ".join(f"«{sh['nome']}»" for sh in shelves.values())
            return 202, self.worker.submit("sposta", f"importo in {names}", go).as_dict()
        raise ApiError(404, "percorso sconosciuto")

    # ------------------------------------------------ file non agganciati (issue #80)
    def _check_sciolti(self, db, notes: list | None = None) -> list[dict]:
        """Ricalcola l'elenco, salva il conto e avvisa (webhook) dei file sciolti nuovi."""
        from castarr import sciolti
        voci = sciolti.find(db, self.settings)
        self.cache.data[("sciolti",)] = (time.monotonic(), voci)
        new = sciolti.remember(db, voci)
        if new and notes is not None:
            notes.append(f"file non agganciati: {len(voci)} ({len(new)} nuovi)")
            names = ", ".join(Path(x).name for x in new[:5]) + (" …" if len(new) > 5 else "")
            notify.send(self.settings, "file_sciolti", "File non agganciati",
                        f"{len(new)} video nuovi nelle cartelle dei cataloghi non sono collegati a niente "
                        f"(in tutto {len(voci)}): {names}. Guarda «File non agganciati» nel pannello.", link="sciolti")
        return voci

    def _sciolti_drop(self, db, files: list[str]) -> None:
        """Toglie dall'elenco in memoria i file sistemati: niente giro della libreria per vedere il resto."""
        from castarr import sciolti
        hit = self.cache.data.get(("sciolti",))
        if not hit:
            return
        gone = {f.replace("\\", "/") for f in files}
        voci = [v for v in hit[1] if v["file"] not in gone]
        self.cache.data[("sciolti",)] = (hit[0], voci)
        sciolti.remember(db, voci)

    def _sciolti_again(self, db, files: list[str]) -> list[dict]:
        """Le voci di questi file ricalcolate adesso (una proposta non è andata): nell'elenco in memoria e per il
        pannello. Un file che non è più sciolto sparisce."""
        from castarr import sciolti
        hit = self.cache.data.get(("sciolti",))
        if not files or not hit:
            return []
        files = {f.replace("\\", "/") for f in files}
        old = [v for v in hit[1] if v["file"] in files]
        fresh = sciolti.reclassify(db, self.settings, old) if old else []
        by_file = {v["file"]: v for v in fresh}
        voci = [by_file.get(v["file"], v) if v["file"] in files else v for v in hit[1]]
        voci = [v for v in voci if v["file"] not in files or v["file"] in by_file]
        self.cache.data[("sciolti",)] = (hit[0], voci)
        sciolti.remember(db, voci)
        return fresh + [{"file": f, "via": True} for f in files - set(by_file)]

    def riconcilia_serie(self, method: str, rest: list, body: bytes):
        """GET riconcilia/<id>: l'analisi (non scrive). POST .../applica: ricalcola e applica (copia del database prima).
        POST .../agente: un modello più forte propone le dimensioni delle stagioni su disco; il piano lo rifà Pinakes."""
        from castarr import riconcilia
        if not rest or not rest[0].isdigit():
            raise ApiError(404, "serve l'id della serie")
        sid = int(rest[0])
        data = _json(body) if method == "POST" else {}

        def titoli(db):
            show = db.show(sid)
            return riconcilia.titoli_lingua(self.meta(db), show, self.settings.lingua_mia) if show is not None else None

        def clean(rap: dict) -> dict:
            rap.pop("_alias", None)
            return rap
        dim = data.get("dimensioni") if isinstance(data.get("dimensioni"), dict) else None
        ass = data.get("assolute") if isinstance(data.get("assolute"), dict) else None
        try:
            if method == "GET" and len(rest) == 1:
                with self.db() as db:
                    return 200, clean(riconcilia.analizza(db, self.settings, sid, titoli_extra=titoli(db)))
            if method == "POST" and rest[1:] == ["applica"]:
                with self.db() as db:
                    out = riconcilia.applica(db, self.settings, sid, dim, ass, titoli(db), conferma=data.get("conferma") is True)
                self.cache.data.clear()
                return 200, out
            if method == "POST" and rest[1:] == ["agente"]:
                from castarr import agente as agente_mod
                p = agente_mod.problema(self.settings)
                if p:
                    raise ApiError(400, f"agente non pronto: {p}")
                with self.db() as db:
                    extra = titoli(db)
                    rap = riconcilia.analizza(db, self.settings, sid, titoli_extra=extra)
                    req = riconcilia.agent_request(rap, db, self.settings)

                def ask(job: Job) -> None:
                    job.message = f"l'agente guarda i file di «{rap['serie']['titolo']}»..."
                    res = agente_mod.riconcilia(self.settings, req)
                    with self.db() as db2:
                        out = clean(riconcilia.analizza(db2, self.settings, sid, res.get("dimensioni"), res.get("assolute"), extra))
                    out["spiegazione"] = res.get("spiegazione") or ""
                    job.dettagli = out
                    v = out["verifica"]
                    job.message = ("proposta verificata" if v["buona"] else "proposta da confermare" if v["da_confermare"]
                                   else "la proposta dell'agente non passa la verifica")
                return 202, self.worker.submit("riconosci", f"agente: riconcilia «{rap['serie']['titolo']}»", ask).as_dict()
        except ValueError as e:
            raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def file_sciolti(self, method: str, rest: list, body: bytes, q: dict):
        from castarr import sciolti
        if method == "GET" and not rest:
            with self.db() as db:
                if q.get("aggiorna"):
                    self.cache.data.pop(("sciolti",), None)
                voci = self.cache.get(("sciolti",), lambda: sciolti.find(db, self.settings), seconds=900)
                sciolti.remember(db, voci)
                return 200, {"voci": voci, "ignorati": sciolti.ignored(db), "motivi": sciolti.MOTIVI}
        if method == "GET" and rest == ["episodi"]:
            with self.db() as db:
                return 200, sciolti.episode_choices(db, int(q.get("show_id") or 0))
        data = _json(body)
        if method == "POST" and rest == ["ignora"]:
            with self.db() as db:
                sciolti.ignore(db, str(data.get("file") or ""), data.get("ignora", True) is not False)
                db.commit()
            self.cache.data.pop(("sciolti",), None)
            return 200, {"ok": True}
        if method == "POST" and rest == ["applica"]:
            voci = [v for v in (data.get("voci") or []) if isinstance(v, dict)]
            if not voci:
                raise ApiError(400, "nessuna proposta scelta")
            done, errors, shows, handled, failed = [], [], set(), [], []
            with self.db() as db:
                meta = None
                for v in voci:
                    if v.get("azione") == "aggiorna":
                        if v.get("show_id") in shows:
                            continue
                        shows.add(v.get("show_id"))
                        meta = meta or self.meta(db)
                    try:
                        done.append(sciolti.apply(db, self.settings, v, meta))
                        handled.append(str(v.get("file") or ""))
                    except (KeyError, TypeError, OSError, ValueError) as e:
                        errors.append(f"{Path(str(v.get('file') or '')).name}: {e}" if v.get("file") else str(e))
                        if v.get("file"):
                            failed.append(str(v["file"]))
                fresh = []
                if shows:                       # dati aggiornati: i motivi possono cambiare, si ricalcola
                    self.cache.data.pop(("sciolti",), None)
                else:
                    self._sciolti_drop(db, handled)
                    fresh = self._sciolti_again(db, failed)
            return 200, {"fatti": done, "errori": errors, "aggiornate": fresh}
        if method == "POST" and rest == ["agente"]:       # una serie, tutti i suoi file: decide l'agente, applichi tu
            from castarr import agente as agente_mod
            p = agente_mod.problema(self.settings)
            if p:
                raise ApiError(400, f"agente non pronto: {p}")
            files = {str(x).replace("\\", "/") for x in (data.get("file") or [])}
            with self.db() as db:
                voci = [v for v in self.cache.get(("sciolti",), lambda: sciolti.find(db, self.settings), seconds=900)
                        if v["file"] in files]
                if not voci:
                    raise ApiError(400, "nessun file da sistemare (forse già fatti: ricontrolla)")
                if len({(v["titolo"]["tipo"], v["titolo"]["id"]) for v in voci}) > 1:
                    raise ApiError(400, "un titolo alla volta")
                try:
                    req = sciolti.agent_request(db, voci)
                except ValueError as e:
                    raise ApiError(400, str(e)) from e

            def ask(job: Job) -> None:
                job.message = f"l'agente guarda {len(voci)} file di «{voci[0]['titolo']['titolo']}»..."
                res = agente_mod.sciolti(self.settings, req)
                with self.db() as db2:
                    plan = sciolti.agent_plan(db2, voci, res)
                job.dettagli = plan
                job.message = (f"{len(plan['passi'])} proposte" + (f", {sum(len(a['file']) for a in plan['altre_serie'])} di altre serie"
                               if plan["altre_serie"] else "") + (f", {len(plan['dubbi'])} dubbi" if plan["dubbi"] else ""))
            return 202, self.worker.submit("riconosci", f"agente: file non agganciati di «{voci[0]['titolo']['titolo']}»", ask).as_dict()
        if method == "POST" and rest == ["altra-serie"]:
            tid = int(data.get("trakt_id") or 0)
            folder = str(data.get("cartella") or "") or None
            files = [str(x) for x in (data.get("file") or [])]
            if not tid or not (folder or files):
                raise ApiError(400, "serve la serie e i file (o la cartella)")

            def go(job: Job) -> None:
                with self.db() as db:
                    r = sciolti.to_other_show(db, self.settings, self.meta(db), folder, files, tid,
                                              progress=lambda m: setattr(job, "message", m))
                    self._sciolti_drop(db, r["fatti"])
                job.dettagli = r
                job.message = (f"collegati {r['collegati']}, spostati {r['spostati']}"
                               + (f", lasciati {len(r['lasciati'])}" if r["lasciati"] else "")
                               + (f"; problemi: {'; '.join(r['errori'][:3])}" if r["errori"] else ""))
            return 202, self.worker.submit("sposta", "collego i file a un'altra serie", go).as_dict()
        raise ApiError(404, "percorso sconosciuto")

    # ------------------------------------------------ universi in dialogo con l'agente (issue #1)
    def universo_dialogo(self, db, method: str, rest: list, body: bytes):
        """GET dialogo -> conversazioni aperte; POST dialogo {id?, nome?, ordine?, testo} -> lavoro (l'agente
        risponde: domande o bozza); POST dialogo/<id>/salva -> universo; DELETE dialogo/<id>."""
        from datetime import datetime, timezone
        if method == "GET" and not rest:
            return 200, sorted(universi.drafts(db).values(), key=lambda x: x.get("aggiornato", ""), reverse=True)
        if method == "GET" and len(rest) == 1:
            d = universi.drafts(db).get(rest[0])
            if not d:
                raise ApiError(404, "conversazione non trovata")
            return 200, d
        if method == "DELETE" and len(rest) == 1:
            universi.drop_draft(db, rest[0])
            return 200, {"ok": True}
        if method == "POST" and len(rest) == 2 and rest[1] == "salva":
            d = universi.drafts(db).get(rest[0])
            if not d or not d.get("bozza") or not d["bozza"].get("elementi"):
                raise ApiError(400, "non c'è ancora una lista da salvare")

            def go_save(job, d=d):
                with self.db() as db2:
                    uni = universi.create(db2, self.meta(db2), d["bozza"],
                                          progress=lambda m: setattr(job, "message", "ritrovo i titoli: " + m))
                    universi.drop_draft(db2, d["id"])
                job.dettagli = {"id": uni["id"]}
                s = universi.summary(uni)
                job.message = f"{s['nome']}: {s['titoli']} titoli, {s['trovati']} ritrovati"
            return 202, self.worker.submit("universo", f"salva universo {d['nome']}", go_save).as_dict()
        if method != "POST" or rest:
            raise ApiError(404, "percorso sconosciuto")
        if not agente_mod.attivo(self.settings):
            raise ApiError(409, f"serve l'agente: {agente_mod.problema(self.settings)}")
        data = _json(body)
        testo = str(data.get("testo") or "").strip()[:3000]
        did = str(data.get("id") or "")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if did:
            d = universi.drafts(db).get(did)
            if not d:
                raise ApiError(404, "conversazione non trovata")
            if not testo:
                raise ApiError(400, "scrivi una risposta")
        else:
            nome = str(data.get("nome") or testo).strip()
            if not 1 < len(nome) <= 80:
                raise ApiError(400, "scrivi il nome dell'universo (es. Star Wars)")
            d = {"id": str(int(time.time() * 1000)), "nome": nome, "ordine": data.get("ordine") or None,
                 "messaggi": [], "bozza": None, "creato": now}
            testo = testo or f"Vorrei la lista di visione di «{nome}»."
        if d.get("in_corso"):
            raise ApiError(409, "l'agente sta ancora rispondendo")
        d["messaggi"] = [*d["messaggi"], {"ruolo": "utente", "testo": testo}]
        d["in_corso"], d["aggiornato"] = True, now
        universi.save_draft(db, d)

        def go(job, did=d["id"]):
            with self.db() as db2:
                cur = universi.drafts(db2)[did]
            try:
                res = agente_mod.universo_dialogo(self.settings, cur["nome"], cur.get("ordine"), cur["messaggi"], cur.get("bozza"))
            except Exception as e:  # noqa: BLE001
                with self.db() as db2:
                    cur = universi.drafts(db2).get(did) or cur
                    cur["in_corso"] = False
                    cur["errore"] = str(e)[:300]
                    universi.save_draft(db2, cur)
                raise
            with self.db() as db2:
                cur = universi.drafts(db2).get(did) or cur
                cur["messaggi"] = [*cur["messaggi"], {"ruolo": "agente", "testo": res.get("risposta") or ""}]
                if res.get("bozza"):
                    cur["bozza"] = res["bozza"]
                cur["in_corso"], cur["errore"] = False, None
                cur["aggiornato"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                universi.save_draft(db2, cur)
            job.dettagli = {"id": did}
            job.message = "l'agente ha risposto"
        return 202, {**self.worker.submit("universo", f"universo {d['nome']}: dialogo", go).as_dict(), "conversazione": d["id"]}

    # ------------------------------------------------ unione delle copie doppie (può durare ore)
    MERGE_QUEUE = "unioni_in_coda"     # [{percorso, verso, tieni, titolo}]: sopravvive ai riavvii

    def _merge_jobs(self) -> list[Job]:
        return [j for j in list(self.worker.jobs.values()) if getattr(j, "unione", False)]

    def _merging_paths(self) -> set[str]:
        out = set()
        for j in self._merge_jobs():
            if j.state in ("in_coda", "in_corso"):
                out |= set(getattr(j, "rimasti", []) or [])
        return out

    def unioni_in_corso(self) -> dict:
        """Le unioni in corso o appena finite: il pannello le ritrova anche dopo un ricaricamento."""
        jobs = []
        for j in self._merge_jobs()[-5:]:
            d = j.as_dict()
            d["dettagli"] = getattr(j, "dettagli", None)
            d["rimasti"] = list(getattr(j, "rimasti", []) or [])
            d["totale"] = len(getattr(j, "paths", []) or [])
            jobs.append(d)
        return {"lavori": jobs, "in_corso": sorted(self._merging_paths())}

    def submit_merge(self, paths: list[str], verso: str, tieni: str | None = None, titolo: dict | None = None) -> Job:
        with self.db() as db:
            q = [x for x in (db.get_json(self.MERGE_QUEUE) or []) if x.get("percorso") not in paths]
            q += [{"percorso": p, "verso": verso, "tieni": tieni, "titolo": titolo} for p in paths]
            db.set_json(self.MERGE_QUEUE, q)
            db.commit()

        def go(job: Job) -> None:
            tot: dict = {"spostati": 0, "cancellati": 0, "collegati": 0, "lasciati": 0, "cartelle_tolte": 0,
                         "errori": [], "fatti": []}
            job.dettagli = tot
            for i, path in enumerate(paths):
                label = path.rstrip("/").rsplit("/", 1)[-1]
                job.message = f"{i + 1}/{len(paths)} {label}"
                try:
                    with self.db() as db:
                        r = unmatched.merge(db, self.settings, path, verso,
                                            progress=lambda m, i=i, label=label: setattr(job, "message", f"{i + 1}/{len(paths)} {label}: {m}"),
                                            tieni=tieni, titolo=titolo)
                    for k in ("spostati", "cancellati", "collegati", "lasciati", "cartelle_tolte"):
                        tot[k] += r.get(k, 0)
                    tot["errori"] += [f"{label}: {e}" for e in r["errori"]]
                except (OSError, ValueError) as e:
                    tot["errori"].append(f"{label}: {e}")
                finally:
                    tot["fatti"].append(path)
                    job.rimasti = [p for p in job.rimasti if p != path]
                    with self.db() as db:   # fatto (o fallito): esce dalla coda salvata
                        db.set_json(self.MERGE_QUEUE, [x for x in (db.get_json(self.MERGE_QUEUE) or []) if x.get("percorso") != path])
                        db.commit()
            for k in list(self.cache.data):
                if k and k[0] in ("da_abbinare", "doppie", "sciolti"):
                    self.cache.data.pop(k, None)
            job.message = (f"spostati {tot['spostati']}, cancellati {tot['cancellati']}, collegati {tot['collegati']}"
                           + (f", lasciati {tot['lasciati']}" if tot["lasciati"] else "")
                           + f"; cartelle tolte {tot['cartelle_tolte']}" + (f"; errori {len(tot['errori'])}" if tot["errori"] else ""))
        label = "unisci " + (f"{len(paths)} copie doppie" if len(paths) > 1 else paths[0].rstrip("/").rsplit("/", 1)[-1])
        job = self.worker.submit("sposta", label, go)
        job.unione, job.paths, job.rimasti = True, list(paths), list(paths)
        return job

    def resume_merges(self) -> int:
        """All'avvio: le unioni rimaste a metà (riavvio, aggiornamento) ripartono da dove erano."""
        with self.db() as db:
            q = db.get_json(self.MERGE_QUEUE) or []
        groups: dict = {}
        for x in q:
            key = (x.get("verso") or "principale", x.get("tieni"), json.dumps(x.get("titolo"), sort_keys=True))
            groups.setdefault(key, []).append(x["percorso"])
        for (verso, tieni, titolo), paths in groups.items():
            self.submit_merge(paths, verso, tieni, json.loads(titolo))
        return len(q)

    def submit_shrink(self, paths: list[str], formato: str | None = None) -> Job:
        """Un lavoro di riduzione: ogni file finito esce dalla coda salvata nel database."""
        def go(job: Job) -> None:
            with self.db() as db:
                r = shrink.shrink_many(db, self.settings, paths,
                                       progress=lambda m: setattr(job, "message", m),
                                       after_each=lambda p: shrink.queue_remove(db, p), formato=formato)
            for k in list(self.cache.data):
                if k and k[0] == "file_grandi":
                    self.cache.data.pop(k, None)
            job.message = (f"ridotti {r['ridotti']} di {len(paths)}, liberati {r['byte_liberati'] / 1e9:.1f} GB"
                           + (f"; non convenienti {len(r['non_ridotti'])}" if r["non_ridotti"] else "")
                           + (f"; errori {len(r['errori'])}" if r["errori"] else ""))
            job.dettagli = {"errori": r["errori"] + r["non_ridotti"]}
        label = "riduci " + (f"{len(paths)} file" if len(paths) > 1 else paths[0].rsplit("/", 1)[-1]) + (f" ({formato})" if formato else "")
        job = self.worker.submit("riduci", label, go)
        job.paths = list(paths)
        return job

    # --------------------------------------------------------------- lettura
    def stato(self, q) -> dict:
        out = {"versione": __version__,
               "controlli": self.cache.get(("controlli",), lambda: controlli.folder_checks(self.settings), seconds=120),
               "metadati": metadata.capabilities(self.settings),
               "lavori": [j.as_dict() for j in list(self.worker.jobs.values())[-10:]]}
        from castarr import plugins
        from castarr.plugins import REG
        try:                                             # l'avviso in Home: aggiornamenti trovati dal ciclo
            out["plugin_aggiornabili"] = [{k: u.get(k) for k in ("id", "nome", "installato", "disponibile")}
                                          for u in plugins.pending_updates(self.settings)]
        except Exception:  # noqa: BLE001
            out["plugin_aggiornabili"] = []
        for pid, fn in REG.status:                       # quello che i plugin aggiungono allo stato
            try:
                out.update(fn(self) or {})
            except Exception:  # noqa: BLE001
                pass
        return out

    # ------------------------------------------------ plugin (plugins.py)
    def plugin_route(self, method: str, rest: list, body: bytes):
        from castarr import plugins
        try:
            if method == "GET" and not rest:
                return 200, self.cache.get(("plugin_catalogo",), lambda: plugins.catalog(self.settings), seconds=300)
            if method == "GET" and rest == ["aggiorna-elenco"]:
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, plugins.catalog(self.settings)
            if method == "GET" and rest == ["pannello"]:
                # la parte di pannello dei plugin caricati (si chiede dopo l'accesso: niente codice a chi non è entrato)
                out = []
                for pid, m in plugins.installed(self.settings).items():
                    st = plugins.REG.loaded.get(pid) or {}
                    if st.get("errore") or not st or not m.get("pannello"):
                        continue
                    f = (Path(m["cartella"]) / str(m["pannello"])).resolve()
                    if f.is_file() and str(f).startswith(str(Path(m["cartella"]).resolve())):
                        out.append({"id": pid, "js": f.read_text(encoding="utf-8")})
                return 200, out
            data = _json(body) if body else {}
            if method == "POST" and rest in (["installa"], ["aggiorna"]):
                pid, repo = str(data.get("id") or ""), str(data.get("repo") or "")

                def go(job):
                    if repo:
                        what, ref = plugins.parse_entry(repo)
                        r = plugins.install(self.settings, what, ref=ref)
                    else:
                        r = plugins.install_by_id(self.settings, pid)
                    note = plugins.hot_load(self.settings, r["id"])
                    self.cache.data.pop(("plugin_catalogo",), None)
                    extra = f" (anche {', '.join(r['dipendenze'])})" if r["dipendenze"] else ""
                    job.message = f"«{r['nome']}» {r.get('versione') or ''} installato{extra}" + (f": {note}" if note else "")
                    job.dettagli = {"id": r["id"], "riavvio": bool(note)}
                return 202, self.worker.submit("plugin", f"plugin: {pid or repo}", go).as_dict()
            if method == "POST" and rest == ["controlla"]:
                # gli aggiornamenti dai repository dei plugin installati, subito (il ciclo lo fa una volta al giorno)
                r = plugins.check_updates(self.settings)
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, {"aggiornabili": r["aggiornabili"], "errori": r["errori"], "quando": r["quando"]}
            if method == "POST" and rest == ["aggiorna-tutti"]:
                def go_all(job):
                    done = plugins.update_all(self.settings)
                    notes = [plugins.hot_load(self.settings, r["id"]) for r in done]
                    self.cache.data.pop(("plugin_catalogo",), None)
                    job.message = ("aggiornati: " + ", ".join(f"«{r['nome']}» {r.get('versione') or ''}".strip() for r in done)
                                   if done else "nessun aggiornamento da installare")
                    job.dettagli = {"riavvio": any(notes) or bool(done)}
                return 202, self.worker.submit("plugin", "plugin: aggiorna tutti", go_all).as_dict()
            if method == "POST" and rest == ["token"]:
                # issue #74: un token per proprietario (utente o organizzazione GitHub); proprietario vuoto = predefinito
                owner = str(data.get("proprietario") or "").strip().lower().lstrip("@")
                if owner and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}", owner):
                    raise ApiError(400, f"proprietario non valido: «{owner}»")
                tok = str(data.get("token") or "").strip() or None
                with self.db() as db:
                    if owner:
                        per = dict(self.settings.plugin_token_per or {})
                        per.pop(owner, None)
                        if tok:
                            per[owner] = tok
                        values = {"plugin_token_per": per or None}
                    else:
                        values = {"plugin_token": tok}
                    self.settings = settings_store.update(db, self.base_settings, self.settings, values)
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, {"ok": True, "con_token": sorted(k for k in plugins.tokens(self.settings) if k),
                             "predefinito": bool(plugins.token(self.settings))}
            if method == "POST" and rest == ["sorgente"]:
                # una sorgente (utente, organizzazione o utente/repository) con il suo token facoltativo, che vale
                # per tutti i repository privati di quel proprietario; {"togli": ...} la toglie, token compreso
                srcs = [str(x) for x in (self.settings.plugin_sorgenti or ())]
                per = dict(self.settings.plugin_token_per or {})
                if data.get("togli"):
                    gone = plugins._norm_source(data["togli"]).lower()
                    srcs = [x for x in srcs if x.lower() != gone]
                    owner = plugins.owner_of(gone)
                    if not any(plugins.owner_of(x) == owner for x in srcs):
                        per.pop(owner, None)          # se no la sorgente tornerebbe dal token
                else:
                    src = plugins._norm_source(data.get("sorgente") or "")
                    owner = plugins.owner_of(src)
                    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}", owner):
                        raise ApiError(400, f"proprietario non valido: «{owner}»")
                    if src.lower() not in {x.lower() for x in srcs}:
                        srcs.append(src)
                    tok = str(data.get("token") or "").strip()
                    if tok:
                        per[owner] = tok
                with self.db() as db:
                    self.settings = settings_store.update(db, self.base_settings, self.settings,
                                                          {"plugin_sorgenti": srcs, "plugin_token_per": per or None})
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, {"ok": True, "sorgenti": plugins.sources(self.settings),
                             "con_token": sorted(k for k in plugins.tokens(self.settings) if k)}
            if method == "POST" and rest == ["sempre"]:
                # issue #74: l'elenco di prima «da installare all'avvio» si può solo svuotare: i plugin installati
                # dalla pagina restano installati da soli
                keep = [x for x in (self.settings.plugin_installa or ()) if x != data.get("togli")] if data.get("togli") else []
                with self.db() as db:
                    self.settings = settings_store.update(db, self.base_settings, self.settings, {"plugin_installa": keep})
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, {"ok": True, "sempre_impostazioni": list(self.settings.plugin_installa or ())}
            if method == "DELETE" and len(rest) == 1:
                plugins.remove(self.settings, rest[0])
                self.cache.data.pop(("plugin_catalogo",), None)
                return 200, {"ok": True, "riavvio": True}
            if method == "POST" and rest == ["riavvia"]:
                # Pinakes esce: Docker lo fa ripartire (restart: unless-stopped) e i plugin cambiati si caricano
                threading.Timer(1.0, lambda: os._exit(3)).start()
                return 200, {"ok": True}
        except plugins.PluginError as e:
            raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def calendario(self, q) -> list[dict]:
        giorni, passati = int(q.get("giorni", 14)), int(q.get("passati", 1))
        today = date.today()
        with self.db() as db:
            entries = library.calendar(db, today - timedelta(days=passati),
                                       today + timedelta(days=giorni))
            out = []
            for c in entries:
                if c.kind == "episode":
                    row = db.conn.execute(
                        "SELECT s.id, s.poster, s.year FROM episodes e "
                        "JOIN shows s ON s.id = e.show_id WHERE e.id = ?", (c.id,)).fetchone()
                    owner_id, poster, year = row["id"], row["poster"], row["year"]
                else:
                    m = db.movie(c.id)
                    owner_id, poster, year = m["id"], m["poster"], m["year"]
                out.append({
                    "data": c.day.isoformat(),
                    "ora": c.when.strftime("%H:%M") if isinstance(c.when, datetime) else None,
                    "tipo": "film" if c.kind == "movie" else "serie",
                    "trakt_id": owner_id, "titolo": c.title, "anno": year,
                    "stagione": c.season, "episodio": c.number,
                    "titolo_episodio": c.episode_title, "su_disco": c.has_file,
                    "poster": poster})
            return out

    def calendario_fuori(self, method: str, rest: list, data: dict):
        """#81: link di abbonamento, file .ics, Google Calendar (account, sincronizza ora)."""
        from castarr import calendario, gmail
        with self.db() as db:
            try:
                if method == "GET" and rest == ["collegamento"]:
                    return 200, {"chiave": calendario.key(db), "indirizzo": notify.panel_url(self.settings),
                                 "google": calendario.status(db), "gmail": gmail.status(db, self.settings),
                                 "giorni": {"passati": calendario.PASSATI, "futuri": calendario.FUTURI}}
                if method == "POST" and rest == ["chiave"]:
                    return 200, {"chiave": calendario.key(db, new=True)}
                if method == "POST" and rest == ["collega-google"]:           # il consenso, con il permesso del calendario
                    return 200, gmail.start(db, self.settings, data.get("ritorno"), calendario=True)
                if method == "POST" and rest == ["google"]:
                    st = calendario.connect(db, data.get("account") or None)
                    db.commit()
                    if st["account"]:
                        self.submit_calendar_sync()
                    return 200, st
                if method == "POST" and rest == ["sincronizza"]:
                    return 202, self.submit_calendar_sync().as_dict()
            except (calendario.CalendarioError, gmail.GmailError) as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def submit_calendar_sync(self) -> Job:
        def go(job: Job) -> None:
            from castarr import calendario
            with self.db() as db:
                r = calendario.sync_google(db, self.settings) or {}
                db.commit()
            job.message = r.get("errore") or f"aggiunti {r.get('aggiunti', 0)}, cambiati {r.get('cambiati', 0)}, tolti {r.get('tolti', 0)}"
            if r.get("errore"):
                job.state = "errore"
        return self.worker.submit("calendario", "Google Calendar", go)

    # --------------------------------------------------------------- titoli (mini CRUD)
    def _titolo(self, method: str, rest: list, q, data: dict):
        tipo = data.get("tipo") or q.get("tipo")
        if tipo not in ("serie", "film"):
            raise ApiError(400, "tipo: serie | film")
        with self.db() as db:
            try:
                if method == "GET" and not rest:
                    return 200, self._scheda_titolo(db, tipo, int(q["id"]))
                if method == "GET" and rest == ["lingue"]:     # audio e sottotitoli dei file su disco
                    from castarr import lingue_titolo
                    return 200, lingue_titolo.of_title(db, tipo, int(q["id"]), self.settings.lingua_mia)
                if method == "POST" and rest == ["cartella"]:
                    titles.set_folder(db, tipo, int(data["id"]), data.get("cartella"))
                    return 200, titles.detail(db, tipo, int(data["id"]))
                if method == "POST" and rest == ["riabbina"]:
                    r = titles.rematch(db, self.meta(db), tipo, int(data["id"]), int(data["trakt_id"]),
                                       self.settings.lingua_mia)
                    from castarr import identita          # issue #66: il .nfo scritto da Pinakes passa al titolo nuovo
                    identita.after_match(db, self.settings, tipo, int(data["trakt_id"]))
                    self.cache.data.clear()
                    return 200, r
                if rest == ["elimina"]:
                    rid = int(data.get("id") or q["id"])
                    if method == "GET":
                        def wl():
                            try:
                                return self.meta(db).in_watchlist()
                            except Exception:  # noqa: BLE001  (senza Trakt: nessuna watchlist)
                                return None
                        w = self.cache.get(("watchlist_ids",), wl, seconds=300)
                        return 200, titles.deletion_preview(db, self.settings, tipo, rid, None if w is None else (tipo, rid) in w)
                    try:
                        trakt = self.meta(db).trakt          # None senza Trakt: niente watchlist da toccare
                    except Exception:  # noqa: BLE001
                        trakt = None
                    r = titles.delete(db, self.settings, trakt, tipo, rid, data.get("modo", ""))
                    self.cache.data.clear()
                    return 200, r
                if method == "POST" and rest == ["togli"]:
                    roots = [*self.settings.radici_serie(), *self.settings.radici_film()]
                    r = titles.remove(db, tipo, int(data["id"]), bool(data.get("elimina_file")), roots)
                    self.cache.data.clear()
                    return 200, r
                if rest == ["preferenze"]:
                    extra: dict = {}
                    if method == "POST":
                        title_prefs.set_prefs(db, tipo, int(data["id"]), data)
                        db.commit()
                        from castarr.plugins import REG
                        for fn in REG.hooks("titolo.preferenze"):    # i plugin che dipendono dalle preferenze
                            extra.update(fn(self, tipo, int(data["id"])) or {})
                    rid = int(data.get("id") or q["id"])
                    p = title_prefs.get(db, tipo, rid)
                    from castarr import qualita
                    return 200, {"preferenze": p, "effettive": title_prefs.effective(self.settings, p),
                                 "qualita": qualita.resolve(db, self.settings, tipo, rid), **extra}
                if method == "POST" and rest == ["aggiungi"]:
                    tid = int(data["trakt_id"])
                    if data.get("cerca"):
                        return 202, self.nuova_richiesta({"tipo": tipo, "trakt_id": tid, "titolo": data.get("titolo")})
                    trakt = self.meta(db)
                    if tipo == "film":
                        library.add_movie(db, trakt, trakt.movie(tid), self.settings.lingua_mia)
                        db.set_movie_monitored(tid, True)
                    else:
                        library.add_show(db, trakt, trakt.show(tid), self.settings.lingua_mia)
                        db.set_show_monitored(tid, True)
                    db.commit()
                    self.cache.data.clear()
                    return 200, titles.detail(db, tipo, tid)
            except KeyError as e:
                raise ApiError(404, f"titolo non trovato ({e})") from e
            except ValueError as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def _scheda_titolo(self, db, tipo: str, rid: int) -> dict:
        """Tutto quello che serve alla scheda unica di un film o di una serie."""
        d = titles.detail(db, tipo, rid)
        from castarr.plugins import REG
        for fn in REG.hooks("titolo.scheda"):           # quello che i plugin aggiungono alla scheda
            try:
                d.update(fn(self, db, tipo, rid) or {})
            except Exception:  # noqa: BLE001
                pass
        row = db.conn.execute(f"SELECT * FROM {'movies' if tipo == 'film' else 'shows'} WHERE id = ?", (rid,)).fetchone()
        cat, why = categories.of(self.settings, tipo, row)
        from castarr import regole
        d["regola"] = regole.summary(db, self.settings, tipo, rid, cat)
        d["categoria_info"] = {"nome": cat["nome"] if cat else None, "perche": why, "scelta": row["category"]}
        d["categorie"] = [c["nome"] for c in categories.all_categories(self.settings) if c["tipo"] == tipo]
        d["prossima"] = library.next_releases(db).get((tipo, rid))
        d["mio_voto"] = self._ratings().get((tipo, rid))
        p = title_prefs.get(db, tipo, rid)
        from castarr import qualita
        d["preferenze"] = {"proprie": p, "effettive": title_prefs.effective(self.settings, p),
                           "lingua_mia": self.settings.lingua_mia, "qualita": qualita.resolve(db, self.settings, tipo, rid),
                           "scelte": {"lingue_tieni": qualita.LINGUE_TIENI, "rimasterizza_quando": qualita.QUANDO,
                                      "priorita": qualita.PRIORITA}}
        d["spazio"] = self._sizes().get((tipo, rid))
        d["visto"] = row["watched_at"] if "watched_at" in row.keys() else None
        d["stato_serie"] = row["status"] if tipo == "serie" else None
        if tipo == "serie":
            ep = db.conn.execute("SELECT COUNT(*) AS tot, SUM(file_path IS NOT NULL OR id IN (SELECT episodio FROM episodio_film "
                                 "WHERE stato IN ('auto', 'confermato'))) AS su FROM episodes "
                                 "WHERE show_id = ? AND season > 0", (rid,)).fetchone()
            d["episodi"] = {"totali": ep["tot"], "su_disco": ep["su"] or 0}
        return d

    # --------------------------------------------------------------- notifiche
    @staticmethod
    def _link(movie_id, show_id) -> str | None:
        return f"scheda=film:{movie_id}" if movie_id else (f"scheda=serie:{show_id}" if show_id else None)

    def _reload_after_restore(self, db) -> None:
        """Dopo un ripristino o un import: le impostazioni del pannello vengono dal database nuovo."""
        from castarr import settings_store
        self.settings = settings_store.apply(self.base_settings, settings_store.overrides(db))
        self.cache.data.clear()

    ARRIVI_UNO_PER_UNO = 5

    def _notify_arrivals(self, db, arrivals: list[dict]) -> None:
        """Issue #59: «segui» è anche un promemoria: quando un file di un titolo seguito compare in cartella
        (copiato a mano, da un altro programma...) arriva l'avviso. Tanti insieme (una cartella nuova): un avviso solo."""
        if len(arrivals) > self.ARRIVI_UNO_PER_UNO:
            names = ", ".join(a["titolo"] for a in arrivals[:5])
            notify.send(self.settings, "importato", "Arrivati in cartella",
                        f"{len(arrivals)} file nuovi di titoli che segui: {names}…", link="libreria")
            return
        for a in arrivals:
            movie_id = a["id"] if a["tipo"] == "film" else None
            show_id, eids = a.get("show_id"), ([a["id"]] if a["tipo"] == "episodio" else [])
            info = {k: v for k, v in notify.details(db, self.settings, movie_id, show_id, eids).items() if k != "poster"}
            notify.send(self.settings, "importato", a["titolo"], f"{a['titolo']} è arrivato in cartella",
                        link=self._link(movie_id, show_id), **info)

    def _library_state(self, db: Database, kind: str, trakt_id: int) -> tuple[str | None, dict | None]:
        """Lo stato del titolo in libreria, e che cosa ne dice un plugin (es. un file in arrivo)."""
        from castarr.plugins import REG
        tipo = "film" if kind == "movies" else "serie"
        for fn in REG.hooks("titolo.stato"):           # un plugin che sa qualcosa di più: (stato, info) o None
            try:
                hit = fn(self, db, tipo, trakt_id)
            except Exception:  # noqa: BLE001
                hit = None
            if hit:
                return hit
        if kind == "movies":
            m = db.movie(trakt_id)
            if not m:
                return None, None
            if m["file_path"]:
                return "su_disco", None
            return ("in_libreria" if m["monitored"] else "non_monitorato"), None
        show = db.show(trakt_id)
        if not show:
            return None, None
        eps = [e for e in db.episodes(trakt_id) if e["season"] > 0]
        aired = [e for e in eps if e["first_aired"] and e["first_aired"] <= now_iso()]
        if aired and all(e["file_path"] for e in aired):
            return "su_disco", None
        return ("in_libreria" if show["monitored"] else "non_monitorato"), None

    def _trakt_list(self, which: str, q) -> list[dict]:
        tipo = q.get("tipo", "film")
        if tipo not in KINDS:
            raise ApiError(400, "tipo deve essere 'film' o 'serie'")
        kind, limit = KINDS[tipo], min(int(q.get("limite", 20)), 100)
        with self.db() as db:
            items = self.cache.get((which, kind, limit),
                                   lambda: self._catalog_or_empty(lambda: self.meta(db).lists(kind, which, limit)))
            return [self._item(db, kind, it) for it in items if it.get("id")]

    def _item(self, db, kind: str, it: dict) -> dict:
        uscita = it.get("released") or (it.get("first_aired") or "")[:10] or None
        return {"tipo": "film" if kind == "movies" else "serie", "trakt_id": it["id"],
                "slug": it.get("slug"), "tmdb": it.get("tmdb"), "imdb": it.get("imdb"),
                "tvdb": it.get("tvdb"),
                "titolo": it["title"], "anno": it.get("year"), "trama": it.get("overview"),
                "poster": it.get("poster"), "fanart": it.get("fanart"), "uscita": uscita,
                # uscito da qualche parte (anche solo al cinema): si può cercare
                "disponibile": _released(uscita, it.get("status")),
                "spettatori": it.get("watchers"), "liste": it.get("list_count"),
                "voto": it.get("rating"), "eta": it.get("certification"),
                "mio_voto": self._ratings().get(("film" if kind == "movies" else "serie", it["id"])),
                **dict(zip(("stato", "arrivo"), self._library_state(db, kind, it["id"])))}

    def scheda(self, q) -> dict:
        """Scheda di un titolo: trama e titolo in italiano, generi, durata, voto,
        date di uscita (cinema/digitale) e link Trakt."""
        tipo = q.get("tipo", "film")
        if tipo not in KINDS:
            raise ApiError(400, "tipo deve essere 'film' o 'serie'")
        kind, trakt_id = KINDS[tipo], int(q["trakt_id"])

        def summary(db):     # dalla fonte del titolo: Trakt, TMDB o TheTVDB; salvata nel database
            from castarr.media_cache import sheet
            lang = self.settings.lingua_mia
            return sheet(db, f"scheda:{kind}:{trakt_id}:{lang}", lambda: self.meta(db).summary(kind, trakt_id, lang))
        with self.db() as db:
            s = self.cache.get(("scheda", kind, trakt_id), lambda: summary(db))
            item = self._item(db, kind, s)
        dates = [r["date"] for r in s["releases"]] + ([item["uscita"]] if item["uscita"] else [])
        today = date.today().isoformat()
        return {**item,
                "titolo": s["local_title"] or s["title"], "titolo_originale": s["title"],
                "trama": s["local_overview"] or s.get("overview") or "",
                "trama_tradotta": bool(s["local_overview"]),
                "slogan": s.get("tagline"), "generi": s["genres"], "durata": s["runtime"],
                "voto": round(s["rating"], 1) if s.get("rating") else None,
                "voti": s.get("votes"), "trailer": s.get("trailer"),
                "episodi": s.get("aired_episodes"),
                "uscite": [{"tipo": r["type"], "data": r["date"][:10]} for r in s["releases"]],
                "disponibile": any(d[:10] <= today for d in dates),
                "fonte": s.get("fonte") or metadata.source_name(kind, trakt_id),
                "url_trakt": s.get("url") or metadata.url(kind, trakt_id, s.get("slug"))}

    def collegati(self, q) -> list[dict]:
        """Libri e fumetti che hai e che hanno lo stesso titolo di un film o di una serie."""
        tipo, tid = q.get("tipo"), int(q.get("trakt_id") or 0)
        if tipo not in KINDS:
            raise ApiError(400, "tipo: film | serie")
        with self.db() as db:
            row = db.movie(tid) if tipo == "film" else db.show(tid)
            titles = [row["title"], row["title_local"]] if row else [q.get("titolo")]
            return letture.related_readings(db, [t for t in titles if t])

    def dove(self, q) -> dict:
        """Dove si guarda in Italia (abbonamento, noleggio, acquisto, gratis): dati di JustWatch via TMDB."""
        tipo, tmdb = q.get("tipo"), q.get("tmdb")
        if tipo not in KINDS or not str(tmdb or "").isdigit():
            raise ApiError(400, "servono tipo (film|serie) e tmdb")
        region = (q.get("paese") or "IT").upper()[:2]
        with self.db() as db:
            meta = self.meta(db)
            if meta.tmdb is None:
                return {"non_disponibile": "serve la chiave TMDB (Impostazioni → TMDB)"}

            def fetch():
                d = meta.tmdb._get(f"/{'movie' if tipo == 'film' else 'tv'}/{int(tmdb)}/watch/providers")
                r = (d.get("results") or {}).get(region) or {}

                def offers(key):
                    return [{"nome": x.get("provider_name"), "logo": f"https://image.tmdb.org/t/p/w92{x['logo_path']}" if x.get("logo_path") else None}
                            for x in sorted(r.get(key) or [], key=lambda x: x.get("display_priority") or 99)]
                return {"paese": region, "link": r.get("link"), "abbonamento": offers("flatrate"), "gratis": offers("free") + offers("ads"),
                        "noleggio": offers("rent"), "acquisto": offers("buy")}
            out = self.cache.get(("dove", tipo, int(tmdb), region), fetch, seconds=86400)
            from castarr import piattaforme
            links = piattaforme.cached(db, int(tmdb), tipo)      # link diretti (Wikidata): aprono l'app
            for key in ("abbonamento", "gratis", "noleggio", "acquisto"):
                for x in out.get(key) or []:
                    x["url"] = piattaforme.for_provider(x.get("nome"), links)
            return out

    def liste(self, q) -> list[dict]:
        """Watchlist e liste personali Trakt, con lo stato in libreria di ogni titolo
        (con id=... solo quella lista)."""
        with self.db() as db:
            lists = self.cache.get(("user_lists",),
                                   lambda: self.meta(db).user_lists())
            if q.get("id"):
                lists = [x for x in lists if str(x["id"]) == str(q["id"])]
            return [{"nome": lst["nome"], "id": lst["id"],
                     "elementi": [self._item(db, kind, it)
                                  for kind, it in lst["elementi"] if it.get("id")]}
                    for lst in lists]

    # --------------------------------------------------------------- chat di aiuto
    def aiuto_chat(self, data: dict) -> dict:
        msgs = [{"ruolo": "utente" if m.get("ruolo") == "utente" else "assistente", "testo": str(m.get("testo") or "")[:4000]}
                for m in (data.get("messaggi") or [])[-20:] if isinstance(m, dict)]
        if not msgs or msgs[-1]["ruolo"] != "utente" or not msgs[-1]["testo"].strip():
            raise ApiError(400, "scrivi una domanda")
        if not agente_mod.attivo(self.settings):
            raise ApiError(409, f"la chat usa l'agente: {agente_mod.problema(self.settings)}")
        with self.db() as db:
            described = settings_store.describe(self.base_settings, self.settings, settings_store.overrides(db))
        stato = {k: v for k, v in self.impostazioni({}).items() if k not in ("chiave_api",)}
        try:
            stato["controlli"] = self.stato({}).get("controlli")
        except Exception:  # noqa: BLE001
            pass
        try:
            res = agente_mod.chat(self.settings, msgs, assistente.context(described, stato))
        except RuntimeError as e:
            raise ApiError(502, str(e)) from e
        return {"risposta": res.get("risposta") or "", "azioni": assistente.valid_actions(res.get("azioni"), described)}

    # --------------------------------------------------------------- universi (liste di visione)
    def universi_route(self, method: str, rest: list, body: bytes):
        with self.db() as db:
            if method == "GET" and not rest:
                return 200, {"universi": [universi.summary(u) for u in universi.all_(db)],
                             "agente": agente_mod.attivo(self.settings)}
            # si creano solo in dialogo (POST universi/dialogo): la strada «in una chiamata» non c'è più (issue #63)
            if rest and rest[0] == "dialogo":
                return self.universo_dialogo(db, method, rest[1:], body)
            if not rest or not rest[0].isdigit():
                raise ApiError(404, "percorso sconosciuto")
            u = universi.get(db, int(rest[0]))
            if not u:
                raise ApiError(404, "universo sconosciuto")
            if method == "DELETE" and len(rest) == 1:
                universi.delete(db, u["id"])
                return 200, {"ok": True}
            if method == "GET" and len(rest) == 1:
                items = []
                for i, e in enumerate(u["elementi"]):
                    kind = "movies" if e["tipo"] == "film" else "shows"
                    base = {"posizione": i + 1, "nota": e.get("nota"), "titolo_agente": e.get("titolo"),
                            "titolo_it": e.get("titolo_it"), "anno_agente": e.get("anno")}
                    if e.get("trovato") and e["trovato"].get("id"):
                        items.append({**self._item(db, kind, e["trovato"]), **base})
                    else:
                        items.append({**base, "tipo": e["tipo"], "trakt_id": None, "titolo": e.get("titolo_it") or e.get("titolo"),
                                      "anno": e.get("anno"), "stato": None, "non_trovato": True})
                return 200, {**universi.summary(u), "note": u.get("note"), "elementi": items}
            if method == "POST" and rest[1:] == ["voglio"]:
                n = 0
                for e in u["elementi"]:
                    it = e.get("trovato")
                    if not it or not it.get("id"):
                        continue
                    kind = "movies" if e["tipo"] == "film" else "shows"
                    if self._library_state(db, kind, it["id"])[0]:
                        continue
                    self.nuova_richiesta({"tipo": e["tipo"], "trakt_id": int(it["id"]), "titolo": it.get("title")})
                    n += 1
                return 200, {"richiesti": n}
        raise ApiError(404, "percorso sconosciuto")

    # --------------------------------------------------------------- fumetti e libri
    LETTURE_CAMPI = ("serie", "edizione", "numero", "titolo", "autore", "editore", "anno", "trama")
    COLLEZIONI = "letture:collezioni"     # liste di lettura fatte a mano (issue #3)

    def collezioni_route(self, method: str, rest: list, body: bytes):
        """GET -> tutte; POST {nome, descrizione?} -> nuova; GET <id> -> con gli elementi;
        POST <id> {nome?, descrizione?, elementi? (ordine completo), aggiungi?, togli?}; DELETE <id>."""
        import time as _t
        with self.db() as db:
            cols = db.get_json(self.COLLEZIONI) or []
            byid = {str(c["id"]): c for c in cols}

            def save():
                db.set_json(self.COLLEZIONI, cols)
                db.commit()

            def full(c):
                ids = [int(x) for x in c.get("elementi") or []]
                rows = {r["id"]: letture.row_dict(r) for r in db.conn.execute(
                    f"SELECT * FROM letture WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})", ids)} if ids else {}
                items = [rows[i] for i in ids if i in rows]
                for it in items:
                    it.pop("trama", None)
                return {**c, "elementi": items, "letti": sum(1 for x in items if x["letto"])}
            if method == "GET" and not rest:
                return 200, [{**c, "quanti": len(c.get("elementi") or []),
                              "copertina": (c.get("elementi") or [None])[0]} for c in cols]
            if method == "POST" and not rest:
                data = _json(body)
                nome = str(data.get("nome") or "").strip()[:120]
                if not nome:
                    raise ApiError(400, "dai un nome alla collezione")
                c = {"id": int(_t.time() * 1000), "nome": nome, "descrizione": str(data.get("descrizione") or "")[:2000],
                     "elementi": [int(x) for x in data.get("elementi") or []]}
                cols.append(c)
                save()
                return 200, full(c)
            c = byid.get(rest[0]) if rest else None
            if c is None:
                raise ApiError(404, "collezione non trovata")
            if method == "GET":
                return 200, full(c)
            if method == "DELETE":
                cols.remove(c)
                save()
                return 200, {"ok": True}
            if method == "POST":
                data = _json(body)
                if "nome" in data:
                    c["nome"] = str(data["nome"] or c["nome"]).strip()[:120]
                if "descrizione" in data:
                    c["descrizione"] = str(data["descrizione"] or "")[:2000]
                if "elementi" in data:
                    c["elementi"] = [int(x) for x in data["elementi"]]
                for x in data.get("aggiungi") or []:
                    if int(x) not in c["elementi"]:
                        c["elementi"].append(int(x))
                for x in data.get("togli") or []:
                    if int(x) in c["elementi"]:
                        c["elementi"].remove(int(x))
                save()
                return 200, full(c)
        raise ApiError(404, "percorso sconosciuto")

    _kindle_ready: dict = {}

    def kindle_job(self, row, invia: bool) -> dict:
        """Prepara il file per il Kindle (fumetti: conversione con KCC) e, se chiesto, lo manda per email."""
        from castarr import kindle
        if invia and not kindle.can_email(self.settings):
            raise ApiError(409, "per l'invio serve l'indirizzo del Kindle e un account Gmail o un server SMTP (Impostazioni → Kindle)")
        cache = Path(self.settings.database).resolve().parent / "cache" / "kindle"
        profilo = (self.settings.kindle or {}).get("profilo") or "KV"
        row = dict(row)

        def go(job: Job) -> None:
            try:
                step = lambda m: setattr(job, "message", m)  # noqa: E731
                parts = kindle.prepare_parts(row, cache, profilo, progress=step)
                if invia and any(p.stat().st_size > kindle.MAX_EMAIL for p in parts) and row["tipo"] == "fumetto":
                    step("troppo grande per l'email: lo divido in parti")
                    parts = kindle.prepare_parts(row, cache, profilo, progress=step, split_mb=45)
                path = parts[0]
                self._kindle_ready[row["id"]] = str(path)
                size = sum(p.stat().st_size for p in parts)
                if invia:
                    step("invio al Kindle" + (f" ({len(parts)} parti)" if len(parts) > 1 else ""))
                    with self.db() as db:
                        kindle.send_all(self.settings, parts, kindle.title_of(row), db=db)
                job.dettagli = {"file": path.name, "byte": size, "inviato": invia, "parti": len(parts)}
                job.message = ("inviato al Kindle: " if invia else "pronto: ") + path.name + (f" (+{len(parts) - 1} parti)" if len(parts) > 1 else "")
            except kindle.KindleError as e:
                raise RuntimeError(str(e)) from e
        label = ("invia a Kindle " if invia else "per Kindle ") + kindle.title_of(row)
        return self.worker.submit("letture", label, go).as_dict()

    def letture_route(self, method: str, rest: list, q, body: bytes):
        if method == "GET" and not rest:
            return 200, self.letture_elenco(q)
        if rest and rest[0] == "collezioni":
            return self.collezioni_route(method, rest[1:], body)
        if method == "POST" and rest == ["kindle", "prepara"]:
            # converte in anticipo (serie o collezione intera): poi «Invia a Kindle» è immediato
            from castarr import kindle
            ids = [int(x) for x in (_json(body).get("ids") or [])][:500]
            cache = Path(self.settings.database).resolve().parent / "cache" / "kindle"
            profilo = (self.settings.kindle or {}).get("profilo") or "KV"

            def go_prep(job, ids=ids):
                done, errors = 0, []
                for i, lid in enumerate(ids, 1):
                    with self.db() as db:
                        r = db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone()
                    if r is None:
                        continue
                    job.message = f"{i}/{len(ids)} {kindle.title_of(r)}"
                    try:
                        kindle.prepare_parts(dict(r), cache, profilo)
                        done += 1
                    except kindle.KindleError as e:
                        errors.append(f"{kindle.title_of(r)}: {e}")
                job.dettagli = {"pronti": done, "errori": errors}
                job.message = f"pronti per il Kindle: {done}" + (f", problemi {len(errors)}" if errors else "")
            return 202, self.worker.submit("letture", f"prepara {len(ids)} per Kindle", go_prep).as_dict()
        if rest and rest[0] == "filtri":                   # issue #16: parole da includere/escludere per serie
            from castarr import letture_filtri
            data = _json(body) if method == "POST" else {}
            cat = q.get("categoria") or data.get("categoria") or ""
            with self.db() as db:
                if method == "GET":
                    return 200, letture_filtri.filters(db, cat)
                try:
                    return 200, letture_filtri.set_filter(db, cat, str(data.get("serie") or ""), data.get("includi"), data.get("escludi"))
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
        if rest and rest[0] == "attesa":                   # issue #16: file nuovi da confermare
            from castarr import letture_filtri
            data = _json(body) if method == "POST" else {}
            cat = q.get("categoria") or data.get("categoria") or ""
            with self.db() as db:
                if method == "GET":
                    return 200, {"chiedi": letture_filtri.asks(db, cat), "voci": letture_filtri.pending(db, cat),
                                 "rifiutati": sorted(letture_filtri.rejected(db, cat))}
                if rest[1:] == ["chiedi"]:
                    return 200, {"chiedi": letture_filtri.set_asks(db, cat, bool(data.get("attivo")))}
                if rest[1:] == ["riproponi"]:
                    letture_filtri.unreject(db, cat, str(data.get("path") or ""))
                    return 200, {"ok": True}
                if rest[1:] == ["decidi"]:
                    paths = [str(x) for x in data.get("paths") or []]
                    if data.get("tutti"):
                        paths = [x["path"] for x in letture_filtri.pending(db, cat)]
                    return 200, letture_filtri.decide(db, cat, paths, bool(data.get("accetta")),
                                                      lambda item: letture.insert_waiting(db, cat, item))
            raise ApiError(404, "percorso sconosciuto")
        if rest == ["integrita"]:                          # issue #9: archivi rovinati
            from castarr import letture_integrita
            data = _json(body) if method == "POST" else {}
            cat = q.get("categoria") or data.get("categoria") or ""
            if method == "GET":
                with self.db() as db:
                    return 200, {"ultimo": letture_integrita.last(db, cat)}
            ids = [int(x) for x in data.get("ids") or []]

            def go_check(job, cat=cat, ids=ids):
                with self.db() as db:
                    r = letture_integrita.run(db, cat, ids or None, progress=lambda m: setattr(job, "message", m))
                job.dettagli = r
                job.message = f"controllati {r['controllati']}: " + (f"{len(r['guasti'])} rovinati" if r["guasti"] else "tutti sani")
            return 202, self.worker.submit("letture", f"controllo dei file di {cat}", go_check).as_dict()
        if rest and rest[0] == "banner":                   # issue #10: pagine-banner bloccate
            from castarr import letture_copertine as lc
            with self.db() as db:
                if method == "GET":
                    return 200, list(lc.banned(db).values())
                if method == "POST" and rest[1:] == ["togli"]:
                    return 200, lc.unban(db, str(_json(body).get("impronta") or ""))
            raise ApiError(404, "percorso sconosciuto")
        if method == "GET" and rest == ["sorpresa"]:        # issue #11: un albo o un libro non iniziato, a caso
            from castarr import letture_diario
            with self.db() as db:
                r = letture_diario.surprise(db, q.get("categoria") or None)
            if r is None:
                raise ApiError(404, "hai già iniziato o letto tutto")
            d = letture.row_dict(r)
            d.pop("trama", None)
            return 200, d
        if rest == ["continua"]:                           # «Continua a leggere» (Home e pagina del catalogo)
            from castarr import letture_continua
            with self.db() as db:
                if method == "GET":
                    # al massimo 40 tessere: con tanti albi aperti la Home scaricava (e disegnava) megabyte di elenco
                    return 200, letture_continua.items(db, q.get("categoria") or None)[:40]
                data = _json(body)
                try:
                    return 200, letture_continua.act(db, int(data.get("id") or 0), str(data.get("azione") or ""))
                except KeyError as e:
                    raise ApiError(404, "lettura sconosciuta") from e
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
        if method == "POST" and rest in (["scaffali", "agente"], ["scaffali", "applica"]):   # serie sparse negli scaffali
            from castarr import letture_scaffali as ls, scaffali
            data = _json(body)
            cat = str(data.get("categoria") or "")
            if rest[1] == "applica":
                with self.db() as db:
                    try:
                        return 200, ls.apply(db, cat, data.get("voci") or [])
                    except (ValueError, scaffali.ScaffaleError) as e:
                        raise ApiError(400, str(e)) from e
            if not agente_mod.attivo(self.settings):
                raise ApiError(409, "l'agente non è configurato")
            with self.db() as db:
                try:
                    req = ls.agent_request(db, cat, data.get("nota"))
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
            if not req["libreria"]:
                raise ApiError(400, "nessuna serie sparsa: sono già tutte negli scaffali")

            def go_shelves(job, cat=cat, req=req):
                answer = agente_mod.fumetti(self.settings, "riordina", req)
                with self.db() as db2:
                    found = ls.agent_proposals(db2, cat, answer)
                job.dettagli = {"proposte": found}
                job.message = (f"{len(found)} proposte" if len(found) != 1 else "1 proposta") if found else "nessuna proposta"
            return 202, self.worker.submit("riconosci", f"agente: serie di «{cat}» negli scaffali", go_shelves).as_dict()
        if method == "GET" and rest == ["vicini"]:          # pagina di un albo: precedente, successivo, primo da leggere
            from castarr import letture_continua
            with self.db() as db:
                try:
                    return 200, letture_continua.neighbours(db, int(q.get("id") or 0))
                except (KeyError, ValueError) as e:
                    raise ApiError(404, "lettura sconosciuta") from e
        if method == "GET" and rest == ["home"]:            # la Home: numeri, arrivati da poco e uscite di fumetti e libri
            return 200, self.letture_home()
        if method == "GET" and rest == ["statistiche"]:     # issue #12
            from castarr import letture_diario
            with self.db() as db:
                return 200, letture_diario.stats(db, q.get("categoria") or None)
        if rest and rest[0] == "desideri":                 # issue #13
            from castarr import letture_diario
            data = _json(body) if method == "POST" else {}
            cat = q.get("categoria") or data.get("categoria") or ""
            with self.db() as db:
                try:
                    if method == "GET":
                        return 200, letture_diario.wishlist(db, cat)
                    return 200, {"numeri": letture_diario.set_wish(db, cat, str(data.get("serie") or ""), list(data.get("numeri") or []),
                                                                     bool(data.get("togli")))}
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
        if rest and rest[0] == "uscite":                   # issue #13: totale delle uscite e stato della serie
            from castarr import letture_diario, letture_meta
            data = _json(body) if method == "POST" else {}
            cat, serie = data.get("categoria") or "", str(data.get("serie") or "")
            if method == "POST" and rest[1:] == ["comicvine"]:
                try:
                    return 200, letture_meta.comicvine_volumi(self.settings.comicvine_api_key or "", str(data.get("ricerca") or serie),
                                                              serie, pagina=int(data.get("pagina") or 1))
                except letture_meta.MetaError as e:
                    raise ApiError(400, str(e)) from e
            if method == "POST" and len(rest) == 1:
                with self.db() as db:
                    try:
                        info = letture_diario.set_series_info(db, cat, serie, data.get("totale"), data.get("stato"),
                                                              data["comicvine"] if "comicvine" in data else False)
                    except ValueError as e:
                        raise ApiError(400, str(e)) from e
                    if info.get("comicvine") and not info.get("controllato") and info.get("stato") != "conclusa":
                        letture_diario.check_comicvine(db, self.settings, only=(cat, serie))    # il prossimo numero, subito
                        info = letture_diario.series_info(db, cat).get(serie) or {}
                    return 200, info
            raise ApiError(404, "percorso sconosciuto")
        if rest == ["edizioni"]:                           # le edizioni di una serie: originale, numerazione, nome
            from castarr import letture_edizioni
            data = _json(body) if method == "POST" else {}
            cat, serie = q.get("categoria") or data.get("categoria") or "", q.get("serie") or data.get("serie") or ""
            with self.db() as db:
                if method == "GET":
                    return 200, letture_edizioni.of(db, cat, serie)
                try:
                    num, pos = data.get("numerazione"), data.get("posizione")
                    return 200, letture_edizioni.update(
                        db, cat, serie, str(data.get("nome") or ""), originale=bool(data.get("originale")) or None,
                        numerazione=None if num is None else str(num), posizione=None if pos is None else int(pos),
                        nuovo_nome=None if data.get("nuovo_nome") is None else str(data.get("nuovo_nome")))
                except KeyError as e:
                    raise ApiError(404, "edizione sconosciuta") from e
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
        if rest and rest[0] == "serie":                    # issue #6: rinominare, unire, spostare albi
            from castarr import letture_serie
            data = _json(body) if method == "POST" else {}
            cat = q.get("categoria") or data.get("categoria") or ""
            with self.db() as db:
                try:
                    if method == "GET" and len(rest) == 1:
                        return 200, {"serie": letture_serie.series(db, cat), "simili": letture_serie.simili(db, cat)}
                    if method == "POST" and rest[1:] == ["sposta"]:
                        return 200, letture_serie.move(db, cat, data.get("ids") or [], str(data.get("serie") or ""),
                                                       data.get("da_numero"), bool(data.get("applica")),
                                                       None if data.get("edizione") is None else str(data.get("edizione")))
                    if method == "POST" and rest[1:] == ["unisci"]:
                        return 200, letture_serie.merge(db, cat, [str(x) for x in data.get("da") or []], str(data.get("in") or "").strip(),
                                                        bool(data.get("applica")))
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
            raise ApiError(404, "percorso sconosciuto")
        if rest and rest[0] == "doppioni":
            from castarr import letture_doppioni
            with self.db() as db:
                if method == "GET":
                    # il confronto dei file si fa in sottofondo (i dischi dei libri possono essere lentissimi)
                    cat = q.get("categoria") or ""
                    need = letture_doppioni.missing(db, cat)
                    job = None
                    if need:
                        job = next((j for j in list(self.worker.jobs.values()) if j.kind == "letture" and j.label == f"doppioni {cat}"
                                    and j.state in ("in_coda", "in_corso")), None)
                        if job is None:
                            def go_fp(job, cat=cat, need=need):
                                with self.db() as d:
                                    n = letture_doppioni.fill(d, need, progress=lambda m: setattr(job, "message", m))
                                job.message = f"confrontati {n} file"
                            job = self.worker.submit("letture", f"doppioni {cat}", go_fp)
                    return 200, {"gruppi": letture_doppioni.groups(db, self.settings, cat, read=False),
                                 "da_confrontare": len(need), "lavoro": job.id if job else None}
                data = _json(body)
                scelte = data.get("scelte") or [{"tieni": data.get("tieni"), "togli": data.get("togli") or []}]
                out = {"tenute": 0, "nel_cestino": 0, "errori": []}
                for s in scelte:
                    try:
                        r = letture_doppioni.resolve(db, self.settings, int(s["tieni"]), [int(x) for x in s.get("togli") or []])
                    except (ValueError, KeyError, TypeError) as e:
                        out["errori"].append(str(e))
                        continue
                    out["tenute"] += 1
                    out["nel_cestino"] += r["nel_cestino"]
                    out["errori"] += r["errori"]
                return 200, out
        if rest and rest[0] == "cestino":
            from castarr import letture_cestino
            data = _json(body) if method == "POST" else {}
            with self.db() as db:
                try:
                    if method == "GET" and len(rest) == 1:
                        return 200, {"voci": sorted(letture_cestino.items(db), key=lambda x: x["quando"], reverse=True),
                                     "giorni": self.settings.letture_cestino_giorni}
                    if method == "POST" and len(rest) == 1:
                        return 200, letture_cestino.trash(db, self.settings, [int(x) for x in data.get("ids") or []])
                    if method == "POST" and rest[1:] == ["ripristina"]:
                        return 200, letture_cestino.restore(db, str(data.get("voce") or ""))
                    if method == "POST" and rest[1:] == ["elimina"]:      # per sempre: una voce o tutto il cestino
                        return 200, letture_cestino.delete(db, str(data["voce"]) if data.get("voce") else None)
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
            raise ApiError(404, "percorso sconosciuto")
        if rest == ["ordina"]:
            from castarr import letture_ordina
            data = _json(body) if method == "POST" else {}
            nome = (q.get("categoria") if method == "GET" else data.get("categoria")) or ""
            serie = (q.get("serie") if method == "GET" else data.get("serie")) or None
            with self.db() as db:
                try:
                    p = letture_ordina.plan(db, self.settings, nome, serie)
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
            if method == "GET":
                kinds = {"fumetti": "fumetto", "libri": "libro"}
                tipo = next((kinds[c["tipo"]] for c in self.settings.categorie if c["nome"] == nome and c["tipo"] in kinds), "fumetto")
                cat = next((c for c in self.settings.categorie if c["nome"] == nome), None)
                return 200, {**p, "modello": letture_ordina.template_of(self.settings, tipo, cat)}
            ok = {int(x) for x in data.get("ids") or []}       # solo quelli confermati nell'anteprima
            moves = [m for m in p["sposta"] if m["id"] in ok]
            if not moves:
                raise ApiError(400, "niente da spostare")

            def go(job, moves=moves, roots=p["cartelle"]):
                with self.db() as db:
                    r = letture_ordina.apply(db, moves, roots, progress=lambda m: setattr(job, "message", m))
                    from castarr import letture_identita
                    letture_identita.export(db, self.settings, nome)      # i dati seguono i file nelle cartelle nuove
                job.dettagli = r
                job.message = f"spostati {r['spostati']}" + (f", problemi {len(r['errori'])}" if r["errori"] else "")
            return 202, self.worker.submit("sposta", f"sistema i file di «{serie or nome}»", go).as_dict()
        if method == "POST" and rest == ["controllo", "rinomina"]:   # i file col nome sbagliato (i dati sono giusti)
            from castarr import letture_controllo
            data = _json(body)
            nome, serie = str(data.get("categoria") or ""), str(data.get("serie") or "")
            with self.db() as db:
                try:
                    p = letture_controllo.rinomina_file(db, self.settings, nome, serie, data.get("ids") or [], bool(data.get("applica")))
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
            if not data.get("applica"):
                return 200, p
            if not p["sposta"]:
                raise ApiError(400, "niente da rinominare")

            def go_ren(job, moves=p["sposta"], roots=p["cartelle"]):
                from castarr import letture_identita, letture_ordina
                with self.db() as db:
                    r = letture_ordina.apply(db, moves, roots, progress=lambda m: setattr(job, "message", m))
                    letture_identita.export(db, self.settings, nome)
                job.dettagli = r
                job.message = f"rinominati {r['spostati']}" + (f", problemi {len(r['errori'])}" if r["errori"] else "")
            return 202, self.worker.submit("sposta", f"rinomina i file di «{serie}»", go_ren).as_dict()
        if rest == ["controllo"]:                                # «Controlla la serie»: il controllo unico dell'agente
            from castarr import letture_controllo
            data = _json(body) if method == "POST" else {}
            nome = str((q.get("categoria") if method == "GET" else data.get("categoria")) or "")
            serie = str((q.get("serie") if method == "GET" else data.get("serie")) or "")
            label = f"controlla la serie {nome}/{serie}"
            running = next((j for j in list(self.worker.jobs.values()) if j.label == label and j.state in ("in_coda", "in_corso")), None)
            if method == "GET":
                with self.db() as db:
                    last = letture_controllo.ultimo(db, nome, serie) or {}
                return 200, {**last, "lavoro": running.id if running else None}
            if not agente_mod.attivo(self.settings):
                raise ApiError(409, "l'agente non è configurato")
            if running:
                return 202, running.as_dict()
            with self.db() as db:
                if "indicazione" in data or data.get("azzera_indicazioni"):   # parli con l'agente: la tua correzione vale da qui in poi
                    ind = letture_controllo.indicazioni(db, nome, serie, data.get("indicazione"), bool(data.get("azzera_indicazioni")))
                else:
                    ind = (letture_controllo.ultimo(db, nome, serie) or {}).get("indicazioni") or []
                try:
                    req = letture_controllo.richiesta(db, nome, serie)
                except ValueError as e:
                    raise ApiError(404, str(e)) from e
                if ind:
                    req["testo"] = letture_controllo.testo_indicazioni(ind)

            def go_check(job, req=req):
                job.message = "guardo le copertine"
                with self.db() as db:                            # le copertine contano più del nome del file
                    req["copertine"] = letture_controllo.copertine(db, self.settings, req)
                job.message = "l'agente controlla la serie"
                try:
                    res = agente_mod.fumetti(self.settings, "verifica", req)
                except Exception as e:  # noqa: BLE001
                    msg = str(e)
                    if "richiesta non valida" in msg:    # un servizio agente di prima non conosce «verifica»
                        msg = ("il servizio agente è di una versione precedente e non sa ancora fare «Controlla la serie»: "
                               "aggiornalo (l'immagine di Pinakes costruita con l'agente, o il container castarr-agent se è a parte)")
                    with self.db() as db:
                        letture_controllo.salva(db, nome, serie, None, msg)
                    raise RuntimeError(msg) from e
                out = letture_controllo.esito(req, res)
                with self.db() as db:
                    letture_controllo.salva(db, nome, serie, out)
                job.dettagli = out
                job.message = "controllo pronto"
            return 202, self.worker.submit("riconosci", label, go_check).as_dict()
        if method == "POST" and rest == ["agente"]:             # azioni dell'agente sui fumetti (issue #36)
            data = _json(body)
            azione, nome, serie = data.get("azione"), str(data.get("categoria") or ""), data.get("serie")
            if azione not in ("edizione", "completa", "ordine", "controlla"):
                raise ApiError(400, "azione sconosciuta")
            if not agente_mod.attivo(self.settings):
                raise ApiError(409, "l'agente non è configurato")
            with self.db() as db:
                if data.get("id"):
                    rows = db.conn.execute("SELECT * FROM letture WHERE id = ?", (int(data["id"]),)).fetchall()
                else:
                    rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ? AND COALESCE(serie, '') = ?",
                                           (nome, serie or "")).fetchall()
                from castarr import letture_diario
                info = letture_diario.series_info(db, rows[0]["categoria"]).get(rows[0]["serie"]) or {} if rows else {}
            if not rows:
                raise ApiError(404, "nessun albo")
            albi = [{"id": r["id"], "serie": r["serie"], "numero": r["numero"], "titolo": r["titolo"], "edizione": r["edizione"],
                     "anno": r["anno"], "editore": r["editore"], "autore": r["autore"], "pagine": r["pagine"],
                     "file": Path(r["path"]).name} for r in rows]
            dati = {"serie": rows[0]["serie"], "editore": rows[0]["editore"], "totale": info.get("totale"), "stato": info.get("stato"),
                    "albi": albi[:400]}

            def go_agent(job):
                job.dettagli = agente_mod.fumetti(self.settings, azione, dati)
                job.message = "proposta pronta"
            return 202, self.worker.submit("riconosci", f"agente fumetti: {azione} {rows[0]['serie'] or ''}", go_agent).as_dict()
        if method == "GET" and rest == ["per-te"]:              # «Per te → Letture consigliate»
            from castarr import letture_consigli, letture_meta
            with self.db() as db:
                sezioni = letture_consigli.for_you(db, self.settings)
                hc_err = None
                tok = self.settings.hardcover_token
                if tok:
                    try:
                        sezioni = self.cache.get(("hardcover_liste",), lambda: letture_consigli.hardcover_lists(db, tok), seconds=3600) + sezioni
                        for c in [c["nome"] for c in letture.categories(self.settings) if c["tipo"] == "libri"]:
                            hc = self.cache.get(("hardcover_consigli", c), lambda c=c: letture_consigli.from_hardcover(db, c, tok), seconds=86400)
                            if hc:
                                sezioni.append(hc)
                    except letture_meta.MetaError as e:
                        hc_err = str(e)
            return 200, {"sezioni": sezioni, "hardcover": bool(tok), "errore_hardcover": hc_err}
        if method == "GET" and rest == ["consigliati"]:
            from castarr import letture_consigli, letture_meta
            nome = q.get("categoria") or ""
            with self.db() as db:
                sezioni = letture_consigli.from_library(db, nome)
                hc_err = None
                if self.settings.hardcover_token:
                    try:
                        hc = self.cache.get(("hardcover_consigli", nome),
                                            lambda: letture_consigli.from_hardcover(db, nome, self.settings.hardcover_token),
                                            seconds=86400)
                        if hc:
                            sezioni.append(hc)
                    except letture_meta.MetaError as e:
                        hc_err = str(e)
            return 200, {"sezioni": sezioni, "hardcover": bool(self.settings.hardcover_token), "errore_hardcover": hc_err}
        if method == "GET" and rest == ["proposte"]:
            return 200, {"categorie": [c["nome"] for c in letture.categories(self.settings)],
                         "proposte": letture.folder_suggestions(self.settings)}
        if method == "POST" and rest == ["rileggi"]:
            data = _json(body) if body else {}

            def go(job):
                with self.db() as db:
                    r = letture.scan(db, self.settings, data.get("categoria") or None)
                job.message = (f"{r.trovati} file: {r.nuovi} nuovi, {r.aggiornati} aggiornati, {r.tolti} tolti"
                               + (f"; non raggiungibili: {', '.join(r.saltate)}" if r.saltate else ""))
            return 202, self.worker.submit("letture", "rilettura di fumetti e libri", go).as_dict()
        if not rest or not rest[0].isdigit():
            raise ApiError(404, "percorso sconosciuto")
        lid = int(rest[0])
        with self.db() as db:
            row = db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone()
            if not row:
                raise ApiError(404, "non c'è più: rileggi la cartella")
            if method == "GET" and rest[1:] == ["copertina"]:
                from castarr import letture_copertine
                img = letture_copertine.cover(db, self.settings, row)
                if not img:
                    raise ApiError(404, "copertina non disponibile")
                return 200, Raw(img, "image/jpeg", max_age=7 * 86400)
            if method == "POST" and rest[1:] == ["riconosci"]:
                if not agente_mod.attivo(self.settings):
                    raise ApiError(409, "l'agente non è configurato")
                from castarr import letture_controllo
                rdata = _json(body) if body else {}
                ck = letture_controllo.chiave_riconosci(row["id"])
                if "indicazione" in rdata or rdata.get("azzera_indicazioni"):     # parli con l'agente: la correzione resta per l'albo
                    ind = letture_controllo.indicazioni(db, "", "", rdata.get("indicazione"), bool(rdata.get("azzera_indicazioni")), chiave=ck)
                else:
                    ind = (db.get_json(ck) or {}).get("indicazioni") or []

                def go(job, row=row, ind=ind):
                    req = letture.agent_request(row, self.reader)
                    if ind:
                        req["indicazioni"] = letture_controllo.testo_indicazioni(ind)
                    if not req["pagine"] and not req.get("testo"):
                        raise RuntimeError("non riesco a leggere le prime pagine del file")
                    from castarr import scaffali
                    with self.db() as db2:                     # gli scaffali che già usi: l'agente parte da quelli
                        shelves = scaffali.elenco(db2)
                        mine = scaffali.ids_di(db2, "lettura", row["id"])
                        if (s := scaffali.serie_di_albo(db2, row["id"])):   # un fumetto: conta la sua serie
                            mine = scaffali.ids_di(db2, "serie_letture", s)
                    req["scaffali_esistenti"] = [e["nome"] for e in shelves]
                    with self.db() as db2:                     # le serie del catalogo: «Color Fest», «Speciale»... sono testate a sé
                        esistenti = [r["serie"] for r in db2.conn.execute(
                            "SELECT serie, COUNT(*) AS n FROM letture WHERE categoria = ? AND serie IS NOT NULL AND serie != '' "
                            "GROUP BY serie ORDER BY n DESC LIMIT 500", (row["categoria"],))]
                    req["serie_esistenti"] = esistenti
                    res = agente_mod.riconosci(self.settings, req)
                    res["serie"] = letture_controllo.serie_della_libreria(res, row["serie"], esistenti)
                    res["indicazioni"] = ind
                    known = {e["nome"].lower(): e for e in shelves}
                    names = res.pop("etichette", None) or []  # un agente di prima del #60 risponde ancora «etichette»
                    res["scaffali"] = [{"nome": known[n.lower()]["nome"] if n.lower() in known else n, "id": known[n.lower()]["id"] if n.lower() in known else None,
                                        "gia": bool(n.lower() in known and known[n.lower()]["id"] in mine)}
                                       for n in dict.fromkeys(res.get("scaffali") or names)]
                    job.dettagli = res
                    job.message = "proposta pronta"
                return 202, self.worker.submit("riconosci", f"riconosci {Path(row['path']).name}", go).as_dict()
            if method == "POST" and rest[1:] == ["metadati"]:
                from castarr import letture_meta
                row_d = dict(row)

                def go_meta(job, row_d=row_d):
                    try:
                        job.dettagli = letture_meta.lookup(self.settings, row_d)
                    except letture_meta.MetaError as e:
                        raise RuntimeError(str(e)) from e
                    job.message = "proposta pronta"
                return 202, self.worker.submit("riconosci", f"dati di {Path(row['path']).name}", go_meta).as_dict()
            if method == "POST" and rest[1:] == ["kindle"]:
                return 202, self.kindle_job(row, bool(_json(body).get("invia")) if body else False)
            if method == "GET" and rest[1:] == ["kindle"]:
                ready = self._kindle_ready.get(row["id"])
                if not ready or not Path(ready).is_file():
                    raise ApiError(404, "il file per il Kindle non è pronto: rifai «Per Kindle»")
                p = Path(ready)
                return 200, Raw(p.read_bytes(), "application/epub+zip" if p.suffix.lower() == ".epub" else "application/pdf",
                                max_age=0, filename=p.name)
            if method == "GET" and rest[1:] == ["lettore"]:
                if row["formato"] == "epub":
                    return 200, {"modo": "capitoli", "totale": len(self.reader.chapters(row)), "pagina": row["pagina_letta"] or 0}
                from castarr import letture_diario
                return 200, {"modo": "pagine", "totale": len(self.reader.pages(row)), "pagina": row["pagina_letta"] or 0,
                             "impaginazione": letture_diario.layout(db, lid)}
            if method == "GET" and rest[1:] == ["forme"]:              # pagine larghe per il lettore a due pagine
                if row["formato"] == "epub":
                    return 200, {"forme": []}
                return 200, {"forme": self.reader.shapes(row)}
            if method == "POST" and rest[1:] == ["impaginazione"]:
                from castarr import letture_diario
                data = _json(body)
                if data.get("ripristina"):
                    return 200, letture_diario.reset_layout(db, lid)
                try:
                    return 200, letture_diario.set_layout(db, lid, int(data.get("pagina") or 0), data.get("spezza"))
                except (ValueError, TypeError) as e:
                    raise ApiError(400, str(e)) from e
            if method == "GET" and len(rest) == 3 and rest[1] == "pagina" and rest[2].isdigit():
                got = self.reader.page(row, int(rest[2]))
                if not got:
                    raise ApiError(404, "pagina non disponibile")
                return 200, Raw(got[0], got[1], max_age=7 * 86400)
            if method == "GET" and len(rest) == 3 and rest[1] == "capitolo" and rest[2].isdigit():
                html = self.reader.chapter(row, int(rest[2]))
                if html is None:
                    raise ApiError(404, "capitolo non disponibile")
                return 200, {"html": html}
            if method == "GET" and len(rest) == 1:
                from castarr import kindle
                return 200, {**letture.row_dict(row), "agente": agente_mod.attivo(self.settings),
                             "kindle_email": kindle.can_email(self.settings), "kindle_kcc": kindle.available(),
                             "fonte_dati": ("ComicVine" if row["tipo"] == "fumetto" and self.settings.comicvine_api_key else
                                            "Hardcover" if row["tipo"] == "libro" and self.settings.hardcover_token else None),
                             "ordine": row["ordine"],
                             "provenienza": self._letture_origins(db, [row["path"]]).get(row["path"]),
                             "collegati": letture.related_titles(db, row)}
            if method == "POST" and rest[1:] in (["copertina"], ["banner"]):   # issue #10
                from castarr import letture_copertine as lc
                data = _json(body)
                try:
                    if rest[1] == "banner":
                        return 200, lc.ban_page(db, self.settings, row, int(data.get("pagina") or 0))
                    if data.get("url"):
                        return 200, lc.from_url(db, self.settings, lid, str(data["url"]))
                    if data.get("ripristina"):
                        return 200, lc.reset(db, self.settings, lid)
                    return 200, lc.set_page(db, self.settings, lid, int(data.get("pagina") or 0))
                except (ValueError, TypeError) as e:
                    raise ApiError(400, str(e)) from e
            if rest[1:] == ["segnalibri"]:                      # issue #11
                from castarr import letture_diario
                data = _json(body) if method == "POST" else {}
                if method == "GET":
                    return 200, letture_diario.bookmarks(db, lid)
                if data.get("togli"):
                    return 200, letture_diario.remove_bookmark(db, lid, int(data.get("pagina") or 0))
                return 200, letture_diario.add_bookmark(db, lid, int(data.get("pagina") or 0), str(data.get("nota") or ""))
            if method == "POST" and len(rest) == 1:
                data = _json(body)
                try:                                              # diario per le statistiche (issue #12)
                    from castarr import letture_diario
                    letture_diario.record(db, row, data)
                except (ValueError, TypeError):
                    pass
                sets, args = [], []
                meta = {k: data[k] for k in self.LETTURE_CAMPI if k in data}
                for k, v in meta.items():
                    if k == "anno":
                        v = int(v) if str(v or "").strip().isdigit() else None
                    elif v is not None:
                        v = str(v).strip() or None
                    sets.append(f"{k} = ?")
                    args.append(v)
                if "numero" in meta and "ordine" not in data:
                    sets.append("ordine = ?")
                    args.append(letture.sort_key(meta["numero"]))
                if "ordine" in data:                          # ordine di lettura scelto a mano
                    try:
                        o = float(str(data["ordine"]).replace(",", ".")) if str(data["ordine"] or "").strip() else None
                    except ValueError:
                        raise ApiError(400, "l'ordine di lettura è un numero (es. 3 o 3.5)") from None
                    sets.append("ordine = ?")
                    args.append(o)
                if meta:
                    sets.append("fonte = ?")
                    args.append(data.get("fonte") if data.get("fonte") in ("agente", "comicvine", "hardcover") else "manuale")
                if "letto" in data:
                    sets.append("letto = ?")
                    args.append(1 if data["letto"] else 0)
                if "pagina" in data:
                    sets.append("pagina_letta = ?")
                    args.append(max(0, int(data["pagina"] or 0)))
                if "voto" in data:
                    v = int(data["voto"] or 0)
                    sets.append("voto = ?")
                    args.append(v if 1 <= v <= 10 else None)
                if not sets:
                    raise ApiError(400, "niente da cambiare")
                db.conn.execute(f"UPDATE letture SET {', '.join(sets)} WHERE id = ?", (*args, lid))
                db.commit()
                if meta or "letto" in data or "voto" in data:      # file di identità della cartella (issue #15)
                    from castarr import letture_identita
                    letture_identita.export(db, self.settings, row["categoria"], {str(Path(row["path"]).parent)})
                return 200, letture.row_dict(db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone())
        raise ApiError(404, "percorso sconosciuto")

    # ------------------------------------------------------------------ player integrato (issue #20)

    def _caps(self, q) -> dict:
        return {k: q.get(k) == "1" for k in ("hevc", "hevc10", "vp9", "av1")}

    # ------------------------------------------------------------------ continua a guardare
    CONTINUA_GIORNI = 60          # una serie guardata negli ultimi 60 giorni propone il prossimo episodio
    CONTINUA_MAX = 24

    def continua(self, q) -> list[dict]:
        """«Continua a guardare» (issue #20): i film e gli episodi iniziati, poi il prossimo episodio delle serie
        che stai guardando; del tuo profilo (senza profilo: quello che si è guardato in Pinakes)."""
        from castarr import player, profili
        with self.db() as db:
            prof = profili.from_token(db, self.api_key, q.get("_profilo"))
            pos = db.get_json(player.KV) or {}
            pre = f"p{prof['id']}:" if prof else ""
            out, shows = [], set()
            started = []
            for k, v in pos.items():
                rest = k[len(pre):] if k.startswith(pre) else None
                if rest is None or (not pre and k.startswith("p")) or not (v or {}).get("pos"):
                    continue
                tipo, _, rid = rest.partition(":")
                if tipo in ("film", "episodio") and _id_ok(rid):
                    started.append((v.get("quando") or 0, tipo, int(rid), v))
            for when, tipo, rid, v in sorted(started, key=lambda x: x[0], reverse=True):
                it = self._continua_item(db, tipo, rid)
                if not it or not profili.allowed(prof, profili.certification(db, tipo, rid)):
                    continue
                dur = v.get("dur") or 0
                left = max(0, int((dur - v["pos"]) / 60)) if dur else None
                it.update({"progresso": round(v["pos"] / dur, 3) if dur else None, "posizione": v["pos"],
                           "quando": when, "sotto": " · ".join(x for x in (it.pop("_ep", None),
                                                                           f"mancano {left} min" if left else None) if x)})
                out.append(it)
                if it.get("serie_id"):
                    shows.add(it["serie_id"])
            # il prossimo episodio delle serie in visione
            from datetime import datetime, timedelta, timezone
            since = (datetime.now(timezone.utc) - timedelta(days=self.CONTINUA_GIORNI)).strftime("%Y-%m-%dT%H:%M:%S")
            if prof:
                seen = {r["rid"]: r["quando"] for r in db.conn.execute(
                    "SELECT rid, quando FROM visti_profilo WHERE profilo = ? AND tipo = 'episodio'", (prof["id"],))}
                recent = [(w, rid) for rid, w in seen.items() if (w or "") >= since]
            else:
                seen = None
                recent = [(r["watched_at"], r["id"]) for r in db.conn.execute(
                    "SELECT id, watched_at FROM episodes WHERE watched_at >= ?", (since,))]
            hidden = (db.get_json(self.CONTINUA_NASCOSTI) or {})
            last_by_show: dict[int, tuple] = {}
            for w, eid in sorted(recent, reverse=True):
                r = db.conn.execute("SELECT show_id, season, number FROM episodes WHERE id = ?", (eid,)).fetchone()
                if r and r["show_id"] not in last_by_show:
                    last_by_show[r["show_id"]] = (w, r["season"], r["number"])
            for sid, (w, season, number) in sorted(last_by_show.items(), key=lambda x: x[1][0], reverse=True):
                if sid in shows or not profili.allowed(prof, profili.certification(db, "serie", sid)):
                    continue
                if (hidden.get(f"{pre}serie:{sid}") or "") >= (w or ""):
                    continue                           # tolta dalla Home: torna se guardi qualcosa dopo
                for nx in db.conn.execute(
                        "SELECT id, watched_at FROM episodes WHERE show_id = ? AND file_path IS NOT NULL AND season > 0 "
                        "AND (season > ? OR (season = ? AND number > ?)) ORDER BY season, number LIMIT 20",
                        (sid, season, season, number)):
                    if (seen.get(nx["id"]) if seen is not None else nx["watched_at"]):
                        continue                       # già visto (es. guardato fuori ordine)
                    it = self._continua_item(db, "episodio", nx["id"])
                    if it:
                        it.update({"progresso": 0, "posizione": 0, "quando": w, "prossimo": True,
                                   "sotto": "prossimo: " + it.pop("_ep", "")})
                        out.append(it)
                    break
                shows.add(sid)
        return out[:self.CONTINUA_MAX]

    CONTINUA_NASCOSTI = "continua:nascosti"     # {"[pN:]serie:ID": iso}: le serie tolte dalla Home

    def continua_azione(self, data: dict, q) -> dict:
        """Le azioni rapide sulle card di «Continua a guardare»:
        - «visto»: il film o l'episodio è visto (la serie passa al prossimo);
        - «serie»: visti tutti gli episodi già usciti della serie (o su disco);
        - «togli»: fuori dalla Home senza segnare niente (la serie torna se ne guardi un altro episodio)."""
        from castarr import film_episodi, player, profili, trakt_visti
        from castarr.db import now_iso
        tipo, azione = str(data.get("tipo") or ""), str(data.get("azione") or "")
        try:
            rid = int(data.get("id"))
        except (TypeError, ValueError) as e:
            raise ApiError(400, "id mancante") from e
        if tipo not in ("film", "episodio") or azione not in ("visto", "serie", "togli"):
            raise ApiError(400, "azione sconosciuta")
        with self.db() as db:
            prof = profili.from_token(db, self.api_key, q.get("_profilo"))
            pre = f"p{prof['id']}:" if prof else ""
            show_id = None
            if tipo == "episodio":
                r = db.conn.execute("SELECT show_id FROM episodes WHERE id = ?", (rid,)).fetchone()
                if r is None:
                    raise ApiError(404, "episodio sconosciuto")
                show_id = r["show_id"]
            elif azione == "serie":
                raise ApiError(400, "un film non ha episodi")
            elif db.conn.execute("SELECT 1 FROM movies WHERE id = ?", (rid,)).fetchone() is None:
                raise ApiError(404, "film sconosciuto")
            # i punti in cui eri arrivato: via dalla Home quello che tocchi
            pos = db.get_json(player.KV) or {}
            drop = {f"{pre}{tipo}:{rid}"}
            if show_id is not None and azione in ("serie", "togli"):
                drop |= {f"{pre}episodio:{r['id']}" for r in db.conn.execute(
                    "SELECT id FROM episodes WHERE show_id = ?", (show_id,))}
            if any(k in pos for k in drop):
                db.set_json(player.KV, {k: v for k, v in pos.items() if k not in drop})
            if azione == "togli":
                if show_id is not None:
                    hidden = db.get_json(self.CONTINUA_NASCOSTI) or {}
                    hidden[f"{pre}serie:{show_id}"] = now_iso()
                    db.set_json(self.CONTINUA_NASCOSTI, hidden)
                db.commit()
                return {"ok": True, "segnati": 0}
            if tipo == "film":
                when = now_iso()
                if prof:
                    profili.mark(db, prof["id"], "film", rid, when)
                trakt_visti.enqueue(db, prof["id"] if prof else None, "film", rid, when)
                db.conn.execute("UPDATE movies SET watched_at = COALESCE(watched_at, ?), watched_by = COALESCE(watched_by, ?) "
                                "WHERE id = ?", (when, prof["nome"] if prof else "Pinakes", rid))
                film_episodi.mirror(db, "film", rid, when, prof["id"] if prof else None, prof["nome"] if prof else "Pinakes")
                db.commit()
                return {"ok": True, "segnati": 1}
            if azione == "visto":
                ids = [rid]
            else:
                today = now_iso()
                ids = [r["id"] for r in db.conn.execute(
                    "SELECT id FROM episodes WHERE show_id = ? AND season > 0 "
                    "AND (file_path IS NOT NULL OR (first_aired IS NOT NULL AND first_aired <= ?))", (show_id, today))]
            db.commit()
        res = self.segna_visti(show_id, {"episodi": ids, "visto": True}, q)
        return {"ok": True, "segnati": res["segnati"]}

    @staticmethod
    def _continua_item(db, tipo: str, rid: int) -> dict | None:
        if tipo == "film":
            r = db.conn.execute("SELECT id, title, title_local, year, poster, file_path FROM movies WHERE id = ?",
                                (rid,)).fetchone()
            if not r or not r["file_path"]:
                return None
            return {"tipo": "film", "id": rid, "titolo": r["title_local"] or r["title"], "anno": r["year"],
                    "poster": r["poster"]}
        r = db.conn.execute("SELECT e.id, e.show_id, e.season, e.number, e.title, e.file_path, s.title AS show, "
                            "s.title_local AS show_local, s.poster FROM episodes e JOIN shows s ON s.id = e.show_id "
                            "WHERE e.id = ?", (rid,)).fetchone()
        if not r or not r["file_path"]:
            return None
        return {"tipo": "episodio", "id": rid, "titolo": r["show_local"] or r["show"], "serie_id": r["show_id"],
                "poster": r["poster"],
                "_ep": f"{r['season']}x{r['number']:02d}" + (f" {r['title']}" if r["title"] else "")}

    # ------------------------------------------------------------------ pagina della serie
    def serie_film(self, show_id: int, method: str, q, data: dict) -> dict:
        """GET ?episodio=&q=: i film su disco da scegliere; POST {episodio, film, azione}: conferma, rifiuta,
        collega, scollega."""
        from castarr import film_episodi
        ep_id = int((q.get("episodio") if method == "GET" else data.get("episodio")) or 0)
        with self.db() as db:
            ep = db.conn.execute("SELECT id FROM episodes WHERE id = ? AND show_id = ?", (ep_id, show_id)).fetchone()
            if ep is None:
                raise ApiError(404, "episodio sconosciuto")
            if method == "GET":
                return {"film": film_episodi.candidates(db, ep_id, q.get("q") or "")}
            film = data.get("film")
            try:
                film_episodi.decide(db, ep_id, int(film) if film else None, str(data.get("azione") or ""))
                if data.get("azione") in ("conferma", "collega"):
                    film_episodi.sync_watched(db)
            except ValueError as e:
                raise ApiError(400, str(e)) from e
        return {"ok": True}

    def serie_episodi_visti(self, d: dict, q) -> dict:
        """Ogni episodio con «visto» (del profilo scelto, se c'è) e il punto in cui eri arrivato."""
        from castarr import player, profili
        with self.db() as db:
            prof = profili.from_token(db, self.api_key, q.get("_profilo"))
            mine = profili.watched(db, prof["id"], "episodio") if prof else None
            ids = [e["id"] for e in d["episodi"]]
            glob = {r["id"]: r["watched_at"] for r in db.conn.execute(
                f"SELECT id, watched_at FROM episodes WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
            pos = db.get_json(player.KV) or {}
        pre = f"p{prof['id']}:" if prof else ""
        for e in d["episodi"]:
            e["visto"] = (mine.get(e["id"]) if mine is not None else glob.get(e["id"]))
            p = pos.get(f"{pre}episodio:{e['id']}") or {}
            e["posizione"] = {"secondi": p["pos"], "durata": p.get("dur")} if p.get("pos") else None
        return d

    def stagione_dettagli(self, show_id: int, season: int) -> dict:
        """Trama, immagine, durata e voto degli episodi di una stagione (TMDB; senza, Trakt). Salvati 7 giorni."""
        from castarr.media_cache import sheet
        with self.db() as db:
            show = db.show(show_id)
            if show is None:
                raise ApiError(404, "serie sconosciuta")
            meta = self.meta(db)
            src, ext = metadata.id_source("show", show_id)
            tmdb_id = show["tmdb"] or (ext if src == "tmdb" else None)

            def fetch() -> dict:
                out: dict = {}
                if tmdb_id and meta.tmdb is not None:
                    d = meta.tmdb._get(f"/tv/{int(tmdb_id)}/season/{season}")
                    eps = d.get("episodes") or []
                    if any(not e.get("overview") for e in eps):        # trama mancante nella mia lingua: inglese
                        en = {e.get("episode_number"): e for e in meta.tmdb._get(f"/tv/{int(tmdb_id)}/season/{season}",
                                                                                 {"language": "en-US"}).get("episodes") or []}
                    else:
                        en = {}
                    for e in eps:
                        n = e.get("episode_number")
                        trama = e.get("overview") or (en.get(n) or {}).get("overview") or ""
                        out[str(n)] = {"trama": trama, "tradotta": bool(e.get("overview")),
                                       "immagine": f"https://image.tmdb.org/t/p/w400{e['still_path']}" if e.get("still_path") else None,
                                       "durata": e.get("runtime"), "voto": round(e["vote_average"], 1) if e.get("vote_average") else None,
                                       "titolo": e.get("name")}
                    return {"fonte": "TMDB", "episodi": out}
                if src == "trakt" and meta.trakt is not None:
                    for e in meta.trakt._get(f"/shows/{show_id}/seasons/{season}", {"extended": "full"}) or []:
                        out[str(e.get("number"))] = {"trama": e.get("overview") or "", "tradotta": False, "immagine": None,
                                                     "durata": e.get("runtime"), "voto": round(e["rating"], 1) if e.get("rating") else None,
                                                     "titolo": e.get("title")}
                    return {"fonte": "Trakt", "episodi": out}
                return {"fonte": None, "episodi": {}}
            try:
                return sheet(db, f"stagione:{show_id}:{season}:{self.settings.lingua_mia}", fetch, ttl=7 * 86400)
            except Exception as e:  # noqa: BLE001 - senza trame la pagina funziona lo stesso
                return {"fonte": None, "episodi": {}, "errore": str(e)[:200]}

    def segna_visti(self, show_id: int, data: dict, q) -> dict:
        """Segna episodi come visti (o da vedere): per il profilo scelto e per le regole dopo la visione."""
        from castarr import film_episodi, profili        # lo speciale che è un film: il visto vale per tutti e due
        from castarr.db import now_iso
        ids = [int(x) for x in data.get("episodi") or []]
        on = data.get("visto", True) is not False
        with self.db() as db:
            prof = profili.from_token(db, self.api_key, q.get("_profilo"))
            ok = [r["id"] for r in db.conn.execute(
                f"SELECT id FROM episodes WHERE show_id = ? AND id IN ({','.join('?' * len(ids))})", [show_id, *ids])] if ids else []
            when = now_iso()
            from castarr import trakt_visti
            for eid in ok:
                if on:
                    if prof:
                        profili.mark(db, prof["id"], "episodio", eid, when)
                    trakt_visti.enqueue(db, prof["id"] if prof else None, "episodio", eid, when)
                    db.conn.execute("UPDATE episodes SET watched_at = COALESCE(watched_at, ?), watched_by = COALESCE(watched_by, ?) "
                                    "WHERE id = ?", (when, prof["nome"] if prof else "Pinakes", eid))
                else:
                    if prof:
                        db.conn.execute("DELETE FROM visti_profilo WHERE profilo = ? AND tipo = 'episodio' AND rid = ?", (prof["id"], eid))
                    else:
                        db.conn.execute("UPDATE episodes SET watched_at = NULL, watched_by = NULL WHERE id = ?", (eid,))
                film_episodi.mirror(db, "episodio", eid, when, prof["id"] if prof else None,
                                    prof["nome"] if prof else "Pinakes", visto=on)
            db.commit()
        return {"segnati": len(ok), "visto": on}

    def utenti_route(self, method: str, rest: list, data: dict):
        """Utenti del pannello e permessi (chi può guardare, salvare i file, aggiungere, gestire gli utenti)."""
        from castarr import profili, utenti
        with self.db() as db:
            has_pw = auth.has_password(db)
            try:
                if method == "GET" and not rest:          # con bambino / età massima del profilo di ognuno (issue #56)
                    return 200, {"utenti": [{**u, **profili.kid_settings(profili.of_user(db, u["id"]))} for u in utenti.elenco(db)],
                                 "permessi": utenti.PERMESSI, "password_amministratore": has_pw, "eta": profili.ETA_SCELTE}
                kid = {k: data[k] for k in ("bambino", "eta_max", "senza_fascia") if k in data}
                if method == "POST" and not rest:
                    out = utenti.save(db, data, None, has_pw)
                    return 200, {**out, **(profili.set_kid(db, out, kid) if kid else {})}
                if len(rest) == 1 and rest[0].isdigit():
                    uid = int(rest[0])
                    if method == "POST":
                        out = utenti.save(db, data, uid, has_pw)
                        if data.get("password"):
                            auth.end_user_sessions(db, uid)
                        return 200, {**out, **(profili.set_kid(db, out, kid) if kid else {})}
                    if method == "DELETE":
                        out = utenti.delete(db, uid, has_pw)
                        auth.end_user_sessions(db, uid)
                        profili.forget_user(db, uid)
                        from castarr import trakt_visti
                        trakt_visti.unlink_user(db, uid)          # e il suo account Trakt
                        return 200, out
            except (utenti.UtentiError, profili.ProfiloError) as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def agenti_route(self, method: str, rest: list, data: dict):
        """Agenti e provider LLM (issue #31): elenco, prompt modificabili, credenziali per provider."""
        from castarr import agente, agenti
        if rest == ["servizio"] and method == "POST":           # issue #51: dal pannello, non dal file di configurazione
            cur = dict(getattr(self.settings, "agente", None) or {})
            campi = ("attivo",) if agente.interno() else ("attivo", "url", "chiave")    # #63: nel container li mette il sistema
            val = {**cur, **{k: data[k] for k in campi if k in data}}
            val["attivo"] = bool(val.get("attivo"))
            if val.get("chiave") == settings_store.MASK:          # non cambiata: resta quella di prima
                val["chiave"] = cur.get("chiave") or ""
            st, res = self._configurazione("POST", [], json.dumps({"valori": {"agente": val}}).encode())
            if st != 200:
                raise ApiError(st, res.get("errore") or "impostazioni non salvate")
            return 200, {**agente.prova_servizio(self.settings), "servizio": agente.attivo(self.settings)}
        if rest == ["servizio", "prova"] and method == "POST":
            return 200, agente.prova_servizio(self.settings)
        with self.db() as db:
            try:
                if method == "GET" and not rest:
                    a = agente.conf(self.settings)
                    interno = agente.interno()          # #63: nel container indirizzo e chiave non si vedono né si chiedono
                    return 200, {"agenti": agenti.agent_list(db), "provider": agenti.provider_list(db), "stati": agenti.STATI,
                                 "servizio": agente.attivo(self.settings), "problema": agente.problema(self.settings),
                                 "config": {"attivo": bool(a.get("attivo")), "interno": interno,
                                            "url": "" if interno else a.get("url") or "",
                                            "chiave": "" if interno else settings_store.MASK if a.get("chiave") else "",
                                            "locale": agente.LOCALE}}
                if rest[:1] == ["provider"] and len(rest) >= 2:
                    pid = rest[1]
                    if method == "POST" and len(rest) == 2:
                        return 200, agenti.save_provider(db, pid, data)
                    if method == "POST" and rest[2:] == ["prova"]:
                        if pid not in agenti.PROVIDER:
                            raise ApiError(404, "provider sconosciuto")
                        res = agente.prova_provider(self.settings, agenti.provider_for_request(db, pid, data.get("modello")))
                        agenti.set_check(db, pid, res)
                        return 200, next(x for x in agenti.provider_list(db) if x["id"] == pid)
                if len(rest) == 2 and rest[1] == "prompt" and method == "GET":
                    try:
                        d = agente.prompt_predefinito(self.settings, rest[0])
                    except RuntimeError as e:
                        d = {"testo": None, "variabili": [], "errore": str(e)}
                    return 200, {**d, "modificato": agenti.prompt_of(db, rest[0])}
                if len(rest) == 1 and method == "POST":
                    return 200, agenti.save_agent(db, rest[0], data)
            except agenti.AgentiError as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def qualita_scaffale(self, method: str, q, data: dict) -> dict:
        """La regola «Qualità e lingue» di un catalogo di serie o film (issue #28)."""
        from castarr import qualita
        nome = str(data.get("scaffale") or q.get("nome") or "")
        cat = next((c for c in self.settings.categorie if c["nome"] == nome and c["tipo"] in ("serie", "film")), None)
        if cat is None:
            raise ApiError(404, f"catalogo «{nome}» non trovato (o non è di serie o film)")
        with self.db() as db:
            if method == "POST":
                try:
                    qualita.shelf_set(db, nome, data)
                except ValueError as e:
                    raise ApiError(400, str(e)) from e
                self.cache.data.clear()
            own = qualita.shelf_get(db, nome)
        eff = qualita.layered(self.settings, own, None, nome)
        return {"scaffale": nome, "proprie": own, "effettive": eff["valori"], "origine": eff["origine"],
                "scelte": {"lingue_tieni": qualita.LINGUE_TIENI, "rimasterizza_quando": qualita.QUANDO, "priorita": qualita.PRIORITA}}

    def gmail_route(self, method: str, rest: list, body: bytes):
        """Gmail facoltativo (issue #27): file del client OAuth, account collegati, consenso di Google."""
        from castarr import gmail
        data = _json(body) if method != "GET" else {}
        with self.db() as db:
            try:
                if method == "GET" and not rest:
                    return 200, gmail.status(db, self.settings)
                if rest == ["client"] and method == "POST":
                    gmail.save_client(self.settings, str(data.get("json") or ""))
                    return 200, gmail.status(db, self.settings)
                if rest == ["client"] and method == "DELETE":
                    gmail.delete_client(self.settings)
                    return 200, gmail.status(db, self.settings)
                if rest == ["collega"] and method == "POST":
                    return 200, gmail.start(db, self.settings, data.get("ritorno"))
                if rest == ["codice"] and method == "POST":
                    return 200, gmail.finish(db, self.settings, data.get("code"), data.get("state"), data.get("url"))
                if rest == ["scollega"] and method == "POST":
                    return 200, gmail.disconnect(db, str(data.get("email") or ""))
            except gmail.GmailError as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    def scaffali_route(self, method: str, rest: list, q, body: bytes):
        """Scaffali trasversali (issue #60, rivisto): elenco, crea, rinomina, elimina, assegna ai titoli, proposte per riempirli."""
        from castarr import scaffali, scaffali_proposte as proposte
        data = _json(body) if method != "GET" else {}
        with self.db() as db:
            try:
                if method == "GET" and not rest:
                    out = {"scaffali": scaffali.elenco(db)}
                    if q.get("anteprime"):                          # la pagina Scaffali: le prime copertine di ognuno
                        prev = proposte.previews(db, self.settings)
                        out["scaffali"] = [{**x, "anteprima": prev.get(x["id"], [])} for x in out["scaffali"]]
                        out["agente"] = agente_mod.attivo(self.settings)
                    if q.get("tipo") and q.get("ref"):
                        out["scelti"] = scaffali.ids_di(db, q["tipo"], q["ref"])
                    return 200, out
                if method == "POST" and not rest:
                    return 200, scaffali.crea(db, data.get("nome"), data.get("descrizione"))
                if method == "POST" and rest == ["assegna"]:
                    sid = data.get("scaffale")
                    if not sid and data.get("nome"):          # nuovo al volo dalla scheda
                        sid = scaffali.crea(db, data["nome"])["id"]
                    return 200, scaffali.assegna(db, int(sid or 0), str(data.get("tipo")), data.get("ref"), data.get("on", True) is not False)
                if method == "GET" and rest == ["nome"]:            # scaffale nuovo da un titolo: il nome comune
                    title = str(q.get("titolo") or "")
                    return 200, {"nome": proposte.base_name(title)}
                if len(rest) == 2 and rest[0].isdigit() and rest[1] == "titoli":   # i titoli dello scaffale
                    sid = int(rest[0])
                    if method == "POST":
                        n = proposte.assign_many(db, sid, data.get("voci"), data.get("on", True) is not False)
                        return 200, {"cambiati": n, "titoli": proposte.members(db, self.settings, sid)}
                    return 200, {"titoli": proposte.members(db, self.settings, sid)}
                if len(rest) == 2 and rest[0].isdigit() and rest[1] == "proposte":
                    sid = int(rest[0])
                    if method == "GET" and q.get("q"):              # ricerca libera in libreria
                        return 200, {"proposte": proposte.search(db, self.settings, sid, q["q"])}
                    if method == "GET":                            # per nome e serie, subito
                        return 200, {"proposte": proposte.propose(db, self.settings, sid),
                                     "agente": agente_mod.attivo(self.settings)}
                    if not agente_mod.attivo(self.settings):       # all'agente, come lavoro
                        raise ApiError(409, "l'agente non è configurato")
                    req = proposte.agent_request(db, self.settings, sid, data.get("nota"))

                    def go(job, sid=sid, req=req):
                        answer = agente_mod.fumetti(self.settings, "scaffale", req)
                        with self.db() as db2:
                            found = proposte.agent_proposals(db2, self.settings, sid, answer)
                        job.dettagli = {"proposte": found}
                        job.message = (f"{len(found)} proposte" if len(found) > 1 else "1 proposta") if found else "nessun altro titolo trovato"
                    return 202, self.worker.submit("riconosci", f"agente: scaffale «{req['serie']}»", go).as_dict()
                if len(rest) == 1 and rest[0].isdigit():
                    if method == "GET":                            # la pagina dello scaffale: lui e tutto quello che c'è dentro
                        sid = int(rest[0])
                        tag = next((x for x in scaffali.elenco(db) if x["id"] == sid), None)
                        if tag is None:
                            raise scaffali.ScaffaleError("scaffale sconosciuto")
                        return 200, {**tag, "elementi": proposte.members(db, self.settings, sid),
                                     "agente": agente_mod.attivo(self.settings)}
                    if method == "POST":
                        return 200, scaffali.modifica(db, int(rest[0]), data)
                    if method == "DELETE":
                        return 200, scaffali.elimina(db, int(rest[0]))
            except scaffali.ScaffaleError as e:
                raise ApiError(400, str(e)) from e
        raise ApiError(404, "percorso sconosciuto")

    @staticmethod
    def _child_may(path: str) -> bool:
        """Le sole modifiche permesse a un profilo bambino: la posizione del player, e uscire."""
        parts = [p for p in path.split("/") if p][2:]
        return (parts[:1] == ["gioca"] and parts[-1:] == ["posizione"]) or parts == ["accesso", "esci"]

    def profili_route(self, method: str, rest: list, q, body: bytes):
        """Il profilo dell'utente con cui sei entrato (issue #56: non si sceglie più «chi guarda»)."""
        from castarr import profili
        if method == "GET" and not rest:
            with self.db() as db:
                me = profili.from_token(db, self.api_key, q.get("_profilo"))
                return 200, {"attuale": profili.public(me) if me else None}
        raise ApiError(404, "percorso sconosciuto")

    def gioca_route(self, method: str, rest: list, q, body: bytes):
        from castarr import player, profili
        tipo, rid = rest[0], int(rest[1])
        with self.db() as db:
            try:
                tg = player.target(db, tipo, rid)
            except player.PlayerError as e:
                raise ApiError(404, str(e)) from e
            prof = profili.from_token(db, self.api_key, q.get("_profilo"))
            if not profili.allowed(prof, profili.certification(db, tipo, rid)):
                raise ApiError(403, f"non adatto al profilo di {prof['nome']}")
            if tg.get("prossimo") and not profili.allowed(prof, profili.certification(db, "episodio", tg["prossimo"]["id"])):
                tg["prossimo"] = None
            if method == "POST" and rest[2:] == ["posizione"]:
                data = _json(body)
                return 200, player.save_position(db, tipo, rid, float(data.get("secondi") or 0), float(data.get("durata") or 0),
                                                 tg["path"], bool(data.get("fine")), profile=prof)
            if method == "GET" and rest[2:] == ["link"]:      # «Salva il file»: link firmato, senza leggere il file
                if not Path(tg["path"]).is_file():
                    raise ApiError(404, "il file non si raggiunge (disco spento o spostato?)")
                sig = player.signed(self.api_key, tipo, rid)
                return 200, {"url": f"/gioca/{tipo}/{rid}/file?exp={sig['exp']}&t={sig['t']}&salva=1",
                             "file": Path(tg["path"]).name, "byte": Path(tg["path"]).stat().st_size}
            if method != "GET" or rest[2:]:
                raise ApiError(404, "percorso sconosciuto")
            pos = player.position(db, tipo, rid, prof)
        path = Path(tg["path"])
        if not path.is_file():
            raise ApiError(404, "il file non si raggiunge (disco spento o spostato?)")
        try:
            d = player.describe(path, player.probe(path))
        except player.PlayerError as e:
            raise ApiError(400, str(e)) from e
        audio_n = next((a["n"] for a in d["audio"] if a["predefinita"]), 0) if d["audio"] else 0
        lang = (self.settings.lingua_mia or "").lower()
        mine = next((a["n"] for a in d["audio"] if lang and (a["lingua"] or "").lower() in (lang, lang[:2])), None)
        if mine is not None:
            audio_n = mine                                   # la mia lingua, se c'è
        sig = player.signed(self.api_key, tipo, rid)
        base = f"/gioca/{tipo}/{rid}"
        return 200, {**tg, "path": None, "file": path.name, "durata": d["durata"], "video": d["video"], "audio": d["audio"],
                     "sottotitoli": d["sottotitoli"], "esterni": d["esterni"], "capitoli": d["capitoli"], "sigla": d["sigla"],
                     "audio_scelto": audio_n, "modi": {str(a["n"]): player.mode(d, self._caps(q), a["n"]) for a in d["audio"]} or {"0": player.mode(d, self._caps(q), 0)},
                     # Chromecast: legge H.264 a 8 bit e audio AAC/MP3; il link deve essere raggiungibile dalla TV
                     "modi_cast": {str(a["n"]): player.mode(d, {}, a["n"]) for a in d["audio"]} or {"0": player.mode(d, {}, 0)},
                     "indirizzo": (self.settings.url_pannello or "").rstrip("/") or None,
                     "posizione": pos, "base": base, "firma": sig}

    def gioca_flusso(self, path: str, q: dict, headers: dict):
        from castarr import player
        parts = [p for p in path.split("/") if p]          # gioca, tipo, id, cosa[, n]
        if len(parts) < 4 or not _id_ok(parts[2]):
            return 404, {"errore": "percorso sconosciuto"}
        tipo, rid, what = parts[1], int(parts[2]), parts[3]
        if not player.check(self.api_key, tipo, rid, q.get("exp"), q.get("t")):
            return 403, {"errore": "link scaduto: riapri il player"}
        with self.db() as db:
            try:
                tg = player.target(db, tipo, rid)
            except player.PlayerError as e:
                return 404, {"errore": str(e)}
        f = Path(tg["path"])
        if not f.is_file():
            return 404, {"errore": "il file non si raggiunge"}
        if what == "file":                                   # riproduzione diretta, a pezzi (Range)
            size = f.stat().st_size
            rng = player.parse_range(headers.get("range"), size)
            a, b = rng or (0, size - 1)
            hdrs = {"Content-Type": player.MIME.get(f.suffix.lower(), "application/octet-stream"), "Accept-Ranges": "bytes",
                    "Content-Length": str(b - a + 1), "Cache-Control": "no-store"}
            if q.get("salva") == "1":                        # salvare il file invece di guardarlo
                from urllib.parse import quote
                ascii_name = f.name.encode("ascii", "replace").decode().replace('"', "'")
                hdrs["Content-Disposition"] = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(f.name)}"
            if rng:
                hdrs["Content-Range"] = f"bytes {a}-{b}/{size}"

            def send(w, a=a, b=b):
                with f.open("rb") as fh:
                    fh.seek(a)
                    left = b - a + 1
                    while left > 0:
                        chunk = fh.read(min(1 << 20, left))
                        if not chunk:
                            break
                        w.write(chunk)
                        left -= len(chunk)
            return (206 if rng else 200), Stream(hdrs, send)
        if what == "flusso":                                 # remux o conversione con ffmpeg, mandato man mano
            try:
                d = player.describe(f, player.probe(f))
            except player.PlayerError as e:
                return 400, {"errore": str(e)}
            how = q.get("modo") if q.get("modo") in ("remux", "converti") else "converti"
            cmd = player.command(f, d, how, self.settings, float(q.get("da") or 0), int(q.get("audio") or 0),
                                 int(q.get("altezza") or 1080), burn=q.get("sottotitolo"))   # PGS/VobSub: nel video

            def pump(w, cmd=cmd):
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    while True:
                        chunk = proc.stdout.read(1 << 16)
                        if not chunk:
                            break
                        w.write(chunk)
                finally:
                    proc.kill()
                    proc.wait()
            return 200, Stream({"Content-Type": "video/mp4", "Cache-Control": "no-store"}, pump)
        if what == "punto":                                  # da dove riparte davvero il remux
            return 200, {"da": player.keyframe_before(f, float(q.get("da") or 0))}
        if what in ("sottotitolo", "esterno") and len(parts) == 5 and parts[4].isdigit():
            try:
                if what == "esterno":
                    d = player.describe(f, {})
                    ext = next((x["file"] for x in d["esterni"] if x["n"] == int(parts[4])), None)
                    if not ext:
                        return 404, {"errore": "sottotitolo non trovato"}
                    data = player.subtitle_vtt(f, external=ext)
                else:
                    data = player.subtitle_vtt(f, n=int(parts[4]))
            except player.PlayerError as e:
                return 400, {"errore": str(e)}
            return 200, Raw(data, "text/vtt; charset=utf-8", max_age=3600)
        return 404, {"errore": "percorso sconosciuto"}

    def letture_elenco(self, q) -> dict:
        """Il catalogo di un catalogo fumetti/libri (senza trame: sono nella scheda)."""
        cats = {c["nome"]: c for c in letture.categories(self.settings)}
        nome = q.get("categoria")
        if nome not in cats:
            raise ApiError(404, "catalogo di fumetti o libri sconosciuto")
        comics = letture.KINDS[cats[nome]["tipo"]] == "fumetto"
        serie = q.get("serie") if comics else None     # la pagina di una serie chiede solo i suoi albi
        with self.db() as db:
            where, args = "categoria = ?", [nome]
            if serie == SENZA_SERIE:
                where += " AND (serie IS NULL OR serie = '')"
            elif serie:
                where, args = where + " AND serie = ?", args + [serie]
            rows = db.conn.execute(f"SELECT * FROM letture WHERE {where} ORDER BY serie COLLATE NOCASE, "
                                   "ordine, numero, titolo COLLATE NOCASE", args).fetchall()
            names = [r[0] for r in db.conn.execute(
                "SELECT DISTINCT serie FROM letture WHERE categoria = ? AND serie IS NOT NULL AND serie != ''",
                (nome,))] if serie else None
            from castarr import letture_doppioni
            items = []
            for r in rows:
                d = letture.row_dict(r)
                d.pop("trama", None)
                d["opera"] = letture_doppioni.opera(r)          # copie della stessa opera: una tessera sola
                items.append(d)
        from castarr import letture_diario
        by_series: dict = {}
        by_edition: dict = {}                         # serie con più edizioni: mancanti per edizione (issue #7)
        for it in items:
            if it["serie"]:
                by_series.setdefault(it["serie"], []).append(it["numero"])
                by_edition.setdefault(it["serie"], {}).setdefault(it.get("edizione") or "", []).append(it["numero"])
        with self.db() as db:
            info = letture_diario.grow_totals(db, nome, by_series)      # issue #47: il totale cresce con i numeri che arrivano
            from castarr import scaffali
            arriving: dict = {}
            from castarr.plugins import REG
            for fn in REG.hooks("letture.in_arrivo"):       # numeri in arrivo da un plugin: {serie: [numeri]}
                for k, v in (fn(db, nome) or {}).items():
                    arriving.setdefault(k, []).extend(v)
            tag_items, tag_series = scaffali.di(db, "lettura"), scaffali.di(db, "serie_letture")
            fresh = self._letture_nuove(db, nome, items, rows)
            wish = letture_diario.wishlist(db, nome, {s: {letture_diario._num(n) for n in nums} for s, nums in by_series.items()})
        for it in items:                              # scaffali dell'albo più quelli della sua serie (issue #60)
            mine = set(tag_items.get(str(it["id"]), []))
            if it["serie"]:
                mine |= set(tag_series.get(f"{nome}/{it['serie']}", []))
            it["scaffali"] = sorted(mine, key=str.lower)
        with self.db() as db:                         # le edizioni come righe: originale e numerazione
            from castarr import letture_edizioni
            editions = letture_edizioni.all_of(db, nome)
        for s, eds in list(by_edition.items()):       # le intercambiabili contano insieme all'originale
            grp = [e for e in letture_edizioni.interchangeable(editions.get(s, [])) if e in eds]
            if len(grp) > 1:
                by_edition[s] = {grp[0]: [n for e in grp for n in eds[e]], **{e: v for e, v in eds.items() if e not in grp}}
        missing, missing_ed = {}, {}
        for s, eds in by_edition.items():
            if len(eds) == 1:
                m = letture_diario.missing(by_series[s], (info.get(s) or {}).get("totale"))
                if m:
                    missing[s] = m
                continue
            per = {e: m for e, nums in eds.items() if (m := letture_diario.missing(nums))}
            if per:
                missing_ed[s] = per
                missing[s] = sorted({x for m in per.values() for x in m})
        nexts = {s: n for s, eds in by_edition.items() if len(eds) == 1 and (n := letture_diario.next_issue(by_series[s], info.get(s)))}
        return {"categoria": nome, "tipo": letture.KINDS[cats[nome]["tipo"]], "cartella": cats[nome]["cartella"],
                "elementi": items, "mancanti": missing, "mancanti_edizioni": missing_ed, "uscite": info, "edizioni": editions,
                "desideri": {w["serie"]: w["numeri"] for w in wish}, "nuove_uscite": fresh,
                "prossimi": nexts, "in_arrivo": arriving,
                "scaffali_serie": {k.split("/", 1)[1]: v for k, v in tag_series.items() if k.startswith(nome + "/")},
                **({"serie": serie, "nomi_serie": names} if serie else {})}

    NUOVE_GIORNI = 90
    HOME_NUOVI = 24                                   # quanti arrivati da poco mostra la Home
    HOME_SETTIMANA = 7

    def letture_home(self) -> dict:
        """Fumetti e libri nella Home, solo dal catalogo (Pinakes resta senza download): per ogni catalogo quanti
        sono, quante serie, letti e in lettura; gli ultimi arrivati di tutti i cataloghi (con «da dove», se lo dice un
        plugin); i fumetti delle serie in corso con il prossimo numero annunciato (uscito o in uscita, da ComicVine)."""
        from castarr import letture_diario
        cats = letture.categories(self.settings)
        out: dict = {"cataloghi": [], "nuovi": [], "uscite": []}
        if not cats:
            return out
        today = datetime.now(timezone.utc).date().isoformat()
        week = datetime.now(timezone.utc) - timedelta(days=self.HOME_SETTIMANA)
        fresh_all: list = []
        from castarr import letture_diario
        with self.db() as db:
            for c in cats:
                nome, tipo = c["nome"], letture.KINDS[c["tipo"]]
                rows = db.conn.execute("SELECT * FROM letture WHERE categoria = ?", (nome,)).fetchall()
                items = [letture.row_dict(r) for r in rows]
                for it in items:
                    it.pop("trama", None)
                fresh = self._letture_nuove(db, nome, items, rows)
                by_id = {it["id"]: it for it in items}
                for i in fresh:
                    fresh_all.append(by_id[i])
                series: dict = {}
                for it in items:
                    if it["serie"]:
                        series.setdefault(it["serie"], []).append(it["numero"])
                out["cataloghi"].append({
                    "nome": nome, "tipo": tipo, "totale": len(items), "serie": len(series),
                    "letti": sum(1 for it in items if it["letto"]),
                    "in_lettura": sum(1 for r in rows if letture_diario.started(r)),
                    "nuovi_settimana": sum(1 for i in fresh if (_parse_iso(by_id[i]["aggiunto"]) or week) > week)})
                if tipo != "fumetto":
                    continue
                info = letture_diario.series_info(db, nome)
                for serie, nums in series.items():
                    nx = letture_diario.next_issue(nums, info.get(serie))
                    if not nx or not nx.get("data"):          # solo i numeri annunciati, con la data
                        continue
                    out["uscite"].append({"categoria": nome, "serie": serie, "numero": nx["numero"], "data": nx["data"],
                                          "uscito": str(nx["data"])[:10] <= today,
                                          "copertina_id": max((it for it in items if it["serie"] == serie),
                                                              key=lambda x: x["aggiunto"] or "")["id"]})
        fresh_all.sort(key=lambda it: it.get("aggiunto") or "", reverse=True)
        out["nuovi"] = fresh_all[:self.HOME_NUOVI]
        out["nuovi_totale"] = len(fresh_all)
        out["uscite"].sort(key=lambda x: str(x["data"]))
        return out

    @staticmethod
    def _letture_origins(db, paths: list[str]) -> dict:
        """Da dove è arrivato un albo o un libro, se lo sa un plugin: {percorso: {fonte, ...}}."""
        from castarr.plugins import REG
        out: dict = {}
        for fn in REG.hooks("letture.provenienza"):
            try:
                out.update(fn(db, paths) or {})
            except Exception:  # noqa: BLE001
                pass
        return out

    def _letture_nuove(self, db, nome: str, items: list[dict], rows) -> list[int]:
        """Issue #45: per ogni albo la data dell'ultima lettura e da dove è arrivato; ritorna gli id delle nuove
        uscite (arrivati negli ultimi NUOVE_GIORNI giorni, dal più nuovo). La prima lettura della cartella non conta:
        quello che c'era già non è «nuovo», a meno che non sia arrivato da un plugin."""
        last = {r[0]: r[1] for r in db.conn.execute(
            "SELECT e.lettura, MAX(e.quando) FROM letture_eventi e JOIN letture l ON l.id = e.lettura "
            "WHERE l.categoria = ? GROUP BY e.lettura", (nome,))}
        origins = self._letture_origins(db, [r["path"] for r in rows])
        path = {r["id"]: r["path"] for r in rows}
        first = min((it["aggiunto"] for it in items if it.get("aggiunto")), default=None)
        first_dt = _parse_iso(first)
        cut = datetime.now(timezone.utc) - timedelta(days=self.NUOVE_GIORNI)
        fresh = []
        for it in items:
            it["letto_il"] = last.get(it["id"])
            p = path.get(it["id"])
            o = origins.get(p)
            it["arrivo"] = (o.get("fonte_nome") or o.get("fonte")) if o else None
            when = _parse_iso(it.get("aggiunto"))
            if when is None or when < cut:
                continue
            if it["arrivo"] or (first_dt and when > first_dt + timedelta(hours=1)):
                fresh.append((it["aggiunto"], it["id"]))
        return [i for _, i in sorted(fresh, reverse=True)]

    def _trakt_lists(self, db) -> list[dict]:
        """Le liste di Trakt (watchlist + personali): quelle che Pinakes può modificare."""
        meta = self.meta(db)
        meta.require("watchlist")
        return [x for x in self.cache.get(("user_lists",), lambda: meta.user_lists())
                if x["id"] == "watchlist" or isinstance(x["id"], int)]

    def liste_titolo(self, q) -> list[dict]:
        """In quali liste Trakt c'è il titolo: [{id, nome, dentro}]."""
        tipo, tid = q.get("tipo"), int(q.get("trakt_id") or 0)
        if tipo not in KINDS or tid <= 0:
            raise ApiError(400, "servono tipo (film|serie) e trakt_id di Trakt")
        kind = KINDS[tipo]
        with self.db() as db:
            return [{"id": x["id"], "nome": x["nome"],
                     "dentro": any(k == kind and it.get("id") == tid for k, it in x["elementi"])}
                    for x in self._trakt_lists(db)]

    def liste_elemento(self, data: dict) -> dict:
        """Aggiunge o toglie un titolo da una lista Trakt: {lista, tipo, trakt_id, dentro: true|false}."""
        tipo, tid = data.get("tipo"), int(data.get("trakt_id") or 0)
        if tipo not in KINDS or tid <= 0 or data.get("lista") in (None, ""):
            raise ApiError(400, "servono lista, tipo (film|serie) e trakt_id")
        lista = data["lista"] if str(data["lista"]) == "watchlist" else int(data["lista"])
        with self.db() as db:          # una lista appena creata può non essere ancora nell'elenco: decide Trakt
            self.meta(db).require("watchlist")
            self.meta(db).trakt.list_change(lista, KINDS[tipo], tid, bool(data.get("dentro")))
        self.cache.data.pop(("user_lists",), None)
        return {"lista": lista, "dentro": bool(data.get("dentro"))}

    def liste_nuova(self, data: dict) -> dict:
        nome = (data.get("nome") or "").strip()
        if not nome or len(nome) > 100:
            raise ApiError(400, "scrivi il nome della lista (max 100 caratteri)")
        with self.db() as db:
            self.meta(db).require("watchlist")
            out = self.meta(db).trakt.create_list(nome)
        self.cache.data.pop(("user_lists",), None)
        return out

    def menu(self, q) -> dict:
        """Le voci variabili del menu: liste Trakt, scaffali della libreria, e quello che aggiungono i plugin."""
        out: dict = {"liste": [], "categorie": []}
        with self.db() as db:
            from castarr import plugins
            for pid, fn in plugins.REG.menu:                 # quello che i plugin aggiungono (es. una fonte collegata)
                try:
                    out.update(fn(self, db) or {})
                except Exception:  # noqa: BLE001
                    pass
            # issue #43: il vecchio modo (una cartella scelta a mano per catalogo) non c'è più: si passa alla principale
            out["da_migrare"] = not self.settings.cartella_principale and bool(self.settings.categorie)
            try:
                on = metadata.configured(self.settings)
                if on["trakt"] or (on["tmdb"] and db.get_json("tmdb_sessione")):
                    lists = self.cache.get(("user_lists",), lambda: self.meta(db).user_lists())
                    out["liste"] = [{"id": x["id"], "nome": x["nome"], "quanti": len(x["elementi"])} for x in lists]
            except Exception:  # noqa: BLE001 - Trakt giù: il menu c'è lo stesso
                pass
        out["categorie"] = [{"nome": c["nome"], "tipo": c["tipo"], "cartella": c.get("cartella") or "", "icona": c.get("icona"),
                             "cartoni": bool({"animation", "anime"} & set(c.get("generi") or []))}
                            for c in categories.all_categories(self.settings)]
        out["plugin"] = sorted(pid for pid, m in plugins.REG.loaded.items() if not m.get("errore"))
        out["impostazioni"] = settings_store.group_names()     # le sezioni, voci del menù (issue #52)
        out["metadati"] = metadata.capabilities(self.settings)   # cosa mostrare e cosa spiegare
        out["agente"] = agente_mod.attivo(self.settings)          # chat di aiuto, Riconosci, Universi
        try:                                                      # la voce «Scaffali» c'è quando ce n'è almeno uno
            from castarr import scaffali
            with self.db() as db:
                out["scaffali"] = len(scaffali.elenco(db))
        except Exception:  # noqa: BLE001
            out["scaffali"] = 0
        hit = self.cache.data.get(("da_abbinare",))   # solo se già calcolato: scorrere la libreria è lento
        out["da_abbinare"] = len(hit[1]) if hit else None
        try:                                          # issue #80: il conto dell'ultimo controllo
            from castarr import sciolti
            with self.db() as db:
                out["sciolti"] = sciolti.summary(db).get("numero")
        except Exception:  # noqa: BLE001
            out["sciolti"] = None
        return out

    CATALOGO = ("consigliati", "trending", "popular", "anticipated", "boxoffice", "toprated", "airing", "cerca")
    SOLO_TMDB = ("toprated", "airing")          # liste che esistono solo su TMDB

    def _ratings(self) -> dict:
        """I tuoi voti Trakt {("film"|"serie", id): voto}, tenuti 10 minuti."""
        def compute():
            out = {}
            if not metadata.configured(self.settings)["trakt"]:
                return out                                # i voti esistono solo su Trakt
            try:
                with self.db() as db:
                    trakt = self.meta(db)
                    for tipo, kind in KINDS.items():
                        out.update({(tipo, k): v for k, v in trakt.ratings(kind).items()})
            except Exception:  # noqa: BLE001  (Trakt giù o non collegato: niente voti)
                pass
            return out
        return self.cache.get(("voti",), compute, seconds=600)

    def vota(self, data: dict) -> dict:
        """Voto su Trakt: {tipo, trakt_id, voto 1..10 (0 = togli)}; senza trakt_id va bene anche
        tmdb / imdb / tvdb (per i titoli della libreria)."""
        tipo = data.get("tipo")
        if tipo not in KINDS:
            raise ApiError(400, "tipo: film | serie")
        voto = int(data.get("voto") or 0)
        if not 0 <= voto <= 10:
            raise ApiError(400, "voto da 1 a 10 (0 = togli)")
        with self.db() as db:
            trakt = self.meta(db)
            trakt.require("voti")
            tid = data.get("trakt_id")
            if not tid:
                for id_type in ("tmdb", "imdb", "tvdb"):
                    if data.get(id_type):
                        hit = trakt.lookup("movie" if tipo == "film" else "show", id_type, data[id_type])
                        if hit:
                            tid = hit["id"]
                            break
            if not tid:
                raise ApiError(404, "titolo non trovato su Trakt")
            trakt.rate(KINDS[tipo], int(tid), voto)
        self.cache.data.pop(("voti",), None)
        for k in [k for k in self.cache.data if k and k[0] == "consigliati"]:
            self.cache.data.pop(k, None)   # i consigli cambiano coi voti
        return {"tipo": tipo, "trakt_id": int(tid), "voto": voto or None}

    def _trakt_id_from(self, db, tipo: str, q) -> int | None:
        """trakt_id diretto, oppure cercato da tmdb / imdb / tvdb (il plugin conosce questi)."""
        if q.get("trakt_id"):
            return int(q["trakt_id"])
        for id_type in ("tmdb", "imdb", "tvdb"):
            if q.get(id_type):
                key = ("lookup", tipo, id_type, str(q[id_type]))
                hit = self.cache.get(key, lambda id_type=id_type: self.meta(db).lookup(
                    "movie" if tipo == "film" else "show", id_type, q[id_type]), seconds=86400)
                if hit:
                    return hit["id"]
        return None

    def simili(self, q) -> dict:
        """Titoli simili o collegati (Trakt «related»), con lo stato in libreria e il tuo voto."""
        tipo = q.get("tipo", "film")
        if tipo not in KINDS:
            raise ApiError(400, "tipo deve essere 'film' o 'serie'")
        kind, limit = KINDS[tipo], min(int(q.get("limite", 20)), 50)
        with self.db() as db:
            meta = self.meta(db)
            if not meta.supports("simili"):
                return {"trakt_id": None, "mio_voto": None, "elementi": [],
                        "non_disponibile": metadata.FEATURES["simili"][1]}
            tid = self._trakt_id_from(db, tipo, q)
            if not tid:
                raise ApiError(404, f"titolo non trovato su {meta.label()}")
            items = self.cache.get(("simili", kind, tid, limit),
                                   lambda: meta.related(kind, tid, limit), seconds=21600)
            return {"trakt_id": tid, "mio_voto": self._ratings().get((tipo, tid)),
                    "elementi": [self._item(db, kind, it) for it in items if it.get("id")]}

    def _tmdb(self) -> "sagas.Tmdb":
        try:
            return sagas.Tmdb(self.settings.tmdb_api_key, http=getattr(self, "tmdb_http", None))
        except sagas.TmdbError as e:
            raise ApiError(409, str(e)) from e

    @staticmethod
    def _catalog_or_empty(fetch):
        """Una lista del catalogo; vuota se le fonti configurate non la offrono."""
        try:
            return fetch()
        except metadata.Unsupported:
            return []

    def saga(self, q) -> dict:
        """La saga di un film (da tmdb, o dal trakt_id del film), in ordine di uscita."""
        tmdb = self._tmdb()
        with self.db() as db:
            trakt = self.meta(db)
            try:
                if q.get("collezione"):
                    return sagas.describe(db, tmdb, trakt, int(q["collezione"]))
                tmdb_id = q.get("tmdb")
                if not tmdb_id and q.get("trakt_id"):
                    m = db.movie(int(q["trakt_id"]))
                    tmdb_id = m["tmdb"] if m and m["tmdb"] else trakt.movie(int(q["trakt_id"])).get("tmdb")
                if not tmdb_id:
                    return {"nessuna": True}
                key = ("saga_di", int(tmdb_id))
                cid = self.cache.get(key, lambda: (tmdb.movie_collection(int(tmdb_id)) or {}).get("id"), seconds=86400)
                return sagas.describe(db, tmdb, trakt, cid) if cid else {"nessuna": True}
            except sagas.TmdbError as e:
                raise ApiError(502, str(e)) from e

    def saga_segui(self, data: dict) -> dict:
        tmdb = self._tmdb()
        with self.db() as db:
            try:
                r = sagas.follow(db, tmdb, self.meta(db), int(data["collezione"]), bool(data.get("seguita")),
                                 self.settings.lingua_mia)
            except sagas.TmdbError as e:
                raise ApiError(502, str(e)) from e
        self.cache.data.clear()
        return r

    def consigliati(self, q) -> list[dict]:
        """Consigli personali Trakt per il plugin (come tendenze/attesi)."""
        tipo = q.get("tipo", "film")
        if tipo not in KINDS:
            raise ApiError(400, "tipo deve essere 'film' o 'serie'")
        kind, limit = KINDS[tipo], min(int(q.get("limite", 30)), 100)
        with self.db() as db:
            meta = self.meta(db)
            if meta.supports("consigliati"):
                items = self.cache.get(("consigliati", kind, limit),
                                       lambda: meta.recommendations(kind, limit), seconds=1800)
            elif meta.tmdb is not None:      # senza Trakt: i consigli calcolati da TMDB
                items = self.cache.get(("consigliati", "tmdb", kind, limit),
                                       lambda: meta.tmdb_recommendations(kind, limit), seconds=1800)
            else:
                return []
            dismissed = set(db.get_json("catalogo_scartati") or [])
            return [self._item(db, kind, it) for it in items
                    if it.get("id") and f"{tipo}:{it['id']}" not in dismissed]

    def catalogo(self, q) -> dict:
        """Catalogo Trakt da sfogliare: liste pubbliche (tendenza, popolari, in arrivo,
        box office) o ricerca libera, a pagine, con lo stato in libreria di ogni titolo.
        tipo: film | serie | tutti (alternati); nascondi=1 toglie quelli già in Pinakes
        e quelli scartati con «non mi interessa»."""
        tipo, lista = q.get("tipo", "tutti"), q.get("lista", "trending")
        if tipo not in (*KINDS, "tutti"):
            raise ApiError(400, "tipo: film | serie | tutti")
        if lista not in self.CATALOGO:
            raise ApiError(400, "lista: " + " | ".join(self.CATALOGO))
        testo = (q.get("q") or "").strip()
        if lista == "cerca" and not testo:
            raise ApiError(400, "scrivi cosa cercare")
        page = max(1, min(int(q.get("pagina", 1)), 50))
        genere = (q.get("genere") or "").strip() or None
        fonte = q.get("fonte") if q.get("fonte") in ("trakt", "tmdb", "tutti") else "trakt"
        if lista in self.SOLO_TMDB:
            fonte = "tmdb"
        if lista == "cerca":
            fonte = "trakt"
        if fonte == "tutti" and not metadata.configured(self.settings)["tmdb"]:
            fonte = "trakt"
        if fonte != "trakt":
            genere = None                      # le liste TMDB qui non si filtrano per genere
        if fonte == "tmdb":
            genere = None                      # le liste TMDB qui non si filtrano per genere
            if not metadata.configured(self.settings)["tmdb"]:
                return {"elementi": [], "pagina": page, "altre": False,
                        "non_disponibile": "Per le liste di TMDB serve la chiave TMDB (Impostazioni → TMDB)."}
        kinds = list(KINDS.values()) if tipo == "tutti" else [KINDS[tipo]]
        if lista == "boxoffice":
            kinds = ["movies"]       # il box office esiste solo per i film (10 titoli, una pagina)
        per = 24 if len(kinds) == 1 else 12
        hide = q.get("nascondi") in ("1", "true", "si")
        with self.db() as db:
            trakt = self.meta(db)
            feature = {"consigliati": "consigliati", "boxoffice": "boxoffice", "cerca": "serie"}.get(lista, "catalogo")
            sources = ["trakt", "tmdb"] if fonte == "tutti" else [fonte]
            if "trakt" in sources and not trakt.supports(feature):
                if fonte != "tutti":
                    return {"elementi": [], "pagina": page, "altre": False,
                            "non_disponibile": metadata.FEATURES[feature][1]}
                sources = ["tmdb"]
            if not trakt.supports("film"):            # solo TheTVDB: niente film
                kinds = [k for k in kinds if k == "shows"]
                if not kinds:
                    return {"elementi": [], "pagina": page, "altre": False,
                            "non_disponibile": metadata.FEATURES["film"][1]}
            if not trakt.supports("generi"):
                genere = None
            dismissed = set(db.get_json("catalogo_scartati") or [])

            def fetch(kind, src):
                if src == "tmdb" and lista == "consigliati":
                    return trakt.tmdb_recommendations(kind, 50) if page == 1 else []
                if src == "tmdb":
                    return trakt.tmdb_lists(kind, lista, per, page=page)
                if lista == "consigliati":
                    return trakt.recommendations(kind, 50) if page == 1 else []
                if lista == "cerca":
                    return trakt.search("movie" if kind == "movies" else "show", testo, limit=per, page=page)
                if lista == "boxoffice":
                    return trakt.lists(kind, lista, per) if page == 1 else []
                return trakt.lists(kind, lista, per, page=page, genres=genere)
            columns, more = [], False
            for kind in kinds:
                raws = []
                for src in sources:
                    ckey = ("consigliati", src, kind, "catalogo", page) if lista == "consigliati" else \
                        ("catalogo", src, kind, lista, testo, genere if src == "trakt" else None, page, per)
                    try:
                        raw = self.cache.get(ckey, lambda kind=kind, src=src: fetch(kind, src), seconds=1800)
                    except Exception:  # noqa: BLE001 - con «tutti», una fonte giù non ferma l'altra
                        if len(sources) == 1:
                            raise
                        raw = []
                    more = more or (len(raw) >= per and lista != "consigliati" and (lista != "boxoffice" or src == "tmdb"))
                    raws.append(raw)
                col, seen = [], set()
                for it in (x for grp in itertools.zip_longest(*raws) for x in grp if x is not None):
                    if not it.get("id"):
                        continue
                    keys = {("id", it["id"])} | ({("tmdb", it["tmdb"])} if it.get("tmdb") else set())
                    if keys & seen:            # lo stesso titolo da Trakt e da TMDB: una volta sola
                        continue
                    seen |= keys
                    item = self._item(db, kind, it)
                    item["scartato"] = f"{item['tipo']}:{item['trakt_id']}" in dismissed
                    if hide and (item["stato"] or item["scartato"]):
                        continue
                    col.append(item)
                columns.append(col)
        merged = [x for pair in itertools.zip_longest(*columns) for x in pair if x is not None]
        if lista == "cerca" and page == 1:
            merged = self._library_first(merged, testo, kinds, hide)
        return {"elementi": merged, "pagina": page, "altre": more}

    def _library_first(self, items: list[dict], testo: str, kinds: list[str], hide: bool) -> list[dict]:
        """Ricerca: i titoli che hai già in libreria in cima, con il loro titolo italiano (la fonte
        può chiamarli diversamente: «MasterChef (IT)» è «MasterChef Italia»)."""
        words = [w for w in re.sub(r"[^\w\s]", " ", testo.lower()).split() if w]
        if not words:
            return items
        found: list[dict] = []
        with self.db() as db:
            for kind in kinds:
                table, tipo = ("movies", "film") if kind == "movies" else ("shows", "serie")
                for r in db.conn.execute(f"SELECT * FROM {table}"):
                    names = f"{r['title']} {r['title_local'] or ''}".lower()
                    if all(w in names for w in words):
                        it = {"id": r["id"], "title": r["title_local"] or r["title"], "year": r["year"],
                              "poster": r["poster"], "tmdb": r["tmdb"], "imdb": r["imdb"],
                              "tvdb": r["tvdb"] if "tvdb" in r.keys() else None}
                        found.append(self._item(db, kind, it))
        if hide:
            return items
        local = {(x["tipo"], x["trakt_id"]): x for x in found}
        rest = []
        for x in items:
            mine = local.pop((x["tipo"], x["trakt_id"]), None)
            if mine is not None:                       # già in libreria: in cima, col titolo italiano
                found_x = {**x, "titolo": mine["titolo"]}
                found = [found_x if (f["tipo"], f["trakt_id"]) == (x["tipo"], x["trakt_id"]) else f for f in found]
            else:
                rest.append(x)
        return found + rest

    def catalogo_scarta(self, data: dict) -> dict:
        """«Non mi interessa» nel catalogo: il titolo non viene più proposto (annulla=true lo riporta)."""
        if data.get("tipo") not in KINDS:
            raise ApiError(400, "tipo: film | serie")
        key = f"{data['tipo']}:{int(data['trakt_id'])}"
        with self.db() as db:
            cur = [k for k in db.get_json("catalogo_scartati") or [] if k != key]
            if not data.get("annulla"):
                cur.append(key)
                try:   # anche Trakt smette di consigliarlo
                    self.meta(db).hide_recommendation(KINDS[data["tipo"]], int(data["trakt_id"]))
                except Exception:  # noqa: BLE001
                    pass
            db.set_json("catalogo_scartati", cur[-5000:])
        return {"scartati": len(cur)}

    def tendenze(self, q) -> list[dict]:
        return self._trakt_list("trending", q)

    def attesi(self, q) -> list[dict]:
        return self._trakt_list("anticipated", q)

    def in_arrivo(self, q) -> dict:
        """Cosa esce e quando, da tutte le fonti insieme: film e serie in ordine di data.
        Quelli senza data ancora fissata vanno in fondo («data da definire»)."""
        days = max(7, min(int(q.get("giorni") or 180), 365))
        if q.get("mie"):                   # solo i titoli in libreria che aspettiamo
            return self._in_arrivo_mie(days)
        only = {"trakt": "Trakt", "tmdb": "TMDB"}.get(q.get("fonte") or "")
        today = date.today().isoformat()
        with self.db() as db:
            meta = self.meta(db)
            out, nodate = [], []
            for kind in ("movies", "shows"):
                if kind == "movies" and not meta.supports("film"):
                    continue
                raw = self.cache.get(("in_arrivo", kind, days), lambda kind=kind: meta.upcoming(kind, days), seconds=3600)
                for it in raw:
                    if not it.get("id") or (only and only not in (it.get("fonti") or [])):
                        continue
                    item = {**self._item(db, kind, it), "fonti": it.get("fonti") or []}
                    if item["uscita"] and item["uscita"] >= today:
                        out.append(item)
                    elif not item["uscita"] and kind == "shows":
                        nodate.append(item)     # serie annunciate senza data
            out.sort(key=lambda x: x["uscita"])
            return {"elementi": out, "senza_data": nodate[:24]}

    def _in_arrivo_mie(self, days: int) -> dict:
        """I titoli della libreria seguiti che escono nei prossimi giorni (prima uscita di ognuno)."""
        until = (date.today() + timedelta(days=days)).isoformat()
        out = []
        with self.db() as db:
            for (tipo, tid), nx in library.next_releases(db).items():
                day = (nx["data"] or "")[:10]
                if not day or day > until:
                    continue
                row = db.show(tid) if tipo == "serie" else db.movie(tid)
                if row is None or not row["monitored"]:
                    continue
                out.append({"tipo": tipo, "trakt_id": tid, "titolo": row["title_local"] or row["title"],
                            "anno": row["year"], "poster": row["poster"], "uscita": day,
                            "stato": "in_libreria", "cosa": nx["cosa"], "fonti": []})
        out.sort(key=lambda x: x["uscita"])
        return {"elementi": out, "senza_data": []}

    def richieste(self, q) -> list[dict]:
        return [j.as_dict() for j in self.worker.jobs.values()]

    def richiesta(self, job_id: int) -> dict:
        job = self.worker.jobs.get(job_id)
        if not job:
            raise ApiError(404, "richiesta sconosciuta")
        return job.as_dict()

    # --------------------------------------------------------------- azioni
    def nuova_richiesta(self, data: dict) -> dict:
        tipo, trakt_id = data.get("tipo"), data.get("trakt_id")
        if tipo not in KINDS or not isinstance(trakt_id, int):
            raise ApiError(400, "servono 'tipo' (film|serie) e 'trakt_id' numerico")
        label = data.get("titolo") or f"{tipo} {trakt_id}"
        same = getattr(self, "_richieste_aperte", {}).get((tipo, trakt_id))
        if same is not None and same.state in ("in_coda", "in_corso"):
            return same.as_dict()           # già chiesta e non ancora finita: niente doppioni
        job = self.worker.submit("richiesta", label,
                                 lambda job: self._esegui_richiesta(job, tipo, trakt_id))
        if not hasattr(self, "_richieste_aperte"):
            self._richieste_aperte = {}
        self._richieste_aperte[(tipo, trakt_id)] = job
        return job.as_dict()

    def _esegui_richiesta(self, job: Job, tipo: str, trakt_id: int) -> None:
        s = self.settings
        with self.db() as db:
            trakt = self.meta(db)
            if tipo == "film":
                item = trakt.movie(trakt_id)
                library.add_movie(db, trakt, item, s.lingua_mia)
                db.set_movie_monitored(trakt_id, True)  # richiesto di nuovo: torna monitorato
            else:
                item = trakt.show(trakt_id)
                library.add_show(db, trakt, item, s.lingua_mia)
                db.set_show_monitored(trakt_id, True)
            job.label = f"{item['title']} ({item.get('year') or '?'})"
            db.commit()
            job.message = "aggiunto in libreria"
            from castarr.plugins import REG
            for fn in REG.hooks("titolo.richiesto"):     # i plugin che fanno qualcosa con un titolo voluto
                fn(self, job, db, tipo, trakt_id)

    def avvia_ciclo(self) -> Job:
        self.avvia_lavori_plugin()             # i lavori a parte dei plugin: corsia loro
        return self.worker.submit("ciclo", "ciclo periodico", self._esegui_ciclo)

    def avvia_lavori_plugin(self) -> list[Job]:
        """A ogni giro, i lavori a parte dei plugin, uno alla volta per plugin."""
        from castarr.plugins import REG
        started = getattr(self, "_plugin_jobs", None)
        if started is None:
            started = self._plugin_jobs = {}
        out = []
        for pid, nome, fn in REG.side_jobs:
            cur = started.get((pid, nome))
            if cur is not None and cur.state in ("in_coda", "in_corso"):
                continue
            started[(pid, nome)] = j = self.worker.submit(f"plugin:{pid}", nome, lambda job, fn=fn: fn(self, job))
            out.append(j)
        return out

    def _esegui_ciclo(self, job: Job) -> None:
        self._cycle_running = True
        try:
            self._ciclo(job)
        finally:
            self._cycle_running, self._cycle_phase = False, None
            self._cycle_end = time.time()        # il prossimo giro si conta da qui (non dall'inizio)
            try:
                with self.db() as db:
                    db.set_json("ciclo_finito", self._cycle_end)
                    db.commit()
            except Exception:  # noqa: BLE001
                pass
            print(f"Pinakes ciclo: finito ({time.strftime('%H:%M:%S')}) {job.message}"[:2000], flush=True)

    def _ciclo(self, job: Job) -> None:
        s, notes = self.settings, []

        def step(name: str) -> None:
            """A che punto è il giro: nel pannello (lavori, stato del ciclo) e nei log del container."""
            self._cycle_phase = name
            job.message = f"in corso: {name}"
            print(f"Pinakes ciclo: {name} ({time.strftime('%H:%M:%S')})", flush=True)
        with self.db() as db:
            db.set_json("ultimo_ciclo", time.time())
            db.commit()
            self._last_cycle = time.time()
            step("backup")
            try:
                if avvio.daily_backup(db, s.database):
                    notes.append("backup del database fatto")
            except Exception as e:  # noqa: BLE001
                notes.append(f"backup: errore {e}")
            meta = self.meta(db)
            if not meta.sources:
                # senza fonti di dati Pinakes non sa cosa esiste né quando esce. Film e serie nascono dai .nfo che
                # ci sono (Kodi, *arr e simili)
                notes.append("nessuna fonte di dati (Trakt, TMDB o TheTVDB): solo i titoli dai .nfo")
                step("titoli dai file .nfo")
                try:
                    from castarr import nfo
                    r = nfo.build(db, s)
                    if r["film"] or r["serie"] or r["episodi"]:
                        notes.append(f".nfo: {r['film']} film, {r['serie']} serie, {r['episodi']} episodi")
                        self.cache.data.clear()
                    if r["senza_id"]:
                        notes.append(f".nfo: {r['senza_id']} senza id TMDB/TheTVDB, restano da abbinare")
                except Exception as e:  # noqa: BLE001
                    notes.append(f".nfo: errore {e}")
            else:
                step("aggiornamento della libreria")
                try:
                    r = library.sync(db, meta, s, push=s.trakt_collection)
                    notes.append(f"{'trakt' if meta.trakt else meta.label()}: {r.refreshed_shows} serie")
                    if r.errors:
                        notes.append(f"aggiornamento: {r.errors[0]}")
                except Exception as e:  # noqa: BLE001
                    notes.append(f"{'trakt' if meta.trakt else meta.label()}: errore {e}")
                if meta.tvdb is not None and meta.primary("show") != "tvdb":
                    step("TheTVDB")
                    try:   # puntate annunciate che Trakt / TMDB non hanno ancora (es. una stagione nuova)
                        from castarr import tvdb
                        r = tvdb.refresh(db, meta.tvdb)
                        if r["puntate"]:
                            notes.append(f"TheTVDB: {r['puntate']} puntate annunciate")
                        if r["errori"]:
                            notes.append(f"TheTVDB: {r['errori'][0]}")
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"TheTVDB: errore {e}")
                if meta.trakt is not None:
                    try:   # voto e fascia d'età dei titoli aggiunti prima che Pinakes li salvasse
                        library.fill_ratings(db, meta.trakt)
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"voti: errore {e}")
                try:   # gli id che mancano (TMDB, TheTVDB, IMDb): pochi per giro
                    n = library.fill_ids(db, meta)
                    if n:
                        notes.append(f"id completati: {n}")
                except Exception as e:  # noqa: BLE001
                    notes.append(f"id: errore {e}")
            if s.cartelle_rete:   # cartelle di rete facoltative: montate se il server c'è
                step("cartelle di rete")
                for r in network_folders.ensure_all(s):
                    if not r.get("ok"):
                        notes.append(f"rete {r['nome']}: {r.get('messaggio')}")
            if meta.sources:     # issue #66: le cartelle che dicono chi sono (.nfo, [tmdbid-…], .plexmatch) si abbinano da sole
                step("cartelle con un id")
                try:
                    from castarr import identita
                    voci = self.cache.get(("da_abbinare",), lambda: unmatched.find(db, s), seconds=900)
                    r = identita.auto_match(db, meta, s, voci=voci)
                    if r["abbinati"]:
                        notes.append(f"abbinate da sole (id nei file): {r['abbinati']}")
                        self.cache.data.pop(("da_abbinare",), None)
                    if r["errori"]:
                        notes.append(f"abbinamento automatico: {r['errori'][0]}")
                except Exception as e:  # noqa: BLE001
                    notes.append(f"abbinamento automatico: errore {e}")
            if meta.tmdb is not None:
                step("saghe")
                try:   # saghe seguite: una volta al giorno, film nuovi in libreria
                    n = sagas.refresh(db, meta.tmdb, meta, s.lingua_mia)
                    if n:
                        notes.append(f"saghe: {n} film nuovi")
                except Exception as e:  # noqa: BLE001
                    notes.append(f"saghe: errore {e}")
            step("lettura delle cartelle di serie e film")
            arrivals = []
            for root in s.radici_serie():
                arrivals += scanner.scan_shows(db, root).arrivals
            for root in s.radici_film():
                arrivals += scanner.scan_movies(db, root).arrivals
            if arrivals:
                notes.append(f"arrivati in cartella: {len(arrivals)}")
                self._notify_arrivals(db, arrivals)
            step("file non agganciati")      # issue #80: video sciolti nelle cartelle dei titoli
            try:
                self._check_sciolti(db, notes)
            except Exception as e:  # noqa: BLE001
                notes.append(f"file non agganciati: errore {e}")
            if letture.categories(s):
                step("cartelle di fumetti e libri")
                try:   # fumetti e libri: catalogo locale delle loro cartelle
                    lr = letture.scan(db, s)
                    if lr.nuovi or lr.tolti:
                        notes.append(f"letture: {lr.nuovi} nuove, {lr.tolti} tolte")
                    # i lavori a parte dei plugin: a parte, partiti con il giro
                    step("file di identità di fumetti e libri")
                    from castarr import letture_identita
                    n = letture_identita.export(db, s)
                    if n:
                        notes.append(f"letture: {n} file di identità aggiornati")
                    if getattr(s, "comicvine_api_key", None):    # issue #47: i prossimi numeri annunciati
                        step("prossimi numeri da ComicVine")
                        from castarr import letture_diario
                        letture_diario.check_comicvine(db, s)
                except Exception as e:  # noqa: BLE001
                    notes.append(f"letture: errore {e}")
            self._plugin_steps("cartelle", db, notes, step)   # i passi dei plugin dopo la lettura delle cartelle
            self._film_step(db, notes, step)
            from castarr import trakt_visti
            if s.trakt_client_id and trakt_visti.accounts(db):
                step("visti su Trakt")       # prima delle regole: un visto letto da Trakt vale già in questo giro
                try:
                    tv = trakt_visti.sync(db, self._trakt_for)
                    if tv["inviati"] or tv["letti"]:
                        notes.append(f"Trakt: {tv['inviati']} visti mandati, {tv['letti']} letti")
                        self.cache.data.clear()
                    for e in tv["errori"][:2]:
                        notes.append(f"visti su Trakt: {e}")
                except Exception as e:  # noqa: BLE001
                    notes.append(f"visti su Trakt: errore {e}")
            # la cura della libreria: cestino, archivio, regole dopo la visione
            step("cestino e regole dei cataloghi")
            try:                     # cestino di fumetti e libri: si svuota dopo i giorni scelti
                from castarr import letture_cestino
                lc = letture_cestino.purge(db, s)
                if lc["eliminati"]:
                    notes.append(f"cestino letture: eliminati {lc['eliminati']}")
            except Exception as e:  # noqa: BLE001
                notes.append(f"cestino letture: errore {e}")
            try:                     # cartella principale (issue #43): le cartelle dei cataloghi ci sono sempre
                from castarr import cartelle
                cartelle.ensure_tree(s)
            except Exception as e:  # noqa: BLE001
                notes.append(f"cartelle: errore {e}")
            try:                     # le regole dei cataloghi (e dei titoli): rimasterizza, archivia, elimina
                from castarr import regole
                pw = regole.run(db, s, ratings=self._ratings())
                if pw.da_ridurre:        # rimasterizzazione dalle regole: parte la coda di riduzione
                    self.submit_shrink(pw.da_ridurre)
                if pw.note():
                    notes.append(pw.note())
                    notify.send(s, "ciclo_vita", "Ciclo di vita", pw.note(), link="stato")
            except Exception as e:  # noqa: BLE001
                notes.append(f"regole dei cataloghi: errore {e}")
            self._plugin_steps("fine", db, notes, step)       # i passi dei plugin alla fine del giro
            try:                     # i visti arrivati da Trakt valgono anche per speciale e film collegati
                from castarr import film_episodi
                film_episodi.sync_watched(db)
            except Exception as e:  # noqa: BLE001
                notes.append(f"speciali e film: errore {e}")
            self._calendar_step(db, notes, step)      # #81: il calendario «Pinakes» su Google
            self._plugin_updates(notes, step)
        job.message = "; ".join(notes)

    def _film_step(self, db, notes: list, step) -> None:
        """Speciali ed episodi che sono film della libreria: collegati da soli se è sicuro, altrimenti proposti."""
        from castarr import film_episodi
        if not db.conn.execute("SELECT 1 FROM movies WHERE file_path IS NOT NULL LIMIT 1").fetchone():
            return
        step("speciali che sono film")
        try:
            film_episodi.refresh_ids(db, self.meta(db))
            r = film_episodi.match(db)
            db.commit()
            if r["auto"] or r["proposti"]:
                notes.append(f"speciali e film: {r['auto']} collegati, {r['proposti']} da confermare nella scheda della serie")
        except Exception as e:  # noqa: BLE001 - le fonti non fermano il giro
            notes.append(f"speciali e film: errore {e}")

    def _calendar_step(self, db, notes: list, step) -> None:
        """#81: il calendario «Pinakes» su Google Calendar, se c'è un account collegato."""
        from castarr import calendario
        if not calendario.status(db)["account"]:
            return
        step("Google Calendar")
        try:
            r = calendario.sync_google(db, self.settings) or {}
            db.commit()
        except Exception as e:  # noqa: BLE001 - Google non ferma il giro
            r = {"errore": str(e)}
        if r.get("errore"):
            notes.append(f"Google Calendar: {r['errore']}")
        elif r.get("aggiunti") or r.get("cambiati") or r.get("tolti"):
            notes.append(f"Google Calendar: {r.get('aggiunti', 0)} aggiunti, {r.get('cambiati', 0)} cambiati, {r.get('tolti', 0)} tolti")

    def _plugin_updates(self, notes: list, step) -> None:
        """Una volta al giorno: i repository dei plugin installati hanno una versione nuova? Avviso una volta sola."""
        from castarr import plugins
        s = self.settings
        if not plugins.installed(s) or not plugins.check_due(s):
            return
        step("aggiornamenti dei plugin")
        try:
            r = plugins.check_updates(s)
        except Exception as e:  # noqa: BLE001
            notes.append(f"aggiornamenti dei plugin: errore {e}")
            return
        self.cache.data.pop(("plugin_catalogo",), None)
        if r["nuovi"]:
            what = ", ".join(f"{u['nome']} {u['installato'] or '?'} → {u['disponibile']}" for u in r["nuovi"])
            notes.append(f"plugin da aggiornare: {what}")
            notify.send(s, "plugin_aggiornabili", "Aggiornamenti dei plugin",
                        f"C'è una versione nuova: {what}. Si installa da Impostazioni → Plugin.",
                        link="imp:Plugin", plugin=r["nuovi"])

    def _plugin_steps(self, fase: str, db, notes: list, step) -> None:
        from castarr.plugins import REG
        for pid, nome, fn, when in REG.cycle:
            if when != fase:
                continue
            step(nome)
            try:
                fn(self, db, self.settings, notes, step)
            except Exception as e:  # noqa: BLE001
                notes.append(f"{nome}: errore {e}")


def _parse_iso(ts) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ HTTP

class Stream:
    """Risposta mandata a pezzi (video): write(wfile) scrive il corpo dopo le intestazioni."""

    def __init__(self, headers: dict, write):
        self.headers, self.write = headers, write


SLOW_MS = 1500                   # una richiesta più lenta di così finisce nei log
SENZA_SERIE = "Albi senza serie"      # come la chiama il pannello (NOSERIE)
_GZ_TYPES = ("text/", "application/json", "image/svg+xml", "application/javascript")
_GZ_CACHE: dict[str, bytes] = {}


def _compressible(ctype: str, data: bytes) -> bool:
    """Testo e JSON sopra 1 KB si mandano compressi (la libreria in JSON passa da 2 MB a qualche decina di KB)."""
    return len(data) > 1024 and ctype.startswith(_GZ_TYPES)


def _etag(data: bytes) -> str:
    import hashlib
    return '"' + hashlib.sha1(data).hexdigest()[:16] + '"'


def _gzip(data: bytes, key: str | None = None) -> bytes:
    """gzip veloce (livello 5); i file fissi (pagina, stili: key = il loro ETag) si comprimono una volta sola."""
    import gzip
    if key is None:
        return gzip.compress(data, compresslevel=5, mtime=0)
    hit = _GZ_CACHE.get(key)
    if hit is None:
        if len(_GZ_CACHE) > 32:
            _GZ_CACHE.clear()
        hit = _GZ_CACHE[key] = gzip.compress(data, compresslevel=9, mtime=0)
    return hit


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"castarr/{__version__}"

        def _respond(self, status: int, payload) -> None:
            if isinstance(payload, Stream):
                self.send_response(status)
                for k, v in payload.headers.items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    payload.write(self.wfile)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                    pass                         # il browser ha chiuso (pausa lunga, salto, cambio pagina)
                self.close_connection = True
                return
            if isinstance(payload, Raw):
                data, ctype = payload.body, payload.content_type
            else:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            etag = None
            if isinstance(payload, Raw) and status == 200 and ctype.startswith(("text/html", "text/css", "text/javascript")):
                # pagina e stili: il browser li tiene e chiede solo «è cambiato?» (prima riscaricava 870 KB ogni volta)
                etag = _etag(data)
                if etag.strip('"') in (self.headers.get("If-None-Match") or ""):     # anche nella forma -gz
                    self.send_response(304)
                    self.send_header("ETag", self.headers.get("If-None-Match"))
                    self.send_header("Vary", "Accept-Encoding")
                    self.send_header("Cache-Control", "no-cache" if ctype.startswith("text/html") else
                                     f"public, max-age={payload.max_age}")
                    self.end_headers()
                    return
            comp = _compressible(ctype, data)
            gz = comp and "gzip" in (self.headers.get("Accept-Encoding") or "")
            if gz:
                data = _gzip(data, key=etag)
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if getattr(self, "_ms", None) is not None:      # quanto ha lavorato il server (strumenti del browser → Rete)
                self.send_header("Server-Timing", f"app;dur={self._ms:.0f}")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            if comp:
                self.send_header("Vary", "Accept-Encoding")
            if etag:            # la versione compressa ha un ETag suo (sono byte diversi)
                self.send_header("ETag", etag[:-1] + '-gz"' if gz else etag)
            if isinstance(payload, Raw) and getattr(payload, "filename", None):
                from urllib.parse import quote
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(payload.filename)}")
            if isinstance(payload, Raw) and not ctype.startswith("text/html"):
                self.send_header("Cache-Control", f"public, max-age={payload.max_age}")
            elif isinstance(payload, Raw):      # il pannello: sempre la versione appena aggiornata
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _dispatch(self, method: str) -> None:
            u = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            headers["x-castarr-remoto"] = self.client_address[0]      # da dove arriva davvero (non dal client)
            t0 = time.monotonic()
            try:
                status, payload = app.handle(method, u.path, parse_qs(u.query), headers, body)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                status, payload = 500, {"errore": str(e)}
            self._ms = (time.monotonic() - t0) * 1000
            if self._ms > SLOW_MS and not isinstance(payload, Stream):     # nei log del container: cosa è lento
                print(f"Pinakes: richiesta lenta {self._ms / 1000:.1f} s  {method} {u.path}", flush=True)
            self._respond(status, payload)

        def do_GET(self):  # noqa: N802
            self._dispatch("GET")

        def do_POST(self):  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self):  # noqa: N802
            self._dispatch("DELETE")

        def log_message(self, fmt, *args):  # meno rumore: solo errori
            if args and str(args[1]).startswith(("4", "5")):
                super().log_message(fmt, *args)

    return Handler


def serve(settings: Settings, host: str = "0.0.0.0", port: int | None = None,
          services: Services | None = None) -> None:
    app = App(settings, services)
    app.worker.start()
    with app.db() as db:
        avvio.state(db)
        pending = shrink.queue_get(db)
    if pending:
        print(f"Pinakes: riprendo {len(pending)} riduzioni rimaste in coda", flush=True)
        for fmt in dict.fromkeys(f for _, f in pending):        # un lavoro per formato scelto
            app.submit_shrink([p for p, f in pending if f == fmt], fmt)
    resumed = app.resume_merges()
    if resumed:
        print(f"Pinakes: riprendo {resumed} unioni di copie doppie rimaste a metà", flush=True)
    app.start_timer()  # ciclo automatico: acceso/spento e intervallo dal pannello
    app.mount_network_folders()  # cartelle di rete facoltative (NFS/SMB)
    from castarr.plugins import REG
    for pid, fn in REG.on_start:   # i plugin partono (i loro servizi)
        try:
            fn(app)
        except Exception as e:  # noqa: BLE001
            print(f"Pinakes: plugin {pid}, avvio: {e}", flush=True)
    httpd = ThreadingHTTPServer((host, port or settings.api_porta), make_handler(app))
    print(f"Pinakes: pannello su http://{host}:{httpd.server_port}/  API su /api/v1")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
