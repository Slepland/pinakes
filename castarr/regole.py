"""Regole del catalogo: cosa succede a ogni file, dall'arrivo in libreria alla visione o alla lettura.

Le regole stanno dentro il catalogo (campo «regole» del catalogo) e una serie o un film le può sostituire con le sue
(scheda del titolo). Una regola:
    {"quando": "visione", "giorni": 365, "azione": "elimina"}
    {"quando": "visione", "giorni": 180, "generi": ["animation", "anime"], "azione": "archivia"}
    {"quando": "arrivo", "giorni": 0, "oltre_risoluzione": 1440, "azione": "rimasterizza", "lingue": "solo_mia"}
    {"quando": "visione", "giorni": 7, "voto_min": 8, "azione": "archivia", "archivio": "nas"}
- quando: «arrivo» (in libreria), «visione» (film o episodio visto), «lettura» (albo o libro letto),
  «serie_letta» (fumetti: letti tutti gli albi della serie, dall'ultimo);
- giorni: quanti giorni dopo (0 = subito);
- condizioni, tutte facoltative e insieme: generi (del titolo, uno basta), oltre_risoluzione (altezza del video in
  pixel, es. 1440 = oltre il 2K), voto_min (il tuo voto, 1-10: 4 stelle = 8), in_scaffale, non_in_lettura;
- azione: «rimasterizza» (video: in coda di riduzione con ffmpeg, una volta sola; lingue e risoluzione facoltative,
  se no quelle del catalogo), «archivia» (nell'archivio scelto, o nel primo del catalogo), «elimina».

Come si sceglie: la rimasterizzazione e la destinazione (archivia o elimina) vanno ognuna per conto suo. Per ognuna
valgono le regole le cui condizioni sono vere per il file, e fra queste solo le più specifiche (con più condizioni):
così «i cartoni si archiviano dopo sei mesi» vince su «le serie si eliminano dopo un anno», e «4 stelle: archivia»
su «altrimenti elimina». Fra quelle rimaste si fa l'ultima il cui tempo è passato (es. archivia dopo un anno, elimina
dopo tre). Le regole di una serie o di un film sostituiscono tutte quelle del catalogo (anche una lista vuota: non
toccarlo mai).
"""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path

QUANDO = {"arrivo": "dall'arrivo in libreria", "visione": "dalla visione", "lettura": "dalla fine della lettura",
          "serie_letta": "da quando hai letto tutta la serie"}
AZIONI = {"rimasterizza": "rimasterizza", "archivia": "archivia", "elimina": "elimina"}
CONDIZIONI = ("generi", "oltre_risoluzione", "voto_min", "in_scaffale", "non_in_lettura")
VIDEO = ("serie", "film")
PER_TIPO = {      # quello che ha senso per ogni tipo di catalogo: quando, azioni, condizioni
    "serie": (("arrivo", "visione"), ("rimasterizza", "archivia", "elimina"), ("generi", "oltre_risoluzione", "voto_min", "in_scaffale")),
    "film": (("arrivo", "visione"), ("rimasterizza", "archivia", "elimina"), ("generi", "oltre_risoluzione", "voto_min", "in_scaffale")),
    "fumetti": (("arrivo", "lettura", "serie_letta"), ("archivia", "elimina"), ("in_scaffale", "non_in_lettura")),
    "libri": (("arrivo", "lettura"), ("archivia", "elimina"), ("in_scaffale", "non_in_lettura")),
}
GENERI = {"action": "azione", "adventure": "avventura", "animation": "animazione", "anime": "anime", "children": "bambini",
          "comedy": "commedia", "crime": "crime", "documentary": "documentari", "drama": "drammatico", "family": "famiglia",
          "fantasy": "fantasy", "history": "storico", "horror": "horror", "music": "musica", "mystery": "mistero",
          "reality": "reality", "romance": "romantico", "science-fiction": "fantascienza", "thriller": "thriller",
          "war": "guerra", "western": "western"}
DONE_KEY = "rimasterizzati"          # ["episodes:12", "movies:5", ...]: già messi in coda una volta
OPZIONI_KEY = "rimasterizza_opzioni"  # {percorso: {lingue, risoluzione}}: quelle della regola, per shrink.py
ALTEZZE_KEY = "altezze_video"        # {percorso: ["dimensione:mtime", altezza]}


class RegolaError(ValueError):
    pass


# ------------------------------------------------------------------ validazione

def clean(rules, tipo: str, archives: list[dict] | None = None, catalogo: str | None = None) -> list[dict]:
    """Le regole di un catalogo (o di un titolo di quel tipo), valide e senza campi vuoti."""
    from castarr.qualita import LINGUE_TIENI
    if tipo not in PER_TIPO:
        raise RegolaError(f"tipo di catalogo sconosciuto: {tipo}")
    whens, actions, conds = PER_TIPO[tipo]
    names = {a["nome"]: a for a in archives or ()}
    out = []
    for r in rules or ():
        if not isinstance(r, dict):
            raise RegolaError(f"regola non valida: {r!r}")
        quando, azione = r.get("quando") or "visione", r.get("azione")
        if quando not in whens:
            raise RegolaError(f"«{QUANDO.get(quando, quando)}» non vale per un catalogo di {tipo}")
        if azione not in actions:
            raise RegolaError(f"azione «{azione}» non vale per un catalogo di {tipo}")
        try:
            giorni = int(r.get("giorni") or 0)
        except (TypeError, ValueError) as e:
            raise RegolaError("giorni: serve un numero") from e
        if giorni < 0:
            raise RegolaError("i giorni non possono essere negativi")
        x: dict = {"quando": quando, "giorni": giorni, "azione": azione}
        for k in conds:
            v = r.get(k)
            if v in (None, "", [], False):
                continue
            if k == "generi":
                v = [str(g).strip().lower() for g in (v if isinstance(v, list) else str(v).split(",")) if str(g).strip()]
                if not v:
                    continue
            elif k in ("oltre_risoluzione", "voto_min"):
                v = int(v)
                if k == "voto_min" and not 1 <= v <= 10:
                    raise RegolaError("voto: da 1 a 10 (4 stelle = 8)")
            elif k == "in_scaffale":
                v = str(v).strip()
            elif k == "non_in_lettura":
                v = True
            x[k] = v
        if azione == "archivia" and r.get("archivio"):
            a = names.get(r["archivio"])
            if archives is not None and a is None:
                raise RegolaError(f"l'archivio «{r['archivio']}» non esiste")
            if a is not None and catalogo and a.get("cataloghi") and catalogo not in a["cataloghi"]:
                raise RegolaError(f"l'archivio «{a['nome']}» non è un archivio di «{catalogo}»")
            x["archivio"] = r["archivio"]
        if azione == "rimasterizza":
            if r.get("lingue"):
                if r["lingue"] not in LINGUE_TIENI:
                    raise RegolaError(f"lingue: {r['lingue']} non valido")
                x["lingue"] = r["lingue"]
            if r.get("risoluzione"):
                x["risoluzione"] = int(r["risoluzione"])
        out.append(x)
    return out


def specificity(r: dict) -> int:
    return sum(1 for k in CONDIZIONI if r.get(k) not in (None, "", [], False))


def describe_one(r: dict) -> str:
    when = "subito " + {"arrivo": "all'arrivo", "visione": "dopo la visione", "lettura": "dopo la lettura",
                        "serie_letta": "dopo aver letto tutta la serie"}[r["quando"]] if not r["giorni"] \
        else f"{_human(r['giorni'])} {QUANDO[r['quando']]}"
    bits = []
    if r.get("generi"):
        bits.append("genere " + " o ".join(GENERI.get(g, g) for g in r["generi"]))
    if r.get("oltre_risoluzione"):
        bits.append(f"oltre {_res(r['oltre_risoluzione'])}")
    if r.get("voto_min"):
        bits.append(f"voto almeno {r['voto_min'] / 2:g} stelle".replace(".", ","))
    if r.get("in_scaffale"):
        bits.append(f"sullo scaffale «{r['in_scaffale']}»")
    if r.get("non_in_lettura"):
        bits.append("se non è in lettura")
    act = r["azione"]
    if act == "archivia" and r.get("archivio"):
        act += f" in «{r['archivio']}»"
    if act == "rimasterizza" and (r.get("lingue") or r.get("risoluzione")):
        from castarr.qualita import LINGUE_TIENI
        extra = [f"a {_res(r['risoluzione'])}" if r.get("risoluzione") else None,
                 LINGUE_TIENI.get(r.get("lingue")) if r.get("lingue") else None]
        act += " (" + ", ".join(x for x in extra if x) + ")"
    return f"{when}{' (' + ', '.join(bits) + ')' if bits else ''}: {act}"


def describe(rules) -> str:
    return "; ".join(describe_one(r) for r in rules) if rules else "nessuna regola: non si tocca niente"


def _res(h: int) -> str:
    return {2160: "4K", 1440: "2K", 1080: "1080p", 720: "720p"}.get(int(h), f"{h}p")


def _human(days: int) -> str:
    if days % 365 == 0:
        n = days // 365
        return f"{n} anno" if n == 1 else f"{n} anni"
    if days % 30 == 0:
        n = days // 30
        return f"{n} mese" if n == 1 else f"{n} mesi"
    return f"{days} giorno" if days == 1 else f"{days} giorni"


# ------------------------------------------------------------------ regole di un titolo (sostituiscono il catalogo)

def title_rules(db, kind: str, ref: int) -> list[dict] | None:
    """Le regole proprie di una serie o di un film (None = valgono quelle del catalogo)."""
    r = db.conn.execute("SELECT regola FROM lifecycle_rules WHERE scope = ? AND ref_id = ? AND season = -1",
                        (kind, int(ref))).fetchone()
    if not r:
        return None
    data = json.loads(r[0])
    if "regole" in data:
        return data["regole"]
    # il formato di prima: {base, passi: [{giorni, azione}]}
    return [{"quando": data.get("base") or "visione", "giorni": int(s.get("giorni") or 0), "azione": s["azione"]}
            for s in data.get("passi") or () if s.get("azione") in AZIONI]


def set_title_rules(db, kind: str, ref: int, rules: list[dict] | None, archives=None, catalogo=None) -> None:
    db.conn.execute("DELETE FROM lifecycle_rules WHERE scope = ? AND ref_id = ? AND season = -1", (kind, int(ref)))
    if rules is not None:
        db.conn.execute("INSERT INTO lifecycle_rules(scope, ref_id, season, regola) VALUES(?, ?, -1, ?)",
                        (kind, int(ref), json.dumps({"regole": clean(rules, kind, archives, catalogo)})))
    db.commit()


# ------------------------------------------------------------------ i file

def _days(iso, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=UTC)
    return (now - d).total_seconds() / 86400


def _genres(raw) -> list[str]:
    try:
        return [str(g).lower() for g in json.loads(raw or "[]")]
    except (TypeError, ValueError):
        return []


def items(db, settings, ratings: dict | None = None, scope: dict | None = None) -> list[dict]:
    """Ogni file con quello che serve alle regole: catalogo, tempi, generi, voto, scaffali, stato di lettura."""
    from castarr import categories, post_watch, scaffali
    ratings = ratings or {}
    tags = {t: scaffali.di(db, t) for t in ("serie", "film", "lettura", "serie_letture")}
    cats = {c["nome"]: c for c in settings.categorie}
    info: dict = {}
    out = []
    for f in post_watch._files(db, scope):
        key = (f["kind"], f["ref"])
        if key not in info:
            row = db.movie(f["ref"]) if f["kind"] == "film" else db.show(f["ref"])
            cat, _ = categories.of(settings, f["kind"], row) if row is not None else (None, None)
            info[key] = {"catalogo": cat["nome"] if cat else None, "generi": _genres(row["genres"] if row is not None else None)}
        out.append({**f, **info[key], "voto": ratings.get(key), "scaffali": tags[f["kind"]].get(str(f["ref"]), []),
                    "quando": {"arrivo": f["arrivo"], "visione": f["visto"]}})
    if scope:
        return out
    finished = {r[0]: r[1] for r in db.conn.execute(
        "SELECT lettura, MAX(quando) FROM letture_eventi WHERE tipo = 'finito' GROUP BY lettura")}
    from castarr import letture_diario
    rows = db.conn.execute("SELECT id, categoria, path, serie, titolo, letto, pagina_letta, aggiunto, tipo FROM letture").fetchall()
    series: dict = {}
    for r in rows:
        if r["serie"]:
            series.setdefault((r["categoria"], r["serie"]), []).append(r)
    done_series = {}
    for k, albi in series.items():
        if all(a["letto"] for a in albi):
            dates = [finished.get(a["id"]) for a in albi]
            done_series[k] = max((d for d in dates if d), default=None)
    for r in rows:
        if r["categoria"] not in cats:
            continue
        read_at = finished.get(r["id"]) if r["letto"] else None
        out.append({"tabella": "letture", "id": r["id"], "kind": "lettura", "ref": r["id"], "file": r["path"],
                    "titolo": r["titolo"] or Path(r["path"]).stem, "catalogo": r["categoria"],
                    "in_lettura": letture_diario.started(r), "generi": [], "voto": None,
                    "scaffali": [*tags["lettura"].get(str(r["id"]), []),
                                 *tags["serie_letture"].get(f"{r['categoria']}/{r['serie']}", [])],
                    "quando": {"arrivo": r["aggiunto"], "lettura": read_at,
                               "serie_letta": done_series.get((r["categoria"], r["serie"])) if r["serie"] else read_at}})
    return out


def _height(db, path: str, cache: dict) -> int | None:
    """L'altezza del video (es. 2160), con una cache per dimensione e data del file."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return None
    k = f"{st.st_size}:{int(st.st_mtime)}"
    hit = cache.get(path)
    if hit and hit[0] == k:
        return hit[1]
    try:
        from castarr.probe import probe
        v = probe(p).of_kind("video")
        h = max((s.height for s in v), default=0) or None
    except Exception:  # noqa: BLE001 - ffprobe che manca o file illeggibile: la condizione non vale
        h = None
    cache[path] = [k, h]
    return h


def _matches(r: dict, it: dict, db, heights: dict) -> bool:
    if r.get("generi") and not set(r["generi"]) & set(it.get("generi") or ()):
        return False
    if r.get("voto_min") and (it.get("voto") or 0) < r["voto_min"]:
        return False
    if r.get("in_scaffale") and r["in_scaffale"].lower() not in {s.lower() for s in it.get("scaffali") or ()}:
        return False
    if r.get("non_in_lettura") and it.get("in_lettura"):
        return False
    if r.get("oltre_risoluzione"):
        h = _height(db, it["file"], heights)
        if not h or h <= r["oltre_risoluzione"]:
            return False
    return True


def _pick(rules: list[dict], it: dict, now: datetime, db, heights: dict) -> dict | None:
    """Fra le regole che valgono per il file (condizioni vere), le più specifiche; fra queste l'ultima il cui
    tempo è passato."""
    ok = [(i, r) for i, r in enumerate(rules) if _matches(r, it, db, heights)]
    if not ok:
        return None
    top = max(specificity(r) for _, r in ok)
    passed = []
    for i, r in ok:
        if specificity(r) != top:
            continue
        d = _days(it["quando"].get(r["quando"]), now)
        if d is not None and d >= r["giorni"]:
            passed.append((r["giorni"], -i, r))
    return max(passed, key=lambda x: (x[0], x[1]))[2] if passed else None


def rules_for(db, settings, it: dict, own_cache: dict) -> tuple[list[dict], str]:
    """Le regole che valgono per il file e da dove vengono: il titolo, se ne ha, se no il catalogo."""
    if it["kind"] in VIDEO:
        key = (it["kind"], it["ref"])
        if key not in own_cache:
            own_cache[key] = title_rules(db, it["kind"], it["ref"])
        if own_cache[key] is not None:
            return own_cache[key], "del titolo"
    cat = next((c for c in settings.categorie if c["nome"] == it.get("catalogo")), None)
    if cat is None:
        return [], "nessuna"
    return list(cat.get("regole") or ()), f"del catalogo «{cat['nome']}»"


def due(db, settings, now: datetime | None = None, ratings: dict | None = None, scope: dict | None = None) -> list[dict]:
    """Cosa va fatto adesso: [{...file, azione, regola, origine, archivio?, opzioni?}]."""
    from castarr import archivi
    now = now or datetime.now(UTC)
    done = set(db.get_json(DONE_KEY) or [])
    heights = db.get_json(ALTEZZE_KEY) or {}
    before = len(heights)
    own: dict = {}
    out = []
    for it in items(db, settings, ratings, scope):
        rules, origin = rules_for(db, settings, it, own)
        if not rules:
            continue
        if it["kind"] in VIDEO and f"{it['tabella']}:{it['id']}" not in done:
            r = _pick([x for x in rules if x["azione"] == "rimasterizza"], it, now, db, heights)
            if r is not None:
                out.append({**it, "azione": "rimasterizza", "regola": describe_one(r), "origine": origin,
                            "opzioni": {k: r[k] for k in ("lingue", "risoluzione") if r.get(k)}})
        r = _pick([x for x in rules if x["azione"] in ("archivia", "elimina")], it, now, db, heights)
        if r is None:
            continue
        x = {**it, "azione": r["azione"], "regola": describe_one(r), "origine": origin}
        if r["azione"] == "archivia":
            if archivi.in_archive(settings, it["file"]):
                continue                                      # già in archivio: niente ping-pong
            name = r.get("archivio") or first_archive(settings, it.get("catalogo"))
            if not name or archivi.target(settings, it["file"], name) is None:
                continue
            x["archivio"] = name
        out.append(x)
    if len(heights) != before:
        db.set_json(ALTEZZE_KEY, heights)
        db.commit()
    return out


def first_archive(settings, catalogo: str | None) -> str | None:
    from castarr.cartelle import serves
    return next((a["nome"] for a in settings.archivi if serves(a, catalogo)), None)


# ------------------------------------------------------------------ fare

def run(db, settings, now: datetime | None = None, ratings: dict | None = None, scope: dict | None = None,
        progress=lambda m: None):
    """Applica le regole: video con post_watch (archivia, elimina, rimasterizza), fumetti e libri qui."""
    from castarr import archivi, archiviazione, letture_cestino, post_watch
    report = post_watch.Report()
    state: dict = {}
    shelves = set()
    roots = {Path(r) for r in (*settings.radici_serie(), *settings.radici_film())}
    trash = []
    for it in due(db, settings, now, ratings, scope):
        progress(f"{it['titolo']}: {it['azione']}")
        if it["kind"] != "lettura":
            if it["azione"] == "rimasterizza" and it.get("opzioni"):
                opts = db.get_json(OPZIONI_KEY) or {}
                opts[it["file"]] = it["opzioni"]
                db.set_json(OPZIONI_KEY, opts)
            post_watch._apply(db, settings, it, it["azione"], roots, report, state)
            db.commit()
            continue
        if it["azione"] == "elimina":
            trash.append(it["id"])
            continue
        name = it["archivio"]
        if not archivi.ready(settings, archivio=name):    # spento: il file resta dov'è, si riprova al giro dopo
            report.in_attesa += 1
            continue
        target = archivi.target(settings, it["file"], name)
        sub = archiviazione.Report()
        if archiviazione._move_reading(db, settings, it, target, sub):
            report.archiviati += 1
            shelves.add(it["catalogo"])
            post_watch._log(db, it["titolo"], "archivia", it["file"], str(target), "ok")
        report.errori += len(sub.errori)
        db.commit()
    if trash:                       # fumetti e libri da eliminare: nel cestino delle letture (si svuota da solo)
        r = letture_cestino.trash(db, settings, trash)
        report.eliminati += r["nel_cestino"]
        report.errori += len(r["errori"])
    db.commit()
    if shelves:                     # i dati d'identità dei fumetti seguono i file
        from castarr import letture_identita
        for s in shelves:
            with contextlib.suppress(Exception):     # si riscrivono al prossimo giro
                letture_identita.export(db, settings, s)
    return report


# ------------------------------------------------------------------ dalle regole di prima

def migrate(db, settings) -> dict | None:
    """Le regole di prima (dopo la visione per catalogo e predefinite, regole di archivio) diventano regole dei
    cataloghi. Ritorna le impostazioni da salvare (categorie), o None se non c'è niente da portare."""
    if db.get_json("regole_catalogo_migrate"):
        return None
    shelf = db.get_json("regole_scaffali") or {}
    dflt = {r["scope"]: json.loads(r["regola"]) for r in db.conn.execute(
        "SELECT scope, regola FROM lifecycle_rules WHERE scope IN ('predefinita_film', 'predefinita_serie')")}
    cats, changed = [], False
    for c in settings.categorie:
        c = dict(c)
        if "regole" not in c:
            rules = []
            old = shelf.get(c["nome"]) or (dflt.get("predefinita_" + c["tipo"]) if c["tipo"] in VIDEO else None)
            if old and c["tipo"] in VIDEO:
                rules += [{"quando": old.get("base") or "visione", "giorni": int(s.get("giorni") or 0), "azione": s["azione"]}
                          for s in old.get("passi") or () if s.get("azione") in AZIONI]
            for r in getattr(settings, "regole_archivio", ()) or ():
                if r.get("scaffale") and r["scaffale"] != c["nome"]:
                    continue
                quando = "arrivo" if r.get("giorni_arrivo") is not None else \
                    ("visione" if c["tipo"] in VIDEO else "lettura")
                giorni = r.get("giorni_arrivo") if quando == "arrivo" else r.get("giorni_visione")
                x = {"quando": quando, "giorni": int(giorni or 0), "azione": "archivia", "archivio": r["archivio"]}
                if r.get("in_scaffale"):
                    x["in_scaffale"] = r["in_scaffale"]
                rules.append(x)
            if rules:
                c["regole"] = rules
                changed = True
        cats.append({k: v for k, v in c.items() if k != "cartella" or not settings.cartella_principale})
    db.set_json("regole_catalogo_migrate", True)
    db.commit()
    return {"categorie": cats, "regole_archivio": []} if changed else None


# ------------------------------------------------------------------ per il pannello

def summary(db, settings, kind: str, ref: int, cat: dict | None = None) -> dict:
    """Le regole che valgono per una serie o un film, in una riga: {descrizione, origine, proprie}."""
    own = title_rules(db, kind, ref)
    if own is not None:
        return {"descrizione": describe(own), "origine": "del titolo", "proprie": True}
    if cat is None:
        from castarr import categories
        row = db.movie(ref) if kind == "film" else db.show(ref)
        cat = categories.of(settings, kind, row)[0] if row is not None else None
    if cat is None:
        return {"descrizione": describe([]), "origine": "nessuna", "proprie": False}
    return {"descrizione": describe(cat.get("regole") or []), "origine": f"del catalogo «{cat['nome']}»", "proprie": False}


def choices(settings, tipo: str, catalogo: str | None) -> dict:
    """Quello che l'editor delle regole può scegliere per un catalogo di questo tipo."""
    from castarr.cartelle import serves
    from castarr.qualita import LINGUE_TIENI
    whens, actions, conds = PER_TIPO[tipo]
    return {"quando": [[k, QUANDO[k]] for k in whens], "azioni": list(actions), "condizioni": list(conds),
            "generi": [[k, v] for k, v in GENERI.items()], "lingue": [[k, v] for k, v in LINGUE_TIENI.items()],
            "archivi": [a["nome"] for a in settings.archivi if serves(a, catalogo)]}
