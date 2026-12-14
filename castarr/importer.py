"""Un file che entra in libreria: dove va (cartella della serie, della stagione, del film), con che nome, e la
conversione (regole delle tracce + preset). Il file di partenza non si tocca: in libreria va la versione convertita.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from castarr import caps as caps_mod
from castarr.config import Settings
from castarr.planner import build_plan
from castarr.presets import PRESETS
from castarr.probe import probe
from castarr.rules import select_tracks
from castarr.runner import run as run_plan
from castarr.scanner import _SEASON_NUM, SKIP_MARKERS, VIDEO_EXTS


class ImportError_(RuntimeError):
    pass


def safe(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    return re.sub(r"\s+", " ", name).strip(" .") or "senza titolo"


def _usable(settings: Settings, path: str | None) -> bool:
    """La cartella salvata è dentro le cartelle di Pinakes? (Un import da Sonarr/Radarr può
    aver lasciato i percorsi visti da loro, es. /nas_film: lì Pinakes non può scrivere.)"""
    if not path:
        return False
    roots = [r.rstrip("/") for r in (*settings.radici_serie(), *settings.radici_film()) if r]
    p = path.replace("\\", "/")
    from castarr import archivi
    if archivi.is_archive_path(settings, p):
        return False   # i file nuovi vanno sempre nella cartella principale, non in archivio
    return any(p == r or p.startswith(r + "/") for r in roots) or not roots


def show_folder(settings: Settings, show) -> Path:
    path = _get(show, "path")
    if _usable(settings, path):  # serie già in libreria (es. da Sonarr): la sua cartella
        return Path(path)
    if path:
        # cartella in archivio: i file nuovi vanno nella cartella principale corrispondente (stesso percorso
        # relativo), non in una cartella nuova «Titolo (anno)» che a Jellyfin sembra un'altra serie
        from castarr import archivi
        if archivi.is_archive_path(settings, path.replace("\\", "/")):
            main = archivi.to_main(settings, path)
            if main != archivi._p(path) and _usable(settings, main):
                return Path(main)
    from castarr import categories
    root = categories.folder_for_new(settings, "serie", show)
    if root is None:
        raise ImportError_("imposta cartella_serie (o le categorie) nel file di configurazione")
    year = f" ({show['year']})" if show["year"] else ""
    existing = _existing_folder(root, show)
    return existing or root / safe(f"{show['title']}{year}")


def _existing_folder(root: Path, show) -> Path | None:
    """Una cartella della stessa serie che c'è già nella radice: col titolo (anche quello nella mia lingua),
    con o senza anno. Così un secondo download non apre «MasterChef (IT) (2011)» accanto a «MasterChef Italia»."""
    year = f" ({show['year']})" if show["year"] else ""
    titles = [t for t in dict.fromkeys((_get(show, "title_local"), show["title"])) if t]
    for t in titles:
        for name in dict.fromkeys((safe(t + year), safe(t))):
            d = root / name
            if d.is_dir():
                return d
    return None


_YEAR_SUFFIX = re.compile(r"\s*\(\d{4}\)$")
_PLACEHOLDER = re.compile(r"^(episode|episodio|puntata)\s*\d+$", re.I)   # titolo che la fonte non ha ancora


def episode_path(settings: Settings, show, season: int, numbers: list[int],
                 ep_title: str | None) -> Path:
    ext = import_preset(settings).container
    code = f"S{season:02d}E{numbers[0]:02d}" + (f"-E{numbers[-1]:02d}" if len(numbers) > 1 else "")
    base = show_folder(settings, show)
    # il nome del file segue la cartella della serie (es. «MasterChef Italia»), non il titolo della fonte di
    # dati («MasterChef (IT)»): così i file nuovi somigliano a quelli che ci sono già
    title = _YEAR_SUFFIX.sub("", base.name) or show["title"]
    if ep_title and _PLACEHOLDER.match(ep_title.strip()):
        ep_title = None
    name = f"{title} - {code}" + (f" - {ep_title}" if ep_title else "")
    return season_folder(base, season) / f"{safe(name)}.{ext}"


def season_number(name: str) -> int | None:
    """«Season 01», «Stagione 1», «S1», «Specials» -> numero della stagione (0 per gli speciali)."""
    m = _SEASON_NUM.match(name.strip())
    if m:
        return int(m.group(1))
    return 0 if re.match(r"^specials?$", name.strip(), re.I) else None


def season_folder(base: Path, season: int) -> Path:
    """La cartella della stagione: quella che c'è già (comunque si chiami, «Stagione 1» o
    «Season 01»), così non nascono due cartelle per la stessa stagione; se ce ne sono più
    d'una, quella con più file. Altrimenti «Season NN»."""
    try:
        found = [d for d in base.iterdir() if d.is_dir() and season_number(d.name) == season]
    except OSError:
        found = []
    if found:
        def count(d):
            try:
                return sum(1 for _ in d.iterdir())
            except OSError:
                return 0
        return max(found, key=lambda d: (count(d), d.name))
    return base / f"Season {season:02d}"


def movie_path(settings: Settings, movie) -> Path:
    from castarr import categories
    root = categories.folder_for_new(settings, "film", movie)
    usable = _usable(settings, _get(movie, "path"))
    if root is None and not usable:
        raise ImportError_("imposta cartella_film (o le categorie) nel file di configurazione")
    ext = import_preset(settings).container
    base = safe(f"{movie['title']}" + (f" ({movie['year']})" if movie["year"] else ""))
    if usable:  # film già in libreria: resta nella sua cartella
        return Path(movie["path"]) / f"{base}.{ext}"
    return root / base / f"{base}.{ext}"


def _get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def video_files(path: Path) -> list[Path]:
    if path.is_file():   # un file solo: va bene se è un video (un .rar o un .mp3 no)
        return [path] if path.suffix.lower() in VIDEO_EXTS else []
    if not path.is_dir():
        raise ImportError_(f"contenuto non trovato: {path}")
    return sorted(f for f in path.rglob("*")
                  if f.is_file() and f.suffix.lower() in VIDEO_EXTS
                  and not any(m in f.name.lower() for m in SKIP_MARKERS))


def import_preset(settings: Settings):
    """Il formato con cui un file entra in libreria: video e audio come sono (MKV, via solo le tracce non volute).
    La riduzione con ffmpeg non è più automatica: la decidono le regole del catalogo («rimasterizza», regole.py),
    o la chiedi tu da File più grandi."""
    return PRESETS["originale"]


def convert(src: Path, dest: Path, settings: Settings, original_language: str | None,
            ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe") -> str:
    """Converte src in dest secondo regole e preset. Ritorna la lingua audio tenuta."""
    media = probe(src, ffprobe)
    selection = select_tracks(media, settings, original_language)
    preset = import_preset(settings)
    plan = build_plan(media, selection, settings, preset, caps_mod.detect(ffmpeg), output=dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if plan.is_noop:
        shutil.copy2(src, dest)
    else:
        work = Path(settings.cartella_lavoro) if settings.cartella_lavoro else None
        run_with_fallback(plan, lambda: build_plan(media, selection, settings, preset,
                                                   caps_mod.detect(ffmpeg), output=dest, gpu_decode=False),
                          media, keep_original=True, ffmpeg=ffmpeg, ffprobe=ffprobe, work_dir=work)
    if plan.subfix:   # sottotitoli ASS -> SRT pulito, per i lettori TV (copia video e audio)
        from castarr import subfix
        subfix.convert_file(dest, Path(settings.cartella_lavoro) if settings.cartella_lavoro else dest.parent, ffmpeg, ffprobe)
    return selection.audio_language


def run_with_fallback(plan, cpu_plan, media, **kw):
    """Esegue il piano; se usava la GPU per decodifica/filtri e ffmpeg fallisce, rifà tutto
    con decodifica e filtri sulla CPU (la codifica resta sulla GPU)."""
    from castarr.runner import ConversionError
    try:
        return run_plan(plan, media, **kw)
    except ConversionError as e:
        if not plan.hw_decode:
            raise
        print(f"Pinakes: conversione sulla GPU non riuscita ({str(e)[:160]}), riprovo sulla CPU", flush=True)
        return run_plan(cpu_plan(), media, **kw)


def _replace_old(old: str | None, new: Path) -> None:
    """Il file nuovo sostituisce il vecchio. Se il vecchio non si può cancellare (NAS in
    sola lettura) resta dov'è: Pinakes usa comunque il nuovo."""
    if old and Path(old) != new and Path(old).exists():
        try:
            Path(old).unlink()
        except OSError:
            pass
