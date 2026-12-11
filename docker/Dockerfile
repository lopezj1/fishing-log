# syntax=docker/dockerfile:1
# fishing-log Telegram bot image (#63). Build from the repo root (see docs/deploy.md):
#   docker compose -f docker/compose.yml build
#   docker build -f docker/Dockerfile -t fishing-log .
# The repo is copied to /app and installed editable with uv, so config.py and the parser
# find seed/ next to the code. Data (SQLite DB, photos, caches) is the /data bind mount.

FROM ghcr.io/astral-sh/uv:0.11.25 AS uv

FROM python:3.11-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_PREFERENCE=only-system \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app

# Dependencies first (cached until pyproject.toml / uv.lock change), then the project.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY cli.py config.py ./
COPY pipeline/ pipeline/
COPY seed/ seed/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

# UID/GID 1000 so files the bot writes on the bind mount belong to the host's first user.
RUN groupadd -g 1000 fishing && useradd -u 1000 -g 1000 -m -d /home/fishing fishing \
    && mkdir -p /data && chown 1000:1000 /data
ENV PATH=/app/.venv/bin:$PATH \
    HOME=/home/fishing \
    PYTHONUNBUFFERED=1 \
    FISHING_LOG_DATA_DIR=/data
USER 1000:1000
WORKDIR /data

# Long polling: no port to expose. The check is cheap and catches a missing or unreadable
# data mount / database (the bot creates and migrates the DB on start).
HEALTHCHECK --interval=5m --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import sqlite3; sqlite3.connect('file:/data/fishing_log.db?mode=ro', uri=True, timeout=5).execute('SELECT count(*) FROM trips').fetchone()"]
CMD ["fishing-log", "bot"]
