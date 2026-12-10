"""Regole di archivio di prima (issue #43). Il ciclo usa regole.py (le regole dentro i cataloghi): queste restano per
leggere le configurazioni vecchie, che regole.migrate porta nei cataloghi una volta.

Cosa va archiviato e in quale archivio.

Una regola sceglie un catalogo (o tutti), dei criteri e l'archivio di destinazione:
    {"scaffale": "Fumetti", "stato": "visto", "giorni_visione": 30, "archivio": "NAS grande"}
    {"scaffale": "Film", "giorni_arrivo": 365, "in_scaffale": "Classici", "archivio": "NAS lento"}
(«scaffale» è il catalogo: il nome di prima, che resta nei file salvati)
Criteri (tutti facoltativi, valgono insieme):
- stato: «visto» (film/episodi visti, fumetti e libri letti) o «non_visto»;
- giorni_visione: almeno N giorni dalla visione o dalla fine della lettura;
- giorni_arrivo: almeno N giorni da quando il file è in libreria;
- in_scaffale: il titolo (o la serie di fumetti) è su questo scaffale (issue #60; prima «etichetta», che si legge ancora).
Se più regole valgono per lo stesso file vince la più specifica (quella con più condizioni, scaffale compreso);
a parità, la prima in elenco. Un archivio spento non riceve niente: il file resta dov'è e si riprova al giro dopo.
I file già in un archivio non si toccano (niente ping-pong fra archivi).

Le regole «dopo la visione» dei video (post_watch.py) restano: quando dicono «archivia», l'archivio è quello
della regola di qui più specifica per il file (senza contare i tempi), altrimenti il primo dell'elenco.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from castarr import archivi
from castarr.cartelle import REGOLE_CAMPI


@dataclass
class Report:
    archiviati: int = 0
    in_attesa: int = 0
    errori: list = field(default_factory=list)
    spenti: set = field(default_factory=set)

    def note(self) -> str:
        parts = []
        if self.archiviati:
            parts.append(f"archiviati {self.archiviati}")
        if self.in_attesa:
            parts.append(f"in attesa {self.in_attesa} (archivio spento: {', '.join(sorted(self.spenti))})")
        if self.errori:
            parts.append(f"errori {len(self.errori)}")
        return "archivio: " + ", ".join(parts) if parts else ""


def specificity(rule: dict) -> int:
    return sum(1 for k in REGOLE_CAMPI if rule.get(k) not in (None, ""))


def _days(iso: str | None, now: datetime) -> float | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 86400


def matches(rule: dict, item: dict, now: datetime, where_only: bool = False) -> bool:
    if rule.get("scaffale") and rule["scaffale"] != item.get("scaffale"):
        return False
    if rule.get("in_scaffale") and rule["in_scaffale"].lower() not in {e.lower() for e in item.get("scaffali") or ()}:
        return False
    if where_only:
        return True
    if rule.get("stato") == "visto" and not item.get("visto"):
        return False
    if rule.get("stato") == "non_visto" and item.get("visto"):
        return False
    if rule.get("giorni_visione") is not None:
        d = _days(item.get("visto_il"), now)
        if d is None or d < rule["giorni_visione"]:
            return False
    if rule.get("giorni_arrivo") is not None:
        d = _days(item.get("arrivo"), now)
        if d is None or d < rule["giorni_arrivo"]:
            return False
    return True


def choose(rules, item: dict, now: datetime | None = None, where_only: bool = False) -> dict | None:
    """La regola che vale per il file: la più specifica, a parità la prima."""
    now = now or datetime.now(timezone.utc)
    ranked = sorted(enumerate(rules or ()), key=lambda ir: (-specificity(ir[1]), ir[0]))
    return next((r for _, r in ranked if matches(r, item, now, where_only)), None)


# ------------------------------------------------------------------ i file

def items(db, settings) -> list[dict]:
    """Film, episodi, fumetti e libri con un file, con quello che serve alle regole."""
    from castarr import post_watch, scaffali
    tags = {t: scaffali.di(db, t) for t in ("serie", "film", "lettura", "serie_letture")}
    shelf: dict = {}
    out = []
    for f in post_watch._files(db):
        key = (f["kind"], f["ref"])
        if key not in shelf:
            shelf[key] = post_watch.shelf_of(db, settings, f["kind"], f["ref"])
        out.append({**f, "scaffale": shelf[key], "visto": bool(f["visto"]), "visto_il": f["visto"],
                    "scaffali": tags[f["kind"]].get(str(f["ref"]), [])})
    finished = {r[0]: r[1] for r in db.conn.execute(
        "SELECT lettura, MAX(quando) FROM letture_eventi WHERE tipo = 'finito' GROUP BY lettura")}
    for r in db.conn.execute("SELECT id, categoria, path, serie, titolo, letto, aggiunto FROM letture"):
        out.append({"tabella": "letture", "id": r["id"], "kind": "lettura", "ref": r["id"], "file": r["path"],
                    "titolo": r["titolo"] or Path(r["path"]).stem, "scaffale": r["categoria"], "visto": bool(r["letto"]),
                    "visto_il": finished.get(r["id"]) if r["letto"] else None, "arrivo": r["aggiunto"],
                    "scaffali": [*tags["lettura"].get(str(r["id"]), []),
                                  *tags["serie_letture"].get(f"{r['categoria']}/{r['serie']}", [])]})
    return out


def where(settings, item: dict) -> str | None:
    """Per post_watch: in quale archivio va un file da archiviare (la regola più specifica, senza i tempi;
    altrimenti il primo archivio)."""
    if not settings.archivi:
        return None
    r = choose(settings.regole_archivio, item, where_only=True)
    return r["archivio"] if r else settings.archivi[0]["nome"]


def due(db, settings, now: datetime | None = None) -> list[dict]:
    """I file che una regola manda in archivio adesso (non ancora in un archivio)."""
    if not settings.cartella_principale or not settings.archivi or not settings.regole_archivio:
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    for it in items(db, settings):
        if not it["file"] or archivi.is_archive_path(settings, it["file"]):
            continue
        r = choose(settings.regole_archivio, it, now)
        if r is None:
            continue
        if archivi.target(settings, it["file"], r["archivio"]) is None:
            continue
        out.append({**it, "archivio": r["archivio"], "regola": r.get("nome") or describe(r)})
    return out


def describe(rule: dict) -> str:
    bits = [f"catalogo «{rule['scaffale']}»" if rule.get("scaffale") else "tutti i cataloghi"]
    if rule.get("stato"):
        bits.append("visti o letti" if rule["stato"] == "visto" else "non ancora visti o letti")
    if rule.get("giorni_visione") is not None:
        bits.append(f"{rule['giorni_visione']} giorni dopo la visione o la lettura")
    if rule.get("giorni_arrivo") is not None:
        bits.append(f"in libreria da {rule['giorni_arrivo']} giorni")
    if rule.get("in_scaffale"):
        bits.append(f"scaffale «{rule['in_scaffale']}»")
    return ", ".join(bits) + f" → {rule['archivio']}"


def _move_reading(db, settings, it: dict, target: Path, report: Report) -> bool:
    src = Path(it["file"])
    if not src.exists():
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        if target.stat().st_size != src.stat().st_size:
            raise OSError("copia incompleta")
        src.unlink()
    except OSError as e:
        report.errori.append(f"{src.name}: {e}")
        return False
    db.conn.execute("UPDATE letture SET path = ? WHERE id = ?", (str(target), it["id"]))
    from castarr.letture_ordina import _prune
    _prune(src.parent, [Path(c["cartella"]) for c in settings.categorie])
    return True


def run(db, settings, now: datetime | None = None, progress=lambda m: None) -> Report:
    """Applica le regole: sposta ogni file nell'archivio scelto, se è acceso."""
    from castarr import post_watch
    report = Report()
    state: dict[str, bool] = {}
    roots = {Path(r) for r in (*settings.radici_serie(), *settings.radici_film())}
    shelves = set()
    for it in due(db, settings, now):
        name = it["archivio"]
        if name not in state:
            state[name] = archivi.ready(settings, archivio=name)
        if not state[name]:
            report.in_attesa += 1
            report.spenti.add(name)
            continue
        target = archivi.target(settings, it["file"], name)
        if target is None:
            continue
        if not archivi.ready(settings, archivio=name):    # spento durante il giro: non si scrive sul disco locale
            state[name] = False
            report.in_attesa += 1
            report.spenti.add(name)
            continue
        progress(f"{it['titolo']} → {name}")
        if it["kind"] == "lettura":
            if _move_reading(db, settings, it, target, report):
                report.archiviati += 1
                shelves.add(it["scaffale"])
                post_watch._log(db, it["titolo"], "archivia", it["file"], str(target), "ok")
        else:
            pw = post_watch.Report()
            post_watch._apply(db, settings, {**it, "archivio": name}, "archivia", roots, pw, {})
            report.archiviati += pw.archiviati
            if pw.errori:
                report.errori.append(it["titolo"])
        db.commit()
    if shelves:
        from castarr import letture_identita
        for s in shelves:
            try:
                letture_identita.export(db, settings, s)
            except Exception:  # noqa: BLE001 - i dati d'identità si riscrivono al prossimo giro
                pass
    return report
