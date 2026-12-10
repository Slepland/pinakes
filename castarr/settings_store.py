"""Impostazioni modificabili dal pannello.

Il file di configurazione (pinakes.yaml o castarr.yaml) resta la base (e serve ancora per la prima installazione o per Docker), ma
ogni valore cambiato dal pannello viene salvato nel database e vince sul file. "Ripristina"
toglie la modifica e torna al valore del file.

Le password e le chiavi non tornano mai al pannello: si vede solo se sono impostate
(MASK). Rimandare MASK significa "lascia com'è".
"""

from __future__ import annotations

from dataclasses import replace

from castarr.config import ACCELERAZIONI, ConfigError, Settings
from castarr.db import Database

KEY = "impostazioni_pannello"
MASK = "••••••••"

# campi segreti, anche dentro i blocchi (client.password, ...)
SECRET_FIELDS = {"trakt_client_secret", "tmdb_api_key", "tvdb_api_key", "tvdb_pin", "comicvine_api_key", "hardcover_token", "grafana_cloud",
                 "plugin_token", "plugin_token_per"}
SECRET_KEYS = {"password", "password_web", "apikey", "token", "cookie", "conf", "pid", "2facode", "api_key", "apitoken",
               "chiave"}       # i plugin aggiungono le loro (SECRET_KEYS.add)


def _formats() -> list[str]:
    from castarr.presets import PRESETS
    return list(PRESETS)


# spiegazione di ogni scelta, mostrata sotto il menu
FORMATI = {
    "chromecast-hd": ("Massima compatibilità",
                      "MP4 con video H.264 8 bit fino a 1080p e audio AAC stereo, più la traccia 5.1 se c'è. Parte "
                      "ovunque senza conversioni, ma i film HDR diventano SDR (i colori cambiano un po').",
                      ["Chromecast senza telecomando (3a generazione e precedenti)", "Browser", "Telefoni e tablet vecchi", "TV non smart con chiavetta"],
                      "cast"),
    "chromecast-gtv-hd": ("Chromecast con Google TV HD",
                          "MKV: tiene H.264 o HEVC 10 bit, anche HDR, fino a 1080p; audio AAC più AC3/EAC3 5.1 (il DTS diventa "
                          "EAC3). Qualità originale, colori HDR intatti, niente conversioni al momento della visione.",
                          ["Chromecast con Google TV HD", "TV Android e Google TV 1080p", "Fire TV Stick HD"],
                          "device-tv"),
    "tv-4k": ("TV e box 4K",
              "Come il precedente ma fino al 4K: tiene i 4K HDR come sono, se il dispositivo li regge.",
              ["Chromecast con Google TV 4K", "Google TV Streamer", "TV Android / Google TV 4K", "Fire TV Stick 4K", "Nvidia Shield"],
              "device-tv-old"),
    "risparmio": ("Risparmio di spazio",
                  "HEVC 10 bit più compresso (qualità buona, non perfetta), solo audio stereo AAC. Utile se il NAS è "
                  "pieno; i dispositivi senza HEVC li fanno convertire al player di Pinakes.",
                  ["Dispositivi con HEVC (Google TV, TV recenti)"],
                  "database"),
    "originale": ("Nessuna conversione",
                  "Tiene video e audio così come sono e toglie solo le tracce nelle lingue che non ti servono (MKV). "
                  "Se il dispositivo non legge il formato, il player di Pinakes converte al volo.",
                  ["Computer con un browser recente", "Lettori che leggono tutto (Kodi, Shield)"],
                  "file-check"),
}
ACCEL = {
    "none": ("Processore (nessuna accelerazione)",
             "Funziona sempre, ma è lento (un film può richiedere più della sua durata) e tiene la CPU al massimo."),
    "vaapi": ("vaapi: scheda video AMD o Intel",
              "Usa la GPU AMD o Intel da Linux tramite /dev/dri: veloce e affidabile. Scegli il dispositivo qui sotto."),
    "qsv": ("qsv: Intel Quick Sync",
            "Solo per processori/GPU Intel e con i driver Intel media nel container. Su Intel vaapi fa quasi lo stesso."),
    "nvenc": ("nvenc: scheda NVIDIA",
              "Per GPU NVIDIA: serve il runtime NVIDIA nel container (docker --gpus)."),
}


def _options(table: dict) -> list[dict]:
    return [{"valore": k, "etichetta": v[0], "descrizione": v[1],
             **({"dispositivi": v[2], "icona": v[3]} if len(v) > 3 else {})} for k, v in table.items()]


# nome -> (gruppo, tipo, etichetta, extra)
# tipi: str, int, float, bool, scelta, lista (una voce per riga), blocco (sotto-campi); i plugin ne portano altri
# (extra «descrivi»: fn(campo, impostazioni) per il pannello, «pulisci»: fn(valore) per salvarlo)
SCHEMA: dict[str, tuple] = {
    "lingua_mia": ("Lingue e formato", "str", "Lingua preferita", {"widget": "lingua"}),
    "lingua_riserva": ("Lingue e formato", "str", "Lingua di riserva", {"widget": "lingua", "originale": True}),
    "fuso_orario": ("Lingue e formato", "str", "Fuso orario", {"widget": "fuso"}),
    "formato": ("Lingue e formato", "scelta", "Formato di uscita", {"scelte": _formats, "opzioni": lambda: _options(FORMATI), "widget": "formati"}),
    "accelerazione": ("Lingue e formato", "scelta", "Accelerazione video",
                      {"scelte": lambda: list(ACCELERAZIONI), "opzioni": lambda: _options(ACCEL), "widget": "accelerazione"}),
    "dispositivo_vaapi": ("Lingue e formato", "str", "Dispositivo della scheda video (vaapi)", {"widget": "dispositivo"}),
    "tieni_originale": ("Lingue e formato", "bool", "Tieni anche il file originale", {}),
    # issue #28/#29: valori generali; ogni catalogo e ogni titolo li possono cambiare
    "rimasterizza": ("Lingue e formato", "bool", "Rimasterizza i file nuovi (formato e risoluzione preferita)", {}),
    "rimasterizza_quando": ("Lingue e formato", "scelta", "Quando rimasterizzare", {"scelte": lambda: list(_q().QUANDO),
                            "opzioni": lambda: [{"valore": k, "etichetta": v, "descrizione": ""} for k, v in _q().QUANDO.items()]}),
    "lingue_tieni": ("Lingue e formato", "scelta", "Lingue audio da tenere nel file", {"scelte": lambda: list(_q().LINGUE_TIENI),
                     "opzioni": lambda: [{"valore": k, "etichetta": v, "descrizione": ""} for k, v in _q().LINGUE_TIENI.items()]}),
    "priorita": ("Lingue e formato", "scelta", "Cosa conta di più", {"scelte": lambda: list(_q().PRIORITA),
                 "opzioni": lambda: [{"valore": k, "etichetta": v, "descrizione": ""} for k, v in _q().PRIORITA.items()]}),
    "riduzioni_fascia": ("Lingue e formato", "str", "Fascia oraria delle riduzioni (es. 01:00-07:00; vuoto = sempre)", {}),
    "cartella_lavoro": ("Lingue e formato", "str", "Cartella di lavoro per la conversione", {"widget": "cartella"}),
    "cartella_serie": ("Cataloghi", "str", "Cartella delle serie nuove (senza cataloghi)", {"widget": "cartella"}),
    "cartella_film": ("Cataloghi", "str", "Cartella dei film nuovi (senza cataloghi)", {"widget": "cartella"}),
    "risoluzione_preferita": ("Lingue e formato", "int", "Risoluzione preferita", {"widget": "risoluzione"}),
    "risoluzione_max": ("Lingue e formato", "int", "Risoluzione massima", {"widget": "risoluzione"}),
    "cartella_principale": ("Cataloghi", "str", "Cartella principale", {"widget": "cartella"}),
    "scrivi_identita": ("Cataloghi", "bool", "Scrivi l'identità accanto ai file (.nfo, formato Jellyfin)", {}),
    "categorie": ("Cataloghi", "elenco", "Cataloghi: le cartelle di serie, film, fumetti e libri", {"campi": [
        ("nome", "str", "Nome", None), ("tipo", "scelta", "Tipo", ["serie", "film", "fumetti", "libri"]),
        ("cartella", "str", "Cartella", None), ("sottocartella", "str", "Sottocartella nella principale", None),
        ("livelli", "lista", "Alberatura (livelli)", None), ("altre_cartelle", "lista", "Altre cartelle", None),
        ("generi", "str", "Generi Trakt (separati da virgola)", None),
        ("parole", "str", "Parole chiave nel titolo (separate da virgola)", None),
        ("archivio", "str", "Cartella di archivio", None),
        ("predefinita", "bool", "Predefinita per il tipo", None), ("icona", "str", "Icona nel menù", None)]}),
    # gli archivi: prima i NAS (cartelle di rete) e per ognuno a quali cataloghi fa da archivio, poi i dischi
    "cartelle_rete": ("Archivi", "rete", "NAS e cartelle di rete (NFS o Windows/SMB)", {}),
    "archivi": ("Archivi", "archivi", "Dischi e altre cartelle di archivio", {}),
    "regole_archivio": ("Archivi", "regole", "Regole di archivio (di prima)", {}),
    "kindle": ("Kindle", "blocco", "Invio per email al Kindle (facoltativo)", {"campi": [
        ("indirizzo", "str", "Indirizzo del Kindle (…@kindle.com)", None),
        ("gmail", "str", "Manda con l'account Gmail (collegato qui sotto; vuoto = server SMTP)", None),
        ("profilo", "scelta", "Modello (per i fumetti)", ["KV", "KPW5", "KO", "K11", "KS", "KCS"]),
        ("mittente", "str", "Mittente (approvato su Amazon)", None),
        ("smtp_host", "str", "Server SMTP (es. smtp.gmail.com)", None),
        ("smtp_porta", "int", "Porta SMTP (587 o 465)", None),
        ("smtp_utente", "str", "Utente SMTP", None),
        ("password", "str", "Password SMTP (per Gmail: una password per le app)", None)]}),
    "url_pannello": ("Notifiche", "str", "Indirizzo del pannello di Pinakes", {}),
    "webhook": ("Notifiche", "blocco", "Webhook (es. Home Assistant)", {"campi": [
        ("url", "str", "Indirizzo (POST JSON)", None),
        ("eventi", "str", "Eventi (separati da virgola; vuoto = tutti)", None)]}),
    "webhook_destinazioni": ("Notifiche", "mappa", "A chi va la notifica, per catalogo o scaffale (nome=destinatario, una per riga)", {}),
    "grafana_cloud": ("Grafana Cloud", "str", "Token di Grafana Cloud (i log di Pinakes nel tuo stack)", {"widget": "grafana"}),
    "trakt_client_id": ("Trakt", "str", "Client ID (facoltativo)", {}),
    "trakt_client_secret": ("Trakt", "str", "Client secret (vuoto con PKCE)", {}),
    "trakt_collection": ("Trakt", "bool", "Invia a Trakt la collection (quello che hai su disco)", {}),
    "tmdb_api_key": ("TMDB", "str", "Chiave API di TMDB (facoltativa)", {}),
    "letture_modello_fumetti": ("Fumetti e libri", "str", "Dove sistemare i fumetti (modello)", {}),
    "letture_file_identita": ("Fumetti e libri", "bool", "File di identità accanto ai file", {}),
    "letture_cestino_giorni": ("Fumetti e libri", "int", "Giorni nel cestino prima di eliminare per sempre (0 = mai)", {"widget": "cursore", "min": 0, "max": 365, "passo": 5, "unita": "giorni"}),
    "letture_modello_libri": ("Fumetti e libri", "str", "Dove sistemare i libri (modello)", {}),
    "comicvine_api_key": ("Fumetti e libri", "str", "Chiave API di ComicVine (dati dei fumetti, facoltativa)", {}),
    "hardcover_token": ("Fumetti e libri", "str", "Token API di Hardcover (dati dei libri, facoltativo)", {}),
    "agente": ("Agenti", "blocco", "Servizio agente", {"campi": [
        ("attivo", "bool", "Attivo", None), ("url", "str", "Indirizzo", None), ("chiave", "str", "Chiave", None)]}),
    "plugin_sorgenti": ("Plugin", "lista", "Dove cercare i plugin (GitHub)", {"widget": "voci"}),
    "plugin_token": ("Plugin", "str", "Token GitHub predefinito per i plugin privati", {}),
    "plugin_token_per": ("Plugin", "mappa", "Token GitHub per proprietario", {}),
    "plugin_installa": ("Plugin", "lista", "Plugin da installare sempre all'avvio", {"widget": "voci"}),
    "tvdb_api_key": ("TheTVDB", "str", "Chiave API di TheTVDB (facoltativa)", {}),
    "tvdb_pin": ("TheTVDB", "str", "PIN dell'abbonamento TheTVDB (solo con chiave «user-supported»)", {}),
}

def _q():
    from castarr import qualita
    return qualita


# le impostazioni che quasi nessuno deve toccare: nel pannello stanno sotto «Avanzate», già compilate
AVANZATE = {"scrivi_identita", "accelerazione", "dispositivo_vaapi", "tieni_originale",
    "cartella_lavoro", "cartella_serie", "cartella_film",
    "url_pannello", "trakt_client_id", "trakt_client_secret",
}

# strumenti esterni che Pinakes ha sostituito (issue #26): restano leggibili dal file di configurazione,
# ma nel pannello non compaiono più
NASCOSTE = {
            "agente",                       # issue #51: lo mostra la sezione Agenti (agentsCard), con la sua prova
            # issue #74: sorgenti, token e installazione all'avvio stanno nella scheda dei plugin (pluginsCard)
            "plugin_sorgenti", "plugin_token", "plugin_token_per", "plugin_installa",
            # le regole stanno dentro i cataloghi (regole.py): la riduzione con ffmpeg non è più automatica all'import
            "regole_archivio", "rimasterizza", "rimasterizza_quando",
            # dove sistemare fumetti e libri: lo dice l'alberatura di ogni catalogo (cartelle.reading_template)
            "letture_modello_fumetti", "letture_modello_libri"}

# una frase per ogni impostazione: compare nel pannello sotto il nome del campo
AIUTO = {
    "lingua_mia": "La tua lingua: Pinakes la preferisce per titoli, audio e sottotitoli, e tiene questa traccia audio. Scrivi qualche lettera (es. «ital»).",
    "lingua_riserva": "Va bene anche questa, dopo l'attesa qui sotto, se un titolo nella tua lingua non c'è. «Originale» = la lingua originale di ogni titolo (inglese per un film americano, giapponese per un anime). Ogni titolo può cambiarla nella sua scheda.",
    "fuso_orario": "Per gli orari di Pinakes: il ciclo, la fascia delle riduzioni, le date d'uscita. Vuoto = quello del container (TZ nel docker-compose). Scrivi per cercare (es. «Rome»).",
    "formato": "Scegli il dispositivo con cui guardi: Pinakes prepara i file in modo che partano senza conversioni al momento della visione (che sui Chromecast danno problemi).",
    "accelerazione": "Con cosa convertire: la scheda video è molte volte più veloce del processore. Pinakes guarda l'hardware e ti suggerisce la scelta giusta.",
    "dispositivo_vaapi": "La scheda video da usare con vaapi: Pinakes elenca quelle che vede nel container.",
    "tieni_originale": "Tiene anche il file originale accanto a quello convertito (occupa il doppio).",
    "rimasterizza": "Acceso, i file nuovi si convertono nel formato del dispositivo e, se sono sopra la risoluzione preferita (es. 4K), si riportano alla preferita. Spento, video e audio restano come sono (via solo le lingue non volute). Ogni catalogo (Impostazioni → Cataloghi → «Qualità e lingue») e ogni titolo possono cambiarlo: es. gli anime no.",
    "rimasterizza_quando": "«Al pre-import»: prima che il file entri in libreria. «A mano»: il file entra così com'è e lo rimasterizzi tu (File più grandi → Riduci, o il passo «rimasterizza» delle regole).",
    "lingue_tieni": "Le tracce audio che restano nel file: le altre occupano spazio. «Una sola» è come prima: la tua lingua, se no la riserva o l'originale.",
    "priorita": "«Prima la lingua»: una versione nella tua lingua in risoluzione più bassa batte una più alta in un'altra lingua. Ogni titolo può cambiarlo.",
    "cartelle_rete": "Aggiungi il NAS (o una cartella condivisa di un PC): Pinakes lo monta in /rete/<nome>. Poi spunta i cataloghi per cui fa da archivio: le regole dei cataloghi («archivia») ci spostano i file, nella cartella del catalogo. Se il NAS è spento Pinakes non scrive niente e riprova al giro dopo.",
    "cartella_lavoro": "Dove ffmpeg converte prima di mettere il file in libreria: deve stare fuori dalle cartelle dei cataloghi, così in libreria non compaiono mai file a metà.",
    "cartella_serie": "Serve solo se non hai cataloghi di serie: con i cataloghi vale la cartella del catalogo scelto in cima.",
    "cartella_film": "Serve solo se non hai cataloghi di film: con i cataloghi vale la cartella del catalogo scelto in cima.",
    "riduzioni_fascia": "Le riduzioni (File più grandi → Riduci, e la rimasterizzazione delle regole) partono solo in questa fascia, es. 01:00-07:00 per lasciare libero il PC di giorno; un file già iniziato finisce. Fuori fascia restano in coda. Vuoto = sempre.",
    "letture_modello_fumetti": "Cartelle e nome del file dentro il catalogo, quando premi «Sistema i file». Campi: {serie} {numero} {titolo} {editore} {autore} {anno}; le parti fra [ ] spariscono se un campo è vuoto. Vuoto = {editore}/{serie}/{serie}[ {numero}][ - {titolo}]. Si spostano solo i fumetti con dati confermati, sempre dopo un'anteprima.",
    "letture_file_identita": "In ogni cartella con dati confermati (serie, numero, correzioni, stato di lettura) Pinakes scrive un piccolo file nascosto .pinakes.json: se il database va perso, rileggendo le cartelle ritrova tutto.",
    "letture_cestino_giorni": "Fumetti e libri tolti dalla libreria finiscono nel cestino del catalogo (cartella nascosta .pinakes-cestino sullo stesso disco) e si possono ripristinare; dopo questi giorni si eliminano per sempre.",
    "letture_modello_libri": "Come sopra, per i libri. Vuoto = {autore}/[{serie}/]{titolo}[ ({anno})].",
    "comicvine_api_key": "Gratuita: crea un account su comicvine.gamespot.com e prendi la chiave da comicvine.gamespot.com/api. Nella scheda di un fumetto, «Cerca i dati» propone serie, numero, titolo, autori, editore, anno e trama da ComicVine.",
    "hardcover_token": "Gratuito: crea un account su hardcover.app e copia il token da Impostazioni → Hardcover API. Nella scheda di un libro, «Cerca i dati» propone titolo, autore, serie, anno e trama da Hardcover.",
    "kindle": "Senza questa parte «Invia a Kindle» prepara il file e lo salvi (poi lo mandi con l'app o il sito Send to Kindle di Amazon). Con questa, Pinakes lo manda da solo per email al tuo indirizzo @kindle.com. Su Amazon (Contenuti e dispositivi → Preferenze → Impostazioni documenti personali) il mittente deve stare fra gli indirizzi approvati. Per email al massimo 50 MB. Il modello serve a convertire i fumetti alla risoluzione giusta: KV = Paperwhite 3-4 e Voyage, KPW5 = Paperwhite 5 e Signature, KO = Oasis, K11 = Kindle base 2022, KS = Scribe, KCS = Colorsoft.",
    "scrivi_identita": "Dopo ogni abbinamento Pinakes scrive chi è il titolo (titolo, anno e id TheTVDB, TMDB, IMDb) in tvshow.nfo, movie.nfo o <nome del file>.nfo, il formato di Jellyfin e Kodi. Così, dopo una reinstallazione, ritrova da solo serie e film senza abbinarli di nuovo. Un .nfo che c'è già non si sovrascrive; le cartelle in sola lettura si saltano.",
    "cartella_principale": "Una sola cartella per tutta la libreria, /library nel container (il docker-compose decide quale cartella del disco o del NAS ci sta dietro). Dentro, Pinakes crea una sottocartella per ogni catalogo, o usa quella che c'è già, e sotto l'alberatura che scegli (iniziale, anno, editore, autore…).",
    "archivi": "Un disco collegato al computer (o una cartella già montata) dove archiviare i file. Ognuno ripete l'alberatura della cartella principale (es. …/Fumetti/Bonelli/Tex). Se è spento o scollegato non si sposta niente: si riprova al giro dopo.",
    "regole_archivio": "Cosa va archiviato e dove: catalogo, criteri (visto o letto, giorni dalla visione, giorni in libreria, scaffale) e archivio. Se due regole valgono per lo stesso file vince la più specifica (più condizioni); a parità, la prima.",
    "categorie": "Ogni catalogo è una cartella della libreria. Quando aggiunge un titolo, Pinakes sceglie il catalogo così: 1) una parola chiave nel titolo, 2) un genere Trakt, 3) altrimenti la predefinita del suo tipo. Le modifiche valgono per i titoli nuovi: quelli che ci sono già restano dove sono (per spostarne uno: la sua scheda → Gestisci → Catalogo).",
    "risoluzione_preferita": "La risoluzione che preferisci in libreria (1080 = Full HD). I file sotto restano come sono; quelli sopra si riportano a questa quando una regola del catalogo li rimasterizza. Vale per tutti, salvo cataloghi e titoli che la cambiano.",
    "risoluzione_max": "La risoluzione più alta che vuoi in libreria (2160 = 4K).",
    "plugin_sorgenti": "Un utente o un'organizzazione GitHub (i suoi repository con il tema pinakes-plugin) oppure utente/repository, anche come indirizzo https://github.com/... .",
    "plugin_token": "Solo per repository privati: un token GitHub con accesso in sola lettura ai contenuti (github.com → Settings → Developer settings → Fine-grained tokens). Resta qui, non nei log. In alternativa PINAKES_PLUGIN_TOKEN nel compose.",
    "plugin_installa": "Se mancano, si installano da soli all'avvio del container: id del plugin (cercato nelle sorgenti) o repository GitHub (utente/repo, anche @versione). Si aggiungono a PINAKES_PLUGINS del compose.",
    "url_pannello": "Come si apre Pinakes dal telefono o dal PC (es. http://192.168.1.10:8787). Serve ai link nelle notifiche: toccando la notifica si apre la voce (la puntata, il film, la serie o, per un errore, cosa fare). Se lo lasci vuoto, Pinakes usa l'indirizzo con cui hai aperto il pannello l'ultima volta.",
    "webhook": "Indirizzo che riceve gli eventi (POST JSON) ed eventi scelti; vuoto = tutti. Per film ed episodi il corpo ha anche serie, stagione, episodio, «catalogo», «scaffali», «link» alla scheda e «destinatari».",
    "webhook_destinazioni": "Es. «Anime = notify.mobile_app_telefono» o «Film = notify.famiglia»; più destinatari separati da virgola; «* = …» vale per tutti. Nel corpo del webhook arrivano in «destinatari»: l'automazione di Home Assistant li usa per scegliere chi avvisare. Il link alla scheda usa «Indirizzo del pannello» qui sotto (in casa o da fuori, come lo scrivi).",
    "trakt_client_id": "Facoltativo, ma serve almeno una delle tre fonti di dati (Trakt, TMDB o TheTVDB). Con Trakt hai anche watchlist, liste, voti, consigli e collection, che esistono solo lì; senza, quelle voci spariscono dal pannello. Il Client ID è quello dell'app creata su trakt.tv/oauth/applications; vuoto = l'app Trakt di Pinakes (basta collegare l'account qui sopra); «nessuna» = Pinakes senza Trakt.",
    "trakt_client_secret": "Vuoto se l'app usa il login PKCE (consigliato).",
    "grafana_cloud": "Da Grafana Cloud: Connections → Add new connection → OpenTelemetry (OTLP), crea un token e incolla «istanza:token» "
                     "(es. 123456:glc_...) o la riga «Authorization=Basic ...». Vuoto = quello del docker-compose "
                     "(PINAKES_GRAFANA_TOKEN), se c'è. Dopo il salvataggio il token non si vede più, né qui né nei log.",
    "trakt_collection": "Se attivo, a ogni giro Pinakes segna su Trakt come «collezionati» gli episodi e i film che hai su disco. Spegnilo se Trakt ti serve solo come fonte di dati: non cambia nulla in Pinakes (watchlist, visti e aggiornamento delle serie restano come sono). Il piano gratuito di Trakt accetta 1000 elementi in collection: oltre, l'invio fallisce con l'errore 420 a ogni giro.",
    "tvdb_api_key": "Facoltativa, ma serve almeno una delle tre fonti di dati (Trakt, TMDB o TheTVDB). Da sola basta per le serie (non per i film). Con Trakt o TMDB fa da fonte di riserva per le puntate: TheTVDB (la fonte delle serie di Sonarr) di solito conosce le stagioni nuove settimane prima di Trakt. Come averla: vedi le istruzioni in cima a questa scheda.",
    "tvdb_pin": "Di solito resta vuoto. Serve solo se l'accesso con la sola chiave non riesce e TheTVDB chiede il PIN dell'abbonamento.",
    "tmdb_api_key": "Facoltativa, ma serve almeno una delle tre fonti di dati (Trakt, TMDB o TheTVDB). Senza Trakt è la fonte principale di serie e film (ricerca, schede, episodi, tendenze). Serve anche per le saghe (Harry Potter, Rocky, Hunger Games...): Trakt non sa quali film stanno insieme, TMDB sì. È gratuita: crea un account su themoviedb.org, poi Impostazioni → API → «Richiedi una chiave API» (uso personale) e incolla qui la «Chiave API» o il «Token di lettura».",
}

SEGNAPOSTO: dict = {}      # impostazione -> fn(settings): il valore proposto quando è vuota (anche dai plugin)


def _container_tz(_settings) -> str:
    from castarr import config
    return config._TZ_CONTAINER or "UTC"


SEGNAPOSTO["fuso_orario"] = _container_tz


def overrides(db: Database) -> dict:
    return db.get_json(KEY) or {}


def apply(base: Settings, saved: dict) -> Settings:
    """Le impostazioni effettive: il file con sopra le modifiche del pannello. Quelle dei plugin (anche di
    un plugin che ora non c'è) vanno nelle estensioni."""
    from dataclasses import fields as _fields

    from castarr.config import REMOVED
    names = {f.name for f in _fields(Settings)} - {"estensioni"}
    known = {k: v for k, v in saved.items() if k in names and k in SCHEMA}
    ext = {k: v for k, v in saved.items() if k not in names and k not in REMOVED}
    for name in ("categorie", "cartelle_rete",
                 "archivi", "regole_archivio", "plugin_sorgenti", "plugin_installa"):
        if name in known:
            known[name] = tuple(known[name] or ())
    return replace(base, estensioni={**base.estensioni, **ext}, **known).validated()


def _mask(value):
    if isinstance(value, dict):
        return {k: (MASK if k in SECRET_KEYS and v else _mask(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask(v) for v in value]
    return value


# Il vecchio modo delle cartelle (issue #43): cartelle di serie e film fuori dai cataloghi e archivio comune.
# Non si mostrano e non si cambiano più dal pannello: la migrazione alla cartella principale li converte.
VECCHIO_MODO = ("cartella_serie", "cartella_film")


def _default_main() -> str:
    from castarr.config import CARTELLA_PRINCIPALE
    return CARTELLA_PRINCIPALE


# Gruppi senza una voce loro: «Fumetti e libri» (file di identità e cestino) sta in fondo a Cataloghi, le sue chiavi
# di ComicVine e Hardcover in Fonti di dati.
ALTROVE = {"Fumetti e libri"}


def group_names() -> list[str]:
    """Le sezioni delle impostazioni (per il menù principale, issue #52), nell'ordine dello schema."""
    out: list[str] = []
    for name, (group, *_rest) in SCHEMA.items():
        if name in NASCOSTE or name in VECCHIO_MODO or group in out or group in ALTROVE:
            continue
        out.append(group)
    return out


def describe(base: Settings, current: Settings, saved: dict) -> dict:
    groups: dict[str, list] = {}
    for name, (group, kind, label, extra) in SCHEMA.items():
        if name in NASCOSTE:
            continue
        if name in VECCHIO_MODO:          # issue #43: il vecchio modo non si mostra più (resta solo per la migrazione)
            continue
        value = getattr(current, name)
        if isinstance(value, tuple):
            value = list(value)
        if name in SECRET_FIELDS:
            value = MASK if value else ""
        else:
            value = _mask(value)
        field = {"nome": name, "tipo": kind, "etichetta": label, "valore": value,
                 "modificato": name in saved, "aiuto": AIUTO.get(name), "avanzata": name in AVANZATE}
        if name in SEGNAPOSTO:              # vuota = la proposta di Pinakes (o del plugin): la si mostra
            try:
                field["segnaposto"] = SEGNAPOSTO[name](current) or ""
            except Exception:  # noqa: BLE001
                pass
        if "scelte" in extra:
            field["scelte"] = extra["scelte"]() if callable(extra["scelte"]) else list(extra["scelte"])
        if "opzioni" in extra:
            field["opzioni"] = extra["opzioni"]() if callable(extra["opzioni"]) else list(extra["opzioni"])
        for k in ("widget", "originale", "min", "max", "passo", "unita"):
            if k in extra:
                field[k] = extra[k]
        if "campi" in extra:
            # (nome, tipo, etichetta, scelte[, altro]): altro aggiunge chiavi al campo (es. segreto, estensioni)
            field["campi"] = [{"nome": c[0], "tipo": c[1], "etichetta": c[2], "scelte": c[3], **(c[4] if len(c) > 4 else {})}
                              for c in extra["campi"]]
        if kind == "elenco":
            from castarr import cartelle
            field["valore"] = [{**c, "generi": ", ".join(c.get("generi") or []), "livelli_scelti": cartelle.levels_of(c)}
                               for c in field["valore"] or []]
            field["livelli"] = {k: [{"valore": a, "etichetta": b} for a, b in v] for k, v in cartelle.LIVELLI.items()}
            field["finale"] = cartelle.FINALE
            field["principale"] = current.cartella_principale or (None if current.categorie else _default_main())
        if kind == "archivi":
            from castarr import cartelle
            field["valore"] = cartelle.archives_state(current)
            field["scaffali"] = [c["nome"] for c in current.categorie]
        if kind == "regole":
            from castarr import archiviazione
            field["valore"] = [{**r, "descrizione": archiviazione.describe(r)} for r in field["valore"] or []]
            field["scaffali"] = [c["nome"] for c in current.categorie]
        if callable(extra.get("descrivi")):    # un campo di un plugin con un suo tipo: lo completa il plugin
            extra["descrivi"](field, current)
        groups.setdefault(group, []).append(field)
    from castarr import languages
    return {"gruppi": [{"nome": g, "campi": f} for g, f in groups.items()], "segreto": MASK,
            "lingue": languages.catalog()}


def _unmask(new, old):
    """Rimette i segreti non cambiati (MASK) al valore che avevano."""
    if new == MASK:
        return old
    if isinstance(new, dict):
        old = old if isinstance(old, dict) else {}
        return {k: _unmask(v, old.get(k)) for k, v in new.items()}
    if isinstance(new, list):
        olds = list(old) if isinstance(old, (list, tuple)) else []
        out = []
        for i, v in enumerate(new):
            # le voci con un nome si riconoscono per nome, non per posizione (si possono riordinare)
            match = next((o for o in olds if isinstance(v, dict) and isinstance(o, dict)
                          and o.get("nome") and o.get("nome") == v.get("nome")), None)
            out.append(_unmask(v, match if match is not None else (olds[i] if i < len(olds) else None)))
        return out
    return new


def _clean(name: str, kind: str, value):
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    if kind == "bool":
        return bool(value)
    if kind == "lista":
        if isinstance(value, str):
            value = value.splitlines()
        return [str(v).strip() for v in value if str(v).strip()]
    if kind == "mappa" and isinstance(value, str):
        pairs = [line.split("=", 1) for line in value.splitlines() if "=" in line]
        value = {a.strip(): b.strip() for a, b in pairs if a.strip()}
    if kind in ("blocco", "mappa"):
        if value in (None, ""):
            return None
        if not isinstance(value, dict):
            raise ConfigError(f"{name}: atteso un insieme di campi")
        out = {k: v for k, v in value.items() if v not in (None, "")}
        for k in ("porta", "timeout"):
            if k in out:
                out[k] = int(out[k])
        if kind == "blocco" and not out:
            # acceso con tutti i campi vuoti (i valori proposti): resta acceso. Spento è None, non un blocco vuoto
            # (es. aMule e torrent di Pinakes, accesi con la cartella predefinita)
            return {"attivo": True}
        return out or None
    if kind == "elenco":
        if not isinstance(value, list):
            raise ConfigError(f"{name}: attesa una lista")
        return [{k: v for k, v in f.items() if v not in (None, "")} for f in value if isinstance(f, dict)]
    if kind == "rete":
        if not isinstance(value, list):
            raise ConfigError("cartelle di rete: attesa una lista")
        import re as _re
        out = []
        for f in value:
            if not isinstance(f, dict):
                continue
            f = {k: v for k, v in f.items() if v not in (None, "")}
            if not _re.match(r"^[a-z0-9][a-z0-9_-]{0,30}$", f.get("nome", "")):
                raise ConfigError(f"cartelle di rete: nome «{f.get('nome', '')}» non valido (minuscole, numeri, - e _)")
            if f.get("tipo") not in ("nfs", "smb"):
                raise ConfigError("cartelle di rete: tipo nfs o smb")
            if not f.get("server") or not f.get("percorso"):
                raise ConfigError(f"cartelle di rete: «{f['nome']}» senza server o percorso")
            out.append(f)
        return out
    if kind in ("archivi", "regole"):
        if not isinstance(value, list):
            raise ConfigError(f"{name}: attesa una lista")
        return [{k: v for k, v in f.items() if v not in (None, "")} for f in value if isinstance(f, dict)]
    pulisci = (SCHEMA.get(name) or (None, None, None, {}))[3].get("pulisci")
    if callable(pulisci):                    # un campo di un plugin con un suo tipo
        return pulisci(value)
    if value is None:
        return None
    value = str(value).strip()
    return value or None if name.startswith(("cartella_", "trakt_", "archivio_")) else value


def update(db: Database, base: Settings, current: Settings, values: dict) -> Settings:
    """Salva i valori cambiati; solleva ConfigError se il risultato non è valido."""
    saved = overrides(db)
    from castarr.config import REMOVED
    new = {k: v for k, v in saved.items() if k not in REMOVED}   # issue #50: le voci tolte se ne vanno
    for name, value in values.items():
        if name not in SCHEMA:
            raise ConfigError(f"impostazione sconosciuta: {name}")
        kind = SCHEMA[name][1]
        old = getattr(current, name)
        value = _unmask(value, old)
        try:
            new[name] = _clean(name, kind, value)
        except (TypeError, ValueError) as e:
            raise ConfigError(f"{name}: valore non valido ({e})") from e
    if "categorie" in values and not current.cartella_principale and not current.categorie \
            and not current.cartella_serie and not current.cartella_film and "cartella_principale" not in values:
        new["cartella_principale"] = _default_main()      # i primi cataloghi: nella cartella principale predefinita
    result = apply(base, new)   # valida prima di salvare
    db.set_json(KEY, new)
    db.commit()
    return result


def reset(db: Database, base: Settings, name: str) -> Settings:
    saved = overrides(db)
    saved.pop(name, None)
    db.set_json(KEY, saved)
    db.commit()
    return apply(base, saved)
