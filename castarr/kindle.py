"""Fumetti e libri sul Kindle.

- Fumetti (cbz, cbr, pdf): KCC (Kindle Comic Converter, github.com/ciromattia/kcc) li converte in
  EPUB adatto allo schermo del Kindle. È installato nell'immagine Docker (vedi Dockerfile), in un
  ambiente Python suo. I cbr/cbz si estraggono prima con bsdtar, così servono solo strumenti liberi.
- Libri: EPUB e PDF vanno al Kindle così come sono (Send to Kindle li accetta).

Il file pronto si salva dal pannello (poi si manda con l'app o il sito «Send to Kindle» di Amazon)
oppure parte per email all'indirizzo @kindle.com, se in Impostazioni → Kindle c'è un server SMTP.
I file convertiti sono di passaggio: restano qualche ora nella cache e poi si cancellano.
"""

from __future__ import annotations

import os
import re
import shutil
import smtplib
import subprocess
import tempfile
import time
import zipfile
from email.message import EmailMessage
from pathlib import Path

KCC_PYTHON = os.environ.get("KCC_PYTHON", "/opt/kcc/venv/bin/python")
KCC_SCRIPT = os.environ.get("KCC_SCRIPT", "/opt/kcc/src/kcc-c2e.py")
COMIC_EXTS = {".cbz", ".cbr", ".zip", ".rar", ".pdf"}
BOOK_EXTS = {".epub", ".pdf"}
MAX_EMAIL = 50 * 1024 * 1024          # limite di Amazon per un'email a Send to Kindle
TTL_HOURS = 7 * 24                     # i file già convertiti si riusano per una settimana
KINDLE_BOOK_EXTS = {".azw3", ".mobi", ".azw"}     # Send to Kindle non li accetta più: si estrae l'EPUB
PROFILI = {
    "KV": "Paperwhite 3-4, Voyage",
    "KPW5": "Paperwhite 5 e Signature",
    "KO": "Oasis",
    "K11": "Kindle 11 (base, 2022)",
    "KS": "Scribe",
    "KCS": "Colorsoft",
}


class KindleError(RuntimeError):
    pass


def available() -> bool:
    return os.path.isfile(KCC_PYTHON) and os.path.isfile(KCC_SCRIPT)


def can_email(settings) -> bool:
    k = settings.kindle or {}
    # con Gmail (issue #27) il mittente è l'account collegato; altrimenti serve il server SMTP
    return bool(k.get("indirizzo") and (k.get("gmail") or (k.get("smtp_host") and k.get("mittente"))))


def _safe(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', " ", name).strip()
    return re.sub(r"\s+", " ", name)[:120] or "lettura"


def title_of(row) -> str:
    if row["tipo"] == "fumetto" and row["serie"]:
        return _safe(f"{row['serie']} {row['numero']}" if row["numero"] else row["serie"])
    return _safe(row["titolo"] or Path(row["path"]).stem)


def cleanup(cache: Path) -> None:
    """Toglie i file pronti più vecchi di qualche ora."""
    if not cache.is_dir():
        return
    limit = time.time() - TTL_HOURS * 3600
    for d in cache.iterdir():
        try:
            if d.stat().st_mtime < limit:
                shutil.rmtree(d, ignore_errors=True) if d.is_dir() else d.unlink()
        except OSError:
            pass


def _extract(src: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(src) as z:
            z.extractall(dest)
            return
    except zipfile.BadZipFile:
        pass                                   # cbz che in realtà è un rar, o un cbr
    tar = shutil.which("bsdtar")
    if not tar:
        raise KindleError("manca bsdtar per aprire l'archivio")
    r = subprocess.run([tar, "-xf", str(src), "-C", str(dest)], capture_output=True, timeout=600)
    if r.returncode != 0 or not any(dest.rglob("*")):
        raise KindleError("non riesco ad aprire l'archivio: " + r.stderr.decode("utf-8", "replace")[-300:])


def prepare(row, cache: Path, profilo: str = "KV", progress=None) -> Path:
    """Il file da mandare al Kindle: convertito (fumetti, .azw3/.mobi) o l'originale (EPUB/PDF)."""
    return prepare_parts(row, cache, profilo, progress)[0]


def _book_to_epub(src: Path, out: Path, title: str) -> Path:
    try:
        import mobi
    except ImportError as e:
        raise KindleError("manca il convertitore dei libri Kindle (pacchetto «mobi»)") from e
    try:
        tmpdir, made = mobi.extract(str(src))
    except Exception as e:  # noqa: BLE001 - file rovinato o protetto (DRM)
        raise KindleError(f"non riesco a convertire questo libro Kindle (rovinato o protetto?): {e}"[:300]) from e
    try:
        made = Path(made)
        if made.suffix.lower() != ".epub":
            raise KindleError("questo libro è in un vecchio formato Kindle (MOBI 7): non si converte in EPUB")
        out.mkdir(parents=True, exist_ok=True)
        final = out / f"{title}.epub"
        shutil.copyfile(made, final)
        return final
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def prepare_parts(row, cache: Path, profilo: str = "KV", progress=None, split_mb: int | None = None) -> list[Path]:
    """Come prepare(), ma con split_mb i fumetti grandi si dividono in parti di al massimo quei MB.
    Il risultato resta in cache (per id, data del file, modello e divisione): la seconda volta è immediato."""
    src = Path(row["path"])
    if not src.is_file():
        raise KindleError("il file non c'è più: rileggi la cartella")
    ext = src.suffix.lower()
    title = title_of(row)
    try:
        mtime = int(src.stat().st_mtime)
    except OSError:
        mtime = 0
    out = cache / (f"{row['id']}-{mtime}-{profilo}" + (f"-s{split_mb}" if split_mb else ""))
    ready = sorted(out.glob("*.epub")) if out.is_dir() else []
    if ready:
        return ready
    if row["tipo"] == "libro":
        if ext in BOOK_EXTS:
            return [src]
        if ext in KINDLE_BOOK_EXTS:
            if progress:
                progress("converto il libro in EPUB")
            return [_book_to_epub(src, out, title)]
        raise KindleError(f"il Kindle non legge i {ext}: servono EPUB o PDF")
    if ext not in COMIC_EXTS:
        raise KindleError(f"formato non convertibile: {ext}")
    if not available():
        raise KindleError("il convertitore per Kindle (KCC) non è installato in questa immagine di Pinakes")
    cleanup(cache)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        source = src
        if ext != ".pdf":
            if progress:
                progress("apro l'archivio")
            source = Path(tmp) / _safe(title)
            _extract(src, source)
        if progress:
            progress("converto per il Kindle (qualche minuto)")
        split = ["--batchsplit", "1", "--targetsize", str(split_mb)] if split_mb else []
        r = subprocess.run([KCC_PYTHON, KCC_SCRIPT, "--profile", profilo if profilo in PROFILI else "KV",
                            "--format", "EPUB", "--nokepub", *split, "--output", str(out), "--title", title, str(source)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            shutil.rmtree(out, ignore_errors=True)
            raise KindleError("KCC non è riuscito: " + (r.stderr or r.stdout).strip()[-500:])
    made = sorted(out.glob("*.epub"))
    if not made:
        raise KindleError("KCC ha finito ma non ha prodotto l'EPUB")
    if len(made) == 1:
        final = out / f"{title}.epub"
        made[0].rename(final)
        return [final]
    return made


def send_all(settings, paths: list[Path], title: str, db=None) -> None:
    """Una email per parte («Titolo (1/3)»)."""
    for i, p in enumerate(paths, 1):
        send(settings, p, f"{title} ({i}/{len(paths)})" if len(paths) > 1 else title, db=db)


def send(settings, path: Path, title: str, db=None) -> None:
    """Manda il file all'indirizzo @kindle.com (il mittente deve essere approvato su Amazon)."""
    k = settings.kindle or {}
    if not can_email(settings):
        raise KindleError("manca la configurazione email del Kindle (Impostazioni → Kindle)")
    size = path.stat().st_size
    if size > MAX_EMAIL:
        raise KindleError(f"il file è di {size / 1048576:.0f} MB: per email Amazon accetta al massimo 50 MB. "
                          "Salvalo e mandalo con l'app o il sito Send to Kindle (fino a 200 MB)")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = k.get("gmail") or k["mittente"], k["indirizzo"], title
    msg.set_content("Inviato da Pinakes.")
    ctype = "application/epub+zip" if path.suffix.lower() == ".epub" else "application/pdf"
    maintype, subtype = ctype.split("/")
    msg.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)
    if k.get("gmail"):                                   # con l'account Gmail collegato (issue #27)
        from castarr import gmail
        try:
            gmail.send(db, settings, k["gmail"], msg.as_bytes())
        except gmail.GmailError as e:
            raise KindleError(str(e)) from e
        return
    port = int(k.get("smtp_porta") or 587)
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(k["smtp_host"], port, timeout=60)
        else:
            smtp = smtplib.SMTP(k["smtp_host"], port, timeout=60)
            smtp.starttls()
        with smtp:
            if k.get("smtp_utente"):
                smtp.login(k["smtp_utente"], k.get("password") or "")
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise KindleError(f"invio non riuscito: {e}") from e
