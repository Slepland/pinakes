"""Consigliati per fumetti e libri (issue #4).

1. Dalla libreria, senza servizi esterni:
   - serie da continuare: ne hai letto qualcosa e ci sono albi non letti (il prossimo nell'ordine);
   - di autori (libri) o editori (fumetti) che leggi di più, ancora da leggere;
   - collegati a film e serie che hai (stesso titolo o stessa serie);
   - aggiunti di recente e mai aperti.
2. Da Hardcover (solo libri, se c'è il token): altri libri degli autori che leggi di più, i più letti
   su Hardcover, che non hai già.
"""

from __future__ import annotations

import json
import re
from collections import Counter

from castarr import letture, letture_diario

PER_SEZIONE = 12


def _key(s: str | None) -> str:
    return re.sub(r"\W+", "", (s or "").lower())


def from_library(db, categoria: str) -> list[dict]:
    rows = [dict(r) for r in db.conn.execute(
        "SELECT * FROM letture WHERE categoria = ? ORDER BY serie COLLATE NOCASE, ordine, numero, titolo COLLATE NOCASE",
        (categoria,))]
    if not rows:
        return []
    comics = rows[0]["tipo"] == "fumetto"
    out = []

    def item(r, perche):
        d = letture.row_dict(r)
        d.pop("trama", None)
        d["perche"] = perche
        return d

    # serie da continuare: almeno uno letto, il prossimo non letto
    series: dict[str, list] = {}
    for r in rows:
        if r["serie"]:
            series.setdefault(r["serie"], []).append(r)
    going = []
    for name, lst in series.items():
        read = [x for x in lst if x["letto"]]
        todo = [x for x in lst if not x["letto"]]
        if read and todo:
            nxt = next((x for x in todo if x["pagina_letta"]), None) or todo[0]
            last = max((x["aggiunto"] or "") for x in read)
            going.append((last, len(read) / len(lst), item(nxt, f"{len(read)} letti su {len(lst)}")))
    going.sort(key=lambda g: (g[0], g[1]), reverse=True)
    if going:
        out.append({"id": "continua", "titolo": "Serie da continuare", "elementi": [g[2] for g in going[:PER_SEZIONE]]})

    # autori (libri) o editori (fumetti) che leggi di più: quello che di loro non hai ancora letto
    field = "editore" if comics else "autore"
    fav = Counter(r[field] for r in rows if r["letto"] and r[field])
    picks, seen_series = [], set()
    for who, _n in fav.most_common(5):
        for r in rows:
            if r[field] == who and not r["letto"] and not r["pagina_letta"]:
                if comics and r["serie"]:
                    if r["serie"] in seen_series or any(x["letto"] for x in series.get(r["serie"], [])):
                        continue                      # le serie già iniziate stanno in «da continuare»
                    seen_series.add(r["serie"])
                picks.append(item(r, f"{'editore' if comics else 'autore'} che leggi spesso: {who}"))
                if len(picks) >= PER_SEZIONE:
                    break
        if len(picks) >= PER_SEZIONE:
            break
    if picks:
        out.append({"id": "preferiti", "titolo": "Dei tuoi " + ("editori" if comics else "autori") + " preferiti",
                    "elementi": picks})

    # collegati a film e serie che hai
    titles = {}
    for table in ("movies", "shows"):
        for m in db.conn.execute(f"SELECT title, title_local FROM {table}"):
            for t in (m["title"], m["title_local"]):
                if t and len(_key(t)) >= 4:
                    titles[_key(t)] = t
    linked, seen = [], set()
    for r in rows:
        names = [r["titolo"], r["serie"]] if not comics else [r["serie"]]
        hit = next((titles[_key(n)] for n in names if n and _key(n) in titles), None)
        if hit and not r["letto"] and (r["serie"] or r["id"]) not in seen:
            seen.add(r["serie"] or r["id"])
            linked.append(item(r, f"hai anche «{hit}» da guardare"))
            if len(linked) >= PER_SEZIONE:
                break
    if linked:
        out.append({"id": "collegati", "titolo": "Da leggere dopo averli visti", "elementi": linked})

    # aggiunti di recente e mai aperti
    fresh = sorted((r for r in rows if not r["letto"] and not r["pagina_letta"]), key=lambda r: r["aggiunto"] or "", reverse=True)
    done, recent = set(), []
    for r in fresh:
        k = r["serie"] if comics and r["serie"] else r["id"]
        if k in done:
            continue
        done.add(k)
        recent.append(item(r, "arrivato da poco"))
        if len(recent) >= PER_SEZIONE:
            break
    if recent:
        out.append({"id": "nuovi", "titolo": "Arrivati da poco, mai aperti", "elementi": recent})
    return out


# ------------------------------------------------------------------ Hardcover

AUTHOR_BOOKS = """query($q: String!) { search(query: $q, query_type: "Book", per_page: 25, sort: "users_count:desc") { results } }"""


def from_hardcover(db, categoria: str, token: str, post=None) -> dict | None:
    """Altri libri degli autori che leggi di più, i più letti su Hardcover, che non hai già."""
    rows = [dict(r) for r in db.conn.execute("SELECT titolo, autore, letto, voto FROM letture WHERE categoria = ? AND tipo = 'libro'",
                                             (categoria,))]
    if not rows or not token:
        return None
    from castarr import letture_meta
    post = post or (lambda body: letture_meta._get(letture_meta.HARDCOVER,
                                                   {"Authorization": f"Bearer {token.removeprefix('Bearer ').strip()}",
                                                    "Content-Type": "application/json"}, json.dumps(body).encode()))
    have = {_key(r["titolo"]) for r in rows if r["titolo"]}
    score = Counter()
    for r in rows:
        if r["autore"] and (r["letto"] or (r["voto"] or 0) >= 7):
            score[r["autore"]] += 2 if (r["voto"] or 0) >= 8 else 1
    if not score:                                   # niente letto ancora: gli autori che hai di più
        score = Counter(r["autore"] for r in rows if r["autore"])
    out, seen = [], set()
    for author, _n in score.most_common(4):
        res = post({"query": AUTHOR_BOOKS, "variables": {"q": author}})
        if res.get("errors"):
            raise letture_meta.MetaError("Hardcover: " + str(res["errors"][0].get("message"))[:200])
        hits = (((res.get("data") or {}).get("search") or {}).get("results") or {}).get("hits") or []
        for h in hits:
            d = h.get("document") or {}
            words = lambda s: sorted(re.findall(r"\w+", (s or "").lower()))  # noqa: E731 - «Eco Umberto» = «Umberto Eco»
            if words(author) not in [words(a) for a in d.get("author_names") or []]:
                continue                              # un altro autore (anche con un nome simile)
            k = _key(d.get("title"))
            if not k or k in have or k in seen:
                continue
            seen.add(k)
            img = d.get("image") or {}
            out.append({"esterno": True, "titolo": d.get("title"), "autore": ", ".join((d.get("author_names") or [])[:2]),
                        "anno": d.get("release_year"), "copertina": img.get("url") if isinstance(img, dict) else None,
                        "link": f"https://hardcover.app/books/{d['slug']}" if d.get("slug") else None,
                        "lettori": d.get("users_count"), "perche": f"di {author}, che leggi"})
            if sum(1 for x in out if x["perche"].endswith(f"{author}, che leggi")) >= 4:
                break
        if len(out) >= PER_SEZIONE:
            break
    if not out:
        return None
    return {"id": "hardcover", "titolo": "Da Hardcover: altri libri dei tuoi autori", "elementi": out[:PER_SEZIONE]}


# ------------------------------------------------------------------ «Per te → Letture consigliate»
# Una pagina sola per tutti i cataloghi di fumetti e libri. Per i fumetti si ragiona per SERIE (un albo a caso
# di una serie non ha senso): da continuare, da iniziare, mancanti; per i libri per titolo. Hardcover, se c'è il
# token, porta le tue liste («Voglio leggerlo», «Sto leggendo») e altri libri dei tuoi autori.

def _series_card(cat: str, name: str, lst: list, perche: str) -> dict:
    lst = sorted(lst, key=lambda x: letture.sort_key(x["numero"]) or 0)
    read = [x for x in lst if x["letto"]]
    nxt = next((x for x in lst if not x["letto"] and x["pagina_letta"]), None) or next((x for x in lst if not x["letto"]), None)
    return {"tipo": "serie", "categoria": cat, "serie": name, "copertina_id": (nxt or lst[0])["id"],
            "albi": len(lst), "letti": len(read), "prossimo": letture.row_dict(nxt) if nxt else None, "perche": perche}


def for_you(db, settings) -> list[dict]:
    from castarr import letture_diario
    rows = [dict(r) for r in db.conn.execute("SELECT * FROM letture ORDER BY categoria, serie COLLATE NOCASE, ordine, numero")]
    if not rows:
        return []
    comics = [r for r in rows if r["tipo"] == "fumetto"]
    books = [r for r in rows if r["tipo"] == "libro"]
    out = []

    def book(r, perche):
        d = letture.row_dict(r)
        d.pop("trama", None)
        d.update(tipo_scheda="lettura", perche=perche)
        return d

    # --- fumetti, per serie
    series: dict[tuple, list] = {}
    for r in comics:
        series.setdefault((r["categoria"], r["serie"] or "Altro"), []).append(r)
    going, fresh_series, fav_pub = [], [], Counter()
    for (cat, name), lst in series.items():
        read = [x for x in lst if x["letto"]]
        for x in read:
            if x["editore"]:
                fav_pub[x["editore"]] += 1
        if read and len(read) < len(lst):
            last = max(x["aggiunto"] or "" for x in read)
            going.append((last, _series_card(cat, name, lst, f"{len(read)} letti su {len(lst)}")))
    going.sort(key=lambda g: g[0], reverse=True)
    if going:
        out.append({"id": "continua", "titolo": "Serie da continuare", "elementi": [g[1] for g in going[:PER_SEZIONE]]})
    top_pub = [p for p, _ in fav_pub.most_common(5)]
    start = []
    for (cat, name), lst in series.items():
        if any(x["letto"] or x["pagina_letta"] for x in lst) or name == "Altro":
            continue
        pubs = {x["editore"] for x in lst if x["editore"]}
        hit = next((p for p in top_pub if p in pubs), None)
        if hit:
            start.append(_series_card(cat, name, lst, f"di {hit}, che leggi spesso"))
        else:
            fresh_series.append((max(x["aggiunto"] or "" for x in lst), _series_card(cat, name, lst, "arrivata da poco, mai aperta")))
    if start:
        out.append({"id": "inizia", "titolo": "Serie da iniziare, dei tuoi editori", "elementi": start[:PER_SEZIONE]})
    fresh_series.sort(key=lambda g: g[0], reverse=True)
    if fresh_series:
        out.append({"id": "nuove", "titolo": "Serie arrivate da poco", "elementi": [g[1] for g in fresh_series[:PER_SEZIONE]]})
    # mancanti delle serie che stai leggendo (fra i numeri che hai, o fino all'ultima uscita nota)
    missing = []
    for (cat, name), lst in series.items():
        if not any(x["letto"] for x in lst) or name == "Altro":
            continue
        info = letture_diario.series_info(db, cat).get(name) or {}
        m = letture_diario.missing([x["numero"] for x in lst], info.get("totale"))
        if m:
            c = _series_card(cat, name, lst, f"ti mancano {len(m)} numeri")
            c["mancanti"] = m[:30]
            missing.append(c)
    if missing:
        out.append({"id": "mancanti", "titolo": "Ti mancano, nelle serie che leggi", "elementi": missing[:PER_SEZIONE]})

    # --- libri
    if books:
        bseries: dict[tuple, list] = {}
        for r in books:
            if r["serie"]:
                bseries.setdefault((r["categoria"], r["serie"]), []).append(r)
        nxt = []
        for (_cat, name), lst in bseries.items():
            if any(x["letto"] for x in lst):
                todo = [x for x in lst if not x["letto"]]
                if todo:
                    nxt.append(book(todo[0], f"il prossimo di «{name}»"))
        going_books = [book(r, "lo stai leggendo") for r in books if letture_diario.started(r)]
        if going_books or nxt:
            out.append({"id": "libri_continua", "titolo": "Libri da continuare", "elementi": (going_books + nxt)[:PER_SEZIONE]})
        fav = Counter(r["autore"] for r in books if r["autore"] and (r["letto"] or (r["voto"] or 0) >= 7))
        picks = []
        for who, _n in fav.most_common(5):
            picks += [book(r, f"di {who}, che leggi") for r in books if r["autore"] == who and not r["letto"] and not r["pagina_letta"]][:3]
        if picks:
            out.append({"id": "libri_autori", "titolo": "Dei tuoi autori, già in libreria", "elementi": picks[:PER_SEZIONE]})

    # --- collegati a film e serie che hai
    titles = {}
    for table in ("movies", "shows"):
        for m in db.conn.execute(f"SELECT title, title_local FROM {table}"):
            for t in (m["title"], m["title_local"]):
                if t and len(_key(t)) >= 4:
                    titles[_key(t)] = t
    linked, seen = [], set()
    for (cat, name), lst in series.items():
        if _key(name) in titles and not all(x["letto"] for x in lst):
            linked.append(_series_card(cat, name, lst, f"hai anche «{titles[_key(name)]}» da guardare"))
            seen.add(name)
    for r in books:
        if not r["letto"] and r["titolo"] and _key(r["titolo"]) in titles:
            linked.append(book(r, f"hai anche «{titles[_key(r['titolo'])]}» da guardare"))
    if linked:
        out.append({"id": "collegati", "titolo": "Da leggere dopo averli visti", "elementi": linked[:PER_SEZIONE]})
    return out


MY_LISTS = """query { me { user_books(where: {status_id: {_in: [1, 2]}}, order_by: {updated_at: desc}, limit: 60) {
  status_id book { title slug release_year users_count image { url } contributions { author { name } } } } } }"""


def hardcover_lists(db, token: str, post=None) -> list[dict]:
    """Le tue liste di Hardcover: «Sto leggendo» e «Voglio leggerlo». Quelli che hai già portano al libro."""
    from castarr import letture_meta
    post = post or (lambda body: letture_meta._get(letture_meta.HARDCOVER,
                                                   {"Authorization": f"Bearer {token.removeprefix('Bearer ').strip()}",
                                                    "Content-Type": "application/json"}, json.dumps(body).encode()))
    res = post({"query": MY_LISTS})
    if res.get("errors"):
        raise letture_meta.MetaError("Hardcover: " + str(res["errors"][0].get("message"))[:200])
    me = (res.get("data") or {}).get("me")
    me = me[0] if isinstance(me, list) and me else (me or {})
    mine = {_key(r["titolo"]): r for r in map(dict, db.conn.execute("SELECT * FROM letture WHERE tipo = 'libro' AND titolo IS NOT NULL"))}
    sections = {1: [], 2: []}
    for ub in me.get("user_books") or []:
        b = ub.get("book") or {}
        have = mine.get(_key(b.get("title")))
        if have:
            d = letture.row_dict(have)
            d.pop("trama", None)
            d.update(tipo_scheda="lettura", perche="ce l'hai già")
        else:
            img = b.get("image") or {}
            d = {"esterno": True, "titolo": b.get("title"), "anno": b.get("release_year"), "lettori": b.get("users_count"),
                 "autore": ", ".join((c.get("author") or {}).get("name", "") for c in (b.get("contributions") or [])[:2]),
                 "copertina": img.get("url") if isinstance(img, dict) else None,
                 "link": f"https://hardcover.app/books/{b['slug']}" if b.get("slug") else None, "perche": "non ce l'hai"}
        sections.get(ub.get("status_id"), []).append(d)
    out = []
    if sections[2]:
        out.append({"id": "hc_leggendo", "titolo": "Su Hardcover: sto leggendo", "elementi": sections[2][:PER_SEZIONE]})
    if sections[1]:
        out.append({"id": "hc_voglio", "titolo": "Su Hardcover: voglio leggerlo", "elementi": sections[1][:24]})
    return out
