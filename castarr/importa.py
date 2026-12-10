"""Import di una cartella alla volta.

0. detect(): Pinakes guarda da solo cosa c'è nella cartella (film, serie, fumetti, libri) dai file che trova;
   una cartella mista si divide nelle sottocartelle, e per ogni tipo trovato si sceglie poi il catalogo.
1. analyze(): si guarda dentro la cartella scelta. Per ogni sottocartella (o file sciolto) Pinakes
   prova a capire il titolo: prima dai metadati che ci sono già (.nfo con l'id IMDb/TMDB/TheTVDB),
   poi dal nome («Dune (2021)»). Se è sicuro lo propone già scelto, altrimenti va abbinato a mano
   (come in «Da abbinare»). Controlla i doppioni: un titolo che ha già i suoi file altrove.
2. execute(): per le voci scelte, i file vanno nella cartella del catalogo (predefinito: spostati)
   oppure la cartella si aggiunge al catalogo così com'è; poi si collegano al titolo.
   Per un doppione si può unire, tenendo la copia migliore (unmatched.merge).
L'analisi resta salvata (kv «import:analisi»): ricaricare la pagina non la perde.
3. doppioni() / elimina_doppioni(): le copie doppie trovate (un titolo che c'è già nel catalogo, lo stesso film due
   volte nella cartella, fumetti e libri identici a quelli già nel catalogo) e la loro eliminazione, come in
   «Copie doppie»: per film e serie si tiene la copia migliore, per fumetti e libri quella già nel catalogo.

Sottocartelle: una cartella è un titolo se ha i video dentro (un film; per le serie gli episodi o le cartelle
«Season N»), oppure se il nome ha l'anno («Dune (2021)»). Altrimenti è una cartella che raggruppa (es.
«Film/Azione/…», «Serie/Anime/…») e si guarda dentro, fino a TITLE_DEPTH livelli.

Fumetti e libri (tipo «fumetti» | «libri»): niente da abbinare a una fonte. Ogni sottocartella (o file
sciolto) è una voce, con le serie o i titoli che si capiscono dai nomi e i file che ci sono già. Importando,
la cartella va in quella del catalogo (così com'è, con le sue sottocartelle; i file identici già presenti
restano dove sono) oppure si aggiunge al catalogo; poi il catalogo si rilegge (letture.scan).
"""

from __future__ import annotations

import os
import shutil
import time
from collections import Counter
from pathlib import Path

from castarr import nfo, unmatched
from castarr.db import Database
from castarr.folder_import import _pick
from castarr.scanner import (
    _SEASON_DIR,
    SKIP_MARKERS,
    norm,
    parse_episode,
    parse_in_season_dir,
    parse_movie,
)

KEY = "import:analisi"
TITLE_DEPTH = 3                      # cartelle che raggruppano, una dentro l'altra, al massimo
LETTURE = ("fumetti", "libri")
TIPI = ("film", "serie", "fumetti", "libri")
PURE = 0.9                           # una cartella è di un tipo solo se almeno il 90% dei file è di quel tipo
# nomi di cartelle che dicono solo il tipo: dentro ci sono le voci («Fumetti/Dylan Dog/…»)
_GENERIC = {"film", "films", "movie", "movies", "cinema", "serie", "serie tv", "series", "tv", "tv shows", "telefilm",
            "anime", "fumetti", "comics", "comic", "manga", "libri", "books", "book", "ebook", "ebooks", "e-book",
            "e-books", "video", "media", "documentari"}
_EXTRA_DIRS = {"extras", "extra", "featurettes", "behind the scenes", "deleted scenes", "interviews", "scenes", "shorts",
               "trailers", "trailer", "other", "others", "bonus", "contenuti speciali", "speciali", "sample", "samples",
               "subs", "sottotitoli", "cd1", "cd2", "disc1", "disc2", "disc 1", "disc 2"}


def _hidden(p: Path) -> bool:
    return p.name.startswith((".", "@", "#")) or p.name == "__MACOSX"


def _is_video(f: Path) -> bool:
    return (f.suffix.lower() in unmatched.VIDEO_EXTS and not f.name.startswith(".")
            and not any(m in f.name.lower() for m in SKIP_MARKERS))


def _title_dir(d: Path, tipo: str) -> bool:
    """La cartella è un titolo (True) o raggruppa altri titoli (False)?"""
    try:
        kids = [k for k in d.iterdir() if not _hidden(k)]
    except OSError:
        return True
    files = [k for k in kids if k.is_file() and _is_video(k)]
    dirs = [k for k in kids if k.is_dir()]
    if parse_movie(d.name)[1] or not dirs:          # «Titolo (Anno)», o niente sottocartelle
        return True
    if tipo == "serie":
        return bool(files) or any(_SEASON_DIR.match(k.name) for k in dirs)
    # film: se dentro ci sono altre cartelle con dei video (non extra), raggruppa; altrimenti è un film
    # (un video, i pezzi CD1/CD2, più gli extra nelle sottocartelle)
    return not any(k.name.lower() not in _EXTRA_DIRS and _has_video(k) for k in dirs)


def _has_video(d: Path) -> bool:
    try:
        return any(f.is_file() and _is_video(f) for f in d.rglob("*"))
    except OSError:
        return False


def units(base: Path, tipo: str, depth: int = 0) -> list[Path]:
    """I titoli dentro la cartella scelta: sottocartelle-titolo e video sciolti, scendendo in quelle che raggruppano."""
    try:
        kids = sorted((k for k in base.iterdir() if not _hidden(k)), key=lambda x: x.name.lower())
    except OSError:
        return []
    return _units_of(kids, tipo, depth)


def _units_of(kids: list[Path], tipo: str, depth: int) -> list[Path]:
    out: list[Path] = []
    for e in kids:
        if e.is_file():
            if _is_video(e):
                out.append(e)
        elif e.is_dir():
            if depth >= TITLE_DEPTH - 1 or _title_dir(e, tipo):
                out.append(e)
            else:
                out += units(e, tipo, depth + 1)
    return out


def _p(x) -> str:
    return str(x).replace("\\", "/").rstrip("/")


def _guess(entry: Path, tipo: str) -> tuple[str, int | None]:
    title, year = parse_movie(entry.name if entry.is_dir() else entry.stem)
    if tipo == "serie" and entry.is_file():
        ep = parse_episode(entry.name)
        if ep and ep.show_guess:
            title, year = ep.show_guess, None
    return title, year


def _hit(r: dict | None) -> dict | None:
    if not r or not r.get("id"):
        return None
    return {"id": r["id"], "titolo": r.get("title"), "anno": r.get("year"), "poster": r.get("poster")}


# ------------------------------------------------------------------ cosa c'è nella cartella

def _file_kind(f: Path) -> str | None:
    """film | serie | fumetti | libri, oppure pdf / zip (fumetto o libro: dipende da cosa c'è intorno)."""
    ext = f.suffix.lower()
    if f.name.startswith("."):
        return None
    if _is_video(f):
        if f.parent.name.lower() in _EXTRA_DIRS:
            return None
        return "serie" if (parse_episode(f.name) or parse_in_season_dir(f) or _SEASON_DIR.match(f.parent.name)) else "film"
    if ext in (".cbz", ".cbr", ".cb7"):
        return "fumetti"
    if ext in (".epub", ".mobi", ".azw3"):
        return "libri"
    if ext == ".pdf":
        return "pdf"
    if ext in (".zip", ".rar"):
        return "zip"
    return None


def _episodes_by_number(videos: list[Path]) -> bool:
    """Tanti video sciolti senza anno che cominciano allo stesso modo («Naruto - 001», «Naruto - 002»…): episodi."""
    plain = [f for f in videos if not parse_movie(f.stem)[1]]
    if len(plain) < 3:
        return False
    first = Counter((norm(f.stem).split() or [""])[0] for f in plain)
    return first.most_common(1)[0][1] >= max(3, len(plain) * 0.6)


def _tally(d: Path, memo: dict, budget: list) -> Counter:
    """Quanti file di ogni tipo ci sono sotto d (ricordati per ogni cartella: si legge il disco una volta sola)."""
    if d in memo:
        return memo[d]
    c: Counter = Counter()
    memo[d] = c
    try:
        kids = sorted((k for k in d.iterdir() if not _hidden(k)), key=lambda x: x.name.lower())
    except OSError:
        return c
    films = []
    for k in kids:
        if budget[0] <= 0:
            break
        if k.is_dir():
            c.update(_tally(k, memo, budget))
            continue
        budget[0] -= 1
        kind = _file_kind(k)
        if kind:
            c[kind] += 1
            if kind == "film":
                films.append(k)
    if _episodes_by_number(films):
        c["film"] -= len(films)
        c["serie"] += len(films)
    return c


def _decide(c: Counter) -> tuple[str | None, float]:
    """Il tipo che prevale e quanto (0..1)."""
    strong = c["fumetti"] + c["libri"] + c["pdf"]
    fum, lib = c["fumetti"] + (c["zip"] if strong else 0), c["libri"]
    if fum >= lib and fum:
        fum += c["pdf"]
    else:
        lib += c["pdf"]
    tot = {"film": c["film"], "serie": c["serie"], "fumetti": fum, "libri": lib}
    n = sum(tot.values())
    if not n:
        return None, 0.0
    k = max(tot, key=lambda t: tot[t])
    return k, tot[k] / n


def _single_unit(d: Path) -> bool:
    """Una cartella da non dividere: un titolo (anno nel nome, video dentro, stagioni) o una cartella di letture."""
    if parse_movie(d.name)[1]:
        return True
    try:
        kids = [k for k in d.iterdir() if not _hidden(k)]
    except OSError:
        return True
    return any(k.is_file() and _is_video(k) for k in kids) or any(k.is_dir() and _SEASON_DIR.match(k.name) for k in kids)


def detect(base: Path, max_files: int = 200000) -> dict[str, list[tuple[Path, int]]]:
    """{tipo: [(cartella o file, livello)]}: la cartella intera se è di un tipo solo; se è mista, le sue parti
    (sottocartelle e file sciolti), scendendo nelle sottocartelle miste fino a TITLE_DEPTH livelli."""
    memo: dict = {}
    budget = [max_files]
    out: dict[str, list[tuple[Path, int]]] = {}

    def visit(d: Path, depth: int) -> None:
        kind, share = _decide(_tally(d, memo, budget))
        if kind is None:
            return
        if share >= PURE or depth >= TITLE_DEPTH - 1 or (depth >= 0 and _single_unit(d)):
            out.setdefault(kind, []).append((d, depth))
            return
        try:
            kids = sorted((k for k in d.iterdir() if not _hidden(k)), key=lambda x: x.name.lower())
        except OSError:
            return
        loose: dict[str, list[Path]] = {}
        for k in kids:
            if k.is_dir():
                visit(k, depth + 1)
                continue
            fk = _file_kind(k)
            if fk in ("pdf", "zip"):
                fk = kind if kind in LETTURE else ("libri" if fk == "pdf" else None)
            if fk:
                loose.setdefault(fk, []).append(k)
        for fk, files in loose.items():
            if fk == "film" and _episodes_by_number(files):
                fk = "serie"
            out.setdefault(fk, []).extend((f, depth + 1) for f in files)

    visit(base, -1)
    return out


def _entries(base: Path, tipo: str, nodes: list[tuple[Path, int]]) -> list[Path]:
    """Le voci dell'import per un tipo, dalle parti della cartella che sono di quel tipo."""
    out: list[Path] = []
    for node, depth in nodes:
        if node.is_file():
            out.append(node)
            continue
        if tipo in LETTURE:
            if node == base or node.name.lower() in _GENERIC:
                try:
                    out += sorted((e for e in node.iterdir() if not _hidden(e)), key=lambda x: x.name.lower())
                except OSError:
                    pass
            else:
                out.append(node)
        elif node == base:
            out += units(base, tipo)
        elif _title_dir(node, tipo) and node.name.lower() not in _GENERIC:
            out.append(node)
        else:
            out += units(node, tipo, depth + 1)
    return out


def analyze(db: Database, meta, settings, root: str, tipo: str | None = None, progress=lambda m: None,
            pause: float = 0.2) -> dict:
    """Analizza la cartella. tipo None: lo capisce Pinakes (anche più tipi insieme); altrimenti è quello."""
    base = Path(root)
    if not base.is_dir():
        raise ValueError(f"cartella non raggiungibile: {root}")
    if tipo in TIPI:
        groups = {tipo: [(base, -1)]}
    else:
        progress("guardo cosa c'è dentro")
        groups = detect(base)
    voci: list[dict] = []
    gruppi: dict[str, list[str]] = {}
    no_source = False
    for t in TIPI:
        if t not in groups:
            continue
        entries = _entries(base, t, groups[t])
        if t in LETTURE:
            voci += _analyze_letture(db, base, entries, t, progress)
        else:
            m = meta if meta is not None and getattr(meta, "sources", True) else None
            no_source = no_source or m is None
            voci += _analyze_video(db, m, settings, base, entries, t, progress, pause)
        gruppi[t] = [_p(n) for n, _ in groups[t]]
    _inner_duplicates(voci)
    tipi = dict(Counter(v["tipo"] for v in voci))
    out = {"percorso": _p(base), "tipo": tipo if tipo in TIPI else (next(iter(tipi)) if len(tipi) == 1 else ("misto" if tipi else None)),
           "scelto": tipo in TIPI, "tipi": tipi, "gruppi": gruppi, "senza_fonte": no_source and any(v["tipo"] in ("film", "serie") for v in voci),
           "voci": voci, "quando": time.time()}
    db.set_json(KEY, out)
    db.commit()
    return out


def _inner_duplicates(voci: list[dict]) -> None:
    """Lo stesso film due volte nella cartella: la seconda voce lo dice (si sceglie poi nei doppioni)."""
    seen: dict[int, dict] = {}
    for v in voci:
        if v["tipo"] != "film" or not v.get("proposta") or not v["proposta"].get("id") or v["stato"] in ("gia_in_pinakes", "doppione"):
            continue
        first = seen.setdefault(v["proposta"]["id"], v)
        if first is not v:
            v["doppio_di"] = first["percorso"]
            first.setdefault("doppi_qui", []).append(v["percorso"])


def _analyze_video(db: Database, meta, settings, base: Path, entries: list[Path], tipo: str, progress,
                   pause: float) -> list[dict]:
    kind = "movie" if tipo == "film" else "show"
    table = "movies" if tipo == "film" else "shows"
    known_paths = {_p(r[0]): r[1] for r in db.conn.execute(f"SELECT path, title FROM {table} WHERE path IS NOT NULL")}
    linked = {_p(r[0]) for r in db.conn.execute(
        "SELECT file_path FROM episodes WHERE file_path IS NOT NULL UNION SELECT file_path FROM movies WHERE file_path IS NOT NULL")}
    voci = []
    for i, e in enumerate(entries):
        progress(f"{i + 1}/{len(entries)} {e.name}")
        try:
            files = list(unmatched._videos(e))
        except OSError:
            continue
        if not files:
            continue
        size = sum(f.stat().st_size for f in files if f.exists())
        v = {"percorso": _p(e), "nome": e.relative_to(base).as_posix(), "cartella": e.is_dir(), "file": len(files), "byte": size,
             "esempi": [f.name for f in files[:3]], "proposta": None, "sicuro": False, "fonte": None,
             "alternative": [], "stato": "da_abbinare", "doppione": None, "tipo": tipo}
        if _p(e) in known_paths or all(_p(f) in linked for f in files):
            v.update(stato="gia_in_pinakes", proposta={"titolo": known_paths.get(_p(e))})
            voci.append(v)
            continue
        hit = None
        if meta is None:                             # nessuna fonte di dati: si abbina a mano, dopo averne collegata una
            voci.append(v)
            continue
        for id_type, value in nfo.ids(e):          # 1) i metadati che ci sono già
            try:
                hit = _hit(meta.lookup(kind, id_type, value))
            except Exception:  # noqa: BLE001 - fonte che non risponde: si prova dal nome
                hit = None
            if hit:
                v.update(fonte=f"nfo ({id_type})", sicuro=True)
                break
        if not hit:                                  # 2) il nome della cartella
            title, year = _guess(e, tipo)
            try:
                results = meta.search(kind, f"{title} {year}" if year else title, limit=6)
                if not results and year:
                    results = meta.search(kind, title, limit=6)
            except Exception as err:  # noqa: BLE001
                results = []
                v["errore"] = str(err)[:200]
            picked = _pick(results, title, year)
            hit = _hit(picked)
            v["alternative"] = [x for x in (_hit(r) for r in results[:6]) if x]
            if hit:
                exact = norm(picked.get("title") or "") == norm(title) and (not year or picked.get("year") == year)
                v.update(fonte="nome", sicuro=bool(exact))
            time.sleep(pause)
        if hit:
            v["proposta"] = hit
            v["stato"] = "pronto" if v["sicuro"] else "da_controllare"
            try:
                c = unmatched.conflict(db, settings, _p(e), tipo, hit["id"])
            except Exception:  # noqa: BLE001
                c = None
            if c:
                v.update(stato="doppione", doppione=c)
        voci.append(v)
    return voci


def check(db: Database, settings, path: str, tipo: str, rid: int) -> dict:
    """Dopo un abbinamento a mano: è un doppione?"""
    return {"doppione": unmatched.conflict(db, settings, path, tipo, rid)}


# ------------------------------------------------------------------ doppioni

def doppioni(db: Database, settings, percorso: str | None = None, tieni: str | None = None) -> list[dict]:
    """Le copie doppie dell'analisi salvata, con il piano di cosa si cancella (come in «Copie doppie»).
    [{percorso, genere: catalogo|cartella|letture, tipo, titolo, passi: [{file, azione, altro?, perche}],
      byte_liberati, byte_da_spostare, ...}]. percorso/tieni: una sola voce, con la copia da tenere scelta."""
    saved = db.get_json(KEY) or {}
    voci = [v for v in saved.get("voci") or [] if not percorso or v["percorso"] == percorso]
    out: list[dict] = []
    readings: dict[str, tuple[set, dict]] = {}
    seen_here = _keepers(saved)
    for v in voci:
        t = v.get("tipo") or saved.get("tipo")
        if v["stato"] in ("fatto", "eliminato"):
            continue
        if t in ("film", "serie") and v["stato"] == "doppione" and v.get("doppione"):
            c = v["doppione"]
            try:
                plan = unmatched.merge_plan(db, settings, v["percorso"], "principale", tieni, {"tipo": c["tipo"], "id": c["id"]})
            except (OSError, ValueError) as e:
                out.append({"percorso": v["percorso"], "titolo": c.get("titolo") or v["nome"], "tipo": t, "errore": str(e)})
                continue
            out.append({**plan, "percorso": v["percorso"], "nome": v["nome"], "genere": "catalogo", "tieni": tieni or "migliore",
                        "titolo_rif": {"tipo": c["tipo"], "id": c["id"]}})
        elif t == "film" and v.get("doppi_qui"):
            g = _film_group(settings, [v["percorso"], *v["doppi_qui"]], tieni)
            if g:
                out.append({**g, "percorso": v["percorso"], "nome": v["nome"], "titolo": (v.get("proposta") or {}).get("titolo") or v["nome"]})
        elif t in LETTURE and v["stato"] != "gia_in_pinakes":
            from castarr import letture
            kind = letture.KINDS[t]
            if kind not in readings:
                readings[kind] = _known_readings(db, kind)
            paths, same = readings[kind]
            steps = []
            for f in _reading_files(Path(v["percorso"]), letture.EXTS[kind]):
                if _p(f) in paths:
                    continue
                key = (f.name.lower(), f.stat().st_size if f.exists() else 0)
                if key in same:
                    steps.append({"file": _p(f), "azione": "cancella", "altro": _p(same[key]), "byte": key[1],
                                  "perche": "identico a quello già nel catalogo"})
                elif key in seen_here and seen_here[key] != _p(f):
                    steps.append({"file": _p(f), "azione": "cancella", "altro": seen_here[key], "byte": key[1],
                                  "perche": "identico a un altro file di questa cartella"})
            if steps:
                out.append({"percorso": v["percorso"], "nome": v["nome"], "titolo": v["nome"], "tipo": t, "genere": "letture",
                            "passi": steps, "byte_liberati": sum(x["byte"] for x in steps), "byte_da_spostare": 0,
                            "resta": v["file"] - len(steps)})
    return out


def _keepers(saved: dict) -> dict[tuple, str]:
    """Fumetti e libri doppi dentro la cartella (stesso nome e dimensione): si tiene quello della voce con più file."""
    from castarr import letture
    found: dict[tuple, list[tuple[int, str]]] = {}
    for v in saved.get("voci") or []:
        t = v.get("tipo") or saved.get("tipo")
        if t not in LETTURE or v["stato"] in ("fatto", "eliminato", "gia_in_pinakes"):
            continue
        for f in _reading_files(Path(v["percorso"]), letture.EXTS[letture.KINDS[t]]):
            key = (t, f.name.lower(), f.stat().st_size if f.exists() else 0)
            found.setdefault(key, []).append((-int(v.get("file") or 0), _p(f)))
    return {(k[1], k[2]): min(c)[1] for k, c in found.items() if len(c) > 1}


def _film_group(settings, paths: list[str], tieni: str | None) -> dict | None:
    """Lo stesso film in più cartelle dell'import: si tiene la copia migliore (o quella scelta), le altre si cancellano."""
    mains = []
    for p in paths:
        vids = sorted(unmatched._videos(Path(p)), key=lambda f: -unmatched._size(str(f))) if Path(p).exists() else []
        if vids:
            mains.append((p, vids[0]))
    if len(mains) < 2:
        return None
    keep = next((m for m in mains if m[0] == tieni), None) or max(
        mains, key=lambda m: unmatched._quality(m[1], settings.lingua_mia))
    steps = [{"file": _p(f), "azione": "cancella", "altro": _p(keep[1]), "voce": p,
              "perche": "identica all'altra copia" if unmatched._same_file(f, keep[1]) else "peggiore dell'altra copia"}
             for p, f in mains if p != keep[0]]
    return {"tipo": "film", "genere": "cartella", "tieni": keep[0], "copie": [p for p, _ in mains], "passi": steps,
            "byte_liberati": sum(unmatched._size(x["file"]) for x in steps), "byte_da_spostare": 0,
            "cartella_principale": keep[0]}


def _drop_empty(d: Path, stop: Path) -> None:
    """Toglie le cartelle rimaste vuote (o con solo immagini e .nfo, se non hanno più video né letture), fino a stop."""
    while d != stop and _p(d).startswith(_p(stop) + "/") and d.is_dir():
        try:
            left = [k for k in d.rglob("*") if k.is_file()]
        except OSError:
            return
        if any(_is_video(k) or _file_kind(k) in ("fumetti", "libri", "pdf", "zip") for k in left):
            return
        shutil.rmtree(d, ignore_errors=True)
        d = d.parent


def elimina_doppioni(db: Database, settings, scelte: list[dict], progress=lambda m: None) -> dict:
    """scelte: [{percorso, tieni?}]. Il piano si ricalcola adesso; poi si cancella (e si unisce, per i titoli
    che c'erano già nel catalogo). Ritorna {cancellati, byte, uniti, errori}."""
    saved = db.get_json(KEY) or {}
    base = Path(saved.get("percorso") or "/")
    state = {v["percorso"]: v for v in saved.get("voci") or []}
    rep = {"cancellati": 0, "byte": 0, "uniti": 0, "errori": []}
    for i, sc in enumerate(scelte):
        path = str(sc.get("percorso") or "")
        tieni = sc.get("tieni") if sc.get("tieni") not in (None, "", "migliore") else None
        label = Path(path).name
        step = lambda m, i=i, label=label: progress(f"{i + 1}/{len(scelte)} {label}: {m}")
        plans = doppioni(db, settings, path, tieni)
        if not plans:
            rep["errori"].append(f"{label}: nessun doppione (forse già sistemato)")
            continue
        g = plans[0]
        if g.get("errore"):
            rep["errori"].append(f"{label}: {g['errore']}")
            continue
        try:
            if g["genere"] == "catalogo":
                r = unmatched.merge(db, settings, path, "principale", progress=step,
                                    tieni=tieni if tieni in ("questa", "altra") else None, titolo=g["titolo_rif"])
                rep["cancellati"] += r.get("cancellati", 0)
                rep["byte"] += g.get("byte_liberati", 0)
                rep["errori"] += [f"{label}: {x}" for x in r.get("errori") or []]
                rep["uniti"] += 1
                if path in state:
                    state[path]["stato"] = "fatto"
            else:
                for x in g["passi"]:
                    f = Path(x["file"])
                    if not Path(x["altro"]).exists():
                        rep["errori"].append(f"{f.name}: la copia da tenere non c'è più, non lo cancello")
                        continue
                    step(f"cancello {f.name}")
                    size = f.stat().st_size if f.exists() else 0
                    f.unlink(missing_ok=True)
                    rep["cancellati"] += 1
                    rep["byte"] += size
                    if g["genere"] == "cartella":
                        _drop_empty(Path(x["voce"]), base)
                        if x["voce"] in state:
                            state[x["voce"]]["stato"] = "eliminato"
                    else:
                        _drop_empty(f.parent, base)
                if g["genere"] == "cartella" and g["tieni"] in state:
                    state[g["tieni"]].pop("doppi_qui", None)
                    state[g["tieni"]].pop("doppio_di", None)
                if g["genere"] == "letture" and path in state:
                    from castarr import letture
                    t = state[path].get("tipo") or saved.get("tipo")
                    paths, same = _known_readings(db, letture.KINDS[t])
                    fresh = _reading_voce(base, Path(path), t, paths, same) if Path(path).exists() else None
                    state[path] = fresh or {**state[path], "stato": "eliminato"}
        except (OSError, ValueError) as e:
            rep["errori"].append(f"{label}: {e}")
        saved["voci"] = list(state.values())
        db.set_json(KEY, saved)
        db.commit()
    return rep


def _move(src: Path, dest: Path, progress) -> Path:
    if dest.exists():
        raise ValueError(f"nel catalogo c'è già «{dest.name}»")
    dest.parent.mkdir(parents=True, exist_ok=True)
    progress(f"sposto {src.name}")
    shutil.move(str(src), str(dest))
    return dest


def execute(db: Database, meta, settings, root: str, tipo: str, shelf: dict, modo: str, voci: list[dict],
            progress=lambda m: None) -> dict:
    """voci: [{percorso, id, azione: importa | unisci | salta}]. Ritorna il resoconto."""
    if modo not in ("sposta", "aggiungi"):
        raise ValueError("modo: sposta | aggiungi")
    saved = db.get_json(KEY) or {}
    state = {v["percorso"]: v for v in saved.get("voci") or []} if saved.get("percorso") == _p(root) else {}
    table = "movies" if tipo == "film" else "shows"
    rep = {"importati": 0, "uniti": 0, "saltati": 0, "spostati": 0, "non_agganciati": 0, "errori": []}
    todo = [v for v in voci if v.get("azione") in ("importa", "unisci") and v.get("id")]
    folders = []                     # dove sono finiti i titoli: per contare i video rimasti sciolti (issue #80)
    rep["saltati"] = len(voci) - len(todo)
    for i, v in enumerate(todo):
        path, rid = v["percorso"], int(v["id"])
        label = Path(path).name
        step = lambda m, i=i, label=label: progress(f"{i + 1}/{len(todo)} {label}: {m}")
        try:
            src = Path(path)
            if not src.exists():
                raise ValueError("non esiste più")
            if v["azione"] == "unisci":
                step("unisco con la copia che c'è già (tengo la migliore)")
                r = unmatched.merge(db, settings, path, "principale", progress=step, titolo={"tipo": tipo, "id": rid})
                if r.get("errori"):
                    rep["errori"] += [f"{label}: {x}" for x in r["errori"]]
                rep["uniti"] += 1
                row = db.conn.execute(f"SELECT path FROM {table} WHERE id = ?", (rid,)).fetchone()
                if row and row[0]:
                    folders.append(row[0])
            else:
                if modo == "sposta":
                    dest_root = Path(shelf["cartella"])
                    if _p(src.parent) != _p(dest_root):
                        src = _move(src, dest_root / src.name, step)
                        rep["spostati"] += 1
                step("collego i file")
                unmatched.link(db, meta, settings, _p(src), tipo, rid)
                db.conn.execute(f"UPDATE {table} SET category = ? WHERE id = ?", (shelf["nome"], rid))
                db.commit()
                rep["importati"] += 1
                if src.is_dir():
                    folders.append(_p(src))
            if path in state:
                state[path]["stato"] = "fatto"
        except (OSError, ValueError) as e:
            rep["errori"].append(f"{label}: {e}")
            if path in state:
                state[path]["stato"] = "errore"
                state[path]["errore"] = str(e)[:200]
        if state:
            saved["voci"] = list(state.values())
            db.set_json(KEY, saved)
            db.commit()
    from castarr import sciolti
    rep["non_agganciati"] = sciolti.in_folders(db, folders)
    return rep


# ------------------------------------------------------------------ fumetti e libri

def _reading_files(entry: Path, exts: set[str]) -> list[Path]:
    if entry.is_file():
        return [entry] if entry.suffix.lower() in exts and not entry.name.startswith(".") else []
    out = []
    for dirpath, dirnames, filenames in os.walk(entry):
        dirnames[:] = sorted(d for d in dirnames if not _hidden(Path(d)))
        out += [Path(dirpath) / f for f in sorted(filenames) if not f.startswith(".") and Path(f).suffix.lower() in exts]
    return out


def _known_readings(db: Database, kind: str) -> tuple[set[str], dict[tuple[str, int], str]]:
    """I file che i cataloghi hanno già: per percorso, e per nome e dimensione (la stessa copia altrove)."""
    paths, same = set(), {}
    for r in db.conn.execute("SELECT path, size FROM letture WHERE tipo = ?", (kind,)):
        paths.add(_p(r["path"]))
        if r["size"]:
            same[(Path(r["path"]).name.lower(), int(r["size"]))] = r["path"]
    return paths, same


def analyze_letture(db: Database, base: Path, tipo: str, progress=lambda m: None) -> dict:
    """Solo fumetti o solo libri (com'era prima che Pinakes capisse il tipo da solo)."""
    try:
        entries = sorted((e for e in base.iterdir() if not _hidden(e)), key=lambda x: x.name.lower())
    except OSError as e:
        raise ValueError(f"cartella non leggibile: {e}") from e
    voci = _analyze_letture(db, base, entries, tipo, progress)
    out = {"percorso": _p(base), "tipo": tipo, "scelto": True, "tipi": {tipo: len(voci)}, "gruppi": {tipo: [_p(base)]},
           "voci": voci, "quando": time.time()}
    db.set_json(KEY, out)
    db.commit()
    return out


def _analyze_letture(db: Database, base: Path, entries: list[Path], tipo: str, progress) -> list[dict]:
    from castarr import letture
    kind = letture.KINDS[tipo]
    paths, same = _known_readings(db, kind)
    voci = []
    for i, e in enumerate(entries):
        progress(f"{i + 1}/{len(entries)} {e.name}")
        v = _reading_voce(base, e, tipo, paths, same)
        if v:
            voci.append(v)
    return voci


def _reading_voce(base: Path, e: Path, tipo: str, paths: set, same: dict) -> dict | None:
    from castarr import letture
    kind = letture.KINDS[tipo]
    files = _reading_files(e, letture.EXTS[kind])
    if not files:
        return None
    sizes = {f: (f.stat().st_size if f.exists() else 0) for f in files}
    known = sum(1 for f in files if _p(f) in paths)
    dup = [f for f in files if _p(f) not in paths and (f.name.lower(), sizes[f]) in same]
    names = Counter()
    for f in files:
        if kind == "fumetto":
            names[letture.folder_series(f, base) or letture.series_from_name(f.name) or f.stem] += 1
        else:
            b = letture.book_from_name(f.name)
            names[(b["titolo"] or f.stem) + (f" — {b['autore']}" if b.get("autore") else "")] += 1
    stato = "gia_in_pinakes" if known == len(files) else ("doppione" if len(dup) + known == len(files) else "pronto")
    return {"percorso": _p(e), "nome": e.relative_to(base).as_posix(), "cartella": e.is_dir(), "file": len(files),
            "byte": sum(sizes.values()), "esempi": [f.name for f in files[:3]], "stato": stato, "tipo": tipo,
            "gia": known, "doppi": len(dup), "esempio_doppio": same.get((dup[0].name.lower(), sizes[dup[0]])) if dup else None,
            "contenuto": [{"nome": n, "file": c} for n, c in names.most_common(8)], "altri": max(0, len(names) - 8)}


def _move_into(src: Path, dest: Path, skip: set[str], rep: dict, progress) -> None:
    """Sposta src in dest; se dest c'è già le cartelle si uniscono. I file in skip (identici a uno già nel
    catalogo) restano dove sono; un file con lo stesso nome ma diverso prende «(2)»."""
    if src.is_file():
        if _p(src) in skip:
            rep["lasciati"] += 1
            return
        target = dest
        if target.exists():
            if target.stat().st_size == src.stat().st_size:
                rep["lasciati"] += 1
                return
            n = 2
            while target.exists():
                target = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
                n += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
        rep["spostati"] += 1
        return
    if not dest.exists() and not any(_p(f).startswith(_p(src) + "/") for f in skip):
        dest.parent.mkdir(parents=True, exist_ok=True)
        progress(f"sposto {src.name}")
        shutil.move(str(src), str(dest))
        rep["spostati"] += 1
        return
    for child in sorted(src.iterdir()):
        _move_into(child, dest / child.name, skip, rep, progress)
    try:
        src.rmdir()                                   # vuota: via; se resta qualcosa (file lasciati), resta
    except OSError:
        pass


def execute_letture(db: Database, settings, root: str, tipo: str, shelf: dict, modo: str, voci: list[dict],
                    progress=lambda m: None) -> dict:
    from castarr import letture
    kind = letture.KINDS[tipo]
    saved = db.get_json(KEY) or {}
    state = {v["percorso"]: v for v in saved.get("voci") or []} if saved.get("percorso") == _p(root) else {}
    rep = {"importati": 0, "uniti": 0, "saltati": 0, "spostati": 0, "lasciati": 0, "errori": []}
    todo = [v for v in voci if v.get("azione") == "importa"]
    rep["saltati"] = len(voci) - len(todo)
    paths, same = _known_readings(db, kind)
    for i, v in enumerate(todo):
        src = Path(v["percorso"])
        label = src.name
        try:
            if not src.exists():
                raise ValueError("non esiste più")
            if modo == "sposta":
                dest_root = Path(shelf["cartella"])
                if _p(src) == _p(dest_root) or _p(src).startswith(_p(dest_root) + "/"):
                    raise ValueError("è già nella cartella del catalogo")
                files = _reading_files(src, letture.EXTS[kind])
                skip = {_p(f) for f in files if _p(f) in paths or (f.name.lower(), f.stat().st_size) in same}
                _move_into(src, dest_root / src.name, skip, rep,
                           lambda m, i=i, label=label: progress(f"{i + 1}/{len(todo)} {label}: {m}"))
            rep["importati"] += 1
            if v["percorso"] in state:
                state[v["percorso"]]["stato"] = "fatto"
        except (OSError, ValueError) as e:
            rep["errori"].append(f"{label}: {e}")
            if v["percorso"] in state:
                state[v["percorso"]].update(stato="errore", errore=str(e)[:200])
    if state:
        saved["voci"] = list(state.values())
        db.set_json(KEY, saved)
        db.commit()
    progress(f"rileggo il catalogo «{shelf['nome']}»")
    r = letture.scan(db, settings, only=shelf["nome"])
    rep["nuovi"] = r.nuovi
    rep["in_attesa"] = r.in_attesa
    return rep
