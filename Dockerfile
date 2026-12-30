# syntax=docker/dockerfile:1
# Pinakes: la libreria (API, pannello, ciclo), con ffmpeg per la conversione. Tutto il resto lo portano
# i plugin, a parte: si installano dal pannello (Impostazioni → Plugin) o con PINAKES_PLUGINS (sotto).
FROM python:3.13-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libarchive-tools poppler-utils mesa-va-drivers mesa-vulkan-drivers libvulkan1 nfs-common cifs-utils \
      iproute2 \
 && rm -rf /var/lib/apt/lists/*

# KCC (Kindle Comic Converter) per «Invia a Kindle» dei fumetti: versione fissata (stessa di Safara),
# in un ambiente Python suo, prima del codice così il livello resta in cache fra un deploy e l'altro
RUN apt-get update && apt-get install -y --no-install-recommends curl \
 && curl -fsSL https://github.com/ciromattia/kcc/archive/4cdbb4beefe5d07a2ae1b3d2776027e711042a32.tar.gz -o /tmp/kcc.tar.gz \
 && mkdir -p /opt/kcc/src && tar -xzf /tmp/kcc.tar.gz --strip-components=1 -C /opt/kcc/src && rm /tmp/kcc.tar.gz \
 && python3 -m venv /opt/kcc/venv \
 && /opt/kcc/venv/bin/pip install --no-cache-dir \
      "Pillow>=11.3.0" "psutil>=7.2.2" "requests>=2.34.2" "python-slugify>=8.0.4,<9.0.0" "packaging>=26.2" \
      "mozjpeg-lossless-optimization>=1.2.0" "natsort>=8.4.0" "numpy>=1.22.4" "PyMuPDF>=1.18.0" \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# Agente di ricerca (castarr-agent) nello stesso container, FACOLTATIVO: Node e i CLI Claude/Codex si installano solo se
# il contesto di build contiene castarr-agent/ (il pacchetto per gli amici no: qui non succede niente) e
# CON_AGENTE=1 (predefinito; --build-arg CON_AGENTE=0 per escluderlo). Il codice dell'agente si copia più sotto.
# Node: tarball ufficiale con controllo sha256 (stessa versione dell'immagine node:24 usata finora).
ARG CON_AGENTE=1
ARG NODE_VERSION=24.22.3
ARG NODE_SHA256_X64=061ec3e3062115705b56b51fa9cc330ab50d34b6969387d4e4b1a50c6809acc2
ARG NODE_SHA256_ARM64=261af2af250dfd7e9f25cf151d1b2713a0adf8f10a9ad116c4947f68627affe8
ARG CLAUDE_CODE_VERSION=2.1.325
ARG CODEX_CLI_VERSION=0.180.0
COPY docker/entrypoint.sh castarr-agen[t]/Dockerfile /tmp/agente-ctx/
RUN if [ "$CON_AGENTE" = "1" ] && [ -f /tmp/agente-ctx/Dockerfile ]; then \
      set -e; \
      case "$(dpkg --print-architecture)" in \
        amd64) node_arch=x64;   node_sha="$NODE_SHA256_X64" ;; \
        arm64) node_arch=arm64; node_sha="$NODE_SHA256_ARM64" ;; \
        *) echo "agente: architettura non supportata"; exit 1 ;; \
      esac; \
      apt-get update && apt-get install -y --no-install-recommends curl ca-certificates; \
      curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.gz" -o /tmp/node.tgz; \
      echo "${node_sha}  /tmp/node.tgz" | sha256sum -c -; \
      tar -xzf /tmp/node.tgz -C /usr/local --strip-components=1 \
          --exclude='*/CHANGELOG.md' --exclude='*/LICENSE' --exclude='*/README.md'; \
      rm /tmp/node.tgz; \
      npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_CLI_VERSION}"; \
      node --version; claude --version; codex --version; \
      apt-get purge -y curl; apt-get autoremove -y; rm -rf /var/lib/apt/lists/* /root/.npm; \
    fi; \
    rm -rf /tmp/agente-ctx

WORKDIR /app
COPY pyproject.toml README.md ./
COPY castarr ./castarr
RUN pip install --no-cache-dir . \
 && castarr --help > /dev/null \
 && ffmpeg -hide_banner -filters | grep -q zscale

# Codice dell'agente (se c'è nel contesto e CON_AGENTE=1); l'entrypoint lo avvia come processo separato senza privilegi
COPY docker/entrypoint.sh castarr-agen[t] /opt/agente/
RUN if [ "$CON_AGENTE" = "1" ] && [ -f /opt/agente/service.py ]; then rm /opt/agente/entrypoint.sh; else rm -rf /opt/agente; fi

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

ENV PYTHONUNBUFFERED=1 PUID=1000 PGID=1000

# Plugin dentro l'immagine (facoltativo): repository GitHub o id, separati da virgole. Codice, librerie Python e
# pacchetti di sistema finiscono nell'immagine (/opt/pinakes/plugins), pronti al primo avvio. Es.:
#   docker build --build-arg PINAKES_PLUGINS="https://github.com/utente/pinakes-plugin-uno,utente/pinakes-plugin-due@v1.0.0" .
# Repository privati: il token passa come secret della build, così non resta nell'immagine:
#   PINAKES_PLUGIN_TOKEN=ghp_... docker build --secret id=pinakes_plugin_token,env=PINAKES_PLUGIN_TOKEN --build-arg PINAKES_PLUGINS=... .
# In alternativa PINAKES_PLUGINS nel compose: si installano al primo avvio, nella cartella /config/plugins.
ARG PINAKES_PLUGINS=""
RUN --mount=type=secret,id=pinakes_plugin_token,required=false \
    if [ -n "$PINAKES_PLUGINS" ]; then \
      PINAKES_PLUGIN_TOKEN="$(cat /run/secrets/pinakes_plugin_token 2>/dev/null || true)" python -m castarr.plugins immagine; \
    fi
EXPOSE 8787
VOLUME ["/config"]
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/salute', timeout=4)"

CMD ["castarr", "server", "--config", "/config/castarr.yaml"]
