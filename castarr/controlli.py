"""Le cartelle in cui Pinakes deve scrivere: ci sono? si può scriverci? Con il comando che sistema i permessi."""

from __future__ import annotations

import os


def fix_command(path: str) -> str:
    """Il comando che dà a Pinakes il permesso di scrivere in una cartella (installazione Docker)."""
    uid = os.getuid() if hasattr(os, "getuid") else 1000
    gid = os.getgid() if hasattr(os, "getgid") else 1000
    return f'docker compose exec -u 0 Pinakes chown -R {uid}:{gid} "{path}"'


def folder_checks(settings) -> list[dict]:
    """Le cartelle in cui Pinakes deve scrivere: esistono? può scriverci? Solo quelle con problemi.
    (Il NAS di archivio non si controlla: può essere spento apposta.)"""
    wanted = []
    if settings.cartella_lavoro:
        wanted.append((settings.cartella_lavoro, "Cartella di lavoro (conversione)", True))
    for r in settings.radici_serie():
        wanted.append((r, "Cartella delle serie", False))
    for r in settings.radici_film():
        wanted.append((r, "Cartella dei film", False))
    from castarr import archivi
    out, seen = [], set()
    for path, what, create in wanted:
        if not path or path in seen or archivi.is_archive_path(settings, path):
            continue
        seen.add(path)
        if not os.path.isdir(path):
            if create:
                try:
                    os.makedirs(path, exist_ok=True)
                except OSError:
                    pass
            if not os.path.isdir(path):
                out.append({"cartella": path, "cosa": what, "problema": "non esiste o il disco non è raggiungibile",
                            "rimedio": "Controlla che il NAS sia acceso e il volume montato, o scegli un'altra cartella nelle Impostazioni.",
                            "comando": None})
                continue
        if not os.access(path, os.W_OK):
            out.append({"cartella": path, "cosa": what, "problema": "Pinakes non ha il permesso di scriverci",
                        "rimedio": "Dai il permesso all'utente di Pinakes con questo comando, sul computer dove gira Docker:",
                        "comando": fix_command(path)})
    return out
