"""File più grandi della libreria: cosa pesa troppo e quanto si risparmierebbe convertendolo.

Per ogni file si guarda:
  - lingue audio in più (quelle che le regole di Pinakes non terrebbero: né la mia né l'originale);
  - sottotitoli in più;
  - qualità oltre lo standard: bitrate video molto sopra quello tipico per la sua risoluzione,
    o una risoluzione oltre il formato scelto (es. 4K con un Chromecast HD);
  - compatibilità con il formato scelto (Impostazioni → Formato).
La stima del file dopo la conversione usa un bitrate tipico per codec e risoluzione:
è un ordine di grandezza, non una promessa.

«Riduci» converte il file nella cartella di lavoro con le stesse regole dell'import (tracce e
formato), forzando la ricodifica del video se è troppo pesante; il nuovo file prende il posto del
vecchio solo se ffmpeg è andato bene, la verifica (tracce, durata) è passata ed è davvero più piccolo.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import replace
from pathlib import Path

from castarr import caps as caps_mod
from castarr import languages
from castarr.config import Settings
from castarr.db import Database
from castarr.planner import build_plan
from castarr.presets import PRESETS, Preset
from castarr.probe import probe
from castarr.rules import select_tracks

CACHE = "analisi_file"       # {percorso: {"k": "dimensione:mtime", "a": analisi}}
QUEUE = "riduzioni_in_coda"  # [percorso, ...]: quelli scelti e non ancora fatti (sopravvive ai riavvii)


def queue_get(db: Database) -> list[tuple[str, str | None]]:
    """[(percorso, formato o None = quello delle Impostazioni)]"""
    return [(x, None) if isinstance(x, str) else (x[0], x[1]) for x in (db.get_json(QUEUE) or [])]


def queue_add(db: Database, paths: list[str], formato: str | None = None) -> None:
    q = queue_get(db)
    have = {p for p, _ in q}
    db.set_json(QUEUE, [list(x) for x in q] + [[p, formato] for p in paths if p not in have])
    db.commit()


def queue_remove(db: Database, path: str) -> None:
    db.set_json(QUEUE, [list(x) for x in queue_get(db) if x[0] != path])
    from castarr.regole import OPZIONI_KEY
    opts = db.get_json(OPZIONI_KEY) or {}
    if opts.pop(path, None) is not None:
        db.set_json(OPZIONI_KEY, opts)
    db.commit()

# bitrate video tipici (bit/s) per un file «normale» alla risoluzione data
STD = {"hevc": {2160: 14e6, 1080: 3.5e6, 720: 1.8e6, 0: 1.0e6},
       "h264": {2160: 25e6, 1080: 6.0e6, 720: 3.0e6, 0: 1.6e6}}
AUDIO_RATE = {"aac_stereo": 192e3, "surround": 640e3}


def _std_rate(codec: str, height: int) -> float:
    table = STD.get(codec, STD["h264"])
    for h in (2160, 1080, 720):
        if height >= h * 0.85:
            return table[h]
    return table[0]


def owners(db: Database) -> dict[str, dict]:
    """percorso del file -> titolo a cui appartiene (con la lingua originale)."""
    out: dict[str, dict] = {}
    for r in db.conn.execute(
            "SELECT e.file_path, s.id, s.title, s.language, e.season, e.number FROM episodes e "
            "JOIN shows s ON s.id = e.show_id WHERE e.file_path IS NOT NULL"):
        o = out.setdefault(r[0], {"tipo": "serie", "id": r[1], "titolo": r[2], "lingua": r[3], "episodi": []})
        o["episodi"].append(f"S{r[4]:02d}E{r[5]:02d}")
    for r in db.conn.execute("SELECT file_path, id, title, language FROM movies WHERE file_path IS NOT NULL"):
        out[r[0]] = {"tipo": "film", "id": r[1], "titolo": r[2], "lingua": r[3], "episodi": []}
    return out


def target_preset(settings: Settings, force_video: bool) -> Preset:
    """Il formato della riduzione: quello del tuo dispositivo (Impostazioni → Formato), così il
    file parte sempre senza ricodifica al momento della visione.
    - lingue: quelle che le regole non tengono vanno via; l'audio si copia se il dispositivo lo
      legge (AAC, AC3, EAC3), altrimenti si converte (DTS, TrueHD -> EAC3 5.1 + AAC stereo);
    - video: si ricodifica solo se è troppo pesante, oltre la risoluzione preferita o non adatto
      al dispositivo; nel codec migliore che il dispositivo accetta (HEVC 10 bit se lo legge),
      in qualità «alta»; l'HDR resta HDR se il dispositivo lo supporta."""
    p = PRESETS[settings.formato]
    if not force_video:
        return p                                     # il video si copia (se adatto): via solo le tracce in più
    hmax = min(settings.risoluzione_preferita or 1080, p.max_height)
    codec = "hevc" if "hevc" in p.video_ok_codecs or p.video_target == "hevc" else (p.video_target or "h264")
    return replace(p, video_target=codec, video_ok_codecs=(), max_bit_depth={codec: 10 if codec == "hevc" else 8},
                   max_height=hmax, max_width=min(p.max_width, int(hmax * 16 / 9)),
                   crf=17 if codec == "hevc" else p.crf)   # «alta»: VAAPI qp 19 (provato su Thunderbolts)


_RES = re.compile(r"(?i)(?<![0-9a-z])(2160p|4320p|1440p|1080p|720p|4k|uhd)(?![0-9a-z])")
_QUALITY = re.compile(r"(?i)(?<![0-9a-z])(remux|bluray|blu-ray|bdrip|brrip|webdl|web-dl|webrip|hdtv)-(\d{3,4}p)(?![0-9a-z])")
_BIG = re.compile(r"(?i)[ ._-](2160p|4320p|1440p|4k|uhd)(?![0-9a-z])")
_REMUX = re.compile(r"(?i)[ ._-]remux(?![0-9a-z])")
_H264 = re.compile(r"(?i)(?<![0-9a-z])(x264|h\.?264|avc)(?![0-9a-z])")


def renamed(name: str, height: int, video_changed: bool, codec: str) -> str | None:
    """Il nome del file dopo la riduzione, o None se non si sa cambiarlo con sicurezza.
    Si toccano solo pezzi riconoscibili: la qualità alla Radarr («Remux-2160p» -> «Bluray-1080p»),
    oppure la risoluzione e «REMUX» nei nomi da release, e il codec se il video è stato ricodificato.
    Tutto il resto (titolo, anno, lingue, gruppo) resta com'è."""
    if not video_changed:
        return None
    stem, dot, ext = name.rpartition(".")
    if not dot:
        return None
    new = f"{height}p"
    m = _QUALITY.search(stem)
    if m:                                                        # nome alla Radarr/Sonarr
        q = m.group(1)
        q = "Bluray" if q.lower() == "remux" and codec else q      # ricodificato: non è più un remux
        stem = stem[:m.start()] + f"{q}-{new}" + stem[m.end():]
    else:
        if not _RES.search(stem):
            return None                                          # formato che non riconosco: non si tocca
        stem = _RES.sub(new, stem, count=1)
        stem = _BIG.sub("", stem)                                # altri «UHD», «4K» rimasti: via
        if codec:
            stem = _REMUX.sub("", stem)
    if codec == "hevc":
        stem = _H264.sub(lambda x: "x265" if x.group(1).lower() == "x264" else "HEVC", stem)
    out = f"{stem}.{ext}"
    return None if out == name else out


def analyze_file(path: str, settings: Settings, original_language: str | None,
                 ffprobe: str = "ffprobe") -> dict:
    media = probe(path, ffprobe)
    size = Path(path).stat().st_size
    dur = media.duration or 0.0
    sel = select_tracks(media, settings, original_language)
    base = PRESETS[settings.formato]
    plan = build_plan(media, sel, settings, base, caps_mod.Capabilities(), output=Path(path))
    kept = {s.source.index for s in plan.streams}
    vids = [s for s in media.of_kind("video") if not s.attached_pic]
    v = vids[0] if vids else None
    total_rate = size * 8 / dur if dur else 0.0
    audio = [{"lingua": a.language, "codec": a.codec, "canali": a.channels, "titolo": a.title,
              "tenuta": a.index in kept} for a in media.of_kind("audio")]
    subs = [{"lingua": s.language, "codec": s.codec, "tenuto": s.index in kept} for s in media.of_kind("subtitle")]
    # bitrate dell'audio scartato: se non è scritto nel file si stima
    audio_rate = 0.0
    for a in media.of_kind("audio"):
        audio_rate += 640e3 if (a.channels or 2) > 2 else 192e3
    video_rate = max(0.0, total_rate - audio_rate)
    motivi, force = [], False
    if v is not None:
        std = _std_rate(v.codec, v.height)
        if video_rate > std * 1.8:
            motivi.append(f"video {video_rate / 1e6:.1f} Mbit/s: circa {video_rate / std:.0f}× il normale per "
                          f"{v.height}p {v.codec}")
            force = True
        if v.height > (settings.risoluzione_preferita or 1080) * 1.1:
            motivi.append(f"risoluzione {v.height}p oltre la preferita ({settings.risoluzione_preferita}p)")
            force = True
    extra_audio = [a for a in audio if not a["tenuta"]]
    if extra_audio:
        motivi.append(f"{len(extra_audio)} tracce audio in più ("
                      + ", ".join(sorted({a['lingua'] for a in extra_audio})) + ")")
    extra_subs = [s for s in subs if not s["tenuto"]]
    if len(extra_subs) >= 3:
        motivi.append(f"{len(extra_subs)} sottotitoli in più")
    video_incompat = plan.video_transcode
    if video_incompat:
        why = next((s.reason for s in plan.streams if s.kind == "v"), "")
        motivi.append(f"non compatibile con il formato «{settings.formato}»: {why}")
    # stima dopo la conversione
    preset = target_preset(settings, force or video_incompat)
    est = size
    if dur and v is not None:
        if force or video_incompat:
            out_h = min(v.height, preset.max_height)
            new_v = min(video_rate, _std_rate(preset.video_target or "h264", out_h))
        else:
            new_v = video_rate
        kept_audio = [a for a in media.of_kind("audio") if a.index in kept]
        new_a = sum(AUDIO_RATE["aac_stereo"] + (AUDIO_RATE["surround"] if (a.channels or 2) > 2
                                                and preset.surround_copy else 0) for a in kept_audio)
        if preset.audio_mode == "copy":
            new_a = sum(640e3 if (a.channels or 2) > 2 else 192e3 for a in kept_audio)
        est = int((new_v + new_a) * dur / 8)
    est = min(est, size)
    return {"percorso": path, "nome": Path(path).name, "byte": size, "durata": round(dur),
            "video": {"codec": v.codec, "altezza": v.height, "hdr": v.is_hdr,
                      "mbit": round(video_rate / 1e6, 1)} if v else None,
            "audio": audio, "sottotitoli": subs, "motivi": motivi, "ricodifica_video": force or video_incompat,
            "stima_byte": est, "risparmio_byte": size - est,
            "riducibile": size - est > max(200 * 1024**2, size * 0.15)}


def analyze(db: Database, settings: Settings, limit: int = 150, ffprobe: str = "ffprobe",
            workers: int = 4) -> list[dict]:
    """I `limit` file più grandi della libreria, con l'analisi (rifatta solo se il file cambia)."""
    from concurrent.futures import ThreadPoolExecutor
    own = owners(db)
    sized = []
    for p in own:
        try:
            st = os.stat(p)
        except OSError:
            continue
        sized.append((st.st_size, st.st_mtime, p))
    sized.sort(reverse=True)
    top = sized[:limit]
    cache = db.get_json(CACHE) or {}

    def one(item):
        size, mtime, p = item
        k = f"{size}:{int(mtime)}"
        c = cache.get(p)
        if c and c.get("k") == k:
            return p, k, c["a"]
        try:
            return p, k, analyze_file(p, settings, own[p]["lingua"], ffprobe)
        except Exception as e:  # noqa: BLE001 - file illeggibile: lo si dice e si va avanti
            return p, k, {"percorso": p, "nome": Path(p).name, "byte": size, "errore": str(e)[:200],
                          "motivi": [], "risparmio_byte": 0, "stima_byte": size, "riducibile": False}
    out = []
    with ThreadPoolExecutor(workers) as ex:
        for p, k, a in ex.map(one, top):
            cache[p] = {"k": k, "a": a}
            o = own[p]
            out.append({**a, "titolo": o["titolo"], "tipo": o["tipo"], "titolo_id": o["id"],
                        "episodi": o["episodi"], "su_archivio": _in_archive(settings, p)})
    keep = {p for _, _, p in top}
    db.set_json(CACHE, {p: v for p, v in cache.items() if p in keep})
    db.commit()
    return out


def _in_archive(settings: Settings, p: str) -> bool:
    from castarr import archivi
    return archivi.in_archive(settings, p)


def shrink(db: Database, settings: Settings, path: str, progress=None,
           ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe", formato: str | None = None) -> dict:
    """Converte il file e, se è andata bene ed è più piccolo, lo mette al posto dell'originale.
    formato: quello scelto per questa riduzione (None = quello delle Impostazioni)."""
    if formato and formato in PRESETS:
        settings = replace(settings, formato=formato)
    from castarr.runner import run as run_plan
    from castarr.unmatched import _log, _safe_move
    own = owners(db).get(path)
    if own is None:
        raise ValueError("questo file non è collegato a nessun titolo")
    from castarr import qualita
    settings = qualita.settings_for(db, settings, own["tipo"], own["id"])   # risoluzione e lingue del catalogo/titolo
    from castarr.regole import OPZIONI_KEY
    rule = (db.get_json(OPZIONI_KEY) or {}).get(path) or {}                 # quelle della regola che l'ha messo in coda
    if rule:
        settings = replace(settings, **{k: v for k, v in (("lingue_tieni", rule.get("lingue")),
                                                         ("risoluzione_preferita", rule.get("risoluzione"))) if v})
    src = Path(path)
    before = src.stat().st_size
    info = analyze_file(path, settings, own["lingua"], ffprobe)
    media = probe(src, ffprobe)
    sel = select_tracks(media, settings, own["lingua"])
    preset = target_preset(settings, info["ricodifica_video"])
    # sistemare un file per il dispositivo (es. audio DTS -> EAC3) conviene anche se non si risparmia
    compat = PRESETS[settings.formato]
    compat_plan = build_plan(media, sel, settings, compat, caps_mod.Capabilities(), output=src)
    only_compat = not info["ricodifica_video"] and any(
        s.kind in ("v", "a") and not s.is_copy for s in compat_plan.streams)
    work = Path(settings.cartella_lavoro) if settings.cartella_lavoro else src.parent
    work.mkdir(parents=True, exist_ok=True)
    tmp_out = work / f"{src.stem}.castarr-ridotto.{preset.container}"
    plan = build_plan(media, sel, settings, preset, caps_mod.detect(ffmpeg), output=tmp_out)
    if plan.is_noop:
        raise ValueError("niente da ridurre: il file è già come lo vorrebbe Pinakes")
    t0 = time.time()
    from castarr.importer import run_with_fallback
    run_with_fallback(plan, lambda: build_plan(media, sel, settings, preset, caps_mod.detect(ffmpeg),
                                               output=tmp_out, gpu_decode=False),
                      media, keep_original=True, ffmpeg=ffmpeg, ffprobe=ffprobe,
                      on_progress=(lambda f: progress(f"{src.name}: {f * 100:.0f}%" + _eta(f, t0, media.duration))) if progress else None)
    if plan.subfix:   # sottotitoli ASS -> SRT pulito (il file resta nella cartella di lavoro)
        from castarr import subfix
        subfix.convert_file(tmp_out, work, ffmpeg, ffprobe)
    after = tmp_out.stat().st_size
    if after >= before * (1.10 if only_compat else 0.95):
        tmp_out.unlink(missing_ok=True)
        return {"ridotto": False, "prima": before, "dopo": after,
                "messaggio": f"il file convertito non era più piccolo ({after / 1e9:.1f} GB): tenuto l'originale"}
    dest = src.with_suffix(f".{preset.container}")
    vout = next((s for s in plan.streams if s.kind == "v"), None)
    if vout is not None:
        src_h = vout.source.height
        reencoded = not vout.is_copy
        out_h = min(src_h, preset.max_height) if reencoded else src_h
        # ricodificato: risoluzione, «Remux» e codec; copiato: solo una risoluzione sbagliata nel nome
        nicer = renamed(dest.name, out_h, True, (preset.video_target or "") if reencoded else "")
        if nicer:
            dest = dest.with_name(nicer)
    if dest != src and dest.exists():
        tmp_out.unlink(missing_ok=True)
        raise ValueError(f"esiste già {dest.name}: non lo sovrascrivo")
    _safe_move(tmp_out, dest)            # copia sicura (.castarr-part) e poi rinomina: sostituisce il vecchio
    if dest != src:
        src.unlink(missing_ok=True)
        _rename_sidecars(src, dest)
        if own["tipo"] == "film":
            db.conn.execute("UPDATE movies SET file_path = ? WHERE file_path = ?", (str(dest), path))
        else:
            db.conn.execute("UPDATE episodes SET file_path = ? WHERE file_path = ?", (str(dest), path))
    cache = db.get_json(CACHE) or {}
    cache.pop(path, None)
    db.set_json(CACHE, cache)
    _log(db, own["titolo"], "aggiorna", path, str(dest))
    db.commit()
    return {"ridotto": True, "prima": before, "dopo": after, "percorso": str(dest),
            "minuti": round((time.time() - t0) / 60),
            "messaggio": f"{src.name}: da {before / 1e9:.1f} a {after / 1e9:.1f} GB"}


def _eta(frac: float, t0: float, duration: float | None) -> str:
    """« · 1,2× · mancano 1 h 40 min»: velocità rispetto al tempo reale e tempo che manca."""
    spent = time.time() - t0
    if frac <= 0.005 or spent < 20:
        return ""
    left = spent * (1 - frac) / frac
    h, m = int(left // 3600), int(left % 3600 // 60)
    speed = f" · {frac * duration / spent:.1f}×".replace(".", ",") if duration else ""
    return speed + " · mancano " + (f"{h} h {m} min" if h else f"{max(m, 1)} min")


def _rename_sidecars(old: Path, new: Path) -> None:
    """Sottotitoli esterni, miniature e .nfo con lo stesso nome del video seguono il nuovo nome."""
    if old.stem == new.stem:
        return
    for f in old.parent.iterdir():
        if f.is_file() and f.name.startswith(old.stem) and f.name[len(old.stem):len(old.stem) + 1] in (".", "-"):
            target = new.with_name(new.stem + f.name[len(old.stem):])
            if not target.exists():
                try:
                    f.rename(target)
                except OSError:
                    pass


def in_window(fascia: str | None, now=None) -> bool:
    """«01:00-07:00» (anche a cavallo della mezzanotte, es. 22:00-06:00); vuota o scritta male = sempre."""
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*-\s*(\d{1,2})(?::(\d{2}))?\s*", fascia or "")
    if not m:
        return True
    from datetime import datetime
    now = now or datetime.now()
    a = int(m.group(1)) * 60 + int(m.group(2) or 0)
    b = int(m.group(3)) * 60 + int(m.group(4) or 0)
    t = now.hour * 60 + now.minute
    return a <= t < b if a <= b else (t >= a or t < b)


def shrink_many(db: Database, settings: Settings, paths: list[str], progress=None, after_each=None,
                formato: str | None = None, sleep=time.sleep) -> dict:
    done = {"ridotti": 0, "byte_liberati": 0, "errori": [], "non_ridotti": []}
    for i, p in enumerate(paths, 1):
        while not in_window(getattr(settings, "riduzioni_fascia", None)):
            if progress:
                progress(f"{i}/{len(paths)} in attesa della fascia {settings.riduzioni_fascia}")
            sleep(60)
        if not Path(p).exists():        # già ridotto (es. prima di un riavvio) o tolto
            if after_each:
                after_each(p)
            continue
        def prog(msg, i=i):
            if progress:
                progress(f"{i}/{len(paths)} {msg}")
        try:
            r = shrink(db, settings, p, prog, formato=formato)
            if r["ridotto"]:
                done["ridotti"] += 1
                done["byte_liberati"] += r["prima"] - r["dopo"]
            else:
                done["non_ridotti"].append(f"{Path(p).name}: {r['messaggio']}")
        except Exception as e:  # noqa: BLE001
            done["errori"].append(f"{Path(p).name}: {e}")
        if after_each:
            after_each(p)
    return done
