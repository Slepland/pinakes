"""Comandi CLI della libreria: trakt, sync, aggiungi, libreria, scan, calendario, ical."""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path

from castarr import arr_import, folder_import, languages, library, scanner
from castarr.config import Settings
from castarr.db import Database, now_iso
from castarr.trakt import TraktAuthError, TraktClient, TraktError

COMMANDS = ("trakt", "sync", "aggiungi", "libreria", "scan", "calendario", "ical",
            "importa-arr", "importa-cartelle", "serie-doppie")
GIORNI = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]


def register(sub, parent: argparse.ArgumentParser) -> None:
    p = sub.add_parser("trakt", parents=[parent], help="collegamento a Trakt")
    p.add_argument("azione", choices=["login", "logout", "stato"])

    p = sub.add_parser("sync", parents=[parent],
                       help="watchlist Trakt -> libreria, aggiorna episodi, invia la collection")
    p.add_argument("--no-watchlist", action="store_true", help="non importare la watchlist")
    p.add_argument("--no-push", action="store_true", help="non aggiornare la collection Trakt")

    p = sub.add_parser("aggiungi", parents=[parent], help="cerca e aggiunge una serie o un film")
    p.add_argument("tipo", choices=["serie", "film"])
    p.add_argument("titolo", nargs="+")
    p.add_argument("--scegli", type=int, help="numero del risultato da aggiungere (1 = primo)")

    sub.add_parser("libreria", parents=[parent], help="elenco di serie e film")
    sub.add_parser("scan", parents=[parent], help="cerca i file nelle cartelle serie e film")
    p = sub.add_parser("importa-arr", parents=[parent],
                       help="importa serie, film, monitoraggio e file da Sonarr/Radarr")
    p.add_argument("--sonarr", help="percorso di sonarr.db")
    p.add_argument("--radarr", help="percorso di radarr.db")
    p.add_argument("--prova", action="store_true", help="mostra cosa farebbe, senza importare")
    p = sub.add_parser("importa-cartelle", parents=[parent],
                       help="riconosce su Trakt le cartelle già in libreria non ancora note")
    p.add_argument("--prova", action="store_true", help="mostra cosa farebbe, senza importare")

    p = sub.add_parser("serie-doppie", parents=[parent],
                       help="schede doppie della stessa serie (stesso id TMDB/TheTVDB/IMDb), e unione")
    p.add_argument("--unisci", action="store_true", help="unisce ogni gruppo nella scheda indicata con «tieni»")

    p = sub.add_parser("calendario", parents=[parent], help="prossime uscite")
    p.add_argument("--giorni", type=int, default=14)
    p.add_argument("--passati", type=int, default=1, help="giorni indietro da mostrare")

    p = sub.add_parser("ical", parents=[parent], help="esporta il calendario in .ics")
    p.add_argument("file")
    p.add_argument("--giorni", type=int, default=60)


def _client(settings: Settings, db: Database):
    """Le fonti di dati configurate (Trakt, TMDB, TheTVDB): almeno una."""
    from castarr import metadata
    if metadata.capabilities(settings)["nessuna"]:
        raise TraktError(metadata.NONE_MESSAGE)
    return metadata.Metadata.build(db, settings, trakt_factory=lambda d: TraktClient(
        settings.trakt_client_id, settings.trakt_client_secret, d))


def _cmd_trakt(args, settings: Settings, db: Database) -> int:
    client = TraktClient(settings.trakt_client_id, settings.trakt_client_secret, db)
    if args.azione == "logout":
        client.logout()
        print("Scollegato da Trakt.")
    elif args.azione == "stato":
        if not client.is_logged_in():
            print("Non collegato. Esegui: pinakes trakt login")
            return 1
        print(f"Collegato a Trakt come {client.user().get('username', '?')}.")
    else:
        device = client.start_device_login()
        print(f"Apri {device['verification_url']} e inserisci il codice: {device['user_code']}")
        print("In attesa dell'approvazione...")
        client.wait_device_login(device)
        print(f"Fatto! Collegato come {client.user().get('username', '?')}.")
    return 0


def _cmd_sync(args, settings: Settings, db: Database) -> int:
    r = library.sync(db, _client(settings, db), settings,
                     watchlist=not args.no_watchlist,
                     push=not args.no_push and settings.trakt_collection)
    for t in r.new_shows:
        print(f"  + serie: {t}")
    for t in r.new_movies:
        print(f"  + film:  {t}")
    print(f"Serie aggiornate: {r.refreshed_shows} ({r.episodes} episodi).")
    if r.collected_episodes or r.collected_movies:
        print(f"Collection Trakt: +{r.collected_episodes} episodi, +{r.collected_movies} film.")
    for e in r.errors:
        print(f"  ! {e}")
    return 1 if r.errors else 0


def _cmd_aggiungi(args, settings: Settings, db: Database) -> int:
    client = _client(settings, db)
    kind = "show" if args.tipo == "serie" else "movie"
    results = client.search(kind, " ".join(args.titolo))
    if not results:
        print("Nessun risultato.")
        return 1
    if args.scegli is None and len(results) > 1:
        for i, r in enumerate(results, 1):
            lang = languages.name(r["language"]) if r.get("language") else "?"
            print(f"  {i}. {r['title']} ({r.get('year') or '?'})  [{lang}]  id:{r['id']}")
        print("Ripeti il comando con --scegli N.")
        return 0
    idx = (args.scegli or 1) - 1
    if not 0 <= idx < len(results):
        print("Numero non valido.")
        return 1
    item = results[idx]
    if kind == "show":
        n = library.add_show(db, client, item, settings.lingua_mia)
        print(f"Aggiunta serie {item['title']} ({item.get('year')}): {n} episodi.")
    else:
        library.add_movie(db, client, item, settings.lingua_mia)
        print(f"Aggiunto film {item['title']} ({item.get('year')}).")
    return 0


def _cmd_libreria(args, settings: Settings, db: Database) -> int:
    now = now_iso()
    shows = db.shows()
    movies = db.movies()
    if not shows and not movies:
        print("Libreria vuota. Usa 'pinakes sync' o 'pinakes aggiungi'.")
        return 0
    if shows:
        print("Serie:")
        for s in shows:
            eps = [e for e in db.episodes(s["id"]) if e["season"] > 0]
            aired = [e for e in eps if e["first_aired"] and e["first_aired"] <= now]
            have = sum(1 for e in aired if e["file_path"])
            mon = "" if s["monitored"] else "  (non seguita)"
            print(f"  {s['title']} ({s['year'] or '?'})  {have}/{len(aired)} episodi  [{s['status'] or '?'}]{mon}")
    if movies:
        print("Film:")
        today = date.today().isoformat()
        for m in movies:
            if m["file_path"]:
                state = "su disco"
            elif m["released"] and m["released"] <= today:
                state = "mancante"
            else:
                state = f"esce il {m['released']}" if m["released"] else "data di uscita ignota"
            print(f"  {m['title']} ({m['year'] or '?'})  {state}")
    return 0


def _cmd_importa_arr(args, settings: Settings, db: Database) -> int:
    if not args.sonarr and not args.radarr:
        print("Indica --sonarr e/o --radarr (i file .db di Sonarr/Radarr).")
        return 2
    r = arr_import.import_arr(db, _client(settings, db), settings, args.sonarr, args.radarr,
                              dry_run=args.prova, progress=lambda m: print("  " + m))
    print(f"Serie: {r.shows}  Film: {r.movies}  File episodi: {r.episode_files}  "
          f"File film: {r.movie_files}")
    for label, items in (("Non trovati su Trakt", r.not_found),
                         ("Episodi con numerazione diversa", r.unmatched_episodes),
                         ("Errori", r.errors)):
        if items:
            print(f"{label} ({len(items)}):")
            for x in items[:30]:
                print(f"  {x}")
    return 0


def _cmd_importa_cartelle(args, settings: Settings, db: Database) -> int:
    roots = ([("show", r) for r in settings.radici_serie()] +
             [("movie", r) for r in settings.radici_film()])
    r = folder_import.import_folders(db, _client(settings, db), settings, roots,
                                     dry_run=args.prova, progress=lambda m: print("  + " + m))
    print(f"Aggiunte: {len(r.added)}  Già note: {r.known}  Non riconosciute: {len(r.unrecognized)}")
    for x in r.unrecognized[:40]:
        print(f"  ? {x}")
    for x in r.errors:
        print(f"  ! {x}")
    return 0


def _cmd_scan(args, settings: Settings, db: Database) -> int:
    if not settings.radici_serie() and not settings.radici_film():
        print("Imposta cartella_serie e/o cartella_film nel file di configurazione.")
        return 2
    for label, folder, fn in ([("Serie", f, scanner.scan_shows) for f in settings.radici_serie()] +
                              [("Film", f, scanner.scan_movies) for f in settings.radici_film()]):
        if not folder:
            continue
        if not Path(folder).is_dir():
            print(f"{label}: cartella non trovata: {folder}")
            continue
        r = fn(db, folder)
        print(f"{label}: {r.found} file riconosciuti ({r.new} nuovi, {r.removed} spariti).")
        if r.unmatched:
            print(f"  Non riconosciuti ({len(r.unmatched)}):")
            for u in r.unmatched[:20]:
                print(f"    {u}")
            if len(r.unmatched) > 20:
                print(f"    ... e altri {len(r.unmatched) - 20}")
    return 0


def _cmd_calendario(args, settings: Settings, db: Database) -> int:
    today = date.today()
    entries = library.calendar(db, today - timedelta(days=args.passati),
                               today + timedelta(days=args.giorni))
    if not entries:
        print("Nessuna uscita nel periodo.")
        return 0
    current = None
    for c in entries:
        if c.day != current:
            current = c.day
            tag = " (oggi)" if current == today else ""
            print(f"\n{GIORNI[current.weekday()]} {current.strftime('%d/%m')}{tag}")
        hour = c.when.strftime("%H:%M") if hasattr(c.when, "hour") else "     "
        mark = "[x]" if c.has_file else "[ ]"
        print(f"  {mark} {hour}  {c.label}")
    return 0


def _cmd_ical(args, settings: Settings, db: Database) -> int:
    today = date.today()
    entries = library.calendar(db, today - timedelta(days=7), today + timedelta(days=args.giorni))
    Path(args.file).write_text(library.to_ical(entries), encoding="utf-8", newline="")
    print(f"Scritto {args.file} ({len(entries)} eventi).")
    return 0


def _cmd_serie_doppie(args, settings: Settings, db: Database) -> int:
    """Le schede doppie della stessa serie (issue #3); con --unisci le unisce."""
    from castarr import titles
    groups = titles.duplicate_shows(db)
    if not groups:
        print("Nessuna serie doppia.")
        return 0
    for g in groups:
        print(f"{g['titolo']}:")
        for x in g["schede"]:
            mark = "tieni" if x["id"] == g["tieni"] else "togli"
            print(f"  [{mark}] id {x['id']} ({x['slug'] or '-'}) «{x['titolo']}» {x['anno'] or ''}, "
                  f"{x['file']} file, cartella {x['cartella'] or '-'}")
        if args.unisci:
            for drop in g["togli"]:
                r = titles.merge_shows(db, keep=g["tieni"], drop=drop)
                db.commit()
                print(f"  unita: {r['file_spostati']} file passati alla scheda {g['tieni']}"
                      + (f", {len(r['file_persi'])} file di episodi che quella scheda non ha (tornano in «Da abbinare»)"
                         if r["file_persi"] else ""))
    if not args.unisci:
        print("Per unirle: pinakes serie-doppie --unisci")
    return 0


HANDLERS = {
    "trakt": _cmd_trakt, "sync": _cmd_sync, "aggiungi": _cmd_aggiungi,
    "libreria": _cmd_libreria, "scan": _cmd_scan,
    "importa-arr": _cmd_importa_arr, "importa-cartelle": _cmd_importa_cartelle,
    "calendario": _cmd_calendario, "ical": _cmd_ical, "serie-doppie": _cmd_serie_doppie,
}


def handle(args, settings: Settings) -> int:
    with Database(settings.database) as db:
        try:
            return HANDLERS[args.cmd](args, settings, db)
        except TraktError as e:
            print(f"Errore Trakt: {e}")
            if isinstance(e, TraktAuthError):            # i messaggi parlano del pannello; da qui c'è anche il comando
                print("Da terminale: pinakes trakt login")
            return 1
