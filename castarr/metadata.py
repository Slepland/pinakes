"""Le fonti dei dati di serie e film: Trakt, TMDB e TheTVDB. Tutte facoltative, almeno una.

Tutto quello che chiede «quali titoli esistono, che episodi hanno, quando escono» (ricerca,
schede, episodi, titoli tradotti, liste, simili, import) passa da `Metadata`, che sceglie la
fonte con un ordine fisso, mai a caso:

  • Trakt, se c'è: è la fonte principale e gli id di Pinakes sono gli id Trakt (positivi).
  • Senza Trakt, TMDB: film e serie con id negativo (-id TMDB, come i film presi da TMDB
    quando Trakt non li ha), episodi con -(TMDB_EPISODE_BASE + id TMDB).
  • Con solo TheTVDB: solo le serie (TheTVDB qui non serve per i film), con id
    -(TVDB_SHOW_BASE + id TheTVDB) ed episodi -id TheTVDB (gli stessi che usa già il ripiego
    delle puntate annunciate, castarr/tvdb.py).

Un titolo già in libreria si aggiorna dalla prima fonte, nello stesso ordine, che lo conosce:
dalla fonte del suo id, oppure (se quella non è più configurata) tramite gli id tmdb / tvdb
salvati nella sua riga. Se cambia l'id di un episodio la riga resta (file, stato) e prende il
nuovo id (Database.upsert_episode).

Watchlist, liste, voti, consigli e collection esistono solo su Trakt: senza Trakt non si
rompono, il pannello le nasconde e spiega perché (`capabilities`).
"""

from __future__ import annotations

import contextlib
from urllib.parse import quote

from castarr import languages
from castarr.db import TMDB_EPISODE_BASE, TVDB_SHOW_BASE, Database
from castarr.net import HttpError
from castarr.trakt import TraktError

SOURCES = ("trakt", "tmdb", "tvdb")
NAMES = {"trakt": "Trakt", "tmdb": "TMDB", "tvdb": "TheTVDB"}
SETTING = {"trakt": "trakt_client_id", "tmdb": "tmdb_api_key", "tvdb": "tvdb_api_key"}
DEFAULT_HOUR = "T20:00:00Z"   # ora (UTC) di una puntata di cui la fonte dà solo il giorno

NONE_MESSAGE = ("Nessuna fonte di dati configurata: Pinakes non sa quali serie e film esistono né quando "
                "escono, quindi non aggiorna la libreria e non segue niente. Inserisci almeno una delle tre "
                "(Trakt, TMDB o TheTVDB) in Impostazioni.")
_NEED_TRAKT = "Serve Trakt (Impostazioni → Trakt): watchlist, liste, voti, consigli e collection esistono solo lì."

# funzione -> (fonti che la offrono, spiegazione quando manca)
FEATURES = {
    "serie": ({"trakt", "tmdb", "tvdb"}, NONE_MESSAGE),
    "film": ({"trakt", "tmdb"}, "TheTVDB da solo qui gestisce solo le serie: per i film serve TMDB o Trakt."),
    "catalogo": ({"trakt", "tmdb"}, "Tendenze, popolari e in arrivo vengono da Trakt o TMDB: TheTVDB non le ha."),
    "boxoffice": ({"trakt", "tmdb"}, "Il box office viene da Trakt o TMDB."),
    "generi": ({"trakt"}, "Il filtro per genere del catalogo usa i generi di Trakt."),
    "simili": ({"trakt", "tmdb"}, "I titoli simili vengono da Trakt o TMDB."),
    "consigliati": ({"trakt"}, _NEED_TRAKT),
    "voti": ({"trakt"}, _NEED_TRAKT),
    "watchlist": ({"trakt"}, _NEED_TRAKT),
    "collection": ({"trakt"}, _NEED_TRAKT),
    "saghe": ({"tmdb"}, "Le saghe (collezioni di film) vengono da TMDB: serve la sua chiave (Impostazioni → TMDB)."),
    "puntate_annunciate": ({"tvdb"}, "Con la chiave TheTVDB Pinakes aggiunge le puntate annunciate prima che "
                                     "le pubblichino Trakt o TMDB."),
}


class MetadataError(TraktError):
    """Errore di una fonte di dati (TMDB, TheTVDB) o fonte mancante. È un TraktError, così i
    punti che già gestivano gli errori di Trakt (import, ricerca) gestiscono anche questi."""


class Unsupported(MetadataError):
    """La funzione chiesta non c'è con le fonti configurate (es. i voti senza Trakt)."""


# ------------------------------------------------------------------ cosa c'è

def configured(settings) -> dict[str, bool]:
    return {src: bool((getattr(settings, SETTING[src], None) or "").strip()) for src in SOURCES}


def _primary(kind: str, on) -> str | None:
    order = ("trakt", "tmdb") if kind == "movie" else ("trakt", "tmdb", "tvdb")
    return next((s for s in order if s in on), None)


def capabilities(settings) -> dict:
    """Per il pannello: quali fonti ci sono, quale è la principale, cosa si può fare e perché no."""
    fonti = configured(settings)
    on = {s for s, v in fonti.items() if v}
    funzioni = {f: bool(src & on) for f, (src, _) in FEATURES.items()}
    principale = {"serie": _primary("show", on), "film": _primary("movie", on)}
    return {"fonti": fonti, "nessuna": not on, "messaggio": NONE_MESSAGE if not on else None,
            "principale": principale,
            "nome": {k: NAMES.get(v) if v else None for k, v in principale.items()},
            "funzioni": funzioni,
            "spiegazioni": {f: FEATURES[f][1] for f, ok in funzioni.items() if not ok}}


# ------------------------------------------------------------------ id

def _kind(kind: str) -> str:
    return "movie" if kind in ("movie", "movies", "film") else "show"


def tmdb_show_id(tmdb_id: int) -> int:
    return -int(tmdb_id)


def tvdb_show_id(tvdb_id: int) -> int:
    return -(TVDB_SHOW_BASE + int(tvdb_id))


def tmdb_episode_id(tmdb_episode: int) -> int:
    return -(TMDB_EPISODE_BASE + int(tmdb_episode))


def id_source(kind: str, rid: int) -> tuple[str, int]:
    """Da quale fonte viene un id di Pinakes, e il suo id lì."""
    rid = int(rid)
    if rid > 0:
        return "trakt", rid
    if _kind(kind) == "show" and -rid > TVDB_SHOW_BASE:
        return "tvdb", -rid - TVDB_SHOW_BASE
    return "tmdb", -rid


def url(kind: str, rid: int, slug: str | None = None) -> str:
    """La pagina del titolo sul sito della sua fonte."""
    src, ext = id_source(kind, rid)
    movie = _kind(kind) == "movie"
    if src == "trakt":
        return f"https://trakt.tv/{'movies' if movie else 'shows'}/{slug or ext}"
    if src == "tvdb":
        return f"https://thetvdb.com/dereferrer/series/{ext}"
    return f"https://www.themoviedb.org/{'movie' if movie else 'tv'}/{ext}"


def source_name(kind: str, rid: int) -> str:
    return NAMES[id_source(kind, rid)[0]]


# ------------------------------------------------------------------ conversioni TMDB

def _year(d: str | None) -> int | None:
    try:
        return int(str(d)[:4]) if d else None
    except ValueError:
        return None


def _lang(code: str | None) -> str | None:
    return languages.normalize(code) if code else None


def _tmdb_img(path: str | None, base: str | None = None) -> str | None:
    from castarr import sagas
    return (base or sagas.IMG) + path if path else None


def _tmdb_rating(x: dict) -> dict:
    v = x.get("vote_average")
    return {"rating": round(float(v), 1) if v else None, "votes": x.get("vote_count")}


def tmdb_item(kind: str, x: dict) -> dict:
    """Un risultato di ricerca o di lista TMDB nella forma dei titoli di Pinakes."""
    from castarr import sagas
    movie = _kind(kind) == "movie"
    tid = int(x["id"])
    when = x.get("release_date" if movie else "first_air_date") or None
    out = {"id": -tid, "slug": f"tmdb-{tid}", "tmdb": tid, "tvdb": None, "imdb": None,
           "title": (x.get("title") if movie else x.get("name")) or x.get("original_title") or x.get("original_name") or "?",
           "year": _year(when), "language": _lang(x.get("original_language")), "overview": x.get("overview"),
           "poster": _tmdb_img(x.get("poster_path")), "fanart": _tmdb_img(x.get("backdrop_path"), sagas.BACKDROP),
           "genres": [], "certification": None, **_tmdb_rating(x)}
    if movie:
        out["released"] = when
    else:
        out.update({"first_aired": when, "status": None, "network": None})
    return out


def _us_rating(d: dict) -> str | None:
    for r in ((d.get("content_ratings") or {}).get("results") or []):
        if r.get("iso_3166_1") == "US" and r.get("rating"):
            return r["rating"]
    return None


def tmdb_show(tmdb, tmdb_id: int) -> dict:
    """Scheda completa di una serie TMDB (titolo inglese e, a parte, quello nella mia lingua)."""
    from castarr import sagas
    loc = tmdb._get(f"/tv/{int(tmdb_id)}", {"append_to_response": "external_ids,content_ratings"})
    if not loc:
        raise MetadataError(f"serie TMDB {tmdb_id} non trovata")
    en = tmdb._get(f"/tv/{int(tmdb_id)}", {"language": "en-US"}) or loc
    ext = loc.get("external_ids") or {}
    nets = loc.get("networks") or []
    return {"id": tmdb_show_id(tmdb_id), "slug": f"tmdb-{int(tmdb_id)}", "tmdb": int(tmdb_id),
            "tvdb": ext.get("tvdb_id") or None, "imdb": ext.get("imdb_id") or None,
            "title": en.get("name") or loc.get("original_name") or loc.get("name") or "?",
            "local_title": loc.get("name"), "year": _year(loc.get("first_air_date")),
            "status": (loc.get("status") or "").lower() or None, "network": nets[0].get("name") if nets else None,
            "language": _lang(loc.get("original_language")), "overview": en.get("overview"),
            "local_overview": loc.get("overview"), "first_aired": loc.get("first_air_date") or None,
            "poster": _tmdb_img(loc.get("poster_path")), "fanart": _tmdb_img(loc.get("backdrop_path"), sagas.BACKDROP),
            "genres": sagas.tmdb_genres(en.get("genres")), "certification": _us_rating(loc),
            "runtime": (loc.get("episode_run_time") or [None])[0], "aired_episodes": loc.get("number_of_episodes"),
            "tagline": loc.get("tagline"), **_tmdb_rating(loc)}


def tmdb_episodes(tmdb, tmdb_id: int, show_id: int, hour: str) -> list[dict]:
    """Tutti gli episodi di una serie TMDB (stagioni a gruppi di 20 per chiamata)."""
    d = tmdb._get(f"/tv/{int(tmdb_id)}", {"language": "en-US"})
    numbers = [s["season_number"] for s in d.get("seasons") or [] if s.get("season_number") is not None]
    out = []
    for i in range(0, len(numbers), 20):
        chunk = numbers[i:i + 20]
        data = tmdb._get(f"/tv/{int(tmdb_id)}", {"language": "en-US",
                                                 "append_to_response": ",".join(f"season/{n}" for n in chunk)})
        for n in chunk:
            for e in (data.get(f"season/{n}") or {}).get("episodes") or []:
                if e.get("episode_number") is None or not e.get("id"):
                    continue
                out.append({"id": tmdb_episode_id(e["id"]), "show_id": show_id,
                            "season": e.get("season_number", n), "number": e["episode_number"],
                            "title": e.get("name"),
                            "first_aired": f"{e['air_date']}{hour}" if e.get("air_date") else None})
    return out


RELEASE_TYPES = {1: "premiere", 2: "limited", 3: "theatrical", 4: "digital", 5: "physical", 6: "tv"}

# liste del catalogo su TMDB: (percorso, parametri)
TMDB_LISTS = {
    ("movies", "trending"): ("/trending/movie/week", {}),
    ("shows", "trending"): ("/trending/tv/week", {}),
    ("movies", "popular"): ("/movie/popular", {}),
    ("shows", "popular"): ("/tv/popular", {}),
    ("movies", "anticipated"): ("/movie/upcoming", {}),
    ("shows", "anticipated"): ("/tv/on_the_air", {}),
    ("movies", "boxoffice"): ("/movie/now_playing", {}),
    ("movies", "toprated"): ("/movie/top_rated", {}),
    ("shows", "toprated"): ("/tv/top_rated", {}),
    ("shows", "airing"): ("/tv/airing_today", {}),
}
TMDB_MAP = "tmdb_a_trakt"     # {"movies:123": id Trakt (0 = Trakt non lo ha)}


# ------------------------------------------------------------------ conversioni TheTVDB

_TVDB_STATUS = {"continuing": "returning series", "ended": "ended", "upcoming": "upcoming"}


def _tvdb_tr(d: dict, field: str, lang: str | None) -> str | None:
    key = "nameTranslations" if field == "name" else "overviewTranslations"
    for t in ((d.get("translations") or {}).get(key) or []):
        if lang and t.get("language") == lang and t.get(field):
            return t[field]
    return None


def _remote(d: dict, source: str) -> str | None:
    for r in d.get("remoteIds") or []:
        if source.lower() in (r.get("sourceName") or "").lower():
            return r.get("id")
    return None


def tvdb_show(d: dict, language: str | None) -> dict:
    """La scheda TheTVDB (/series/{id}/extended) nella forma delle serie di Pinakes."""
    tid = int(d["id"])
    tmdb = _remote(d, "TheMovieDB")
    net = (d.get("originalNetwork") or d.get("latestNetwork") or {}).get("name")
    return {"id": tvdb_show_id(tid), "slug": f"tvdb-{tid}", "tvdb": tid,
            "tmdb": int(tmdb) if tmdb and str(tmdb).isdigit() else None, "imdb": _remote(d, "IMDB"),
            "title": _tvdb_tr(d, "name", "eng") or d.get("name") or "?",
            "local_title": _tvdb_tr(d, "name", language) or (d.get("name") if d.get("originalLanguage") == language else None),
            "year": _year(d.get("year") or d.get("firstAired")),
            "status": _TVDB_STATUS.get(((d.get("status") or {}).get("name") or "").lower()),
            "network": net, "language": _lang(d.get("originalLanguage")),
            "overview": _tvdb_tr(d, "overview", "eng") or d.get("overview"),
            "local_overview": _tvdb_tr(d, "overview", language),
            "first_aired": d.get("firstAired") or None, "poster": d.get("image"), "fanart": None,
            "genres": [g.get("slug") or (g.get("name") or "").lower() for g in d.get("genres") or []],
            "rating": None, "votes": None, "certification": None,
            "runtime": d.get("averageRuntime"), "aired_episodes": None, "tagline": None}


def tvdb_search_item(x: dict) -> dict:
    tid = int(x.get("tvdb_id") or str(x.get("id", "")).rsplit("-", 1)[-1])
    lang = x.get("primary_language")
    return {"id": tvdb_show_id(tid), "slug": f"tvdb-{tid}", "tvdb": tid, "tmdb": None, "imdb": None,
            "title": (x.get("translations") or {}).get("eng") or x.get("name") or "?",
            "year": _year(x.get("year") or x.get("first_air_time")), "language": _lang(lang),
            "overview": (x.get("overviews") or {}).get("eng") or x.get("overview"),
            "poster": x.get("image_url") or x.get("thumbnail"), "fanart": None, "genres": [],
            "status": _TVDB_STATUS.get((x.get("status") or "").lower()), "network": x.get("network"),
            "first_aired": x.get("first_air_time") or None, "rating": None, "votes": None, "certification": None}


# ------------------------------------------------------------------ la facciata

class Metadata:
    """Le fonti configurate dietro un'unica interfaccia, compatibile con quella di TraktClient
    per tutto ciò che la libreria usa (search, show, movie, show_episodes, lookup...)."""

    def __init__(self, db: Database, settings, trakt=None, tmdb=None, tvdb=None):
        self.db, self.settings = db, settings
        self.trakt, self.tmdb, self.tvdb = trakt, tmdb, tvdb
        self.language = getattr(settings, "lingua_mia", None)

    @classmethod
    def build(cls, db: Database, settings, trakt_factory=None, tmdb_http=None, tvdb_http=None) -> "Metadata":
        trakt = tmdb = tvdb = None
        on = configured(settings)
        if on["trakt"]:
            if trakt_factory is not None:
                trakt = trakt_factory(db)
            else:
                from castarr.trakt import TraktClient
                trakt = TraktClient(settings.trakt_client_id, settings.trakt_client_secret, db)
        if on["tmdb"]:
            from castarr import sagas
            tmdb = sagas.Tmdb(settings.tmdb_api_key, http=tmdb_http,
                              language=sagas.tmdb_language(getattr(settings, "lingua_mia", None)))
        if on["tvdb"]:
            from castarr import tvdb as tvdb_mod
            tvdb = tvdb_mod.Tvdb(settings.tvdb_api_key, db, http=tvdb_http, pin=getattr(settings, "tvdb_pin", None))
        return cls(db, settings, trakt, tmdb, tvdb)

    # ---------------------------------------------------------- cosa c'è
    @property
    def sources(self) -> set[str]:
        return {s for s in SOURCES if getattr(self, s) is not None}

    @property
    def ids_are_trakt(self) -> bool:
        return self.trakt is not None

    def primary(self, kind: str) -> str | None:
        return _primary(_kind(kind), self.sources)

    def supports(self, feature: str) -> bool:
        return bool(FEATURES[feature][0] & self.sources)

    def require(self, feature: str) -> None:
        if not self.supports(feature):
            raise Unsupported(FEATURES[feature][1])

    def label(self) -> str:
        return " + ".join(NAMES[s] for s in SOURCES if s in self.sources) or "nessuna fonte"

    @contextlib.contextmanager
    def _errors(self, src: str):
        """Gli errori di TMDB e TheTVDB diventano MetadataError (quelli di Trakt restano)."""
        from castarr.sagas import TmdbError
        from castarr.tvdb import TvdbError
        try:
            yield
        except (TmdbError, TvdbError, HttpError) as e:
            raise MetadataError(f"{NAMES[src]}: {e}") from e

    def _need(self, kind: str) -> str:
        src = self.primary(kind)
        if src is None:
            raise Unsupported(FEATURES["film" if _kind(kind) == "movie" else "serie"][1]
                              if self.sources else NONE_MESSAGE)
        return src

    def _ref(self, kind: str, rid: int) -> tuple[str, int]:
        """La fonte (in ordine Trakt > TMDB > TheTVDB) da cui aggiornare un titolo, e l'id lì."""
        kind = _kind(kind)
        src, ext = id_source(kind, rid)
        if getattr(self, src) is not None and (kind == "show" or src != "tvdb"):
            return src, ext
        row = self.db.show(rid) if kind == "show" else self.db.movie(rid)
        if row is not None:
            if self.tmdb is not None and row["tmdb"]:
                return "tmdb", int(row["tmdb"])
            if kind == "show" and self.tvdb is not None and row["tvdb"]:
                return "tvdb", int(row["tvdb"])
        if not self.sources:
            raise Unsupported(NONE_MESSAGE)
        raise MetadataError(f"nessuna delle fonti configurate ({self.label()}) conosce questo titolo: "
                            f"serve {NAMES[src]}")

    # ---------------------------------------------------------- titoli
    def search(self, kind: str, query: str, limit: int = 10, page: int = 1) -> list[dict]:
        kind = _kind(kind)
        src = self._need(kind)
        if src == "trakt":
            return self.trakt.search(kind, query, limit=limit, page=page)
        with self._errors(src):
            if src == "tmdb":
                d = self.tmdb._get(f"/search/{'movie' if kind == 'movie' else 'tv'}",
                                   {"query": query, "page": page, "include_adult": "false", "language": "en-US"})
                return [tmdb_item(kind, x) for x in (d.get("results") or [])[:limit] if x.get("id")]
            return [tvdb_search_item(x) for x in self.tvdb.search(query, limit, (page - 1) * limit)
                    if x.get("tvdb_id") or x.get("id")]

    def show(self, show_id: int) -> dict:
        src, ext = self._ref("show", show_id)
        if src == "trakt":
            return self.trakt.show(ext)
        with self._errors(src):
            if src == "tmdb":
                out = tmdb_show(self.tmdb, ext)
            else:
                d = self.tvdb.series(ext)
                if not d:
                    raise MetadataError(f"serie TheTVDB {ext} non trovata")
                out = tvdb_show(d, self.language)
        if show_id is not None and int(show_id) != out["id"] and self.db.show(show_id) is not None:
            out["id"] = int(show_id)      # titolo già in libreria con un altro id: resta quello
        return out

    def movie(self, movie_id: int) -> dict:
        src, ext = self._ref("movie", movie_id)
        if src == "trakt":
            return self.trakt.movie(ext)
        with self._errors(src):
            out = self.tmdb.movie_for_castarr(ext)
        if int(movie_id) != out["id"] and self.db.movie(movie_id) is not None:
            out["id"] = int(movie_id)
        return out

    def show_episodes(self, show_id: int) -> list[dict]:
        src, ext = self._ref("show", show_id)
        if src == "trakt":
            return self.trakt.show_episodes(ext)
        from castarr.tvdb import _air_time
        hour = _air_time(self.db, show_id) if self.db.show(show_id) is not None else DEFAULT_HOUR
        with self._errors(src):
            if src == "tmdb":
                return tmdb_episodes(self.tmdb, ext, show_id, hour)
            return [{"id": -int(e["id"]), "show_id": show_id, "season": e["season"], "number": e["number"],
                     "title": e["title"], "first_aired": f"{e['aired']}{hour}" if e["aired"] else None}
                    for e in self.tvdb.episodes(ext)]

    def translated_title(self, table: str, rid: int, language: str) -> str:
        """Titolo nella lingua indicata, '' se non c'è (come TraktClient.translated_title)."""
        kind = "movie" if table == "movies" else "show"
        try:
            src, ext = self._ref(kind, rid)
            if src == "trakt":
                return self.trakt.translated_title(table, ext, language)
            with self._errors(src):
                if src == "tvdb":
                    return _tvdb_tr(self.tvdb.series(ext), "name", language) or ""
                from castarr import sagas
                d = self.tmdb._get(f"/{'movie' if kind == 'movie' else 'tv'}/{ext}",
                                   {"language": sagas.tmdb_language(language)})
                return (d.get("title") if kind == "movie" else d.get("name")) or ""
        except TraktError:
            return ""

    def summary(self, kind: str, rid: int, language: str) -> dict:
        """La scheda completa (come TraktClient.summary) più 'fonte' e 'url'."""
        k = _kind(kind)
        src, ext = self._ref(k, rid)
        if src == "trakt":
            out = self.trakt.summary("movies" if k == "movie" else "shows", ext, language)
        else:
            with self._errors(src):
                if k == "movie":
                    out = self.tmdb.movie_for_castarr(ext)
                    out["releases"] = self._tmdb_releases(ext, language)
                elif src == "tmdb":
                    out = tmdb_show(self.tmdb, ext)
                    out["releases"] = []
                else:
                    out = tvdb_show(self.tvdb.series(ext) or {"id": ext}, language)
                    out["releases"] = []
            title = out.get("local_title") or ""
            out.update({"local_title": "" if title == out.get("title") else title,
                        "local_overview": out.get("local_overview") or "", "trailer": None,
                        "aired_episodes": out.get("aired_episodes")})
            if int(rid) != out["id"]:
                out["id"] = int(rid)
        out.setdefault("genres", [])
        out.setdefault("runtime", None)
        out["fonte"] = NAMES[src]
        out["url"] = url(k, rid, out.get("slug")) if src == id_source(k, rid)[0] else \
            url(k, -ext if src == "tmdb" else -(TVDB_SHOW_BASE + ext))
        return out

    def _tmdb_releases(self, tmdb_id: int, language: str) -> list[dict]:
        two = languages.iso1(language or "") or ""
        country = {"en": "US"}.get(two, two.upper())
        try:
            d = self.tmdb._get(f"/movie/{int(tmdb_id)}/release_dates")
        except Exception:  # noqa: BLE001 - le date per paese sono un di più
            return []
        for r in d.get("results") or []:
            if r.get("iso_3166_1") == country:
                return [{"type": RELEASE_TYPES.get(x.get("type"), "theatrical"), "date": x["release_date"][:10]}
                        for x in r.get("release_dates") or [] if x.get("release_date")]
        return []

    def lookup(self, kind: str, id_type: str, value) -> dict | None:
        """Cerca per id esterno (tvdb | tmdb | imdb). None se nessuna fonte lo trova."""
        kind = _kind(kind)
        if self.trakt is not None:
            return self.trakt.lookup(kind, id_type, value)
        src = self._need(kind)
        with self._errors(src):
            if src == "tmdb":
                if id_type == "tmdb":
                    ext = int(value)
                else:
                    d = self.tmdb._get(f"/find/{quote(str(value))}",
                                       {"external_source": "imdb_id" if id_type == "imdb" else "tvdb_id"})
                    hits = d.get("movie_results" if kind == "movie" else "tv_results") or []
                    if not hits:
                        return None
                    ext = int(hits[0]["id"])
                try:
                    return self.tmdb.movie_for_castarr(ext) if kind == "movie" else tmdb_show(self.tmdb, ext)
                except MetadataError:
                    return None
            if id_type == "tvdb":
                ext = int(value)
            elif id_type == "imdb":
                ext = self.tvdb.by_remote_id(str(value))
            else:
                return None
            d = self.tvdb.series(ext) if ext else {}
            return tvdb_show(d, self.language) if d else None

    # ---------------------------------------------------------- catalogo
    def lists(self, kind: str, which: str, limit: int = 20, page: int = 1, genres: str | None = None) -> list[dict]:
        kind = "movies" if _kind(kind) == "movie" else "shows"
        self.require("boxoffice" if which == "boxoffice" else "catalogo")
        if self.trakt is not None:
            return self.trakt.lists(kind, which, limit, page=page, genres=genres)
        if kind == "movies" and self.tmdb is None:
            raise Unsupported(FEATURES["film"][1])
        spec = TMDB_LISTS.get((kind, which))
        if spec is None:
            return []
        path, params = spec
        with self._errors("tmdb"):
            out, p = [], page
            while len(out) < limit and p < page + 3:      # TMDB dà 20 titoli a pagina
                d = self.tmdb._get(path, {**params, "page": p, "language": "en-US"})
                out += [tmdb_item(kind, x) for x in d.get("results") or [] if x.get("id")]
                if p >= (d.get("total_pages") or 1):
                    break
                p += 1
            return out[:limit]

    def tmdb_lists(self, kind: str, which: str, limit: int = 20, page: int = 1) -> list[dict]:
        """Le liste di TMDB anche quando c'è Trakt (scelta «TMDB» in «Per te»). Con Trakt i
        titoli prendono il loro id Trakt (così aggiungerli non crea doppioni); quelli che Trakt
        non conosce si lasciano fuori."""
        if self.tmdb is None:
            raise Unsupported("serve la chiave TMDB (Impostazioni → TMDB)")
        kind = "movies" if _kind(kind) == "movie" else "shows"
        spec = TMDB_LISTS.get((kind, which))
        if spec is None:
            return []
        path, params = spec
        # «In onda oggi» è mondiale: si tengono solo le serie nella mia lingua o in inglese
        langs = {self.language or "ita", "eng"} if which == "airing" else None
        with self._errors("tmdb"):
            out, p = [], page
            while len(out) < limit and p < page + (10 if langs else 3):
                d = self.tmdb._get(path, {**params, "page": p, "language": "en-US"})
                out += [it for it in (tmdb_item(kind, x) for x in d.get("results") or [] if x.get("id"))
                        if langs is None or it.get("language") in langs]
                if p >= (d.get("total_pages") or 1):
                    break
                p += 1
        out = out[:limit]
        if self.trakt is None:
            return out
        return self._to_trakt(kind, out)

    def upcoming(self, kind: str, days: int = 180) -> list[dict]:
        """Cosa esce nei prossimi giorni, da tutte le fonti insieme (Trakt: i più attesi;
        TMDB: film in uscita e serie nuove, i più popolari), senza doppioni. Ogni titolo ha
        'fonti' (chi lo segnala); l'ordine per data lo fa chi chiama."""
        from datetime import date, timedelta
        kind = "movies" if _kind(kind) == "movie" else "shows"
        today, until = date.today().isoformat(), (date.today() + timedelta(days=days)).isoformat()
        seen, out = {}, []

        def add(items, src):
            for it in items:
                key = ("tmdb", it["tmdb"]) if it.get("tmdb") else ("id", it.get("id"))
                if key in seen:
                    if src not in seen[key]["fonti"]:
                        seen[key]["fonti"].append(src)
                    continue
                it = {**it, "fonti": [src]}
                seen[key] = it
                out.append(it)
        if self.trakt is not None:
            for p in (1, 2):
                try:
                    add(self.trakt.lists(kind, "anticipated", 50, page=p), "Trakt")
                except Exception:  # noqa: BLE001 - una fonte giù: restano le altre
                    break
        if self.tmdb is not None:
            path, field = ("/discover/movie", "primary_release_date") if kind == "movies" else ("/discover/tv", "first_air_date")
            raw = []
            for p in (1, 2, 3):
                try:
                    d = self.tmdb._get(path, {f"{field}.gte": today, f"{field}.lte": until, "sort_by": "popularity.desc",
                                              "include_adult": "false", "page": p, "language": "en-US"})
                except Exception:  # noqa: BLE001
                    break
                raw += [("movies" if kind == "movies" else "shows", x) for x in d.get("results") or [] if x.get("id")]
                if p >= (d.get("total_pages") or 1):
                    break
            add([it for _, it in self._tmdb_rows(raw)], "TMDB")
        return out

    def tmdb_recommendations(self, kind: str, limit: int = 50, seeds: int = 20) -> list[dict]:
        """«Consigliati» da TMDB: i titoli che TMDB raccomanda partendo da quelli che ti piacciono
        (watchlist e preferiti TMDB, voti alti su Trakt, titoli guardati di recente, poi gli ultimi
        aggiunti). Documentari, reality e talk show restano fuori.
        Vince chi è consigliato da più titoli; quelli che hai già restano fuori."""
        if self.tmdb is None:
            raise Unsupported("serve la chiave TMDB (Impostazioni → TMDB)")
        from concurrent.futures import ThreadPoolExecutor
        kind = "movies" if _kind(kind) == "movie" else "shows"
        table, path = ("movies", "movie") if kind == "movies" else ("shows", "tv")
        rows = self.db.conn.execute(f"SELECT tmdb FROM {table} WHERE tmdb IS NOT NULL ORDER BY added_at DESC").fetchall()
        owned = {int(r["tmdb"]) for r in rows}
        start = []
        try:
            from castarr import tmdb_account
            for lst in tmdb_account.user_lists(self.tmdb, self.db):
                if lst["id"] in ("tmdb-watchlist", "tmdb-preferiti"):
                    start += [int(x["id"]) for k, x in lst["elementi"] if k == kind and x.get("id")]
        except Exception:  # noqa: BLE001 - account TMDB non collegato o giù: bastano i tuoi titoli
            pass
        owned |= set(start)
        # poi quello che ti è piaciuto davvero: voti alti su Trakt, titoli guardati di recente;
        # solo alla fine gli ultimi aggiunti (che spesso sono registrazioni, spettacoli, doppioni)
        liked = []
        if self.trakt is not None:
            try:
                votes = self.trakt.ratings(kind)
                ids = [i for i, v in sorted(votes.items(), key=lambda kv: -kv[1]) if v >= 8]
                by_id = {r["id"]: r["tmdb"] for r in self.db.conn.execute(f"SELECT id, tmdb FROM {table} WHERE tmdb IS NOT NULL")}
                liked = [int(by_id[i]) for i in ids if i in by_id]
            except Exception:  # noqa: BLE001 - Trakt giù: si va avanti senza voti
                liked = []
        watched_sql = ("SELECT tmdb FROM movies WHERE tmdb IS NOT NULL AND watched_at IS NOT NULL ORDER BY watched_at DESC"
                       if kind == "movies" else
                       "SELECT s.tmdb FROM shows s JOIN episodes e ON e.show_id = s.id WHERE s.tmdb IS NOT NULL "
                       "AND e.watched_at IS NOT NULL GROUP BY s.id ORDER BY MAX(e.watched_at) DESC")
        watched = [int(r[0]) for r in self.db.conn.execute(watched_sql)]
        start = list(dict.fromkeys(start + liked + watched + [int(r["tmdb"]) for r in rows]))[:seeds]
        if not start:
            return []
        noisy = {99, 10763, 10764, 10767}       # documentari, notiziari, reality, talk show

        def recs(t):
            try:
                return self.tmdb._get(f"/{path}/{t}/recommendations", {"language": "en-US"}).get("results") or []
            except Exception:  # noqa: BLE001 - un titolo che TMDB non ha più
                return []
        score, data = {}, {}
        with ThreadPoolExecutor(6) as ex:
            for results in ex.map(recs, start):
                for pos, x in enumerate(results[:20]):
                    i = x.get("id")
                    if not i or i in owned or noisy & set(x.get("genre_ids") or []):
                        continue
                    score[i] = score.get(i, 0) + 1 + (20 - pos) / 40      # più consigli, poi la posizione
                    data[i] = x
        best = sorted(score, key=lambda i: (-score[i], -(data[i].get("popularity") or 0)))[:limit]
        out = [tmdb_item(kind, data[i]) for i in best]
        return self._to_trakt(kind, out) if self.trakt is not None else out

    def _to_trakt(self, kind: str, items: list[dict]) -> list[dict]:
        from concurrent.futures import ThreadPoolExecutor
        known = self.db.get_json(TMDB_MAP) or {} if self.db is not None else {}
        todo = [it["tmdb"] for it in items if f"{kind}:{it['tmdb']}" not in known]

        def look(t):
            try:
                hit = self.trakt.lookup("movie" if kind == "movies" else "show", "tmdb", t)
                return t, (hit or {}).get("id") or 0
            except Exception:  # noqa: BLE001 - Trakt giù: si riprova la prossima volta
                return t, None
        with ThreadPoolExecutor(6) as ex:
            for t, tid in ex.map(look, todo):
                if tid is not None:
                    known[f"{kind}:{t}"] = tid
        if self.db is not None and todo:
            self.db.set_json(TMDB_MAP, known)
            self.db.commit()
        out = []
        for it in items:
            tid = known.get(f"{kind}:{it['tmdb']}")
            if tid:
                out.append({**it, "id": tid, "slug": None})
        return out

    def related(self, kind: str, rid: int, limit: int = 20) -> list[dict]:
        k = _kind(kind)
        self.require("simili")
        if self.trakt is not None and int(rid) > 0:
            return self.trakt.related("movies" if k == "movie" else "shows", rid, limit)
        if self.tmdb is None:
            raise Unsupported(FEATURES["simili"][1])
        src, ext = self._ref(k, rid)
        if src != "tmdb":
            return []
        with self._errors("tmdb"):
            d = self.tmdb._get(f"/{'movie' if k == 'movie' else 'tv'}/{ext}/recommendations", {"language": "en-US"})
            return [tmdb_item(k, x) for x in (d.get("results") or [])[:limit] if x.get("id")]

    # ---------------------------------------------------------- solo Trakt
    def _trakt_for(self, feature: str):
        if self.trakt is None:
            raise Unsupported(FEATURES[feature][1])
        return self.trakt

    def watchlist_shows(self) -> list[dict]:
        return self._trakt_for("watchlist").watchlist_shows()

    def watchlist_movies(self) -> list[dict]:
        return self._trakt_for("watchlist").watchlist_movies()

    def user_lists(self, limit: int = 100) -> list[dict]:
        """Watchlist e liste personali di Trakt e (se collegato) dell'account TMDB."""
        out, errors = [], []
        if self.trakt is not None:
            try:
                out += self.trakt.user_lists(limit)
            except Exception as e:  # noqa: BLE001 - Trakt giù: restano quelle di TMDB
                errors.append(e)
        if self.tmdb is not None and self.db is not None:
            from castarr import tmdb_account
            try:
                for lst in tmdb_account.user_lists(self.tmdb, self.db):
                    out.append({**lst, "elementi": self._tmdb_rows(lst["elementi"])})
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        if not out and errors:
            raise errors[0]
        if self.trakt is None and self.tmdb is None:
            raise Unsupported(FEATURES["watchlist"][1])
        return out

    def _tmdb_rows(self, rows: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
        """Titoli grezzi di TMDB -> titoli di Pinakes; con Trakt prendono l'id Trakt (se Trakt
        non li conosce restano titoli TMDB)."""
        out = []
        for kind in ("movies", "shows"):
            items = [tmdb_item(kind, x) for k, x in rows if k == kind and x.get("id")]
            if self.trakt is not None and items:
                mapped = {it["tmdb"]: it for it in self._to_trakt(kind, items)}
                items = [mapped.get(it["tmdb"], it) for it in items]
            out += [(kind, it) for it in items]
        return out

    def in_watchlist(self) -> set:
        return self._trakt_for("watchlist").in_watchlist()

    def remove_from_watchlist(self, kind: str, rid: int) -> None:
        if int(rid) > 0:
            self._trakt_for("watchlist").remove_from_watchlist(kind, rid)

    def ratings(self, kind: str) -> dict:
        return self._trakt_for("voti").ratings(kind)

    def rate(self, kind: str, rid: int, rating: int) -> None:
        trakt = self._trakt_for("voti")
        if int(rid) <= 0:
            raise Unsupported("Questo titolo non viene da Trakt: il voto si dà solo ai titoli di Trakt.")
        trakt.rate(kind, rid, rating)

    def recommendations(self, kind: str, limit: int = 40) -> list[dict]:
        return self._trakt_for("consigliati").recommendations(kind, limit)

    def hide_recommendation(self, kind: str, rid: int) -> None:
        if self.trakt is not None and int(rid) > 0:
            self.trakt.hide_recommendation(kind, rid)

    def add_to_collection(self, episode_ids: list[int], movie_ids: list[int]) -> dict:
        return self._trakt_for("collection").add_to_collection(episode_ids, movie_ids)
