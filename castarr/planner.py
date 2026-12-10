"""Dalla selezione delle tracce al piano di conversione (cosa copiare, cosa ricodificare)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from castarr import languages
from castarr.caps import Capabilities
from castarr.config import Settings
from castarr.presets import Preset
from castarr.probe import MediaInfo, Stream
from castarr.rules import Selection

TEXT_SUB_CODECS_MKV = {"subrip", "ass", "ssa", "webvtt"}

TONEMAP_CHAIN = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)


@dataclass
class OutStream:
    source: Stream
    kind: str  # "v" | "a" | "s" | "t"
    codec: str  # nome encoder ffmpeg, oppure "copy"
    options: list[tuple[str, str]] = field(default_factory=list)
    filter: str | None = None
    language: str | None = None
    title: str | None = None
    disposition: str = "0"
    reason: str = ""
    gpu: str = ""      # "vaapi": decodifica e filtri sulla GPU; "vaapi+vulkan": anche HDR con libplacebo

    @property
    def is_copy(self) -> bool:
        return self.codec == "copy"


@dataclass
class Plan:
    input: Path
    output: Path
    container: str
    streams: list[OutStream]
    dropped: list[Stream]
    notes: list[str]
    hw_device: str | None = None  # VAAPI: /dev/dri/renderD128
    hw_decode: bool = False       # decodifica sulla GPU (-hwaccel vaapi)
    subfix: bool = False          # dopo la conversione: ASS -> SRT pulito (castarr/subfix.py)
    vulkan: bool = False          # serve anche il dispositivo Vulkan (libplacebo)

    @property
    def video_transcode(self) -> bool:
        return any(s.kind == "v" and not s.is_copy for s in self.streams)

    @property
    def is_noop(self) -> bool:
        """Niente da fare: stesso contenitore, tutto copiato, nulla scartato."""
        same_container = self.input.suffix.lower() == f".{self.container}"
        return same_container and not self.dropped and all(s.is_copy for s in self.streams)


def output_path(media: MediaInfo, settings: Settings, preset: Preset) -> Path:
    folder = Path(settings.cartella_output) if settings.cartella_output else media.path.parent
    return folder / f"{media.path.stem}.{preset.container}"


# ---------------------------------------------------------------- video

def _video_problems(v: Stream, p: Preset) -> list[str]:
    problems = []
    if v.codec not in p.video_ok_codecs:
        problems.append(f"codec {v.codec} non supportato")
    elif v.bit_depth > p.max_bit_depth.get(v.codec, 8):
        problems.append(f"{v.bit_depth} bit non supportati")
    if v.width > p.max_width or v.height > p.max_height:
        problems.append(f"risoluzione {v.width}x{v.height} oltre {p.max_width}x{p.max_height}")
    if v.is_hdr and not p.allow_hdr:
        problems.append("HDR non supportato")
    if v.codec == "h264" and v.level > p.max_h264_level:
        problems.append(f"livello H.264 {v.level / 10:.1f} troppo alto")
    return problems


def _video_encoder(target: str, preset: Preset, accel: str, caps: Capabilities,
                   container: str) -> tuple[str, list[tuple[str, str]], list[str]]:
    notes: list[str] = []
    if accel != "none":
        hw = f"{target}_{accel}"
        if caps.has_encoder(hw):
            if accel == "vaapi":
                qp = str(preset.crf + 2)
                profile = "high" if target == "h264" else "main10"
                opts = [("rc_mode", "CQP"), ("qp", qp), ("profile", profile)]
                if target == "hevc" and container == "mp4":
                    opts.append(("tag", "hvc1"))
                return hw, opts, notes
            if target == "h264":
                if accel == "qsv":
                    return hw, [("global_quality", str(preset.crf + 2)), ("preset", "medium"),
                                ("profile", "high"), ("pix_fmt", "nv12")], notes
                return hw, [("rc", "vbr"), ("cq", str(preset.crf + 1)), ("preset", "p5"),
                            ("profile", "high"), ("pix_fmt", "yuv420p")], notes
            opts = ([("global_quality", str(preset.crf + 2)), ("pix_fmt", "p010le")]
                    if accel == "qsv"
                    else [("rc", "vbr"), ("cq", str(preset.crf + 1)), ("preset", "p5"),
                          ("profile", "main10"), ("pix_fmt", "p010le")])
            if container == "mp4":
                opts.append(("tag", "hvc1"))
            return hw, opts, notes
        notes.append(f"Encoder {hw} non disponibile in questo ffmpeg: uso la CPU.")
    if target == "h264":
        return "libx264", [("crf", str(preset.crf)), ("preset", "medium"), ("profile", "high"),
                           ("level", "4.1"), ("pix_fmt", "yuv420p")], notes
    opts = [("crf", str(preset.crf)), ("preset", "medium"), ("pix_fmt", "yuv420p10le")]
    if container == "mp4":
        opts.append(("tag", "hvc1"))
    return "libx265", opts, notes


# codec che la GPU (VAAPI, AMD/Intel recenti) decodifica; h264 solo a 8 bit
GPU_DECODE = {"h264", "hevc", "vp9", "av1", "mpeg2video"}


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def _gpu_video(v: Stream, preset: Preset, caps: Capabilities, encoder: str) -> tuple[str, str] | None:
    """Filtro per una catena tutta sulla GPU (decodifica VAAPI -> [libplacebo] -> encoder VAAPI),
    oppure None se il file non si presta (codec, 4:2:2, HDR senza Vulkan...)."""
    if not encoder.endswith("_vaapi") or v.codec not in GPU_DECODE or not caps.gpu_scale:
        return None
    if v.codec == "h264" and v.bit_depth > 8:
        return None
    if v.pix_fmt and not v.pix_fmt.startswith(("yuv420p", "nv12", "p010")):
        return None
    k = min(preset.max_width / v.width, preset.max_height / v.height, 1.0) if v.width and v.height else 1.0
    w, h = _even(v.width * k), _even(v.height * k)
    out_fmt = "nv12" if encoder == "h264_vaapi" else "p010le"
    if v.is_hdr and not preset.allow_hdr:
        if not caps.gpu_tonemap:
            return None
        return ("hwmap=derive_device=vulkan,"
                f"libplacebo=w={w}:h={h}:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
                f":format=yuv420p:tonemapping=auto,hwdownload,format=yuv420p,format={out_fmt},hwupload",
                "vaapi+vulkan")
    return f"scale_vaapi=w={w}:h={h}:format={'nv12' if out_fmt == 'nv12' else 'p010'}", "vaapi"


def _plan_video(v: Stream, preset: Preset, settings: Settings, caps: Capabilities,
                notes: list[str], gpu_decode: bool = True) -> OutStream:
    base = dict(source=v, kind="v", language=v.language, title="", disposition="default")
    if preset.video_target is None:
        return OutStream(codec="copy", reason="preset originale: nessuna conversione", **base)
    problems = _video_problems(v, preset)
    if not problems:
        out = OutStream(codec="copy", reason="già compatibile", **base)
        if v.codec == "hevc" and preset.container == "mp4":
            out.options.append(("tag", "hvc1"))
        return out

    encoder, options, enc_notes = _video_encoder(
        preset.video_target, preset, settings.accelerazione, caps, preset.container)
    notes.extend(enc_notes)

    if v.is_hdr and preset.allow_hdr:   # l'HDR resta HDR: colori BT.2020 e curva PQ/HLG dichiarati nel file nuovo
        options = options + [("color_primaries", "bt2020"), ("color_trc", v.color_transfer or "smpte2084"),
                             ("colorspace", "bt2020nc")]
    gpu = _gpu_video(v, preset, caps, encoder) if gpu_decode else None
    if gpu is not None:
        return OutStream(codec=encoder, options=options, filter=gpu[0], gpu=gpu[1],
                         reason="; ".join(problems) + " (tutto sulla GPU)", **base)

    filters = []
    if v.width > preset.max_width or v.height > preset.max_height:
        filters.append(
            f"scale=w='min({preset.max_width},iw)':h='min({preset.max_height},ih)'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
    if v.is_hdr and not preset.allow_hdr:
        if caps.tonemap:
            filters.append(TONEMAP_CHAIN)
        else:
            notes.append("ATTENZIONE: ffmpeg senza zscale/tonemap, i colori HDR saranno sbiaditi.")
    if encoder.endswith("_vaapi"):
        # filtri su CPU, poi upload sulla GPU nel formato che l'encoder vuole
        filters.append(("format=nv12" if encoder == "h264_vaapi" else "format=p010le")
                       + ",hwupload")
    return OutStream(codec=encoder, options=options, filter=",".join(filters) or None,
                     reason="; ".join(problems), **base)


# ---------------------------------------------------------------- audio

def _channels_title(lang: str, channels: int) -> str:
    label = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(channels, f"{channels}ch")
    return f"{languages.name(lang).capitalize()} {label}"


def _plan_audio(a: Stream, preset: Preset, main: bool = True) -> list[OutStream]:
    out = _plan_audio_tracks(a, preset)
    if not main:                       # lingue in più: nessuna è predefinita
        for o in out:
            o.disposition = "0"
    return out


def _plan_audio_tracks(a: Stream, preset: Preset) -> list[OutStream]:
    lang = a.language
    if preset.audio_mode == "copy":
        return [OutStream(source=a, kind="a", codec="copy", language=lang,
                          title=_channels_title(lang, a.channels), disposition="default",
                          reason="copia")]

    out: list[OutStream] = []
    if a.codec == "aac" and a.channels <= 2:
        out.append(OutStream(source=a, kind="a", codec="copy", language=lang,
                             title=_channels_title(lang, a.channels), disposition="default",
                             reason="già AAC stereo"))
    else:
        out.append(OutStream(source=a, kind="a", codec="aac",
                             options=[("b", preset.aac_bitrate), ("ac", "2")],
                             language=lang, title=_channels_title(lang, 2),
                             disposition="default",
                             reason=f"{a.codec} {a.channels}ch -> AAC stereo"))

    if a.channels > 2:
        if a.codec in preset.surround_copy:
            out.append(OutStream(source=a, kind="a", codec="copy", language=lang,
                                 title=_channels_title(lang, a.channels),
                                 reason="surround compatibile, copiato"))
        elif preset.surround_transcode:
            ch = min(a.channels, 6)
            out.append(OutStream(source=a, kind="a", codec=preset.surround_transcode,
                                 options=[("b", "640k"), ("ac", str(ch))], language=lang,
                                 title=_channels_title(lang, ch),
                                 reason=f"{a.codec} -> {preset.surround_transcode} {ch}ch"))
    return out


# ---------------------------------------------------------------- sottotitoli

def _disposition(default: bool, forced: bool) -> str:
    flags = [f for f, on in (("default", default), ("forced", forced)) if on]
    return "+".join(flags) or "0"


def _plan_sub(s: Stream, default: bool, forced: bool, preset: Preset,
              notes: list[str]) -> OutStream | None:
    title = languages.name(s.language).capitalize() + (" forced" if forced else "")
    base = dict(source=s, kind="s", language=s.language, title=title,
                disposition=_disposition(default, forced))
    if s.is_image_sub:
        if preset.keep_image_subs and preset.container == "mkv":
            return OutStream(codec="copy", reason="sottotitolo immagine copiato", **base)
        notes.append(
            f"Sottotitolo #{s.index} ({languages.name(s.language)}) è un'immagine ({s.codec}): "
            "non supportato dal formato, scartato (OCR non ancora disponibile)."
        )
        return None
    if preset.container == "mp4":
        if s.codec == "mov_text":
            return OutStream(codec="copy", reason="già mov_text", **base)
        return OutStream(codec="mov_text", reason=f"{s.codec} -> mov_text", **base)
    if s.codec in ("ass", "ssa") and preset.ass_to_srt:
        # si copia così com'è e subito dopo diventa SRT pulito (via disegni e karaoke): la
        # conversione diretta di ffmpeg porterebbe in SRT anche quelli
        return OutStream(codec="copy", reason=f"{s.codec}: diventa SRT pulito subito dopo (il lettore non lo mostrerebbe)", **base)
    if s.codec in TEXT_SUB_CODECS_MKV:
        return OutStream(codec="copy", reason="testo compatibile", **base)
    return OutStream(codec="srt", reason=f"{s.codec} -> srt", **base)


# ---------------------------------------------------------------- piano

def build_plan(media: MediaInfo, selection: Selection, settings: Settings, preset: Preset,
               caps: Capabilities, output: Path | None = None, gpu_decode: bool = True) -> Plan:
    """gpu_decode=False: decodifica e filtri sulla CPU (il ripiego se la GPU non ce la fa)."""
    notes = list(selection.notes)
    streams: list[OutStream] = []

    if selection.video:
        streams.append(_plan_video(selection.video, preset, settings, caps, notes, gpu_decode))
    if selection.audio:
        streams.extend(_plan_audio(selection.audio, preset))
    for extra in selection.extra_audio:
        streams.extend(_plan_audio(extra, preset, main=False))
    for choice in selection.subtitles:
        sub = _plan_sub(choice.stream, choice.default, choice.forced, preset, notes)
        if sub:
            streams.append(sub)

    # Font allegati: servono solo se teniamo sottotitoli ASS in un MKV.
    if preset.container == "mkv" and any(
        s.kind == "s" and s.is_copy and s.source.codec in ("ass", "ssa") for s in streams
    ):
        for att in media.of_kind("attachment"):
            streams.append(OutStream(source=att, kind="t", codec="copy", reason="font per ASS"))

    hw_device = (settings.dispositivo_vaapi
                 if any(s.codec.endswith("_vaapi") for s in streams) else None)
    used = {s.source.index for s in streams}
    dropped = [s for s in media.streams if s.index not in used]
    gpu = next((s.gpu for s in streams if s.kind == "v" and s.gpu), "")
    return Plan(input=media.path, output=output or output_path(media, settings, preset),
                container=preset.container, streams=streams, dropped=dropped, notes=notes,
                hw_device=hw_device, hw_decode=bool(gpu), vulkan=gpu == "vaapi+vulkan",
                subfix=preset.ass_to_srt and any(s.kind == "s" and s.source.codec in ("ass", "ssa") for s in streams))
