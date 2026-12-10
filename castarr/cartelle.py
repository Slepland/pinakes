"""Gestione delle cartelle (issue #43): una cartella principale, alberatura automatica, archivi e regole.

Modello:
- Cartella principale: una sola (es. /library). Dentro, Pinakes crea una sottocartella per catalogo
  (di solito il nome del catalogo: «Film», «Serie TV», «Fumetti»...).
- Alberatura: sotto il catalogo, livelli scelti per catalogo e nell'ordine voluto (es. editore e serie per i
  fumetti, autore per i libri, iniziale o anno per i film). Un livello vuoto per un titolo si salta.
- Archivi: NAS o dischi (anche diversi tra loro) con la stessa alberatura: un file in
  <principale>/Fumetti/Bonelli/Tex si archivia in <archivio>/Fumetti/Bonelli/Tex.
- Regole di archivio (vedi archiviazione.py): catalogo, criteri, archivio di destinazione.

Migrazione dal vecchio modello (cartelle diverse per catalogo): plan() mostra cosa si sposta, migrate() sposta
le cartelle dei cataloghi sotto la principale, aggiorna i percorsi nel database e converte gli archivi.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path

from castarr.config import ConfigError

log = logging.getLogger(__name__)

# livelli possibili per tipo di catalogo: (chiave, etichetta)
LIVELLI = {
    "film": [("lettera", "Iniziale"), ("anno", "Anno"), ("decennio", "Decennio"), ("genere", "Genere")],
    "serie": [("lettera", "Iniziale"), ("anno", "Anno"), ("decennio", "Decennio"), ("genere", "Genere")],
    "fumetti": [("editore", "Editore"), ("serie", "Serie"), ("autore", "Autore"), ("anno", "Anno"), ("lettera", "Iniziale")],
    "libri": [("autore", "Autore"), ("serie", "Serie"), ("editore", "Editore"), ("anno", "Anno"), ("lettera", "Iniziale")],
}
# senza una scelta: come prima (i film e le serie direttamente nel catalogo, i fumetti per editore e serie)
PREDEFINITI = {"film": [], "serie": [], "fumetti": ["editore", "serie"], "libri": ["autore", "serie"]}
# l'ultimo pezzo, fisso: la cartella del titolo (video) o il nome del file (letture)
FINALE = {"film": "Titolo (Anno)/file", "serie": "Titolo (Anno)/Season NN/file",
          "fumetti": "Serie NNN - Titolo", "libri": "Titolo (Anno)"}
FILE_LETTURE = {"fumetti": "{serie}[ {numero}][ - {titolo}]", "libri": "{titolo}[ ({anno})]"}
GENERI = {"action": "Azione", "adventure": "Avventura", "animation": "Animazione", "anime": "Anime", "comedy": "Commedia",
          "crime": "Crimine", "documentary": "Documentario", "drama": "Drammatico", "family": "Famiglia", "fantasy": "Fantasy",
          "history": "Storia", "horror": "Horror", "music": "Musica", "mystery": "Mistero", "romance": "Romantico",
          "science-fiction": "Fantascienza", "thriller": "Thriller", "war": "Guerra", "western": "Western",
          "children": "Bambini", "superhero": "Supereroi", "sport": "Sport", "reality": "Reality"}
# «scaffale» qui è il catalogo (il nome di prima, nei file salvati); «in_scaffale» lo scaffale del titolo (issue #60)
REGOLE_CAMPI = ("scaffale", "stato", "giorni_visione", "giorni_arrivo", "in_scaffale")
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class CartelleError(ConfigError):
    pass


def _clean(s) -> str:
    s = _BAD.sub(" ", str(s if s is not None else "")).strip()
    return re.sub(r"\s+", " ", s).strip(" .")[:120]


def subfolder(c: dict) -> str:
    """La sottocartella di un catalogo dentro la cartella principale."""
    return _clean(c.get("sottocartella") or c.get("nome")) or "Catalogo"


def clean_levels(tipo: str | None, levels) -> list[str] | None:
    """I livelli dell'alberatura di un catalogo (None = non scelti: valgono i predefiniti)."""
    if levels is None:
        return None
    if isinstance(levels, str):
        levels = [x.strip() for x in levels.replace("/", ",").split(",")]
    ok = {k for k, _ in LIVELLI.get(tipo or "", [])}
    out = []
    for x in levels or []:
        x = str(x).strip().lower()
        if x and x in ok and x not in out:
            out.append(x)
    return out


def levels_of(c: dict) -> list[str]:
    lv = c.get("livelli")
    return list(lv) if lv is not None else list(PREDEFINITI.get(c.get("tipo"), []))


def kind_of(path: str) -> str:
    return "rete" if str(path).startswith("/rete/") else "locale"


def clean_archives(archives, main: str | None, cats: list[dict] | None = None) -> list[dict]:
    """Gli archivi: nome, percorso e, se non sono per tutti, i cataloghi che servono («cataloghi»: nomi).
    Un catalogo che non c'è più si toglie dall'elenco; elenco vuoto = tutti i cataloghi."""
    known = {c.get("nome") for c in cats or () if isinstance(c, dict)}
    out, names = [], set()
    for a in archives or ():
        if not isinstance(a, dict):
            raise CartelleError(f"archivio non valido: {a!r}")
        nome = str(a.get("nome") or "").strip()
        perc = str(a.get("percorso") or "").strip().rstrip("/")
        if not nome and not perc:
            continue
        if not nome or not perc:
            raise CartelleError(f"archivio «{nome or perc}»: servono nome e percorso")
        if not perc.startswith("/"):
            raise CartelleError(f"archivio «{nome}»: serve un percorso assoluto")
        if nome.lower() in names:
            raise CartelleError(f"archivio ripetuto: {nome}")
        if main and (perc == main or perc.startswith(main + "/") or main.startswith(perc + "/")):
            raise CartelleError(f"archivio «{nome}»: non può stare dentro la cartella principale (né contenerla)")
        names.add(nome.lower())
        x = {"nome": nome, "percorso": perc}
        chosen = [str(n) for n in a.get("cataloghi") or () if n]
        if cats is not None:
            chosen = [n for n in chosen if n in known]
        if chosen and (cats is None or set(chosen) != known):
            x["cataloghi"] = list(dict.fromkeys(chosen))
        out.append(x)
    return out


def serves(archive: dict, catalogo: str | None) -> bool:
    """L'archivio è per quel catalogo? (senza «cataloghi», per tutti)"""
    return not archive.get("cataloghi") or catalogo in archive["cataloghi"]


def clean_rules(rules, archives: list[dict], cats: list[dict]) -> list[dict]:
    names = {a["nome"] for a in archives}
    shelves = {c.get("nome") for c in cats if isinstance(c, dict)}
    out = []
    for r in rules or ():
        if not isinstance(r, dict):
            raise CartelleError(f"regola non valida: {r!r}")
        if not r.get("archivio"):
            continue
        if r["archivio"] not in names:
            raise CartelleError(f"regola: l'archivio «{r['archivio']}» non esiste")
        arch = next(a for a in archives if a["nome"] == r["archivio"])
        if r.get("scaffale") and not serves(arch, r["scaffale"]):
            raise CartelleError(f"regola: l'archivio «{arch['nome']}» non è per il catalogo «{r['scaffale']}» "
                                f"(è per {', '.join(arch['cataloghi'])})")
        x = {"archivio": r["archivio"]}
        if r.get("scaffale"):
            if r["scaffale"] not in shelves:
                raise CartelleError(f"regola: il catalogo «{r['scaffale']}» non esiste")
            x["scaffale"] = r["scaffale"]
        if r.get("stato"):
            if r["stato"] not in ("visto", "non_visto"):
                raise CartelleError("regola: stato visto | non_visto")
            x["stato"] = r["stato"]
        for k in ("giorni_visione", "giorni_arrivo"):
            if r.get(k) not in (None, ""):
                try:
                    v = int(r[k])
                except (TypeError, ValueError):
                    raise CartelleError(f"regola: {k} deve essere un numero di giorni") from None
                if v < 0:
                    raise CartelleError(f"regola: {k} deve essere >= 0")
                x[k] = v
        shelf = r.get("in_scaffale") or r.get("etichetta")       # «etichetta»: le regole salvate prima del #60
        if shelf:
            x["in_scaffale"] = str(shelf).strip()
        if r.get("nome"):
            x["nome"] = str(r["nome"]).strip()
        if not any(k in x for k in REGOLE_CAMPI):
            raise CartelleError("una regola senza condizioni manderebbe in archivio tutta la libreria: "
                                "scegli almeno un catalogo o un criterio")
        out.append(x)
    return out


# ------------------------------------------------------------------ alberatura

def _first(s: str) -> str:
    s = re.sub(r"^(the|il|lo|la|i|gli|le|l'|un|uno|una)\s+", "", str(s or "").strip(), flags=re.I)
    ch = s[:1].upper()
    return ch if ch.isalpha() else "#" if ch else ""


def _get(row, key):
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return None


def level_value(level: str, row, tipo: str) -> str:
    """Il valore di un livello per un titolo (video) o un file (lettura); "" se manca."""
    title = (_get(row, "title") if tipo in ("film", "serie") else
             (_get(row, "autore") or _get(row, "titolo")) if tipo == "libri" else (_get(row, "serie") or _get(row, "titolo")))
    year = _get(row, "year") if tipo in ("film", "serie") else _get(row, "anno")
    if level == "lettera":
        return _first(title)
    if level == "anno":
        return str(year) if year else ""
    if level == "decennio":
        return f"{int(year) // 10 * 10}s" if year else ""
    if level == "genere":
        from castarr.categories import _genres
        g = _genres(row)
        return GENERI.get(g[0], g[0].replace("-", " ").title()) if g else ""
    return str(_get(row, level) or "")


def level_dirs(c: dict, row) -> list[str]:
    """Le cartelle dei livelli (video) per un titolo: quelle vuote si saltano."""
    out = []
    for lv in levels_of(c):
        v = _clean(level_value(lv, row, c.get("tipo")))
        if v:
            out.append(v)
    return out


def reading_dir(c: dict, vals: dict) -> Path:
    """La cartella di un fumetto o libro nuovo: il catalogo più i livelli (quelli senza valore si saltano)."""
    parts = [_clean(level_value(lv, vals, c.get("tipo"))) for lv in levels_of(c)]
    return Path(c["cartella"]).joinpath(*[p for p in parts if p])


def reading_template(c: dict) -> str:
    """Il modello di letture_ordina per un catalogo di fumetti o libri, dai suoi livelli."""
    return "".join(f"[{{{lv}}}/]" for lv in levels_of(c)) + FILE_LETTURE.get(c.get("tipo"), "{titolo}")


def example(c: dict) -> str:
    """Un esempio di percorso, per il pannello."""
    sample = {"film": {"title": "Il Padrino", "year": 1972, "genres": '["crime"]'},
              "serie": {"title": "Il commissario Montalbano", "year": 1999, "genres": '["crime"]'},
              "fumetti": {"serie": "Tex", "numero": "001", "titolo": "La mano rossa", "editore": "Bonelli", "autore": "Bonelli, Galleppini", "anno": 1948},
              "libri": {"titolo": "Il nome della rosa", "autore": "Umberto Eco", "editore": "Bompiani", "anno": 1980, "serie": None}}
    tipo = c.get("tipo")
    row = sample.get(tipo, {})
    if tipo in ("fumetti", "libri"):
        from castarr import letture_ordina
        r = {k: row.get(k) for k in letture_ordina.TOKENS}
        rel = letture_ordina.render(reading_template(c), r) or ""
        return f"{subfolder(c)}/{rel}.{'cbz' if tipo == 'fumetti' else 'epub'}"
    parts = [subfolder(c), *level_dirs(c, row), f"{row['title']} ({row['year']})"]
    if tipo == "serie":
        parts.append("Season 01")
    return "/".join(parts) + "/…"


def ensure_tree(settings) -> list[str]:
    """Crea le cartelle dei cataloghi nella cartella principale (se raggiungibile). Ritorna quelle create."""
    main = settings.cartella_principale
    if not main or not Path(main).is_dir():
        return []
    made = []
    for c in settings.categorie:
        p = Path(c["cartella"])
        if not p.exists():
            try:
                p.mkdir(parents=True, exist_ok=True)
                made.append(str(p))
            except OSError:
                pass
    return made


# ------------------------------------------------------------------ archivi

def _network_mount(path) -> str | None:
    """Per un percorso dentro una cartella di rete di Pinakes (/rete/<nome>/...), il punto di montaggio."""
    from castarr.mounter import BASE
    parts = _p(path).split("/")
    base = _p(BASE).split("/")
    if len(parts) > len(base) and parts[:len(base)] == base:
        return "/".join(parts[:len(base) + 1])
    return None


def archive_ready(path: str) -> bool:
    """L'archivio è acceso, cioè si può scrivere senza rischio di finire sul disco locale?
    - dentro una cartella di rete di Pinakes (/rete/<nome>): solo se quella cartella è montata davvero;
      smontata, /rete/<nome> è una cartella locale e lì non si scrive mai;
    - altrove (dischi passati al container): cartella esistente, scrivibile e non vuota. Un disco che manca
      lascia vuota la cartella dove si monta, e Pinakes non scrive mai in un archivio vuoto: così quella
      cartella resta vuota e spenta. Un disco nuovo e vuoto si accende con «È il disco giusto» (SEGNO)."""
    root = Path(path)
    try:
        if not (root.is_dir() and os.access(root, os.W_OK)):
            return False
        mount = _network_mount(path)
        if mount is not None:
            return os.path.ismount(mount)
        return any(root.iterdir())
    except OSError:
        return False


SEGNO = ".pinakes-archivio"


def mark_archive(path: str) -> None:
    """«È il disco giusto»: segna un archivio vuoto (un disco nuovo) perché conti come acceso."""
    root = Path(path)
    if not (root.is_dir() and os.access(root, os.W_OK)):
        raise CartelleError(f"{path}: la cartella non c'è o non è scrivibile")
    mount = _network_mount(path)
    if mount is not None and not os.path.ismount(mount):
        raise CartelleError(f"{mount} non è montata: accendi il NAS (Cartelle di rete) e riprova")
    (root / SEGNO).write_text("Archivio di Pinakes: questo file dice che il disco è collegato. Non toglierlo.\n",
                              encoding="utf-8")


def archives_state(settings) -> list[dict]:
    """Ogni archivio, acceso o spento, con le cartelle dei suoi cataloghi (e se ci sono già)."""
    out = []
    for a in settings.archivi:
        on = archive_ready(a["percorso"])
        folders = []
        for c in settings.categorie:
            for f in settings.shelf_archives(c):
                if _p(f).startswith(_p(a["percorso"]) + "/"):
                    folders.append({"catalogo": c["nome"], "percorso": f, "esiste": on and Path(f).is_dir()})
        empty = False
        if not on and _network_mount(a["percorso"]) is None:
            try:
                root = Path(a["percorso"])
                empty = root.is_dir() and os.access(root, os.W_OK) and not any(root.iterdir())
            except OSError:
                pass
        out.append({**a, "tipo": kind_of(a["percorso"]), "acceso": on, "cartelle": folders, "vuoto": empty})
    return out


def ensure_archive_dirs(settings) -> list[str]:
    """In ogni archivio acceso, la cartella di ogni suo catalogo (stesso nome che nella principale)."""
    made = []
    for a in archives_state(settings):
        if not a["acceso"]:
            continue
        for f in a["cartelle"]:
            if not f["esiste"]:
                try:
                    Path(f["percorso"]).mkdir(parents=True, exist_ok=True)
                    made.append(f["percorso"])
                except OSError as e:
                    log.warning("archivio %s: non creo %s: %s", a["nome"], f["percorso"], e)
    return made


# ------------------------------------------------------------------ migrazione

def _p(x) -> str:
    return str(x).replace("\\", "/").rstrip("/") or "/"


def _under(path, folder) -> bool:
    p, f = _p(path), _p(folder)
    return p == f or p.startswith(f + "/")


def _dev(path: str) -> int | None:
    p = Path(path)
    while True:
        try:
            return p.stat().st_dev
        except OSError:
            if p.parent == p:
                return None
            p = p.parent


def proposed_root(settings) -> str | None:
    """La cartella principale proposta: quella che contiene più cartelle di cataloghi (non un archivio)."""
    if settings.cartella_principale:
        return settings.cartella_principale
    from collections import Counter
    from castarr import archivi
    folders = [_p(c["cartella"]) for c in settings.categorie if c.get("cartella")]
    folders += [_p(f) for f in (settings.cartella_serie, settings.cartella_film) if f]
    parents = Counter(_p(Path(f).parent) for f in folders if not archivi.is_archive_path(settings, f))
    if not parents:
        return None
    best = parents.most_common(1)[0][0]           # a parità, quella del primo catalogo
    return best if best != "/" else None


def _archives_from_old(settings, root: str, subs: dict) -> tuple[list[dict], list[dict]]:
    """Gli archivi del vecchio modello -> archivi nuovi, più le cartelle d'archivio da spostare nella nuova alberatura."""
    olds = []                       # (catalogo, cartella d'archivio del catalogo)
    for c in settings.categorie:
        arch = c.get("archivio")
        if arch:
            olds.append((c, _p(arch)))
    bases = []
    for _, a in olds:
        if not any(_under(a, b) for b in bases):
            bases.append(_p(Path(a).parent))
    archives = []
    for i, b in enumerate(dict.fromkeys(bases)):
        archives.append({"nome": "Archivio" if i == 0 else f"Archivio {i + 1}", "percorso": b})
    moves = []
    for c, a in olds:
        base = next((x for x in archives if _under(a, x["percorso"])), None)
        if base is None:
            continue
        dest = _p(Path(base["percorso"]) / subs.get(c["nome"], subfolder(c)))
        if dest == a or (archive_ready(base["percorso"]) and not Path(a).exists()):
            continue                            # già a posto, o non c'è niente da spostare
        if dest != a:
            moves.append({"scaffale": c["nome"], "da": a, "a": dest, "archivio": base["nome"]})
    return archives, moves


def plan(settings, root: str | None = None) -> dict:
    """Cosa cambia passando alla cartella principale unica: cartelle da spostare, archivi, avvisi."""
    root = _p(root or proposed_root(settings) or "")
    if not root or root == "/" or not root.startswith("/"):
        raise CartelleError("scegli la cartella principale (es. /library)")
    shelves, moves = [], []
    root_dev = _dev(root)
    for c in settings.categorie:
        cur = _p(c["cartella"])
        # chi sta già direttamente nella principale tiene il nome della sua cartella: non si sposta niente
        sotto = Path(cur).name if _p(Path(cur).parent) == root else subfolder(c)
        dest = _p(Path(root) / sotto)
        shelves.append({"nome": c["nome"], "tipo": c["tipo"], "da": cur, "a": dest, "sottocartella": sotto})
        for src in (cur, *(c.get("altre_cartelle") or ())):
            src = _p(src)
            if src == dest or _under(dest, src):
                continue
            exists = Path(src).is_dir()
            try:
                n = sum(1 for _ in Path(src).iterdir()) if exists else 0
            except OSError:
                n, exists = 0, False
            same = exists and _dev(src) == root_dev
            moves.append({"scaffale": c["nome"], "da": src, "a": dest, "voci": n, "raggiungibile": exists,
                          "stesso_disco": same, "consigliato": same or src == cur, "principale": src == cur})
    for tipo, f in (("serie", settings.cartella_serie), ("film", settings.cartella_film)):
        if f and not any(c["tipo"] == tipo for c in settings.categorie):
            nome = "Serie TV" if tipo == "serie" else "Film"
            dest = _p(Path(root) / (Path(f).name if _p(Path(f).parent) == root else nome))
            shelves.append({"nome": nome, "tipo": tipo, "da": _p(f), "a": dest, "sottocartella": Path(dest).name, "nuovo": True})
            if _p(f) != dest:
                moves.append({"scaffale": nome, "da": _p(f), "a": dest, "voci": 0, "raggiungibile": Path(f).is_dir(),
                              "stesso_disco": _dev(f) == root_dev, "consigliato": True, "principale": True})
    archives, arch_moves = _archives_from_old(settings, root, {s["nome"]: s["sottocartella"] for s in shelves})
    if settings.archivi:
        archives, arch_moves = [dict(a) for a in settings.archivi], []
    clean_archives(archives, root)              # un archivio dentro la principale (o viceversa): errore subito
    for m in arch_moves:
        m["raggiungibile"] = Path(m["da"]).is_dir()
    warnings = []
    if any(m["raggiungibile"] and not m["stesso_disco"] for m in moves):
        warnings.append("Alcune cartelle stanno su un altro disco: spostarle vuol dire copiare tutto (lento). "
                        "Se non le spunti restano dove sono e Pinakes continua a leggerle.")
    if any(not m["raggiungibile"] for m in moves + arch_moves):
        warnings.append("Alcune cartelle non si raggiungono adesso (NAS spento?): restano dove sono e si leggono quando tornano.")
    warnings.append("Se un altro programma (Kodi, Plex...) legge queste cartelle, aggiornale anche lì.")
    return {"radice": root, "scaffali": shelves, "sposta": moves, "archivi": archives, "sposta_archivio": arch_moves,
            "avvisi": warnings}


# colonne con percorsi da aggiornare quando una cartella si sposta
PATH_COLUMNS = (("shows", "path"), ("movies", "path"), ("movies", "file_path"), ("episodes", "file_path"),
                ("letture", "path"))


def repath(db, old: str, new: str) -> int:
    """Aggiorna nel database tutti i percorsi sotto «old» con «new». Ritorna quante righe."""
    old, new = _p(old), _p(new)
    n = 0
    cols = {r[1] for r in db.conn.execute("PRAGMA table_info(shows)")}
    for table, col in PATH_COLUMNS:
        if table == "shows" and col not in cols:
            continue
        try:
            cur = db.conn.execute(
                f"UPDATE {table} SET {col} = ? || substr({col}, ?) WHERE {col} = ? OR substr({col}, 1, ?) = ?",
                (new, len(old) + 1, old, len(old) + 1, old + "/"))
            n += cur.rowcount
        except Exception:  # noqa: BLE001 - tabella assente in database vecchi
            continue
    return n


def _merge(src: Path, dst: Path, db, errors: list, progress) -> int:
    """Sposta il contenuto di src dentro dst (unendo le cartelle con lo stesso nome). Ritorna gli elementi spostati."""
    moved = 0
    dst.mkdir(parents=True, exist_ok=True)
    try:
        children = sorted(src.iterdir())
    except OSError as e:
        errors.append(f"{src}: {e}")
        return 0
    for child in children:
        target = dst / child.name
        if target.exists():
            if child.is_dir() and target.is_dir():
                moved += _merge(child, target, db, errors, progress)
                continue
            errors.append(f"{child}: esiste già {target}, lasciato dov'era")
            continue
        progress(f"{child.name}")
        try:
            shutil.move(str(child), str(target))
        except OSError as e:
            errors.append(f"{child}: {e}")
            continue
        repath(db, str(child), str(target))
        db.commit()
        moved += 1
    try:
        if not any(src.iterdir()):
            src.rmdir()
    except OSError:
        pass
    return moved


def migrate(db, settings, root: str, chosen: list[str] | None = None, progress=lambda m: None) -> dict:
    """Passa al modello nuovo: sposta le cartelle scelte (tutte quelle consigliate se chosen è None), aggiorna il
    database e ritorna le impostazioni nuove da salvare ({cartella_principale, categorie, archivi, ...})."""
    p = plan(settings, root)
    root = p["radice"]
    Path(root).mkdir(parents=True, exist_ok=True)
    pick = set(_p(x) for x in chosen) if chosen is not None else {m["da"] for m in p["sposta"] if m["consigliato"]}
    errors, moved, kept = [], 0, {}
    for m in p["sposta"]:
        if m["da"] in pick and m["raggiungibile"]:
            progress(f"{m['scaffale']}: {m['da']} → {m['a']}")
            moved += _merge(Path(m["da"]), Path(m["a"]), db, errors, progress)
            if Path(m["da"]).exists():          # qualcosa è rimasto (conflitti): si continua a leggerla
                kept.setdefault(m["scaffale"], []).append(m["da"])
        else:
            kept.setdefault(m["scaffale"], []).append(m["da"])
    for m in p["sposta_archivio"]:
        if m["raggiungibile"]:
            progress(f"archivio {m['scaffale']}: {m['da']} → {m['a']}")
            moved += _merge(Path(m["da"]), Path(m["a"]), db, errors, progress)
            if Path(m["da"]).exists():
                kept.setdefault(m["scaffale"], []).append(m["da"])
        else:
            kept.setdefault(m["scaffale"], []).append(m["da"])   # archivio spento: si legge dove sta
    by_name = {s["nome"]: s for s in p["scaffali"]}
    cats = []
    for c in settings.categorie:
        s = by_name[c["nome"]]
        new = {k: v for k, v in c.items() if k not in ("archivio", "cartella", "altre_cartelle")}
        new["sottocartella"] = s["sottocartella"]
        new["cartella"] = s["a"]
        altre = [x for x in kept.get(c["nome"], []) if _p(x) != s["a"]]
        new["altre_cartelle"] = list(dict.fromkeys(altre))
        cats.append(new)
    for s in p["scaffali"]:
        if s.get("nuovo"):
            cats.append({"nome": s["nome"], "tipo": s["tipo"], "cartella": s["a"], "sottocartella": s["sottocartella"],
                         "predefinita": True, "altre_cartelle": kept.get(s["nome"], [])})
    db.commit()
    return {"impostazioni": {"cartella_principale": root, "categorie": cats, "archivi": p["archivi"],
                             "cartella_serie": None, "cartella_film": None},
            "spostati": moved, "errori": errors}


SCAFFALI_BASE = {"film": {"nome": "Film", "tipo": "film", "predefinita": True},
                 "serie": {"nome": "Serie TV", "tipo": "serie", "predefinita": True},
                 "fumetti": {"nome": "Fumetti", "tipo": "fumetti"}, "libri": {"nome": "Libri", "tipo": "libri"}}


# nomi con cui una cartella di catalogo può già esistere (issue #50: «Serie Tv» c'è → non si crea «Serie TV»)
NOMI_NOTI = {"serie": ("serie tv", "serie", "series", "tv shows", "tv", "telefilm"), "film": ("film", "movies", "films"),
             "fumetti": ("fumetti", "comics", "comic", "manga"), "libri": ("libri", "books", "ebook", "ebooks")}


def existing_subfolder(root: str, tipo: str, nome: str) -> str:
    """La cartella già presente nella principale per un catalogo di base (maiuscole comprese), o il nome del catalogo."""
    try:
        names = [e.name for e in os.scandir(root) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return nome
    low = {n.lower(): n for n in sorted(names)}
    for cand in (nome.lower(), *NOMI_NOTI.get(tipo, ())):
        if cand in low:
            return low[cand]
    return nome


def start(settings, root: str | None, tipi) -> dict:
    """I cataloghi di base nella cartella principale (le cartelle le crea Pinakes, o usa quelle che ci sono già).
    Senza cartella principale si usa /library (issue #50); si aggiungono solo i tipi che non hanno ancora un catalogo."""
    from castarr.config import CARTELLA_PRINCIPALE
    root = _p(root or settings.cartella_principale or CARTELLA_PRINCIPALE)
    if not root.startswith("/") or root == "/":
        raise CartelleError("scegli la cartella principale (es. /library)")
    if settings.cartella_principale and _p(settings.cartella_principale) != root:
        raise CartelleError("c'è già una cartella principale: per cambiarla usa «Cambia»")
    if not settings.cartella_principale and (settings.categorie or settings.cartella_serie or settings.cartella_film):
        raise CartelleError("ci sono già dei cataloghi: usa «Passa alla cartella principale»")
    have = {c["tipo"] for c in settings.categorie}
    taken = {_p(c["cartella"]).lower() for c in settings.categorie}
    new = []
    for t in ("serie", "film", "fumetti", "libri"):
        if t not in (tipi or SCAFFALI_BASE) or t in have:
            continue
        base = SCAFFALI_BASE[t]
        sub = existing_subfolder(root, t, base["nome"])
        if _p(Path(root) / sub).lower() in taken:
            sub = base["nome"]
        new.append({**base, "sottocartella": sub})
    if not new:
        raise CartelleError("scegli almeno un catalogo (quelli che ci sono già restano)")
    old = [{k: v for k, v in c.items() if k != "cartella"} for c in settings.categorie]
    out = {"cartella_principale": root, "categorie": old + new}
    return out


def rename(db, settings, nome: str, new_sub: str) -> dict:
    """Cambia la sottocartella di un catalogo: la cartella si sposta (anche negli archivi accesi)."""
    if not settings.cartella_principale:
        raise CartelleError("serve la cartella principale")
    cat = next((c for c in settings.categorie if c["nome"] == nome), None)
    if cat is None:
        raise CartelleError("catalogo sconosciuto")
    new_sub = _clean(new_sub)
    if not new_sub:
        raise CartelleError("nome della cartella non valido")
    old = Path(cat["cartella"])
    new = Path(settings.cartella_principale) / new_sub
    if any(_p(c["cartella"]) == _p(new) for c in settings.categorie if c is not cat):
        raise CartelleError(f"«{new_sub}» è già la cartella di un altro catalogo")
    errors, moved = [], 0
    if _p(old) != _p(new):
        if old.exists():
            moved += _merge(old, new, db, errors, lambda m: None)
        for a in settings.archivi:
            ao, an = Path(a["percorso"]) / old.name, Path(a["percorso"]) / new_sub
            if ao.exists() and archive_ready(a["percorso"]):
                moved += _merge(ao, an, db, errors, lambda m: None)
    cats = [{**{k: v for k, v in c.items() if k != "livelli_scelti"}, **({"sottocartella": new_sub} if c is cat else {})}
            for c in settings.categorie]
    db.commit()
    return {"impostazioni": {"categorie": cats}, "spostati": moved, "errori": errors}


# ------------------------------------------------------------------ riordino dei video secondo l'alberatura

def video_plan(db, settings, categoria: str) -> dict:
    """Le cartelle dei titoli (film o serie) del catalogo che non stanno dove dice l'alberatura."""
    from castarr import archivi, categories
    from castarr.importer import safe
    cat = next((c for c in settings.categorie if c["nome"] == categoria), None)
    if cat is None or cat["tipo"] not in ("film", "serie"):
        raise CartelleError("catalogo di film o serie sconosciuto")
    table = "movies" if cat["tipo"] == "film" else "shows"
    moves, stay, ok, taken = [], [], 0, set()
    cols = {r[1] for r in db.conn.execute(f"PRAGMA table_info({table})")}
    if "path" not in cols:
        return {"sposta": [], "restano": [], "gia_a_posto": 0}
    for r in db.conn.execute(f"SELECT * FROM {table} WHERE path IS NOT NULL ORDER BY title"):
        c, _ = categories.of(settings, cat["tipo"], r)
        if not c or c["nome"] != categoria:
            continue
        src = Path(r["path"])
        if archivi.in_archive(settings, str(src)):
            continue
        if not _under(str(src), c["cartella"]):
            stay.append({"id": r["id"], "file": src.name, "perche": "sta fuori dalla cartella del catalogo"})
            continue
        year = f" ({r['year']})" if r["year"] else ""
        dest = Path(c["cartella"]).joinpath(*level_dirs(c, r)) / (src.name or safe(f"{r['title']}{year}"))
        if _p(dest) == _p(src):
            ok += 1
            continue
        if str(dest).lower() in taken or dest.exists():
            stay.append({"id": r["id"], "file": src.name, "perche": f"esiste già {dest}"})
            continue
        taken.add(str(dest).lower())
        moves.append({"id": r["id"], "da": str(src), "a": str(dest)})
    return {"sposta": moves, "restano": stay, "gia_a_posto": ok}


def video_apply(db, settings, categoria: str, moves: list[dict], progress=lambda m: None) -> dict:
    from castarr.db import now_iso
    cat = next((c for c in settings.categorie if c["nome"] == categoria), None)
    if cat is None:
        raise CartelleError("catalogo sconosciuto")
    done, errors = 0, []
    for i, m in enumerate(moves, 1):
        src, dest = Path(m["da"]), Path(m["a"])
        if not src.is_dir() or dest.exists():
            errors.append(f"{src.name}: è cambiato nel frattempo, rifai l'anteprima")
            continue
        progress(f"{i}/{len(moves)} {src.name}")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
        except OSError as e:
            errors.append(f"{src.name}: {e}")
            continue
        repath(db, str(src), str(dest))
        db.conn.execute("INSERT INTO post_watch_log(quando, titolo, azione, da, a, esito) VALUES(?, ?, 'riordina', ?, ?, 'ok')",
                        (now_iso(), src.name, str(src), str(dest)))
        db.commit()
        parent = src.parent
        while _under(str(parent), cat["cartella"]) and _p(parent) != _p(cat["cartella"]):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        done += 1
    return {"spostati": done, "errori": errors}
