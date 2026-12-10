"""Plugin: quello che Pinakes non fa da solo arriva da pacchetti a parte.

Pinakes da solo gestisce la libreria: film, serie, fumetti e libri che hai, schede, lettura, player, Trakt e TMDB,
calendario e uscite. Tutto il resto (es. le fonti di ricerca, l'accesso con Google) è un plugin: ognuno nel suo
repository, che il gestore installa da GitHub (pubblico, o privato con un token).

Un plugin è un repository con, nella radice:

    plugin.json    {"id": "esempio", "nome": "Esempio", "versione": "1.0.0",
                    "descrizione": "...", "modulo": "pinakes_esempio",
                    "richiede": ["altro"],          # altri plugin che servono (si installano insieme)
                    "sostituisce": ["vecchio"],     # plugin che ora sono dentro questo: installandolo si tolgono
                    "pip": ["libreria>=1.0"],       # pacchetti Python (in plugins/_pip/<id>)
                    "apt": ["pacchetto"],           # pacchetti di sistema (li installa l'avvio del container)
                    "root": "pinakes_esempio.servizio",   # servizio che gira come root (installare il plugin lo permette, vedi sotto)
                    "pannello": "web/panel.js"}     # parte del pannello (facoltativa)
    pinakes_esempio/__init__.py   con   def register(pk): ...

`register(pk)` riceve il registro (`REG`) e aggancia quello che il plugin sa fare: voci delle impostazioni, rotte
dell'API, passi del ciclo, agganci con nome, tabelle del database. Un plugin può anche estendere il registro
(`pk.estendi`) con metodi suoi, che usano i plugin che lo richiedono.

Dove stanno: <cartella del database>/plugins/<id>/ (es. /config/plugins/esempio).

Servizi root (es. una rete privata che crea un'interfaccia): installare il plugin vuol dire permetterli
(Pinakes è uno strumento di casa: semplicità prima di tutto). Partono all'avvio del container e, per un plugin
installato dal pannello, subito: li prepara il piccolo servizio root di Pinakes (castarr/mounter.py, op «plugin»),
che li copia in una cartella di root prima di eseguirli. Il codice di un plugin con servizio root gira come root:
installa solo plugin di cui ti fidi.
"""

from __future__ import annotations

import importlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GITHUB = "https://api.github.com"
TOPIC = "pinakes-plugin"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
MAX_BYTES = 200 * 1024 * 1024


class PluginError(RuntimeError):
    pass


# ------------------------------------------------------------------ registro

@dataclass
class Registry:
    routes: dict[str, tuple] = field(default_factory=dict) # nome -> (plugin, handler(app, method, rest, body, q))
    route_perms: dict[str, dict] = field(default_factory=dict)  # nome -> {lettura, scrittura}: permessi (None = tutti)
    cycle: list = field(default_factory=list)              # (plugin, nome, fn(app, db, settings, notes, step), fase)
    side_jobs: list = field(default_factory=list)          # (plugin, nome, fn(app, job)): lavori a parte a ogni giro
    step_info: dict = field(default_factory=dict)          # (plugin, nome) -> cosa fa: per la pagina del ciclo
    on_start: list = field(default_factory=list)           # (plugin, fn(app))
    on_settings: list = field(default_factory=list)        # (plugin, fn(app, old, new, cambiati))
    menu: list = field(default_factory=list)               # (plugin, fn(app, db) -> dict)
    status: list = field(default_factory=list)             # (plugin, fn(app) -> dict)
    reading: dict[str, list] = field(default_factory=dict) # agganci delle letture: nome -> [fn]
    defaults: dict[str, Any] = field(default_factory=dict) # impostazioni dei plugin e il loro valore di base
    owners: dict[str, str] = field(default_factory=dict)   # impostazione -> plugin
    loaded: dict[str, dict] = field(default_factory=dict)  # id -> manifest (+ "errore")
    ext: dict[str, Any] = field(default_factory=dict)      # lo stato dei plugin che estendono il registro
    extensions: dict[str, tuple] = field(default_factory=dict)  # nome -> (plugin, fn): metodi aggiunti dai plugin
    _current: str = ""

    def __getattr__(self, name: str):
        ext = self.__dict__.get("extensions") or {}
        if name in ext:
            return ext[name][1]
        raise AttributeError(name)

    # --- usato dai plugin in register(pk) ---
    def estendi(self, name: str, fn) -> None:
        """Un metodo nuovo del registro (pk.<name>), per i plugin che richiedono questo."""
        if name in type(self).__dict__ or name in self.__dict__:
            raise PluginError(f"il registro ha già «{name}»")
        self.extensions[name] = (self._current, fn)

    def route(self, name: str, handler, lettura: str | None = "amministra", scrittura: str | None = "amministra") -> None:
        """/api/v1/<name>/...: handler(app, method, rest, body, q) -> (stato, risposta). Permessi: quello che serve
        per leggere (GET) e per cambiare; None = basta essere entrati."""
        self.routes[name] = (self._current, handler)
        self.route_perms[name] = {"lettura": lettura, "scrittura": scrittura}

    def cycle_step(self, nome: str, fn, descrizione: str = "", quando: str = "", attivo=None, fase: str = "cartelle") -> None:
        """Un passo del giro: fn(app, db, settings, notes, step). fase: «cartelle» (dopo la lettura delle cartelle)
        o «fine» (alla fine del giro). Per la pagina del ciclo (con il nome del plugin): descrizione = cosa fa,
        in una riga; quando = cosa serve perché faccia qualcosa; attivo(app, db) -> bool = se oggi fa qualcosa."""
        self.cycle.append((self._current, nome, fn, fase))
        self.step_info[(self._current, nome)] = {"cosa": descrizione, "quando": quando, "attivo": attivo}

    def side_job(self, nome: str, fn, descrizione: str = "", quando: str = "", attivo=None) -> None:
        """Un lavoro a parte che parte con ogni giro (corsia sua: non rallenta il giro). Come cycle_step per la pagina."""
        self.side_jobs.append((self._current, nome, fn))
        self.step_info[(self._current, nome)] = {"cosa": descrizione, "quando": quando, "attivo": attivo}

    def at_start(self, fn) -> None:
        self.on_start.append((self._current, fn))

    def settings_saved(self, fn) -> None:
        """fn(app, prima, dopo, nomi_cambiati) dopo un salvataggio delle impostazioni; un dict ritornato si
        aggiunge alla risposta (es. cosa ha ricontrollato il plugin)."""
        self.on_settings.append((self._current, fn))

    def menu_info(self, fn) -> None:
        self.menu.append((self._current, fn))

    def status_info(self, fn) -> None:
        self.status.append((self._current, fn))

    def reading_hook(self, name: str, fn) -> None:
        self.reading.setdefault(name, []).append(fn)

    def hook(self, name: str, fn) -> None:
        """Un aggancio con nome, di Pinakes (es. «db.schema», «titolo.scheda») o fra plugin."""
        self.reading.setdefault(name, []).append(fn)

    def setting(self, name: str, group: str, kind: str, label: str, extra: dict | None = None, *,
                default=None, aiuto: str | None = None, avanzata: bool = False, segreto: bool = False,
                nascosta: bool = False) -> None:
        """Una voce delle impostazioni del plugin: il valore sta nel file di configurazione o nel pannello come le altre.
        nascosta: si cambia dal pannello (es. un interruttore in una scheda) ma non compare fra i campi."""
        from castarr import settings_store
        self.defaults[name] = default
        self.owners[name] = self._current
        settings_store.SCHEMA[name] = (group, kind, label, extra or {})
        if nascosta:
            settings_store.NASCOSTE.add(name)
        if aiuto:
            settings_store.AIUTO[name] = aiuto
        if avanzata:
            settings_store.AVANZATE.add(name)
        if segreto:
            settings_store.SECRET_FIELDS.add(name)

    # --- usato da Pinakes ---
    def hooks(self, name: str) -> list:
        return list(self.reading.get(name, ()))


REG = Registry()


def reset() -> None:
    """Solo per i test: un registro vuoto (le voci delle impostazioni aggiunte dai plugin se ne vanno)."""
    from castarr import settings_store
    for name in REG.owners:
        settings_store.SCHEMA.pop(name, None)
        settings_store.AIUTO.pop(name, None)
        settings_store.AVANZATE.discard(name)
        settings_store.SECRET_FIELDS.discard(name)
        settings_store.NASCOSTE.discard(name)
        settings_store.SEGNAPOSTO.pop(name, None)
    REG.__init__()          # sul posto: chi ha già importato REG vede il registro nuovo


def register_module(pid: str, module, manifest: dict | None = None) -> None:
    """Aggancia un modulo già importato (anche nei test, senza installare niente)."""
    REG._current = pid
    try:
        module.register(REG)
    finally:
        REG._current = ""
    REG.loaded[pid] = {**(manifest or {"id": pid, "nome": pid}), "errore": None}


# ------------------------------------------------------------------ cartelle

def folder(settings) -> Path:
    env = os.environ.get("PINAKES_PLUGIN_DIR")
    if env:
        return Path(env)
    return Path(settings.database).resolve().parent / "plugins"


def dati(settings, pid: str | None = None) -> Path:
    """La cartella dei dati di un plugin (file suoi, anche grandi): /config/dati/<id>, accanto al database. Sta dentro
    /config, che il container ha sempre: un plugin si installa dal pannello senza toccare il compose. Senza id: la
    cartella che le contiene tutte."""
    base = Path(settings.database).resolve().parent / "dati"
    return base / pid if pid else base


def image_folder() -> Path:
    """I plugin messi nell'immagine Docker alla build (python -m castarr.plugins immagine): sola lettura; quelli
    installati dal pannello nella cartella dei plugin hanno la precedenza (aggiornamenti)."""
    return Path(os.environ.get("PINAKES_PLUGIN_IMMAGINE") or "/opt/pinakes/plugins")


def pip_dir(settings, pid: str) -> Path:
    return folder(settings) / "_pip" / pid


def _pip_of(m: dict) -> Path:
    return Path(m["cartella"]).parent / "_pip" / m["id"]


def manifest(path: Path) -> dict:
    try:
        m = json.loads((path / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PluginError(f"plugin.json mancante o non valido ({e})") from e
    if not isinstance(m, dict) or not ID_RE.match(str(m.get("id") or "")) or not m.get("modulo"):
        raise PluginError("plugin.json: servono id (minuscole, numeri, - e _) e modulo")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$", str(m["modulo"])):
        raise PluginError("plugin.json: modulo non valido")
    for k in ("richiede", "sostituisce", "pip", "apt"):
        if not isinstance(m.get(k, []), list):
            raise PluginError(f"plugin.json: {k} deve essere una lista")
    return m


def installed(settings) -> dict[str, dict]:
    """id -> manifest dei plugin nella cartella, con da dove vengono."""
    out = {}
    user = folder(settings)
    image = image_folder()
    for base in ([image] if image.resolve() != user.resolve() else []) + [user]:
        if not base.is_dir():
            continue
        for p in sorted(base.iterdir()):
            if not p.is_dir() or p.name.startswith((".", "_")):
                continue
            try:
                m = manifest(p)
            except PluginError as e:
                out[p.name] = {"id": p.name, "nome": p.name, "errore": str(e), "cartella": str(p)}
                continue
            origin = {}
            try:
                origin = json.loads((p / ".origine.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            out[m["id"]] = {**m, "origine": origin, "cartella": str(p), "immagine": base == image and base != user}
    return out


def replaced(have: dict[str, dict]) -> dict[str, str]:
    """id -> il plugin che ora lo contiene («sostituisce» nel suo plugin.json): due plugin diventati uno."""
    return {old: pid for pid, m in have.items() if not m.get("errore")
            for old in m.get("sostituisce") or () if old != pid}


def prune_replaced(settings) -> list[str]:
    """Toglie i plugin installati che un altro plugin installato ora contiene: farebbero le stesse cose due volte.
    Quelli dell'immagine Docker restano (si tolgono dalla build), ma non si caricano."""
    have = installed(settings)
    gone = []
    for old in replaced(have):
        m = have.get(old)
        if not m or m.get("immagine"):
            continue
        shutil.rmtree(m["cartella"], ignore_errors=True)
        shutil.rmtree(pip_dir(settings, old), ignore_errors=True)
        _forget_update(settings, old)
        if old in REG.loaded:
            RESTART.add(old)
        gone.append(old)
    return gone


def _order(found: dict[str, dict]) -> list[str]:
    """Prima i plugin richiesti dagli altri."""
    done: list[str] = []
    rep = replaced(found)

    def visit(pid, stack=()):
        if pid in done or pid not in found or pid in stack:
            return
        for dep in found[pid].get("richiede") or ():
            visit(rep.get(dep, dep), (*stack, pid))
        done.append(pid)
    for pid in sorted(found):
        visit(pid)
    return done


def load_all(settings) -> dict[str, dict]:
    """All'avvio: importa i plugin installati e li aggancia. Un plugin rotto non ferma Pinakes."""
    try:
        prune_replaced(settings)
    except OSError as e:
        print(f"Pinakes: plugin sostituiti non tolti: {e}", flush=True)
    found = installed(settings)
    rep = replaced(found)
    for pid in _order(found):
        m = found[pid]
        if pid in REG.loaded and not REG.loaded[pid].get("errore"):
            continue
        if pid in rep:             # rimasto nell'immagine Docker: lo fa già il plugin che lo contiene
            continue
        if m.get("errore"):
            REG.loaded[pid] = m
            continue
        missing = [d for d in m.get("richiede") or () if d not in found and d not in rep]
        if missing:
            REG.loaded[pid] = {**m, "errore": "manca il plugin " + ", ".join(missing)}
            continue
        for p in (_pip_of(m), Path(m["cartella"])):
            if p.is_dir() and str(p) not in sys.path:
                sys.path.insert(0, str(p))
        try:
            module = importlib.import_module(m["modulo"])
            register_module(pid, module, m)
            print(f"Pinakes: plugin «{m.get('nome') or pid}» {m.get('versione') or ''} caricato", flush=True)
        except Exception as e:  # noqa: BLE001 - un plugin rotto non deve fermare Pinakes
            REG.loaded[pid] = {**m, "errore": f"{type(e).__name__}: {e}"}
            print(f"Pinakes: plugin «{pid}» non caricato: {e}", flush=True)
    return REG.loaded


# ------------------------------------------------------------------ GitHub

def _norm_source(s: str) -> str:
    s = str(s or "").strip()
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", s).strip("/")
    s = re.sub(r"\.git$", "", s)
    if not re.match(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", s) or any(p in (".", "..") for p in s.split("/")):
        raise PluginError(f"sorgente non valida: «{s}» (scrivi utente, utente/repository o utente/repository/cartella)")
    return s


def _split(repo: str) -> tuple[str, str]:
    """«utente/repo/plugins/esempio» -> ("utente/repo", "plugins/esempio"): un plugin in una cartella di un repository."""
    parts = repo.split("/")
    return "/".join(parts[:2]), "/".join(parts[2:])


def token(settings) -> str | None:
    """Il token GitHub predefinito per i repository privati: dalle impostazioni o, nel compose, PINAKES_PLUGIN_TOKEN."""
    return getattr(settings, "plugin_token", None) or os.environ.get("PINAKES_PLUGIN_TOKEN") or None


def tokens(settings) -> dict[str, str]:
    """Issue #74: un token vede solo i repository privati del suo proprietario (utente o organizzazione), quindi
    uno per proprietario: {proprietario in minuscolo: token}; "" è il predefinito, per tutti gli altri."""
    out = {str(k).strip().lower(): str(v).strip() for k, v in (getattr(settings, "plugin_token_per", None) or {}).items()
           if str(k).strip() and str(v or "").strip()}
    if token(settings):
        out[""] = token(settings)
    return out


def sources(settings) -> list[str]:
    """Da dove prendere i plugin: le sorgenti aggiunte e, per chi aveva salvato solo un token (prima delle sorgenti
    con token), anche il proprietario di ogni token. Un proprietario con un token è sempre una sorgente."""
    out = [str(x) for x in (getattr(settings, "plugin_sorgenti", ()) or ()) if str(x).strip()]
    have = {owner_of(x) for x in out}
    out += sorted(k for k in tokens(settings) if k and k not in have)
    return out


def owner_of(repo: str) -> str:
    """Il proprietario di «utente/repo[/cartella]» o di «utente»."""
    return str(repo or "").split("/")[0].strip().lower()


def parse_entry(entry: str) -> tuple[str, str | None]:
    """«https://github.com/utente/repo@v1.2» -> ("utente/repo", "v1.2"); un id («vpn») resta com'è.
    Un plugin in una cartella: «utente/repo/plugins/esempio@main» o «https://github.com/utente/repo/tree/main/plugins/esempio»."""
    e = str(entry or "").strip()
    ref = None
    t = re.search(r"/tree/([A-Za-z0-9_.\-]+)(/[A-Za-z0-9_.\-/]*)?$", e)
    m = re.search(r"(?:@|#)([A-Za-z0-9_.\-/]+)$", e)
    if t:
        ref, e = t.group(1), e[:t.start()] + (t.group(2) or "").rstrip("/")
    elif m and "/" in e[:m.start()].replace("https://", "").replace("http://", ""):
        ref, e = m.group(1), e[:m.start()]
    return (_norm_source(e) if "/" in e else e.lower()), ref


def wanted(settings) -> list[str]:
    """I plugin da avere sempre: plugin_installa nelle impostazioni più PINAKES_PLUGINS del compose (o del
    Dockerfile), separati da virgole o spazi. Ognuno è un id (cercato nelle sorgenti) o un repository GitHub."""
    env = os.environ.get("PINAKES_PLUGINS", "").replace(",", " ").split()
    out: list[str] = []
    for x in [*(getattr(settings, "plugin_installa", ()) or ()), *env]:
        x = str(x).strip()
        if x and x not in out:
            out.append(x)
    return out


class GitHub:
    def __init__(self, token: str | None = None, http=None, tokens: dict | None = None):
        from castarr.net import Http
        self.tokens = {k: v for k, v in (tokens or {}).items() if v}
        if (token or "").strip():
            self.tokens.setdefault("", token.strip())
        self.http = http or Http(timeout=60)

    @property
    def token(self) -> str | None:
        return self.tokens.get("")

    def token_for(self, owner: str | None) -> str | None:
        """Il token del proprietario, se c'è; se no il predefinito."""
        return self.tokens.get((owner or "").lower()) or self.tokens.get("")

    def _headers(self, raw: bool = False, owner: str | None = None) -> dict:
        h = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28"}
        tok = self.token_for(owner)
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        return h

    def get(self, path: str, raw: bool = False, owner: str | None = None):
        if owner is None:
            m = re.match(r"/(?:repos|users)/([^/?]+)", path)
            owner = m.group(1).lower() if m else ""
        tok = self.token_for(owner)
        r = self.http.get(GITHUB + path, headers=self._headers(raw, owner))
        who = f"«{owner}»" if owner else "il proprietario"
        if r.status == 404:
            raise PluginError("non trovato su GitHub" + ("" if tok else f" (se è privato serve un token di {who})"))
        if r.status in (401, 403):
            raise PluginError(f"GitHub rifiuta l'accesso: controlla il token di {who}" if tok
                              else f"GitHub rifiuta l'accesso (limite di richieste o repository privato: serve un token di {who})")
        if r.status >= 400:
            raise PluginError(f"GitHub: errore {r.status}")
        return r.body if raw else r.json()

    def repos(self, source: str) -> list[str]:
        """I repository di una sorgente: «utente/repo» è uno solo; «utente» sono i suoi con il tema pinakes-plugin."""
        source = _norm_source(source)
        if source.count("/") > 1:
            return [source]
        if "/" in source:          # un repository: il plugin, o i plugin nella sua cartella plugins/
            try:
                got = self.get(f"/repos/{source}/contents/plugins")
            except PluginError:
                return [source]
            dirs = [f"{source}/plugins/{x['name']}" for x in got if isinstance(x, dict) and x.get("type") == "dir"]
            return sorted(dirs) or [source]
        out: list[str] = []
        if self.token_for(source):   # anche i privati: quelli che il token vede, di quell'utente o organizzazione
            for page in range(1, 6):
                got = self.get(f"/user/repos?per_page=100&page={page}&affiliation=owner,collaborator,organization_member",
                               owner=source.lower())
                out += [r["full_name"] for r in got if r["owner"]["login"].lower() == source.lower()
                        and TOPIC in (r.get("topics") or [])]
                if len(got) < 100:
                    break
        if not out:
            for page in range(1, 6):
                got = self.get(f"/users/{source}/repos?per_page=100&page={page}")
                out += [r["full_name"] for r in got if TOPIC in (r.get("topics") or [])]
                if len(got) < 100:
                    break
        # un repository con più plugin li ha in plugins/<id>
        return sorted({x for repo in set(out) for x in self.repos(repo)})

    def manifest(self, repo: str, ref: str | None = None) -> dict:
        base, sub = _split(repo)
        body = self.get(f"/repos/{base}/contents/{sub + '/' if sub else ''}plugin.json" + (f"?ref={ref}" if ref else ""),
                        raw=True)
        try:
            m = json.loads(body)
        except ValueError as e:
            raise PluginError(f"{repo}: plugin.json non valido") from e
        if not isinstance(m, dict) or not ID_RE.match(str(m.get("id") or "")):
            raise PluginError(f"{repo}: plugin.json senza id valido")
        return m

    def head(self, repo: str, ref: str | None = None) -> str:
        return self.get(f"/repos/{_split(repo)[0]}/commits/{ref or 'HEAD'}")["sha"]

    def tarball(self, repo: str, sha: str) -> bytes:
        r = self.http.get(f"{GITHUB}/repos/{_split(repo)[0]}/tarball/{sha}", headers=self._headers(owner=owner_of(repo)))
        if r.status >= 400:
            raise PluginError(f"{repo}: archivio non ricevuto ({r.status})")
        if len(r.body) > MAX_BYTES:
            raise PluginError(f"{repo}: troppo grande")
        return r.body


def _update_source(have: dict | None, item: dict | None) -> str | None:
    """Da dove aggiornare: il repository (e il ramo o tag) dell'installazione, altrimenti quello del catalogo."""
    o = (have or {}).get("origine") or {}
    if o.get("repo"):
        return o["repo"] + (f"@{o['ref']}" if o.get("ref") else "")
    return (item or {}).get("repo")


def catalog(settings, gh: GitHub | None = None) -> dict:
    """Cosa offrono le sorgenti configurate, accanto a cosa è installato."""
    gh = gh or GitHub(tokens=tokens(settings))
    have = installed(settings)
    items, errors = {}, []
    for src in sources(settings):
        try:
            for repo in gh.repos(src):
                try:
                    m = gh.manifest(repo)
                except PluginError as e:
                    errors.append(f"{repo}: {e}")
                    continue
                items.setdefault(m["id"], {**{k: m.get(k) for k in ("id", "nome", "versione", "descrizione", "richiede",
                                                                    "sostituisce")},
                                           "repo": repo})
        except PluginError as e:
            errors.append(f"{src}: {e}")
    out = []
    upd = {u["id"]: u for u in pending_updates(settings)}
    rep = replaced({**items, **have})
    for pid in sorted(set(items) | set(have)):
        if pid in rep:             # è dentro un altro plugin: non si installa più da solo
            continue
        it, h = items.get(pid), have.get(pid)
        u = upd.get(pid)
        loaded = REG.loaded.get(pid) or {}
        out.append({"id": pid, "nome": (it or h or {}).get("nome") or pid,
                    "descrizione": (it or h or {}).get("descrizione") or "",
                    "repo": (it or {}).get("repo") or ((h or {}).get("origine") or {}).get("repo"),
                    "disponibile": (u or it or {}).get("disponibile" if u else "versione"),
                    "installato": (h or {}).get("versione") if h else None,
                    "da_dove": (u or {}).get("repo") or ((h or {}).get("origine") or {}).get("repo") or (it or {}).get("repo"),
                    "richiede": (it or h or {}).get("richiede") or [],
                    "sostituisce": (it or h or {}).get("sostituisce") or [],
                    "attivo": bool(loaded) and not loaded.get("errore"),
                    "errore": (h or {}).get("errore") or loaded.get("errore"),
                    "da_riavviare": pid in RESTART,
                    "immagine": bool((h or {}).get("immagine")),
                    "aggiornabile": bool(h and (u or (it and newer(it.get("versione"), h.get("versione"))))),
                    "repo_aggiornamento": (u or {}).get("repo") or _update_source(h, it)})
    last = saved_updates(settings)
    return {"plugin": out, "errori": errors, "sorgenti": sources(settings),
            "controllo": {"quando": last.get("quando"), "errori": last.get("errori") or []},
            "token": bool(token(settings)), "sempre": wanted(settings),
            # issue #74: i proprietari dei plugin (sorgenti e installati) e quali hanno un token
            "proprietari": owners(settings, items, have), "con_token": sorted(k for k in tokens(settings) if k),
            "sempre_compose": os.environ.get("PINAKES_PLUGINS", "").replace(",", " ").split(),
            "sempre_impostazioni": list(getattr(settings, "plugin_installa", ()) or ())}


# ------------------------------------------------------------------ aggiornamenti dai repository
UPDATES = ".aggiornamenti.json"      # nella cartella dei plugin: l'ultimo controllo e le versioni già segnalate
CHECK_EVERY = 24 * 3600


def version_key(v) -> tuple:
    """«2.0.10» -> (2, 0, 10): le versioni si confrontano a numeri, non a lettere."""
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def newer(available, have) -> bool:
    """Se la versione nel repository è più nuova di quella installata."""
    if not available:
        return False
    a, b = version_key(available), version_key(have)
    return a > b if a and b else str(available) != str(have or "")


def saved_updates(settings) -> dict:
    """L'ultimo controllo: {"quando", "aggiornabili": [...], "errori": [...], "avvisati": {id: versione}}."""
    try:
        d = json.loads((folder(settings) / UPDATES).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_updates(settings, data: dict) -> None:
    base = folder(settings)
    base.mkdir(parents=True, exist_ok=True)
    (base / UPDATES).write_text(json.dumps(data), encoding="utf-8")


def pending_updates(settings) -> list[dict]:
    """Gli aggiornamenti trovati dall'ultimo controllo e non ancora installati (senza chiamare GitHub)."""
    have = installed(settings)
    return [u for u in saved_updates(settings).get("aggiornabili") or ()
            if u.get("id") in have and newer(u.get("disponibile"), have[u["id"]].get("versione"))]


def check_due(settings, now: float | None = None) -> bool:
    return (now or time.time()) - float(saved_updates(settings).get("quando") or 0) >= CHECK_EVERY


def check_updates(settings, gh: GitHub | None = None, now: float | None = None) -> dict:
    """Chiede al repository di ogni plugin installato la sua versione (allo stesso ramo o tag dell'installazione).
    «nuovi» sono quelli mai segnalati prima: l'avviso parte una volta sola per versione."""
    gh = gh or GitHub(tokens=tokens(settings))
    old = saved_updates(settings)
    told = dict(old.get("avvisati") or {})
    found, errors = [], []
    for pid, m in installed(settings).items():
        o = m.get("origine") or {}
        repo, ref = o.get("repo"), o.get("ref")
        if not repo or m.get("errore") and not m.get("versione"):
            continue                     # dall'immagine o copiato a mano: non si sa da dove aggiornarlo
        try:
            remote = gh.manifest(repo, ref)
        except PluginError as e:
            errors.append(f"{m.get('nome') or pid}: {e}")
            continue
        if remote.get("id") == pid and newer(remote.get("versione"), m.get("versione")):
            found.append({"id": pid, "nome": m.get("nome") or pid, "installato": m.get("versione"),
                          "disponibile": remote.get("versione"), "repo": repo + (f"@{ref}" if ref else "")})
    fresh = [u for u in found if told.get(u["id"]) != u["disponibile"]]
    told.update({u["id"]: u["disponibile"] for u in found})
    data = {"quando": now or time.time(), "aggiornabili": found, "errori": errors, "avvisati": told}
    _save_updates(settings, data)
    return {**data, "nuovi": fresh}


def _forget_update(settings, pid: str) -> None:
    d = saved_updates(settings)
    if any(u.get("id") == pid for u in d.get("aggiornabili") or ()):
        d["aggiornabili"] = [u for u in d["aggiornabili"] if u.get("id") != pid]
        _save_updates(settings, d)


def update_all(settings, gh: GitHub | None = None, pip_runner=subprocess.run) -> list[dict]:
    """Installa tutti gli aggiornamenti trovati, prima quelli richiesti dagli altri."""
    gh = gh or GitHub(tokens=tokens(settings))
    todo = {u["id"]: u for u in pending_updates(settings)}
    have = installed(settings)
    out = []
    for pid in _order({k: have.get(k) or {} for k in todo}):
        repo, ref = parse_entry(todo[pid]["repo"])
        out.append(install(settings, repo, gh, ref=ref, pip_runner=pip_runner))
    return out


def owners(settings, items: dict | None = None, have: dict | None = None) -> list[str]:
    """I proprietari GitHub dei plugin: delle sorgenti, dei plugin trovati e di quelli installati."""
    out = {owner_of(s) for s in sources(settings)}
    out |= {owner_of(it.get("repo")) for it in (items or {}).values()}
    out |= {owner_of((m.get("origine") or {}).get("repo")) for m in (have or {}).values()}
    out |= {k for k in tokens(settings) if k}
    return sorted(x for x in out if x)


RESTART: set[str] = set()       # plugin cambiati: si attivano (o spariscono) al prossimo riavvio
_LOCK = threading.Lock()


def _safe_extract(blob: bytes, dest: Path, sub: str = "") -> Path:
    """Estrae l'archivio di GitHub (una cartella in cima) senza uscire da dest; con sub, solo quella cartella."""
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        members = tf.getmembers()
        tops = {m.name.split("/", 1)[0] for m in members}
        if len(tops) != 1:
            raise PluginError("archivio inatteso")
        top = next(iter(tops))
        if sub:
            pre = f"{top}/{sub.strip('/')}"
            members = [m for m in members if m.name == pre or m.name.startswith(pre + "/")]
            if not members:
                raise PluginError(f"cartella «{sub}» non trovata nel repository")
        for m in members:
            target = (dest / m.name).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep) and target != dest.resolve():
                raise PluginError("archivio con percorsi non validi")
            if m.issym() or m.islnk() or m.isdev():
                raise PluginError("archivio con collegamenti: non lo installo")
        try:
            tf.extractall(dest, members=members, filter="data")
        except TypeError:          # Python senza filtri di estrazione
            tf.extractall(dest, members=members)
    return dest / top / sub.strip("/") if sub else dest / top


def pip_install(settings, pid: str, reqs: list[str], runner=subprocess.run) -> None:
    if not reqs:
        return
    target = pip_dir(settings, pid)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    r = runner([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                "--target", str(target), *reqs], capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise PluginError("pip: " + ((r.stderr or r.stdout or "").strip().splitlines() or ["errore"])[-1][:300])


def install(settings, repo: str, gh: GitHub | None = None, ref: str | None = None, pip_runner=subprocess.run,
            deps: bool = True, _seen: set | None = None) -> dict:
    """Prende e installa (o aggiorna) un plugin da un repository GitHub. Con deps, anche quelli che richiede."""
    gh = gh or GitHub(tokens=tokens(settings))
    repo = _norm_source(repo)
    if "/" not in repo:
        raise PluginError("scrivi utente/repository")
    with _LOCK:
        sha = gh.head(repo, ref)
        base = folder(settings)
        base.mkdir(parents=True, exist_ok=True)
        tmp = base / f".tmp-{int(time.time() * 1000)}"
        tmp.mkdir()
        try:
            src = _safe_extract(gh.tarball(repo, sha), tmp, _split(repo)[1])
            m = manifest(src)
            pid = m["id"]
            pip_install(settings, pid, [str(x) for x in m.get("pip") or ()], pip_runner)
            (src / ".origine.json").write_text(json.dumps({"repo": repo, "sha": sha, "ref": ref,
                                                           "installato": time.strftime("%Y-%m-%dT%H:%M:%S")}),
                                               encoding="utf-8")
            dest = base / pid
            old = base / f".old-{pid}"
            if old.exists():
                shutil.rmtree(old)
            if dest.exists():
                dest.rename(old)
            src.rename(dest)
            if old.exists():
                shutil.rmtree(old, ignore_errors=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    RESTART.add(pid)
    _forget_update(settings, pid)
    if m.get("sostituisce"):
        prune_replaced(settings)
    out = {"id": pid, "nome": m.get("nome") or pid, "versione": m.get("versione"), "repo": repo, "sha": sha,
           "dipendenze": []}
    if deps:
        _seen = (_seen or set()) | {pid}
        have = installed(settings)
        for dep in m.get("richiede") or ():
            if dep in have or dep in _seen or dep in replaced(have):
                continue
            dep_repo = _sibling(gh, repo, dep, ref) or _find_repo(settings, gh, dep, near=owner_of(repo))
            if not dep_repo:
                raise PluginError(f"«{pid}» richiede il plugin «{dep}», che non trovo nelle sorgenti dei plugin "
                                  f"né presso {owner_of(repo)} (es. {owner_of(repo)}/pinakes-{dep}): installalo prima da indirizzo")
            out["dipendenze"].append(install(settings, dep_repo, gh, pip_runner=pip_runner, _seen=_seen)["id"])
    return out


def _sibling(gh: GitHub, repo: str, pid: str, ref: str | None = None) -> str | None:
    """Un plugin richiesto accanto a quello che si installa: «utente/repo/plugins/<id>» nello stesso repository."""
    base, sub = _split(repo)
    if not sub:
        return None
    cand = f"{base}/{sub.rsplit('/', 1)[0] + '/' if '/' in sub else ''}{pid}"
    try:
        return cand if gh.manifest(cand, ref).get("id") == pid else None
    except PluginError:
        return None


def _find_repo(settings, gh: GitHub, pid: str, near: str | None = None) -> str | None:
    """Dove sta il plugin `pid`: nelle sorgenti configurate e, per un plugin richiesto (come npm), anche presso il
    proprietario di chi lo richiede: il suo repository «pinakes-<id>» e i suoi repository di plugin (#61)."""
    where = sources(settings)
    if near:
        where += [f"{near}/pinakes-{pid}", near]
    for src in where:
        try:
            for repo in gh.repos(src):
                try:
                    if gh.manifest(repo)["id"] == pid:
                        return repo
                except PluginError:
                    continue
        except PluginError:
            continue
    return None


def install_by_id(settings, pid: str, gh: GitHub | None = None, pip_runner=subprocess.run) -> dict:
    gh = gh or GitHub(tokens=tokens(settings))
    repo = _find_repo(settings, gh, pid)
    if not repo:
        raise PluginError(f"il plugin «{pid}» non c'è nelle sorgenti configurate")
    return install(settings, repo, gh, pip_runner=pip_runner)


def remove(settings, pid: str) -> None:
    if not ID_RE.match(pid):
        raise PluginError("id non valido")
    have = installed(settings)
    if pid not in have:
        raise PluginError("plugin non installato")
    if have[pid].get("immagine"):
        raise PluginError("è nell'immagine Docker: si toglie da PINAKES_PLUGINS della build")
    gives = {pid, *(have[pid].get("sostituisce") or ())}
    needed = [o for o, m in have.items() if o != pid and gives & set(m.get("richiede") or ())]
    if needed:
        raise PluginError(f"serve a {', '.join(needed)}: togli prima quelli")
    shutil.rmtree(folder(settings) / pid)
    shutil.rmtree(pip_dir(settings, pid), ignore_errors=True)
    RESTART.add(pid)


def hot_load(settings, pid: str) -> str | None:
    """Un plugin appena installato (mai caricato prima): si aggancia subito. Se era già caricato serve il riavvio."""
    if pid in REG.loaded and not REG.loaded[pid].get("errore"):
        return "riavvia Pinakes per usare la versione nuova"
    REG.loaded.pop(pid, None)
    load_all(settings)
    st = REG.loaded.get(pid) or {}
    if st.get("errore"):
        return st["errore"]
    RESTART.discard(pid)
    m = installed(settings).get(pid) or {}
    if m.get("apt") or m.get("root"):
        r = root_call({"op": "plugin", "cartella": m["cartella"]}, timeout=900)
        if not r.get("ok"):
            return f"riavvia il container: {r.get('messaggio') or 'pacchetti di sistema o servizio root non preparati'}"
    return None


def root_call(req: dict, timeout: float = 60) -> dict:
    """Una richiesta al servizio root di Pinakes (castarr/mounter.py): fuori da Docker non c'è."""
    from castarr import network_folders
    return network_folders._call(req, timeout=timeout)


def auto_install(settings, gh: GitHub | None = None, pip_runner=subprocess.run) -> list[str]:
    """I plugin chiesti (plugin_installa, PINAKES_PLUGINS) che mancano si installano da soli all'avvio del container."""
    gh = gh or GitHub(tokens=tokens(settings))
    out = []
    for entry in wanted(settings):
        have = installed(settings)
        try:
            what, ref = parse_entry(entry)
            if "/" in what:
                if any(((m.get("origine") or {}).get("repo") or "").lower() == what.lower() for m in have.values()):
                    continue
                r = install(settings, what, gh, ref=ref, pip_runner=pip_runner)
            else:
                if what in have:
                    continue
                r = install_by_id(settings, what, gh, pip_runner)
            out.append(r["id"])
            print(f"Pinakes: plugin «{r['nome']}» {r.get('versione') or ''} installato da {r['repo']}", flush=True)
        except PluginError as e:
            print(f"Pinakes: plugin «{entry}» non installato: {e}", flush=True)
    return out


# ------------------------------------------------------------------ avvio del container (root)

def install_apt(have: dict, run=subprocess.run, clean: bool = False) -> bool:
    """I pacchetti di sistema che i plugin chiedono (apt), se mancano."""
    apt = sorted({p for m in have.values() if not m.get("errore") for p in m.get("apt") or ()
                  if re.match(r"^[a-z0-9][a-z0-9+.-]+$", str(p))})
    missing = [p for p in apt if run(["dpkg", "-s", p], capture_output=True).returncode != 0]
    if not missing:
        return True
    print(f"Pinakes: plugin, installo i pacchetti di sistema: {' '.join(missing)}", flush=True)
    r = run(["sh", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
             "--no-install-recommends " + " ".join(missing) + (" && rm -rf /var/lib/apt/lists/*" if clean else "")],
            check=False)
    if getattr(r, "returncode", 0) != 0:
        print("Pinakes: plugin, pacchetti di sistema non installati", flush=True)
        return False
    return True


def build_image(entries: list[str], run=subprocess.run) -> int:
    """Alla build dell'immagine (Dockerfile, --build-arg PINAKES_PLUGINS): i plugin, le loro librerie e i
    pacchetti di sistema dentro l'immagine, in image_folder(). Il token dei repository privati arriva da un
    secret della build, mai da un ARG (resterebbe nella storia dell'immagine)."""
    import tempfile

    from castarr.config import Settings
    if not entries:
        return 0
    os.environ["PINAKES_PLUGIN_DIR"] = str(image_folder())
    try:
        repos = [parse_entry(e)[0] for e in entries]
        owners = sorted({_split(r)[0] if r.count("/") > 1 else r.split("/")[0]     # per trovare i plugin richiesti
                         for r in repos if "/" in r})                              # (un plugin che ne richiede un altro)
        settings = Settings(database=str(Path(tempfile.mkdtemp()) / "build.db")).with_ext(
            plugin_installa=list(entries), plugin_sorgenti=owners)
        auto_install(settings)
        have = installed(settings)
        missing = [e for e, r in zip(entries, repos) if not any(
            pid == r or ((m.get("origine") or {}).get("repo") or "").lower() == r.lower() for pid, m in have.items())]
        if missing:
            print(f"Pinakes: plugin non installati nell'immagine: {', '.join(missing)}", flush=True)
            return 1
        print(f"Pinakes: plugin nell'immagine: {', '.join(sorted(have))}", flush=True)
        return 0 if install_apt(have, run, clean=True) else 1
    finally:
        os.environ.pop("PINAKES_PLUGIN_DIR", None)


def prepare(settings, puid: int | None = None, pgid: int | None = None, run=subprocess.run) -> None:
    """Dall'entrypoint, come root: installa i plugin chiesti nella configurazione, i pacchetti di sistema dei plugin
    e avvia i loro servizi root."""
    try:
        auto_install(settings)
    except Exception as e:  # noqa: BLE001
        print(f"Pinakes: plugin, installazione automatica: {e}", flush=True)
    base = folder(settings)
    if base.is_dir() and puid is not None:
        run(["chown", "-R", f"{puid}:{pgid if pgid is not None else puid}", str(base)], check=False)
    have = installed(settings)
    install_apt(have, run)
    for pid, m in have.items():
        if m.get("root") and not m.get("errore"):
            start_root(pid, m, pgid, run)


ROOT_RUN = Path("/run/pinakes-root")


def _stop_root(pid: str) -> None:
    """Ferma il servizio root di prima (avviato all'avvio del container o da un'installazione precedente)."""
    import signal
    f = ROOT_RUN / f"{pid}.pid"
    try:
        old = int(f.read_text().strip())
    except (OSError, ValueError):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(old, sig)
        except OSError:
            break
        for _ in range(20):
            try:
                os.kill(old, 0)
            except OSError:
                break
            time.sleep(0.25)
        else:
            continue
        break
    f.unlink(missing_ok=True)


def start_root(pid: str, m: dict, pgid: int | None = None, run=subprocess.run) -> None:
    """Il servizio root di un plugin, da una copia di root della sua cartella (quello di prima, se c'è, si ferma)."""
    _stop_root(pid)
    snap = ROOT_RUN / pid
    if snap.exists():
        shutil.rmtree(snap)
    shutil.copytree(m["cartella"], snap, ignore=shutil.ignore_patterns(".git", "tests"))
    pipd = _pip_of(m)
    if pipd.is_dir():
        shutil.copytree(pipd, snap / "_pip")
    run(["chown", "-R", "root:root", str(snap)], check=False)
    run(["chmod", "-R", "go-w", str(snap)], check=False)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(snap), str(snap / "_pip"), *sys.path])}
    args = [sys.executable, "-m", str(m["root"])] + (["--pgid", str(pgid)] if pgid is not None else [])
    proc = subprocess.Popen(args, env=env, cwd=str(snap))
    (ROOT_RUN / f"{pid}.pid").write_text(str(proc.pid))
    print(f"Pinakes: plugin «{pid}», servizio root avviato", flush=True)


def prepare_plugin(cartella: str, pgid: int | None = None, run=subprocess.run) -> dict:
    """Dal servizio root (op «plugin»), per un plugin appena installato dal pannello: i suoi pacchetti di sistema e il
    suo servizio root, senza riavviare il container."""
    path = Path(cartella or "")
    try:
        m = json.loads((path / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "messaggio": "plugin.json non trovato"}
    pid = str(m.get("id") or "")
    if not ID_RE.match(pid):
        return {"ok": False, "messaggio": "id del plugin non valido"}
    m = {**m, "cartella": str(path)}
    if not install_apt({pid: m}, run):
        return {"ok": False, "messaggio": "pacchetti di sistema non installati"}
    if m.get("root"):
        start_root(pid, m, pgid, run)
    return {"ok": True, "messaggio": "pronto"}


# ------------------------------------------------------------------ comodità per Pinakes

def main(argv: list[str] | None = None) -> None:
    import argparse

    from castarr import config
    ap = argparse.ArgumentParser(prog="python -m castarr.plugins")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepara", help="avvio del container (root): plugin, pacchetti di sistema, servizi root")
    p.add_argument("--config", default="/config/pinakes.yaml")   # o castarr.yaml accanto (config.find)
    p.add_argument("--puid", type=int)
    p.add_argument("--pgid", type=int)
    b = sub.add_parser("immagine", help="build dell'immagine Docker: i plugin di PINAKES_PLUGINS dentro l'immagine")
    b.add_argument("plugin", nargs="*", help="repository o id (di base: PINAKES_PLUGINS)")
    a = ap.parse_args(argv)
    if a.cmd == "immagine":
        entries = [x for x in (a.plugin or re.split(r"[,\s]+", os.environ.get("PINAKES_PLUGINS", ""))) if x.strip()]
        sys.exit(build_image(entries))
    try:
        found = config.find(a.config)
        settings = config.load(found if found.exists() else None)
        if Path(settings.database).exists():      # il database lo crea Pinakes, non root
            from castarr import settings_store
            from castarr.db import Database
            with Database(settings.database) as db:
                settings = settings_store.apply(settings, settings_store.overrides(db))
    except Exception as e:  # noqa: BLE001 - l'avvio continua anche se i plugin non si preparano
        print(f"Pinakes: plugin, impostazioni non lette: {e}", flush=True)
        return
    prepare(settings, a.puid, a.pgid)


if __name__ == "__main__":
    main()
