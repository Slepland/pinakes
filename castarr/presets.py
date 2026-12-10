"""Formati di destinazione."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Preset:
    name: str
    description: str
    container: str  # "mp4" | "mkv"
    # Video: None = copia sempre
    video_target: str | None = "h264"  # "h264" | "hevc" | None
    video_ok_codecs: tuple[str, ...] = ("h264",)
    max_bit_depth: dict[str, int] = field(default_factory=lambda: {"h264": 8})
    max_width: int = 1920
    max_height: int = 1080
    allow_hdr: bool = False
    max_h264_level: int = 42
    crf: int = 20
    # Audio
    audio_mode: str = "aac_stereo"  # "aac_stereo" | "copy"
    aac_bitrate: str = "192k"
    surround_copy: tuple[str, ...] = ("ac3", "eac3")  # 5.1 compatibili, copiati come 2a traccia
    surround_transcode: str | None = "eac3"  # DTS/TrueHD 5.1 -> eac3; None = solo stereo
    # Sottotitoli
    keep_image_subs: bool = False
    # ASS/SSA (sottotitoli «disegnati», con font): i lettori TV spesso non li sanno mostrare e
    # il lettore li deve stampare nel video ricodificando al volo. True = diventano SRT (testo semplice).
    ass_to_srt: bool = False


PRESETS: dict[str, Preset] = {
    p.name: p
    for p in (
        Preset(
            name="chromecast-hd",
            description="Massima compatibilità: MP4, H.264 8 bit 1080p, AAC stereo (+5.1)",
            container="mp4",
        ),
        Preset(
            name="chromecast-gtv-hd",
            description="Chromecast con Google TV HD: MKV, H.264 o HEVC 10 bit (anche HDR) 1080p, AAC (+AC3/EAC3)",
            container="mkv",
            video_target="hevc",
            video_ok_codecs=("h264", "hevc"),
            max_bit_depth={"h264": 8, "hevc": 10},
            allow_hdr=True,
            ass_to_srt=True,
        ),
        Preset(
            name="tv-4k",
            description="TV e box 4K (Google TV 4K, Google TV Streamer, TV Android): MKV, HEVC 10 bit (anche HDR) fino a 4K, AAC (+AC3/EAC3)",
            container="mkv",
            video_target="hevc",
            video_ok_codecs=("h264", "hevc"),
            max_bit_depth={"h264": 8, "hevc": 10},
            max_width=3840,
            max_height=2160,
            allow_hdr=True,
            max_h264_level=52,
            ass_to_srt=True,
        ),
        Preset(
            name="risparmio",
            description="Poco spazio: MKV, HEVC 10 bit 1080p CRF 24, AAC stereo",
            container="mkv",
            video_target="hevc",
            video_ok_codecs=("hevc",),
            max_bit_depth={"hevc": 10},
            crf=24,
            surround_copy=(),
            surround_transcode=None,
            keep_image_subs=True,
        ),
        Preset(
            name="originale",
            description="Nessuna conversione: solo pulizia tracce, MKV",
            container="mkv",
            video_target=None,
            audio_mode="copy",
            keep_image_subs=True,
        ),
    )
}
