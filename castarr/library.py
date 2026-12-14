"""Libreria: sincronizzazione con le fonti di dati (Trakt, TMDB, TheTVDB), prossime uscite, calendario.

`client` è un castarr.metadata.Metadata (o, nei vecchi usi e nei test, un TraktClient):
espone la stessa interfaccia."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from castarr.config import Settings
from castarr.db import Database
from castarr.trakt import TraktClient


# --------------------------------------------------------------------- sync

@dataclass
class SyncReport:
    new_shows: list[str] = field(default_factory=list)
    new_movies: list[str] = field(default_factory=list)
    refreshed_shows: int = 0
    episodes: int = 0
    collected_episodes: int = 0
    collected_movies: int = 0
    errors: list[str] = field(default_factory=list)


def new_show(db: Database, show_id: int, origine: str, episodi: dict | None = None) -> None:
    """Una serie nuova in libreria: lo dice ai plugin (aggancio «serie.aggiunta»: fn(db, show_id, origine, episodi)).
    origine: «trakt» (watchlist e liste), «libreria» (aggiunta dal pannello), «import» (dalle cartelle), «sonarr»;
    episodi: {id episodio: scelto} quando l'origine lo sa (es. Sonarr)."""
    from castarr.plugins import REG
    for fn in REG.hooks("serie.aggiunta"):
        fn(db, show_id, origine, episodi)


def add_show(db: Database, client: TraktClient, show: dict, language: str | None = None,
             origine: str = "libreria") -> int:
    """Aggiunge (o aggiorna) una serie e ne legge gli episodi. Ritorna n. episodi.

    `language`: la mia lingua; se diversa dall'inglese recupera il titolo tradotto.

    Se la serie c'è già con un altro id (es. presa da TMDB e ora aggiunta da Trakt, issue #3), la scheda vecchia
    si unisce a questa: file, cartella, visti e download passano qui, e non restano due schede della stessa serie."""
    other = db.same_show(show)
    new = db.upsert_show(show)
    _local_title(db, client, "shows", show["id"], language, show.get("local_title"))
    eps = client.show_episodes(show["id"])
    for ep in eps:
        db.upsert_episode(ep)
    db.mark_refreshed(show["id"])
    if other is not None:
        from castarr import titles
        titles.merge_shows(db, keep=show["id"], drop=other)
        new = False                    # per i plugin non è una serie nuova: c'era già
    if new and origine:
        new_show(db, show["id"], origine)
    db.commit()
    return len(eps)


def _local_title(db: Database, client: TraktClient, table: str, row_id: int,
                 language: str | None, known: str | None = None) -> None:
    """`known`: il titolo tradotto se la fonte l'ha già dato insieme alla scheda (TMDB, TheTVDB)."""
    if not language or language == "eng":
        return
    row = db.conn.execute(f"SELECT title, title_local FROM {table} WHERE id = ?",
                          (row_id,)).fetchone()
    if row is None or row["title_local"] is not None:
        return
    title = known if known is not None else client.translated_title(table, row_id, language)
    # '' = nessuna traduzione utile: lo salviamo per non richiederlo ogni volta
    db.set_title_local(table, row_id, "" if title == row["title"] else title)


def add_movie(db: Database, client: TraktClient, movie: dict,
              language: str | None = None) -> bool:
    new = db.upsert_movie(movie)
    _local_title(db, client, "movies", movie["id"], language, movie.get("local_title"))
    db.commit()
    return new


def add_movie_tmdb(db: Database, tmdb, tmdb_id: int) -> int:
    """Aggiunge un film che c'è su TMDB ma non su Trakt (es. uno spettacolo teatrale).
    Ritorna l'id in Pinakes (negativo)."""
    m = tmdb.movie_for_castarr(tmdb_id)
    db.upsert_movie(m)
    local = m.get("local_title")
    db.set_title_local("movies", m["id"], "" if not local or local == m["title"] else local)
    db.commit()
    return m["id"]


def fill_ratings(db: Database, client: TraktClient, limit: int = 120) -> int:
    """Voto e fascia d'età per i titoli in libreria che non li hanno (aggiunti prima che Pinakes
    li salvasse). Pochi per giro, per non pesare su Trakt. Ritorna quanti ne ha completati."""
    done = 0
    for table, get in (("movies", client.movie), ("shows", client.show)):
        rows = db.conn.execute(f"SELECT id FROM {table} WHERE rating IS NULL AND id > 0 LIMIT ?",
                               (limit - done,)).fetchall()
        for r in rows:
            try:
                it = get(r["id"])
            except Exception:  # noqa: BLE001 - riprova al prossimo giro
                continue
            db.conn.execute(f"UPDATE {table} SET rating = ?, certification = COALESCE(?, certification) WHERE id = ?",
                            (it.get("rating") or -1, it.get("certification"), r["id"]))
            done += 1
        db.commit()
    return done


IDS_TRIED = "id_completati"      # {"film:123": "2026-11-30"}: id già cercati, si riprova dopo 30 giorni


def fill_ids(db: Database, meta, limit: int = 40) -> int:
    """Completa gli id che mancano (TMDB, TheTVDB, IMDb) chiedendoli alla fonte: Trakt per i titoli
    Trakt, TMDB (external_ids) per quelli presi da TMDB. Ritorna quanti titoli ha completato."""
    from datetime import date as _date
    tried = db.get_json(IDS_TRIED) or {}
    today = _date.today()
    done = asked = 0
    for table, tipo, cols in (("shows", "serie", ("tmdb", "tvdb", "imdb")), ("movies", "film", ("tmdb", "imdb"))):
        where = " OR ".join(f"{c} IS NULL OR {c} = ''" for c in cols)
        for r in db.conn.execute(f"SELECT id, {', '.join(cols)} FROM {table} WHERE {where}").fetchall():
            key = f"{tipo}:{r['id']}"
            if key in tried and (today - _date.fromisoformat(tried[key])).days < 30:
                continue
            if asked >= limit:
                break
            asked += 1
            tried[key] = today.isoformat()
            ids = {}
            try:
                if r["id"] > 0 and getattr(meta, "trakt", None) is not None:
                    it = (meta.trakt.show if tipo == "serie" else meta.trakt.movie)(r["id"])
                    ids = {c: it.get(c) for c in cols}
                elif getattr(meta, "tmdb", None) is not None and r["tmdb"]:
                    ext = meta.tmdb._get(f"/{'tv' if tipo == 'serie' else 'movie'}/{int(r['tmdb'])}/external_ids")
                    ids = {"imdb": ext.get("imdb_id"), "tvdb": ext.get("tvdb_id")}
            except Exception:  # noqa: BLE001 - la fonte non risponde: si riprova fra 30 giorni
                continue
            sets = {c: v for c, v in ids.items() if c in cols and v and not r[c]}
            if sets:
                db.conn.execute(f"UPDATE {table} SET {', '.join(c + ' = ?' for c in sets)} WHERE id = ?",
                                (*sets.values(), r["id"]))
                done += 1
    db.set_json(IDS_TRIED, tried)
    db.commit()
    return done


LIBRARY_LISTS = "liste_libreria"      # liste Trakt i cui titoli entrano in libreria: ["watchlist", 123, ...]


def library_lists(db: Database) -> list:
    saved = db.get_json(LIBRARY_LISTS)
    return ["watchlist"] if saved is None else list(saved)


FINITE = ("ended", "canceled", "cancelled")       # stati di produzione di una serie che non avrà altre puntate


def finished(show) -> bool:
    """Conclusa o cancellata: non avrà altre puntate (show: riga del db o scheda della fonte)."""
    try:
        status = show["status"]
    except (KeyError, IndexError):
        status = None
    return (status or "").lower() in FINITE


def shows_to_refresh(db: Database, now: datetime | None = None) -> list[tuple]:
    """Le serie da aggiornare in questo giro, come (serie, su_disco).

    Seguire una serie vuol dire tenerne aggiornati i dati finché non finisce: le seguite ogni giro, finché non sono
    concluse o cancellate (una seguita mai aggiornata, anche conclusa, si legge una volta). Issue #70: anche quelle
    che hai su disco e non segui, se non concluse, una volta al giorno; per queste si rilegge anche la scheda."""
    now = now or datetime.now(timezone.utc)
    day_ago = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    on_disk = {r[0] for r in db.conn.execute("SELECT DISTINCT show_id FROM episodes WHERE file_path IS NOT NULL")}
    out = []
    for show in db.shows():
        if show["monitored"]:
            if not finished(show) or not show["refreshed_at"]:
                out.append((show, False))
        elif ((show["path"] or show["id"] in on_disk) and not finished(show)
              and (show["refreshed_at"] or "") < day_ago):
            out.append((show, True))
    return out


def sync(db: Database, client: TraktClient, settings: Settings,
         watchlist: bool = True, push: bool = True) -> SyncReport:
    report = SyncReport()
    can = getattr(client, "supports", None)
    if can is not None:          # watchlist e collection esistono solo su Trakt
        watchlist, push = watchlist and can("watchlist"), push and can("collection")

    chosen = library_lists(db)
    if watchlist and "watchlist" in chosen:
        for show in client.watchlist_shows():
            if db.same_show(show) is not None:      # già in libreria con un altro id (issue #3): non si raddoppia
                continue
            if db.upsert_show(show):
                new_show(db, show["id"], "trakt")
                report.new_shows.append(show["title"])
        for movie in client.watchlist_movies():
            if add_movie(db, client, movie, settings.lingua_mia):
                report.new_movies.append(movie["title"])
        db.commit()

    personal = [x for x in chosen if x != "watchlist"]
    if watchlist and personal:      # le liste personali scelte nelle impostazioni: come la watchlist
        trakt = getattr(client, "trakt", None) or client
        try:
            for lst in trakt.user_lists():
                if lst["id"] not in personal:
                    continue
                for kind, it in lst["elementi"]:
                    if kind == "shows" and db.same_show(it) is not None:
                        continue                    # già in libreria con un altro id (issue #3)
                    if kind == "shows" and db.upsert_show(it):
                        new_show(db, it["id"], "trakt")
                        report.new_shows.append(it["title"])
                    elif kind == "movies" and add_movie(db, client, it, settings.lingua_mia):
                        report.new_movies.append(it["title"])
            db.commit()
        except Exception as e:  # noqa: BLE001 - Trakt giù: si riprova al giro dopo
            report.errors.append(f"liste Trakt: {e}")

    day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for show, on_disk in shows_to_refresh(db):
        try:
            if on_disk or (show["refreshed_at"] or "") < day_ago:
                # issue #70: lo stato di produzione (in corso, conclusa, cancellata) si rilegge, una volta al giorno:
                # così una serie seguita smette di aggiornarsi quando finisce
                try:
                    full = client.show(show["id"])
                    if full and full.get("id") == show["id"]:
                        db.upsert_show(full)
                except Exception:  # noqa: BLE001 - la scheda non c'è: si aggiornano lo stesso gli episodi
                    pass
            report.episodes += add_show(db, client, {"id": show["id"], "title": show["title"]}, settings.lingua_mia)
            report.refreshed_shows += 1
        except Exception as e:  # una serie problematica non blocca le altre
            report.errors.append(f"{show['title']}: {e}")

    if push:
        eps = [r["id"] for r in db.episodes_to_collect()]
        all_movies = [r["id"] for r in db.movies_to_collect()]
        movies = [i for i in all_movies if i > 0]     # i film presi da TMDB (id negativo) Trakt non li conosce
        db.mark_movies_collected([i for i in all_movies if i < 0])
        if eps or movies:
            client.add_to_collection(eps, movies)
            db.mark_episodes_collected(eps)
            db.mark_movies_collected(movies)
            db.commit()
            report.collected_episodes, report.collected_movies = len(eps), len(movies)
    return report


# --------------------------------------------------------------------- prossime uscite

def next_releases(db: Database, now: datetime | None = None) -> dict:
    """La prossima uscita di ogni titolo: {("serie", id) | ("film", id): {data, cosa, titolo}}.
    Per le serie il primo episodio non ancora andato in onda, per i film la data d'uscita."""
    now_s = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: dict = {}
    for r in db.conn.execute(
            "SELECT e.show_id, e.season, e.number, e.title, e.first_aired FROM episodes e "
            "JOIN (SELECT show_id, MIN(first_aired) AS first FROM episodes "
            "      WHERE season > 0 AND first_aired > ? GROUP BY show_id) n "
            "ON n.show_id = e.show_id AND n.first = e.first_aired WHERE e.season > 0 "
            "ORDER BY e.season, e.number", (now_s,)):
        out.setdefault(("serie", r["show_id"]), {
            "data": r["first_aired"], "cosa": f"S{r['season']:02d}E{r['number']:02d}", "titolo": r["title"]})
    for r in db.conn.execute("SELECT id, released FROM movies WHERE released > ?", (now_s[:10],)):
        out[("film", r["id"])] = {"data": r["released"], "cosa": "film", "titolo": None}
    return out


def _utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


# --------------------------------------------------------------------- calendario

@dataclass
class CalendarEntry:
    when: datetime | date      # datetime locale per episodi, data per film
    kind: str
    id: int
    title: str
    season: int | None
    number: int | None
    episode_title: str | None
    has_file: bool
    show_id: int | None = None     # la serie dell'episodio (per i link alla scheda, #81)

    @property
    def day(self) -> date:
        return self.when.date() if isinstance(self.when, datetime) else self.when

    @property
    def label(self) -> str:
        if self.kind == "movie":
            return f"{self.title} (film)"
        s = f"{self.title} S{self.season:02d}E{self.number:02d}"
        return f"{s} - {self.episode_title}" if self.episode_title else s


def calendar(db: Database, start: date, end: date) -> list[CalendarEntry]:
    """Uscite tra start ed end inclusi (date locali)."""
    entries: list[CalendarEntry] = []
    # margine di un giorno per il fuso orario, poi filtro sulla data locale
    lo = datetime.combine(start - timedelta(days=1), datetime.min.time()).strftime("%Y-%m-%d")
    hi = datetime.combine(end + timedelta(days=2), datetime.min.time()).strftime("%Y-%m-%d")
    rows = db.conn.execute(
        "SELECT e.*, s.title AS show_title FROM episodes e JOIN shows s ON s.id = e.show_id "
        "WHERE s.monitored = 1 AND e.first_aired >= ? AND e.first_aired < ? AND e.season > 0",
        (lo, hi),
    ).fetchall()
    for r in rows:
        local = _utc(r["first_aired"]).astimezone()
        if start <= local.date() <= end:
            entries.append(CalendarEntry(local, "episode", r["id"], r["show_title"], r["season"],
                                         r["number"], r["title"], bool(r["file_path"]), r["show_id"]))
    for m in db.movies(only_monitored=True):
        if m["released"] and start <= date.fromisoformat(m["released"]) <= end:
            entries.append(CalendarEntry(date.fromisoformat(m["released"]), "movie", m["id"],
                                         m["title"], None, None, None, bool(m["file_path"])))
    entries.sort(key=lambda c: (c.day, c.title.lower(), c.season or 0, c.number or 0))
    return entries


# --------------------------------------------------------------------- iCal

def _ics_escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\n", "\\n"))


def to_ical(entries: list[CalendarEntry], link=None) -> str:
    """Il calendario in formato iCalendar. link(entry) -> indirizzo della voce nel pannello (#81), facoltativo."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Pinakes//calendario//IT",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:Pinakes"]
    for c in entries:
        lines += ["BEGIN:VEVENT", f"UID:castarr-{c.kind}-{c.id}@Pinakes", f"DTSTAMP:{stamp}"]
        if isinstance(c.when, datetime):
            start = c.when.astimezone(timezone.utc)
            lines += [f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}",
                      f"DTEND:{(start + timedelta(hours=1)).strftime('%Y%m%dT%H%M%SZ')}"]
        else:
            lines += [f"DTSTART;VALUE=DATE:{c.when.strftime('%Y%m%d')}",
                      f"DTEND;VALUE=DATE:{(c.when + timedelta(days=1)).strftime('%Y%m%d')}"]
        url = link(c) if link else None
        desc = ("Già su disco" if c.has_file else "Non ancora su disco") + (f"\n{url}" if url else "")
        lines += [f"SUMMARY:{_ics_escape(c.label)}", f"DESCRIPTION:{_ics_escape(desc)}"]
        if url:
            lines.append(f"URL:{url}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
