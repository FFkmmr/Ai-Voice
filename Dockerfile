# syntax=docker/dockerfile:1
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ── deps layer (cached unless requirements.txt changes) ──────────────────────
FROM base AS deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── final image ───────────────────────────────────────────────────────────────
FROM base AS final

# ffmpeg/ffprobe: mp3 export, project assembly (concat of provider mp3s),
# and accurate duration probing of uploaded/compressed media.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deps /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

COPY alembic.ini .
COPY alembic/ alembic/
COPY app/ app/

COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

# storage is mounted as a volume at runtime — directory just needs to exist
RUN mkdir -p /app/storage

EXPOSE 8000

ENTRYPOINT ["/docker-entrypoint.sh"]
