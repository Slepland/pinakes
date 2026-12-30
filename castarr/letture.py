"""Fumetti e libri: catalogo locale delle cartelle delle categorie «fumetti» e «libri».

Tutto in locale, senza servizi esterni:
  - serie, numero e anno dal nome del file e della cartella (regole riprese da Safara);
  - ComicInfo.xml dentro i cbz/cbr, metadati OPF degli epub, informazioni dei pdf;
  - copertina = prima pagina (o la copertina dichiarata dall'epub), rimpicciolita con ffmpeg.

I file non si toccano mai: Pinakes li legge e basta. Le correzioni fatte a mano (fonte «manuale»)
restano anche quando la cartella si rilegge.
"""

from __future__ import annotations

import os
import time
import re
import shutil
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

KINDS = {"fumetti": "fumetto", "libri": "libro"}            # tipo di categoria -> tipo di lettura
EXTS = {"fumetto": {".cbz", ".cbr", ".cb7", ".pdf", ".zip", ".rar"},
        "libro": {".epub", ".pdf", ".mobi", ".azw3", ".cbz"}}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")

# ------------------------------------------------------------------ nomi dei file (da Safara)

_NOISE = re.compile(
    r"\b(panini comics|star comics|bonelli|j.?pop|c2c(\s+found)?|gds|sbe|moby\s*&?\s*euro|by\s+\w+(\s*&\s*\w+)?|"
    r"perfect edition|final edition|digital|scan|ita|eng|retail)\b", re.I)
# «Old Boy»/«OldBoy»/«Old_Boy» è una serie (Dylan Dog Oldboy), non rumore: si scrive sempre «Oldboy»
_OLDBOY = re.compile(r"\bold[\s_\-]*boy\b", re.I)
_FOLDER_STOP = {"unsorted", "temp", "tmp", "new", "incoming", "misc", "varie", "nuovi"}
_YEAR = re.compile(r"\((\d{4})\)")


def _strip(name: str) -> str:
    name = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", name)
    name = name.replace("_", " ").replace(".", " ")
    name = re.sub(r"\([^)]*\)", " ", name)
    name = re.sub(r"\[[^\]]*\]", " ", name)
    name = _NOISE.sub(" ", name)
    name = _OLDBOY.sub("Oldboy", name)
    return re.sub(r"\s+", " ", name).strip(" -_,")


def _number_match(name: str):
    m = re.search(r"\b(?:n|nr|no|num|#)\.?\s*(\d+(?:[.,]\d+)?)\b", name, re.I) or \
        re.search(r"#\s*(\d+(?:[.,]\d+)?)", name)
    if m:
        return m.group(1).replace(",", "."), m
    # «Oldboy V2 09», «Asterix v2 01»: V2 è la seconda serie, il numero è quello dopo (un anno no)
    m = re.search(r"\bv\d{1,2}[\s\-_]+(?!(?:19|20)\d\d\b)(\d{1,4})\b", name, re.I)
    if m:
        return m.group(1), m
    m = re.search(r"\b(?:v|vol|volume|tomo|t)\.?\s*(\d{1,4})\b", name, re.I)
    if m:
        return m.group(1), m
    m = re.search(r"\b(speciale|maxi|gigante|extra|albo)\b\D{0,10}?(\d+(?:[.,]\d+)?)", name, re.I)
    if m:
        return f"{m.group(1).title()} {m.group(2).replace(',', '.')}", m
    m = re.search(r"(?<![A-Za-z0-9])(\d{1,4}(?:[.,]\d+)?)(?![A-Za-z0-9])", name)
    if m:
        return m.group(1).replace(",", "."), m
    return None, None


def number_from_name(filename: str) -> str | None:
    n, _ = _number_match(_strip(filename))
    return n


def series_from_name(filename: str) -> str:
    name = _strip(filename)
    name = re.sub(r"^\s*\d{1,4}[\s_-]+", "", name)           # numero o anno davanti
    m = re.match(r"^(.*?)\s+(?:n|nr|no|num|#|v|vol|volume|tomo)\.?\s*\d", name, re.I) or \
        re.match(r"^(.*?)\s*#?\d{1,4}\b", name)
    series = (m.group(1) if m and m.group(1).strip() else name).strip(" -_,#")
    return series[:1].upper() + series[1:] if series else "Altro"


def subtitle_from_name(filename: str) -> str | None:
    name = _strip(filename)
    _, m = _number_match(name)
    if not m:
        return None
    rest = re.sub(r"\s+", " ", name[m.end():]).strip(" -_,.:")
    return rest or None


# edizioni (issue #35): «Extreme Edition», «Deluxe», «Ultimate», «Ristampa»... dal nome del file o della cartella
_EDITION = re.compile(
    r"\b((?:extreme|deluxe|ultimate|perfect|definitive|collector'?s?|special|limited|absolute|omnibus|kanzenban|new|"
    r"anniversary|gold|platinum|master|complete)\s+edition|(?:edizione|ed\.)\s+(?:extreme|deluxe|speciale|integrale|"
    r"definitiva|da collezione|limitata|variant|cartonata|gigante|economica|tascabile|\w+ anniversario)|deluxe|variant(?:\s+cover)?|"
    r"ristampa|nuova\s+edizione|kanzenban)\b", re.I)
# parole d'edizione da sole, DOPO il nome della serie: «Ken il Guerriero Extreme 01», «Dragon Ball - Evergreen 12».
# All'inizio no («Ultimate Spider-Man» è una serie).
_BARE = r"extreme|ultimate|perfect|evergreen|full\s+color|gold|kanzenban"
_EDITION_BARE = re.compile(r"(?<=[^\W\d_])[\s\-_.]+(" + _BARE + r")(?=[\s\-_.]*(?:$|\.\w{2,4}$|\d|#|n\.?\s*\d|nr\b|vol\b|\(|\[))", re.I)
_EDITION_ONLY = re.compile(r"^\s*(?:(?:edizione|ed\.)\s+)?(" + _BARE + r"|deluxe|variant|ristampa|nuova\s+edizione|(?:\w+\s+)?edition)\s*$", re.I)
_NOT_EDITION = {"series", "main series", "limited series", "one-shot", "one shot", "annual", "tpb", "trade paperback",
                "hardcover", "digital", "web", "graphic novel", "serie", "ongoing"}


def edition_from(text: str | None) -> str | None:
    m = _EDITION.search(text or "") or _EDITION_BARE.search(text or "") or _EDITION_ONLY.match(text or "")
    if not m:
        return None
    ed = re.sub(r"\s+", " ", m.group(1)).strip()
    return " ".join(w if w.isupper() else w[:1].upper() + w[1:].lower() for w in ed.split())


def strip_edition(text: str | None) -> str | None:
    if not text:
        return text
    if _EDITION_ONLY.match(text):
        return None
    out = re.sub(r"\s{2,}", " ", _EDITION_BARE.sub(" ", _EDITION.sub(" ", text))).strip(" -_,.:–")
    return out or None


def folder_series(path: Path, root: Path) -> str | None:
    """La serie dalla cartella che contiene il file (None se è la radice o una cartella «varie»)."""
    folder = path.parent
    if folder == root:
        return None
    if _EDITION_ONLY.match(folder.name) and folder.parent != root:
        folder = folder.parent                      # «Ken il Guerriero/Extreme/01.cbz»: la serie è la cartella sopra
    name = re.sub(r"^comicvine\s+\d+\s*-\s*", "", folder.name, flags=re.I)
    name = re.sub(r"\s*\(\d{4}\)$", "", name).strip()
    if not name or name.isdigit() or len(name) < 2 or name.lower() in _FOLDER_STOP:
        return None
    return name


def year_from(path: Path) -> int | None:
    for text in (path.name, path.parent.name):
        m = _YEAR.search(text)
        if m and 1900 <= int(m.group(1)) <= 2100:
            return int(m.group(1))
    return None


def sort_key(number: str | None) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)", number or "")
    return float(m.group(1)) if m else None


def norm_key(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def book_from_name(filename: str) -> dict:
    """Libri: «Autore - Titolo (Anno)» o «Titolo - Autore»; senza trattino è solo il titolo."""
    base = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", filename).replace("_", " ")
    year = None
    m = _YEAR.search(base)
    if m:
        year = int(m.group(1))
    base = re.sub(r"\s*[\(\[][^)\]]*[\)\]]", "", base).strip()
    parts = [p.strip() for p in re.split(r"\s+-\s+", base) if p.strip()]
    if len(parts) >= 2:
        return {"autore": parts[0], "titolo": " - ".join(parts[1:]), "anno": year}
    return {"autore": None, "titolo": base or filename, "anno": year}


# ------------------------------------------------------------------ dentro i file

def _tool(name: str) -> str | None:
    return shutil.which(name)


def _archive_names(path: Path) -> list[str]:
    ext = path.suffix.lower()
    if ext in (".cbz", ".zip", ".epub"):
        try:
            with zipfile.ZipFile(path) as z:
                return z.namelist()
        except (zipfile.BadZipFile, OSError):
            pass                                              # cbz che in realtà è un rar: si prova bsdtar
    tar = _tool("bsdtar")
    if not tar:
        return []
    try:
        r = subprocess.run([tar, "-tf", str(path)], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [x for x in r.stdout.decode("utf-8", "replace").splitlines() if x and not x.endswith("/")]


def _archive_read(path: Path, member: str, limit: int = 40 * 1024 * 1024) -> bytes | None:
    try:
        with zipfile.ZipFile(path) as z:
            with z.open(member) as f:
                return f.read(limit)
    except (zipfile.BadZipFile, KeyError, OSError):
        pass
    tar = _tool("bsdtar")
    if not tar:
        return None
    try:
        r = subprocess.run([tar, "-xOf", str(path), member], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout[:limit] if r.returncode == 0 and r.stdout else None


def _natural(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def pages_of(names: list[str]) -> list[str]:
    """Le pagine di un fumetto in ordine di lettura (le immagini, cartelle «__MACOSX» escluse)."""
    imgs = [n for n in names if n.lower().endswith(IMAGE_EXTS) and "__macosx" not in n.lower()
            and not PurePosixPath(n).name.startswith(".")]
    return sorted(imgs, key=_natural)


def _xml_text(root, *names) -> str | None:
    for n in names:
        el = root.find(n)
        if el is not None and (el.text or "").strip():
            return el.text.strip()
    return None


def comicinfo(data: bytes) -> dict:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return {}
    out = {"serie": _xml_text(root, "Series"), "numero": _xml_text(root, "Number"),
           "titolo": _xml_text(root, "Title"), "autore": _xml_text(root, "Writer"),
           "editore": _xml_text(root, "Publisher"), "trama": _xml_text(root, "Summary"),
           "lingua": _xml_text(root, "LanguageISO")}
    fmt = _xml_text(root, "Format")                     # ComicInfo: «Deluxe Edition», «Variant»... (non «Series», «TPB»)
    if fmt and fmt.strip().lower() not in _NOT_EDITION:
        out["edizione"] = fmt.strip()
    y = _xml_text(root, "Year")
    if y and y.isdigit():
        out["anno"] = int(y)
    return {k: v for k, v in out.items() if v}


_NS = {"opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/",
       "c": "urn:oasis:names:tc:opendocument:xmlns:container"}


def _opf(path: Path) -> tuple[str, ET.Element] | None:
    try:
        with zipfile.ZipFile(path) as z:
            cont = ET.fromstring(z.read("META-INF/container.xml"))
            rf = cont.find(".//c:rootfile", _NS)
            name = rf.get("full-path") if rf is not None else None
            if not name:
                return None
            return name, ET.fromstring(z.read(name))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError):
        return None


def epub_meta(path: Path) -> dict:
    got = _opf(path)
    if not got:
        return {}
    _, opf = got
    md = opf.find("opf:metadata", _NS)
    if md is None:
        return {}

    def dc(tag):
        el = md.find(f"dc:{tag}", _NS)
        return el.text.strip() if el is not None and el.text and el.text.strip() else None
    out = {"titolo": dc("title"), "autore": dc("creator"), "editore": dc("publisher"),
           "lingua": dc("language"), "trama": re.sub(r"<[^>]+>", "", dc("description") or "") or None}
    d = dc("date")
    if d and re.match(r"\d{4}", d):
        out["anno"] = int(d[:4])
    for meta in md.findall("opf:meta", _NS):
        if meta.get("name") == "calibre:series" and meta.get("content"):
            out["serie"] = meta.get("content")
        if meta.get("name") == "calibre:series_index" and meta.get("content"):
            out["numero"] = re.sub(r"\.0$", "", meta.get("content"))
    return {k: v for k, v in out.items() if v}


def epub_cover(path: Path) -> bytes | None:
    got = _opf(path)
    if not got:
        return None
    name, opf = got
    base = PurePosixPath(name).parent
    manifest = opf.find("opf:manifest", _NS)
    md = opf.find("opf:metadata", _NS)
    if manifest is None:
        return None
    href = None
    cover_id = next((m.get("content") for m in (md.findall("opf:meta", _NS) if md is not None else [])
                     if m.get("name") == "cover"), None)
    for it in manifest.findall("opf:item", _NS):
        props = it.get("properties") or ""
        if "cover-image" in props or (cover_id and it.get("id") == cover_id):
            href = it.get("href")
            break
    if not href:
        href = next((it.get("href") for it in manifest.findall("opf:item", _NS)
                     if (it.get("media-type") or "").startswith("image/") and "cover" in (it.get("href") or "").lower()), None)
    if not href:
        return None
    member = str(base / href) if str(base) != "." else href
    try:
        with zipfile.ZipFile(path) as z:
            return z.read(member)
    except (zipfile.BadZipFile, KeyError, OSError):
        return None


def pdf_info(path: Path) -> dict:
    tool = _tool("pdfinfo")
    if not tool:
        return {}
    try:
        r = subprocess.run([tool, str(path)], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        k, _, v = line.partition(":")
        v = v.strip()
        if k == "Pages" and v.isdigit():
            out["pagine"] = int(v)
        elif k == "Title" and v and not v.lower().startswith(("microsoft", "untitled")):
            out["titolo_pdf"] = v
        elif k == "Author" and v:
            out["autore"] = v
    return out


def image_size(data: bytes) -> tuple[int, int] | None:
    """Larghezza e altezza di un'immagine (jpeg, png, gif, webp, bmp) dalla sola intestazione."""
    import struct
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", data[16:24])
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", data[6:10])
        if data[:2] == b"BM":
            w, h = struct.unpack("<ii", data[18:26])
            return w, abs(h)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if kind == b"VP8L":
                b = data[21:25]
                return 1 + (((b[1] & 0x3F) << 8) | b[0]), 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            if kind == b"VP8X":
                return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
            return None
        if data[:2] == b"\xff\xd8":                   # jpeg: si cerca il segmento SOF
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
                    i += 1 if marker == 0xFF else 2
                    continue
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    except (struct.error, IndexError):
        return None
    return None


def pdf_sizes(path: Path, pages: int) -> list[tuple[float, float] | None]:
    """Le misure (in punti) delle pagine di un pdf, girate se la pagina è ruotata."""
    tool = _tool("pdfinfo")
    if not tool or pages <= 0:
        return []
    try:
        r = subprocess.run([tool, "-f", "1", "-l", str(pages), str(path)], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return []
    sizes: dict[int, tuple[float, float]] = {}
    rots: dict[int, int] = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        m = re.match(r"Page\s+(\d+)\s+size:\s+([\d.]+)\s+x\s+([\d.]+)", line)
        if m:
            sizes[int(m.group(1))] = (float(m.group(2)), float(m.group(3)))
        m = re.match(r"Page\s+(\d+)\s+rot:\s+(\d+)", line)
        if m:
            rots[int(m.group(1))] = int(m.group(2))
    out = []
    for n in range(1, pages + 1):
        s = sizes.get(n)
        out.append((s[1], s[0]) if s and rots.get(n, 0) % 180 == 90 else s)
    return out


def pdf_page(path: Path, page: int, size: int) -> bytes | None:
    """Una pagina di un pdf come jpeg (pdftoppm scrive su un file temporaneo: su stdout non sempre)."""
    import tempfile
    tool = _tool("pdftoppm")
    if not tool:
        return None
    with tempfile.TemporaryDirectory() as d:
        try:
            subprocess.run([tool, "-jpeg", "-singlefile", "-f", str(page), "-l", str(page), "-scale-to", str(size),
                            str(path), str(Path(d) / "p")], capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return None
        out = Path(d) / "p.jpg"
        return out.read_bytes() if out.exists() else None


def cover_bytes(path: Path) -> bytes | None:
    """L'immagine di copertina (non rimpicciolita): prima pagina, copertina dell'epub, pagina 1 del pdf."""
    ext = path.suffix.lower()
    if ext == ".epub":
        return epub_cover(path)
    if ext == ".pdf":
        return pdf_page(path, 1, 900)
    pages = pages_of(_archive_names(path))
    return _archive_read(path, pages[0]) if pages else None


def thumbnail(data: bytes, width: int = 400) -> bytes | None:
    """Copertina rimpicciolita (jpeg) con ffmpeg; senza ffmpeg si tiene l'originale."""
    ff = _tool("ffmpeg")
    if not ff:
        return data
    try:
        r = subprocess.run([ff, "-v", "error", "-i", "pipe:0", "-vf", f"scale='min({width},iw)':-2",
                            "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "-q:v", "4", "pipe:1"],
                           input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout or None


# ------------------------------------------------------------------ scansione

@dataclass
class ScanReport:
    trovati: int = 0
    nuovi: int = 0
    aggiornati: int = 0
    tolti: int = 0
    saltate: list = field(default_factory=list)      # cartelle non raggiungibili
    esclusi: int = 0                                  # file esclusi dai filtri delle serie
    in_attesa: int = 0                                # file nuovi che aspettano conferma


def categories(settings) -> list[dict]:
    return [c for c in (settings.categorie or ()) if c.get("tipo") in KINDS and c.get("cartella")]


def describe_file(path: Path, root: Path, kind: str) -> dict:
    """Tutto quello che si capisce di un file, senza servizi esterni."""
    ext = path.suffix.lower()
    info: dict = {"formato": ext.lstrip("."), "fonte": "nome"}
    if kind == "fumetto":
        info["serie"] = folder_series(path, root) or series_from_name(path.name)
        info["numero"] = number_from_name(path.name)
        info["titolo"] = subtitle_from_name(path.name)
        info["anno"] = year_from(path)
        ed = edition_from(path.name) or edition_from(path.parent.name if path.parent != root else None)
        if ed:                         # l'edizione non fa parte né del nome della serie né del titolo dell'albo
            info["edizione"] = ed
            info["serie"] = strip_edition(info["serie"]) or info["serie"]
            info["titolo"] = strip_edition(info["titolo"])
    else:
        b = book_from_name(path.name)
        info.update(titolo=b["titolo"], autore=b["autore"], anno=b["anno"] or year_from(path))
        fs = folder_series(path, root)
        if fs and fs != b["autore"]:
            info["serie"] = fs
    names: list[str] = []
    if ext in (".cbz", ".cbr", ".cb7", ".zip", ".rar"):
        names = _archive_names(path)
        info["pagine"] = len(pages_of(names)) or None
        ci = next((n for n in names if PurePosixPath(n).name.lower() == "comicinfo.xml"), None)
        if ci:
            data = _archive_read(path, ci, 1024 * 1024)
            meta = comicinfo(data) if data else {}
            if meta:
                info.update(meta)
                info["fonte"] = "comicinfo"
                if kind == "fumetto" and meta.get("edizione") is None and edition_from(meta.get("serie")):
                    info["edizione"] = edition_from(meta["serie"])
                    info["serie"] = strip_edition(meta["serie"])
    elif ext == ".epub":
        meta = epub_meta(path)
        if meta:
            info.update(meta)
            info["fonte"] = "epub"
    elif ext == ".pdf":
        meta = pdf_info(path)
        info["pagine"] = meta.get("pagine")
        if meta.get("autore") and kind == "libro" and not info.get("autore"):
            info["autore"] = meta["autore"]
    info["ordine"] = sort_key(info.get("numero"))
    return info


_FIELDS = ("formato", "serie", "numero", "ordine", "titolo", "autore", "editore", "anno", "lingua", "trama",
           "pagine", "fonte", "edizione")


def scan(db, settings, only: str | None = None) -> ScanReport:
    """Rilegge le cartelle delle categorie fumetti/libri. Un file già visto (stessa data e dimensione)
    non si riapre. Le cartelle che non si raggiungono (NAS spento) non fanno sparire niente."""
    from castarr import letture_identita
    rep = ScanReport()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ident = letture_identita.Reader()                    # i .pinakes.json accanto ai file (issue #15)
    for cat in categories(settings):
        if only and cat["nome"] != only:
            continue
        kind = KINDS[cat["tipo"]]
        exts = EXTS[kind]
        entries, reachable = [], []                      # (file, cartella del catalogo da cui viene)
        for folder in (cat["cartella"], *(cat.get("altre_cartelle") or ()), *settings.shelf_archives(cat)):
            root = Path(folder)
            found = []
            try:
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if not d.startswith((".", "@", "#")) and d != "__MACOSX"]
                    for fn in filenames:
                        if fn.startswith(".") or Path(fn).suffix.lower() not in exts:
                            continue
                        found.append((Path(dirpath) / fn, root))
            except OSError:
                found = []
            if not root.is_dir():
                rep.saltate.append(f"{cat['nome']} ({folder})")
                continue
            if not found:                                # cartella vuota: forse non montata, non si toglie niente
                try:
                    empty = not any(root.iterdir())
                except OSError:
                    empty = True
                if empty:
                    rep.saltate.append(f"{cat['nome']} ({folder})")
                    continue
            reachable.append(root)
            entries += found
        if not reachable:
            continue
        seen = set()
        last_commit = time.monotonic()
        known = {r["path"]: r for r in db.conn.execute(
            "SELECT id, path, size, mtime, fonte, serie, titolo, edizione FROM letture WHERE categoria = ?", (cat["nome"],))}
        from castarr import letture_filtri                # filtri per serie e coda da confermare (issue #16)
        flt = letture_filtri.Filter(db, cat["nome"])
        ask = letture_filtri.asks(db, cat["nome"])
        waiting = {x["path"]: x for x in letture_filtri.pending(db, cat["nome"])} if ask else {}
        refused = letture_filtri.rejected(db, cat["nome"])
        queue = []
        for p, root in entries:
            try:
                st = p.stat()
            except OSError:
                continue
            rep.trovati += 1
            sp = str(p)
            seen.add(sp)
            old = known.get(sp)
            if old and old["size"] == st.st_size and abs((old["mtime"] or 0) - st.st_mtime) < 1:
                if kind == "fumetto" and not old["edizione"] and old["fonte"] in ("nome", "comicinfo"):
                    ed = edition_from(p.name) or edition_from(p.parent.name if p.parent != root else None)
                    if ed:                               # file già letti prima che si riconoscessero le edizioni (issue #35)
                        serie = strip_edition(old["serie"])
                        if not serie or norm_key(serie) == norm_key(ed):
                            serie = folder_series(p, root) or series_from_name(p.name)
                        db.conn.execute("UPDATE letture SET edizione = ?, serie = ?, titolo = ? WHERE id = ?",
                                        (ed, strip_edition(serie) or serie, strip_edition(old["titolo"]), old["id"]))
                if flt.rules and flt.excluded(p.name, old["serie"]):
                    seen.discard(sp)                     # escluso dal filtro della serie: esce dal catalogo
                    rep.esclusi += 1
                continue
            if not old and sp in refused:
                continue
            w = waiting.get(sp)
            if not old and w and w["size"] == st.st_size and abs((w["mtime"] or 0) - st.st_mtime) < 1:
                continue                                 # già in coda, uguale: non si riapre
            if db.conn.in_transaction and time.monotonic() - last_commit > 1:
                db.commit()                              # a pezzi: aprire i file sul NAS è lento e il database
                last_commit = time.monotonic()           # non deve restare bloccato per tutta la lettura
            info = describe_file(p, root, kind)
            if old and old["fonte"] in ("manuale", "agente", "comicvine", "hardcover"):   # le correzioni restano
                db.conn.execute("UPDATE letture SET size = ?, mtime = ?, pagine = COALESCE(?, pagine) WHERE id = ?",
                                (st.st_size, st.st_mtime, info.get("pagine"), old["id"]))
                rep.aggiornati += 1
                continue
            entry = ident.lookup(p)
            if entry:                                    # dati confermati salvati accanto al file
                info = letture_identita.merge(info, entry)
            if flt.rules and flt.excluded(p.name, info.get("serie")):
                seen.discard(sp)
                rep.esclusi += 1
                continue
            if not old and ask:                          # aspetta un sì nel pannello
                queue.append({"path": sp, "tipo": kind, "size": st.st_size, "mtime": st.st_mtime,
                              "info": {k: info.get(k) for k in _FIELDS}})
                continue
            vals = [info.get(k) for k in _FIELDS]
            if old:
                db.conn.execute(f"UPDATE letture SET {', '.join(k + ' = ?' for k in _FIELDS)}, size = ?, mtime = ? WHERE id = ?", (*vals, st.st_size, st.st_mtime, old["id"]))
                rep.aggiornati += 1
            else:
                db.conn.execute(f"INSERT INTO letture (tipo, categoria, path, {', '.join(_FIELDS)}, size, mtime, aggiunto) "
                                f"VALUES (?, ?, ?, {', '.join('?' for _ in _FIELDS)}, ?, ?, ?)",
                                (kind, cat["nome"], sp, *vals, st.st_size, st.st_mtime, now))
                if entry and any(entry.get(k) for k in letture_identita.STATE):    # anche lo stato di lettura
                    db.conn.execute("UPDATE letture SET letto = ?, pagina_letta = ?, voto = ? WHERE path = ?",
                                    (1 if entry.get("letto") else 0, int(entry.get("pagina_letta") or 0), entry.get("voto"), sp))
                rep.nuovi += 1
        if ask:
            if queue:
                letture_filtri.enqueue(db, cat["nome"], queue)
            letture_filtri.prune(db, cat["nome"], seen)
            rep.in_attesa += len(letture_filtri.pending(db, cat["nome"]))
        # spariti: solo dalle cartelle raggiungibili (un NAS spento non fa sparire niente)
        configured = [Path(f) for f in (cat["cartella"], *(cat.get("altre_cartelle") or ()), *settings.shelf_archives(cat))]
        gone = [r["id"] for path, r in known.items() if path not in seen
                and (any(Path(path) == root or root in Path(path).parents for root in reachable)
                     or not any(root in Path(path).parents for root in configured))]   # cartella tolta dal catalogo
        for i in gone:                                  # solo la riga del catalogo: il file non c'è già più
            db.conn.execute("DELETE FROM letture WHERE id = ?", (i,))
        rep.tolti += len(gone)
        if kind == "fumetto":
            split_by_folder(db, cat["nome"])
        db.commit()
    return rep


def split_by_folder(db, categoria: str) -> int:
    """Stessa serie, stessi numeri, cartelle diverse: sono edizioni diverse (Dragon Ball in due edizioni).
    La cartella con più albi resta la normale; le altre prendono come edizione il nome della cartella senza
    quello della serie. Cartelle che si dividono i numeri (1-100, 101-200) non si toccano. Solo albi senza
    edizione e con i dati letti dai file (non quelli corretti a mano)."""
    by: dict = {}
    for r in db.conn.execute("SELECT id, path, serie, numero FROM letture WHERE categoria = ? AND tipo = 'fumetto' "
                             "AND (edizione IS NULL OR edizione = '') AND fonte IN ('nome', 'comicinfo') "
                             "AND serie IS NOT NULL AND numero IS NOT NULL", (categoria,)):
        n = sort_key(r["numero"])
        if n is None:
            continue
        f = by.setdefault(norm_key(r["serie"]), {}).setdefault(str(Path(r["path"]).parent), {"ids": [], "num": set(), "serie": r["serie"]})
        f["ids"].append(r["id"])
        f["num"].add(n)
    done = 0
    for folders in by.values():
        if len(folders) < 2:
            continue
        main = max(folders, key=lambda k: (len(folders[k]["ids"]), -len(k)))
        for k, f in folders.items():
            if k == main or not (f["num"] & folders[main]["num"]):
                continue
            name = Path(k).name
            ed = re.sub(re.escape(f["serie"]), " ", name, flags=re.I)
            ed = re.sub(r"[()\[\]]", " ", ed)
            ed = re.sub(r"\s{2,}", " ", ed).strip(" -_,.:–") or name
            ed = edition_from(ed) or ed
            db.conn.executemany("UPDATE letture SET edizione = ? WHERE id = ?", [(ed[:60], i) for i in f["ids"]])
            done += len(f["ids"])
    return done


def insert_waiting(db, categoria: str, item: dict) -> None:
    """Un file della coda «da confermare» entra nel catalogo."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    info = item.get("info") or {}
    db.conn.execute(f"INSERT OR IGNORE INTO letture (tipo, categoria, path, {', '.join(_FIELDS)}, size, mtime, aggiunto) "
                    f"VALUES (?, ?, ?, {', '.join('?' for _ in _FIELDS)}, ?, ?, ?)",
                    (item["tipo"], categoria, item["path"], *[info.get(k) for k in _FIELDS], item["size"], item["mtime"], now))


def cover(db, row, cache_dir: Path) -> bytes | None:
    """Copertina rimpicciolita, salvata in cache_dir/<id>.jpg; si rifà se il file cambia."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / f"{row['id']}-{int(row['mtime'] or 0)}.jpg"
    if f.exists():
        return f.read_bytes()
    raw = cover_bytes(Path(row["path"]))
    thumb = thumbnail(raw) if raw else None
    if not thumb:
        return None
    for old in cache_dir.glob(f"{row['id']}-*.jpg"):
        try:
            old.unlink()
        except OSError:
            pass
    tmp = f.with_suffix(".tmp")
    tmp.write_bytes(thumb)
    os.replace(tmp, f)
    return thumb


def row_dict(r) -> dict:
    return {"id": r["id"], "tipo": r["tipo"], "categoria": r["categoria"], "formato": r["formato"],
            "serie": r["serie"], "numero": r["numero"], "titolo": r["titolo"], "autore": r["autore"],
            "editore": r["editore"], "anno": r["anno"], "lingua": r["lingua"], "trama": r["trama"],
            "pagine": r["pagine"], "dimensione": r["size"], "fonte": r["fonte"], "aggiunto": r["aggiunto"],
            "pagina": r["pagina_letta"] or 0, "letto": bool(r["letto"]), "voto": r["voto"],
            "edizione": r["edizione"] if "edizione" in r.keys() else None,
            "file": Path(r["path"]).name}


# ------------------------------------------------------------------ lettore

_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
         ".gif": "image/gif", ".bmp": "image/bmp"}
_PAGES_CACHE = 6                    # fumetti rar/pdf tenuti estratti per sfogliare in fretta


class Reader:
    """Pagine di un fumetto (cbz/cbr/cb7/pdf) e capitoli di un epub, per il lettore del pannello.
    I rar e i pdf si estraggono una volta in cache_dir/<id>-<mtime>/ (si tengono gli ultimi aperti)."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self._shapes: dict = {}                          # (id, mtime) -> forme delle pagine

    # --- fumetti
    def _work(self, row) -> Path:
        return self.cache_dir / f"{row['id']}-{int(row['mtime'] or 0)}"

    def _prune(self, keep: Path) -> None:
        dirs = sorted((d for d in self.cache_dir.glob("*-*") if d.is_dir() and d != keep),
                      key=lambda d: d.stat().st_mtime, reverse=True)
        for d in dirs[_PAGES_CACHE - 1:]:
            shutil.rmtree(d, ignore_errors=True)

    def pages(self, row) -> list[str]:
        """Nomi delle pagine, in ordine (per i pdf: «1», «2», ...)."""
        path = Path(row["path"])
        if path.suffix.lower() == ".pdf":
            n = row["pagine"] or pdf_info(path).get("pagine") or 0
            return [str(i) for i in range(1, n + 1)]
        return pages_of(_archive_names(path))

    def page(self, row, index: int) -> tuple[bytes, str] | None:
        path = Path(row["path"])
        names = self.pages(row)
        if not 0 <= index < len(names):
            return None
        ext = path.suffix.lower()
        if ext == ".pdf":
            work = self._work(row)
            f = work / f"p{index + 1:05d}.jpg"
            if not f.exists():
                data = pdf_page(path, index + 1, 1800)
                if not data:
                    return None
                work.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)
                self._prune(work)
            return f.read_bytes(), "image/jpeg"
        name = names[index]
        mime = _MIME.get(PurePosixPath(name).suffix.lower(), "application/octet-stream")
        if zipfile.is_zipfile(path):                     # cbz: si legge diretto, è veloce
            data = _archive_read(path, name)
            return (data, mime) if data else None
        work = self._work(row)                           # rar e 7z: si estrae tutto una volta
        if not (work / ".fatto").exists():
            tar = _tool("bsdtar")
            if not tar:
                return None
            tmp = work.with_name(work.name + ".tmp")
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run([tar, "-xf", str(path), "-C", str(tmp)], capture_output=True, timeout=300)
            except (OSError, subprocess.TimeoutExpired):
                shutil.rmtree(tmp, ignore_errors=True)
                return None
            (tmp / ".fatto").write_text("1")
            shutil.rmtree(work, ignore_errors=True)
            os.replace(tmp, work)
            self._prune(work)
        f = (work / name).resolve()
        if work.resolve() not in f.parents or not f.is_file():
            return None
        os.utime(work)                                   # «usato di recente»
        return f.read_bytes(), mime

    def shapes(self, row) -> list[float | None]:
        """Larghezza/altezza di ogni pagina (None se non si sa): una pagina larga è una doppia
        pagina già unita, che nel lettore a due pagine va da sola. Si ricorda finché il file non cambia."""
        key = (row["id"], int(row["mtime"] or 0))
        cache = self._shapes
        if key in cache:
            return cache[key]
        path = Path(row["path"])
        names = self.pages(row)
        sizes: list = []
        if path.suffix.lower() == ".pdf":
            sizes = pdf_sizes(path, len(names))
        elif zipfile.is_zipfile(path):
            try:
                with zipfile.ZipFile(path) as z:
                    for name in names:
                        got = None
                        try:
                            with z.open(name) as f:
                                head = f.read(64 * 1024)
                                got = image_size(head)
                                if got is None and len(head) == 64 * 1024:   # jpeg con tanti metadati davanti
                                    got = image_size(head + f.read(4 * 1024 * 1024))
                        except (KeyError, OSError, zipfile.BadZipFile):
                            pass
                        sizes.append(got)
            except (zipfile.BadZipFile, OSError):
                sizes = []
        else:                                            # rar e 7z: solo se già estratti per il lettore
            work = self._work(row)
            if (work / ".fatto").exists():
                for name in names:
                    f = work / name
                    try:
                        with open(f, "rb") as fh:
                            sizes.append(image_size(fh.read(256 * 1024)))
                    except OSError:
                        sizes.append(None)
            else:
                return [None] * len(names)              # non si ricorda: alla prossima apertura ci sono
        out = [round(s[0] / s[1], 3) if s and s[0] and s[1] else None for s in sizes]
        out += [None] * (len(names) - len(out))
        cache[key] = out[:len(names)]
        if len(cache) > 50:
            cache.pop(next(iter(cache)))
        return cache[key]

    # --- epub
    def chapters(self, row) -> list[dict]:
        got = _opf(Path(row["path"]))
        if not got:
            return []
        name, opf = got
        base = PurePosixPath(name).parent
        items = {it.get("id"): it for it in opf.findall("opf:manifest/opf:item", _NS)}
        out = []
        for ref in opf.findall("opf:spine/opf:itemref", _NS):
            it = items.get(ref.get("idref"))
            if it is None or "html" not in (it.get("media-type") or ""):
                continue
            href = it.get("href")
            out.append({"href": str(base / href) if str(base) != "." else href})
        return out

    def chapter(self, row, index: int) -> str | None:
        """Il capitolo come HTML da mostrare in una cornice senza script: le immagini dentro (data:)."""
        import base64
        import html as _html
        chs = self.chapters(row)
        if not 0 <= index < len(chs):
            return None
        member = chs[index]["href"]
        try:
            with zipfile.ZipFile(row["path"]) as z:
                text = z.read(member).decode("utf-8", "replace")
                folder = PurePosixPath(member).parent

                def inline(m):
                    attr, src = m.group(1), _html.unescape(m.group(2))
                    target = str(PurePosixPath(os.path.normpath(str(folder / src)).replace("\\", "/")))
                    try:
                        data = z.read(target)
                    except KeyError:
                        return m.group(0)
                    mime = _MIME.get(PurePosixPath(target).suffix.lower(), "image/jpeg")
                    return f'{attr}="data:{mime};base64,{base64.b64encode(data).decode()}"'
                text = re.sub(r'((?:src|xlink:href|href))="([^"]+\.(?:jpe?g|png|gif|webp|svg))"', inline, text, flags=re.I)
        except (zipfile.BadZipFile, KeyError, OSError):
            return None
        text = re.sub(r"<script\b.*?</script>", "", text, flags=re.I | re.S)
        text = re.sub(r"<link\b[^>]*>", "", text, flags=re.I)
        m = re.search(r"<body\b[^>]*>(.*)</body>", text, flags=re.I | re.S)
        return m.group(1) if m else text


def agent_request(row, reader: "Reader", pages: int = 3) -> dict:
    """Cosa mandare all'agente per riconoscere un file: le prime pagine (rimpicciolite) e, per gli
    epub, la copertina e l'inizio del testo."""
    import base64
    path = Path(row["path"])
    out = {"tipo": row["tipo"], "file": path.name, "cartella": "/".join(path.parts[-3:-1]),
           "attuali": {k: row[k] for k in ("serie", "edizione", "numero", "titolo", "autore", "editore", "anno") if row[k]},
           "pagine": []}
    imgs = []
    if row["formato"] == "epub":
        c = epub_cover(path)
        if c:
            imgs.append(c)
        text = []
        for i in range(min(3, len(reader.chapters(row)))):
            html = reader.chapter(row, i) or ""
            html = re.sub(r"data:[^\"']+", "", html)
            text.append(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip())
        out["testo"] = " ".join(text)[:6000]
    else:
        for i in range(min(pages, len(reader.pages(row)))):
            got = reader.page(row, i)
            if got:
                imgs.append(got[0])
    for data in imgs:
        small = thumbnail(data, width=1100) or (data if len(data) <= 3 * 1024 * 1024 else None)
        if small:
            out["pagine"].append(base64.b64encode(small).decode())
    return out


# ------------------------------------------------------------------ riferimenti incrociati

def _key(s: str | None) -> str:
    return norm_key(re.sub(r"\(\d{4}\)", "", s or "")).replace("-", "")


def _same_work(a: str | None, b: str | None) -> bool:
    """Stesso titolo per intero (a meno di maiuscole, punteggiatura, accenti e anno tra parentesi).
    Niente prefissi né parole in comune: «I Cavalieri dello Zodiaco - The Lost Canvas» NON è la serie
    TV «I Cavalieri dello Zodiaco». Libri e fumetti non hanno id esterni da confrontare con film e
    serie, quindi meglio non suggerire niente che suggerire un'altra opera."""
    ka, kb = _key(a), _key(b)
    return bool(ka) and ka == kb


def related_readings(db, titles: list[str]) -> list[dict]:
    """Libri e fumetti che hanno lo stesso titolo (o la stessa serie) di un film o di una serie."""
    out, seen_series = [], set()
    for r in db.conn.execute("SELECT * FROM letture ORDER BY serie, ordine, titolo"):
        names = [r["titolo"], r["serie"]] if r["tipo"] == "libro" else [r["serie"]]
        if not any(_same_work(n, t) for n in names for t in titles if t):
            continue
        if r["tipo"] == "fumetto":                    # dei fumetti basta la serie, una volta
            if r["serie"] in seen_series:
                continue
            seen_series.add(r["serie"])
        out.append({"id": r["id"], "tipo": r["tipo"], "titolo": r["titolo"] if r["tipo"] == "libro" else r["serie"],
                    "autore": r["autore"], "categoria": r["categoria"]})
        if len(out) >= 12:
            break
    return out


def related_titles(db, row) -> list[dict]:
    """Film e serie in libreria con lo stesso titolo di un libro o della serie di un fumetto."""
    names = [row["titolo"], row["serie"]] if row["tipo"] == "libro" else [row["serie"]]
    out = []
    for table, tipo in (("movies", "film"), ("shows", "serie")):
        for m in db.conn.execute(f"SELECT id, title, title_local, year, poster FROM {table}"):
            if any(_same_work(n, t) for n in names for t in (m["title"], m["title_local"]) if n and t):
                out.append({"tipo": tipo, "id": m["id"], "titolo": m["title_local"] or m["title"], "anno": m["year"],
                            "poster": m["poster"]})
    return out[:12]


_GUESS = re.compile(r"(?i)fumett|comic|manga|graphic|libr[io]|books?|e-?book|epub|letture")


def folder_suggestions(settings) -> list[dict]:
    """Cartelle accanto alla libreria che sembrano di fumetti o libri (per aggiungerle con un clic)."""
    roots = {Path(r).parent for r in (*settings.radici_serie(), *settings.radici_film())}
    used = {f for c in (settings.categorie or ()) for f in (c.get("cartella"), *(c.get("altre_cartelle") or ()))}
    out = []
    for root in sorted(roots):
        try:
            children = sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith((".", "@", "#")))
        except OSError:
            continue
        for d in children:
            if str(d) in used or not _GUESS.search(d.name):
                continue
            tipo = "libri" if re.search(r"(?i)libr[io]|books?|e-?book|epub|letture", d.name) else "fumetti"
            nome = d.name.strip("_ ") or d.name
            taken = {c["nome"] for c in (settings.categorie or ())} | {x["nome"] for x in out}
            if nome in taken:                      # stesso nome su un altro disco: si aggiunge da dove viene
                nome = f"{nome} ({root.name})"
            out.append({"cartella": str(d), "nome": nome, "tipo": tipo})
    return out[:20]


def series_key(s: str | None) -> str:
    """Il nome di una serie per confrontarlo (minuscole, solo lettere e numeri)."""
    return re.sub(r"\W+", "", (s or "").lower())


def library_series(db, scaffale: str) -> dict:
    """series_key -> {serie, edizioni, albi, cartella} delle serie della libreria in quel catalogo."""
    from collections import Counter
    out: dict = {}
    for r in db.conn.execute("SELECT serie, edizione, path FROM letture WHERE categoria = ? AND serie IS NOT NULL", (scaffale,)):
        e = out.setdefault(series_key(r["serie"]), {"serie": r["serie"], "edizioni": Counter(), "albi": 0, "cartelle": Counter()})
        e["albi"] += 1
        e["edizioni"][r["edizione"] or ""] += 1
        e["cartelle"][str(Path(r["path"]).parent)] += 1
    for e in out.values():
        e["cartella"] = e["cartelle"].most_common(1)[0][0] if e["cartelle"] else None
    return out
