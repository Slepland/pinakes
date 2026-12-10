"""Monta le cartelle di rete (NFS, SMB/Windows) dentro il container, senza toccare l'host.

Montare richiede root, Pinakes invece gira come utente normale (PUID). Quindi l'entrypoint
avvia questo piccolo servizio come root *prima* di cedere i privilegi: ascolta su un socket
Unix leggibile solo dal gruppo di Pinakes e sa fare tre cose, con dati controllati:

    {"op": "monta", "nome": "nas", "tipo": "nfs"|"smb", "server": "192.168.1.20",
     "percorso": "/Multimedia" (nfs) o "Multimedia" (smb), "utente": "", "password": "",
     "sola_lettura": false}
    {"op": "smonta", "nome": "nas"}
    {"op": "stato", "nome": "nas"}

Le cartelle finiscono sempre in /rete/<nome>. Serve il container con cap_add SYS_ADMIN
(vedi docker-compose.yml); senza, Pinakes lo dice nel pannello e le cartelle restano spente.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socketserver
import subprocess

BASE = "/rete"
SOCK = "/run/castarr/mount.sock"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
SERVER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,252}$|^\[[0-9a-fA-F:]+\]$")
SAFE_PATH = re.compile(r"^[^\x00-\x1f,]+$")   # niente caratteri di controllo né virgole (opzioni)


def _run(cmd: list[str], timeout: int = 40) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "il server non risponde (tempo scaduto)"
    except FileNotFoundError as e:
        return False, f"comando mancante nel container: {e.filename}"
    msg = (r.stderr or r.stdout or "").strip().splitlines()
    return r.returncode == 0, (msg[-1] if msg else "")


def _explain(msg: str) -> str:
    low = msg.lower()
    if "permission denied" in low and "mount" in low or "operation not permitted" in low:
        return ("il container non può montare cartelle: aggiungi «cap_add: [SYS_ADMIN, DAC_READ_SEARCH]» e "
                "«security_opt: [apparmor:unconfined]» al servizio Pinakes in docker-compose.yml")
    if "access denied" in low or "permission denied" in low or "error(13)" in low:
        return "accesso negato dal server: controlla utente/password (SMB) o i permessi della condivisione (NFS)"
    if "no such file" in low or "error(2)" in low or "bad share" in low:
        return "la condivisione non esiste sul server: controlla il percorso"
    if any(x in low for x in ("host is down", "no route", "timed out", "tempo scaduto", "error(112)", "error(113)",
                              "could not connect", "connection refused", "unable to find suitable address")):
        return "il server non risponde: è acceso? l'indirizzo è giusto?"
    return msg or "errore sconosciuto"


def handle(req: dict, puid: int, pgid: int) -> dict:
    if req.get("op") == "plugin":       # un plugin installato dal pannello: pacchetti di sistema e servizio root
        from castarr import plugins
        return plugins.prepare_plugin(str(req.get("cartella") or ""), pgid)
    name = str(req.get("nome") or "")
    if not NAME.match(name):
        return {"ok": False, "messaggio": "nome non valido (lettere minuscole, numeri, - e _)"}
    target = os.path.join(BASE, name)
    op = req.get("op")
    if op == "stato":
        return {"ok": True, "montata": os.path.ismount(target)}
    if op == "smonta":
        if not os.path.ismount(target):
            return {"ok": True, "montata": False, "messaggio": "non era montata"}
        ok, msg = _run(["umount", "-l", target])
        return {"ok": ok, "montata": os.path.ismount(target), "messaggio": "smontata" if ok else _explain(msg)}
    if op != "monta":
        return {"ok": False, "messaggio": "operazione sconosciuta"}
    if os.path.ismount(target):
        return {"ok": True, "montata": True, "messaggio": "già montata"}
    tipo, server = req.get("tipo"), str(req.get("server") or "").strip()
    path = str(req.get("percorso") or "").strip()
    if not SERVER.match(server):
        return {"ok": False, "messaggio": "indirizzo del server non valido"}
    if not path or not SAFE_PATH.match(path) or ".." in path.split("/"):
        return {"ok": False, "messaggio": "percorso non valido"}
    os.makedirs(target, exist_ok=True)
    ro = ",ro" if req.get("sola_lettura") else ""
    if tipo == "nfs":
        if not path.startswith("/"):
            path = "/" + path
        cmd = ["mount", "-t", "nfs", f"{server}:{path}", target, "-o", f"soft,timeo=100,retrans=2,nolock{ro}"]
    elif tipo == "smb":
        share = path.strip("/")
        cred = os.path.join("/run/castarr", f"cred-{name}")
        user = str(req.get("utente") or "")
        fd = os.open(cred, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            if user:
                f.write(f"username={user}\npassword={req.get('password') or ''}\n")
            else:
                f.write("username=guest\npassword=\n")
        opts = f"credentials={cred},uid={puid},gid={pgid},file_mode=0664,dir_mode=0775,soft,iocharset=utf8{ro}"
        cmd = ["mount", "-t", "cifs", f"//{server}/{share}", target, "-o", opts]
    else:
        return {"ok": False, "messaggio": "tipo: nfs o smb"}
    ok, msg = _run(cmd)
    if not ok:
        return {"ok": False, "montata": False, "messaggio": _explain(msg)}
    return {"ok": True, "montata": True, "messaggio": "montata"}


def serve(puid: int, pgid: int) -> None:
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    os.chmod(os.path.dirname(SOCK), 0o750)
    os.chown(os.path.dirname(SOCK), 0, pgid)
    os.makedirs(BASE, exist_ok=True)
    if os.path.exists(SOCK):
        os.unlink(SOCK)

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                req = json.loads(self.rfile.readline(65536) or b"{}")
                out = handle(req if isinstance(req, dict) else {}, puid, pgid)
            except Exception as e:  # noqa: BLE001 - il servizio non deve mai cadere
                out = {"ok": False, "messaggio": f"errore interno: {e}"}
            self.wfile.write((json.dumps(out) + "\n").encode())

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    with Server(SOCK, H) as srv:
        os.chown(SOCK, 0, pgid)
        os.chmod(SOCK, 0o660)
        srv.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--puid", type=int, default=1000)
    ap.add_argument("--pgid", type=int, default=1000)
    a = ap.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("castarr.mounter va avviato come root (dall'entrypoint)")
    serve(a.puid, a.pgid)
