"""Copertine di fumetti e libri scelte da te (issue #10).

- pagina: quale pagina del fumetto fa da copertina (kv «letture:copertine» {id: {"pagina": n}}).
- da indirizzo: un'immagine presa da un URL, salvata in <config>/copertine/<id>.jpg ({"file": true}).
- pagine-banner: le pagine pubblicitarie dei gruppi di scan si bloccano per impronta (SHA-1 dell'immagine):
  non diventano copertina in nessun albo; si salta alla pagina dopo. Elenco in kv «letture:banner».

La copertina rimpicciolita resta in cache (letture.cover); quando cambia una scelta si toglie dalla cache.
"""

from __future__ import annotations

import hashlib
import ipaddress
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from castarr import letture

SCELTE = "letture:copertine"
BANNER = "letture:banner"
MAX_IMAGE = 15 * 1024 * 1024
FIRST_PAGES = 6                   # le pagine-banner si saltano fra le prime pagine


def own_dir(settings) -> Path:
    return Path(settings.database).resolve().parent / "copertine"


def cache_dir(settings) -> Path:
    return Path(settings.database).resolve().parent / "cache" / "letture"


def choice(db, lid: int) -> dict:
    return (db.get_json(SCELTE) or {}).get(str(lid), {})


def _set_choice(db, settings, lid: int, value: dict | None) -> None:
    data = db.get_json(SCELTE) or {}
    if value:
        data[str(lid)] = value
    else:
        data.pop(str(lid), None)
    db.set_json(SCELTE, data)
    forget(settings, lid)


def forget(settings, lid: int) -> None:
    for f in cache_dir(settings).glob(f"{lid}-*"):
        try:
            f.unlink()
        except OSError:
            pass


def banned(db) -> dict:
    return {b["impronta"]: b for b in db.get_json(BANNER) or []}


def digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def raw_cover(db, settings, row) -> bytes | None:
    """L'immagine da usare come copertina, a grandezza piena, secondo le scelte."""
    c = choice(db, row["id"])
    if c.get("file"):
        f = own_dir(settings) / f"{row['id']}.jpg"
        if f.is_file():
            return f.read_bytes()
    path = Path(row["path"])
    ext = path.suffix.lower()
    if ext in (".epub", ".pdf") and not c.get("pagina"):
        return letture.cover_bytes(path)
    if ext == ".pdf":
        return letture.pdf_page(path, int(c.get("pagina") or 0) + 1, 900)
    pages = letture.pages_of(letture._archive_names(path))
    if not pages:
        return letture.cover_bytes(path)
    if c.get("pagina") is not None and 0 <= int(c["pagina"]) < len(pages):
        return letture._archive_read(path, pages[int(c["pagina"])])
    bans = banned(db)
    first = None
    for name in pages[:FIRST_PAGES]:
        data = letture._archive_read(path, name)
        if data is None:
            continue
        first = first or data
        if not bans or digest(data) not in bans:
            return data
    return first


def cover(db, settings, row) -> bytes | None:
    """Copertina rimpicciolita (cache per id e data del file)."""
    d = cache_dir(settings)
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{row['id']}-{int(row['mtime'] or 0)}.jpg"
    if f.exists():
        return f.read_bytes()
    raw = raw_cover(db, settings, row)
    thumb = letture.thumbnail(raw) if raw else None
    if not thumb:
        return None
    forget(settings, row["id"])
    tmp = f.with_suffix(".tmp")
    tmp.write_bytes(thumb)
    tmp.replace(f)
    return thumb


def set_page(db, settings, lid: int, pagina: int | None) -> dict:
    _set_choice(db, settings, lid, {"pagina": int(pagina)} if pagina is not None else None)
    return choice(db, lid)


def _public_host(host: str) -> bool:
    try:
        for info in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except (socket.gaierror, ValueError):
        return False


def from_url(db, settings, lid: int, url: str, fetch=None) -> dict:
    u = urllib.parse.urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("serve un indirizzo http o https di un'immagine")
    if fetch is None:
        if not _public_host(u.hostname):
            raise ValueError("l'indirizzo non è su internet")

        def fetch(link):
            req = urllib.request.Request(link, headers={"User-Agent": "Pinakes"})
            with urllib.request.urlopen(req, timeout=20) as r:
                if not (r.headers.get("Content-Type") or "").startswith("image/"):
                    raise ValueError("l'indirizzo non è un'immagine")
                return r.read(MAX_IMAGE + 1)
    try:
        data = fetch(u.geturl())
    except OSError as e:
        raise ValueError(f"non riesco a leggere l'immagine: {e}") from e
    if len(data) > MAX_IMAGE:
        raise ValueError("immagine troppo grande (massimo 15 MB)")
    if not data.startswith((b"\xff\xd8", b"\x89PNG", b"GIF8")) and not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        raise ValueError("l'indirizzo non è un'immagine (jpeg, png, gif o webp)")
    if not letture.thumbnail(data):
        raise ValueError("non riesco a leggere questa immagine")
    d = own_dir(settings)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{lid}.jpg").write_bytes(data)
    _set_choice(db, settings, lid, {"file": True, "url": u.geturl()})
    return choice(db, lid)


def reset(db, settings, lid: int) -> dict:
    try:
        (own_dir(settings) / f"{lid}.jpg").unlink()
    except OSError:
        pass
    _set_choice(db, settings, lid, None)
    return {}


def ban_page(db, settings, row, pagina: int) -> dict:
    path = Path(row["path"])
    pages = letture.pages_of(letture._archive_names(path))
    if not 0 <= pagina < len(pages):
        raise ValueError("pagina non trovata")
    data = letture._archive_read(path, pages[pagina])
    if not data:
        raise ValueError("non riesco a leggere la pagina")
    h = digest(data)
    lst = [b for b in db.get_json(BANNER) or [] if b["impronta"] != h]
    lst.append({"impronta": h, "dimensione": len(data), "esempio": f"{path.name} p. {pagina + 1}",
                "quando": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    db.set_json(BANNER, lst)
    for (lid,) in db.conn.execute("SELECT id FROM letture WHERE tipo = 'fumetto'"):   # si rifanno saltando il banner
        forget(settings, lid)
    return {"impronta": h, "bloccate": len(lst)}


def unban(db, impronta: str) -> list:
    lst = [b for b in db.get_json(BANNER) or [] if b["impronta"] != impronta]
    db.set_json(BANNER, lst)
    return lst
