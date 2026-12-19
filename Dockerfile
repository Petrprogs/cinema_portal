# Python >=3.12 обязателен: в server.py используются вложенные кавычки в f-строках (PEP 701)
FROM python:3.12-slim

# ffmpeg нужен по README (локальные/прокси-потоки), curl — для скачивания htorrent
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

# htorrent CLI: нужен server.py для `htorrent info` (Rutracker-стриминг).
# Версия зафиксирована; архитектура выбирается под целевой образ (amd64/arm64).
ARG TARGETARCH
RUN HTORRENT_VERSION=v0.5.4 && \
    if [ "$TARGETARCH" = "arm64" ]; then HTORRENT_ARCH=aarch64; else HTORRENT_ARCH=x86_64; fi && \
    curl -fsSL -o /usr/local/bin/htorrent \
      "https://github.com/pojntfx/htorrent/releases/download/${HTORRENT_VERSION}/htorrent.linux-${HTORRENT_ARCH}" && \
    chmod +x /usr/local/bin/htorrent && \
    htorrent --help >/dev/null

WORKDIR /app

COPY requirements.txt .
# Докачка аддона (uBO) иногда рвётся — ретраим, без manifest.json билд невалиден
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install-deps firefox \
    && for i in 1 2 3; do python -m camoufox fetch \
        && test -f /root/.cache/camoufox/addons/UBO/manifest.json && break \
        || sleep 10; done \
    && test -f /root/.cache/camoufox/addons/UBO/manifest.json

COPY server.py utils.py VideoBalancersApi.py tts_dub.py stress_overrides.txt censor.py profanity.txt config.py.example db.json.example ./
COPY videobalancers/ ./videobalancers/
COPY templates/ ./templates/
COPY res/ ./res/

ENV PYTHONUNBUFFERED=1

EXPOSE 5001

# Если config.py / db.json не подмонтированы — создать из примеров, затем старт
CMD ["sh", "-c", "test -f config.py || cp config.py.example config.py; test -f db.json || cp db.json.example db.json; exec python server.py"]
