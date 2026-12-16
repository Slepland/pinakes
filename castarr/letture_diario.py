"""Diario di lettura: segnalibri, «sorprendimi», statistiche, lista dei desideri e uscite delle serie.

- segnalibri (issue #11): kv «letture:segnalibri» {id lettura: [{pagina, nota, quando}]}.
- sorprendimi (issue #11): un albo o un libro non ancora iniziato, a caso (per i fumetti il primo
  non letto della serie scelta a caso, così non si parte dal n. 37).
- eventi (issue #12): tabella letture_eventi, scritta dal pannello quando si legge:
  «inizio» (prima pagina), «pagine» (pagine avanzate, valore = quante), «finito».
  Le statistiche contano solo da quando ci sono gli eventi; prima resta solo il totale dei letti.
- desideri e uscite (issue #13): kv «letture:desideri» {"scaffale|serie": [numeri]} e
  kv «letture:serie_info» {"scaffale|serie": {totale, stato}}; con il totale i mancanti arrivano
  fino all'ultima uscita, non solo fino all'ultimo albo che hai.
- impaginazione del lettore a due pagine: kv «letture:impaginazione» {id lettura: {"pagina": vero/falso}}.
  «vero» = da quella pagina parte una nuova coppia (la pagina prima resta da sola), «falso» = no,
  anche se il lettore da solo l'avrebbe staccata. Così 2-3 invece di 1-2, e resta per l'albo.
"""

from __future__ import annotations

import random
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

SEGNALIBRI = "letture:segnalibri"
DESIDERI = "letture:desideri"
SERIE_INFO = "letture:serie_info"
IMPAGINAZIONE = "letture:impaginazione"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _num(n) -> str:
    return re.sub(r"^0+(?=\d)", "", str(n or "").strip())


# ------------------------------------------------------------------ segnalibri

def bookmarks(db, lid: int) -> list[dict]:
    return sorted((db.get_json(SEGNALIBRI) or {}).get(str(lid), []), key=lambda b: b["pagina"])


def add_bookmark(db, lid: int, pagina: int, nota: str = "") -> list[dict]:
    data = db.get_json(SEGNALIBRI) or {}
    lst = [b for b in data.get(str(lid), []) if b["pagina"] != int(pagina)]
    lst.append({"pagina": int(pagina), "nota": (nota or "").strip()[:300], "quando": _now()})
    data[str(lid)] = lst
    db.set_json(SEGNALIBRI, data)
    return bookmarks(db, lid)


def remove_bookmark(db, lid: int, pagina: int) -> list[dict]:
    data = db.get_json(SEGNALIBRI) or {}
    data[str(lid)] = [b for b in data.get(str(lid), []) if b["pagina"] != int(pagina)]
    if not data[str(lid)]:
        data.pop(str(lid))
    db.set_json(SEGNALIBRI, data)
    return bookmarks(db, lid)


# ------------------------------------------------------------------ impaginazione (due pagine)

def layout(db, lid: int) -> dict:
    return dict((db.get_json(IMPAGINAZIONE) or {}).get(str(lid)) or {})


def set_layout(db, lid: int, pagina: int, spezza) -> dict:
    """Stacca (spezza=True) o riattacca (False) la pagina dalla precedente; None torna all'automatico."""
    pagina = int(pagina)
    if pagina < 1:
        raise ValueError("la prima pagina è sempre da sola")
    data = db.get_json(IMPAGINAZIONE) or {}
    cur = dict(data.get(str(lid)) or {})
    if spezza is None:
        cur.pop(str(pagina), None)
    else:
        cur[str(pagina)] = bool(spezza)
    if cur:
        data[str(lid)] = cur
    else:
        data.pop(str(lid), None)
    db.set_json(IMPAGINAZIONE, data)
    return cur


def reset_layout(db, lid: int) -> dict:
    data = db.get_json(IMPAGINAZIONE) or {}
    if data.pop(str(lid), None) is not None:
        db.set_json(IMPAGINAZIONE, data)
    return {}


# ------------------------------------------------------------------ iniziato

INIZIO_PAGINE = 3       # aprire un albo per la copertina o i metadati non lo fa «in lettura»: servono 3 pagine girate
INIZIATO_SQL = f"letto = 0 AND pagina_letta >= {INIZIO_PAGINE}"


def started(r) -> bool:
    return not r["letto"] and (r["pagina_letta"] or 0) >= INIZIO_PAGINE


def unread(db, lid: int) -> dict:
    """«Non letto»: torna come mai aperto (pagina 0, da leggere). Se non l'avevi finito, toglie anche dal diario
    l'inizio e le pagine, così non conta nelle statistiche; un albo finito tiene la sua lettura nella storia."""
    r = db.conn.execute("SELECT * FROM letture WHERE id = ?", (lid,)).fetchone()
    if r is None:
        raise KeyError("lettura sconosciuta")
    finished = db.conn.execute("SELECT 1 FROM letture_eventi WHERE lettura = ? AND tipo = 'finito'", (lid,)).fetchone()
    if not finished:
        db.conn.execute("DELETE FROM letture_eventi WHERE lettura = ? AND tipo IN ('inizio', 'pagine')", (lid,))
    db.conn.execute("UPDATE letture SET pagina_letta = 0, letto = 0 WHERE id = ?", (lid,))
    return {"azzerati": 1}


# ------------------------------------------------------------------ sorprendimi

def surprise(db, categoria: str | None = None, rng=random) -> dict | None:
    sql = "SELECT * FROM letture WHERE letto = 0 AND pagina_letta = 0"
    args: list = []
    if categoria:
        sql += " AND categoria = ?"
        args.append(categoria)
    rows = db.conn.execute(sql, args).fetchall()
    if not rows:
        return None
    pick = rng.choice(rows)
    if pick["tipo"] == "fumetto" and pick["serie"]:        # il primo non letto della serie
        same = [r for r in rows if r["serie"] == pick["serie"] and r["categoria"] == pick["categoria"]]
        pick = min(same, key=lambda r: (r["ordine"] is None, r["ordine"] or 0, r["numero"] or ""))
    return dict(pick)


# ------------------------------------------------------------------ eventi e statistiche

def record(db, row, data: dict) -> None:
    """Chiamata prima di salvare i cambi di una lettura: registra inizio, pagine avanzate, fine."""
    when = _now()
    old = row["pagina_letta"] or 0
    if "pagina" in data:
        new = max(0, int(data["pagina"] or 0))
        if old == 0 and new > 0 and not row["letto"]:
            db.conn.execute("INSERT INTO letture_eventi (lettura, tipo, quando, valore) VALUES (?, 'inizio', ?, NULL)", (row["id"], when))
        if new > old:
            db.conn.execute("INSERT INTO letture_eventi (lettura, tipo, quando, valore) VALUES (?, 'pagine', ?, ?)", (row["id"], when, new - old))
    if data.get("letto") and not row["letto"]:
        pages = row["pagine"] or (int(data.get("pagina") or old) + 1)
        db.conn.execute("INSERT INTO letture_eventi (lettura, tipo, quando, valore) VALUES (?, 'finito', ?, ?)", (row["id"], when, pages))


def stats(db, categoria: str | None = None, months: int = 12, today: datetime | None = None) -> dict:
    today = today or datetime.now(timezone.utc)
    where, args = "", []
    if categoria:
        where, args = " AND l.categoria = ?", [categoria]
    rows = db.conn.execute("SELECT e.*, l.tipo AS ltipo, l.serie, l.autore, l.editore, l.categoria FROM letture_eventi e "
                           "JOIN letture l ON l.id = e.lettura WHERE 1=1" + where + " ORDER BY e.quando", args).fetchall()
    keys = []
    y, m = today.year, today.month
    for _ in range(months):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    keys.reverse()
    per = {k: {"mese": k, "finiti": 0, "pagine": 0} for k in keys}
    started: dict[int, datetime] = {}
    durations, authors, publishers = [], Counter(), Counter()
    for r in rows:
        k = r["quando"][:7]
        if r["tipo"] == "inizio":
            started.setdefault(r["lettura"], datetime.fromisoformat(r["quando"]))
        elif r["tipo"] == "pagine" and k in per:
            per[k]["pagine"] += r["valore"] or 0
        elif r["tipo"] == "finito":
            if k in per:
                per[k]["finiti"] += 1
            for a in re.split(r"\s*[,;&]\s*", r["autore"] or ""):
                if a:
                    authors[a] += 1
            if r["editore"]:
                publishers[r["editore"]] += 1
            s = started.get(r["lettura"])
            if s:
                d = datetime.fromisoformat(r["quando"]) - s
                if timedelta(0) <= d <= timedelta(days=60):
                    durations.append(d.total_seconds())
    base = "SELECT COUNT(*) FROM letture l WHERE 1=1" + where
    totale = db.conn.execute(base, args).fetchone()[0]
    letti = db.conn.execute(base + " AND l.letto = 1", args).fetchone()[0]
    in_corso = db.conn.execute(base + f" AND l.letto = 0 AND l.pagina_letta >= {INIZIO_PAGINE}", args).fetchone()[0]
    series = defaultdict(lambda: [0, 0])
    for r in db.conn.execute("SELECT l.categoria, l.serie, l.letto FROM letture l WHERE l.tipo = 'fumetto' AND l.serie IS NOT NULL" + where, args):
        series[(r["categoria"], r["serie"])][0] += 1
        series[(r["categoria"], r["serie"])][1] += r["letto"]
    finite = sorted(s for (c, s), (n, done) in series.items() if n >= 2 and done == n)
    return {"totale": totale, "letti": letti, "in_corso": in_corso, "mesi": [per[k] for k in keys],
            "serie_finite": finite, "autori": authors.most_common(10), "editori": publishers.most_common(10),
            "tempo_medio_ore": round(sum(durations) / len(durations) / 3600, 1) if durations else None,
            "dal": rows[0]["quando"][:10] if rows else None}


# ------------------------------------------------------------------ desideri e uscite

def _key(categoria: str, serie: str) -> str:
    return f"{categoria}|{serie}"


def wishlist(db, categoria: str, present: dict[str, set] | None = None) -> list[dict]:
    """[{serie, numeri}] del catalogo; i numeri che nel frattempo sono arrivati su disco si tolgono."""
    data = db.get_json(DESIDERI) or {}
    if present is None:
        present = defaultdict(set)
        for r in db.conn.execute("SELECT serie, numero FROM letture WHERE categoria = ? AND serie IS NOT NULL", (categoria,)):
            present[r["serie"]].add(_num(r["numero"]))
    out, changed = [], False
    for k in sorted(data):
        cat, _, serie = k.partition("|")
        if cat != categoria:
            continue
        keep = [n for n in data[k] if _num(n) not in present.get(serie, set())]
        if keep != data[k]:
            data[k], changed = keep, True
        if keep:
            out.append({"serie": serie, "numeri": keep})
    if changed:
        db.set_json(DESIDERI, {k: v for k, v in data.items() if v})
    return out


def set_wish(db, categoria: str, serie: str, numeri: list, remove: bool = False) -> list:
    if not serie:
        raise ValueError("manca la serie")
    data = db.get_json(DESIDERI) or {}
    k = _key(categoria, serie)
    cur = data.get(k, [])
    nums = [_num(n) for n in numeri if _num(n)]
    if remove:
        cur = [n for n in cur if _num(n) not in nums]
    else:
        cur = cur + [n for n in nums if n not in cur]
    cur.sort(key=lambda n: (not n.isdigit(), int(n) if n.isdigit() else 0, n))
    data[k] = cur
    db.set_json(DESIDERI, {k2: v for k2, v in data.items() if v})
    return cur


def series_info(db, categoria: str) -> dict:
    return {k.partition("|")[2]: v for k, v in (db.get_json(SERIE_INFO) or {}).items() if k.partition("|")[0] == categoria}


def set_series_info(db, categoria: str, serie: str, totale=None, stato: str | None = None, comicvine=False) -> dict:
    """Totale delle uscite, stato («conclusa», o in corso: il resto) e la serie di ComicVine abbinata (id; None la
    toglie; False = non cambia). Cambiando serie di ComicVine il prossimo numero si richiede da capo."""
    data = db.get_json(SERIE_INFO) or {}
    k = _key(categoria, serie)
    info = data.get(k, {})
    if totale is not None:
        t = str(totale).strip()
        if t and not t.isdigit():
            raise ValueError("il numero di uscite è un numero intero")
        info["totale"] = int(t) if t else None
    if stato is not None:
        if stato not in ("", "in_corso", "conclusa"):
            raise ValueError("stato: in_corso o conclusa")
        info["stato"] = "conclusa" if stato == "conclusa" else None        # in corso: finché non la chiudi
    if comicvine is not False:
        cv = int(comicvine) if comicvine not in (None, "") else None
        if cv != info.get("comicvine"):
            info.pop("prossimo", None)
            info.pop("controllato", None)
        info["comicvine"] = cv
    info = {a: b for a, b in info.items() if b is not None}
    if info:
        data[k] = info
    else:
        data.pop(k, None)
    db.set_json(SERIE_INFO, data)
    return info


def cv_due(db, before: str) -> list[tuple[str, str, dict]]:
    """Le serie abbinate a ComicVine, non concluse, da ricontrollare (mai controllate o controllate prima di `before`)."""
    out = []
    for k, info in (db.get_json(SERIE_INFO) or {}).items():
        if info.get("comicvine") and info.get("stato") != "conclusa" and (info.get("controllato") or "") < before:
            cat, _, serie = k.partition("|")
            out.append((cat, serie, info))
    out.sort(key=lambda x: x[2].get("controllato") or "")
    return out


def set_next(db, categoria: str, serie: str, prossimo: dict | None, uscite: int | None, when: str) -> None:
    """Il risultato del controllo su ComicVine: il prossimo numero annunciato (o niente) e l'ultimo già uscito."""
    data = db.get_json(SERIE_INFO) or {}
    info = data.setdefault(_key(categoria, serie), {})
    info["controllato"] = when
    if prossimo:
        info["prossimo"] = prossimo
    else:
        info.pop("prossimo", None)
    if prossimo and str(prossimo.get("numero") or "").isdigit():      # c'è il 28 annunciato: fino al 27 sono usciti
        uscite = max(uscite or 0, int(prossimo["numero"]) - 1)
    if uscite and uscite > (info.get("totale") or 0):
        info["totale"] = uscite
    db.set_json(SERIE_INFO, data)


def _ints(numbers) -> set[int]:
    have = set()
    for n in numbers:
        m = re.fullmatch(r"0*(\d{1,5})", (n or "").strip())
        if m:
            have.add(int(m.group(1)))
    return have


def next_issue(numbers, info: dict | None) -> dict | None:
    """Issue #47: il prossimo numero di una serie. Una serie è in corso finché non la chiudi («conclusa»):
    - se ComicVine ha già il prossimo numero (annunciato, con la data d'uscita) è quello: {numero, data};
    - se no, è il numero dopo l'ultimo che hai (o l'ultima uscita nota), e non si sa se e quando esce: data None.
    None per una serie conclusa o senza numeri."""
    info = info or {}
    if info.get("stato") == "conclusa":
        return None
    top = max([*_ints(numbers), info.get("totale") or 0])
    p = info.get("prossimo") or {}
    m = re.fullmatch(r"0*(\d{1,5})", str(p.get("numero") or "").strip())
    if m and int(m.group(1)) > top:
        return {"numero": int(m.group(1)), "data": p.get("data")}
    return {"numero": top + 1, "data": None} if top else None


def grow_totals(db, categoria: str, by_series: dict) -> dict:
    """Issue #47: il totale delle uscite cresce con i numeri che arrivano. Se in libreria c'è un numero più alto
    del totale salvato, il totale diventa quel numero (anche per una serie conclusa: il totale era sbagliato)."""
    data = db.get_json(SERIE_INFO) or {}
    changed = False
    for serie, nums in by_series.items():
        info = data.get(_key(categoria, serie))
        if not info or not info.get("totale"):
            continue
        top = max(_ints(nums), default=0)
        if top > info["totale"]:
            info["totale"], changed = top, True
    if changed:
        db.set_json(SERIE_INFO, data)
    return series_info(db, categoria)


def missing(numbers, totale: int | None = None) -> list[int]:
    """I numeri interi mancanti fra il primo che hai (o 1, se conosci il totale) e l'ultimo (o il totale)."""
    have = _ints(numbers)
    if totale:
        lo, hi = 1, max([totale, *have])
    else:
        if len(have) < 2:
            return []
        lo, hi = min(have), max(have)
    if hi - lo > 2000:
        return []
    return [i for i in range(lo, hi + 1) if i not in have][:500]


# ------------------------------------------------------------------ prossimi numeri da ComicVine

CONTROLLO_CV_GIORNI = 7                  # ogni quanto si richiede a ComicVine il prossimo numero di una serie
CONTROLLI_CV_PER_GIRO = 5


def check_comicvine(db, settings, get=None, now: datetime | None = None, limit: int = CONTROLLI_CV_PER_GIRO,
                    only: tuple[str, str] | None = None) -> int:
    """Issue #47: per le serie abbinate a ComicVine e non concluse, il prossimo numero annunciato (e la sua data)
    e l'ultimo uscito. Poche per giro, ognuna al massimo una volta ogni CONTROLLO_CV_GIORNI. Ritorna quante."""
    from castarr import letture_meta
    key_cv = getattr(settings, "comicvine_api_key", None) or ""
    if not key_cv:
        return 0
    now = now or datetime.now(timezone.utc)
    when = now.isoformat(timespec="seconds")
    done = 0
    todo = cv_due(db, (now - timedelta(days=CONTROLLO_CV_GIORNI)).isoformat(timespec="seconds"))
    if only:
        todo = [x for x in todo if (x[0], x[1]) == only]
    for cat, serie, info in todo[:limit]:
        try:
            r = letture_meta.comicvine_prossimo(key_cv, info["comicvine"], now.strftime("%Y-%m-%d"), get=get)
        except letture_meta.MetaError:
            break                                 # ComicVine giù o chiave sbagliata: si riprova al prossimo giro
        set_next(db, cat, serie, r["prossimo"], r["uscite"], when)
        done += 1
    return done
