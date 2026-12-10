"""Impostazioni utente (pinakes.yaml, o castarr.yaml delle installazioni di prima)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

import yaml

from castarr import languages

ACCELERAZIONI = ("none", "qsv", "nvenc", "vaapi")


# L'app Trakt di Pinakes (issue #20): pubblica, login PKCE senza secret. Il Client ID non è un segreto (viaggia in
# ogni richiesta a Trakt): così a chi installa Pinakes basta collegare il suo account. Chi vuole un'app sua mette il
# suo Client ID nel pannello o nel file di configurazione, oppure PINAKES_TRAKT_CLIENT_ID nel docker-compose; «nessuna» = niente Trakt.
TRAKT_CLIENT_ID_PINAKES = "Ta42_-4k8KfrmQiCZam7dpsE1Hyjo_g4l6xNN4t6NGc"



def _trakt_id(value: str | None) -> str | None:
    v = str(value or "").strip()
    return None if v.lower() in ("", "nessuna", "nessuno", "no") else v


# voci tolte in versioni recenti: se restano nel file si ignorano
REMOVED = {"openclaw",
           # l'archivio comune e le cartelle fuori dai cataloghi: ora archivi e «altre cartelle» di ogni catalogo
           "archivio_da", "archivio_a", "altre_cartelle_serie", "altre_cartelle_film",
           # issue #20: niente più Jellyfin, il player è dentro Pinakes
           "jellyfin_librerie_minuti", "jellyfin_visti_ore", "jellyfin_import_minuti",
           "jellyfin_preferiti_minuti", "jellyfin_preferiti_attesa_minuti"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    # --- tracce e formato ---
    lingua_mia: str = "ita"
    lingua_riserva: str = "eng"           # codice lingua oppure "originale" (la lingua originale del titolo)
    fuso_orario: str | None = None        # es. Europe/Rome; vuoto = la variabile TZ del container (#33: si sceglie al primo avvio)
    formato: str = "chromecast-hd"
    # --- qualità e lingue (issue #28/#29): valori generali, che catalogo e titolo possono cambiare ---
    lingue_tieni: str = "una"             # una | mia_eng_originale | solo_mia | solo_eng | tutte (tracce audio)
    rimasterizza: bool = True             # convertire nel formato (e alla risoluzione preferita) i file nuovi
    rimasterizza_quando: str = "pre_import"   # pre_import (prima di entrare in libreria) | manuale
    priorita: str = "lingua"              # lingua: la lingua giusta batte la risoluzione | risoluzione
    tieni_originale: bool = False
    accelerazione: str = "none"
    dispositivo_vaapi: str = "/dev/dri/renderD128"  # GPU AMD/Intel per accelerazione: vaapi
    cartella_output: str | None = None
    cartella_lavoro: str | None = None  # conversione qui, fuori dalla libreria; poi il file finito si sposta
    # --- libreria ---
    database: str = "castarr.db"
    # issue #43: una sola cartella principale; dentro, una sottocartella per catalogo (vedi cartelle.py).
    # Se c'è, la cartella di ogni catalogo è <cartella_principale>/<sottocartella> e gli archivi la ripetono.
    cartella_principale: str | None = None
    scrivi_identita: bool = True    # issue #66: dopo un abbinamento, l'identità in un .nfo accanto ai file (formato Jellyfin)
    archivi: tuple[dict, ...] = ()            # [{nome, percorso}]: NAS o dischi di archivio, con la stessa alberatura
    regole_archivio: tuple[dict, ...] = ()    # [{scaffale (= catalogo), stato, giorni_visione, giorni_arrivo, in_scaffale, archivio}]
    cartella_serie: str | None = None
    cartella_film: str | None = None
    # altre cartelle radice già esistenti (come le "root folder" di Sonarr/Radarr):
    # vengono analizzate, ma i titoli nuovi vanno in cartella_serie / cartella_film
    # categorie: [{nome, tipo: serie|film, cartella, generi: [...], parole: [...], predefinita}] (vedi categories.py)
    categorie: tuple[dict, ...] = ()
    # dopo la visione (vedi post_watch.py): nessuna | elimina | archivia
    dopo_visione_film: str = "nessuna"
    dopo_visione_serie: str = "nessuna"
    dopo_visione_giorni: int = 7      # attesa dopo la visione prima di agire
    # --- Trakt (anche da variabili d'ambiente PINAKES_TRAKT_CLIENT_ID/_SECRET; senza, l'app Trakt di Pinakes) ---
    trakt_client_id: str | None = None
    trakt_client_secret: str | None = None
    trakt_collection: bool = True     # inviare a Trakt la collection (gli episodi e i film che hai su disco); il piano gratuito ne accetta 1000
    tmdb_api_key: str | None = None
    tvdb_api_key: str | None = None   # TheTVDB: puntate annunciate che Trakt non ha ancora
    tvdb_pin: str | None = None       # PIN dell'abbonamento TheTVDB (chiavi «user-supported»)
    url_pannello: str | None = None
    grafana_cloud: str | None = None  # #85: token di Grafana Cloud per i log (o PINAKES_GRAFANA_TOKEN nel docker-compose)
    # cartelle di rete facoltative, montate da Pinakes in /rete/<nome>:
    # [{nome, tipo: nfs|smb, server, percorso, utente, password, sola_lettura, attiva}]
    cartelle_rete: tuple[dict, ...] = ()   # es. http://192.168.1.10:8787: i link nelle notifiche   # per le saghe (collezioni TMDB); gratuita su themoviedb.org
    # --- qualità dei file nuovi (catalogo e titolo possono cambiarla, qualita.py) ---
    risoluzione_preferita: int = 1080
    risoluzione_max: int = 2160
    riduzioni_fascia: str | None = None   # «01:00-07:00»: le riduzioni partono solo in quella fascia (shrink.py)
    letture_file_identita: bool = True    # .pinakes.json con i dati confermati accanto ai file (issue #15)
    letture_cestino_giorni: int = 30      # dopo quanti giorni il cestino di fumetti e libri si svuota (0 = mai)
    letture_modello_fumetti: str | None = None   # dove vanno i fumetti quando li sistemi (letture_ordina.py)
    letture_modello_libri: str | None = None
    comicvine_api_key: str | None = None  # metadati dei fumetti (letture_meta.py)
    hardcover_token: str | None = None    # metadati dei libri (letture_meta.py)
    agente: dict | None = None        # castarr-agent: chat, universi, Riconosci, fumetti (agente.py)
    webhook: dict | None = None       # {url, eventi} -> notify.py (es. Home Assistant)
    primo_utente_da_fuori: bool = False   # il primo utente (amministratore) anche da internet: di norma solo dalla LAN
    webhook_destinazioni: dict | None = None   # catalogo o scaffale -> destinatario della notifica (issue #32, #60)
    kindle: dict | None = None        # {indirizzo, profilo, mittente, smtp_host, smtp_porta, smtp_utente, password} -> kindle.py
    # --- server API (pannello, plugin, script) ---
    api_key: str | None = None        # obbligatoria per 'pinakes server'
    api_porta: int = 8787
    intervallo_minuti: int = 60       # ogni quanto il server esegue il ciclo (0 = il predefinito, 60: issue #52, sempre acceso)
    # --- plugin (plugins.py): da dove prenderli e quali installare da soli all'avvio del container ---
    plugin_sorgenti: tuple[str, ...] = ()     # «utente» (i suoi repository con il tema pinakes-plugin) o «utente/repo»
    plugin_token: str | None = None           # token GitHub predefinito per i repository privati (solo lettura)
    plugin_token_per: dict | None = None      # issue #74: {proprietario GitHub: token}, uno per utente o organizzazione
    plugin_installa: tuple[str, ...] = ()     # id dei plugin da installare se mancano
    # le impostazioni dei plugin: Pinakes non le conosce, le tiene per loro
    estensioni: dict = field(default_factory=dict)

    def __getattr__(self, name: str):
        """Le impostazioni dei plugin si leggono come le altre (settings.<nome>): dal file o dal
        pannello se ci sono, altrimenti il valore di base che il plugin ha dichiarato."""
        if name.startswith("_"):
            raise AttributeError(name)
        ext = object.__getattribute__(self, "estensioni")
        if name in ext:
            return ext[name]
        from castarr.plugins import REG
        if name in REG.defaults:
            return REG.defaults[name]
        raise AttributeError(name)

    def with_ext(self, **values) -> "Settings":
        """Come dataclasses.replace, anche per le impostazioni dei plugin."""
        known = {f.name for f in fields(Settings)}
        ext = {**self.estensioni, **{k: v for k, v in values.items() if k not in known}}
        return replace(self, estensioni=ext, **{k: v for k, v in values.items() if k in known})

    def shelf_archives(self, c: dict) -> list[str]:
        """Le cartelle di archivio di un catalogo: con la cartella principale, la stessa sottocartella in ogni
        archivio; altrimenti (vecchio modello) l'archivio del catalogo."""
        from castarr import archivi
        if self.cartella_principale:
            main = archivi._p(self.cartella_principale)
            if not archivi._under(c["cartella"], main):
                return []
            rel = archivi._p(c["cartella"])[len(main):].lstrip("/")
            return [archivi._p(Path(a["percorso"]) / rel) for a in self.archivi
                    if not a.get("cataloghi") or c["nome"] in a["cataloghi"]]
        arch = c.get("archivio")
        return [arch] if arch else []

    def _shelf_folders(self, tipo: str) -> list[str]:
        out = []
        for c in self.categorie:
            if c.get("tipo") != tipo:
                continue
            for f in (c["cartella"], *(c.get("altre_cartelle") or ())):
                out.append(f)
            out += self.shelf_archives(c)
        return out

    def radici_serie(self) -> list[str]:
        cats = self._shelf_folders("serie")
        return list(dict.fromkeys(c for c in (self.cartella_serie, *cats) if c))

    def radici_film(self) -> list[str]:
        cats = self._shelf_folders("film")
        return list(dict.fromkeys(c for c in (self.cartella_film, *cats) if c))

    def validated(self) -> "Settings":
        from castarr.presets import PRESETS

        mia = languages.normalize(self.lingua_mia)
        ris = ("originale" if str(self.lingua_riserva or "").strip().lower() in ("originale", "original")
               else languages.normalize(self.lingua_riserva))
        if mia == languages.UNKNOWN:
            raise ConfigError(f"lingua_mia non valida: {self.lingua_mia!r}")
        tz = str(self.fuso_orario or "").strip() or None
        if tz and not valid_timezone(tz):
            raise ConfigError(f"fuso orario sconosciuto: {tz!r} (es. Europe/Rome, America/New_York)")
        if ris == languages.UNKNOWN:
            raise ConfigError(f"lingua_riserva non valida: {self.lingua_riserva!r}")
        if self.formato not in PRESETS:
            raise ConfigError(
                f"formato sconosciuto: {self.formato!r} (disponibili: {', '.join(PRESETS)})"
            )
        if self.accelerazione not in ACCELERAZIONI:
            raise ConfigError(
                f"accelerazione non valida: {self.accelerazione!r} ({', '.join(ACCELERAZIONI)})"
            )
        from castarr.qualita import LINGUE_TIENI, PRIORITA, QUANDO
        if self.lingue_tieni not in LINGUE_TIENI:
            raise ConfigError(f"lingue_tieni non valido: {self.lingue_tieni!r} ({', '.join(LINGUE_TIENI)})")
        if self.rimasterizza_quando not in QUANDO:
            raise ConfigError(f"rimasterizza_quando non valido: {self.rimasterizza_quando!r} ({', '.join(QUANDO)})")
        if self.priorita not in PRIORITA:
            raise ConfigError(f"priorita non valida: {self.priorita!r} ({', '.join(PRIORITA)})")
        for name in ("dopo_visione_film", "dopo_visione_serie"):
            if getattr(self, name) not in ("nessuna", "elimina", "archivia"):
                raise ConfigError(f"{name} deve essere nessuna, elimina o archivia")
        names = set()
        main = str(self.cartella_principale or "").strip().rstrip("/") or None
        if main and not main.startswith("/"):
            raise ConfigError("cartella_principale: serve un percorso assoluto (es. /library)")
        cats = []
        for c in self.categorie:
            if isinstance(c, dict) and main and c.get("nome"):      # la cartella la decide Pinakes
                from castarr.cartelle import subfolder
                c = {**c, "cartella": f"{main}/{subfolder(c)}"}
            cats.append(c)
        for c in cats:
            if not isinstance(c, dict) or not c.get("nome") or c.get("tipo") not in ("serie", "film", "fumetti", "libri") \
                    or not c.get("cartella"):
                raise ConfigError(f"categoria non valida: {c!r} (servono nome, tipo serie|film|fumetti|libri, cartella)")
            if (c["tipo"], c["nome"]) in names:
                raise ConfigError(f"categoria ripetuta: {c['nome']}")
            names.add((c["tipo"], c["nome"]))
        for tipo in ("serie", "film"):
            if sum(1 for c in cats if c.get("tipo") == tipo and c.get("predefinita")) > 1:
                raise ConfigError(f"una sola categoria predefinita per {tipo}")
        cats = [_norm_category(c) for c in cats]
        from castarr import cartelle
        archives = cartelle.clean_archives(list(self.archivi or ()), main, cats)
        rules = cartelle.clean_rules(self.regole_archivio, archives, cats)
        from castarr import regole
        for i, c in enumerate(cats):
            if "regole" in c:
                try:
                    cats[i] = {**c, "regole": regole.clean(c["regole"], c["tipo"], archives, c["nome"])}
                except regole.RegolaError as e:
                    raise ConfigError(f"regole del catalogo «{c['nome']}»: {e}") from e
        return replace(
            self,
            cartella_principale=main,
            archivi=tuple(archives),
            regole_archivio=tuple(rules),
            plugin_sorgenti=tuple(str(x) for x in self.plugin_sorgenti or ()),
            plugin_installa=tuple(str(x) for x in self.plugin_installa or ()),
            categorie=tuple(cats),
            lingua_mia=mia,
            lingua_riserva=ris,
            fuso_orario=tz,
            trakt_client_id=_trakt_id(self.trakt_client_id or env("TRAKT_CLIENT_ID") or TRAKT_CLIENT_ID_PINAKES),
            trakt_client_secret=self.trakt_client_secret or env("TRAKT_CLIENT_SECRET"),
        )


# ------------------------------------------------------------------ fuso orario

_TZ_CONTAINER = os.environ.get("TZ")      # quello del docker-compose (o del sistema), all'avvio


def valid_timezone(name: str) -> bool:
    try:
        import zoneinfo
        zoneinfo.ZoneInfo(name)
        return True
    except Exception:  # noqa: BLE001 - nome sconosciuto o non valido (ZoneInfoNotFoundError, ValueError)
        return False


def apply_timezone(name: str | None) -> None:
    """Il fuso di Pinakes (orari del ciclo, fasce, date d'uscita): quello scelto nel pannello, altrimenti la TZ del
    container. Vale per tutto il processo (e per ffmpeg e gli altri programmi che lancia)."""
    import time
    want = name or _TZ_CONTAINER
    if want == os.environ.get("TZ"):
        return
    if want:
        os.environ["TZ"] = want
    else:
        os.environ.pop("TZ", None)
    if hasattr(time, "tzset"):
        time.tzset()


# issue #50: la cartella principale predefinita, senza chiederla (il compose decide cosa c'è dentro). Si salva
# quando nascono i primi cataloghi (cartelle.add_base, settings_store.update).
CARTELLA_PRINCIPALE = "/library"


def _norm_category(c: dict) -> dict:
    generi = c.get("generi") or []
    if isinstance(generi, str):
        generi = [g.strip() for g in generi.split(",")]
    parole = c.get("parole") or []
    if isinstance(parole, str):
        parole = [p.strip() for p in parole.split(",")]
    altre = c.get("altre_cartelle") or []
    if isinstance(altre, str):
        altre = [x.strip() for x in altre.replace(",", "\n").splitlines()]
    altre = [str(x).strip().rstrip("/") for x in altre if str(x).strip()]
    main = str(c.get("cartella") or "").rstrip("/") or c.get("cartella")
    arch = str(c.get("archivio") or "").strip().rstrip("/") or None
    from castarr import cartelle
    livelli = cartelle.clean_levels(c.get("tipo"), c.get("livelli"))
    sotto = str(c.get("sottocartella") or "").strip().strip("/")
    icona = str(c.get("icona") or "").strip().lower()          # issue #67: l'icona del menù (un nome di Tabler Icons)
    return {**{k: v for k, v in c.items() if k not in ("archivio", "livelli", "sottocartella", "icona")},
            **({"icona": icona} if re.match(r"^[a-z0-9-]{1,40}$", icona) else {}),
            **({"archivio": arch} if arch and arch != main else {}),
            **({"livelli": livelli} if livelli is not None else {}), **({"sottocartella": sotto} if sotto else {}),
            "generi": [g.lower() for g in generi if g], "parole": [p.strip().lower() for p in parole if p and p.strip()],
            "predefinita": bool(c.get("predefinita")),
            "altre_cartelle": list(dict.fromkeys(x for x in altre if x != main))}


_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


_WARNED: set = set()


def _other_name(var: str) -> str | None:
    for a, b in (("PINAKES_", "CASTARR_"), ("CASTARR_", "PINAKES_")):
        if var.startswith(a):
            return b + var[len(a):]
    return None


def env(name: str) -> str | None:
    """Una variabile d'ambiente di Pinakes (#84): PINAKES_<name>, o il nome vecchio CASTARR_<name> come ripiego (con un
    avviso, una volta). Vuota = non impostata."""
    new = os.environ.get("PINAKES_" + name)
    if new:
        return new
    old = os.environ.get("CASTARR_" + name)
    if old:
        if name not in _WARNED:
            _WARNED.add(name)
            print(f"Pinakes: uso CASTARR_{name}; il nome nuovo è PINAKES_{name} (il vecchio continua a valere)", flush=True)
        return old
    return None


def _env_var(var: str) -> str | None:
    """Per ${VAR} nel file di configurazione: ${CASTARR_API_KEY} trova anche PINAKES_API_KEY, e viceversa."""
    got = os.environ.get(var)
    if got is None and _other_name(var):
        got = os.environ.get(_other_name(var))
    return got


def _expand_env(value):
    """Sostituisce ${VAR} e ${VAR:-default} nelle stringhe (utile in Docker)."""
    if isinstance(value, str):
        def sub(m):
            got = _env_var(m.group(1))
            if got is None:
                if m.group(2) is None:
                    raise ConfigError(f"variabile d'ambiente {m.group(1)} non impostata")
                return m.group(2)
            return got
        return _ENV_RE.sub(sub, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


CONFIG_NAMES = ("pinakes.yaml", "castarr.yaml")     # #84: il nome nuovo prima, il vecchio come ripiego


def find(path: str | Path | None) -> Path | None:
    """Il file di configurazione da leggere (#84). Senza percorso: PINAKES_CONFIG (o CASTARR_CONFIG), poi ./pinakes.yaml,
    poi ./castarr.yaml. Con un percorso che si chiama pinakes.yaml o castarr.yaml: nella sua cartella vince pinakes.yaml,
    se c'è, poi castarr.yaml (se non c'è nessuno dei due resta quello dato). None = nessun file: valgono i default."""
    if path is None:
        path = env("CONFIG")
        if path is None:
            return next((Path(n) for n in CONFIG_NAMES if Path(n).exists()), None)
    p = Path(path)
    if p.name in CONFIG_NAMES:
        return next((p.with_name(n) for n in CONFIG_NAMES if p.with_name(n).exists()), p)
    return p


def load(path: str | Path | None) -> Settings:
    """Carica il file YAML (vedi find: pinakes.yaml o castarr.yaml); se non c'è, usa i default.

    Il percorso del database, se relativo, è relativo al file di configurazione.
    """
    path = find(path)
    if path is None:
        return Settings().validated()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: atteso un dizionario di impostazioni")
    known = {f.name for f in fields(Settings)}
    old = {k: data.pop(k) for k in REMOVED & set(data)}   # voci di versioni vecchie: si ignorano, non bloccano l'avvio
    for gone in old:
        print(f"Pinakes: {path}: «{gone}» non esiste più, la ignoro", flush=True)
    data = _expand_env(data)                               # le variabili delle voci tolte non servono più
    unknown = set(data) - known
    if unknown:       # le impostazioni dei plugin: si tengono per loro (anche se il plugin ora non c'è)
        data["estensioni"] = {**(data.get("estensioni") or {}), **{k: data.pop(k) for k in unknown}}
    db = Path(data.get("database", Settings.database))
    if not db.is_absolute():
        data["database"] = str(path.resolve().parent / db)
    return Settings(**data).validated()
