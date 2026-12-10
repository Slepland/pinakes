"""Cartelle di rete facoltative (NFS, SMB/Windows): Pinakes le monta da solo in /rete/<nome>.

Si configurano in Impostazioni → Cartelle di rete. Ognuna si monta all'avvio e a ogni giro
del ciclo; se il server è spento resta smontata e Pinakes va avanti lo stesso (lo scanner
non segna i file come spariti se la cartella è vuota). Le cartelle montate si usano come le
altre: «Sfoglia» le mostra sotto /rete.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time

from castarr.mounter import BASE, SOCK

_state: dict[str, dict] = {}     # nome -> {"montata", "messaggio", "quando"}
_lock = threading.Lock()


def _call(req: dict, timeout: float = 60) -> dict:
    if not os.path.exists(SOCK):
        return {"ok": False, "montata": False,
                "messaggio": "montaggio non disponibile: Pinakes gira fuori da Docker o con un'immagine vecchia"}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(SOCK)
            s.sendall((json.dumps(req) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data or b"{}")
    except (OSError, ValueError) as e:
        return {"ok": False, "montata": False, "messaggio": f"servizio di montaggio non raggiungibile: {e}"}


def path_of(name: str) -> str:
    return os.path.join(BASE, name)


def mount(folder: dict) -> dict:
    r = _call({"op": "monta", **{k: folder.get(k) for k in ("nome", "tipo", "server", "percorso", "utente",
                                                           "password", "sola_lettura")}})
    with _lock:
        _state[folder.get("nome", "")] = {"montata": bool(r.get("montata")), "messaggio": r.get("messaggio", ""),
                                          "quando": time.time()}
    return r


def unmount(name: str) -> dict:
    r = _call({"op": "smonta", "nome": name})
    with _lock:
        _state[name] = {"montata": bool(r.get("montata")), "messaggio": r.get("messaggio", ""), "quando": time.time()}
    return r


def ensure_all(settings) -> list[dict]:
    """Monta quelle attive che non lo sono (all'avvio e a ogni giro)."""
    out = []
    for f in getattr(settings, "cartelle_rete", ()) or ():
        if not f.get("nome") or f.get("attiva") is False:
            continue
        if os.path.ismount(path_of(f["nome"])):
            continue
        out.append({"nome": f["nome"], **mount(f)})
    return out


def status(settings) -> list[dict]:
    out = []
    for f in getattr(settings, "cartelle_rete", ()) or ():
        name = f.get("nome") or ""
        st = _state.get(name, {})
        out.append({"nome": name, "tipo": f.get("tipo"), "server": f.get("server"), "percorso": f.get("percorso"),
                    "cartella": path_of(name), "attiva": f.get("attiva") is not False,
                    "montata": bool(name) and os.path.ismount(path_of(name)),
                    "messaggio": st.get("messaggio", "")})
    return out
