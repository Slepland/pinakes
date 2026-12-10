"""Metadati di fumetti e libri da fonti esterne (issue #3), con la chiave/token dell'utente.

- Fumetti: ComicVine (https://comicvine.gamespot.com/api/, chiave gratuita): si cerca la serie (volume)
  e poi l'albo con quel numero; il risultato è una proposta (serie, numero, titolo, editore, anno, trama).
- Libri: Hardcover (https://hardcover.app, token API gratuito dalle impostazioni dell'account), GraphQL:
  ricerca per titolo (e autore); proposta con titolo, autore, serie, anno, trama.

Niente si applica da solo: il pannello mostra la proposta e l'utente spunta cosa tenere (come per l'agente).
"""

from __future__ import annotations

import html
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

UA = "PinakesMediaLibrary/0.1 (self-hosted media manager)"


class MetaError(RuntimeError):
    pass


def _get(url: str, headers: dict | None = None, data: bytes | None = None, timeout: float = 20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise MetaError("chiave non valida o scaduta (Impostazioni → Fumetti e libri)") from e
        raise MetaError(f"errore {e.code} da {urllib.parse.urlparse(url).netloc}") from e
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise MetaError(f"{urllib.parse.urlparse(url).netloc} non raggiungibile") from e


def _text(s) -> str | None:
    if not s:
        return None
    s = re.sub(r"<[^>]+>", " ", str(s))
    return re.sub(r"\s+", " ", html.unescape(s)).strip()[:4000] or None


def _num(n) -> str | None:
    if n is None:
        return None
    s = str(n).strip()
    return s.lstrip("0") or "0" if s.isdigit() else s


# ------------------------------------------------------------------ ComicVine

def comicvine(key: str, serie: str | None, numero: str | None, titolo: str | None = None, get=None) -> dict:
    get = get or _get
    if not key:
        raise MetaError("serve la chiave di ComicVine (Impostazioni → Fumetti e libri)")
    base = "https://comicvine.gamespot.com/api"
    q = serie or titolo
    if not q:
        raise MetaError("servono almeno la serie o il titolo")
    vols = get(f"{base}/search/?" + urllib.parse.urlencode({"api_key": key, "format": "json", "resources": "volume",
                                                              "query": q, "limit": 10,
                                                              "field_list": "id,name,start_year,publisher,count_of_issues"}))
    results = vols.get("results") or []
    if not results:
        raise MetaError(f"ComicVine non conosce «{q}»")
    key_q = re.sub(r"\W+", "", q.lower())
    results.sort(key=lambda v: (re.sub(r"\W+", "", (v.get("name") or "").lower()) != key_q, -(v.get("count_of_issues") or 0)))
    vol = results[0]
    out = {"serie": vol.get("name"), "editore": (vol.get("publisher") or {}).get("name"),
           "fonte": "comicvine", "sicurezza": "media",
           "note": f"ComicVine: «{vol.get('name')}» ({vol.get('start_year') or '?'}, {vol.get('count_of_issues') or '?'} albi)"}
    if numero:
        iss = get(f"{base}/issues/?" + urllib.parse.urlencode({
            "api_key": key, "format": "json", "limit": 5,
            "filter": f"volume:{vol['id']},issue_number:{_num(numero)}",
            "field_list": "name,issue_number,cover_date,description,person_credits,image"}))
        hits = iss.get("results") or []
        if hits:
            it = hits[0]
            writers = [p.get("name") for p in (it.get("person_credits") or []) if "writer" in (p.get("role") or "").lower()]
            out.update(numero=_num(it.get("issue_number")), titolo=it.get("name") or None,
                       anno=int(it["cover_date"][:4]) if it.get("cover_date") else None,
                       autore=", ".join(writers[:3]) or None, trama=_text(it.get("description")), sicurezza="alta")
        else:
            out["note"] += f" — l'albo n. {numero} non c'è"
    if out.get("sicurezza") == "media" and re.sub(r"\W+", "", (vol.get("name") or "").lower()) == key_q:
        out["sicurezza"] = "alta" if not numero else "media"
    return {k: v for k, v in out.items() if v is not None}


def _norm(t: str | None) -> str:
    """Il nome da confrontare: minuscolo, senza accenti, spazi e punteggiatura («Perché!» = «perche»)."""
    t = unicodedata.normalize("NFKD", (t or "").lower())
    return re.sub(r"\W+", "", "".join(c for c in t if not unicodedata.combining(c)))


PER_PAGINA = 20


def comicvine_volumi(key: str, ricerca: str, serie: str | None = None, get=None, pagina: int = 1) -> dict:
    """Le serie di ComicVine che rispondono a `ricerca` (issue #48): candidati da scegliere, mai applicati da soli.
    Ognuno ha nome, anno, editore, totale delle uscite e `somiglianza` rispetto al nome della serie in libreria:
    «uguale» (stesso nome, a meno di maiuscole, accenti e punteggiatura), «parte» (uno contiene l'altro) o «diversa».
    Prima gli uguali, poi le parti, ciascuno dal più lungo. ComicVine risponde a pagine di PER_PAGINA: `altri` dice
    se ci sono altre pagine. {candidati, pagina, altri, trovati}; candidati vuoto se ComicVine non trova niente."""
    get = get or _get
    if not key:
        raise MetaError("serve la chiave di ComicVine (Impostazioni → Fumetti e libri)")
    ricerca = (ricerca or "").strip()
    if not ricerca:
        raise MetaError("scrivi cosa cercare")
    vols = get("https://comicvine.gamespot.com/api/search/?" + urllib.parse.urlencode({
        "api_key": key, "format": "json", "resources": "volume", "query": ricerca, "limit": PER_PAGINA,
        "page": max(1, int(pagina or 1)),
        "field_list": "id,name,start_year,publisher,count_of_issues,site_detail_url"}))
    mia = _norm(serie or ricerca)
    out = []
    for v in vols.get("results") or []:
        n = _norm(v.get("name"))
        sim = "uguale" if n and n == mia else "parte" if n and mia and (n in mia or mia in n) else "diversa"
        out.append({"id": v.get("id"), "nome": v.get("name"), "anno": v.get("start_year"),
                    "editore": (v.get("publisher") or {}).get("name"), "totale": v.get("count_of_issues"),
                    "link": v.get("site_detail_url"), "somiglianza": sim})
    rank = {"uguale": 0, "parte": 1, "diversa": 2}
    out.sort(key=lambda c: (rank[c["somiglianza"]], -(c["totale"] or 0)))
    pagina = max(1, int(pagina or 1))
    trovati = int(vols.get("number_of_total_results") or 0)
    return {"candidati": out, "pagina": pagina, "trovati": trovati, "altri": bool(out) and pagina * PER_PAGINA < trovati}


def comicvine_prossimo(key: str, volume: int, oggi: str, get=None) -> dict:
    """Issue #47: per una serie di ComicVine, il prossimo numero annunciato e l'ultimo già uscito.
    ComicVine non dice se una serie è finita: dice solo quali numeri ha e con che data d'uscita (in edicola o, se
    manca, di copertina). Un numero con la data dopo `oggi` (AAAA-MM-GG) è annunciato: il più basso è il prossimo.
    {prossimo: {numero, data} | None, uscite: il numero più alto già uscito | None}."""
    get = get or _get
    if not key:
        raise MetaError("serve la chiave di ComicVine (Impostazioni → Fumetti e libri)")
    r = get("https://comicvine.gamespot.com/api/issues/?" + urllib.parse.urlencode({
        "api_key": key, "format": "json", "filter": f"volume:{int(volume)}", "sort": "store_date:desc", "limit": 20,
        "field_list": "issue_number,store_date,cover_date"}))
    future, out = [], []
    for i in r.get("results") or []:
        m = re.fullmatch(r"0*(\d{1,5})", str(i.get("issue_number") or "").strip())
        when = (i.get("store_date") or i.get("cover_date") or "")[:10]
        if not m:
            continue
        (future if when and when > oggi else out).append((int(m.group(1)), when))
    nxt = min(future) if future else None
    return {"prossimo": {"numero": str(nxt[0]), "data": nxt[1]} if nxt else None,
            "uscite": max((n for n, _ in out), default=None)}


def comicvine_scheda(key: str, serie: str, get=None, get_bytes=None) -> dict:
    """Copertina e due righe su cosa è la serie, da ComicVine (per le serie proposte da un plugin): {nome, editore, anno, albi, testo, immagine(bytes)}."""
    get = get or _get
    if not key:
        raise MetaError("serve la chiave di ComicVine (Impostazioni → Fumetti e libri)")
    vols = get("https://comicvine.gamespot.com/api/search/?" + urllib.parse.urlencode({
        "api_key": key, "format": "json", "resources": "volume", "query": serie, "limit": 10,
        "field_list": "id,name,start_year,publisher,count_of_issues,deck,description,image"}))
    results = vols.get("results") or []
    key_q = re.sub(r"\W+", "", serie.lower())
    results = [v for v in results if re.sub(r"\W+", "", (v.get("name") or "").lower()) == key_q]      # solo il nome esatto: niente scambi di serie
    if not results:
        raise MetaError(f"ComicVine non conosce «{serie}»")
    results.sort(key=lambda v: -(v.get("count_of_issues") or 0))
    v = results[0]
    img = None
    url = ((v.get("image") or {}).get("medium_url") or (v.get("image") or {}).get("small_url"))
    if url:
        try:
            get_bytes = get_bytes or _get_bytes
            img = get_bytes(url)
        except MetaError:
            img = None
    return {"nome": v.get("name"), "editore": (v.get("publisher") or {}).get("name"), "anno": v.get("start_year"),
            "albi": v.get("count_of_issues"), "testo": _text(v.get("deck")) or (_text(v.get("description")) or "")[:400] or None, "immagine": img}


def _get_bytes(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(5_000_000)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise MetaError(f"{urllib.parse.urlparse(url).netloc} non raggiungibile") from e


# ------------------------------------------------------------------ Hardcover

HARDCOVER = "https://api.hardcover.app/v1/graphql"


def hardcover(token: str, titolo: str | None, autore: str | None = None, post=None) -> dict:
    post = post or (lambda body: _get(HARDCOVER, {"Authorization": f"Bearer {token.removeprefix('Bearer ').strip()}",
                                                   "Content-Type": "application/json"}, json.dumps(body).encode()))
    if not token:
        raise MetaError("serve il token di Hardcover (Impostazioni → Fumetti e libri)")
    if not titolo:
        raise MetaError("serve almeno il titolo")
    query = f"{titolo} {autore or ''}".strip()
    res = post({"query": "query($q: String!) { search(query: $q, query_type: \"Book\", per_page: 5) { results } }",
                "variables": {"q": query}})
    if res.get("errors"):
        raise MetaError("Hardcover: " + str(res["errors"][0].get("message"))[:200])
    hits = (((res.get("data") or {}).get("search") or {}).get("results") or {}).get("hits") or []
    if not hits:
        raise MetaError(f"Hardcover non conosce «{query}»")
    doc = hits[0].get("document") or {}
    series = (doc.get("series_names") or [None])[0]
    out = {"titolo": doc.get("title"), "autore": ", ".join((doc.get("author_names") or [])[:3]) or None,
           "anno": doc.get("release_year"), "serie": series, "trama": _text(doc.get("description")),
           "fonte": "hardcover",
           "sicurezza": "alta" if re.sub(r"\W+", "", (doc.get("title") or "").lower()) == re.sub(r"\W+", "", titolo.lower()) else "media",
           "note": "Hardcover" + (f": {doc.get('users_count')} lettori" if doc.get("users_count") else "")}
    return {k: v for k, v in out.items() if v is not None}


def lookup(settings, row) -> dict:
    """La proposta per un fumetto (ComicVine) o un libro (Hardcover)."""
    if row["tipo"] == "fumetto":
        return comicvine(getattr(settings, "comicvine_api_key", None) or "", row["serie"], row["numero"], row["titolo"])
    return hardcover(getattr(settings, "hardcover_token", None) or "", row["titolo"], row["autore"])
