"""Controllo di un file video dal pannello: dettagli tecnici, fotogrammi e uno spezzone guardabile.

Serve a confrontare due copie dello stesso titolo e a scoprire i fake (un trailer o un altro
film con il nome giusto, un video corto, una risoluzione diversa da quella promessa nel nome).
Lo spezzone è convertito al volo in MP4 H.264 480p: il browser lo riproduce qualunque sia il
formato originale (AVI, MKV, HEVC...). Si leggono solo video dentro le cartelle della libreria.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from castarr.config import Settings
from castarr.scanner import VIDEO_EXTS

CLIP_SECONDS = 20


class MediaError(ValueError):
    pass


def _roots(settings: Settings) -> list[str]:
    from castarr import archivi
    roots = [*settings.radici_serie(), *settings.radici_film(), *archivi.roots(settings)]
    return [os.path.realpath(r) for r in roots if r]


def check_path(settings: Settings, path: str) -> Path:
    """Il file esiste, è un video ed è dentro la libreria (niente ../ né file di sistema)."""
    real = os.path.realpath(path or "")
    if not any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in _roots(settings)):
        raise MediaError("il file non è dentro le cartelle della libreria")
    p = Path(real)
    if p.suffix.lower() not in VIDEO_EXTS or not p.is_file():
        raise MediaError("non è un file video")
    return p


def _num(x, cast=float):
    try:
        return cast(x)
    except (TypeError, ValueError):
        return None


def _fps(rate: str | None) -> float | None:
    if not rate or "/" not in rate:
        return _num(rate)
    a, b = rate.split("/", 1)
    a, b = _num(a), _num(b)
    return round(a / b, 3) if a and b else None


def details(p: Path, ffprobe: str = "ffprobe") -> dict:
    res = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    if res.returncode != 0:
        raise MediaError(f"ffprobe non legge il file: {res.stderr.strip()[:200]}")
    data = json.loads(res.stdout or "{}")
    fmt = data.get("format") or {}
    size = p.stat().st_size
    duration = _num(fmt.get("duration")) or 0.0
    video, audio, subs = [], [], []
    for s in data.get("streams") or []:
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        kind = s.get("codec_type")
        if kind == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            video.append({"codec": s.get("codec_name"), "profilo": s.get("profile"), "larghezza": s.get("width"),
                          "altezza": s.get("height"), "fps": _fps(s.get("avg_frame_rate") or s.get("r_frame_rate")),
                          "bitrate": _num(s.get("bit_rate") or tags.get("bps") or tags.get("bps-eng"), int),
                          "hdr": s.get("color_transfer") in ("smpte2084", "arib-std-b67"), "pix_fmt": s.get("pix_fmt")})
        elif kind == "audio":
            audio.append({"codec": s.get("codec_name"), "lingua": tags.get("language") or "?", "canali": s.get("channels"),
                          "titolo": tags.get("title") or "", "bitrate": _num(s.get("bit_rate") or tags.get("bps"), int)})
        elif kind == "subtitle":
            subs.append({"codec": s.get("codec_name"), "lingua": tags.get("language") or "?", "titolo": tags.get("title") or "",
                         "forzati": bool((s.get("disposition") or {}).get("forced"))})
    out = {"percorso": str(p), "nome": p.name, "byte": size, "durata": round(duration, 1),
           "contenitore": fmt.get("format_long_name") or fmt.get("format_name"),
           "bitrate": _num(fmt.get("bit_rate"), int) or (int(size * 8 / duration) if duration else None),
           "titolo_interno": (fmt.get("tags") or {}).get("title") or "",
           "video": video, "audio": audio, "sottotitoli": subs}
    out["sospetti"] = suspicious(out)
    return out


def suspicious(d: dict) -> list[str]:
    """Segnali tipici di un fake o di una copia scadente."""
    warn = []
    dur, name = d["durata"] or 0, d["nome"].lower()
    if not d["video"]:
        warn.append("nessuna traccia video")
    if dur and dur < 15 * 60:
        warn.append(f"dura solo {int(dur // 60)} minuti: per un film è troppo poco (trailer o campione?)")
    if dur and d["byte"] / dur < 40_000:
        warn.append("pochissimi dati al secondo: qualità molto bassa")
    if d["video"]:
        h = d["video"][0].get("altezza") or 0
        for promised, minimum in ((2160, 1500), (1080, 900), (720, 600)):
            if re.search(rf"\b{promised}p\b", name) and h and h < minimum:
                warn.append(f"il nome dice {promised}p ma il video è alto {h} pixel")
                break
    langs = {a["lingua"] for a in d["audio"]}
    if re.search(r"\bita\b|italian", name) and d["audio"] and not langs & {"ita", "it", "?", "und"}:
        warn.append("il nome dice ITA ma nessuna traccia audio è in italiano (" + ", ".join(sorted(langs)) + ")")
    if not d["audio"]:
        warn.append("nessuna traccia audio")
    return warn


def frame(p: Path, fraction: float, duration: float, ffmpeg: str = "ffmpeg") -> bytes:
    """Un fotogramma JPEG a quel punto del video (0..1), largo 480 pixel."""
    at = max(0.0, min(0.98, fraction)) * max(duration, 1.0)
    res = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{at:.1f}", "-i", str(p), "-frames:v", "1",
                          "-vf", "scale=480:-2", "-f", "image2", "-c:v", "mjpeg", "-q:v", "5", "pipe:1"],
                         capture_output=True, timeout=60, check=False)
    if res.returncode != 0 or not res.stdout:
        raise MediaError("fotogramma non estratto: " + res.stderr.decode("utf-8", "replace").strip()[:200])
    return res.stdout


def clip(p: Path, start: float, seconds: int = CLIP_SECONDS, ffmpeg: str = "ffmpeg") -> bytes:
    """Spezzone MP4 (H.264 480p, AAC stereo) che ogni browser sa riprodurre."""
    res = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{max(0.0, start):.1f}", "-i", str(p), "-t", str(seconds),
                          "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "veryfast",
                          "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", "-b:a", "128k",
                          "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"],
                         capture_output=True, timeout=180, check=False)
    if res.returncode != 0 or not res.stdout:
        raise MediaError("spezzone non creato: " + res.stderr.decode("utf-8", "replace").strip()[:200])
    return res.stdout
