"""Che scheda video vede Pinakes: per consigliare l'accelerazione e il dispositivo."""

from __future__ import annotations

import glob
import os
import shutil
import subprocess

VENDORS = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def devices() -> list[dict]:
    out = []
    for dev in sorted(glob.glob("/dev/dri/renderD*")):
        name = os.path.basename(dev)
        vendor = _read(f"/sys/class/drm/{name}/device/vendor")
        out.append({"percorso": dev, "produttore": VENDORS.get(vendor, vendor or "sconosciuto"),
                    "id": _read(f"/sys/class/drm/{name}/device/device")})
    return out


def ffmpeg_hwaccels(ffmpeg: str = "ffmpeg") -> list[str]:
    if not shutil.which(ffmpeg):
        return []
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in r.stdout.splitlines()[1:] if line.strip()]


def detect(ffmpeg: str = "ffmpeg") -> dict:
    """{"consigliata", "dispositivo", "motivo", "dispositivi", "ffmpeg"}"""
    devs, acc = devices(), ffmpeg_hwaccels(ffmpeg)
    nvidia = bool(glob.glob("/dev/nvidia[0-9]*"))
    if nvidia and "cuda" in acc:
        rec, dev, why = "nvenc", None, "Scheda NVIDIA visibile nel container: nvenc usa il suo encoder dedicato."
    elif devs and "vaapi" in acc:
        d = next((x for x in devs if x["produttore"] in ("AMD", "Intel")), devs[0])
        rec, dev = "vaapi", d["percorso"]
        why = (f"GPU {d['produttore']} su {d['percorso']}: vaapi è il modo più affidabile di usarla "
               "da Linux (va bene sia per AMD sia per Intel).")
    elif devs:
        rec, dev, why = "none", None, "C'è una GPU ma questo ffmpeg non supporta vaapi: si converte col processore."
    else:
        rec, dev, why = "none", None, ("Nessuna scheda video visibile nel container (manca /dev/dri): "
                                       "si converte col processore. Per usarla, passa /dev/dri al container.")
    return {"consigliata": rec, "dispositivo": dev, "motivo": why, "dispositivi": devs, "ffmpeg": acc}
