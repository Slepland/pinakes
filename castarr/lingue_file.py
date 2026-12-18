"""Le lingue dei file su disco: audio e sottotitoli, lette con ffprobe.

Il risultato di ogni file resta nel database (tabella file_lingue), legato a dimensione e data
del file: si rilegge solo se il file cambia. Per una serie con tanti episodi la prima lettura
può durare: `del_titolo` legge per al massimo qualche secondo e dice quanti file mancano, così
il pannello richiede finché non ha finito.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from castarr import languages

SUB_EXT = {".srt", ".vtt", ".ass", ".ssa", ".sub"}
BUDGET = 6.0          # secondi di letture per richiesta


def _code(tags: dict) -> str:
    c = languages.normalize(tags.get("language"))
    if c == languages.UNKNOWN:
        c = languages.guess_from_title(tags.get("title"))
    return c


def _uniq(xs: list[str]) -> list[str]:
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def external_subs(path: Path) -> list[str]:
    """Sottotitoli in file a parte accanto al video: «Film.ita.srt», «Film.en.forced.srt»."""
    out = []
    stem = path.stem.lower()
    try:
        for f in path.parent.iterdir():
            if f.suffix.lower() in SUB_EXT and f.name.lower().startswith(stem) and f != path:
                rest = f.name[len(path.stem):-len(f.suffix)].strip(". _-")
                tokens = rest.replace("_", ".").replace("-", ".").split(".")
                code = next((languages.normalize(t) for t in tokens if t.lower() in languages._ALIASES), languages.UNKNOWN)
                out.append(code)
    except OSError:
        pass
    return out


def read(path: Path, ffprobe: str = "ffprobe") -> dict:
    """{"audio": ["ita", "eng"], "sottotitoli": ["ita"]} di un file (tracce interne ed esterne)."""
    r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json",
                        "-show_entries", "stream=codec_type:stream_tags=language,title:stream_disposition=attached_pic",
                        str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    if r.returncode != 0:
        raise RuntimeError("ffprobe non legge il file: " + r.stderr.strip()[:200])
    audio, subs = [], []
    for s in json.loads(r.stdout or "{}").get("streams") or []:
        tags = s.get("tags") or {}
        if s.get("codec_type") == "audio":
            audio.append(_code(tags))
        elif s.get("codec_type") == "subtitle":
            subs.append(_code(tags))
    return {"audio": _uniq(audio), "sottotitoli": _uniq(subs + external_subs(path))}


def _firma(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_size}:{int(st.st_mtime)}"


def cached(db, path: str) -> dict | None:
    """Le lingue già lette di un file, se il file non è cambiato da allora."""
    row = db.conn.execute("SELECT firma, audio, sottotitoli FROM file_lingue WHERE path = ?", (path,)).fetchone()
    if row is None or row["firma"] != _firma(Path(path)):
        return None
    return {"audio": json.loads(row["audio"]), "sottotitoli": json.loads(row["sottotitoli"])}


def of_file(db, path: str, ffprobe: str = "ffprobe") -> dict | None:
    """Le lingue di un file: dalla copia salvata o lette ora. None se il file non si legge."""
    hit = cached(db, path)
    if hit is not None:
        return hit
    p = Path(path)
    firma = _firma(p)
    if firma is None:
        return None
    try:
        d = read(p, ffprobe)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None
    db.conn.execute("INSERT OR REPLACE INTO file_lingue(path, firma, audio, sottotitoli) VALUES(?, ?, ?, ?)",
                    (path, firma, json.dumps(d["audio"]), json.dumps(d["sottotitoli"])))
    return d


def _files(db, tipo: str, rid: int) -> list[tuple[int | None, str]]:
    if tipo == "film":
        r = db.conn.execute("SELECT file_path FROM movies WHERE id = ?", (rid,)).fetchone()
        return [(None, r[0])] if r and r[0] else []
    rows = db.conn.execute("SELECT id, file_path FROM episodes WHERE show_id = ? AND file_path IS NOT NULL "
                           "ORDER BY season = 0, season DESC, number", (rid,)).fetchall()
    return [(r["id"], r["file_path"]) for r in rows]


def _summary(counts: dict[str, int], total: int, mine: str | None = None) -> list[dict]:
    """La mia lingua per prima, poi le altre dalla più presente; «non indicata» in fondo."""
    order = sorted(counts, key=lambda c: (c == languages.UNKNOWN, c != mine, -counts[c], languages.name(c)))
    return [{"codice": c, "nome": "non indicata" if c == languages.UNKNOWN else languages.name(c),
             "file": counts[c], "tutti": counts[c] >= total} for c in order]


def del_titolo(db, tipo: str, rid: int, budget: float = BUDGET, ffprobe: str = "ffprobe",
               mine: str | None = None) -> dict:
    """Le lingue di un film o di una serie (tutti gli episodi su disco).

    {"audio": [{"codice", "nome", "file", "tutti"}], "sottotitoli": [...], "file": n, "letti": k,
     "mancano": m, "episodi": {"<id>": {"audio": [...], "sottotitoli": [...]}}}
    """
    files = _files(db, tipo, rid)
    start = time.monotonic()
    per_ep, audio, subs = {}, {}, {}
    letti = mancano = 0
    for ep_id, path in files:
        d = cached(db, path)
        if d is None and time.monotonic() - start < budget:
            d = of_file(db, path, ffprobe)
            if d is None and os.path.exists(path):
                continue                      # illeggibile: non lo si conta tra quelli da leggere
        if d is None:
            if os.path.exists(path):
                mancano += 1
            continue
        letti += 1
        for c in d["audio"]:
            audio[c] = audio.get(c, 0) + 1
        for c in d["sottotitoli"]:
            subs[c] = subs.get(c, 0) + 1
        if ep_id is not None:
            per_ep[str(ep_id)] = d
    db.conn.commit()
    return {"audio": _summary(audio, letti, mine), "sottotitoli": _summary(subs, letti, mine), "file": len(files),
            "letti": letti, "mancano": mancano, "episodi": per_ep}
