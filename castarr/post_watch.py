"""Ciclo di vita dei file: i visti, le azioni sui file (archivia, elimina, rimasterizza) e «Archivia/Elimina ora».
Le regole ora stanno nei cataloghi (regole.py, che usa _apply di qui); quelle a passi qui sotto sono il formato di
prima, che regole.migrate porta nei cataloghi.

Una regola ha un punto di partenza e dei passi, es.
    {"base": "visione", "passi": [{"giorni": 365, "azione": "archivia"},
                                  {"giorni": 1095, "azione": "elimina"}]}
= tienilo un anno dopo averlo visto, poi spostalo sul NAS di archivio, dopo tre anni eliminalo.

Le regole si danno per stagione, per serie, per film, oppure predefinite (film / serie):
vale la più specifica. Il passo da applicare è l'ultimo il cui tempo è passato.

- archivia : sposta il file nell'archivio del suo catalogo, con lo stesso percorso relativo
             (es. /library/Serie Tv/X/... -> /archivio/Serie Tv/X/...). Se il NAS di archivio
             è spento si aspetta: lo sposta la prima volta che lo trova acceso.
- elimina  : cancella il file (anche se è in archivio: allora serve l'archivio acceso);
             l'episodio/film non è più seguito, così non torna.
- rimasterizza : mette il file nella coda di riduzione (shrink.py: tracce, formato del tuo lettore,
             video ricodificato se troppo pesante). Si fa una volta sola per file e non ferma i
             passi dopo: es. «subito rimasterizza, dopo un anno archivia».

Le azioni si possono anche avviare a mano (archivia/elimina subito, o "applica le regole").
Ogni azione finisce nel registro (post_watch_log).
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from castarr.config import Settings
from castarr.db import Database, now_iso

AZIONI = ("archivia", "elimina", "rimasterizza")
TERMINALI = ("archivia", "elimina")
DONE_KEY = "rimasterizzati"       # ["episodes:12", "movies:5", ...]: già messi in coda una volta
BASI = ("visione", "arrivo")
SCOPES = ("predefinita_film", "predefinita_serie", "serie", "stagione", "film")


@dataclass
class Report:
    eliminati: int = 0
    archiviati: int = 0
    rimasterizzati: int = 0
    da_ridurre: list = None       # percorsi appena messi in coda di riduzione
    in_attesa: int = 0          # archivio spento o non configurato
    errori: int = 0

    def note(self) -> str:
        parts = []
        if self.eliminati:
            parts.append(f"eliminati {self.eliminati}")
        if self.archiviati:
            parts.append(f"archiviati {self.archiviati}")
        if self.rimasterizzati:
            parts.append(f"in coda di rimasterizzazione {self.rimasterizzati}")
        if self.in_attesa:
            parts.append(f"in attesa dell'archivio {self.in_attesa}")
        if self.errori:
            parts.append(f"errori {self.errori}")
        return "ciclo di vita: " + ", ".join(parts) if parts else ""


# ------------------------------------------------------------------ titoli visti

def mark_watched(db: Database, items: list[dict]) -> dict:
    """items: [{percorso, utente, quando}] dal plugin. Ritorna quanti file ha riconosciuto."""
    found = 0
    for it in items:
        path = str(it.get("percorso") or "")
        when = it.get("quando") or now_iso()
        if not path:
            continue
        for table in ("episodes", "movies"):
            found += db.conn.execute(
                f"UPDATE {table} SET watched_at = COALESCE(watched_at, ?), watched_by = COALESCE(watched_by, ?) "
                f"WHERE file_path = ?", (when, it.get("utente"), path)).rowcount
    db.commit()
    return {"riconosciuti": found, "ricevuti": len(items)}


# ------------------------------------------------------------------ regole

def clean_rule(rule: dict | None) -> dict | None:
    """Valida una regola; None = nessuna regola propria (vale quella di livello superiore)."""
    if rule is None:
        return None
    base = rule.get("base", "visione")
    if base not in BASI:
        raise ValueError("base deve essere 'visione' o 'arrivo'")
    steps = []
    for s in rule.get("passi") or []:
        azione, giorni = s.get("azione"), int(s.get("giorni", 0))
        if azione not in AZIONI:
            raise ValueError("azione deve essere 'archivia', 'elimina' o 'rimasterizza'")
        if giorni < 0:
            raise ValueError("i giorni non possono essere negativi")
        steps.append({"giorni": giorni, "azione": azione})
    steps.sort(key=lambda s: s["giorni"])
    return {"base": base, "passi": steps}


def _key(scope: str, ref_id: int | None, season: int | None) -> tuple:
    return scope, ref_id or 0, season if season is not None else -1


def set_rule(db: Database, scope: str, ref_id: int | None, season: int | None, rule: dict | None) -> None:
    if scope not in SCOPES:
        raise ValueError(f"tipo di regola sconosciuto: {scope}")
    s, r, n = _key(scope, ref_id, season)
    db.conn.execute("DELETE FROM lifecycle_rules WHERE scope = ? AND ref_id = ? AND season = ?", (s, r, n))
    rule = clean_rule(rule)
    if rule is not None:
        db.conn.execute("INSERT INTO lifecycle_rules(scope, ref_id, season, regola) VALUES(?, ?, ?, ?)",
                        (s, r, n, json.dumps(rule)))
    db.commit()


SHELF_RULES = "regole_scaffali"     # {nome del catalogo: regola}: la ereditano i titoli senza una loro


def shelf_rules(db: Database) -> dict:
    return db.get_json(SHELF_RULES) or {}


def set_shelf_rule(db: Database, name: str, rule: dict | None) -> None:
    cur = shelf_rules(db)
    rule = clean_rule(rule)
    if rule is None:
        cur.pop(name, None)
    else:
        cur[name] = rule
    db.set_json(SHELF_RULES, cur)
    db.commit()


def shelf_of(db: Database, settings: Settings, kind: str, ref_id: int) -> str | None:
    """Il catalogo di un titolo (film o serie), per la sua regola di base."""
    from castarr import categories
    row = db.movie(ref_id) if kind == "film" else db.show(ref_id)
    if row is None:
        return None
    cat, _ = categories.of(settings, kind, row)
    return cat["nome"] if cat else None


def all_rules(db: Database) -> dict:
    out = {(r["scope"], r["ref_id"], r["season"]): json.loads(r["regola"])
           for r in db.conn.execute("SELECT * FROM lifecycle_rules")}
    for name, rule in shelf_rules(db).items():
        out[("scaffale:" + name, 0, -1)] = rule
    return out


def resolve(rules: dict, kind: str, ref_id: int, season: int | None = None,
            shelf: str | None = None) -> tuple[dict | None, str]:
    """La regola che vale per un film (kind=film) o un episodio/stagione (kind=serie), e da dove viene:
    titolo (stagione, serie o film), poi il suo catalogo, poi la predefinita."""
    shelf_link = [(("scaffale:" + shelf, 0, -1), f"del catalogo «{shelf}»")] if shelf else []
    if kind == "film":
        chain = [(_key("film", ref_id, None), "film"), *shelf_link, (_key("predefinita_film", None, None), "predefinita film")]
    else:
        chain = [(_key("stagione", ref_id, season), "stagione"), (_key("serie", ref_id, None), "serie"), *shelf_link,
                 (_key("predefinita_serie", None, None), "predefinita serie")]
        if season is None:
            chain = chain[1:]
    for key, origin in chain:
        if key in rules:
            return rules[key], origin
    return None, "nessuna"


def describe(rule: dict | None) -> str:
    if not rule or not rule["passi"]:
        return "nessuna azione"
    base = "dalla visione" if rule["base"] == "visione" else "dall'arrivo"
    return ", poi ".join(f"dopo {_human(s['giorni'])} {base} {s['azione']}" for s in rule["passi"])


def _human(days: int) -> str:
    if days and days % 365 == 0:
        n = days // 365
        return f"{n} anno" if n == 1 else f"{n} anni"
    if days and days % 30 == 0:
        n = days // 30
        return f"{n} mese" if n == 1 else f"{n} mesi"
    return f"{days} giorno" if days == 1 else f"{days} giorni"


# ------------------------------------------------------------------ file

def archive_target(settings: Settings, path: str, archivio: str | None = None) -> Path | None:
    """Dove va archiviato il file: la cartella di archivio del suo catalogo, o l'archivio scelto (vedi archivi.py)."""
    from castarr import archivi
    return archivi.target(settings, path, archivio)


def in_archive(settings: Settings, path: str) -> bool:
    from castarr import archivi
    return archivi.in_archive(settings, path)


def archive_ready(settings: Settings, path: str | None = None, archivio: str | None = None) -> bool:
    """La cartella di archivio (del file, o almeno una) è accesa e scrivibile?"""
    from castarr import archivi
    return archivi.ready(settings, path, archivio)


def _prune(folder: Path, stop: set[Path]) -> None:
    """Toglie le cartelle rimaste vuote (Season NN, la cartella del film) fino alle radici."""
    try:
        while folder not in stop and folder.parent != folder and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent
    except OSError:
        pass


def _companions(f: Path) -> list[Path]:
    """Sottotitoli e .nfo con lo stesso nome del video."""
    try:
        return [p for p in f.parent.iterdir() if p != f and p.is_file() and p.name.startswith(f.stem + ".")]
    except OSError:
        return []


def _log(db: Database, titolo: str, azione: str, da: str, a: str | None, esito: str) -> None:
    db.conn.execute("INSERT INTO post_watch_log(quando, titolo, azione, da, a, esito) VALUES(?, ?, ?, ?, ?, ?)",
                    (now_iso(), titolo, azione, da, a, esito))


# ------------------------------------------------------------------ cosa fare

def _files(db: Database, scope: dict | None = None) -> list[dict]:
    """Episodi e film con un file. scope: {tipo: serie|stagione|film|episodio, id, stagione}."""
    out = []
    tipo = (scope or {}).get("tipo")
    if tipo in (None, "serie", "stagione", "episodio"):
        sql = ("SELECT e.id, e.show_id, e.season, e.number, e.file_path, e.watched_at, e.file_added_at, s.title "
               "FROM episodes e JOIN shows s ON s.id = e.show_id WHERE e.file_path IS NOT NULL")
        args: list = []
        if tipo in ("serie", "stagione"):
            sql += " AND e.show_id = ?"
            args.append(int(scope["id"]))
        if tipo == "stagione":
            sql += " AND e.season = ?"
            args.append(int(scope["stagione"]))
        if tipo == "episodio":
            sql += " AND e.id = ?"
            args.append(int(scope["id"]))
        for e in db.conn.execute(sql, args):
            out.append({"tabella": "episodes", "id": e["id"], "kind": "serie", "ref": e["show_id"],
                        "season": e["season"], "file": e["file_path"], "visto": e["watched_at"],
                        "arrivo": e["file_added_at"],
                        "titolo": f"{e['title']} S{e['season']:02d}E{e['number']:02d}"})
    if tipo in (None, "film"):
        sql = "SELECT id, title, year, file_path, watched_at, file_added_at FROM movies WHERE file_path IS NOT NULL"
        args = []
        if tipo == "film":
            sql += " AND id = ?"
            args.append(int(scope["id"]))
        for m in db.conn.execute(sql, args):
            out.append({"tabella": "movies", "id": m["id"], "kind": "film", "ref": m["id"], "season": None,
                        "file": m["file_path"], "visto": m["watched_at"], "arrivo": m["file_added_at"],
                        "titolo": f"{m['title']} ({m['year']})" if m["year"] else m["title"]})
    return out


def _days_since(iso: str | None, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 86400


def _where(db: Database, settings: Settings, f: dict, shelf: str | None, tags: dict) -> str | None:
    """In quale archivio («Archivia ora»): il primo che fa da archivio per il catalogo del titolo."""
    if not settings.archivi:
        return None
    from castarr import regole
    return regole.first_archive(settings, shelf)


def due(db: Database, settings: Settings, now: datetime | None = None, scope: dict | None = None) -> list[dict]:
    """Cosa va fatto adesso secondo le regole (archivia o elimina), con il motivo."""
    now = now or datetime.now(timezone.utc)
    rules = all_rules(db)
    done = set(db.get_json(DONE_KEY) or [])
    shelves: dict = {}
    tags: dict = {}
    out = []
    for f in _files(db, scope):
        key = (f["kind"], f["ref"])
        if key not in shelves:
            shelves[key] = shelf_of(db, settings, f["kind"], f["ref"])
        rule, origin = resolve(rules, f["kind"], f["ref"], f["season"], shelves[key])
        if not rule or not rule["passi"]:
            continue
        elapsed = _days_since(f["visto"] if rule["base"] == "visione" else f["arrivo"], now)
        if elapsed is None:
            continue
        passed = [s for s in rule["passi"] if s["giorni"] <= elapsed]
        if not passed:
            continue
        terminal = [s["azione"] for s in passed if s["azione"] in TERMINALI]
        action = terminal[-1] if terminal else None
        if action != "elimina" and any(s["azione"] == "rimasterizza" for s in passed) \
                and f"{f['tabella']}:{f['id']}" not in done:
            out.append({**f, "azione": "rimasterizza", "regola": origin})
        if action is None:
            continue
        if action == "archivia":
            f = {**f, "archivio": _where(db, settings, f, shelves[key], tags)}
            if in_archive(settings, f["file"]) or archive_target(settings, f["file"], f["archivio"]) is None:
                continue  # già in archivio
        out.append({**f, "azione": action, "regola": origin})
    return out


def _apply(db: Database, settings: Settings, f: dict, action: str, roots: set[Path], report: Report,
           state: dict) -> None:
    path = Path(f["file"])
    if action == "rimasterizza":
        from castarr import shrink
        if not path.exists():
            return
        shrink.queue_add(db, [str(path)])
        done = db.get_json(DONE_KEY) or []
        db.set_json(DONE_KEY, [*done, f"{f['tabella']}:{f['id']}"])
        _log(db, f["titolo"], "rimasterizza", str(path), None, "in coda")
        report.rimasterizzati += 1
        report.da_ridurre = [*(report.da_ridurre or []), str(path)]
        return
    needs_archive = action == "archivia" or in_archive(settings, f["file"])
    if needs_archive:
        t = archive_target(settings, f["file"], f.get("archivio"))
        key = str(t.parts[:3]) if t is not None else "archivio:" + str(Path(f["file"]).parts[:3])
        if f.get("archivio"):
            key = "nome:" + f["archivio"]
        if key not in state:
            state[key] = archive_ready(settings, f["file"], f.get("archivio") if action == "archivia" else None)
        if not state[key]:
            report.in_attesa += 1
            return
    if action == "elimina":
        try:
            for p in [path, *_companions(path)]:
                if p.exists():
                    p.unlink()
        except OSError as e:
            _log(db, f["titolo"], "elimina", str(path), None, f"errore: {e}")
            report.errori += 1
            return
        if f["tabella"] == "movies":                 # un film eliminato non si segue più
            db.conn.execute("UPDATE movies SET file_path = NULL, monitored = 0 WHERE id = ?", (f["id"],))
        else:
            db.conn.execute("UPDATE episodes SET file_path = NULL WHERE id = ?", (f["id"],))
        from castarr.plugins import REG
        for fn in REG.hooks("file.eliminato"):       # fn(db, tabella, id): es. non riprenderlo più
            fn(db, f["tabella"], f["id"])
        _log(db, f["titolo"], "elimina", str(path), None, "ok")
        _prune(path.parent, roots)
        report.eliminati += 1
        return
    target = archive_target(settings, f["file"], f.get("archivio"))
    if target is None:
        return
    if not archive_ready(settings, f["file"], f.get("archivio") if action == "archivia" else None):
        report.in_attesa += 1                    # spento durante il giro: non si scrive mai sul disco locale
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        moved = []
        for p in [path, *_companions(path)]:
            dest = target.parent / (target.name if p == path else p.name.replace(path.stem, target.stem, 1))
            shutil.copy2(p, dest)
            if dest.stat().st_size != p.stat().st_size:
                raise OSError(f"copia incompleta di {p.name}")
            moved.append(p)
        for p in moved:
            p.unlink()
    except OSError as e:
        _log(db, f["titolo"], "archivia", str(path), str(target), f"errore: {e}")
        report.errori += 1
        return
    db.conn.execute(f"UPDATE {f['tabella']} SET file_path = ? WHERE id = ?", (str(target), f["id"]))
    _log(db, f["titolo"], "archivia", str(path), str(target), "ok")
    _prune(path.parent, roots)
    report.archiviati += 1


def run(db: Database, settings: Settings, now: datetime | None = None, scope: dict | None = None,
        force: str | None = None) -> Report:
    """Applica le regole (o, con force=archivia|elimina, quell'azione a tutto lo scope)."""
    report, state = Report(), {}
    roots = {Path(r) for r in (*settings.radici_serie(), *settings.radici_film())}
    if force:
        if force not in TERMINALI:
            raise ValueError("azione deve essere 'archivia' o 'elimina'")
        todo, shelves, tags = [], {}, {}
        for f in _files(db, scope):
            if force == "archivia":
                key = (f["kind"], f["ref"])
                if key not in shelves:
                    shelves[key] = shelf_of(db, settings, f["kind"], f["ref"])
                f = {**f, "archivio": _where(db, settings, f, shelves[key], tags)}
                if in_archive(settings, f["file"]) or archive_target(settings, f["file"], f["archivio"]) is None:
                    continue
            todo.append({**f, "azione": force})
    else:
        todo = due(db, settings, now, scope)
    for f in todo:
        _apply(db, settings, f, f["azione"], roots, report, state)
        db.commit()
    if force == "elimina" and scope and scope.get("tipo") in ("stagione", "serie"):
        # chi elimina la serie non la segue più; i plugin sanno anche della stagione
        if scope["tipo"] == "serie":
            db.conn.execute("UPDATE shows SET monitored = 0 WHERE id = ?", (int(scope["id"]),))
        from castarr.plugins import REG
        for fn in REG.hooks("stagione.eliminata"):   # fn(db, scope): scope {tipo: stagione|serie, id, stagione?}
            fn(db, scope)
    db.commit()
    return report


def migrate_old_rules(db: Database, settings: Settings) -> None:
    """Le regole a un passo della prima versione (after_watch + dopo_visione_*) diventano regole."""
    if db.get_json("regole_migrate"):
        return
    days = settings.dopo_visione_giorni
    for scope, action in (("predefinita_film", settings.dopo_visione_film),
                          ("predefinita_serie", settings.dopo_visione_serie)):
        if action in AZIONI:
            set_rule(db, scope, None, None, {"base": "visione", "passi": [{"giorni": days, "azione": action}]})
    for table, scope in (("shows", "serie"), ("movies", "film")):
        for r in db.conn.execute(f"SELECT id, after_watch FROM {table} WHERE after_watch IS NOT NULL").fetchall():
            passi = [{"giorni": days, "azione": r["after_watch"]}] if r["after_watch"] in AZIONI else []
            set_rule(db, scope, r["id"], None, {"base": "visione", "passi": passi})
    db.set_json("regole_migrate", True)
    db.commit()
