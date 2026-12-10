"""Cache locale di copertine e schede (trame).

Copertine: il pannello le chiede a Pinakes (/immagine?u=...), che la prima volta le prende dalla fonte
da TMDB/Trakt/TheTVDB e poi le serve dal disco. Quando la cartella supera il limite si tolgono
le meno usate di recente.

Schede: trama, generi, voto... restano nel database; dopo qualche giorno si richiedono, ma se
la fonte non risponde si usa la copia vecchia.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from castarr import __version__

HOSTS = ("tmdb.org", "trakt.tv", "thetvdb.com")     # solo immagini di queste fonti
MAX_BYTES = 3 * 1024 ** 3        # 3 GB: decine di migliaia di copertine
MAX_FILE = 8 * 1024 ** 2
FAIL_TTL = 3600                  # un'immagine che non c'è non si richiede per un'ora
SHEET_TTL = 7 * 86400            # le schede si aggiornano dopo una settimana

_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG", "image/png"), (b"GIF8", "image/gif"))


def _ctype(data: bytes) -> str | None:
    for sig, ct in _MAGIC:
        if data.startswith(sig):
            return ct
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def allowed(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in HOSTS)


class ImageCache:
    def __init__(self, folder: Path, max_bytes: int = MAX_BYTES, fetch=None):
        self.folder, self.max_bytes = Path(folder), max_bytes
        self._fetch = fetch or self._get
        self._lock = threading.Lock()
        self._busy: dict[str, threading.Lock] = {}
        self._failed: dict[str, float] = {}
        self._written = 0

    def _path(self, url: str) -> Path:
        k = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return self.folder / k[:2] / k

    @staticmethod
    def _get(url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": f"castarr/{__version__}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read(MAX_FILE + 1)

    def get(self, url: str) -> tuple[bytes, str] | None:
        if not allowed(url):
            return None
        p = self._path(url)
        hit = self._read(p)
        if hit:
            return hit
        if time.time() - self._failed.get(url, 0) < FAIL_TTL:
            return None
        with self._lock:
            lk = self._busy.setdefault(url, threading.Lock())
        with lk:                       # due richieste uguali insieme: si chiede una volta
            hit = self._read(p)
            if hit:
                return hit
            try:
                data = self._fetch(url)
            except Exception:  # noqa: BLE001 - 404, rete giù: il pannello mostra l'icona
                data = b""
            ct = _ctype(data) if 0 < len(data) <= MAX_FILE else None
            if ct is None:
                self._failed[url] = time.time()
                return None
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, p)
        with self._lock:
            self._busy.pop(url, None)
            self._written += 1
            prune = self._written % 200 == 1
        if prune:
            threading.Thread(target=self.prune, daemon=True, name="castarr-cache-immagini").start()
        return data, ct

    @staticmethod
    def _read(p: Path) -> tuple[bytes, str] | None:
        try:
            data = p.read_bytes()
        except OSError:
            return None
        ct = _ctype(data)
        if ct is None:
            return None
        try:   # «usata di recente»: al massimo un aggiornamento al giorno
            if time.time() - p.stat().st_mtime > 86400:
                os.utime(p)
        except OSError:
            pass
        return data, ct

    def prune(self) -> int:
        """Se la cartella supera il limite toglie le immagini usate meno di recente (fino al 90%)."""
        files = []
        for f in self.folder.glob("*/*"):
            try:
                st = f.stat()
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, f))
        total = sum(s for _, s, _ in files)
        removed = 0
        if total <= self.max_bytes:
            return 0
        for _, size, f in sorted(files):
            if total <= self.max_bytes * 0.9:
                break
            try:
                f.unlink()
                total -= size
                removed += 1
            except OSError:
                pass
        return removed

    def stats(self) -> dict:
        n = size = 0
        for f in self.folder.glob("*/*"):
            try:
                size += f.stat().st_size
                n += 1
            except OSError:
                pass
        return {"immagini": n, "byte": size, "limite": self.max_bytes}


# ------------------------------------------------------------------ schede

def sheet(db, key: str, compute, ttl: float = SHEET_TTL):
    """La scheda salvata se è recente; altrimenti la richiede. Se la fonte non risponde e
    c'è una copia vecchia, si usa quella."""
    row = db.conn.execute("SELECT saved, value FROM meta_cache WHERE key = ?", (key,)).fetchone()
    if row and time.time() - row["saved"] < ttl:
        return json.loads(row["value"])
    try:
        value = compute()
    except Exception:
        if row:
            return json.loads(row["value"])
        raise
    db.conn.execute("INSERT OR REPLACE INTO meta_cache (key, saved, value) VALUES (?, ?, ?)",
                    (key, time.time(), json.dumps(value, ensure_ascii=False)))
    db.commit()
    return value


def forget(db, prefix: str = "") -> None:
    db.conn.execute("DELETE FROM meta_cache WHERE key LIKE ?", (prefix + "%",))
    db.commit()
