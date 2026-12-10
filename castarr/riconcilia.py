"""Riconcilia una serie: i file su disco contro gli episodi dei dati, tutta la serie in una volta.

«File non agganciati» guarda solo i video che non sono collegati a niente e si fida di quelli già collegati. Quando la
numerazione su disco non è quella dei dati (le stagioni «a saghe» di Dragon Ball, 6 su disco contro 1 da 153 nei dati) i
file già collegati possono essere sbagliati, e a quel punto non c'è niente di «sciolto» da guardare. Qui si fa il
contrario: si guardano TUTTI i video della serie (su tutte le cartelle che la contengono, anche su un altro NAS),
si ricava come sono numerati, si VERIFICA la regola e solo allora si propone un piano completo.

La regola «a blocchi»: le stagioni su disco sono pezzi consecutivi dell'unica numerazione dei dati. Su disco la stagione 2
comincia dove finisce la 1: scarto = somma delle dimensioni delle stagioni prima. Si controlla che
  - la somma delle dimensioni faccia il numero di episodi dei dati (somma);
  - i file che hanno nel nome il titolo di un episodio cadano proprio su quell'episodio (titoli).
Se la regola non torna, il piano non si applica e si può chiedere all'agente (un modello più forte che propone le
dimensioni); le sue dimensioni passano dallo stesso controllo, e il piano lo calcola sempre Pinakes, mai l'agente.

Applicare: copia di sicurezza del database, poi i file giusti agli episodi giusti, gli alias rifatti, nessun file su disco
toccato. I file in più (seconde copie) restano dove sono e compaiono in «File non agganciati».
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from castarr import unmatched
from castarr.config import Settings
from castarr.db import Database
from castarr.scanner import _SEASON_DIR, norm, parse_episode, parse_in_season_dir

_STRICT = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{2})[Ee](\d{2})(?!\d)")          # S04E08, non s1e077 né S03E050
_PAREN = re.compile(r"(?<!\d)(\d{1,2})x(\d{1,3})\((\d{1,4})\)")                  # 5x55(131): stagione, episodio, assoluto
_TOKEN = re.compile(r"(?<![0-9A-Za-z])(\d{3})(?![0-9A-Za-z])")                  # «- 093 -», «_011_»: numero assoluto
SOGLIA_TITOLI = 0.9           # quanti dei titoli trovati nei nomi devono cadere sull'episodio giusto
MIN_TITOLI = 3                # sotto questi, i titoli non bastano per dire «verificato»: la somma da sola non basta
BACKUP_TENUTI = 5


# ------------------------------------------------------------------ i file della serie

def _extra_dirs() -> set[str]:
    from castarr.sciolti import EXTRA_DIRS
    return EXTRA_DIRS


def cartelle(db: Database, settings: Settings, show) -> list[Path]:
    """Le cartelle della serie: la sua, quelle dove stanno i suoi file già collegati e quelle con lo stesso nome nelle
    altre radici (es. la copia sul secondo NAS, dove stanno i video quando la cartella dei dati ha solo nfo e miniature)."""
    roots = [Path(r) for r in settings.radici_serie()]
    found: dict[str, Path] = {}

    def add(p: Path | None) -> None:
        if p is not None and p.is_dir():
            found.setdefault(unmatched._p(p), p)

    if show["path"]:
        add(Path(show["path"]))
    for r in db.conn.execute("SELECT file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (show["id"],)):
        fp = Path(r["file_path"])
        for root in roots:
            try:
                rel = fp.relative_to(root)
            except ValueError:
                continue
            if len(rel.parts) > 1:
                add(root / rel.parts[0])
    names = {norm(Path(show["path"]).name)} if show["path"] else set()
    names.add(norm(show["title"] or ""))
    names.discard("")
    for root in roots:
        try:
            for child in root.iterdir():
                if child.is_dir() and norm(child.name) in names:
                    add(child)
        except OSError:
            continue
    return list(found.values())


def _mio(rel_parts: tuple[str, ...], miei_sub: set[str]) -> bool:
    """Il file è della serie: sta nella cartella, in una «Season N» o in una sottocartella che ha già file suoi.
    Extra, trailer e sottocartelle di altre serie (es. «Hades» dentro «Saint Seiya») no."""
    for part in rel_parts[:-1]:
        low = part.lower()
        if low in _extra_dirs():
            return False
        if not _SEASON_DIR.match(part) and part not in miei_sub:
            return False
    return True


def video(db: Database, show, folders: list[Path]) -> list[Path]:
    miei = {unmatched._p(r["file_path"]) for r in
            db.conn.execute("SELECT file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (show["id"],))}
    out, seen = [], set()
    for folder in folders:
        sub: set[str] = set()
        for fp in miei:
            if fp.startswith(unmatched._p(folder) + "/"):
                parts = Path(fp[len(unmatched._p(folder)) + 1:]).parts
                if len(parts) > 1:
                    sub.add(parts[0])
        try:
            for f in unmatched._videos(folder):
                if unmatched._p(f) in seen:
                    continue
                if _mio(f.relative_to(folder).parts, sub):
                    seen.add(unmatched._p(f))
                    out.append(f)
        except OSError:
            continue
    return sorted(out, key=lambda p: str(p))


# ------------------------------------------------------------------ leggere il nome

def leggi(f: Path) -> dict:
    """Cosa dice il nome: {s, e: [..], assoluto, stretto}. stretto = SxxEyy a due cifre (la forma di Sonarr)."""
    name = f.name
    m = _PAREN.search(name)
    if m:
        return {"s": int(m.group(1)), "e": [int(m.group(2))], "assoluto": int(m.group(3)), "stretto": True}
    m = _STRICT.search(name)
    info = parse_episode(name) or parse_in_season_dir(f)
    if m and info:
        return {"s": int(m.group(1)), "e": info.episodes, "assoluto": None, "stretto": True}
    if info:
        return {"s": info.season, "e": info.episodes, "assoluto": None, "stretto": False}
    t = _TOKEN.search(Path(name).stem)
    if t:
        return {"s": None, "e": [], "assoluto": int(t.group(1)), "stretto": False}
    return {"s": None, "e": [], "assoluto": None, "stretto": False}


# ------------------------------------------------------------------ la regola a blocchi

def _varianti(righe: list[tuple[Path, dict]]) -> list[tuple[str, dict[int, int]]]:
    """Le dimensioni delle stagioni su disco (numero più alto per stagione), in due varianti: «sicure» (solo SxxEyy a
    due cifre, la forma di Sonarr, e 5x55(131): ignora «S03E050» o «1x80», che sono numeri assoluti) e «tutte»."""
    def calc(pred) -> dict[int, int]:
        d: dict[int, int] = {}
        for f, x in righe:
            if x["s"] is not None and x["s"] >= 1 and x["e"] and pred(x):
                d[x["s"]] = max(d.get(x["s"], 0), max(x["e"]))
        return d
    return [("sicure", calc(lambda x: x["stretto"])), ("tutte", calc(lambda x: True))]


def _dimensioni(righe: list[tuple[Path, dict]], totale: int) -> tuple[dict[int, int], str] | None:
    """La prima variante la cui somma fa il numero di episodi dei dati."""
    for nome, d in _varianti(righe):
        if d and sum(d.values()) == totale:
            return d, nome
    return None


def _risolvi(x: dict, dim: dict[int, int] | None, off: dict[int, int], totale: int) -> int | None:
    """La posizione (1..totale) nella numerazione unica dei dati; None se non si capisce."""
    if x["assoluto"] and 1 <= x["assoluto"] <= totale:
        return x["assoluto"]
    if x["s"] is None or not x["e"]:
        return None
    if dim is None:                      # regola «diretta»: Sxx Eyy sono già quelli dei dati
        return None
    e = x["e"][0]
    if x["s"] in dim and e <= dim[x["s"]]:
        return off[x["s"]] + e
    if e <= totale and (x["s"] == 1 or x["s"] not in dim):
        return e                         # più grande della stagione su disco: è già il numero assoluto (s1e077, 1x80)
    return None


def _titoli(files: list[Path], regular: list) -> dict[Path, int]:
    """File il cui nome contiene il titolo di UN solo episodio: {file: posizione}."""
    per = {}
    for i, e in enumerate(regular, 1):
        t = norm(e["title"] or "")
        if len(t) >= 8 and not t.startswith(("episode", "episodio")):
            per.setdefault(t, []).append(i)
    out = {}
    for f in files:
        testo = norm(f.stem)
        hits = {i for t, ix in per.items() if len(ix) == 1 and t in testo for i in ix}
        if len(hits) == 1:
            out[f] = next(iter(hits))
    return out


def _regola(letti, folders, regular, indice, dim, off, assolute, schema):
    """Applica una regola ai file: ({posizione: [file]}, [file non capiti])."""
    totale = len(regular)
    candidati: dict[int, list[Path]] = {}
    non_capiti: list[str] = []
    for f, x in letti:
        rel = _rel(f, folders)
        if schema == "diretta":
            pos = [indice[(x["s"], n)] for n in x["e"] if x["s"] is not None and (x["s"], n) in indice]
            if not pos and x["assoluto"] and 1 <= x["assoluto"] <= totale:
                pos = [x["assoluto"]]
        else:
            forzato = assolute.get(rel) or assolute.get(f.name)
            if forzato and 1 <= forzato <= totale:
                pos = [forzato]
            else:
                p = _risolvi(x, dim, off, totale)
                pos = []
                if p is not None:
                    pos = [p]
                    if len(x["e"]) > 1 and x["s"] in (dim or {}):
                        pos = [p + i for i in range(len(x["e"])) if p + i <= totale]
        if not pos:
            non_capiti.append(rel)
            continue
        for p in pos:
            candidati.setdefault(p, []).append(f)
    return candidati, non_capiti


def _prove(letti, candidati, ancore, off) -> dict:
    """Quanti titoli trovati nei nomi cadono sull'episodio giusto. I «forti» sono quelli delle stagioni su disco che
    non cominciano dall'inizio (scarto > 0): sono gli unici che dicono se lo scarto è giusto; nella prima stagione la
    regola a blocchi dà lo stesso risultato di qualsiasi altra."""
    mappa = {f: p for p, fs in candidati.items() for f in fs}
    x_of = {f: x for f, x in letti}
    giusti = sum(1 for f, p in ancore.items() if mappa.get(f) == p)
    forti = [f for f in ancore if off.get(x_of[f]["s"], 0) > 0 and not x_of[f]["assoluto"]]
    giusti_forti = sum(1 for f in forti if mappa.get(f) == ancore[f])
    return {"titoli_giusti": giusti, "titoli_totale": len(ancore), "titoli_forti_giusti": giusti_forti,
            "titoli_forti": len(forti)}


def analizza(db: Database, settings: Settings, show_id: int, dimensioni: dict | None = None,
             assolute: dict | None = None, titoli_extra: list[str] | None = None) -> dict:
    """Il rapporto su una serie: come è numerata su disco, la verifica, il piano. Non scrive niente.
    dimensioni: {stagione su disco: n. episodi} se le dai tu (o l'agente), altrimenti si ricavano dai nomi.
    assolute: {percorso relativo o nome: posizione} per i file che l'agente ha letto come numero assoluto.
    titoli_extra: i titoli degli episodi in un'altra lingua (la tua), nello stesso ordine dei dati: più prove."""
    show = db.show(int(show_id))
    if show is None:
        raise ValueError("serie sconosciuta")
    regular = [e for e in db.episodes(show["id"]) if e["season"] >= 1]
    totale = len(regular)
    if not totale:
        raise ValueError("la serie non ha episodi nei dati: aggiorna prima i dati")
    folders = cartelle(db, settings, show)
    files = video(db, show, folders)
    letti = [(f, leggi(f)) for f in files]
    indice = {(e["season"], e["number"]): i for i, e in enumerate(regular, 1)}
    assolute = {str(k): int(v) for k, v in (assolute or {}).items()}
    ancore = _titoli(files, regular)
    if titoli_extra and len(titoli_extra) == totale:
        for f, p in _titoli(files, [{"title": t} for t in titoli_extra]).items():
            ancore.setdefault(f, p)

    leggibili = [x for f, x in letti if x["s"] is not None and x["e"]]
    dirette = sum(1 for x in leggibili if all((x["s"], n) in indice for n in x["e"]))
    schema, dim, off, origine, tentate = "blocchi", None, {}, "automatica", []
    candidati, non_capiti, prove = {}, [], {}

    def offsets(d):
        acc, o = 0, {}
        for s in sorted(d):
            o[s], acc = acc, acc + d[s]
        return o

    if dimensioni:
        d = {int(k): int(v) for k, v in dimensioni.items()}
        origine = "agente"
        tentate.append({"variante": "indicate", "dimensioni": d, "somma": sum(d.values())})
        if sum(d.values()) == totale:
            dim = d
    elif leggibili and dirette / len(leggibili) >= 0.9:
        schema = "diretta"
    else:                               # tutte le varianti la cui somma torna; vince quella coi titoli più giusti
        migliore = None
        for nome, d in _varianti(letti):
            tentate.append({"variante": nome, "dimensioni": d, "somma": sum(d.values())})
            if d and sum(d.values()) == totale:
                o = offsets(d)
                c, nc = _regola(letti, folders, regular, indice, d, o, assolute, "blocchi")
                pr = _prove(letti, c, ancore, o)
                punto = (pr["titoli_forti_giusti"], pr["titoli_giusti"])
                if migliore is None or punto > migliore[0]:
                    migliore = (punto, nome, d)
        if migliore:
            dim = migliore[2]
    if schema == "blocchi" and dim is None:
        schema = "non_verificato"
    if schema == "blocchi":
        off = offsets(dim)
    if schema in ("blocchi", "diretta"):
        candidati, non_capiti = _regola(letti, folders, regular, indice, dim, off, assolute, schema)
        prove = _prove(letti, candidati, ancore, off)
    else:
        non_capiti = [_rel(f, folders) for f, _ in letti]
        prove = {"titoli_giusti": 0, "titoli_totale": len(ancore), "titoli_forti_giusti": 0, "titoli_forti": 0}

    forti_ok = None
    if schema == "diretta" or (schema == "blocchi" and len(dim) == 1):
        forti_ok = True                 # niente scarto da verificare
    elif prove["titoli_forti"] >= MIN_TITOLI:
        forti_ok = prove["titoli_forti_giusti"] / prove["titoli_forti"] >= SOGLIA_TITOLI
    verifica = {"somma": (sum(dim.values()) == totale) if dim else (schema == "diretta"),
                "somma_trovata": sum(dim.values()) if dim else None, "episodi": totale, **prove,
                "titoli_ok": forti_ok, "buona": bool(schema != "non_verificato" and forti_ok is True)}
    verifica["da_confermare"] = bool(schema == "blocchi" and verifica["somma"] and forti_ok is None)

    scanned = [unmatched._p(p) for p in folders]
    collega, scollega, doppie = [], [], []
    coerenti = 0
    for i, e in enumerate(regular, 1):
        cs = candidati.get(i, [])
        cur = e["file_path"]
        cur_p = unmatched._p(cur) if cur else None
        validi = {unmatched._p(c) for c in cs}
        if cur_p in validi:
            want, why = cur, None
            coerenti += 1
        elif cs:
            want = str(max(cs, key=lambda c: unmatched._quality(c, settings.lingua_mia)) if len(cs) > 1 else cs[0])
            why = "file giusto per il nome" if not cur else "il file collegato era un altro episodio"
        elif cur and any(cur_p.startswith(s + "/") for s in scanned) and Path(cur).exists() and candidati:
            want, why = None, "il file collegato non è di questo episodio e non ce n'è un altro"
        else:
            want, why = cur, None
        if len(cs) > 1:
            doppie.append({"posizione": i, "episodio": _code(e), "file": [_rel(c, folders) for c in cs if str(c) != want]})
        if want != cur:
            riga = {"posizione": i, "episodio": _code(e), "titolo": e["title"] or "", "id": e["id"],
                    "da": Path(cur).name if cur else None, "a": Path(want).name if want else None,
                    "file": want, "perche": why}
            (collega if want else scollega).append(riga)
    senza = [i for i in range(1, totale + 1) if not candidati.get(i) and not regular[i - 1]["file_path"]]
    alias = _alias(regular, dim, off) if schema == "blocchi" else []
    attuali = {(r["season"], r["number"], r["episode_id"]) for r in
               db.conn.execute("SELECT season, number, episode_id FROM episode_alias WHERE show_id = ?", (show["id"],))}
    alias_da_rifare = schema == "blocchi" and set(alias) != attuali
    stagioni = _stagioni(letti, folders, regular, dim, off, assolute) if schema == "blocchi" else []
    return {
        "serie": {"id": show["id"], "titolo": show["title"]}, "cartelle": [str(p) for p in folders], "video": len(files),
        "episodi": totale, "schema": schema, "origine": origine,
        "dimensioni": {str(k): v for k, v in sorted((dim or {}).items())}, "assolute": assolute, "tentate": tentate,
        "verifica": verifica,
        "stagioni": stagioni,
        "piano": {"collega": collega, "scollega": scollega, "coerenti": coerenti, "alias": len(alias),
                  "alias_da_rifare": alias_da_rifare},
        "doppie": doppie, "non_capiti": non_capiti[:200], "senza_file": senza[:300],
        "applicabile": bool((verifica["buona"] or verifica["da_confermare"]) and (collega or scollega or alias_da_rifare)),
        "_alias": alias,
    }


def _stagioni(letti, folders, regular, dim, off, assolute) -> list[dict]:
    """Per ogni stagione su disco: da quale a quale episodio dei dati va (con titoli), da guardare con i propri occhi."""
    out = []
    for s in sorted(dim or {}):
        righe = sorted(((max(x["e"]), f) for f, x in letti if x["s"] == s and x["e"] and x["e"][0] <= dim[s]),
                       key=lambda r: r[0])
        if not righe:
            continue
        def punto(e, f):
            p = off[s] + e
            return {"file": _rel(f, folders), "numero": e, "posizione": p,
                    "titolo": regular[p - 1]["title"] or "" if 0 < p <= len(regular) else ""}
        out.append({"stagione": s, "episodi": dim[s], "file": len(righe), "da": off[s] + 1, "a": off[s] + dim[s],
                    "primo": punto(*righe[0]), "ultimo": punto(*righe[-1])})
    return out


def _code(e) -> str:
    return f"S{e['season']:02d}E{e['number']:02d}"


def _rel(f: Path, folders: list[Path]) -> str:
    for folder in folders:
        try:
            return str(f.relative_to(folder))
        except ValueError:
            continue
    return f.name


def _alias(regular: list, dim: dict[int, int] | None, off: dict[int, int]) -> list[tuple[int, int, int]]:
    """[(stagione su disco, numero su disco, id episodio)] quando non sono già quelli dei dati."""
    out = []
    for s, n in sorted(dim.items()) if dim else []:
        for e in range(1, n + 1):
            pos = off[s] + e
            if pos <= len(regular) and (regular[pos - 1]["season"], regular[pos - 1]["number"]) != (s, e):
                out.append((s, e, regular[pos - 1]["id"]))
    return out


def titoli_lingua(meta, show, lingua: str) -> list[str] | None:
    """I titoli degli episodi nella tua lingua (TMDB), nello stesso ordine dei dati: più prove per la regola, perché i
    nomi dei file sono spesso in italiano e i dati in inglese. None se TMDB non c'è o il numero non torna."""
    tmdb = getattr(meta, "tmdb", None)
    if tmdb is None or not show["tmdb"]:
        return None
    from castarr import sagas
    lang = sagas.tmdb_language(lingua)
    try:
        d = tmdb._get(f"/tv/{int(show['tmdb'])}", {"language": lang})
        out: list[str] = []
        for st in sorted(x["season_number"] for x in d.get("seasons") or [] if x.get("season_number", 0) >= 1):
            sd = tmdb._get(f"/tv/{int(show['tmdb'])}/season/{st}", {"language": lang})
            out += [e.get("name") or "" for e in sorted(sd.get("episodes") or [], key=lambda e: e.get("episode_number", 0))]
        return out or None
    except Exception:  # noqa: BLE001 - TMDB giù o serie diversa: si va avanti senza queste prove
        return None


# ------------------------------------------------------------------ applicare

def _backup(db: Database, show_id: int = 0) -> str:
    """La copia di sicurezza: accanto al database (se è un file), tenute le ultime BACKUP_TENUTI."""
    if db.path == ":memory:":
        import tempfile
        dst = tempfile.mkstemp(suffix=".riconcilia.bak")[1]
    else:
        dst = f"{db.path}.riconcilia-{show_id}-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.bak"
    d = sqlite3.connect(dst)
    try:
        db.conn.backup(d)
    finally:
        d.close()
    if db.path != ":memory:":
        vecchi = sorted(Path(db.path).parent.glob(Path(db.path).name + ".riconcilia-*.bak"))
        for v in vecchi[:-BACKUP_TENUTI]:
            v.unlink(missing_ok=True)
    return dst


def applica(db: Database, settings: Settings, show_id: int, dimensioni: dict | None = None,
            assolute: dict | None = None, titoli_extra: list[str] | None = None, conferma: bool = False) -> dict:
    """Ricalcola il piano (mai quello che arriva dal pannello) e lo applica, dopo la copia di sicurezza del database.
    Se i titoli nei nomi non bastano a verificare lo scarto (da_confermare) serve conferma=True: l'hai guardato tu."""
    rap = analizza(db, settings, show_id, dimensioni, assolute, titoli_extra)
    v = rap["verifica"]
    if not (v["buona"] or (v["da_confermare"] and conferma)):
        raise ValueError("la regola non è verificata (la somma o i titoli non tornano): non applico niente"
                         if not v["da_confermare"] else "i titoli non bastano a verificare: serve la tua conferma")
    backup = _backup(db, int(show_id))
    for r in rap["piano"]["scollega"]:
        db.set_episode_file(r["id"], None)
    for r in rap["piano"]["collega"]:
        db.set_episode_file(r["id"], r["file"])
    if rap["schema"] == "blocchi":
        db.conn.execute("DELETE FROM episode_alias WHERE show_id = ?", (int(show_id),))
        for s, n, eid in rap["_alias"]:
            db.set_episode_alias(int(show_id), s, n, eid)
    db.commit()
    return {"collegati": len(rap["piano"]["collega"]), "scollegati": len(rap["piano"]["scollega"]),
            "alias": len(rap["_alias"]), "copie": len(rap["doppie"]), "backup": backup}


# ------------------------------------------------------------------ per l'agente

def agent_request(rap: dict, db: Database, settings: Settings) -> dict:
    """Le prove per l'agente: come sono fatte le stagioni su disco, i nomi di esempio, i tentativi falliti, i titoli dei
    dati. Gli chiede le DIMENSIONI delle stagioni su disco (e i file letti come numero assoluto): il piano lo fa Pinakes."""
    show = db.show(rap["serie"]["id"])
    regular = [e for e in db.episodes(show["id"]) if e["season"] >= 1]
    folders = [Path(p) for p in rap["cartelle"]]
    files = video(db, show, folders)
    per: dict[int, list] = {}
    liberi = []
    for f in files:
        x = leggi(f)
        if x["s"] is not None and x["e"]:
            per.setdefault(x["s"], []).append((max(x["e"]), x["stretto"], f))
        else:
            liberi.append(_rel(f, folders))
    stagioni = {}
    for s, rows in sorted(per.items()):
        es = sorted({e for e, _, _ in rows})
        stagioni[str(s)] = {"file": len(rows), "numeri": f"{es[0]}-{es[-1]}",
                            "mancano": [n for n in range(es[0], es[-1] + 1) if n not in es][:20],
                            "oltre_la_forma_standard": sorted({e for e, st, _ in rows if not st})[-8:],
                            "esempi": [_rel(r[2], folders) for r in rows[:2]] + [_rel(rows[-1][2], folders)]}
    return {"serie": {"titolo": show["title"], "anno": show["year"], "stato": show["status"]},
            "episodi_nei_dati": rap["episodi"],
            "episodi": [f"{i} {e['title'] or ''}".rstrip() for i, e in enumerate(regular, 1)][:1500],
            "stagioni_su_disco": stagioni, "senza_numero_di_stagione": liberi[:60],
            "tentativi_di_pinakes": rap["tentate"], "titoli_trovati_nei_nomi": rap["verifica"]["titoli_totale"]}
