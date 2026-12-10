"""Webhook: Pinakes chiama un indirizzo quando succede qualcosa (es. Home Assistant).

    webhook:
      url: http://192.168.1.10:8123/api/webhook/castarr_xxxx
      eventi: importato, ciclo_vita   (e quelli dei plugin, aggancio «notifiche.eventi»)

Il corpo è JSON:
    {"evento": "importato", "titolo": "The Odyssey", "messaggio": "...", "poster": "...",
     "quando": "2026-11-21T15:30:00Z", "url": "<pannello>/#scheda=film:123", "link": (= url), ...altri dettagli}

"url" e "link" aprono nel pannello la voce dell'evento (la scheda del film o della serie, «File non agganciati», i
problemi, le impostazioni...): nell'automazione di Home Assistant vanno in clickAction (Android) e url (iPhone). L'indirizzo
del pannello è l'impostazione «url_pannello»; se manca, quello con cui hai aperto il pannello l'ultima volta.

Per i film e gli episodi (issue #32) si aggiungono, senza cambiare i campi di prima:
    "tipo": "film|episodio", "film": {titolo, anno, uscita} oppure "serie": {titolo, anno} e
    "episodio": {stagione, numero, titolo, uscita} ("episodi": [...] se sono più d'uno),
    "catalogo", "scaffali" (gli scaffali del titolo, issue #60), "link" (= url: apre la scheda del titolo nel pannello),
    "destinatari": a chi mandare la notifica, dalla mappa catalogo/scaffale → destinatario delle impostazioni
    (es. «Anime = notify.mobile_app_telefono»; «* = ...» vale per tutti). Un solo messaggio per evento,
    con tutti i destinatari: l'automazione di Home Assistant li scorre.
Per serie e cartoni (issue #76) "puntata" dice numero e titolo in una riga («S01E03 «Il terzo»», o «S01E03–E05 (3
puntate)»), e la stessa riga entra nel messaggio («Dragon Ball S01E03 «Il terzo» è in libreria»): così la notifica
push sul telefono, che mostra titolo e messaggio, la riporta senza cambiare l'automazione.
Restano anche "scaffale" (= catalogo) e "tag" (= scaffali), i nomi di prima del #60, per le automazioni già scritte.

L'invio è in un thread a parte con timeout breve: un webhook lento o spento non ferma Pinakes.
"""

from __future__ import annotations

import json
import threading
import urllib.request

from castarr.db import now_iso

EVENTI = {
    "importato": "Arrivato in libreria",
    "ciclo_vita": "Archiviato o eliminato dopo la visione",
    "plugin_aggiornabili": "Versione nuova di un plugin installato",
    "file_sciolti": "Video nuovi non agganciati nelle cartelle dei cataloghi",
}


def events() -> dict:
    """Gli eventi di Pinakes più quelli dei plugin (aggancio «notifiche.eventi»: fn() -> {evento: descrizione})."""
    from castarr.plugins import REG
    out = dict(EVENTI)
    for fn in REG.hooks("notifiche.eventi"):
        out.update(fn() or {})
    return out


def enabled(settings) -> list[str]:
    hook = settings.webhook or {}
    if not hook.get("url"):
        return []
    raw = hook.get("eventi")
    every = events()
    if not raw:
        return list(every)
    if isinstance(raw, str):
        raw = raw.split(",")
    return [e.strip() for e in raw if e.strip() in every]


URL_VISTO: str | None = None   # l'indirizzo con cui si è aperto il pannello: il ripiego se manca «url_pannello» (#86)


def panel_url(settings) -> str | None:
    """Da dove si apre Pinakes: l'impostazione, o l'ultimo indirizzo con cui hai aperto il pannello."""
    return ((getattr(settings, "url_pannello", None) or URL_VISTO or "").rstrip("/")) or None


def send(settings, evento: str, titolo: str, messaggio: str, wait: bool = False, **extra) -> dict | None:
    """Manda l'evento se è attivo. wait=True (prova dal pannello) aspetta e ritorna l'esito."""
    if evento not in enabled(settings) and not wait:
        return None
    url = (settings.webhook or {}).get("url")
    if not url:
        return {"ok": False, "messaggio": "nessun indirizzo configurato"}
    base = panel_url(settings)
    link = extra.pop("link", None)   # es. "scheda=film:123" o "problemi": ogni evento porta alla sua voce (#86)
    ep = extra.get("episodio")
    if link and link.startswith("scheda=serie:") and isinstance(ep, dict) and ep.get("stagione") is not None \
            and ep.get("numero") is not None:      # la puntata: la scheda si apre su quella stagione e la mostra
        link = f"{link}:s{ep['stagione']}e{ep['numero']}"
    url_full = f"{base}/#{link}" if base and link else base
    line = puntata(extra)
    if line:
        extra = {**extra, "puntata": line}
        messaggio = with_episode(messaggio, line, (extra.get("serie") or {}).get("titolo"))
    payload = {"evento": evento, "descrizione": events().get(evento, evento), "titolo": titolo,
               "messaggio": messaggio, "quando": now_iso(), "url": url_full, **extra}
    payload["link"] = url_full                # il link al tocco della notifica (= url; issue #32, #86)
    body = json.dumps(payload).encode()
    result: dict = {}

    def post():
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                result.update(ok=200 <= r.status < 300, messaggio=f"risposta {r.status}")
        except Exception as e:  # noqa: BLE001 - un webhook che non risponde non ferma Pinakes
            result.update(ok=False, messaggio=str(e))

    if wait:
        post()
        return result
    threading.Thread(target=post, daemon=True, name="castarr-webhook").start()
    return None


def _code(e: dict) -> str:
    return f"S{int(e['stagione']):02d}E{int(e['numero']):02d}"


def puntata(extra: dict) -> str | None:
    """Numero e titolo della puntata (o delle puntate) in una riga, dai dati di details()."""
    eps = extra.get("episodi") or ([extra["episodio"]] if extra.get("episodio") else [])
    eps = [e for e in eps if e.get("stagione") is not None and e.get("numero") is not None]
    if not eps:
        return None
    if len(eps) == 1:
        e = eps[0]
        return _code(e) + (f" «{e['titolo']}»" if e.get("titolo") else "")
    first, last = eps[0], eps[-1]
    nums = [e["numero"] for e in eps]
    if all(e["stagione"] == first["stagione"] for e in eps) and nums == list(range(nums[0], nums[0] + len(nums))):
        return f"{_code(first)}–E{int(last['numero']):02d} ({len(eps)} puntate)"
    return f"{len(eps)} puntate: " + ", ".join(_code(e) for e in eps[:6]) + ("…" if len(eps) > 6 else "")


def with_episode(messaggio: str, line: str, serie: str | None) -> str:
    """Il messaggio con la puntata: accanto al codice se c'è già (es. «Dragon Ball S01E03»), se no dopo il titolo della
    serie, se no in testa."""
    code = line.split(" ", 1)[0].split("–", 1)[0]
    if line in messaggio:
        return messaggio
    if code.startswith("S") and code in messaggio:
        return messaggio.replace(code, line, 1) if line.startswith(code + " «") else messaggio
    if serie and serie in messaggio:
        return messaggio.replace(serie, f"{serie} {line}", 1)
    return f"{line} · {messaggio}"


def recipients(settings, shelf: str | None, tags: list[str]) -> list[str]:
    """I destinatari della notifica: catalogo e scaffali del titolo nella mappa, più quello per tutti («*»)."""
    m = getattr(settings, "webhook_destinazioni", None) or {}
    low = {str(k).strip().lower(): v for k, v in m.items()}
    out: list[str] = []
    for key in [shelf or "", *tags, "*"]:
        for v in str(low.get(key.strip().lower()) or "").split(","):
            if v.strip() and v.strip() not in out:
                out.append(v.strip())
    return out


def details(db, settings, movie_id: int | None = None, show_id: int | None = None,
            episode_ids: list[int] | None = None) -> dict:
    """I dati della puntata o del film per il corpo del webhook (issue #32)."""
    from castarr import categories, scaffali
    if movie_id:
        row = db.movie(movie_id)
        if row is None:
            return {}
        tipo, rid = "film", movie_id
        out: dict = {"tipo": "film", "film": {"titolo": row["title_local"] or row["title"], "titolo_originale": row["title"],
                                              "anno": row["year"], "uscita": row["released"]}}
    elif show_id:
        row = db.show(show_id)
        if row is None:
            return {}
        tipo, rid = "serie", show_id
        out = {"tipo": "episodio" if episode_ids else "serie",
               "serie": {"titolo": row["title_local"] or row["title"], "titolo_originale": row["title"], "anno": row["year"]}}
        eps = []
        for eid in episode_ids or []:
            e = db.conn.execute("SELECT season, number, title, first_aired FROM episodes WHERE id = ?", (eid,)).fetchone()
            if e is not None:
                eps.append({"stagione": e["season"], "numero": e["number"], "titolo": e["title"], "uscita": e["first_aired"]})
        eps.sort(key=lambda x: (x["stagione"], x["numero"]))
        if eps:
            out["episodio"] = eps[0]
            if len(eps) > 1:
                out["episodi"] = eps
    else:
        return {}
    cat = categories.of(settings, tipo, row)[0]
    tags = scaffali.di(db, tipo).get(str(rid), [])
    out.update(catalogo=cat["nome"] if cat else None, scaffali=tags, scaffale=cat["nome"] if cat else None, tag=tags, poster=row["poster"],
               destinatari=recipients(settings, cat["nome"] if cat else None, tags))
    return out
