# Servizio agenti per Pinakes: CLI non interattivi e strumenti di ricerca in sola lettura.
FROM node:24-bookworm-slim
ARG CODEX_CLI_VERSION=0.180.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g @anthropic-ai/claude-code@2.1.325 "@openai/codex@${CODEX_CLI_VERSION}" \
 && claude --version && codex --version
WORKDIR /app
COPY service.py llm.py codex_tools.py /app/
COPY prompts /app/prompts
COPY skills /app/skills
COPY tools /app/tools
ENV HOME=/home/node PYTHONUNBUFFERED=1
USER node
EXPOSE 8799
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8799/salute', timeout=4)"
CMD ["python3", "/app/service.py"]
