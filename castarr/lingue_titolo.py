"""Le lingue disponibili di un film o di una serie: audio e sottotitoli dei file su disco.

Si leggono con ffprobe (più i sottotitoli esterni accanto al file, es. «Film.ita.srt») e si
ricordano per file in `meta_cache`: si rilegge solo un file che cambia (dimensione o data).
Per una serie si dice anche in quanti episodi c'è ogni lingua.
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from castarr import languages
from castarr.probe import probe

PREFIX = "lingue:"
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx"}
WORKERS = 4


def _external_subs(path: Path) -> list[str]:
    """Le lingue dei sottotitoli esterni accanto al video: «Nome.ita.srt», «Nome.en.forced.srt»."""
    out = []
    stem = path.stem.lower()
    try:
        for f in path.parent.iterdir():
            if f.suffix.lower() not in SUB_EXT or not f.name.lower().startswith(stem):
                continue
            rest = f.name[len(path.stem):-len(f.suffix)].strip(". _-")
            lang = languages.UNKNOWN
            for tok in rest.split("."):
                lang = languages.normalize(tok)
                if lang != languages.UNKNOWN:
                    break
            out.append(lang)
    except OSError:
        pass
    return out


def read_file(path: str, ffprobe: str = "ffprobe") -> dict:
    """{"audio": [...], "sottotitoli": [...]} di un file: codici ISO 639-2, «und» se non è scritta."""
    p = Path(path)
    media = probe(p, ffprobe)
    audio = [a.language for a in media.of_kind("audio") if not a.commentary and not a.visual_impaired]
    subs = [s.language for s in media.of_kind("subtitle")]
    return {"audio": audio, "sottotitoli": subs + _external_subs(p)}


def _cached(db, path: str) -> tuple[dict | None, dict | None]:
    """(lingue, da salvare): da salvare è None se la copia in cache va ancora bene."""
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    k = f"{st.st_size}:{int(st.st_mtime)}"
    row = db.conn.execute("SELECT value FROM meta_cache WHERE key = ?", (PREFIX + path,)).fetchone()
    if row:
        v = json.loads(row["value"])
        if v.get("k") == k:
            return v, None
    return None, {"k": k}


def _files(db, tipo: str, rid: int) -> list[tuple[int | None, str, str | None]]:
    """(id episodio, percorso, lingua già nota) dei file del titolo."""
    if tipo == "film":
        r = db.conn.execute("SELECT file_path, file_lang FROM movies WHERE id = ?", (rid,)).fetchone()
        if r is None:
            raise KeyError("film")
        return [(None, r["file_path"], r["file_lang"])] if r["file_path"] else []
    if db.show(rid) is None:
        raise KeyError("serie")
    return [(r["id"], r["file_path"], r["file_lang"]) for r in db.conn.execute(
        "SELECT id, file_path, file_lang FROM episodes WHERE show_id = ? AND file_path IS NOT NULL", (rid,))]


def _summary(counts: dict[str, int], total: int, mine: str | None) -> list[dict]:
    """[{"codice", "nome", "file", "tutti"}]: dalla lingua più presente (a pari, prima la mia); la sconosciuta in fondo."""
    return [{"codice": c, "nome": languages.name(c), "file": n, "tutti": n == total}
            for c, n in sorted(counts.items(), key=lambda x: (x[0] == languages.UNKNOWN, -x[1], x[0] != mine, languages.name(x[0])))]


def of_title(db, tipo: str, rid: int, mine: str | None = None, ffprobe: str = "ffprobe") -> dict:
    """Le lingue audio e dei sottotitoli di un film o di una serie, con quanti file le hanno."""
    files = _files(db, tipo, rid)
    results: dict[str, dict] = {}
    todo = []
    for _, path, _ in files:
        v, save = _cached(db, path)
        if v is not None:
            results[path] = v
        elif save is not None:
            todo.append((path, save))

    def one(item):
        path, save = item
        try:
            return path, {**save, **read_file(path, ffprobe)}
        except Exception as e:  # noqa: BLE001 - un file illeggibile non ferma gli altri
            return path, {**save, "errore": str(e)[:200]}

    if todo:
        with ThreadPoolExecutor(min(WORKERS, len(todo))) as ex:
            for path, v in ex.map(one, todo):
                results[path] = v
                db.conn.execute("INSERT OR REPLACE INTO meta_cache (key, saved, value) VALUES (?, ?, ?)",
                                (PREFIX + path, time.time(), json.dumps(v)))
    audio: dict[str, int] = {}
    subs: dict[str, int] = {}
    read = missing = 0
    for ep, path, known in files:
        v = results.get(path)
        if v is None:
            missing += 1
            continue
        if "errore" in v:
            continue
        read += 1
        for c in set(v["audio"]):
            audio[c] = audio.get(c, 0) + 1
        for c in set(v["sottotitoli"]):
            subs[c] = subs.get(c, 0) + 1
        # la lingua audio del file (mostrata accanto all'episodio), se non la si sapeva già
        langs = [c for c in v["audio"] if c != languages.UNKNOWN]
        if not known and langs:
            best = mine if mine in langs else langs[0]
            table = "movies" if ep is None else "episodes"
            db.conn.execute(f"UPDATE {table} SET file_lang = ? WHERE id = ?", (best, rid if ep is None else ep))
    db.commit()
    return {"file": len(files), "letti": read, "non_trovati": missing,
            "illeggibili": len(files) - read - missing,
            "audio": _summary(audio, read, mine), "sottotitoli": _summary(subs, read, mine)}
