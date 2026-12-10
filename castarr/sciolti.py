"""File non agganciati (issue #80): i video dentro le cartelle dei titoli che non sono collegati a niente.

«Da abbinare» mostra le cartelle in cui nessun video è collegato; qui si guardano le altre, quelle già collegate
almeno in parte, file per file. Per ogni video sciolto Pinakes dice perché non è agganciato e propone cosa fare:

  copia            stesso nome e stessa dimensione di un file già collegato  -> cancella questa copia
  doppione         un'altra copia di un episodio (o di un film) che ha già il suo file -> tieni la migliore
  numerazione      SxxEyy che nei metadati non c'è, ma che torna contando gli episodi o col titolo -> alias
  non_letto        il nome dice un episodio che c'è e non ha file: non era ancora stato letto -> collega
  altra_serie      è in una sottocartella con un altro nome (es. «Hades» dentro «Saint Seiya») -> collega a un'altra serie
  mancante         stagione o episodio che i metadati non hanno -> aggiorna i dati, oppure scegli/crea l'episodio
  non_riconosciuto il nome non dice quale episodio è -> scegli l'episodio a mano
  extra            video piccolo nella cartella di un film (trailer, contenuti speciali) -> lascialo dov'è

Il conto dell'ultimo controllo resta nel database (Home, notifiche); l'elenco si ricalcola quando si apre la pagina.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from castarr import unmatched
from castarr.config import Settings
from castarr.db import Database, now_iso
from castarr.scanner import (
    _EP_PATTERNS,
    _SEASON_DIR,
    norm,
    parse_episode,
    parse_in_season_dir,
)

KEY = "file_sciolti"                     # l'ultimo controllo: {quando, numero, extra, file: [percorsi]}
IGNORED_KEY = "file_sciolti_ignorati"
SIDE = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".nfo", ".jpg", ".png"}
EXTRA_DIRS = {"extras", "extra", "featurettes", "featurette", "trailers", "trailer", "bonus", "behind the scenes",
              "deleted scenes", "interviews", "scenes", "shorts", "other", "contenuti speciali", "speciali"}
EXTRA_SHARE = 0.3                        # un video di un film sotto il 30% del film: un extra

MOTIVI = {
    "copia": "Copia doppia di un file già collegato",
    "doppione": "Un'altra versione di qualcosa che ha già il suo file",
    "numerazione": "Numerazione diversa",
    "non_letto": "Non ancora collegato",
    "altra_serie": "Sembra un'altra serie",
    "mancante": "Manca nei dati della serie",
    "non_riconosciuto": "Nome non riconosciuto",
    "extra": "Video in più nella cartella del film",
}

_p = unmatched._p


def ignored(db: Database) -> list[str]:
    return db.get_json(IGNORED_KEY) or []


def ignore(db: Database, path: str, on: bool = True) -> None:
    cur = [x for x in ignored(db) if x != _p(path)]
    if on:
        cur.append(_p(path))
    db.set_json(IGNORED_KEY, cur)


def _size(f) -> int:
    return unmatched._size(str(f))


def _code(season: int, number: int) -> str:
    return f"S{season:02d}E{number:02d}"


def _linked(db: Database) -> dict[str, tuple]:
    """{percorso: ("serie", show_id, episode_id) | ("film", movie_id, None)} dei file collegati."""
    out = {}
    for r in db.conn.execute("SELECT id, show_id, file_path FROM episodes WHERE file_path IS NOT NULL"):
        out[_p(r["file_path"])] = ("serie", r["show_id"], r["id"])
    for r in db.conn.execute("SELECT id, file_path FROM movies WHERE file_path IS NOT NULL"):
        out[_p(r["file_path"])] = ("film", r["id"], None)
    return out


def _parse(f: Path):
    return parse_episode(f.name) or parse_in_season_dir(f)


def _after_code(stem: str) -> str:
    """Il testo dopo SxxEyy: spesso è il titolo dell'episodio."""
    for pat in _EP_PATTERNS:
        m = pat.search(stem)
        if m:
            return stem[m.end():]
    return ""


class _Show:
    """Quello che serve per ragionare su una serie: episodi in ordine, per titolo, e la numerazione su disco."""

    def __init__(self, db: Database, show, folder: Path, videos: list[Path], linked: dict):
        self.row = show
        self.eps = db.episodes(show["id"])
        self.regular = [e for e in self.eps if e["season"] >= 1]
        self.seasons = {e["season"] for e in self.eps}
        self.by_title: dict[str, list] = {}
        for e in self.eps:
            t = norm(e["title"] or "")
            if len(t) >= 4 and not t.startswith("episode") and not t.startswith("episodio"):
                self.by_title.setdefault(t, []).append(e)
        self.disk: dict[int, int] = {}            # stagione su disco -> numero più alto
        self.linked_subs = {_sub_name(f, folder) for f in videos if _p(f) in linked} - {None}
        for f in videos:
            info = _parse(f)
            if info and info.season >= 1:
                self.disk[info.season] = max(self.disk.get(info.season, 0), max(info.episodes))

    def by_name(self, f: Path):
        text = norm(_after_code(f.stem)) or norm(f.stem)
        hits = {e["id"]: e for t, es in self.by_title.items() if t in text for e in es}
        return next(iter(hits.values())) if len(hits) == 1 else None

    def absolute(self, season: int, number: int):
        """L'episodio che si ottiene contando: le stagioni su disco una dopo l'altra (73 + 26 + 15) contro
        quelle dei metadati (una sola da 114). Solo se su disco ci sono tutte le stagioni prima di questa."""
        if season < 1 or any(s not in self.disk for s in range(1, season)):
            return None
        pos = sum(self.disk[s] for s in range(1, season)) + number
        return self.regular[pos - 1] if 0 < pos <= len(self.regular) else None


def _owner(folder: Path, files: list[Path], linked: dict, owners: dict):
    """Il titolo della cartella: quello che la ha come cartella, o quello con più file collegati dentro."""
    if _p(folder) in owners:
        return owners[_p(folder)]
    count: dict[tuple, int] = {}
    for f in files:
        hit = linked.get(_p(f))
        if hit:
            count[hit[:2]] = count.get(hit[:2], 0) + 1
    return max(count, key=count.get) if count else None


def _sub_name(f: Path, folder: Path) -> str | None:
    """La sottocartella fra la cartella del titolo e il file, se non è una «Season N»: es. «Saint Seiya Hades»."""
    try:
        rel = f.relative_to(folder)
    except ValueError:
        return None
    for part in rel.parents:
        if str(part) == ".":
            break
        name = part.name if part.parent == Path(".") else None
        if name and not _SEASON_DIR.match(name) and name.lower() not in EXTRA_DIRS:
            return name
    return None


def _in_extras(f: Path, folder: Path) -> bool:
    try:
        return any(p.lower() in EXTRA_DIRS for p in f.relative_to(folder).parts[:-1])
    except ValueError:
        return False


def _ep_label(e) -> str:
    return _code(e["season"], e["number"]) + (f" «{e['title']}»" if e["title"] else "")


def _episode_voce(db: Database, f: Path, folder: Path, sh: _Show) -> dict:
    show = sh.row
    info = _parse(f)
    v = {"episodio": _code(info.season, info.episodes[0]) if info else None}
    sub = _sub_name(f, folder)
    sub = None if sub in sh.linked_subs else sub          # una sottocartella con episodi collegati è della serie
    a_mano = {"azione": "a_mano", "show_id": show["id"], "etichetta": "Scegli l'episodio…"}
    if not info:
        hit = sh.by_name(f)
        if hit is not None and not hit["file_path"]:
            return {**v, "motivo": "non_riconosciuto", "spiegazione": f"Il nome non ha SxxEyy, ma il titolo è quello di {_ep_label(hit)}.",
                    "proposte": [{"azione": "collega", "episodio_id": hit["id"], "etichetta": f"Collega a {_ep_label(hit)}"}, a_mano]}
        if sub:
            return {**v, "motivo": "altra_serie", "spiegazione": f"È nella sottocartella «{sub}»: forse un'altra serie.",
                    "proposte": [_other(folder, sub), a_mano]}
        return {**v, "motivo": "non_riconosciuto", "spiegazione": "Dal nome non si capisce quale episodio sia.", "proposte": [a_mano]}
    ep = db.episode_by_alias(show["id"], info.season, info.episodes[0])
    if ep is not None:
        other = ep["file_path"]
        if other and _p(other) != _p(f) and Path(other).exists():
            if sub:       # «Hades/S01E01» quando S01E01 di «Saint Seiya» c'è già: un'altra serie, non un doppione
                return {**v, "motivo": "altra_serie", "spiegazione": f"È nella sottocartella «{sub}» e {_ep_label(ep)} di "
                        f"«{show['title']}» ha già il suo file: forse è un'altra serie.", "altro": _p(other),
                        "proposte": [_other(folder, sub), {"azione": "tieni_migliore", "episodio_id": ep["id"], "altro": _p(other),
                                                           "etichetta": f"È {_ep_label(ep)}: tieni la migliore"}, a_mano]}
            return {**v, "motivo": "doppione",
                    "spiegazione": f"{_ep_label(ep)} ha già il suo file ({_size(other) / 1e9:.1f} GB contro {_size(f) / 1e9:.1f} GB).",
                    "altro": _p(other),
                    "proposte": [{"azione": "tieni_migliore", "episodio_id": ep["id"], "altro": _p(other),
                                  "etichetta": "Tieni la migliore delle due"}, {"azione": "ignora", "etichetta": "Lascialo dov'è"}]}
        collega = {"azione": "collega", "episodio_id": ep["id"], "etichetta": f"Collega a {_ep_label(ep)}"}
        if sub:
            return {**v, "motivo": "altra_serie", "spiegazione": f"È nella sottocartella «{sub}»: forse un'altra serie "
                    f"(oppure {_ep_label(ep)} di «{show['title']}»).", "proposte": [_other(folder, sub), collega, a_mano]}
        return {**v, "motivo": "non_letto", "spiegazione": f"È {_ep_label(ep)}: Pinakes non l'aveva ancora collegato.",
                "proposte": [collega]}
    # numerazione che i metadati non hanno: prima il titolo dell'episodio, poi il conto
    alias, taken = [], []
    for why, hit in (("il titolo coincide", sh.by_name(f)), ("contando gli episodi", sh.absolute(info.season, info.episodes[0]))):
        if hit is None:
            continue
        other = hit["file_path"]
        if other and _p(other) != _p(f) and Path(other).exists():
            taken.append((why, hit))           # è un episodio che ha già il suo file: un'altra versione
        elif all(a["episodio_id"] != hit["id"] for a in alias):
            alias.append({"azione": "alias", "show_id": show["id"], "stagione": info.season, "numero": info.episodes[0],
                          "episodio_id": hit["id"], "etichetta": f"È {_ep_label(hit)} ({why})"})
    if not alias and taken:
        why, hit = taken[0]
        other = hit["file_path"]
        return {**v, "motivo": "doppione", "altro": _p(other),
                "spiegazione": f"È {_ep_label(hit)} ({why}), che ha già il suo file "
                               f"({_size(other) / 1e9:.1f} GB contro {_size(f) / 1e9:.1f} GB).",
                "proposte": [{"azione": "tieni_migliore", "episodio_id": hit["id"], "altro": _p(other),
                              "etichetta": "Tieni la migliore delle due"}, {"azione": "ignora", "etichetta": "Lascialo dov'è"}, a_mano]}
    if alias:
        return {**v, "motivo": "numerazione",
                "spiegazione": f"{v['episodio']} nei dati della serie non c'è: la numerazione su disco è diversa.",
                "proposte": [*alias, a_mano]}
    if sub:
        return {**v, "motivo": "altra_serie", "spiegazione": f"È nella sottocartella «{sub}» e nei dati di «{show['title']}» "
                f"{v['episodio']} non c'è: forse è un'altra serie.", "proposte": [_other(folder, sub), a_mano]}
    tot = len(sh.regular)
    what = (f"la stagione {info.season}" if info.season not in sh.seasons else f"l'episodio {v['episodio']}")
    from castarr import library
    proposte = [{"azione": "aggiorna", "show_id": show["id"], "etichetta": "Aggiorna i dati della serie"}, a_mano]
    ns = len(sh.seasons - {0})
    expl = f"Nei dati di «{show['title']}» ({ns} {'stagione' if ns == 1 else 'stagioni'}, {tot} episodi) {what} non c'è."
    if library.finished(show):        # conclusa: forse un seguito messo come stagione
        expl += " La serie è conclusa: forse è un seguito messo come stagione."
        proposte.insert(1, _other(folder, None, show["title"]))
    return {**v, "motivo": "mancante", "spiegazione": expl, "proposte": proposte}


def _other(folder: Path, sub: str | None, query: str | None = None) -> dict:
    from castarr.scanner import parse_movie
    name = sub or query or folder.name
    return {"azione": "altra_serie", "cartella": _p(folder / sub) if sub else None, "cerca": parse_movie(name)[0],
            "etichetta": "Collega a un'altra serie…"}


def _movie_voce(db: Database, f: Path, folder: Path, movie_id: int) -> dict:
    m = db.movie(movie_id)
    main = m["file_path"] if m else None
    big = _size(main)
    keep = {"azione": "ignora", "etichetta": "Lascialo dov'è"}
    if main and Path(main).exists() and _size(f) == big and Path(main).name.lower() == f.name.lower():
        return {"motivo": "copia", "spiegazione": "Identico al file del film.", "altro": _p(main),
                "proposte": [{"azione": "cancella", "altro": _p(main), "etichetta": "Cancella questa copia"}, keep]}
    if _in_extras(f, folder) or (big and _size(f) < big * EXTRA_SHARE):
        return {"motivo": "extra", "spiegazione": "Video piccolo accanto al film: un trailer o un contenuto speciale?",
                "proposte": [keep, {"azione": "cancella", "etichetta": "Cancellalo"}]}
    if main and Path(main).exists():
        return {"motivo": "doppione", "spiegazione": f"Un'altra versione di «{m['title']}» ({big / 1e9:.1f} GB contro "
                f"{_size(f) / 1e9:.1f} GB).", "altro": _p(main),
                "proposte": [{"azione": "tieni_migliore", "film_id": movie_id, "altro": _p(main), "etichetta": "Tieni la migliore delle due"}, keep]}
    return {"motivo": "non_letto", "spiegazione": f"«{m['title']}» non ha un file: è questo?" if m else "Film senza file.",
            "proposte": [{"azione": "collega", "film_id": movie_id, "etichetta": "Collega al film"}, keep]}


def find(db: Database, settings: Settings, only: set[str] | None = None) -> list[dict]:
    """[{file, byte, radice, cartella, titolo:{tipo,id,titolo}, motivo, spiegazione, proposte}] dei video sciolti
    nelle cartelle già collegate (in parte) a un titolo. only: solo queste cartelle dei titoli."""
    linked = _linked(db)
    owners = {}
    for r in db.conn.execute("SELECT id, path FROM shows WHERE path IS NOT NULL"):
        owners[_p(r["path"])] = ("serie", r["id"])
    for r in db.conn.execute("SELECT id, path FROM movies WHERE path IS NOT NULL"):
        owners[_p(r["path"])] = ("film", r["id"])
    copies = unmatched._linked_by_name(db)
    skip = set(ignored(db))
    roots = [("serie", r) for r in settings.radici_serie()] + [("film", r) for r in settings.radici_film()]
    all_roots = {_p(r) for _, r in roots}
    out, seen = [], set()
    for tipo, root in roots:
        try:
            children = sorted(c for c in Path(root).iterdir() if c.is_dir() and not c.name.startswith("."))
        except OSError:
            continue
        for child in children:
            path = _p(child)
            if only is not None and path not in only:
                continue
            if path in seen or any(r == path or r.startswith(path + "/") for r in all_roots):
                continue
            seen.add(path)
            try:
                files = list(unmatched._videos(child))
            except OSError:
                continue
            loose = [f for f in files if _p(f) not in linked and _p(f) not in skip]
            if not loose or not any(_p(f) in linked for f in files):
                continue                     # niente di sciolto, o nessun file collegato: è di «Da abbinare»
            own = _owner(child, files, linked, owners)
            if own is None:
                continue
            sh = None
            if own[0] == "serie":
                row = db.show(own[1])
                if row is None:
                    continue
                sh = _Show(db, row, child, files, linked)
                titolo = {"tipo": "serie", "id": row["id"], "titolo": row["title"]}
            else:
                row = db.movie(own[1])
                if row is None:
                    continue
                titolo = {"tipo": "film", "id": row["id"], "titolo": row["title"]}
            mine = []
            for f in loose:
                same = unmatched._copy_owner([f], copies)
                if same:
                    other = next((o for _, _, _, o in copies.get(f.name.lower(), ()) if _p(o) != _p(f)
                                  and _size(o) == _size(f)), None)
                    v = {"motivo": "copia", "spiegazione": f"Stesso nome e stessa dimensione di un file già collegato a «{same['titolo']}».",
                         "altro": _p(other) if other else None,
                         "proposte": [{"azione": "cancella", "altro": _p(other) if other else None, "etichetta": "Cancella questa copia"},
                                      {"azione": "ignora", "etichetta": "Lasciala dov'è"}]}
                elif sh is not None:
                    v = _episode_voce(db, f, child, sh)
                else:
                    v = _movie_voce(db, f, child, titolo["id"])
                mine.append({"file": _p(f), "nome": f.name, "byte": _size(f), "radice": _p(root), "cartella": path,
                             "titolo": titolo, **v})
            out += _same_episode(mine)
    return sorted(out, key=lambda v: (v["cartella"].lower(), v["file"].lower()))


def _same_episode(voci: list[dict]) -> list[dict]:
    """Due file sciolti che diventerebbero lo stesso episodio (es. «S02E01 SDTV.avi» e «S02E01 1080p.mkv» numerati
    diversi dai dati): sono due versioni della stessa puntata. Il più grande tiene la proposta; gli altri diventano
    «un'altra versione» di quello, e «Tieni la migliore» collega il migliore dei due e cancella l'altro."""
    claims: dict[int, list] = {}
    for v in voci:
        first = v["proposte"][0] if v.get("proposte") else {}
        if first.get("azione") in ("alias", "collega") and first.get("episodio_id"):
            claims.setdefault(first["episodio_id"], []).append(v)
    for eid, vs in claims.items():
        if len(vs) < 2:
            continue
        vs.sort(key=lambda v: -v["byte"])
        big = vs[0]
        what = big["proposte"][0]["etichetta"]
        for v in vs[1:]:
            v.update({"motivo": "doppione", "altro": big["file"],
                      "spiegazione": f"È la stessa puntata di «{big['nome']}» ({big['byte'] / 1e9:.1f} GB contro "
                                     f"{v['byte'] / 1e9:.1f} GB). Proposta per quello: {what}.",
                      "proposte": [{"azione": "tieni_migliore", "episodio_id": eid, "altro": big["file"],
                                    "etichetta": "Tieni la migliore delle due"},
                                   {"azione": "ignora", "etichetta": "Lascialo dov'è"}]})
    return voci


def reclassify(db: Database, settings: Settings, voci: list[dict]) -> list[dict]:
    """Le voci di nuovo, guardando adesso le loro cartelle: dopo una proposta che non è andata (es. l'episodio
    nel frattempo ha preso un altro file) la voce mostra la proposta giusta. Quelle sistemate non tornano."""
    files = {v["file"] for v in voci}
    return [v for v in find(db, settings, {v["cartella"] for v in voci}) if v["file"] in files]


def summary(db: Database) -> dict:
    return db.get_json(KEY) or {}


def remember(db: Database, voci: list[dict]) -> list[str]:
    """Salva il conto dell'ultimo controllo; ritorna i file sciolti che non c'erano la volta prima."""
    before = set(summary(db).get("file") or [])
    now = [v["file"] for v in voci if v["motivo"] != "extra"]       # gli extra dei film non fanno conto
    db.set_json(KEY, {"quando": now_iso(), "numero": len(now), "extra": len(voci) - len(now), "file": now})
    db.commit()
    return [f for f in now if f not in before]


# ------------------------------------------------------------------ le proposte, applicate

def _drop(f: Path) -> int:
    """Cancella il video e i file che hanno il suo nome (sottotitoli, .nfo, immagini)."""
    size = _size(f)
    for side in f.parent.glob(f"{_glob_escape(f.stem)}.*"):
        if side != f and side.suffix.lower() in SIDE and side.is_file():
            side.unlink(missing_ok=True)
    f.unlink(missing_ok=True)
    return size


def _glob_escape(s: str) -> str:
    return "".join(f"[{c}]" if c in "*?[]" else c for c in s)


def _check_loose(db: Database, f: Path) -> None:
    if not f.is_file():
        raise ValueError(f"non esiste più: {f.name}")
    if _p(f) in _linked(db):
        raise ValueError(f"{f.name} è già collegato")


def _new_episode_id(db: Database) -> int:
    """Episodio creato a mano: id negativo lontano da quelli di TheTVDB (-id); quando la fonte lo avrà, la riga
    prende l'id vero (upsert_episode tiene file e alias)."""
    low = db.conn.execute("SELECT MIN(id) FROM episodes").fetchone()[0] or 0
    return min(low, -9_000_000_000) - 1


def apply(db: Database, settings: Settings, item: dict, meta=None) -> str:
    """Applica una proposta a un file sciolto; ritorna cosa è successo, in parole."""
    f = Path(str(item.get("file") or ""))
    az = item.get("azione")
    if az == "ignora":
        ignore(db, _p(f))
        db.commit()
        return f"{f.name}: lasciato dov'è"
    if az == "aggiorna":
        sid = int(item["show_id"])
        refresh_show(db, settings, meta, sid)
        return f"dati di «{db.show(sid)['title']}» aggiornati"
    _check_loose(db, f)
    if az == "cancella":
        other = item.get("altro")
        if other is not None:
            o = Path(other)
            if not o.is_file() or _p(o) not in _linked(db):
                raise ValueError(f"{f.name}: la copia da tenere non c'è più, non lo cancello")
            if _size(o) != _size(f) and not item.get("forza"):
                raise ValueError(f"{f.name}: non è identico all'altra copia, usa «Tieni la migliore»")
        n = _drop(f)
        unmatched._log(db, f.name, "elimina", _p(f), None)
        return f"{f.name}: cancellato ({n / 1e9:.1f} GB)"
    if az == "tieni_migliore":
        other = Path(str(item.get("altro") or ""))
        if not other.is_file():
            raise ValueError("l'altra copia non c'è più")
        lingua = settings.lingua_mia
        mine_better = unmatched._quality(f, lingua) > unmatched._quality(other, lingua)
        if item.get("episodio_id"):
            eid = int(item["episodio_id"])
            row = db.conn.execute("SELECT * FROM episodes WHERE id = ?", (eid,)).fetchone()
            cur = row["file_path"] if row else None
            if not row or (cur and _p(cur) not in (_p(other), _p(f)) and Path(cur).exists()):
                raise ValueError("l'episodio ora ha un altro file: ricontrolla")

            def setter(p: str, row=row) -> None:      # col nome di quel file la scansione lo ritrova (alias)
                info = _parse(Path(p))
                if info and (info.season, info.episodes[0]) != (row["season"], row["number"]):
                    db.set_episode_alias(row["show_id"], info.season, info.episodes[0], row["id"])
                db.set_episode_file(row["id"], p)
        else:
            mid = int(item["film_id"])
            m = db.movie(mid)
            if not m or _p(m["file_path"] or "") != _p(other):
                raise ValueError("il film ora ha un altro file: ricontrolla")
            setter = lambda p: db.set_movie_file(mid, p)
        if mine_better:
            setter(_p(f))
            db.commit()
            n = _drop(other)
            unmatched._log(db, other.name, "elimina", _p(other), _p(f))
            return f"{f.name}: tenuto (migliore); cancellato l'altro ({n / 1e9:.1f} GB)"
        setter(_p(other))                   # l'altro resta, ed è lui il file dell'episodio (se non lo era già)
        db.commit()
        n = _drop(f)
        unmatched._log(db, f.name, "elimina", _p(f), _p(other))
        return f"{f.name}: cancellato, l'altro è migliore ({n / 1e9:.1f} GB)"
    if az in ("alias", "collega", "crea"):
        if item.get("film_id"):
            mid = int(item["film_id"])
            if db.movie(mid) is None:
                raise ValueError("film sconosciuto")
            db.set_movie_file(mid, _p(f))
            db.commit()
            return f"{f.name}: collegato al film"
        sid = int(item["show_id"]) if item.get("show_id") else None
        if az == "crea":
            season, number = int(item["stagione"]), int(item["numero"])
            if db.episode(sid, season, number) is not None:
                raise ValueError(f"{_code(season, number)} c'è già: sceglilo dall'elenco")
            eid = _new_episode_id(db)
            db.conn.execute("INSERT INTO episodes(id, show_id, season, number, title, first_aired) VALUES(?, ?, ?, ?, ?, NULL)",
                            (eid, sid, season, number, (item.get("titolo") or "").strip() or None))
        else:
            eid = int(item["episodio_id"])
        ep = db.conn.execute("SELECT * FROM episodes WHERE id = ?", (eid,)).fetchone()
        if ep is None:
            raise ValueError("episodio sconosciuto")
        if ep["file_path"] and _p(ep["file_path"]) != _p(f) and Path(ep["file_path"]).exists():
            raise ValueError(f"{_ep_label(ep)} ha già un file ({Path(ep['file_path']).name}): sono due versioni della "
                             "stessa puntata, ora la voce propone di tenere la migliore")
        info = _parse(f)
        if info and (info.season, info.episodes[0]) != (ep["season"], ep["number"]):
            db.set_episode_alias(ep["show_id"], info.season, info.episodes[0], eid)   # così la scansione lo ritrova
        db.set_episode_file(eid, _p(f))
        db.commit()
        return f"{f.name}: collegato a {_ep_label(ep)}"
    raise ValueError(f"azione sconosciuta: {az}")


def refresh_show(db: Database, settings: Settings, meta, show_id: int) -> None:
    from castarr import library
    if meta is None:
        raise ValueError("nessuna fonte di dati configurata")
    full = meta.show(show_id)
    if full and full.get("id") == show_id:
        db.upsert_show(full)
    library.add_show(db, meta, {"id": show_id, "title": db.show(show_id)["title"]}, settings.lingua_mia)
    db.commit()


def to_other_show(db: Database, settings: Settings, meta, folder: str | None, files: list[str], trakt_id: int,
                  progress=lambda m: None) -> dict:
    """Collega a un'altra serie i file sciolti (quelli dati, o tutti quelli della sottocartella) e li sposta nella
    sua cartella. Ritorna {collegati, spostati, lasciati, errori, cartella, fatti: [percorsi di prima]}."""
    from castarr import library
    from castarr.importer import season_folder, show_folder
    if db.show(trakt_id) is None:
        show = meta.show(trakt_id)
        library.add_show(db, meta, show, settings.lingua_mia, origine="import")
        if library.finished(show):
            db.set_show_monitored(trakt_id, False)
        db.commit()
    show = db.show(trakt_id)
    linked = _linked(db)
    paths = [Path(x) for x in files] if files else [f for f in unmatched._videos(Path(folder or ""))]
    paths = sorted((f for f in paths if f.is_file() and _p(f) not in linked),
                   key=lambda f: ((_parse(f).season, _parse(f).episodes[0]) if _parse(f) else (999, 0), f.name.lower()))
    # prima con la numerazione del nome; se non torna per tutti, in ordine (S04E01, S04E02... diventano gli
    # episodi 1, 2... della serie scelta) quando l'ordine è d'accordo con quelli che tornano, o quando ne tornano pochi
    if not paths:
        raise ValueError("nessun file sciolto da collegare")
    direct = {f: db.episode_by_alias(trakt_id, _parse(f).season, _parse(f).episodes[0]) if _parse(f) else None for f in paths}
    free = lambda e: e is not None and not (e["file_path"] and Path(e["file_path"]).exists())
    if not all(free(e) for e in direct.values()):
        # la numerazione non torna per tutti: in ordine, se l'ordine non contraddice quelli che tornano
        regular = [e for e in db.episodes(trakt_id) if e["season"] >= 1 and free(e)]
        ordered = dict(zip(paths, regular + [None] * len(paths)))
        agree = all(ordered[f] is not None and ordered[f]["id"] == e["id"] for f, e in direct.items() if free(e))
        if agree or sum(1 for e in direct.values() if free(e)) * 2 < len(paths):
            direct = ordered
    base = show_folder(settings, show)
    rep = {"collegati": 0, "spostati": 0, "lasciati": [], "errori": [], "cartella": _p(base), "fatti": []}
    for i, f in enumerate(paths):
        ep = direct.get(f)
        progress(f"{i + 1}/{len(paths)} {f.name}")
        if not free(ep):
            rep["lasciati"].append(f.name)
            continue
        dest = season_folder(base, ep["season"]) / f.name
        try:
            if _p(dest) != _p(f):
                if dest.exists():
                    raise ValueError(f"esiste già {dest}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                unmatched._safe_move(f, dest)
                for side in f.parent.glob(f"{_glob_escape(f.stem)}.*"):
                    if side.suffix.lower() in SIDE and side.is_file():
                        unmatched._safe_move(side, dest.parent / side.name)
                rep["spostati"] += 1
            info = _parse(dest)
            if info and (info.season, info.episodes[0]) != (ep["season"], ep["number"]):
                db.set_episode_alias(trakt_id, info.season, info.episodes[0], ep["id"])
            db.set_episode_file(ep["id"], _p(dest))
            db.commit()
            rep["collegati"] += 1
            rep["fatti"].append(_p(f))          # il percorso di prima: il pannello toglie la voce senza ricaricare
        except (OSError, ValueError) as e:
            rep["errori"].append(f"{f.name}: {e}")
    if rep["collegati"] and not show["path"]:
        db.set_show_path(trakt_id, _p(base))
    db.commit()
    if folder and Path(folder).is_dir() and not any(True for _ in unmatched._videos(Path(folder))):
        import shutil
        shutil.rmtree(folder, ignore_errors=True)          # restano solo immagini e .nfo
    unmatched._log(db, show["title"], "collega", folder or (str(paths[0].parent) if paths else None), _p(base))
    return rep


def in_folders(db: Database, folders: list[str]) -> int:
    """Quanti video sciolti ci sono in queste cartelle (il riepilogo dopo un import)."""
    linked = _linked(db)
    n = 0
    for d in folders:
        p = Path(d)
        try:
            n += sum(1 for f in unmatched._videos(p) if _p(f) not in linked) if p.exists() else 0
        except OSError:
            pass
    return n


def episode_choices(db: Database, show_id: int) -> list[dict]:
    """Gli episodi della serie, per collegare a mano: [{id, codice, titolo, file}]."""
    return [{"id": e["id"], "stagione": e["season"], "numero": e["number"], "codice": _code(e["season"], e["number"]),
             "titolo": e["title"], "file": os.path.basename(e["file_path"]) if e["file_path"] else None}
            for e in db.episodes(show_id)]


# ------------------------------------------------------------------ chiedi all'agente (una serie, tutti i suoi file)
_CODE = re.compile(r"S(\d{1,3})\s*E(\d{1,4})", re.IGNORECASE)


def _rel(path: str, folder: str) -> str:
    return path[len(folder) + 1:] if path.startswith(folder + "/") else Path(path).name


def agent_request(db: Database, voci: list[dict]) -> dict:
    """I dati per l'agente: la serie, i suoi episodi, i file già collegati della cartella (la prova di come è
    numerata su disco) e i file sciolti. voci: quelle di una serie sola."""
    t = voci[0]["titolo"]
    if t["tipo"] != "serie":
        raise ValueError("l'agente sistema i file delle serie")
    show = db.show(int(t["id"]))
    if show is None:
        raise ValueError("serie sconosciuta")
    folder = voci[0]["cartella"]
    eps = db.episodes(show["id"])
    lines = [f"S{e['season']:02d}E{e['number']:03d} {e['title'] or ''}".rstrip()
             + (f" [ha già: {Path(e['file_path']).name}]" if e["file_path"] else "") for e in eps]
    per_dir: dict[str, list] = {}               # file collegati della cartella: fino a 20 per sottocartella
    for e in eps:
        fp = _p(e["file_path"] or "")
        if fp.startswith(folder + "/"):
            rel = _rel(fp, folder)
            per_dir.setdefault(str(Path(rel).parent), []).append(f"{rel} → S{e['season']:02d}E{e['number']:03d}")
    linked = [x for d in sorted(per_dir) for x in sorted(per_dir[d])[:20]][:600]
    return {"serie": {"titolo": show["title"], "anno": show["year"], "stato": show["status"],
                      "id": {"tvdb": show["tvdb"], "tmdb": show["tmdb"], "imdb": show["imdb"]}},
            "episodi": lines[:3000], "collegati": linked,
            "sciolti": [{"file": _rel(v["file"], v["cartella"]), "pinakes": v.get("spiegazione")} for v in voci][:1500]}


def agent_plan(db: Database, voci: list[dict], res: dict) -> dict:
    """La risposta dell'agente, controllata e tradotta in proposte che «Applica» sa fare:
    {spiegazione, passi: [{file, nome, voce, etichetta, perche}], altre_serie: [{serie, file, perche}], dubbi: [...]}.
    Due file sullo stesso episodio (o un episodio che ha già un file): «tieni la migliore»."""
    by_rel = {_rel(v["file"], v["cartella"]): v for v in voci}
    by_name = {Path(v["file"]).name: v for v in voci}
    show_id = int(voci[0]["titolo"]["id"])
    claims: dict[int, list] = {}
    passi, altre, dubbi, seen = [], {}, [], set()
    for x in res.get("file") or []:
        v = by_rel.get(str(x.get("file") or "")) or by_name.get(Path(str(x.get("file") or "")).name)
        if v is None or v["file"] in seen:
            continue
        seen.add(v["file"])
        why = str(x.get("perche") or "")
        if x.get("azione") == "episodio":
            m = _CODE.search(str(x.get("episodio") or ""))
            ep = db.episode(show_id, int(m.group(1)), int(m.group(2))) if m else None
            if ep is None:
                dubbi.append({"file": v["file"], "nome": v["nome"], "perche": f"l'agente dice {x.get('episodio')}, che nei dati non c'è"
                              + (f" ({why})" if why else "")})
                continue
            claims.setdefault(ep["id"], []).append((v, ep, why))
        elif x.get("azione") == "altra_serie" and x.get("serie"):
            a = altre.setdefault(str(x["serie"]), {"serie": str(x["serie"]), "file": [], "perche": why})
            a["file"].append(v["file"])
        elif x.get("azione") == "ignora":
            passi.append({"file": v["file"], "nome": v["nome"], "voce": {"azione": "ignora"},
                          "etichetta": "Lascialo dov'è (non è un episodio)", "perche": why})
        else:
            dubbi.append({"file": v["file"], "nome": v["nome"], "perche": why or "l'agente non lo sa"})
    for eid, cs in claims.items():
        ep = cs[0][1]
        cur = ep["file_path"] if ep["file_path"] and Path(ep["file_path"]).exists() else None
        cs.sort(key=lambda c: -c[0]["byte"])
        label = _ep_label(ep)
        for i, (v, _, why) in enumerate(cs):
            if cur and _p(cur) != v["file"]:
                item = {"azione": "tieni_migliore", "episodio_id": eid, "altro": _p(cur)}
                text = f"È {label}, che ha già un file: tieni la migliore"
            elif i == 0:
                item = {"azione": "collega", "episodio_id": eid}
                text = f"Collega a {label}"
            else:
                item = {"azione": "tieni_migliore", "episodio_id": eid, "altro": cs[0][0]["file"]}
                text = f"È {label} come «{cs[0][0]['nome']}»: tieni la migliore"
            passi.append({"file": v["file"], "nome": v["nome"], "voce": item, "etichetta": text, "perche": why})
    for v in voci:                                   # quelli che l'agente non ha nominato
        if v["file"] not in seen:
            dubbi.append({"file": v["file"], "nome": v["nome"], "perche": "l'agente non ne ha parlato"})
    return {"spiegazione": str(res.get("spiegazione") or ""), "passi": passi, "altre_serie": list(altre.values()),
            "dubbi": dubbi}
