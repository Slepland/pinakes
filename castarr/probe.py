"""Lettura di un file con ffprobe e modello delle tracce."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from castarr import languages

IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}

_RE_COMMENTARY = re.compile(r"comment|commento|director", re.I)
_RE_DESCRIPTION = re.compile(r"audio\s*descri|audiodescri|descriptive|\bdvs\b", re.I)
_RE_FORCED = re.compile(r"forced|forzat|forc[ée]|foreign\s*parts|solo\s*parti", re.I)
_RE_SDH = re.compile(r"\bsdh\b|\bcc\b|hearing|non\s*udenti|\bhi\b", re.I)


class ProbeError(RuntimeError):
    pass


@dataclass
class Stream:
    index: int
    kind: str  # video | audio | subtitle | attachment | data
    codec: str
    language: str = languages.UNKNOWN
    title: str = ""
    channels: int = 0
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    bits: int = 0
    profile: str = ""
    level: int = 0
    color_transfer: str = ""
    default: bool = False
    forced: bool = False
    hearing_impaired: bool = False
    commentary: bool = False
    visual_impaired: bool = False
    attached_pic: bool = False
    frames: int | None = None

    @property
    def bit_depth(self) -> int:
        if self.bits:
            return self.bits
        m = re.search(r"p(\d{2})", self.pix_fmt)
        return int(m.group(1)) if m else 8

    @property
    def is_hdr(self) -> bool:
        return self.color_transfer in HDR_TRANSFERS

    @property
    def is_image_sub(self) -> bool:
        return self.kind == "subtitle" and self.codec in IMAGE_SUB_CODECS

    def describe(self) -> str:
        parts = [f"#{self.index}", self.codec]
        if self.kind == "video":
            parts.append(f"{self.width}x{self.height} {self.bit_depth}bit")
            if self.is_hdr:
                parts.append("HDR")
        else:
            parts.append(self.language)
        if self.kind == "audio" and self.channels:
            parts.append(_channels_label(self.channels))
        flags = [
            name
            for name, on in (
                ("default", self.default),
                ("forced", self.forced),
                ("SDH", self.hearing_impaired),
                ("commento", self.commentary),
                ("audiodescrizione", self.visual_impaired),
            )
            if on
        ]
        if flags:
            parts.append("[" + ", ".join(flags) + "]")
        if self.title:
            parts.append(f'"{self.title}"')
        return " ".join(parts)


def _channels_label(ch: int) -> str:
    return {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(ch, f"{ch}ch")


@dataclass
class MediaInfo:
    path: Path
    format_name: str = ""
    duration: float = 0.0
    streams: list[Stream] = field(default_factory=list)

    def of_kind(self, kind: str) -> list[Stream]:
        return [s for s in self.streams if s.kind == kind]


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def stream_from_ffprobe(d: dict) -> Stream:
    tags = {k.lower(): v for k, v in (d.get("tags") or {}).items()}
    disp = d.get("disposition") or {}
    title = tags.get("title", "") or ""
    kind = d.get("codec_type", "data")

    lang = languages.normalize(tags.get("language"))
    if lang == languages.UNKNOWN:
        lang = languages.guess_from_title(title)

    frames = None
    for k, v in tags.items():
        if k.startswith("number_of_frames"):
            frames = _int(v, None)
            break

    return Stream(
        index=_int(d.get("index")),
        kind=kind,
        codec=d.get("codec_name", "unknown"),
        language=lang,
        title=title,
        channels=_int(d.get("channels")),
        width=_int(d.get("width")),
        height=_int(d.get("height")),
        pix_fmt=d.get("pix_fmt", "") or "",
        bits=_int(d.get("bits_per_raw_sample")),
        profile=d.get("profile", "") or "",
        level=_int(d.get("level")),
        color_transfer=d.get("color_transfer", "") or "",
        default=bool(disp.get("default")),
        forced=bool(disp.get("forced")) or bool(_RE_FORCED.search(title)),
        hearing_impaired=bool(disp.get("hearing_impaired")) or bool(_RE_SDH.search(title)),
        commentary=bool(disp.get("comment")) or bool(_RE_COMMENTARY.search(title)),
        visual_impaired=bool(disp.get("visual_impaired")) or bool(_RE_DESCRIPTION.search(title)),
        attached_pic=bool(disp.get("attached_pic")),
        frames=frames,
    )


def parse_ffprobe(data: dict, path: str | Path) -> MediaInfo:
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except ValueError:
        duration = 0.0
    return MediaInfo(
        path=Path(path),
        format_name=fmt.get("format_name", ""),
        duration=duration,
        streams=[stream_from_ffprobe(s) for s in data.get("streams", [])],
    )


def probe(path: str | Path, ffprobe: str = "ffprobe") -> MediaInfo:
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
    except FileNotFoundError as e:
        raise ProbeError(f"ffprobe non trovato ({ffprobe})") from e
    if res.returncode != 0:
        raise ProbeError(f"ffprobe ha fallito su {path}: {res.stderr.strip()}")
    return parse_ffprobe(json.loads(res.stdout), path)
