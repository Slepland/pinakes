"""Client Trakt.tv (API v2): login device, watchlist, episodi, ricerca, collection."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from castarr import languages
from castarr.db import Database, normalize_iso

API = "https://api.trakt.tv"
TOKEN_KEY = "trakt_token"
OOB = "urn:ietf:wg:oauth:2.0:oob"


class TraktError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class TraktAuthError(TraktError):
    pass


# --------------------------------------------------------------------- trasporto HTTP

@dataclass
class Response:
    status: int
    data: object
    retry_after: float | None = None


class Transport:
    """Trasporto reale via urllib. Nei test viene sostituito da uno finto."""

    def request(self, method: str, url: str, headers: dict, body: dict | None) -> Response:
        payload = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=payload, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return Response(r.status, json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                data = json.loads(raw) if raw else None
            except ValueError:
                data = raw.decode(errors="replace")
            try:
                retry = float(e.headers.get("Retry-After")) if e.headers else None
            except (TypeError, ValueError):
                retry = None
            return Response(e.code, data, retry)
        except urllib.error.URLError as e:
            raise TraktError(f"Trakt non raggiungibile: {e.reason}") from e


# --------------------------------------------------------------------- conversioni

def _ids(obj: dict) -> dict:
    ids = obj.get("ids") or {}
    return {"id": ids.get("trakt"), "slug": ids.get("slug"), "tvdb": ids.get("tvdb"),
            "tmdb": ids.get("tmdb"), "imdb": ids.get("imdb")}


def _image(obj: dict, kind: str) -> str | None:
    """Trakt con extended=images: {"images": {"poster": [...], "fanart": [...]}}."""
    urls = ((obj.get("images") or {}).get(kind)) or []
    if not urls:
        return None
    url = urls[0]
    return url if url.startswith("http") else f"https://{url.lstrip('/')}"


def _poster(obj: dict) -> str | None:
    return _image(obj, "poster")


def show_from_trakt(s: dict) -> dict:
    lang = s.get("language")
    return {**_ids(s), "title": s.get("title") or "?", "year": s.get("year"),
            "status": s.get("status"), "network": s.get("network"),
            "language": languages.normalize(lang) if lang else None,
            "overview": s.get("overview"), "first_aired": s.get("first_aired"),
            "poster": _poster(s), "fanart": _image(s, "fanart"), "genres": s.get("genres") or [],
            **_rating(s)}


def _rating(x: dict) -> dict:
    """Voto Trakt (0-10, una cifra decimale) e fascia d'età (certificazione USA: PG-13, TV-MA...)."""
    r = x.get("rating")
    return {"rating": round(float(r), 1) if r else None, "votes": x.get("votes"),
            "certification": (x.get("certification") or "").strip() or None}


def movie_from_trakt(m: dict) -> dict:
    lang = m.get("language")
    return {**_ids(m), "title": m.get("title") or "?", "year": m.get("year"),
            "released": m.get("released"),
            "language": languages.normalize(lang) if lang else None,
            "overview": m.get("overview"), "poster": _poster(m), "fanart": _image(m, "fanart"),
            "genres": m.get("genres") or [], **_rating(m)}


def episodes_from_seasons(show_id: int, seasons: list[dict]) -> list[dict]:
    out = []
    for season in seasons:
        for ep in season.get("episodes") or []:
            out.append({
                "id": (ep.get("ids") or {}).get("trakt"),
                "show_id": show_id,
                "season": ep.get("season", season.get("number")),
                "number": ep.get("number"),
                "title": ep.get("title"),
                "first_aired": normalize_iso(ep.get("first_aired")),
                "imdb": (ep.get("ids") or {}).get("imdb") or None,
                "runtime": ep.get("runtime") or None,
            })
    return [e for e in out if e["id"] is not None and e["number"] is not None]


# --------------------------------------------------------------------- client

class TraktClient:
    def __init__(self, client_id: str, client_secret: str | None, db: Database,
                 transport: Transport | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        if not client_id:
            raise TraktAuthError(
                "trakt_client_id mancante: crea un'app su https://trakt.tv/oauth/applications/new "
                "e mettilo nel file di configurazione (o in PINAKES_TRAKT_CLIENT_ID)."
            )
        self.client_id = client_id
        self.client_secret = client_secret
        self.db = db
        self.transport = transport or Transport()
        self.clock = clock
        self.sleep = sleep
        self.token_key = TOKEN_KEY      # l'account di Pinakes; per i visti di un utente, il suo (trakt_visti.py)

    # ---------------------------------------------------------- basso livello
    def _headers(self, auth: bool) -> dict:
        h = {"Content-Type": "application/json", "trakt-api-version": "2",
             "trakt-api-key": self.client_id, "User-Agent": "castarr/0.1"}
        if auth:
            h["Authorization"] = f"Bearer {self._access_token()}"
        return h

    def _call(self, method: str, path: str, body: dict | None = None,
              params: dict | None = None, auth: bool = False) -> Response:
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        attempts = 6
        for attempt in range(attempts):
            r = self.transport.request(method, url, self._headers(auth), body)
            if r.status == 429 and attempt < attempts - 1:  # rate limit: aspetta quanto dice Trakt
                wait = getattr(r, "retry_after", None) or 2 * (attempt + 1)
                self.sleep(min(max(wait, 1), 60))
                continue
            return r
        return r

    def _get(self, path: str, params: dict | None = None, auth: bool = False):
        r = self._call("GET", path, params=params, auth=auth)
        if r.status == 401:
            raise TraktAuthError("Trakt ha negato l'accesso: ricollega l'account in Impostazioni → Trakt.", 401)
        if r.status >= 400:
            raise TraktError(f"Trakt GET {path}: errore {r.status}", r.status)
        return r.data

    # ---------------------------------------------------------- login device
    # Le app Trakt nuove sono "pubbliche" (PKCE): niente client secret, al suo posto
    # code_challenge nella richiesta del codice e code_verifier quando si chiede il token.
    def start_device_login(self) -> dict:
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        r = self._call("POST", "/oauth/device/code", {
            "client_id": self.client_id, "code_challenge": challenge,
            "code_challenge_method": "S256"})
        if r.status != 200:
            raise TraktAuthError(f"Trakt: impossibile avviare il login ({r.status})", r.status)
        return {**r.data, "code_verifier": verifier}

    def _with_secret(self, body: dict) -> dict:
        return {**body, "client_secret": self.client_secret} if self.client_secret else body

    def wait_device_login(self, device: dict) -> dict:
        interval = float(device.get("interval", 5))
        deadline = self.clock() + float(device.get("expires_in", 600))
        while self.clock() < deadline:
            self.sleep(interval)
            body = {"code": device["device_code"], "client_id": self.client_id}
            if device.get("code_verifier"):
                body["code_verifier"] = device["code_verifier"]
            r = self._call("POST", "/oauth/device/token", self._with_secret(body))
            if r.status == 200:
                self._store_token(r.data)
                return r.data
            if r.status == 400:      # in attesa che l'utente approvi
                continue
            if r.status == 429:      # troppo veloce
                interval += 1
                continue
            reasons = {404: "codice non valido", 409: "codice già usato",
                       410: "codice scaduto", 418: "accesso rifiutato"}
            raise TraktAuthError(f"Login Trakt fallito: {reasons.get(r.status, r.status)}",
                                 r.status)
        raise TraktAuthError("Login Trakt scaduto: riprova.")

    def _store_token(self, data: dict) -> None:
        created = data.get("created_at") or int(self.clock())
        self.db.set_json(self.token_key, {
            "access_token": data["access_token"],
            "refresh_token": data.get("refresh_token"),
            "expires_at": created + int(data.get("expires_in", 86400)),
        })

    def logout(self) -> None:
        self.db.delete_key(self.token_key)

    def is_logged_in(self) -> bool:
        return self.db.get_json(self.token_key) is not None

    def _access_token(self) -> str:
        tok = self.db.get_json(self.token_key)
        if not tok:
            raise TraktAuthError("Non sei collegato a Trakt: collegalo in Impostazioni → Trakt.")
        if tok["expires_at"] - 300 < self.clock():
            tok = self._refresh(tok)
        return tok["access_token"]

    def _refresh(self, tok: dict) -> dict:
        if not tok.get("refresh_token"):
            raise TraktAuthError("Il collegamento a Trakt è scaduto: ricollegalo in Impostazioni → Trakt.")
        r = self.transport.request("POST", API + "/oauth/token", self._headers(False),
                                   self._with_secret({
                                       "refresh_token": tok["refresh_token"],
                                       "client_id": self.client_id, "redirect_uri": OOB,
                                       "grant_type": "refresh_token"}))
        if r.status != 200:
            raise TraktAuthError("Il rinnovo del collegamento a Trakt non è riuscito: ricollegalo in Impostazioni → Trakt.",
                                 r.status)
        self._store_token(r.data)
        return self.db.get_json(self.token_key)

    # ---------------------------------------------------------- dati
    def user(self) -> dict:
        return self._get("/users/settings", auth=True).get("user", {})

    def watchlist_shows(self) -> list[dict]:
        return [show_from_trakt(x["show"]) for x in
                self._get("/sync/watchlist/shows", {"extended": "full"}, auth=True)
                if x.get("show")]

    def watchlist_movies(self) -> list[dict]:
        return [movie_from_trakt(x["movie"]) for x in
                self._get("/sync/watchlist/movies", {"extended": "full"}, auth=True)
                if x.get("movie")]

    def show(self, show_id: int | str) -> dict:
        return show_from_trakt(self._get(f"/shows/{show_id}", {"extended": "full,images"}))

    def movie(self, movie_id: int | str) -> dict:
        return movie_from_trakt(self._get(f"/movies/{movie_id}", {"extended": "full,images"}))

    def summary(self, kind: str, trakt_id: int, language: str) -> dict:
        """Scheda completa: dati Trakt + titolo e trama tradotti; per i film le date
        di uscita nel paese della lingua (cinema, digitale, ...). kind: movies | shows."""
        raw = self._get(f"/{kind}/{trakt_id}", {"extended": "full,images"}) or {}
        conv = movie_from_trakt if kind == "movies" else show_from_trakt
        out = {**conv(raw), "genres": raw.get("genres") or [], "runtime": raw.get("runtime"),
               "rating": raw.get("rating"), "votes": raw.get("votes"),
               "trailer": raw.get("trailer"), "tagline": raw.get("tagline"),
               "country": raw.get("country"), "aired_episodes": raw.get("aired_episodes"),
               "local_title": "", "local_overview": "", "releases": []}
        lang2 = languages.iso1(language)
        if lang2:
            try:
                for tr in self._get(f"/{kind}/{trakt_id}/translations/{lang2}") or []:
                    out["local_title"] = out["local_title"] or tr.get("title") or ""
                    out["local_overview"] = out["local_overview"] or tr.get("overview") or ""
                if kind == "movies":
                    country = {"en": "us"}.get(lang2, lang2)
                    out["releases"] = [
                        {"type": r.get("release_type"), "date": r.get("release_date")}
                        for r in self._get(f"/movies/{trakt_id}/releases/{country}") or []
                        if r.get("release_date")]
            except TraktError:
                pass
        return out

    def show_episodes(self, show_id: int) -> list[dict]:
        seasons = self._get(f"/shows/{show_id}/seasons", {"extended": "full,episodes"})
        return episodes_from_seasons(show_id, seasons or [])

    def lookup(self, kind: str, id_type: str, value) -> dict | None:
        """Cerca per id esterno. kind: show | movie; id_type: tvdb | tmdb | imdb."""
        results = self._get(f"/search/{id_type}/{value}", {"type": kind, "extended": "full,images"})
        conv = show_from_trakt if kind == "show" else movie_from_trakt
        for r in results or []:
            if r.get(kind):
                return conv(r[kind])
        return None

    def search(self, kind: str, query: str, limit: int = 10, page: int = 1) -> list[dict]:
        """kind: 'show' | 'movie'."""
        results = self._get(f"/search/{kind}", {"query": query, "extended": "full,images",
                                                "limit": limit, "page": page})
        conv = show_from_trakt if kind == "show" else movie_from_trakt
        return [conv(r[kind]) for r in results or [] if r.get(kind)]

    def lists(self, kind: str, which: str, limit: int = 20, page: int = 1,
              genres: str | None = None) -> list[dict]:
        """Liste pubbliche: kind 'movies'|'shows', which 'trending'|'anticipated'|'popular'|
        'boxoffice' (solo film, senza pagine). genres: slug Trakt (es. 'comedy').
        Ritorna oggetti convertiti con in più 'watchers' / 'list_count' se presenti."""
        params: dict = {"extended": "full,images", "limit": limit}
        if page > 1:
            params["page"] = page
        if genres:
            params["genres"] = genres
        data = self._get(f"/{kind}/{which}", params) or []
        conv = movie_from_trakt if kind == "movies" else show_from_trakt
        key = "movie" if kind == "movies" else "show"
        out = []
        for row in data:
            obj = row.get(key, row)  # 'popular' ritorna gli oggetti direttamente
            item = conv(obj)
            item["watchers"] = row.get("watchers")
            item["list_count"] = row.get("list_count")
            out.append(item)
        return out

    def _list_rows(self, rows: list[dict]) -> list[tuple[str, dict]]:
        out = []
        for row in rows or []:
            if row.get("type") == "movie" and row.get("movie"):
                out.append(("movies", movie_from_trakt(row["movie"])))
            elif row.get("type") == "show" and row.get("show"):
                out.append(("shows", show_from_trakt(row["show"])))
        return out

    def user_lists(self, limit: int = 100) -> list[dict]:
        """Watchlist e liste personali dell'utente collegato, solo film e serie.
        [{"nome", "id", "elementi": [(kind, oggetto), ...]}]"""
        params = {"extended": "full,images", "limit": limit}
        out = [{"nome": "Watchlist", "id": "watchlist",
                "elementi": self._list_rows(self._get("/sync/watchlist", params, auth=True))}]
        for lst in self._get("/users/me/lists", auth=True) or []:
            lid = (lst.get("ids") or {}).get("trakt")
            if not lid:
                continue
            rows = self._get(f"/users/me/lists/{lid}/items", params, auth=True)
            out.append({"nome": lst.get("name") or "Lista", "id": lid,
                        "elementi": self._list_rows(rows)})
        return out

    def translated_title(self, kind: str, trakt_id: int, language: str) -> str:
        """Titolo nella lingua indicata (ISO 639-2), '' se non c'è. kind: shows | movies."""
        lang2 = languages.iso1(language)
        if not lang2:
            return ""
        try:
            items = self._get(f"/{kind}/{trakt_id}/translations/{lang2}") or []
        except TraktError:
            return ""
        for t in items:
            if t.get("title"):
                return t["title"]
        return ""

    # ---------------------------------------------------------- voti e consigli
    def ratings(self, kind: str) -> dict[int, int]:
        """I voti dell'utente: {trakt_id: 1..10}. kind: movies | shows."""
        key = "movie" if kind == "movies" else "show"
        return {r[key]["ids"]["trakt"]: r["rating"]
                for r in self._get(f"/sync/ratings/{kind}", auth=True) or []
                if r.get(key) and r.get("rating")}

    def rate(self, kind: str, trakt_id: int, rating: int) -> None:
        """Vota da 1 a 10; 0 toglie il voto."""
        item = {"ids": {"trakt": int(trakt_id)}}
        if rating:
            item["rating"] = int(rating)
        path = "/sync/ratings" if rating else "/sync/ratings/remove"
        r = self._call("POST", path, {kind: [item]}, auth=True)
        if r.status == 401:
            raise TraktAuthError("Trakt: accesso negato, rifai il login.", 401)
        if r.status not in (200, 201, 204):
            raise TraktError(f"Trakt: voto non salvato ({r.status})", r.status)

    def recommendations(self, kind: str, limit: int = 40) -> list[dict]:
        """I consigli personali di Trakt (dai tuoi voti, visti e watchlist)."""
        data = self._get(f"/recommendations/{kind}", {"limit": limit, "ignore_collected": "true",
                                                      "extended": "full,images"}, auth=True) or []
        conv = movie_from_trakt if kind == "movies" else show_from_trakt
        return [conv(x) for x in data if x.get("ids")]

    def related(self, kind: str, trakt_id: int, limit: int = 20) -> list[dict]:
        """Titoli simili o collegati secondo Trakt."""
        data = self._get(f"/{kind}/{int(trakt_id)}/related", {"limit": limit, "extended": "full,images"}) or []
        conv = movie_from_trakt if kind == "movies" else show_from_trakt
        return [conv(x) for x in data if x.get("ids")]

    def remove_from_watchlist(self, kind: str, trakt_id: int) -> None:
        r = self._call("POST", "/sync/watchlist/remove", {kind: [{"ids": {"trakt": int(trakt_id)}}]}, auth=True)
        if r.status not in (200, 201, 204):
            raise TraktError(f"Trakt: watchlist non aggiornata ({r.status})", r.status)

    def list_change(self, list_id, kind: str, trakt_id: int, add: bool) -> None:
        """Aggiunge o toglie un titolo dalla watchlist (list_id «watchlist») o da una lista personale.
        kind: movies | shows."""
        body = {kind: [{"ids": {"trakt": int(trakt_id)}}]}
        if str(list_id) == "watchlist":
            path = "/sync/watchlist" if add else "/sync/watchlist/remove"
        else:
            path = f"/users/me/lists/{int(list_id)}/items" + ("" if add else "/remove")
        r = self._call("POST", path, body, auth=True)
        if r.status == 401:
            raise TraktAuthError("Trakt: accesso negato, rifai il login.", 401)
        if r.status not in (200, 201, 204):
            raise TraktError(f"Trakt: lista non aggiornata ({r.status})", r.status)

    def create_list(self, name: str) -> dict:
        """Una lista personale nuova (privata). {"id", "nome"}"""
        r = self._call("POST", "/users/me/lists", {"name": name, "privacy": "private"}, auth=True)
        if r.status == 401:
            raise TraktAuthError("Trakt: accesso negato, rifai il login.", 401)
        if r.status not in (200, 201):
            raise TraktError(f"Trakt: lista non creata ({r.status})", r.status)
        d = r.data if isinstance(r.data, dict) else {}
        return {"id": (d.get("ids") or {}).get("trakt"), "nome": d.get("name") or name}

    def in_watchlist(self) -> set[tuple[str, int]]:
        """{("film"|"serie", id)} dei titoli nella watchlist."""
        out = {("serie", s["id"]) for s in self.watchlist_shows()}
        return out | {("film", m["id"]) for m in self.watchlist_movies()}

    def hide_recommendation(self, kind: str, trakt_id: int) -> None:
        self._call("DELETE", f"/recommendations/{kind}/{int(trakt_id)}", auth=True)

    def add_to_collection(self, episode_ids: list[int], movie_ids: list[int]) -> dict:
        body = {"episodes": [{"ids": {"trakt": i}} for i in episode_ids],
                "movies": [{"ids": {"trakt": i}} for i in movie_ids]}
        r = self._call("POST", "/sync/collection", body, auth=True)
        if r.status not in (200, 201):
            raise TraktError(f"Trakt: aggiornamento collection fallito ({r.status})", r.status)
        return r.data or {}

    # ---------------------------------------------------------- visti (trakt_visti.py)
    def last_activities(self) -> dict:
        return self._get("/sync/last_activities", auth=True) or {}

    def history(self, kind: str, start_at: str | None = None, page: int = 1, limit: int = 100) -> list[dict]:
        """Lo storico delle visioni («movies» o «episodes»), dal più recente."""
        params = {"page": page, "limit": limit}
        if start_at:
            params["start_at"] = start_at
        return self._get(f"/sync/history/{kind}", params, auth=True) or []

    def add_history(self, body: dict) -> dict:
        r = self._call("POST", "/sync/history", body, auth=True)
        if r.status == 401:
            raise TraktAuthError("Trakt: accesso negato, ricollega l'account.", 401)
        if r.status >= 400:
            raise TraktError(f"Trakt: non riesco a segnare i visti ({r.status})", r.status)
        return r.data or {}
