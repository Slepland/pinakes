"""Profili per il player integrato (issue #20): i «visti», la posizione di ripresa e la protezione per i bambini.

Issue #56: non si sceglie più «chi guarda». Il profilo è quello dell'utente con cui sei entrato: Pinakes lo crea
da solo al primo accesso (o abbina il profilo di casa che aveva già lo stesso nome) e lo lega all'utente. Se è
di un bambino (e fino a che età) lo decide chi gestisce gli utenti, nella scheda dell'utente. Chi entra con la
chiave API, la password da amministratore o il pannello aperto non ha profilo: tutto va come prima.

- Ogni profilo ha un nome, se è di un bambino e, per i bambini, l'età massima dei titoli (fascia d'età
  dei dati: G, PG-13, TV-MA, VM14...). I titoli senza fascia d'età sono bloccati ai bambini,
  salvo che il profilo li permetta.
- Il profilo lo decide il server dall'utente: il pannello non lo manda e non lo può cambiare.
- Posizione di riproduzione e «visti» sono per profilo; il «visto» vale anche per le regole dopo la visione
  (archivia, elimina).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

KEY = "profili"

# fascia d'età → anni (USA per film e TV, Italia, e le forme «14+»)
_AGES = {
    "G": 0, "TV-Y": 0, "TV-G": 0, "T": 0, "E": 0, "U": 0,
    "TV-Y7": 7, "TV-Y7-FV": 7,
    "PG": 10, "TV-PG": 10,
    "PG-13": 13, "TV-14": 14, "VM14": 14,
    "R": 17, "TV-MA": 17,
    "NC-17": 18, "VM18": 18, "X": 18,
}
ETA_SCELTE = [0, 7, 10, 13, 14, 17]


class ProfiloError(ValueError):
    pass


def age_of(cert: str | None) -> int | None:
    """Gli anni minimi di una fascia d'età; None se non c'è o non si capisce."""
    c = (cert or "").strip().upper()
    if not c:
        return None
    if c in _AGES:
        return _AGES[c]
    m = re.fullmatch(r"(?:VM\s*)?(\d{1,2})\s*\+?", c)
    return int(m.group(1)) if m else None


def allowed(profile: dict | None, cert: str | None) -> bool:
    if not profile or not profile.get("bambino"):
        return True
    age = age_of(cert)
    if age is None:
        return bool(profile.get("senza_fascia"))
    return age <= int(profile.get("eta_max") or 0)


# ------------------------------------------------------------------ elenco

def _all(db) -> list[dict]:
    return list(db.get_json(KEY) or [])


def _hash(pin: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 50_000).hex()


def public(p: dict) -> dict:
    return {"id": p["id"], "nome": p["nome"], "bambino": bool(p.get("bambino")), "eta_max": int(p.get("eta_max") or 0),
            "senza_fascia": bool(p.get("senza_fascia")), "colore": p.get("colore") or "", "pin": bool(p.get("pin_hash"))}


def elenco(db) -> list[dict]:
    return [public(p) for p in _all(db)]


def get(db, pid) -> dict | None:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    return next((p for p in _all(db) if p["id"] == pid), None)


def save(db, data: dict, pid: int | None = None) -> dict:
    items = _all(db)
    cur = next((p for p in items if p["id"] == pid), None) if pid is not None else None
    if pid is not None and cur is None:
        raise ProfiloError("profilo sconosciuto")
    nome = str(data.get("nome", cur["nome"] if cur else "")).strip()[:40]
    if not nome:
        raise ProfiloError("serve un nome")
    if any(p["nome"].lower() == nome.lower() and p is not cur for p in items):
        raise ProfiloError(f"c'è già un profilo «{nome}»")
    p = cur or {"id": max((x["id"] for x in items), default=0) + 1}
    p["nome"] = nome
    for k in ("bambino", "senza_fascia"):
        if k in data:
            p[k] = bool(data[k])
    if "eta_max" in data:
        eta = int(data.get("eta_max") or 0)
        if not 0 <= eta <= 18:
            raise ProfiloError("l'età massima va da 0 a 18")
        p["eta_max"] = eta
    if "colore" in data:
        p["colore"] = str(data.get("colore") or "")[:20]
    if "pin" in data:                              # "" o None = toglie il PIN
        pin = str(data.get("pin") or "").strip()
        if pin and not re.fullmatch(r"\d{4,8}", pin):
            raise ProfiloError("il PIN è di 4-8 cifre")
        if pin:
            p["pin_salt"] = secrets.token_hex(8)
            p["pin_hash"] = _hash(pin, p["pin_salt"])
        else:
            p.pop("pin_hash", None)
            p.pop("pin_salt", None)
    if cur is None:
        items.append(p)
    db.set_json(KEY, items)
    return public(p)


def delete(db, pid: int) -> dict:
    items = _all(db)
    if not any(p["id"] == pid for p in items):
        raise ProfiloError("profilo sconosciuto")
    db.set_json(KEY, [p for p in items if p["id"] != pid])
    db.conn.execute("DELETE FROM visti_profilo WHERE profilo = ?", (pid,))
    pos = db.get_json("riproduzione") or {}
    db.set_json("riproduzione", {k: v for k, v in pos.items() if not k.startswith(f"p{pid}:")})
    db.commit()
    return {"eliminato": pid}


# ------------------------------------------------------------------ ingresso (firma)

def _sign(key: str, pid: int) -> str:
    return hmac.new(key.encode(), f"profilo:{pid}".encode(), hashlib.sha256).hexdigest()[:24]


def enter(db, key: str, pid: int, pin: str | None) -> dict:
    p = get(db, pid)
    if p is None:
        raise ProfiloError("profilo sconosciuto")
    if p.get("pin_hash"):
        if not pin or not hmac.compare_digest(_hash(str(pin), p["pin_salt"]), p["pin_hash"]):
            time.sleep(0.5)                         # niente tentativi a raffica
            raise ProfiloError("PIN sbagliato")
    return {"profilo": public(p), "token": f"{p['id']}.{_sign(key, p['id'])}"}


def for_user(db, user: dict | None) -> dict | None:
    """Il profilo dell'utente (issue #56): quello legato a lui, o il profilo di casa con lo stesso nome (che da
    quel momento è suo), o uno nuovo con il suo nome. None per chi non è un utente (chiave API, amministratore)."""
    if not user or user.get("id") is None:
        return None
    items = _all(db)
    uid = user["id"]
    p = next((x for x in items if x.get("utente") == uid), None)
    if p is not None:
        return p
    p = next((x for x in items if x.get("utente") is None and x["nome"].lower() == str(user.get("nome") or "").lower()), None)
    if p is None:
        nome, n = str(user.get("nome") or f"utente {uid}")[:40], 2
        while any(x["nome"].lower() == nome.lower() for x in items):
            nome, n = f"{str(user.get('nome'))[:36]} ({n})", n + 1
        p = {"id": max((x["id"] for x in items), default=0) + 1, "nome": nome}
        items.append(p)
    p["utente"] = uid
    db.set_json(KEY, items)
    return p


def of_user(db, uid: int) -> dict | None:
    """Il profilo già legato all'utente, senza crearlo."""
    return next((x for x in _all(db) if x.get("utente") == uid), None)


def kid_settings(p: dict | None) -> dict:
    p = p or {}
    return {"bambino": bool(p.get("bambino")), "eta_max": int(p.get("eta_max") or 0), "senza_fascia": bool(p.get("senza_fascia"))}


def set_kid(db, user: dict, data: dict) -> dict:
    """Bambino sì/no, età massima e titoli senza fascia, dalla scheda dell'utente."""
    p = for_user(db, user)
    save(db, {k: data[k] for k in ("bambino", "eta_max", "senza_fascia") if k in data}, p["id"])
    return kid_settings(get(db, p["id"]))


def forget_user(db, uid: int) -> None:
    """Utente eliminato: via anche il suo profilo, con i suoi visti e le posizioni."""
    p = of_user(db, uid)
    if p is not None:
        delete(db, p["id"])


def token(key: str, pid: int) -> str:
    return f"{pid}.{_sign(key, pid)}"


def from_token(db, key: str, token: str | None) -> dict | None:
    """Il profilo dal token del pannello; None se non c'è o non vale (= nessun profilo)."""
    if not token or "." not in token:
        return None
    pid, sig = token.split(".", 1)
    if not pid.isdigit() or not hmac.compare_digest(_sign(key, int(pid)), sig):
        return None
    return get(db, int(pid))


# ------------------------------------------------------------------ visti per profilo

def mark(db, pid: int, tipo: str, rid: int, when: str) -> None:
    db.conn.execute("INSERT OR REPLACE INTO visti_profilo(profilo, tipo, rid, quando) VALUES(?, ?, ?, ?)",
                    (pid, tipo, rid, when))
    db.commit()


def watched(db, pid: int, tipo: str) -> dict[int, str]:
    return {r["rid"]: r["quando"] for r in db.conn.execute(
        "SELECT rid, quando FROM visti_profilo WHERE profilo = ? AND tipo = ?", (pid, tipo))}


def certification(db, tipo: str, rid: int) -> str | None:
    if tipo == "film":
        r = db.conn.execute("SELECT certification FROM movies WHERE id = ?", (rid,)).fetchone()
    elif tipo == "episodio":
        r = db.conn.execute("SELECT s.certification FROM episodes e JOIN shows s ON s.id = e.show_id WHERE e.id = ?",
                            (rid,)).fetchone()
    elif tipo == "serie":
        r = db.conn.execute("SELECT certification FROM shows WHERE id = ?", (rid,)).fetchone()
    else:
        return None
    return r[0] if r else None
