"""Utenti del pannello con i loro permessi.

Prima c'era una sola password per tutti (castarr/auth.py): resta, ed entra come amministratore. In più si possono
creare utenti con nome, password e permessi:
- guarda: guardare in diretta (player e Chromecast);
- salva: salvare sul dispositivo i file dei film e degli episodi;
- aggiungi: aggiungere serie e film e seguirli;
- utenti: gestire gli utenti (anche chi è un bambino: vede solo i titoli della sua età, issue #56);
- amministra: impostazioni e tutto il resto (comprende tutti gli altri).
Chiunque entra può sfogliare la libreria e leggere fumetti e libri.

Senza password e senza utenti il pannello resta aperto a tutti, come prima. La chiave API (plugin,
script) vale come amministratore.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

KEY = "utenti"
PERMESSI = {
    "guarda": "Guardare in diretta",
    "salva": "Salvare i file sul dispositivo",
    "aggiungi": "Aggiungere serie e film",
    "utenti": "Gestire gli utenti",
    "amministra": "Amministratore (impostazioni e tutto il resto)",
}
TUTTI = list(PERMESSI)
_ITER = 200_000


class UtentiError(ValueError):
    pass


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITER).hex()


def _all(db) -> list[dict]:
    return list(db.get_json(KEY) or [])


def any_users(db) -> bool:
    return bool(_all(db))


def public(u: dict) -> dict:
    return {"id": u["id"], "nome": u["nome"], "permessi": permissions(u), "creato": u.get("creato"),
            "esterno": bool(u.get("esterno")), "ultimo_accesso": u.get("ultimo_accesso"), "email": u.get("email") or ""}


def permissions(u: dict | None) -> list[str]:
    """None = amministratore (vecchia password, chiave API, pannello aperto)."""
    if u is None:
        return TUTTI
    p = [x for x in u.get("permessi") or [] if x in PERMESSI]
    return TUTTI if "amministra" in p else p


def can(u: dict | None, perm: str) -> bool:
    return perm in permissions(u)


def elenco(db) -> list[dict]:
    return [public(u) for u in _all(db)]


def get(db, uid) -> dict | None:
    return next((u for u in _all(db) if u["id"] == uid), None)


def _admins_left(items: list[dict]) -> int:
    return sum(1 for u in items if "amministra" in (u.get("permessi") or []) or "utenti" in (u.get("permessi") or []))


def save(db, data: dict, uid: int | None = None, protected_by_password: bool = False) -> dict:
    items = _all(db)
    cur = next((u for u in items if u["id"] == uid), None) if uid is not None else None
    if uid is not None and cur is None:
        raise UtentiError("utente sconosciuto")
    nome = str(data.get("nome", cur["nome"] if cur else "")).strip()
    if not re.fullmatch(r"[\w.\-+@ ]{2,64}", nome):
        raise UtentiError("nome: da 2 a 64 caratteri (lettere, numeri, spazi, . - _ @ +)")
    if any(u["nome"].lower() == nome.lower() and u is not cur for u in items):
        raise UtentiError(f"c'è già un utente «{nome}»")
    u = cur if cur is not None else {"id": max((x["id"] for x in items), default=0) + 1, "creato": time.strftime("%Y-%m-%d")}
    u["nome"] = nome
    if "email" in data:                    # la Gmail con cui entra da fuori: abbina il login Google a questo utente
        mail = str(data.get("email") or "").strip().lower()
        if mail and not _EMAIL.match(mail):
            raise UtentiError("email non valida")
        if mail and any(x is not cur and u is not x and (x.get("email") == mail or x["nome"].lower() == mail) for x in items):
            raise UtentiError(f"l'email {mail} è già abbinata a un altro utente")
        if mail:
            u["email"] = mail
        else:
            u.pop("email", None)
    if "permessi" in data:
        u["permessi"] = [p for p in dict.fromkeys(data.get("permessi") or []) if p in PERMESSI]
    pw = data.get("password")
    if pw:
        if len(str(pw)) < 6:
            raise UtentiError("la password deve avere almeno 6 caratteri")
        u["salt"] = secrets.token_hex(16)
        u["hash"] = _hash(str(pw), u["salt"])
    elif cur is None and not data.get("esterno"):
        raise UtentiError("serve una password")
    if cur is None:
        items.append(u)
    if not protected_by_password and not _admins_left(items):
        raise UtentiError("deve restare almeno un utente che gestisce gli utenti (o la password da amministratore)")
    db.set_json(KEY, items)
    return public(u)


def delete(db, uid: int, protected_by_password: bool = False) -> dict:
    items = _all(db)
    left = [u for u in items if u["id"] != uid]
    if len(left) == len(items):
        raise UtentiError("utente sconosciuto")
    if left and not protected_by_password and not _admins_left(left):
        raise UtentiError("deve restare almeno un utente che gestisce gli utenti (o la password da amministratore)")
    db.set_json(KEY, left)
    return {"eliminato": uid}


def login(db, nome: str, password: str) -> dict | None:
    """Entra con il nome o con l'email dell'utente (issue #50)."""
    who = str(nome or "").strip().lower()
    u = next((x for x in _all(db) if x["nome"].lower() == who), None) \
        or next((x for x in _all(db) if who and (x.get("email") or "").lower() == who), None)
    if u is None or not u.get("hash"):
        _hash(password or "x", "00" * 16)          # stesso tempo anche se l'utente non c'è
        return None
    return u if hmac.compare_digest(_hash(str(password or ""), u["salt"]), u["hash"]) else None


# ------------------------------------------------------------------ cosa serve per ogni richiesta

def required(method: str, parts: list[str], data: dict | None = None) -> str | None:
    """Il permesso che serve a una richiesta dell'API (parts = dopo /api/v1). None = basta essere entrati."""
    name, rest = (parts[0] if parts else ""), parts[1:]
    if name in ("accesso", "io"):          # io: le cose tue (il tuo account Trakt per i visti)
        return None
    if name == "trakt" and rest == ["visti"]:
        return "amministra"
    if name == "utenti":
        return "utenti"
    if name == "calendario" and parts[1:]:     # #81: il calendario fuori (link segreto, Google): chi amministra
        return "amministra"
    if name == "gioca":
        if rest[2:] == ["link"]:
            return "salva"
        return "guarda"
    if name == "profili":
        return None if method == "GET" or rest[-1:] == ["entra"] else "utenti"
    from castarr.plugins import REG
    if name in REG.routes:                  # le rotte dei plugin: il permesso lo dice il plugin (di base: amministra)
        perm = REG.route_perms.get(name, {})
        return perm.get("lettura", "amministra") if method == "GET" else perm.get("scrittura", "amministra")
    if name == "plugin" and method == "GET" and rest == ["pannello"]:
        return None                         # la parte di pannello dei plugin: per tutti quelli entrati
    if name == "serie" and rest[1:] == ["film"]:    # collegare speciali ed episodi ai film della libreria
        return "amministra"
    if method == "GET":
        if name in ("impostazioni", "configurazione", "client", "gmail", "agenti", "backup", "pulizia", "alberatura",
                    "plugin", "grafana"):
            return "amministra"
        return None
    # modifiche
    if name in ("richieste", "monitora") and method == "POST":
        return "aggiungi"
    if name == "titolo" and rest == ["aggiungi"]:
        return "aggiungi"
    if name == "serie" and rest[1:] == ["visto"]:
        return "guarda"
    if name == "continua" and not rest:        # le azioni rapide della Home: visto, serie vista, togli
        return "guarda"
    if name == "letture" and rest == ["cerca"] and method == "POST":       # cercare un fumetto o un libro (issue #41)
        return "aggiungi"
    if name == "letture" and rest == ["continua"]:        # «Continua a leggere»: segna letto o togli, come leggere
        return None
    if name == "letture" and len(rest) >= 1 and rest[0].isdigit() and method in ("POST", "DELETE"):
        # leggere: pagina, letto, voto e segnalibri
        if rest[1:] in ([], ["segnalibri"], ["segnalibro"]) and set((data or {})) <= {"pagina", "letto", "voto", "nota", "togli"}:
            return None
    return "amministra"


# ------------------------------------------------------------------ accesso da fuori (plugin «accesso-proxy», #53)

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")


def ensure_external(db, email: str) -> dict:
    """Per chi entra dal proxy (il plugin dà l'email): l'utente abbinato a questa email (campo «email» dell'utente, o nome uguale all'email); se non c'è, al primo
    accesso si crea, senza nessun permesso."""
    items = _all(db)
    u = next((x for x in items if x.get("email") == email), None) or next((x for x in items if x["nome"].lower() == email), None)
    today = time.strftime("%Y-%m-%d")
    if u is None:
        u = {"id": max((x["id"] for x in items), default=0) + 1, "nome": email, "permessi": [], "esterno": True,
             "creato": today, "ultimo_accesso": today}
        items.append(u)
        db.set_json(KEY, items)
    elif u.get("ultimo_accesso") != today:
        u["ultimo_accesso"] = today
        db.set_json(KEY, items)
    return u


def from_outside(headers: dict) -> bool:
    """La richiesta arriva da internet: indirizzo pubblico, oppure un proxy (Cloudflare, nginx...) dice che il
    client vero è pubblico. Serve a non far creare il primo utente (l'amministratore) da fuori (issue #33)."""
    import ipaddress

    def public(a: str) -> bool:
        try:
            ip = ipaddress.ip_address(a.strip())
        except ValueError:
            return False
        return not (ip.is_private or ip.is_loopback or ip.is_link_local)
    if public(headers.get("x-castarr-remoto", "")):
        return True
    fwd = [headers.get("cf-connecting-ip", ""), headers.get("x-real-ip", "")] + (headers.get("x-forwarded-for", "") or "").split(",")
    return any(public(x) for x in fwd if x.strip())
