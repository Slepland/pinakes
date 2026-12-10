"""Il calendario fuori da Pinakes (#81): come file, da abbonarsi con un link, o in Google Calendar, aggiornato.

Tre modi, con le stesse uscite (episodi delle serie seguite e film seguiti, da PASSATI giorni fa a FUTURI giorni
avanti), ognuna con il link alla sua voce nel pannello:

- **File .ics**: da importare una volta (Google Calendar → Impostazioni → Importa). Non si aggiorna.
- **Link di abbonamento** (`/calendario.ics?chiave=...`): Google, Apple o Outlook lo rileggono da soli. La chiave è
  segreta e si cambia dal pannello (il link vecchio smette di funzionare). Google lo legge dai suoi server: funziona
  solo se Pinakes si raggiunge da internet (e senza login davanti a quel percorso); dal telefono di casa basta la rete
  di casa.
- **Google Calendar**: con un account Google collegato (lo stesso client OAuth di Gmail, con il permesso per i soli
  calendari creati da Pinakes) Pinakes crea il calendario «Pinakes» e a ogni giro del ciclo lo allinea: aggiunge le
  uscite nuove, cambia quelle cambiate, toglie quelle che non ci sono più (serie non più seguita). Le uscite passate
  restano. Niente da esporre su internet.

Stato in kv «calendario_collegato»: {chiave, google: {account, calendario, eventi: {id: [hash, giorno]}, ultimo,
errore}}.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import urllib.parse
from datetime import UTC, date, datetime, timedelta

from castarr import library

KV = "calendario_collegato"
PASSATI, FUTURI = 7, 120
API = "https://www.googleapis.com/calendar/v3"


class CalendarioError(RuntimeError):
    pass


def _state(db) -> dict:
    d = db.get_json(KV) or {}
    d.setdefault("google", {})
    return d


def _today() -> date:
    return datetime.now(UTC).astimezone().date()


def entries(db, today: date | None = None) -> list:
    today = today or _today()
    return library.calendar(db, today - timedelta(days=PASSATI), today + timedelta(days=FUTURI))


def link(settings, c) -> str | None:
    """L'indirizzo della voce nel pannello (come nelle notifiche, #86)."""
    from castarr import notify
    base = notify.panel_url(settings)
    if not base:
        return None
    if c.kind == "movie":
        return f"{base}/#scheda=film:{c.id}"
    return None if c.show_id is None else f"{base}/#scheda=serie:{c.show_id}:s{c.season}e{c.number}"


def ics(db, settings, today: date | None = None) -> str:
    return library.to_ical(entries(db, today), link=lambda c: link(settings, c))


# ------------------------------------------------------------------ link di abbonamento

def key(db, new: bool = False) -> str:
    d = _state(db)
    if new or not d.get("chiave"):
        d["chiave"] = secrets.token_urlsafe(24)
        db.set_json(KV, d)
    return d["chiave"]


def key_ok(db, given: str | None) -> bool:
    k = _state(db).get("chiave")
    return bool(k and given and secrets.compare_digest(k, given))


# ------------------------------------------------------------------ Google Calendar

def event_id(c) -> str:
    """Id dell'evento su Google (base32hex: a-v e 0-9, almeno 5 caratteri), stabile per la stessa uscita."""
    return f"pnk{'m' if c.kind == 'movie' else 'e'}{'n' if c.id < 0 else ''}{abs(c.id)}"


def event_body(settings, c) -> dict:
    url = link(settings, c)
    body = {"summary": c.label, "description": ("Già su disco" if c.has_file else "Non ancora su disco") + (f"\n{url}" if url else ""),
            "transparency": "transparent"}
    if url:
        body["source"] = {"title": "Pinakes", "url": url}
    if isinstance(c.when, datetime):
        start = c.when.astimezone()
        body["start"] = {"dateTime": start.isoformat()}
        body["end"] = {"dateTime": (start + timedelta(hours=1)).isoformat()}
    else:
        body["start"] = {"date": c.when.isoformat()}
        body["end"] = {"date": (c.when + timedelta(days=1)).isoformat()}
    return body


def status(db) -> dict:
    g = _state(db)["google"]
    return {"account": g.get("account"), "calendario": bool(g.get("calendario")), "eventi": len(g.get("eventi") or {}),
            "ultimo": g.get("ultimo"), "errore": g.get("errore")}


def connect(db, email: str | None) -> dict:
    """Sceglie l'account Google su cui tenere il calendario (None = smette; il calendario su Google resta)."""
    from castarr import gmail
    d = _state(db)
    if email and email not in gmail.accounts(db):
        raise CalendarioError(f"l'account {email} non è collegato a Pinakes")
    if email and not gmail.has_calendar(db, email):
        raise CalendarioError(f"{email} non ha dato il permesso per il calendario: ricollegalo con «Collega Google Calendar»")
    if (d["google"].get("account") or None) != (email or None):
        d["google"] = {"account": email} if email else {}
    db.set_json(KV, d)
    return status(db)


def _call(token: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    from castarr import gmail
    data = json.dumps(body).encode() if body is not None else None
    st, raw = gmail.HTTP(method, API + path, data, {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        out = {}
    return st, out if isinstance(out, dict) else {}


def _google_error(st: int, out: dict) -> str:
    err = out.get("error") or {}
    msg = err.get("message") if isinstance(err, dict) else str(err)
    reasons = {e.get("reason") for e in (err.get("errors") or [])} if isinstance(err, dict) else set()
    if "accessNotConfigured" in reasons or "SERVICE_DISABLED" in json.dumps(out):
        return "nel progetto Google va abilitata la «Google Calendar API» (Google Cloud → API e servizi → Libreria)"
    if st in (401, 403) and ("insufficient" in (msg or "").lower() or "insufficientPermissions" in reasons):
        return "manca il permesso per il calendario: ricollega l'account con «Collega Google Calendar»"
    return f"Google Calendar: {msg or st}"


def sync_google(db, settings, today: date | None = None) -> dict | None:
    """Allinea il calendario «Pinakes» su Google. None se non è collegato."""
    from castarr import gmail
    from castarr.db import now_iso
    d = _state(db)
    g = d["google"]
    if not g.get("account"):
        return None
    out = {"aggiunti": 0, "cambiati": 0, "tolti": 0}
    try:
        token = gmail.access_token(db, settings, g["account"])
        cal = g.get("calendario")
        if not cal:
            st, r = _call(token, "POST", "/calendars", {"summary": "Pinakes", "description": "Uscite di serie e film seguiti in Pinakes"})
            if st not in (200, 201) or not r.get("id"):
                raise CalendarioError(_google_error(st, r))
            cal = g["calendario"] = r["id"]
            g["eventi"] = {}
        known: dict = g.setdefault("eventi", {})
        today = today or _today()
        lo = today - timedelta(days=PASSATI)
        want = {event_id(c): (c, event_body(settings, c)) for c in entries(db, today)}
        q = urllib.parse.quote(cal, safe="")
        for eid, (c, body) in want.items():
            h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
            if (known.get(eid) or [None])[0] == h:
                continue
            st, r = _call(token, "PUT", f"/calendars/{q}/events/{eid}", body)
            if st == 404:
                if eid in known:                    # cancellato da Google: lo si rimette
                    known.pop(eid)
                st, r = _call(token, "POST", f"/calendars/{q}/events", {**body, "id": eid})
                if st == 404:                       # il calendario non c'è più (tolto a mano): si ricrea al giro dopo
                    g.pop("calendario", None)
                    g["eventi"] = {}
                    raise CalendarioError("il calendario «Pinakes» su Google non c'è più: lo ricreo al prossimo giro")
                if st == 409:                       # c'era già (es. dopo un ripristino): si aggiorna
                    st, r = _call(token, "PUT", f"/calendars/{q}/events/{eid}", body)
                    out["cambiati"] += 1
                else:
                    out["aggiunti"] += 1
            elif st in (200, 201):
                out["cambiati" if eid in known else "aggiunti"] += 1
            if st not in (200, 201):
                raise CalendarioError(_google_error(st, r))
            known[eid] = [h, c.day.isoformat()]
        for eid in [e for e in known if e not in want]:
            day = known[eid][1] if isinstance(known[eid], list) and len(known[eid]) > 1 else None
            if day and day < lo.isoformat():        # uscita passata: resta su Google, Pinakes la dimentica
                known.pop(eid)
                continue
            st, r = _call(token, "DELETE", f"/calendars/{q}/events/{eid}")
            if st not in (200, 204, 404, 410):
                raise CalendarioError(_google_error(st, r))
            known.pop(eid)
            out["tolti"] += 1
        g["errore"] = None
    except (CalendarioError, gmail.GmailError) as e:
        g["errore"] = str(e)
        out["errore"] = str(e)
    g["ultimo"] = now_iso()
    db.set_json(KV, d)
    return out
