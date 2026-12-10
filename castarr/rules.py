"""Regole di scelta delle tracce.

Audio
  1. la mia lingua, se c'è
  2. altrimenti la lingua di riserva (inglese)
  3. altrimenti la lingua originale (o la traccia di default)
  Commento del regista e audiodescrizione vengono sempre scartati.

Sottotitoli
  audio nella mia lingua  -> solo i "forced" nella mia lingua
  audio in lingua riserva -> riserva (default) + mia lingua
  audio in altra lingua   -> mia lingua (default), se manca la riserva
  Tutto il resto viene scartato.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from castarr import languages
from castarr.config import Settings
from castarr.probe import MediaInfo, Stream

# Una traccia sottotitoli con meno di questa frazione di eventi rispetto alla
# più lunga della stessa lingua è considerata "forced" anche se non marcata.
FORCED_FRAMES_RATIO = 0.3


@dataclass
class SubChoice:
    stream: Stream
    default: bool
    forced: bool


@dataclass
class Selection:
    video: Stream | None
    audio: Stream | None
    audio_language: str
    subtitles: list[SubChoice] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    extra_audio: list[Stream] = field(default_factory=list)   # altre lingue da tenere (lingue_tieni)


def _best_audio(cands: list[Stream], ready: tuple[str, ...] = ()) -> Stream:
    """La traccia da tenere fra quelle della stessa lingua. `ready`: i codec che il dispositivo
    legge così come sono (es. AC3, EAC3, AAC). Si guardano i canali che restano dopo la
    conversione (quelle da convertire arrivano al massimo a 5.1): così fra un DTS 5.1 e un AC3 5.1
    si tiene l'AC3, copiato, invece di convertire il DTS perdendo qualità due volte."""
    def key(s):
        ok = not ready or s.codec in ready
        return (s.channels if ok else min(s.channels, 6), ok, s.default, -s.index)
    return max(cands, key=key)


def _best_sub(cands: list[Stream]) -> Stream | None:
    if not cands:
        return None
    return max(
        cands,
        key=lambda s: (not s.is_image_sub, not s.hearing_impaired, s.frames or 0, -s.index),
    )


def _forced_flags(subs: list[Stream]) -> dict[int, bool]:
    """Forced esplicito, oppure dedotto dal numero di eventi rispetto alle sorelle."""
    result = {s.index: s.forced for s in subs}
    by_lang: dict[str, list[Stream]] = {}
    for s in subs:
        by_lang.setdefault(s.language, []).append(s)
    for group in by_lang.values():
        counts = [s.frames for s in group if s.frames]
        if len(counts) < 2:
            continue
        biggest = max(counts)
        for s in group:
            if s.frames and s.frames < biggest * FORCED_FRAMES_RATIO:
                result[s.index] = True
    return result


def select_tracks(
    media: MediaInfo, settings: Settings, original_language: str | None = None
) -> Selection:
    mia, riserva = settings.lingua_mia, settings.lingua_riserva
    orig = languages.normalize(original_language) if original_language else None
    notes: list[str] = []

    # --- Video: la prima traccia video vera (non copertine) ---
    videos = [s for s in media.of_kind("video") if not s.attached_pic]
    video = videos[0] if videos else None
    if video is None:
        notes.append("Nessuna traccia video trovata.")

    # --- Audio ---
    all_audio = media.of_kind("audio")
    usable = [a for a in all_audio if not a.commentary and not a.visual_impaired] or all_audio
    audio: Stream | None = None
    order = [mia, riserva] + ([orig] if orig and orig not in (mia, riserva) else [])
    keep = getattr(settings, "lingue_tieni", "una")
    only = {"solo_mia": mia, "solo_eng": "eng"}.get(keep)
    if only and any(a.language == only for a in usable):
        order = [only]                                      # solo quella lingua (se c'è)
    elif only:
        notes.append(f"Audio: niente {languages.name(only)}: tengo la traccia migliore che c'è.")
    from castarr.presets import PRESETS
    preset = PRESETS.get(settings.formato)
    ready = () if preset is None or preset.audio_mode == "copy" else tuple(preset.surround_copy) + ("aac",)
    for lang in order:
        cands = [a for a in usable if a.language == lang]
        if cands:
            audio = _best_audio(cands, ready)
            if lang == mia:
                notes.append(f"Audio: trovato {languages.name(lang)}.")
            elif lang == riserva:
                notes.append(
                    f"Audio: {languages.name(mia)} assente, uso {languages.name(lang)}."
                )
            else:
                notes.append(f"Audio: uso la lingua originale ({languages.name(lang)}).")
            break
    if audio is None and usable:
        defaults = [a for a in usable if a.default]
        audio = defaults[0] if defaults else usable[0]
        notes.append(
            f"Audio: né {languages.name(mia)} né {languages.name(riserva)}; "
            f"tengo la traccia principale ({languages.name(audio.language)})."
        )
    if audio is None:
        notes.append("Nessuna traccia audio trovata.")

    audio_lang = audio.language if audio else languages.UNKNOWN

    # --- Altre lingue da tenere (issue #28): la migliore traccia di ogni lingua voluta ---
    extra: list[Stream] = []
    if audio is not None and keep in ("mia_eng_originale", "tutte"):
        want = ([mia, "eng"] + ([orig] if orig else [])) if keep == "mia_eng_originale" else \
            list(dict.fromkeys(a.language for a in usable))
        for lang in dict.fromkeys(want):
            if lang == audio.language or lang == languages.UNKNOWN and keep != "tutte":
                continue
            cands = [a for a in usable if a.language == lang and a is not audio]
            if cands:
                extra.append(_best_audio(cands, ready))
        if extra:
            notes.append("Audio: tengo anche " + ", ".join(languages.name(a.language) for a in extra) + ".")

    # --- Sottotitoli ---
    subs = media.of_kind("subtitle")
    forced = _forced_flags(subs)

    def full(lang: str) -> Stream | None:
        return _best_sub([s for s in subs if s.language == lang and not forced[s.index]])

    def forced_of(lang: str) -> Stream | None:
        return _best_sub([s for s in subs if s.language == lang and forced[s.index]])

    chosen: list[SubChoice] = []
    if audio_lang == mia:
        f = forced_of(mia)
        if f:
            chosen.append(SubChoice(f, default=True, forced=True))
            notes.append(f"Sottotitoli: solo i forced in {languages.name(mia)}.")
        else:
            notes.append("Sottotitoli: audio nella tua lingua, nessun forced da tenere.")
    elif audio_lang == riserva:
        r = full(riserva)
        m = full(mia)
        if r:
            chosen.append(SubChoice(r, default=True, forced=False))
        if m:
            chosen.append(SubChoice(m, default=r is None, forced=False))
        if r or m:
            kept = [languages.name(x.language) for x in (r, m) if x]
            notes.append(f"Sottotitoli: {' + '.join(kept)}.")
        else:
            notes.append("Sottotitoli: nessuno disponibile in lingue utili.")
    elif audio_lang == languages.UNKNOWN:
        # Non sappiamo che lingua sia l'audio: teniamo la mia lingua, ma non attiva.
        m = full(mia)
        if m:
            chosen.append(SubChoice(m, default=False, forced=False))
            notes.append(
                f"Sottotitoli: lingua audio sconosciuta, tengo {languages.name(mia)} non attivi."
            )
    else:
        m = full(mia) or full(riserva)
        if m:
            chosen.append(SubChoice(m, default=True, forced=False))
            notes.append(f"Sottotitoli: {languages.name(m.language)} attivi di default.")
        else:
            notes.append(
                f"ATTENZIONE: audio in {languages.name(audio_lang)} senza sottotitoli utili."
            )

    return Selection(video=video, audio=audio, audio_language=audio_lang,
                     subtitles=chosen, notes=notes, extra_audio=extra)
