"""Endpoint del pannello web di Pinakes (libreria, import, ciclo automatico)."""

from __future__ import annotations

from pathlib import Path
import os
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from importlib import resources

from castarr import arr_import, film_episodi, folder_import, library, scanner
from castarr import auth, metadata
from castarr.db import Database, now_iso

CYCLE_KEY = "ciclo_automatico"


class Raw:
    """Risposta non JSON (la pagina del pannello)."""

    def __init__(self, body: bytes, content_type: str, max_age: int = 86400, filename: str | None = None):
        self.body, self.content_type, self.max_age, self.filename = body, content_type, max_age, filename


STATIC_TYPES = {".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
                ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


def static_file(path: str) -> Raw | None:
    """File statici del pannello (Tabler, icone): /static/<file>, senza chiave."""
    rel = path.split("/static/", 1)[1] if "/static/" in path else ""
    if not rel or ".." in rel.split("/") or rel.startswith("/"):
        return None
    ext = "." + rel.rsplit(".", 1)[-1] if "." in rel else ""
    if ext not in STATIC_TYPES:
        return None
    try:
        data = resources.files("castarr").joinpath("web/vendor").joinpath(*rel.split("/")).read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    return Raw(data, STATIC_TYPES[ext])


def panel_page() -> Raw:
    html = resources.files("castarr").joinpath("web/panel.html").read_bytes()
    return Raw(html, "text/html; charset=utf-8")


class PanelMixin:
    """Mescolato in api.App: usa self.db(), self.settings, self.services, self.worker."""

    _last_cycle: float = 0.0
    RESTART_DELAY = 120          # secondi: dopo un riavvio, il giro interrotto riparte dopo 2 minuti

    # ------------------------------------------------------------------ ciclo automatico
    def cycle_state(self, db: Database) -> dict:
        saved = db.get_json(CYCLE_KEY) or {}
        attivo = True          # issue #52: il ciclo è sempre acceso (senza fonti né motori rilegge solo le cartelle)
        minuti = saved.get("minuti") or self.settings.intervallo_minuti or 60
        def iso(t):
            return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None
        running = bool(getattr(self, "_cycle_running", False))
        end = getattr(self, "_cycle_end", 0.0)            # da qui si conta il prossimo giro
        done = db.get_json("ciclo_finito") or 0           # la fine vera dell'ultimo giro finito
        return {"attivo": bool(attivo), "minuti": int(minuti), "ultimo": iso(self._last_cycle),
                "in_corso": running, "fase": getattr(self, "_cycle_phase", None) if running else None,
                "finito": iso(done) if done and done >= (self._last_cycle or 0) else None,
                "prossimo": iso(end + int(minuti) * 60) if attivo and end and not running else None}

    def cycle_steps(self, db: Database) -> list[dict]:
        """Cosa fa il ciclo, passo per passo, per la pagina «Stato e ciclo»: {nome, cosa, quando, attivo, plugin,
        corsia}. `nome` è quello che il giro scrive come fase (così il pannello segna il passo in corso); `attivo`
        dice se con le impostazioni di adesso il passo fa qualcosa. I passi dei plugin hanno il nome del plugin."""
        from castarr import letture, plugins
        s = self.settings
        try:
            meta = self.meta(db)
            fonti, tmdb = bool(meta.sources), meta.tmdb is not None
            tvdb = meta.tvdb is not None and meta.primary("show") != "tvdb"
        except Exception:  # noqa: BLE001 - una fonte rotta non toglie la lista
            fonti = tmdb = tvdb = False
        cats = bool(letture.categories(s))

        def plugin_name(pid):
            return (plugins.REG.loaded.get(pid) or {}).get("nome") or pid
        out = []

        def add(nome, cosa, quando, attivo, plugin=None, corsia="giro"):
            out.append({"nome": nome, "cosa": cosa, "quando": quando, "attivo": bool(attivo), "corsia": corsia,
                        "plugin": {"id": plugin, "nome": plugin_name(plugin)} if plugin else None})
        add("backup", "Copia del database (una al giorno) nella cartella dei backup.", "sempre", True)
        add("titoli dai file .nfo", "Film e serie presi dai file .nfo che ci sono (Kodi, Jellyfin, Sonarr, Radarr e altri programmi), o dagli id nel nome e nel .plexmatch.",
            "senza fonti di dati", not fonti)
        add("aggiornamento della libreria", "Serie e film seguiti, e una volta al giorno le serie che hai su disco e non sono concluse o cancellate: episodi nuovi, date d'uscita, stato, voti, fasce d'età e id che mancano.",
            "con una fonte di dati (Trakt, TMDB o TheTVDB)", fonti)
        add("TheTVDB", "Puntate annunciate che Trakt o TMDB non hanno ancora (es. una stagione nuova).",
            "con TheTVDB, se non è già la fonte principale delle serie", tvdb)
        add("cartelle di rete", "Monta le cartelle del NAS o del PC, se il server è acceso.", "se ci sono cartelle di rete",
            bool(s.cartelle_rete))
        add("cartelle con un id", "Le cartelle di «Da abbinare» che dicono chi sono (.nfo, [tmdbid-…] nel nome, .plexmatch) "
            "si abbinano da sole; dopo ogni abbinamento l'identità resta in un .nfo accanto ai file.",
            "con una fonte di dati (Trakt, TMDB o TheTVDB)", fonti)
        add("saghe", "Saghe seguite: i film nuovi entrano in libreria (una volta al giorno).", "con TMDB", tmdb)
        add("lettura delle cartelle di serie e film", "File nuovi, spostati o tolti nelle cartelle di serie e film.", "sempre", True)
        add("cartelle di fumetti e libri", "Albi e libri nuovi o tolti, e i loro file di identità.", "con un catalogo di fumetti o libri", cats)
        def info(pid, nome, quando, attivo):
            i = plugins.REG.step_info.get((pid, nome)) or {}
            if i.get("attivo") is not None:
                try:
                    attivo = attivo and bool(i["attivo"](self, db))
                except Exception:  # noqa: BLE001
                    attivo = False
            return i.get("cosa") or "", i.get("quando") or quando, attivo
        if cats and getattr(s, "comicvine_api_key", None):
            add("prossimi numeri da ComicVine", "Chiede a ComicVine i prossimi numeri annunciati delle serie che segui.",
                "con un catalogo di fumetti e la chiave di ComicVine", True)
        for pid, nome, _, fase in plugins.REG.cycle:
            if fase == "cartelle":
                add(nome, *info(pid, nome, "a ogni giro", True), pid)
        add("speciali che sono film", "Collega gli speciali (e gli episodi) che sono film della libreria: da soli se è sicuro "
            "(stesso codice IMDb), gli altri proposti nella scheda della serie. I visti valgono per tutti e due.",
            "con almeno un film su disco",
            db.conn.execute("SELECT 1 FROM movies WHERE file_path IS NOT NULL LIMIT 1").fetchone() is not None)
        from castarr import trakt_visti
        add("visti su Trakt", "Manda a Trakt quello che hai finito nel player e legge quello che risulta visto su Trakt "
            "(per ogni utente con il suo account collegato).",
            "con il Client ID di Trakt e almeno un account collegato", bool(s.trakt_client_id) and bool(trakt_visti.accounts(db)))
        add("cestino, archivio e regole dopo la visione",
            "Svuota il cestino di fumetti e libri dopo i giorni scelti, sposta in archivio, applica le regole dopo la visione.",
            "sempre", True)
        for pid, nome, _, fase in plugins.REG.cycle:
            if fase == "fine":
                add(nome, *info(pid, nome, "a ogni giro", True), pid)
        from castarr import calendario
        add("Google Calendar", "Allinea il calendario «Pinakes» su Google Calendar con le uscite delle serie e dei film "
            "che segui: aggiunge le nuove, cambia quelle cambiate, toglie quelle che non segui più.",
            "con un account Google collegato al calendario (Il tuo calendario → Esporta o collega)",
            bool(calendario.status(db)["account"]))
        add("aggiornamenti dei plugin", "Chiede al repository di ogni plugin installato se c'è una versione nuova "
            "(una volta al giorno) e avvisa: in Home e con il webhook. Gli aggiornamenti si installano da Impostazioni → Plugin.",
            "con almeno un plugin installato da un repository", bool(plugins.installed(s)))
        for pid, nome, _ in plugins.REG.side_jobs:
            add(nome, *info(pid, nome, "a ogni giro", True), pid, corsia="a parte")
        return out

    def ciclo_stato(self, q) -> dict:
        with self.db() as db:
            return {**self.cycle_state(db), "passi": self.cycle_steps(db)}

    def ciclo_imposta(self, data: dict) -> dict:
        with self.db() as db:
            state = self.cycle_state(db)
            if data.get("minuti"):
                state["minuti"] = max(5, int(data["minuti"]))
            db.set_json(CYCLE_KEY, {"minuti": state["minuti"]})
            db.commit()
            return {**self.cycle_state(db), "passi": self.cycle_steps(db)}

    def mount_network_folders(self) -> None:
        """All'avvio: monta le cartelle di rete in background (un server spento non blocca Pinakes)."""
        from castarr import network_folders
        threading.Thread(target=lambda: network_folders.ensure_all(self.settings), daemon=True,
                         name="castarr-rete").start()

    def start_timer(self) -> None:
        with self.db() as db:
            self._last_cycle = float(db.get_json("ultimo_ciclo") or 0)
            end = float(db.get_json("ciclo_finito") or 0)
            minuti = self.cycle_state(db)["minuti"]
        # il prossimo giro si conta dalla fine dell'ultimo. Un giro interrotto (riavvio, aggiornamento del
        # container) si rifà poco dopo la ripartenza, invece di aspettare un intervallo intero.
        if self._last_cycle and end < self._last_cycle:
            end = time.time() - minuti * 60 + self.RESTART_DELAY
            print("Pinakes: l'ultimo ciclo è stato interrotto, lo rifaccio fra "
                  f"{self.RESTART_DELAY // 60} minuti", flush=True)
        self._cycle_end = end

        def tick():
            while True:
                try:
                    with self.db() as db:
                        st = self.cycle_state(db)
                    due = time.time() - self._cycle_end >= st["minuti"] * 60
                    if st["attivo"] and due and not getattr(self, "_cycle_running", False):
                        self._cycle_running = True      # niente doppioni mentre il giro aspetta in coda
                        try:
                            self.avvia_ciclo()
                        except Exception:
                            self._cycle_running = False
                            raise
                except Exception:  # noqa: BLE001 - il timer non deve morire
                    pass
                time.sleep(30)
        threading.Thread(target=tick, daemon=True, name="castarr-ciclo").start()

    # ------------------------------------------------------------------ libreria
    def _disk_label(self, path: str) -> str:
        """Su quale NAS sta un file: archivio (es. 412) o libreria principale."""
        from castarr import archivi
        return "archivio" if archivi.is_archive_path(self.settings, path) else "principale"

    def _sizes(self) -> dict:
        """Peso dei file per titolo e per NAS, calcolato in background e tenuto 15 minuti:
        {("serie"|"film", id): {"principale": byte, "archivio": byte}}."""
        state = getattr(self, "_sizes_state", None)
        if state is None:
            state = self._sizes_state = {"data": {}, "when": 0.0, "running": False}
        if not state["running"] and time.time() - state["when"] > 900:
            state["running"] = True

            def compute():
                out: dict = {}
                try:
                    with self.db() as db:
                        rows = [("serie", r[0], r[1]) for r in db.conn.execute(
                            "SELECT show_id, file_path FROM episodes WHERE file_path IS NOT NULL")]
                        rows += [("film", r[0], r[1]) for r in db.conn.execute(
                            "SELECT id, file_path FROM movies WHERE file_path IS NOT NULL")]
                    for tipo, rid, path in rows:
                        try:
                            size = os.stat(path).st_size
                        except OSError:
                            continue   # NAS spento o file sparito
                        d = out.setdefault((tipo, rid), {})
                        label = self._disk_label(path)
                        d[label] = d.get(label, 0) + size
                    state["data"] = out
                finally:
                    state["when"], state["running"] = time.time(), False
            threading.Thread(target=compute, daemon=True, name="castarr-pesi").start()
        return state["data"]

    def libreria(self, q) -> dict:
        with self.db() as db:
            nxt = library.next_releases(db)
            sizes = self._sizes()

            from castarr import categories

            def cat(tipo, row):
                c, why = categories.of(self.settings, tipo, row)
                return {"nome": c["nome"] if c else None, "perche": why, "scelta": row["category"]}

            def rule(kind, rid, row=None):
                c = categories.of(self.settings, kind, row)[0] if row is not None else None
                from castarr import regole
                return regole.summary(db, self.settings, kind, rid, c)
            counts = {r["show_id"]: r for r in db.conn.execute(
                "SELECT show_id, COUNT(*) AS tot, SUM(file_path IS NOT NULL OR id IN (SELECT episodio FROM episodio_film "
                "WHERE stato IN ('auto', 'confermato'))) AS su_disco, "
                "MAX(file_added_at) AS ultimo_file "
                "FROM episodes WHERE season > 0 GROUP BY show_id")}

            def recent(*dates):
                """La data più recente fra aggiunta e ultimo file arrivato: per ordinare la libreria."""
                return max((d for d in dates if d), default=None)
            serie = [{"id": s["id"], "titolo": s["title"], "titolo_locale": s["title_local"],
                      "regola": rule("serie", s["id"], s), "categoria": cat("serie", s),
                      "recente": recent(s["added_at"], counts[s["id"]]["ultimo_file"] if s["id"] in counts else None),
                      "spazio": sizes.get(("serie", s["id"])),
                      "anno": s["year"], "stato": s["status"], "monitorata": bool(s["monitored"]),
                      "cartella": s["path"], "poster": s["poster"],
                      "voto": s["rating"] if (s["rating"] or 0) > 0 else None, "eta": s["certification"],
                      "episodi": counts[s["id"]]["tot"] if s["id"] in counts else 0,
                      "su_disco": counts[s["id"]]["su_disco"] if s["id"] in counts else 0,
                      "prossima": nxt.get(("serie", s["id"]))}
                     for s in db.shows()]
            film = [{"id": m["id"], "titolo": m["title"], "titolo_locale": m["title_local"],
                     "regola": rule("film", m["id"], m), "visto": m["watched_at"], "categoria": cat("film", m),
                     "recente": recent(m["added_at"], m["file_added_at"]),
                     "spazio": sizes.get(("film", m["id"])),
                     "anno": m["year"], "uscita": m["released"], "monitorato": bool(m["monitored"]),
                     "cartella": m["path"], "file": m["file_path"], "lingua": m["file_lang"],
                     "poster": m["poster"], "prossima": nxt.get(("film", m["id"])),
                     "voto": m["rating"] if (m["rating"] or 0) > 0 else None, "eta": m["certification"]}
                    for m in db.movies()]
            from castarr import scaffali               # gli scaffali sotto i cataloghi (issue #60)
            ts, tf = scaffali.di(db, "serie"), scaffali.di(db, "film")
            for x in serie:
                x["scaffali"] = ts.get(str(x["id"]), [])
            for x in film:
                x["scaffali"] = tf.get(str(x["id"]), [])
            shelves = scaffali.elenco(db)
            # profilo di casa (issue #20): i «visti» sono i suoi, e a un bambino si mostra solo quello adatto
            from castarr import profili
            prof = profili.from_token(db, self.api_key, (q or {}).get("_profilo"))
            if prof:
                mine = profili.watched(db, prof["id"], "film")
                for f in film:
                    f["visto"] = mine.get(f["id"])
                serie = [x for x in serie if profili.allowed(prof, x["eta"])]
                film = [x for x in film if profili.allowed(prof, x["eta"])]
            return {"serie": serie, "film": film, "pesi_pronti": bool(sizes), "scaffali": shelves,
                    "categorie": [{"nome": c["nome"], "tipo": c["tipo"],
                                   # «Cartoni» nella Libreria: le categorie per animazione/anime
                                   "cartoni": bool({"animation", "anime"} & set(c.get("generi") or []))}
                                  for c in categories.all_categories(self.settings)]}

    def serie_dettaglio(self, show_id: int) -> dict:
        with self.db() as db:
            s = db.show(show_id)
            if not s:
                raise KeyError("serie")
            # lo stato di ogni episodio: su disco, uscito e non su disco, in uscita.
            # I plugin lo precisano (aggancio «serie.episodi»: es. quali episodi vuoi)
            # Un episodio che è un film della libreria (film_episodi) è «su disco» con il file del film.
            now = now_iso()
            links = film_episodi.for_show(db, show_id)
            eps = []
            for e in db.episodes(show_id):
                link = links.get(e["id"]) if not e["file_path"] else None
                film = link if link and link["stato"] in film_episodi.ATTIVI and link["file"] else None
                if e["file_path"] or film:
                    st = "su_disco"
                elif not e["first_aired"] or e["first_aired"] > now:
                    st = "in_uscita"
                else:
                    st = "non_su_disco"
                eps.append({"id": e["id"], "stagione": e["season"], "episodio": e["number"],
                            "titolo": e["title"], "uscita": e["first_aired"],
                            "file": e["file_path"] or (film["file"] if film else None),
                            "lingua": e["file_lang"], "stato": st, "errore": None})
                if film:
                    eps[-1]["film"] = {"id": film["film"], "titolo": film["titolo"], "anno": film["anno"]}
                elif link and link["stato"] == "proposto":
                    eps[-1]["proposta_film"] = {"id": link["film"], "titolo": link["titolo"], "anno": link["anno"]}
            from castarr.plugins import REG
            for fn in REG.hooks("serie.episodi"):          # fn(app, db, show_id, episodi): cambia stato ed errore
                try:
                    fn(self, db, show_id, eps)
                except Exception:  # noqa: BLE001
                    pass
            conti: dict = {}
            for e in eps:
                if e["stagione"] > 0:
                    conti[e["stato"]] = conti.get(e["stato"], 0) + 1
            return {"id": s["id"], "titolo": s["title"], "cartella": s["path"],
                    "monitorata": bool(s["monitored"]), "conclusa": library.finished(s),
                    "conti": conti, "episodi": eps}

    def monitora(self, data: dict) -> dict:
        tipo, rid, on = data["tipo"], int(data["id"]), bool(data["monitorato"])
        with self.db() as db:
            {"serie": db.set_show_monitored, "film": db.set_movie_monitored}[tipo](rid, on)
            db.commit()
        return {"ok": True}

    def rimuovi(self, data: dict) -> dict:
        """Toglie un titolo dalla libreria di Pinakes (i file restano dove sono)."""
        tipo, rid = data["tipo"], int(data["id"])
        with self.db() as db:
            if tipo == "serie":
                db.conn.execute("DELETE FROM episodes WHERE show_id = ?", (rid,))
                db.conn.execute("DELETE FROM shows WHERE id = ?", (rid,))
            else:
                db.conn.execute("DELETE FROM movies WHERE id = ?", (rid,))
            db.commit()
        return {"ok": True}

    # ------------------------------------------------------------------ import
    def importa(self, data: dict) -> dict:
        tipo, prova = data.get("tipo"), bool(data.get("prova"))
        s = self.settings

        # cartelle scelte nel pannello: [{"tipo": "serie"|"film", "percorso": "..."}];
        # senza, tutte le cartelle della libreria (Impostazioni → Libreria e Categorie)
        chosen = data.get("cartelle")
        if chosen is not None:
            if not chosen:
                raise KeyError("scegli almeno una cartella")
            roots_series = [c["percorso"] for c in chosen if c.get("tipo") == "serie"]
            roots_movies = [c["percorso"] for c in chosen if c.get("tipo") == "film"]
        else:
            roots_series, roots_movies = s.radici_serie(), s.radici_film()

        def run(job):
            with self.db() as db:
                if tipo == "scan":
                    reports = [(r, scanner.scan_shows(db, r)) for r in roots_series]
                    reports += [(r, scanner.scan_movies(db, r)) for r in roots_movies]
                    job.message = f"file riconosciuti: {sum(x.found for _, x in reports)}"
                    job.dettagli = {"per_cartella": [f"{r}: {x.found}" for r, x in reports]}
                    return
                trakt = self.meta(db)       # Trakt, altrimenti TMDB / TheTVDB
                step = lambda m: setattr(job, "message", m)  # noqa: E731
                if tipo == "arr":
                    r = arr_import.import_arr(db, trakt, s, data.get("sonarr"), data.get("radarr"),
                                              dry_run=prova, progress=step)
                    job.message = (f"serie {r.shows}, film {r.movies}, file episodi "
                                   f"{r.episode_files}, file film {r.movie_files}; non trovati "
                                   f"{len(r.not_found)}, numerazione diversa "
                                   f"{len(r.unmatched_episodes)}")
                    job.dettagli = asdict(r)
                else:
                    roots = ([("show", x) for x in roots_series] +
                             [("movie", x) for x in roots_movies])
                    r = folder_import.import_folders(db, trakt, s, roots, dry_run=prova,
                                                     progress=step)
                    job.message = (f"aggiunte {len(r.added)}, già note {r.known}, "
                                   f"non riconosciute {len(r.unrecognized)}")
                    job.dettagli = asdict(r)

        if tipo not in ("arr", "cartelle", "scan"):
            raise KeyError("tipo (arr|cartelle|scan)")
        label = {"arr": "import da Sonarr/Radarr", "cartelle": "import cartelle",
                 "scan": "scan libreria"}[tipo] + (" (prova)" if prova else "")
        return self.worker.submit("import", label, run).as_dict()

    def _browse_bases(self) -> list[str]:
        """Dove si può sfogliare: i dischi della libreria (es. /library, /archivio), la configurazione e le
        cartelle che aggiungono i plugin (aggancio «cartelle.sfoglia»). Mai il resto del sistema."""
        s = self.settings
        tops = []
        from castarr import archivi
        from castarr.plugins import REG
        extra = [p for fn in REG.hooks("cartelle.sfoglia") for p in (fn(s) or ())]
        for r in [*s.radici_serie(), *s.radici_film(), *archivi.roots(s), "/config", "/rete", *extra]:
            parts = Path(r).parts
            if len(parts) >= 2:
                tops.append(str(Path(*parts[:2])))
        return [b for b in dict.fromkeys(tops) if os.path.isdir(b)]

    def cartelle(self, q) -> dict:
        """Sfoglia le cartelle (e, con file=db, i database .db) per scegliere cosa importare."""
        bases = self._browse_bases()
        path = (q.get("percorso") or "").strip()
        roots = {str(Path(r)): t for t, rs in (("serie", self.settings.radici_serie()),
                                              ("film", self.settings.radici_film())) for r in rs}
        if not path:
            return {"percorso": "", "su": None, "cartelle": [{"nome": b, "percorso": b} for b in bases], "file": []}
        real = os.path.realpath(path)
        base = next((b for b in bases if real == os.path.realpath(b)
                     or real.startswith(os.path.realpath(b).rstrip(os.sep) + os.sep)), None)
        if base is None or not os.path.isdir(real):
            raise ValueError("cartella non consentita o non raggiungibile")
        dirs, files = [], []
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name.lower())
        except OSError as e:
            raise ValueError(f"non leggibile: {e}") from e
        for e in entries:
            if e.name.startswith("."):
                continue
            full = str(Path(path) / e.name)
            if e.is_dir():
                dirs.append({"nome": e.name, "percorso": full, "radice": roots.get(str(Path(full)))})
            elif q.get("file") == "db" and e.name.endswith(".db"):
                files.append({"nome": e.name, "percorso": full})
        up = None if os.path.realpath(path) == os.path.realpath(base) else str(Path(path).parent)
        return {"percorso": path, "su": up if up is not None else "", "radice": roots.get(str(Path(path))),
                "cartelle": dirs, "file": files}

    def lavoro(self, job_id: int) -> dict:
        job = self.worker.jobs.get(job_id)
        if not job:
            raise KeyError("lavoro")
        out = job.as_dict()
        out["dettagli"] = getattr(job, "dettagli", None)
        return out

    # ------------------------------------------------------------------ impostazioni
    def impostazioni(self, q) -> dict:
        from castarr.plugins import REG
        s = self.settings
        with self.db() as db:
            ciclo = self.cycle_state(db)
            password = auth.has_password(db)
        return {
            "chiave_api": self.api_key, "password": password,
            "lingua_mia": s.lingua_mia, "lingua_riserva": s.lingua_riserva, "formato": s.formato,
            "accelerazione": s.accelerazione, "cartelle_serie": s.radici_serie(),
            "cartelle_film": s.radici_film(),
            "categorie": [{"nome": c["nome"], "tipo": c["tipo"], "cartella": c["cartella"], "predefinita": bool(c.get("predefinita"))}
                          for c in s.categorie],
            "risoluzione_preferita": s.risoluzione_preferita, "risoluzione_max": s.risoluzione_max,
            "trakt": bool(s.trakt_client_id), "ciclo": ciclo,
            "metadati": metadata.capabilities(s),
            **{k: v for fn in REG.hooks("impostazioni.riepilogo") for k, v in (fn(s) or {}).items()},
        }

    def stamp(self) -> str:
        return now_iso()
