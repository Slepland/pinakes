#!/bin/sh
# Avvio come root solo per sistemare i permessi di /config, poi gira come PUID:PGID
# (così i file in libreria appartengono al tuo utente, come per gli altri container).
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    mkdir -p /config
    chown "$PUID:$PGID" /config
    # plugin (castarr/plugins.py): installa quelli chiesti (PINAKES_PLUGINS, plugin_installa), i loro pacchetti di
    # sistema e avvia i servizi root dei plugin installati. Mai bloccante.
    python -m castarr.plugins prepara --config "${PINAKES_CONFIG:-/config/castarr.yaml}" --puid "$PUID" --pgid "$PGID" || true
    for f in /config/castarr.db /config/castarr.db-journal /config/castarr.db-wal; do
        [ -e "$f" ] && chown "$PUID:$PGID" "$f"
    done
    # accesso alla GPU (VAAPI): il gruppo proprietario di /dev/dri/renderD*
    GROUPS_OPT="--clear-groups"
    for d in /dev/dri/renderD*; do
        [ -e "$d" ] && GROUPS_OPT="--groups=$(stat -c %g "$d")" && break
    done
    # cartelle di rete (NFS/SMB) da montare dal pannello: un piccolo servizio resta root
    # e risponde solo al gruppo di castarr (vedi castarr/mounter.py)
    python -m castarr.mounter --puid "$PUID" --pgid "$PGID" &
    # agente (castarr-agent), se è nell'immagine (/opt/agente): processo a parte, senza privilegi (PUID:PGID, nessun
    # gruppo né capability), in ascolto solo su 127.0.0.1:8799; se cade riparte. Pinakes lo trova da solo (issue #63):
    # la chiave fra i due, se AGENT_API_KEY non c'è, è nuova a ogni avvio, vive solo nell'ambiente dei due processi e
    # non va scritta né letta da nessuno. Il login Claude dell'agente va montato in /home/agente.
    if [ -f /opt/agente/service.py ]; then
        if [ -z "${AGENT_API_KEY:-}" ]; then
            AGENT_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
        fi
        export AGENT_API_KEY
        mkdir -p /home/agente
        chown "$PUID:$PGID" /home/agente
        (
            while true; do
                HOME=/home/agente AGENT_HOST=127.0.0.1 AGENT_TOOLS=/opt/agente/tools \
                    setpriv --reuid="$PUID" --regid="$PGID" --clear-groups --no-new-privs \
                            --bounding-set=-all --inh-caps=-all \
                            python3 /opt/agente/service.py || true
                sleep 5
            done
        ) &
    fi
    exec setpriv --reuid="$PUID" --regid="$PGID" $GROUPS_OPT "$@"
fi
exec "$@"
