"""Traduzione di un Plan in una riga di comando ffmpeg."""

from __future__ import annotations

from pathlib import Path

from castarr.planner import Plan


def build_command(plan: Plan, output: Path | None = None, ffmpeg: str = "ffmpeg",
                  progress: bool = False) -> list[str]:
    out = output or plan.output
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    if plan.hw_device:
        cmd += ["-init_hw_device", f"vaapi=va:{plan.hw_device}"]
        if plan.vulkan:
            cmd += ["-init_hw_device", "vulkan=vk@va"]
        cmd += ["-filter_hw_device", "va"]
        if plan.hw_decode:   # i fotogrammi restano sulla GPU: decodifica, ridimensiona, codifica
            cmd += ["-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi"]
    cmd += ["-i", str(plan.input)]

    for s in plan.streams:
        cmd += ["-map", f"0:{s.source.index}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "0"]

    counters: dict[str, int] = {}
    for s in plan.streams:
        n = counters.get(s.kind, 0)
        counters[s.kind] = n + 1
        spec = f"{s.kind}:{n}"
        cmd += [f"-c:{spec}", s.codec]
        for opt, val in s.options:
            cmd += [f"-{opt}:{spec}", val]
        if s.filter:
            cmd += [f"-filter:{spec}", s.filter]
        if s.kind == "t":
            continue
        if s.language:
            cmd += [f"-metadata:s:{spec}", f"language={s.language}"]
        if s.title is not None:
            cmd += [f"-metadata:s:{spec}", f"title={s.title}"]
        cmd += [f"-disposition:{spec}", s.disposition]

    if plan.container == "mp4":
        cmd += ["-movflags", "+faststart"]
    cmd += ["-f", "mp4" if plan.container == "mp4" else "matroska", str(out)]
    return cmd


def quote_for_display(cmd: list[str]) -> str:
    def q(a: str) -> str:
        return f'"{a}"' if any(c in a for c in " '(),;") else a
    return " ".join(q(a) for a in cmd)
