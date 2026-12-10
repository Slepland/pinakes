"""Link diretti al titolo sulle piattaforme (Netflix, Prime Video, Disney+, Apple TV...).

TMDB dice su quali piattaforme è un titolo ma non dà i link. Wikidata (dati liberi, CC0) ha per
moltissimi titoli l'identificativo su ogni piattaforma: da quello si costruisce l'indirizzo della
pagina del titolo. Su una TV o un telefono con l'app installata, quell'indirizzo di solito apre
direttamente l'app sulla scheda giusta. Una richiesta sola per titolo (dall'id TMDB), in cache.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = "https://query.wikidata.org/sparql"
UA = "PinakesMediaLibrary/0.1 (self-hosted media manager)"

# chiave -> (proprietà Wikidata, indirizzo; $1 = l'identificativo)
PROPS = {
    "netflix": ("P1874", "https://www.netflix.com/title/$1"),
    "prime": ("P8055", "https://www.primevideo.com/detail/$1"),
    "disney_browse": ("P13902", "https://www.disneyplus.com/browse/$1"),
    "disney_film": ("P7595", "https://www.disneyplus.com/movies/wd/$1"),
    "disney_serie": ("P7596", "https://www.disneyplus.com/series/wp/$1"),
    "apple_film": ("P9586", "https://tv.apple.com/it/movie/$1"),
    "apple_serie": ("P9751", "https://tv.apple.com/it/show/$1"),
    "google_play": ("P6562", "https://play.google.com/store/movies/details?id=$1"),
    "mubi": ("P7299", "https://mubi.com/films/$1"),
    "plex": ("P11460", "https://app.plex.tv/desktop/#!/provider/tv.plex.provider.metadata/details?key=/library/metadata/$1"),
}

# nome della piattaforma (come lo scrive TMDB) -> chiavi da provare, in ordine
NAMES = [
    (r"netflix", ["netflix"]),
    (r"prime video|amazon video|amazon prime", ["prime"]),
    (r"disney", ["disney_browse", "disney_film", "disney_serie"]),
    (r"apple tv", ["apple_film", "apple_serie"]),
    (r"google play", ["google_play"]),
    (r"mubi", ["mubi"]),
    (r"plex", ["plex"]),
]


def query(tmdb: int, kind: str, fetch=None) -> dict | None:
    """{chiave: indirizzo} per il titolo con quell'id TMDB (kind: film | serie); None se Wikidata non risponde."""
    prop = "P4947" if kind == "film" else "P4983"
    vals = " ".join(f"wdt:{p}" for p, _ in PROPS.values())
    q = (f'SELECT ?p ?v WHERE {{ ?item wdt:{prop} "{int(tmdb)}" . VALUES ?p {{ {vals} }} ?item ?p ?v . }}')
    body = (fetch or _fetch)(q)
    if body is None:
        return None
    out = {}
    by_prop = {f"http://www.wikidata.org/prop/direct/{p}": (k, fmt) for k, (p, fmt) in PROPS.items()}
    for b in (body.get("results") or {}).get("bindings") or []:
        hit = by_prop.get(b.get("p", {}).get("value"))
        v = (b.get("v") or {}).get("value")
        if hit and v and hit[0] not in out:
            out[hit[0]] = hit[1].replace("$1", urllib.parse.quote(v, safe=".-_~"))
    return out


_PAUSE = {"fino": 0.0}               # dopo un rifiuto (es. troppe richieste) non si riprova per un po'


def _fetch(q: str) -> dict | None:
    import time
    if time.time() < _PAUSE["fino"]:
        return None
    url = ENDPOINT + "?" + urllib.parse.urlencode({"query": q, "format": "json"})
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/sparql-results+json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        _PAUSE["fino"] = time.time() + 600          # Wikidata non risponde (o troppe richieste): fra 10 minuti
        return None


TTL = 30 * 86400
KV = "piattaforme:"


def cached(db, tmdb: int, kind: str, fetch=None) -> dict:
    """I link del titolo, dal database se recenti (30 giorni), altrimenti da Wikidata."""
    import time
    key = f"{KV}{kind}:{int(tmdb)}"
    old = db.get_json(key)
    if old and time.time() - old.get("t", 0) < TTL:
        return old.get("link") or {}
    got = query(tmdb, kind, fetch)
    if got is None:
        return (old or {}).get("link") or {}
    db.set_json(key, {"t": time.time(), "link": got})
    db.commit()
    return got


def for_provider(name: str, links: dict) -> str | None:
    """Il link diretto per una piattaforma di TMDB, se Wikidata lo conosce."""
    for rx, keys in NAMES:
        if re.search(rx, name or "", re.I):
            return next((links[k] for k in keys if links.get(k)), None)
    return None
