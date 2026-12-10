"""Esecuzione di un Plan: ffmpeg su file temporaneo, verifica, sostituzione."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from castarr.ffmpeg_cmd import build_command
from castarr.planner import Plan
from castarr.probe import MediaInfo, probe

TEMP_MARKER = ".castarr-tmp"


class ConversionError(RuntimeError):
    pass


def temp_path(out: Path) -> Path:
    # nome nascosto (punto iniziale): i lettori ignorano i file nascosti e non catalogano
    # il file a metà mentre la conversione è in corso
    return out.with_name(f".{out.stem}{TEMP_MARKER}{out.suffix}")


def _verify(source: MediaInfo, out: Path, plan: Plan, ffprobe: str) -> None:
    result = probe(out, ffprobe)
    # si contano solo video, audio e sottotitoli: l'MP4 può aggiungere tracce tecniche
    # (capitoli, timecode) di tipo "data" che non sono un errore
    real = [s for s in result.streams if s.kind in ("video", "audio", "subtitle")]
    expected = sum(1 for s in plan.streams if s.kind != "t")
    if len(real) != expected:
        kinds = ", ".join(f"{s.kind}/{s.codec}" for s in result.streams)
        raise ConversionError(f"verifica fallita: {len(real)} tracce invece di {expected} ({kinds})")
    if source.duration > 0:
        tolerance = max(2.0, source.duration * 0.01)
        if abs(result.duration - source.duration) > tolerance:
            raise ConversionError(
                f"verifica fallita: durata {result.duration:.1f}s invece di {source.duration:.1f}s"
            )


def _place(tmp: Path, out: Path) -> None:
    """Mette il file finito al suo posto in un colpo solo: se viene da un'altra cartella
    (cartella di lavoro) lo copia accanto con un nome nascosto e poi lo rinomina, così
    in libreria compare il file completo, mai uno a metà."""
    if tmp.parent == out.parent:
        os.replace(tmp, out)
        return
    hidden = temp_path(out)
    try:
        os.replace(tmp, hidden)          # stesso disco: istantaneo
    except OSError:
        shutil.copyfile(tmp, hidden)     # disco diverso: copia, poi si cancella l'originale
        if hidden.stat().st_size != tmp.stat().st_size:
            hidden.unlink(missing_ok=True)
            raise ConversionError("copia nella libreria incompleta")
        tmp.unlink()
    os.replace(hidden, out)


def run(plan: Plan, media: MediaInfo, keep_original: bool,
        on_progress: Callable[[float], None] | None = None,
        ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
        work_dir: Path | None = None) -> Path:
    """work_dir: cartella di lavoro fuori dalla libreria (nessun lettore la vede)."""
    out = plan.output
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = temp_path(out)
    if work_dir is not None:
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if os.access(work_dir, os.W_OK):
            tmp = work_dir / tmp.name
        # altrimenti (cartella non scrivibile): si converte accanto al file finale, con il nome
        # nascosto; il problema compare in Sistema → Controlli con il comando per sistemarlo
    cmd = build_command(plan, output=tmp, ffmpeg=ffmpeg, progress=True)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    err_lines: list[str] = []
    drain = threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True)
    drain.start()
    for line in proc.stdout:
        if on_progress and media.duration > 0 and line.startswith("out_time_us="):
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                continue
            on_progress(min(1.0, us / 1e6 / media.duration))
    proc.wait()
    drain.join(timeout=5)

    try:
        if proc.returncode != 0:
            tail = "".join(err_lines[-15:]).strip()
            raise ConversionError(f"ffmpeg è uscito con codice {proc.returncode}:\n{tail}")
        _verify(media, tmp, plan, ffprobe)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    src = plan.input.resolve()
    try:
        if out.resolve() == src:
            if keep_original:
                os.replace(src, src.with_name(f"{src.stem}.originale{src.suffix}"))
            _place(tmp, out)
        else:
            _place(tmp, out)
            if not keep_original:
                src.unlink()
    finally:
        tmp.unlink(missing_ok=True)
    if on_progress:
        on_progress(1.0)
    return out
