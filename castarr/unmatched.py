"""«Da abbinare»: cartelle e file video della libreria che non appartengono a nessun titolo.

Si guardano le cartelle radice di serie e film: ogni sottocartella (o file sciolto) in cui
nessun video è collegato a un episodio o a un film diventa una voce. Dal pannello la si
collega a un titolo Trakt scelto a mano: Pinakes lo aggiunge (se manca), gli dà quella
cartella e abbina i file direttamente, senza indovinare dal nome. «Ignora» la toglie
dall'elenco per sempre.
"""

from __future__ import annotations

from pathlib import Path

from castarr import library, nfo
from castarr.config import Settings
from castarr.db import Database
from castarr.scanner import SKIP_MARKERS, VIDEO_EXTS, parse_episode, parse_in_season_dir, parse_movie

IGNORED_KEY = "da_abbinare_ignorati"


def _p(path) -> str:
    return str(path).replace("\\", "/").rstrip("/")


def _videos(folder: Path):
    if folder.is_file():
        if folder.suffix.lower() in VIDEO_EXTS:
            yield folder
        return
    for f in folder.rglob("*"):
        if (f.is_file() and f.suffix.lower() in VIDEO_EXTS and not f.name.startswith(".")
                and not any(m in f.name.lower() for m in SKIP_MARKERS)):
            yield f


def ignored(db: Database) -> list[str]:
    return db.get_json(IGNORED_KEY) or []


def ignore(db: Database, path: str, on: bool = True) -> None:
    cur = [x for x in ignored(db) if x != _p(path)]
    if on:
        cur.append(_p(path))
    db.set_json(IGNORED_KEY, cur)


def _linked_by_name(db: Database) -> dict:
    """{nome del file in minuscolo: [(tipo, id, titolo, file collegato)]} di tutti i file collegati."""
    out: dict[str, list] = {}
    for r in db.conn.execute("SELECT m.id, m.title, m.file_path FROM movies m WHERE m.file_path IS NOT NULL"):
        out.setdefault(Path(r["file_path"]).name.lower(), []).append(("film", r["id"], r["title"], r["file_path"]))
    for r in db.conn.execute("SELECT s.id, s.title, e.file_path FROM episodes e JOIN shows s ON s.id = e.show_id "
                             "WHERE e.file_path IS NOT NULL"):
        out.setdefault(Path(r["file_path"]).name.lower(), []).append(("serie", r["id"], r["title"], r["file_path"]))
    return out


def _copy_owner(files: list, index: dict) -> dict | None:
    """Se i video sono copie identiche (stesso nome e stessa dimensione) di file già collegati
    altrove, il titolo a cui appartengono: la cartella è una copia doppia, non un titolo da abbinare."""
    hits: dict[tuple, list] = {}
    for f in files:
        for tipo, tid, titolo, other in index.get(f.name.lower(), ()):
            if _p(other) == _p(f):
                continue
            try:
                if Path(other).stat().st_size != f.stat().st_size:
                    continue
            except OSError:
                continue
            hits.setdefault((tipo, tid, titolo), []).append(other)
    if not hits:
        return None
    (tipo, tid, titolo), others = max(hits.items(), key=lambda kv: len(kv[1]))
    altrove = others[0] if tipo == "film" else f"{len(others)} episodi collegati ad altri file"
    return {"tipo": tipo, "id": tid, "titolo": titolo, "altrove": altrove, "copia": True}


def find(db: Database, settings: Settings) -> list[dict]:
    """[{percorso, tipo, nome, anno, file, byte, esempi, titolo}] delle voci da abbinare."""
    linked = {_p(r[0]) for r in db.conn.execute(
        "SELECT file_path FROM episodes WHERE file_path IS NOT NULL "
        "UNION SELECT file_path FROM movies WHERE file_path IS NOT NULL")}
    owners = {}
    for r in db.conn.execute("SELECT id, title, path FROM shows WHERE path IS NOT NULL"):
        n = db.conn.execute("SELECT COUNT(*) FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (r["id"],)).fetchone()[0]
        owners[_p(r["path"])] = {"tipo": "serie", "id": r["id"], "titolo": r["title"],
                                 "altrove": f"{n} episodi collegati ad altri file" if n else None}
    for r in db.conn.execute("SELECT id, title, path, file_path FROM movies WHERE path IS NOT NULL"):
        owners[_p(r["path"])] = {"tipo": "film", "id": r["id"], "titolo": r["title"], "altrove": r["file_path"]}
    skip = set(ignored(db))
    index = _linked_by_name(db)
    roots = [("serie", r) for r in settings.radici_serie()] + [("film", r) for r in settings.radici_film()]
    all_roots = {_p(r) for _, r in roots}
    out, seen = [], set()
    for tipo, root in roots:
        base = Path(root)
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            path = _p(child)
            if (child.name.startswith(".") or path in skip or path in seen
                    or any(r == path or r.startswith(path + "/") for r in all_roots)):
                continue
            seen.add(path)
            try:
                files = list(_videos(child))
            except OSError:
                continue
            if not files or any(_p(f) in linked for f in files):
                continue
            title, year = parse_movie(child.name)
            if tipo == "serie":
                ep = parse_episode(child.name)
                if child.is_file() and ep and ep.show_guess:
                    title, year = ep.show_guess, None
            size = 0
            for f in files:
                try:
                    size += f.stat().st_size
                except OSError:
                    pass
            biggest = max(files, key=lambda f: f.stat().st_size if f.exists() else 0)
            info = nfo.identity(child, tipo)       # .nfo, id nel nome, .plexmatch (#66): propone l'abbinamento
            out.append({"percorso": path, "tipo": tipo, "cartella": child.is_dir(), "nome": title, "anno": year,
                        "video": _p(biggest),
                        "file": len(files), "byte": size, "radice": _p(root),
                        "esempi": [f.name for f in files[:4]], "titolo": owners.get(path) or _copy_owner(files, index),
                        "nfo": {"titolo": info.get("titolo") or info.get("titolo_originale") or None, "anno": info.get("anno"),
                                "ids": info.get("ids") or {}} if info else None})
    return out


def delete(db: Database, settings: Settings, path: str) -> dict:
    """Cancella per sempre una voce da abbinare: la cartella intera (con immagini, .nfo, sottotitoli)
    o il file sciolto con i suoi sottotitoli. Solo voci dell'elenco: mai una cartella dei cataloghi,
    mai qualcosa che contiene file collegati a un titolo."""
    import shutil
    src = Path(path)
    p = _p(src)
    roots = {_p(r) for r in (*settings.radici_serie(), *settings.radici_film()) if r}
    if not p or p in roots or any(r.startswith(p + "/") for r in roots):
        raise ValueError("è una cartella della libreria: non la cancello")
    if _p(src.parent) not in roots:
        raise ValueError("non è una voce da abbinare")
    if not src.exists():
        raise ValueError(f"non esiste più: {path}")
    linked = {_p(r[0]) for r in db.conn.execute(
        "SELECT file_path FROM episodes WHERE file_path IS NOT NULL "
        "UNION SELECT file_path FROM movies WHERE file_path IS NOT NULL")}
    if src.is_dir():
        files = [f for f in src.rglob("*") if f.is_file()]
    else:
        files = [src, *[c for c in src.parent.glob(src.stem + ".*") if c != src and c.is_file()]]
    if any(_p(f) in linked for f in files):
        raise ValueError("dentro ci sono file collegati a un titolo: eliminali dalla sua scheda")
    size = 0
    for f in files:
        try:
            size += f.stat().st_size
        except OSError:
            pass
    if src.is_dir():
        shutil.rmtree(src)
    else:
        for f in files:
            f.unlink()
    ignore(db, p, False)
    _log(db, src.name, "elimina", p, None)
    return {"cancellati": len(files), "byte": size}


def move_to_category(db: Database, settings: Settings, path: str, nome: str) -> dict:
    """Sposta la cartella (o il file) nella cartella di un catalogo e la toglie dall'elenco:
    per quello che su Trakt non c'è (spettacoli teatrali, registrazioni...). Pinakes non la segue."""
    import shutil

    from castarr import categories
    cat = next((c for c in categories.all_categories(settings) if c["nome"] == nome), None)
    if cat is None:
        raise ValueError(f"catalogo sconosciuto: {nome}")
    src = Path(path)
    if not src.exists():
        raise ValueError(f"non esiste più: {path}")
    from castarr import archivi
    if archivi.in_archive(settings, str(src)):
        raise ValueError("è in archivio: non lo sposto")
    dest_root = Path(cat["cartella"])
    dest = dest_root / src.name
    if _p(src.parent) == _p(dest_root):
        ignore(db, _p(src))
        return {"spostato": False, "a": _p(src)}
    if dest.exists():
        raise ValueError(f"in {cat['nome']} esiste già «{src.name}»")
    dest_root.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    ignore(db, _p(dest))
    _log(db, src.name, "categoria", _p(src), _p(dest))
    return {"spostato": True, "a": _p(dest)}


def _log(db: Database, titolo: str, azione: str, da: str | None, a: str | None) -> None:
    from castarr.db import now_iso
    db.conn.execute("INSERT INTO post_watch_log(quando, titolo, azione, da, a, esito) VALUES(?, ?, ?, ?, ?, 'ok')",
                    (now_iso(), titolo, azione, da, a))
    db.commit()


def conflict(db: Database, settings: Settings, path: str, tipo: str, trakt_id: int) -> dict | None:
    """Il titolo ha già i suoi file su disco altrove? Allora collegare questa cartella farebbe un
    doppione: si chiede quale copia tenere. None se non c'è niente altrove."""
    target = Path(path)
    files = list(_videos(target)) if target.exists() else []
    if not files:
        return None
    mine = {_p(f) for f in files}
    if tipo == "film":
        m = db.movie(trakt_id)
        cur = m["file_path"] if m else None
        if not cur or _p(cur) in mine or _inside(cur, target) or not Path(cur).exists():
            return None
        main = max(files, key=lambda f: _size(str(f)))
        better = _quality(main, settings.lingua_mia) > _quality(Path(cur), settings.lingua_mia)
        same = _same_file(main, Path(cur))
        return {"tipo": "film", "id": trakt_id, "titolo": m["title"], "questa": _p(main), "questa_byte": _size(str(main)),
                "altra": _p(cur), "altra_byte": _size(cur), "uguali": same,
                "migliore": None if same else ("questa" if better else "altra")}
    s = db.show(trakt_id)
    if not s:
        return None
    clash, example = 0, None
    for f in files:
        info = parse_episode(f.name) or parse_in_season_dir(f)
        for n in (info.episodes if info else []):
            ep = db.episode_by_alias(trakt_id, info.season, n)
            if ep is not None and ep["file_path"] and _p(ep["file_path"]) not in mine \
                    and not _inside(ep["file_path"], target) and Path(ep["file_path"]).exists():
                clash += 1
                example = example or ep["file_path"]
    if not clash:
        return None
    return {"tipo": "serie", "id": trakt_id, "titolo": s["title"], "episodi": clash, "altra": _p(example),
            "questa": _p(target)}


def link(db: Database, client, settings: Settings, path: str, tipo: str, trakt_id: int) -> dict:
    """Collega la cartella (o il file) al titolo Trakt scelto. Ritorna {abbinati, non_abbinati}."""
    target = Path(path)
    if not target.exists():
        raise ValueError(f"non esiste più: {path}")
    files = list(_videos(target))
    if not files:
        raise ValueError("nessun video da collegare")
    matched, left = 0, []
    if tipo == "film":
        if db.movie(trakt_id) is None:
            library.add_movie(db, client, client.movie(trakt_id), settings.lingua_mia)
        if target.is_dir():
            db.set_movie_path(trakt_id, _p(target))
        main = max(files, key=lambda f: f.stat().st_size)    # il film; il resto sono extra
        db.set_movie_file(trakt_id, _p(main))
        matched = 1
        left = [f.name for f in files if f != main]
    else:
        if db.show(trakt_id) is None:
            show = client.show(trakt_id)
            library.add_show(db, client, show, settings.lingua_mia, origine="import")
            if library.finished(show):
                db.set_show_monitored(trakt_id, False)      # conclusa: non c'è niente da aggiornare
        if target.is_dir():
            db.set_show_path(trakt_id, _p(target))
        for f in files:
            ep_info = parse_episode(f.name) or parse_in_season_dir(f)
            hit = False
            for n in (ep_info.episodes if ep_info else []):
                ep = db.episode_by_alias(trakt_id, ep_info.season, n)
                if ep is not None:
                    db.set_episode_file(ep["id"], _p(f))
                    hit = True
            if hit:
                matched += 1
            else:
                left.append(f.name)
    db.commit()
    from castarr import identita                  # issue #66: l'identità anche accanto ai file, non solo nel db
    identita.after_match(db, settings, tipo, trakt_id)
    return {"abbinati": matched, "non_abbinati": left}

# ------------------------------------------------------------------ unione delle copie doppie
# Una «copia doppia» è una cartella di un titolo (show.path / movie.path) i cui video non sono
# quelli collegati: il titolo ha i suoi file altrove. «Unisci» porta tutto in un posto solo:
#   verso="principale": nella cartella dei file collegati (la doppia sparisce);
#   verso="qui":        nella cartella doppia (sparisce l'altra);
#   verso="archivio":   in quella delle due che sta sul NAS di archivio.
# Fra due copie dello stesso episodio/film si tiene la migliore: audio nella mia lingua,
# poi risoluzione, poi dimensione. Le copie identiche (stessa dimensione) si cancellano.

def _quality(p: Path, lingua: str) -> tuple:
    from castarr import media_check
    try:
        d = media_check.details(p)
    except Exception:  # noqa: BLE001 - file illeggibile: vale il peggio
        return (0, 0, 0)
    langs = {(a.get("lingua") or "").lower()[:2] for a in d["audio"]}
    h = (d["video"][0].get("altezza") or 0) if d["video"] else 0
    return (int(lingua[:2] in langs), h, d["byte"])


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size
    except OSError:
        return False


def _size(p: str | None) -> int:
    try:
        return Path(p).stat().st_size if p else 0
    except OSError:
        return 0


def _owners(db: Database) -> dict:
    out = {}
    for r in db.conn.execute("SELECT id, title, path FROM shows WHERE path IS NOT NULL"):
        out[_p(r["path"])] = {"tipo": "serie", "id": r["id"], "titolo": r["title"], "percorso": _p(r["path"])}
    for r in db.conn.execute("SELECT id, title, path FROM movies WHERE path IS NOT NULL"):
        out[_p(r["path"])] = {"tipo": "film", "id": r["id"], "titolo": r["title"], "percorso": _p(r["path"])}
    return out


def _inside(p, folder) -> bool:
    return _p(p).startswith(_p(folder) + "/")


def _show_base(p: Path) -> Path:
    from castarr.importer import season_number
    return p.parent.parent if season_number(p.parent.name) is not None else p.parent


def _in_archive(settings: Settings, p) -> bool:
    from castarr import archivi
    return archivi.is_archive_path(settings, str(p))


def _owner_hint(db: Database, titolo: dict | None) -> dict | None:
    if not titolo or titolo.get("tipo") not in ("film", "serie"):
        return None
    row = db.movie(int(titolo["id"])) if titolo["tipo"] == "film" else db.show(int(titolo["id"]))
    return {"tipo": titolo["tipo"], "id": row["id"], "titolo": row["title"]} if row else None


def merge_plan(db: Database, settings: Settings, path: str, verso: str = "principale",
               tieni: str | None = None, titolo: dict | None = None) -> dict:
    """Il piano di «Unisci»: passi [{file, azione: sposta|cancella|collega|lascia, a?, episodio?, perche}],
    la cartella che resta, quelle da togliere (se non restano video) e lo spazio liberato."""
    from castarr.importer import season_folder, show_folder
    from castarr.scanner import parse_episode, parse_in_season_dir
    src = Path(path)
    if not src.exists():
        raise ValueError(f"non esiste più: {path}")
    owner = _owners(db).get(_p(src)) or _owner_hint(db, titolo)
    if owner is None:        # copia identica di file già collegati altrove: si unisce a quel titolo
        owner = _copy_owner(list(_videos(src)), _linked_by_name(db))
    if tieni not in (None, "questa", "altra"):
        raise ValueError("tieni: questa | altra")
    if owner is None:
        raise ValueError("questa cartella non è di nessun titolo: usa «Collega»")
    better = lambda a, b: _quality(a, settings.lingua_mia) > _quality(b, settings.lingua_mia)  # noqa: E731
    moves, deletes, links, leave = [], [], [], []

    if owner["tipo"] == "film":
        movie = db.movie(owner["id"])
        cur = Path(movie["file_path"]) if movie["file_path"] else None
        if cur is not None and (not cur.exists() or _inside(cur, src)):
            cur = None
        vids = sorted(_videos(src), key=lambda f: -_size(str(f)))
        main_vid, extras = (vids[0], vids[1:]) if vids else (None, [])
        main = cur.parent if cur is not None else src
        if verso == "archivio":
            verso = "qui" if _in_archive(settings, src) or not _in_archive(settings, main) else "principale"
        final = src if verso == "qui" or cur is None else main
        if tieni and cur is not None:
            final = src if tieni == "questa" else main
        for x in extras:
            leave.append({"file": _p(x), "azione": "lascia", "perche": "video in più nella cartella (extra?)"})
        if main_vid is not None and cur is None:
            links.append({"file": _p(main_vid), "azione": "collega", "perche": "il film non aveva un file su disco"})
        elif main_vid is not None:
            same = _same_file(main_vid, cur)
            keep_dup = (not same) and better(main_vid, cur)
            if same:
                keep_dup = verso == "qui"
            if tieni:
                keep_dup = tieni == "questa"
            winner, loser = (main_vid, cur) if keep_dup else (cur, main_vid)
            why_del = "identica all'altra copia" if same else "peggiore dell'altra copia"
            deletes.append({"file": _p(loser), "azione": "cancella", "altro": _p(winner), "perche": why_del})
            if _p(winner.parent) != _p(final):
                moves.append({"file": _p(winner), "azione": "sposta", "a": _p(final / winner.name),
                              "perche": "copia da tenere, nella cartella che resta"})
            else:
                links.append({"file": _p(winner), "azione": "collega", "perche": "copia da tenere"})
        remove = [d for d in {_p(src), _p(main)} if d != _p(final)]
    else:
        show = db.show(owner["id"])
        linked = {r["id"]: Path(r["file_path"]) for r in db.conn.execute(
            "SELECT id, file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (owner["id"],))}
        bases: dict[str, int] = {}
        for p in linked.values():
            if not _inside(p, src):
                bases[_p(_show_base(p))] = bases.get(_p(_show_base(p)), 0) + 1
        main = Path(max(bases, key=bases.get)) if bases else show_folder(settings, show)
        if verso == "archivio":
            # l'archivio vince; altrimenti resta la cartella dove la serie ha più episodi, non quella doppia
            verso = "qui" if _in_archive(settings, src) and not _in_archive(settings, main) else "principale"
        final = src if verso == "qui" else main
        # «tieni» decide solo quale copia degli episodi doppi resta, non la cartella: tenere i 2 file di questa
        # cartella non vuol dire spostarci dentro la serie intera
        # i video della cartella doppia, episodio per episodio
        dup: dict[int, Path] = {}
        for f in _videos(src):
            info = parse_episode(f.name) or parse_in_season_dir(f)
            eps = [db.episode_by_alias(owner["id"], info.season, n) for n in info.episodes] if info else []
            eps = [e for e in eps if e is not None]
            why = None
            if not eps:
                why = "episodio non riconosciuto dal nome"
            elif eps[0]["id"] not in dup:
                dup[eps[0]["id"]] = f
            else:
                why = "altra copia dello stesso episodio nella cartella"
            if why and final != src:     # va con la serie: poi lo sistemi da «File non agganciati» (anche con l'agente)
                moves.append({"file": _p(f), "azione": "sposta", "a": _p(final / f.relative_to(src)),
                              "perche": why + ": va nella cartella della serie, poi lo sistemi da «File non agganciati»"})
            elif why:
                leave.append({"file": _p(f), "azione": "lascia", "perche": why})
        ep_rows = {r["id"]: r for r in db.conn.execute("SELECT id, season, number FROM episodes WHERE show_id = ?", (owner["id"],))}
        for eid in sorted(set(dup) | {i for i, p in linked.items() if not _inside(p, src)},
                          key=lambda i: (ep_rows[i]["season"], ep_rows[i]["number"])):
            code = f"S{ep_rows[eid]['season']:02d}E{ep_rows[eid]['number']:02d}"
            d = dup.get(eid)
            o = linked.get(eid)
            o = o if o is not None and o.exists() and not _inside(o, src) else None
            if d is not None and o is not None:
                same = _same_file(d, o)
                keep_dup = (verso == "qui") if same else better(d, o)
                if tieni:
                    keep_dup = tieni == "questa"
                winner, loser = (d, o) if keep_dup else (o, d)
                deletes.append({"file": _p(loser), "azione": "cancella", "episodio": code, "altro": _p(winner),
                                "perche": "identica all'altra copia" if same else "peggiore dell'altra copia"})
            else:
                winner = d or o
            if winner is None:
                continue
            if not _inside(winner, final):
                dest = season_folder(final, ep_rows[eid]["season"]) / winner.name
                moves.append({"file": _p(winner), "azione": "sposta", "episodio": code, "a": _p(dest),
                              "perche": "copia da tenere, nella cartella che resta"})
            elif linked.get(eid) is None or _p(linked[eid]) != _p(winner):
                links.append({"file": _p(winner), "azione": "collega", "episodio": code,
                              "perche": "Pinakes non aveva questo episodio" if linked.get(eid) is None else "copia da tenere"})
        remove = [d for d in {_p(src), _p(main)} if d != _p(final)]

    steps = moves + deletes + links + leave
    freed = sum(_size(s["file"]) for s in deletes)
    return {"percorso": _p(src), "titolo": owner["titolo"], "tipo": owner["tipo"], "id": owner["id"], "verso": verso,
            "cartella_principale": _p(final), "cartelle_da_togliere": remove, "passi": steps,
            "togli_cartella": bool(remove), "byte_liberati": freed,
            "byte_da_spostare": sum(_size(s["file"]) for s in moves),
            "su_archivio": _in_archive(settings, final)}


def _safe_move(src: Path, dest: Path) -> None:
    """Sposta un file anche fra dischi diversi senza mai lasciare a metà un file col nome vero:
    si copia su «.nome.castarr-part», poi si rinomina e solo allora si cancella l'originale."""
    import os
    import shutil
    try:
        os.replace(src, dest)          # stesso disco: istantaneo
        return
    except OSError:
        pass
    part = dest.with_name(f".{dest.name}.castarr-part")
    try:
        shutil.copy2(src, part)
        if part.stat().st_size != src.stat().st_size:
            raise OSError("copia incompleta")
        os.replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    src.unlink()


def merge(db: Database, settings: Settings, path: str, verso: str = "principale", progress=None,
          tieni: str | None = None, titolo: dict | None = None) -> dict:
    """Esegue il piano (ricalcolato adesso): prima gli spostamenti, poi le cancellazioni, poi i
    collegamenti; poi toglie le cartelle rimaste senza video e aggiorna il percorso del titolo."""
    import shutil

    from castarr.scanner import parse_episode, parse_in_season_dir
    plan = merge_plan(db, settings, path, verso, tieni, titolo)
    owner = {"tipo": plan["tipo"], "id": plan["id"]}
    done: dict = {"spostati": 0, "cancellati": 0, "collegati": 0, "lasciati": 0, "errori": [], "cartelle_tolte": 0}
    to_delete = {s["file"] for s in plan["passi"] if s["azione"] == "cancella"}

    def link(p: Path) -> None:
        if owner["tipo"] == "film":
            db.set_movie_file(owner["id"], _p(p))
            return
        info = parse_episode(p.name) or parse_in_season_dir(p)
        for n in (info.episodes if info else []):
            ep = db.episode_by_alias(owner["id"], info.season, n)
            if ep is not None:
                db.set_episode_file(ep["id"], _p(p))

    failed_moves = set()
    for i, s in enumerate(plan["passi"]):
        f = Path(s["file"])
        if progress:
            progress(f"{i + 1}/{len(plan['passi'])} {f.name}")
        try:
            if s["azione"] == "sposta":
                dest = Path(s["a"])
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    if _p(dest) in to_delete:
                        dest.unlink()
                    else:
                        raise ValueError(f"esiste già {dest}")
                _safe_move(f, dest)
                link(dest)
                done["spostati"] += 1
            elif s["azione"] == "cancella":
                if s.get("altro") in failed_moves:
                    raise ValueError("non cancellato: la copia da tenere non è stata spostata")
                if f.exists():
                    f.unlink()
                done["cancellati"] += 1
            elif s["azione"] == "collega":
                link(f)
                done["collegati"] += 1
            else:
                done["lasciati"] += 1
        except (OSError, ValueError) as e:
            if s["azione"] == "sposta":
                failed_moves.add(s["file"])
            done["errori"].append(f"{f.name}: {e}")
        db.commit()   # dopo ogni file: il database non resta bloccato durante le copie lunghe
    for d in plan["cartelle_da_togliere"]:
        dp = Path(d)
        if dp.is_dir() and not any(True for _ in _videos(dp)):
            shutil.rmtree(dp, ignore_errors=True)   # restano solo immagini e .nfo
            done["cartelle_tolte"] += 1
            _log(db, plan["titolo"], "unisci", d, plan["cartella_principale"])
    if owner["tipo"] == "serie":
        db.set_show_path(owner["id"], plan["cartella_principale"])
    else:
        db.set_movie_path(owner["id"], plan["cartella_principale"])
    db.commit()
    _log(db, plan["titolo"], "unisci", plan["percorso"], plan["cartella_principale"])
    ignore(db, plan["percorso"], False)
    done["cartella_tolta"] = done["cartelle_tolte"] > 0
    done["sostituiti"] = 0
    return done


def duplicates(db: Database, settings: Settings) -> list[dict]:
    """Le voci di «Da abbinare» che sono copie doppie di un titolo."""
    return [v for v in find(db, settings) if v.get("titolo") and v["titolo"].get("altrove")]
