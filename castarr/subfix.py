"""Sottotitoli ASS/SSA -> SRT, fatto bene, per i lettori TV (Chromecast con Google TV & co.).

I sottotitoli ASS sono «disegnati»: font, colori, posizioni, effetti karaoke, perfino disegni
vettoriali. Le app TV spesso non li sanno mostrare e il lettore li deve stampare nel video,
ricodificando l'episodio al volo: si blocca. Con SRT (testo semplice) no.

La conversione di ffmpeg porta in SRT anche i disegni («m 0 0 l -1 1 ...») e gli effetti lettera
per lettera. Qui invece si tengono solo le battute vere:
  - via le righe con disegni (\\p1) e quelle che dopo la pulizia hanno meno di 2 lettere;
  - via i tag di stile ({...}), \\N diventa a capo;
  - le righe uguali consecutive/sovrapposte si uniscono (gli effetti le ripetono a pezzi).
Poi il file si rimonta copiando video e audio: niente ricodifica, la qualità resta identica.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

_TAG = re.compile(r"\{[^}]*\}")
_DRAW = re.compile(r"\\p[1-9]")
_VECTOR = re.compile(r"^\s*m\s+-?\d+(\.\d+)?\s+-?\d+(\.\d+)?(\s+[mnlbspc]\s|\s)")


def _time(t: str) -> float:
    h, m, s = t.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _srt_time(x: float) -> str:
    ms = int(round(x * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def ass_to_srt(ass: str) -> str:
    """Il testo di un file .ass/.ssa -> testo SRT con le sole battute."""
    fmt, events = None, []
    for line in ass.splitlines():
        if line.startswith("Format:") and fmt is None and "Start" in line and "Text" in line:
            fmt = [f.strip().lower() for f in line[7:].split(",")]
            continue
        if not line.startswith("Dialogue:") or fmt is None:
            continue
        parts = line[9:].split(",", len(fmt) - 1)
        if len(parts) < len(fmt):
            continue
        f = dict(zip(fmt, parts))
        raw = f.get("text", "")
        if _DRAW.search(raw):
            continue                                  # disegno vettoriale
        text = _TAG.sub("", raw).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        text = "\n".join(" ".join(x.split()) for x in text.split("\n")).strip()
        if len(re.sub(r"\W", "", text)) < 2 or _VECTOR.match(text):
            continue                                  # lettere singole degli effetti, residui di disegni
        try:
            start, end = _time(f["start"]), _time(f["end"])
        except (KeyError, ValueError):
            continue
        if end <= start:
            continue
        events.append([start, end, text, f.get("style", "").strip()])
    # stili «karaoke»: quasi tutte le righe sono sillabe (Na / mi / da...): via tutto lo stile
    by_style: dict[str, list] = {}
    for e in events:
        by_style.setdefault(e[3], []).append(e)
    fx = {st for st, es in by_style.items()
          if len(es) >= 10 and sum(len(re.sub(r"\W", "", e[2])) <= 3 for e in es) >= 0.6 * len(es)}
    events = [e[:3] for e in events if e[3] not in fx]
    events.sort(key=lambda e: (e[0], e[1]))
    merged: list[list] = []
    for e in events:
        same = [m for m in merged[-8:] if m[2] == e[2] and e[0] <= m[1] + 0.05]
        if same:                                       # stessa frase ripetuta dagli effetti: una sola
            same[-1][1] = max(same[-1][1], e[1])
            continue
        merged.append(e)
    out = []
    for i, (a, b, t) in enumerate(merged, 1):
        out.append(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{t}\n")
    return "\n".join(out)


def _probe(p: Path, ffprobe: str) -> dict:
    r = subprocess.run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout or "{}")


def convert_file(src: Path, work: Path, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> dict:
    """Sostituisce le tracce ASS/SSA di `src` con SRT puliti (stessa lingua, titolo, predefinita/forzata)
    e toglie i font allegati. Video e audio copiati. Il file finale prende il posto di quello vecchio
    solo se tracce e durata tornano."""
    from castarr.unmatched import _safe_move
    info = _probe(src, ffprobe)
    streams = info.get("streams") or []
    ass = [s for s in streams if s.get("codec_type") == "subtitle" and s.get("codec_name") in ("ass", "ssa")]
    if not ass:
        return {"convertito": False, "messaggio": "nessun sottotitolo ASS"}
    work.mkdir(parents=True, exist_ok=True)
    tmpdir = work / f".subfix-{src.stem[:40]}"
    tmpdir.mkdir(exist_ok=True)
    try:
        srt_files = {}
        for s in ass:
            raw = tmpdir / f"{s['index']}.ass"
            r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(src), "-map", f"0:{s['index']}", "-c:s", "copy", str(raw)],
                               capture_output=True, text=True, check=False)
            if r.returncode != 0:
                raise RuntimeError(f"estrazione sottotitolo {s['index']}: {r.stderr.strip()[:200]}")
            srt = tmpdir / f"{s['index']}.srt"
            srt.write_text(ass_to_srt(raw.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
            srt_files[s["index"]] = srt
        out = tmpdir / f"{src.stem}.mkv"
        cmd = [ffmpeg, "-v", "error", "-y", "-i", str(src)]
        for idx in srt_files:
            cmd += ["-i", str(srt_files[idx])]
        inputs = {idx: n + 1 for n, idx in enumerate(srt_files)}
        maps, meta, nsub, kept = [], [], 0, 0
        for s in streams:
            t = s.get("codec_type")
            if t == "attachment" or t == "data":
                continue                                   # i font servivano solo agli ASS
            if t == "subtitle":
                tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
                disp = s.get("disposition") or {}
                flags = "+".join(k for k in ("default", "forced") if disp.get(k)) or "0"
                if s["index"] in inputs:
                    maps += ["-map", f"{inputs[s['index']]}:0"]
                    meta += [f"-c:s:{nsub}", "srt"]
                else:
                    maps += ["-map", f"0:{s['index']}"]
                    meta += [f"-c:s:{nsub}", "copy"]
                if tags.get("language"):
                    meta += [f"-metadata:s:s:{nsub}", f"language={tags['language']}"]
                if tags.get("title"):
                    meta += [f"-metadata:s:s:{nsub}", f"title={tags['title']}"]
                meta += [f"-disposition:s:{nsub}", flags]
                nsub += 1
            else:
                maps += ["-map", f"0:{s['index']}"]
            kept += 1
        cmd += maps + ["-map_metadata", "0", "-map_chapters", "0", "-c:v", "copy", "-c:a", "copy"] + meta + [str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg: {r.stderr.strip()[-300:]}")
        new = _probe(out, ffprobe)
        d0, d1 = float(info["format"].get("duration") or 0), float(new["format"].get("duration") or 0)
        if len(new.get("streams") or []) != kept or (d0 and abs(d1 - d0) > max(2.0, d0 * 0.01)):
            raise RuntimeError(f"verifica fallita: {len(new.get('streams') or [])} tracce invece di {kept}, durata {d1:.0f}s invece di {d0:.0f}s")
        dest = src.with_suffix(".mkv")
        _safe_move(out, dest)
        if dest != src:
            src.unlink(missing_ok=True)
        return {"convertito": True, "percorso": str(dest), "tracce": len(ass),
                "messaggio": f"{src.name}: {len(ass)} sottotitoli ASS -> SRT"}
    finally:
        for f in tmpdir.glob("*"):
            f.unlink(missing_ok=True)
        tmpdir.rmdir()
