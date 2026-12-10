"""Player integrato: film ed episodi guardati direttamente dal pannello (issue #20).

Tre modi, scelti per file e per dispositivo (il browser dice quali codec legge):
- «diretto»: il file va bene così (mp4/webm con video e audio che il browser legge, prima traccia audio):
  si manda il file con le richieste a pezzi (Range), si può saltare ovunque.
- «remux»: il video va bene ma il contenitore (mkv) o l'audio no (AC3, DTS, un'altra traccia): ffmpeg copia
  il video e converte solo l'audio in AAC stereo, in un mp4 a frammenti mandato man mano. Costa poco.
- «converti»: il video non va (es. HEVC 10 bit su un browser senza HEVC): ffmpeg lo converte in H.264,
  con la scheda video se in Impostazioni c'è l'accelerazione (vaapi, nvenc, qsv).
Negli ultimi due modi per saltare si riparte da quel punto (?da=secondi).

I sottotitoli di testo (interni o .srt/.vtt accanto al file) si danno in WebVTT. Quelli a immagini
(PGS dei Blu-ray, VobSub dei DVD) il browser non li sa mostrare: se li scegli si stampano nel video,
che quindi si converte («converti»), come fanno i media server.
I link al video sono firmati (scadono dopo qualche ora): il tag <video> non può mandare il token di sessione.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import subprocess
import time
from pathlib import Path

DIRECT_EXT = {".mp4", ".m4v", ".mov", ".webm"}
AUDIO_OK = {"aac", "mp3", "opus", "vorbis"}
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
SUB_EXT = {".srt", ".vtt", ".ass", ".ssa"}
INTRO = re.compile(r"\b(intro|opening|sigla|op|recap|riassunto)\b", re.I)
VALID_SECONDS = 8 * 3600


class PlayerError(RuntimeError):
    pass


# ------------------------------------------------------------------ link firmati

def sign(key: str, tipo: str, rid: int, exp: int) -> str:
    return hmac.new(key.encode(), f"{tipo}:{rid}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def signed(key: str, tipo: str, rid: int, now: float | None = None) -> dict:
    exp = int((now or time.time()) + VALID_SECONDS)
    return {"exp": exp, "t": sign(key, tipo, rid, exp)}


def check(key: str, tipo: str, rid: int, exp, t) -> bool:
    try:
        exp = int(exp)
    except (TypeError, ValueError):
        return False
    return exp > time.time() and hmac.compare_digest(sign(key, tipo, rid, exp), str(t or ""))


# ------------------------------------------------------------------ il file

def probe(path: Path, ffprobe: str = "ffprobe") -> dict:
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                            "-show_chapters", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PlayerError(f"non riesco a leggere il file: {e}") from e
    if r.returncode != 0:
        raise PlayerError("ffprobe non legge il file: " + r.stderr.strip()[:200])
    return json.loads(r.stdout or "{}")


def _lang(s: dict) -> str | None:
    return (s.get("tags") or {}).get("language")


def describe(path: Path, raw: dict) -> dict:
    streams = raw.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio, subs = [], []
    for s in streams:
        tags = s.get("tags") or {}
        if s.get("codec_type") == "audio":
            audio.append({"n": len(audio), "lingua": _lang(s), "codec": s.get("codec_name"), "canali": s.get("channels"),
                          "titolo": tags.get("title"), "predefinita": bool((s.get("disposition") or {}).get("default"))})
        elif s.get("codec_type") == "subtitle":
            subs.append({"n": len(subs), "lingua": _lang(s), "codec": s.get("codec_name"), "titolo": tags.get("title"),
                         "testo": (s.get("codec_name") or "") in TEXT_SUBS,
                         "forzati": bool((s.get("disposition") or {}).get("forced"))})
    external = []
    stem = path.stem.lower()
    try:
        for f in sorted(path.parent.iterdir()):
            if f.suffix.lower() in SUB_EXT and f.name.lower().startswith(stem):
                rest = f.name[len(path.stem):-len(f.suffix)].strip(". _-")
                external.append({"n": len(external), "file": f.name, "lingua": rest.split(".")[0] if rest else None, "testo": True})
    except OSError:
        pass
    chapters = [{"inizio": float(c.get("start_time") or 0), "fine": float(c.get("end_time") or 0),
                 "titolo": (c.get("tags") or {}).get("title") or ""} for c in raw.get("chapters") or []]
    intro = next((c for c in chapters if INTRO.search(c["titolo"]) and c["inizio"] < 900 and 10 < c["fine"] - c["inizio"] < 240), None)
    return {"durata": float((raw.get("format") or {}).get("duration") or 0),
            "video": {"codec": v.get("codec_name"), "larghezza": v.get("width"), "altezza": v.get("height"),
                      "pix_fmt": v.get("pix_fmt"), "profilo": v.get("profile")} if v else None,
            "audio": audio, "sottotitoli": subs, "esterni": external, "capitoli": chapters,
            "sigla": {"inizio": intro["inizio"], "fine": intro["fine"]} if intro else None,
            "contenitore": path.suffix.lower()}


def video_ok(video: dict | None, caps: dict) -> bool:
    if not video:
        return False
    c, pix = video.get("codec"), video.get("pix_fmt") or ""
    if c == "h264":
        return "10" not in pix and "422" not in pix and "444" not in pix      # i browser leggono H.264 a 8 bit 4:2:0
    if c == "hevc":
        return bool(caps.get("hevc")) and ("10" not in pix or bool(caps.get("hevc10")))
    if c == "vp9":
        return bool(caps.get("vp9"))
    if c == "av1":
        return bool(caps.get("av1"))
    return False


def mode(d: dict, caps: dict, audio_n: int = 0) -> str:
    v = video_ok(d["video"], caps)
    a = d["audio"][audio_n] if 0 <= audio_n < len(d["audio"]) else None
    audio_fine = a is None or (a["codec"] in AUDIO_OK and (a["canali"] or 2) <= 2)
    first = audio_n == 0
    if v and audio_fine and first and d["contenitore"] in DIRECT_EXT and not (d["video"]["codec"] == "hevc" and d["contenitore"] == ".webm"):
        return "diretto"
    return "remux" if v else "converti"


def _video_args(settings, d: dict, max_h: int) -> tuple[list, str, list]:
    """(opzioni prima di -i, catena di filtri, opzioni del codificatore) per convertire in H.264."""
    acc = getattr(settings, "accelerazione", "none") or "none"
    h = min(int((d.get("video") or {}).get("altezza") or 1080), max_h)
    if acc == "vaapi":
        dev = getattr(settings, "dispositivo_vaapi", None) or "/dev/dri/renderD128"
        return (["-vaapi_device", dev], f"format=nv12|vaapi,hwupload,scale_vaapi=w=-2:h={h}:format=nv12",
                ["-c:v", "h264_vaapi", "-b:v", "8M", "-maxrate", "10M"])
    if acc == "nvenc":
        return ([], f"scale=-2:{h},format=yuv420p", ["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "8M", "-maxrate", "10M"])
    if acc == "qsv":
        return ([], f"scale=-2:{h},format=nv12", ["-c:v", "h264_qsv", "-b:v", "8M"])
    return ([], f"scale=-2:{h},format=yuv420p", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-tune", "film"])


def image_sub(d: dict, n) -> int | None:
    """Il numero della traccia di sottotitoli a immagini da stampare nel video (None se non c'è o è di testo)."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    return n if any(s["n"] == n and not s.get("testo") for s in d.get("sottotitoli") or []) else None


def command(path: Path, d: dict, how: str, settings, start: float = 0, audio_n: int = 0,
            max_h: int = 1080, ffmpeg: str = "ffmpeg", burn: int | None = None) -> list[str]:
    """Il comando ffmpeg che manda un mp4 a frammenti su stdout (modi «remux» e «converti»).
    burn: traccia di sottotitoli a immagini (PGS, VobSub) da stampare nel video: si converte per forza."""
    burn = image_sub(d, burn)
    if burn is not None:
        how = "converti"
    if how == "remux":
        pre, chain, vargs = [], None, ["-c:v", "copy"]
        if (d.get("video") or {}).get("codec") == "hevc":
            vargs += ["-tag:v", "hvc1"]
    else:
        pre, chain, vargs = _video_args(settings, d, max_h)
    cmd = [ffmpeg, "-v", "error", "-nostdin", *pre]
    if start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", str(path)]
    if burn is not None:
        # i sottotitoli a immagini hanno una loro tela (di solito 1920x1080): la si adatta al video senza
        # deformarla, poi la si stampa al centro; finiti i sottotitoli il video va avanti (eof_action=pass)
        v = d.get("video") or {}
        fit = (f"scale={v['larghezza']}:{v['altezza']}:force_original_aspect_ratio=decrease"
               if v.get("larghezza") and v.get("altezza") else "null")
        cmd += ["-filter_complex", f"[0:s:{burn}]{fit}[sub];[0:v:0][sub]overlay=(W-w)/2:(H-h)/2:eof_action=pass:repeatlast=0,"
                                   f"{chain}[v]", "-map", "[v]"]
    else:
        cmd += ["-map", "0:v:0"]
        if chain:
            vargs = ["-vf", chain, *vargs]
    if d["audio"]:
        cmd += ["-map", f"0:a:{max(0, min(audio_n, len(d['audio']) - 1))}", "-c:a", "aac", "-ac", "2", "-b:a", "192k"]
    cmd += [*vargs, "-sn", "-dn", "-map_metadata", "-1", "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "2000000", "pipe:1"]
    return cmd


def keyframe_before(path: Path, t: float, ffprobe: str = "ffprobe") -> float:
    """Copiando il video (remux) ffmpeg riparte dal fotogramma chiave prima di t: il player deve saperlo
    per mostrare il tempo giusto. Si leggono solo i pacchetti (flag K), senza decodificare."""
    if t <= 0:
        return 0.0
    best = None
    for back in (30, 300, None):                    # di solito il fotogramma chiave è a pochi secondi
        interval = f"{max(0.0, t - back):.2f}%{t + 0.05:.2f}" if back else f"%{t + 0.05:.2f}"
        try:
            r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", interval,
                                "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            return t
        for line in r.stdout.splitlines():
            parts = line.split(",")
            if len(parts) < 2 or "K" not in parts[1]:
                continue
            try:
                v = float(parts[0])
            except ValueError:
                continue
            if v <= t + 0.05 and (best is None or v > best):
                best = v
        if best is not None:
            return best
    return 0.0


def subtitle_vtt(path: Path, n: int | None = None, external: str | None = None, ffmpeg: str = "ffmpeg") -> bytes:
    src = path.parent / external if external else path
    if external and (Path(external).name != external or not src.is_file()):
        raise PlayerError("sottotitolo non trovato")
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-i", str(src)]
    if not external:
        cmd += ["-map", f"0:s:{int(n or 0)}"]
    cmd += ["-f", "webvtt", "pipe:1"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise PlayerError(f"sottotitolo non leggibile: {e}") from e
    if r.returncode != 0 or not r.stdout:
        raise PlayerError("sottotitolo non leggibile: " + r.stderr.decode("utf-8", "replace")[-200:])
    return r.stdout


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """«bytes=100-» → (100, size-1). None se non c'è o non vale."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (header or "").strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if m.group(1):
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else size - 1
    else:                                       # gli ultimi N byte
        a, b = max(0, size - int(m.group(2))), size - 1
    if a >= size or a > b:
        return None
    return a, min(b, size - 1)


MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}


# ------------------------------------------------------------------ posizione e visti

KV = "riproduzione"
WATCHED_AT = 0.92            # oltre il 92% (titoli di coda) conta come visto


def _pkey(tipo: str, rid: int, profile: dict | None) -> str:
    return (f"p{profile['id']}:" if profile else "") + f"{tipo}:{rid}"


def position(db, tipo: str, rid: int, profile: dict | None = None) -> float:
    return float(((db.get_json(KV) or {}).get(_pkey(tipo, rid, profile)) or {}).get("pos") or 0)


def save_position(db, tipo: str, rid: int, pos: float, dur: float, path: str, end: bool = False,
                  who: str = "Pinakes", profile: dict | None = None) -> dict:
    data = db.get_json(KV) or {}
    k = _pkey(tipo, rid, profile)
    watched = end or (dur > 0 and pos / dur >= WATCHED_AT)
    if watched:
        data.pop(k, None)
        from castarr import post_watch
        from castarr.db import now_iso
        when = now_iso()
        post_watch.mark_watched(db, [{"percorso": path, "utente": profile["nome"] if profile else who, "quando": when}])
        if profile:
            from castarr import profili
            profili.mark(db, profile["id"], tipo, rid, when)
        # su Trakt al prossimo giro del ciclo, se collegato
        from castarr import film_episodi, trakt_visti
        trakt_visti.enqueue(db, profile["id"] if profile else None, tipo, rid, when)
        film_episodi.mirror(  # speciale e film collegati: visti tutti e due
            db, tipo, rid, when, profile["id"] if profile else None, profile["nome"] if profile else who)
    elif pos > 30:
        data[k] = {"pos": round(pos, 1), "dur": round(dur, 1), "quando": int(time.time())}
    db.set_json(KV, data)
    return {"visto": watched, "posizione": 0 if watched else pos}


def target(db, tipo: str, rid: int) -> dict:
    """Il file da guardare, il titolo da mostrare e cosa viene dopo."""
    if tipo == "film":
        r = db.conn.execute("SELECT id, title, title_local, year, file_path FROM movies WHERE id = ?", (rid,)).fetchone()
        if not r or not r["file_path"]:
            raise PlayerError("il film non è su disco")
        return {"path": r["file_path"], "titolo": (r["title_local"] or r["title"]) + (f" ({r['year']})" if r["year"] else ""), "prossimo": None}
    if tipo == "episodio":
        r = db.conn.execute("SELECT e.id, e.show_id, e.season, e.number, e.title, e.file_path, s.title AS show, s.title_local AS show_local "
                            "FROM episodes e JOIN shows s ON s.id = e.show_id WHERE e.id = ?", (rid,)).fetchone()
        if not r or not r["file_path"]:
            raise PlayerError("l'episodio non è su disco")
        nxt = db.conn.execute("SELECT id, season, number, title FROM episodes WHERE show_id = ? AND file_path IS NOT NULL "
                              "AND (season > ? OR (season = ? AND number > ?)) AND season > 0 ORDER BY season, number LIMIT 1",
                              (r["show_id"], r["season"], r["season"], r["number"])).fetchone()
        label = lambda s, n, t: f"{s}x{n:02d}" + (f" {t}" if t else "")  # noqa: E731
        return {"path": r["file_path"], "titolo": f"{r['show_local'] or r['show']} {label(r['season'], r['number'], r['title'])}",
                "prossimo": {"tipo": "episodio", "id": nxt["id"], "titolo": label(nxt["season"], nxt["number"], nxt["title"])} if nxt else None}
    raise PlayerError("si guardano film ed episodi")
