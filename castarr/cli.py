"""Riga di comando: pinakes probe | plan | run | presets (anche con il nome vecchio, castarr)."""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from castarr import caps, cli_library, config, languages
from castarr.ffmpeg_cmd import build_command, quote_for_display
from castarr.planner import Plan, build_plan
from castarr.presets import PRESETS
from castarr.probe import MediaInfo, ProbeError, probe
from castarr.rules import select_tracks
from castarr.runner import TEMP_MARKER, ConversionError, run

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm", ".wmv"}

KIND_LABEL = {"video": "Video", "audio": "Audio", "subtitle": "Sub", "attachment": "Allegato",
              "data": "Dati"}
OUT_LABEL = {"v": "Video", "a": "Audio", "s": "Sub", "t": "Allegato"}


def _files(paths: list[str]) -> list[Path]:
    result: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            result += sorted(f for f in p.rglob("*")
                             if f.suffix.lower() in VIDEO_EXTS and TEMP_MARKER not in f.name)
        elif p.exists():
            result.append(p)
        else:
            print(f"! file non trovato: {p}", file=sys.stderr)
    return result


def _duration(sec: float) -> str:
    h, rem = divmod(int(sec), 3600)
    return f"{h}h {rem // 60:02d}m" if h else f"{rem // 60}m {rem % 60:02d}s"


def _print_probe(media: MediaInfo) -> None:
    print(f"\n{media.path.name}  ({_duration(media.duration)}, {media.format_name})")
    for s in media.streams:
        print(f"  {KIND_LABEL.get(s.kind, s.kind):8} {s.describe()}")


def _print_plan(plan: Plan, media: MediaInfo, show_cmd: bool) -> None:
    print(f"\n{media.path.name}  ({_duration(media.duration)})  ->  {plan.output.name}")
    for o in plan.streams:
        action = "copia" if o.is_copy else f"converti in {o.codec}"
        flags = "" if o.disposition == "0" else f" [{o.disposition}]"
        if o.kind == "v":
            label = f"{o.source.width}x{o.source.height}" + (" HDR->SDR" if o.filter and "tonemap" in o.filter else "")
        else:
            label = o.title or languages.name(o.language or "und")
        print(f"  {OUT_LABEL[o.kind]:8} #{o.source.index} {o.source.codec:6} -> "
              f"{action}  {label}{flags}  ({o.reason})")
    if plan.dropped:
        print("  Scartati:")
        for s in plan.dropped:
            print(f"    {KIND_LABEL.get(s.kind, s.kind):8} {s.describe()}")
    for n in plan.notes:
        print(f"  - {n}")
    if plan.is_noop:
        print("  => già a posto, niente da fare.")
    elif plan.video_transcode:
        print("  => serve ricodificare il video (lento).")
    else:
        print("  => solo remux/pulizia tracce (veloce).")
    if show_cmd:
        print("  Comando:\n    " + quote_for_display(build_command(plan)))


def _plugin_commands(argv, sub, common) -> dict:
    """I comandi dei plugin (aggancio «cli.comandi»: fn(sub, common) -> {comando: fn(args, settings)}): i plugin
    si caricano prima di leggere la riga di comando, con la configurazione indicata (--config)."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config")
    known, _ = pre.parse_known_args(argv)
    try:
        from castarr import plugins
        plugins.load_all(_settings(known))
    except Exception:  # noqa: BLE001 - senza configurazione: solo i comandi di Pinakes
        return {}
    out: dict = {}
    for fn in plugins.REG.hooks("cli.comandi"):
        out.update(fn(sub, common) or {})
    return out


def _settings(args) -> config.Settings:
    s = config.load(args.config)
    if Path(s.database).exists():  # come il server: valgono anche le modifiche dal pannello
        from castarr import settings_store
        from castarr.db import Database
        try:
            with Database(s.database) as db:
                s = settings_store.apply(s, settings_store.overrides(db))
        except (config.ConfigError, TypeError, ValueError):
            pass
    opt = lambda name: getattr(args, name, None)  # noqa: E731
    overrides = {k: v for k, v in {
        "formato": opt("formato"),
        "lingua_mia": opt("lingua_mia"),
        "lingua_riserva": opt("lingua_riserva"),
        "accelerazione": opt("accelerazione"),
        "cartella_output": opt("output_dir"),
        "tieni_originale": True if opt("tieni_originale") else None,
    }.items() if v is not None}
    s = replace(s, **overrides).validated() if overrides else s
    config.apply_timezone(s.fuso_orario)
    return s


def _make_plan(path: Path, args, settings: config.Settings) -> tuple[MediaInfo, Plan]:
    media = probe(path, args.ffprobe)
    selection = select_tracks(media, settings, args.lingua_originale)
    plan = build_plan(media, selection, settings, PRESETS[settings.formato],
                      caps.detect(args.ffmpeg))
    return media, plan


def _progress(frac: float) -> None:
    filled = int(frac * 30)
    sys.stdout.write(f"\r  [{'#' * filled}{'.' * (30 - filled)}] {frac * 100:5.1f}%")
    sys.stdout.flush()
    if frac >= 1.0:
        sys.stdout.write("\n")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="file YAML (di base: ./pinakes.yaml o ./castarr.yaml, se c'è)")
    common.add_argument("--formato", choices=list(PRESETS))
    common.add_argument("--lingua-mia")
    common.add_argument("--lingua-riserva")
    common.add_argument("--lingua-originale", help="lingua originale dell'opera (es. jpn)")
    common.add_argument("--accelerazione", choices=list(config.ACCELERAZIONI))
    common.add_argument("--output-dir", help="cartella di destinazione")
    common.add_argument("--tieni-originale", action="store_true")
    common.add_argument("--ffmpeg", default="ffmpeg")
    common.add_argument("--ffprobe", default="ffprobe")

    parser = argparse.ArgumentParser(prog="pinakes", description="Regole tracce e rimasterizzazione")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("presets", help="elenca i formati disponibili")
    p = sub.add_parser("probe", parents=[common], help="mostra le tracce di un file")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("plan", parents=[common], help="mostra cosa verrebbe fatto")
    p.add_argument("files", nargs="+")
    p.add_argument("--comando", action="store_true", help="stampa anche il comando ffmpeg")
    p = sub.add_parser("run", parents=[common], help="esegue la conversione")
    p.add_argument("files", nargs="+")

    lib_common = argparse.ArgumentParser(add_help=False)
    lib_common.add_argument("--config", help="file YAML (di base: ./pinakes.yaml o ./castarr.yaml, se c'è)")
    cli_library.register(sub, lib_common)
    plugin_cmds = _plugin_commands(argv, sub, lib_common)
    p = sub.add_parser("server", parents=[lib_common],
                       help="avvia il pannello, l'API HTTP e il ciclo periodico")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--porta", type=int)
    sub.add_parser("chiave", help="genera una api_key casuale da mettere nel file di configurazione")

    args = parser.parse_args(argv)

    if args.cmd == "chiave":
        import secrets
        print(secrets.token_urlsafe(32))
        return 0

    if args.cmd == "presets":
        for name, pr in PRESETS.items():
            print(f"  {name:18} {pr.description}")
        return 0

    try:
        settings = _settings(args)
    except config.ConfigError as e:
        print(f"Errore di configurazione: {e}", file=sys.stderr)
        return 2

    if args.cmd == "server":
        from castarr import api
        api.serve(settings, args.host, args.porta)
        return 0
    if args.cmd in cli_library.COMMANDS:
        return cli_library.handle(args, settings)
    if args.cmd in plugin_cmds:
        return plugin_cmds[args.cmd](args, settings)

    files = _files(args.files)
    if not files:
        print("Nessun file da elaborare.", file=sys.stderr)
        return 1

    failures = 0
    for path in files:
        try:
            if args.cmd == "probe":
                _print_probe(probe(path, args.ffprobe))
                continue
            media, plan = _make_plan(path, args, settings)
            _print_plan(plan, media, show_cmd=getattr(args, "comando", False))
            if args.cmd == "run" and not plan.is_noop:
                out = run(plan, media, settings.tieni_originale, _progress,
                          args.ffmpeg, args.ffprobe)
                print(f"  OK -> {out}")
        except (ProbeError, ConversionError, OSError) as e:
            failures += 1
            print(f"  ERRORE su {path.name}: {e}", file=sys.stderr)
    print(f"\nFatto: {len(files) - failures}/{len(files)} file.")
    return 1 if failures else 0
