# reel-digest container image. Works with `podman build` and `docker build`.
#
#   podman build -t localhost/reel-digest:latest .
#
# To pick up a newer yt-dlp without installing uv on the host (the platforms change often):
#
#   podman build --build-arg UPGRADE_YTDLP=1 -t localhost/reel-digest:latest .

# ---------------------------------------------------------------- build stage
FROM docker.io/library/python:3.12-slim-bookworm AS build

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src
ARG UPGRADE_YTDLP=0

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock README.md ./
RUN if [ "$UPGRADE_YTDLP" = "1" ]; then uv lock --upgrade-package yt-dlp; fi \
 && uv sync --no-dev --no-install-project $([ "$UPGRADE_YTDLP" = "1" ] || echo --locked)

COPY src ./src
COPY examples ./examples
RUN uv sync --no-dev --no-editable $([ "$UPGRADE_YTDLP" = "1" ] || echo --locked)

# -------------------------------------------------------------- runtime stage
FROM docker.io/library/python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg git openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Non-root user. 10001 is arbitrary. To keep data in host folders you own, build with your
# own IDs (compose.override.example.yaml does): ssh needs the running UID to exist here.
ARG APP_UID=10001
ARG APP_GID=10001
RUN groupadd --gid "$APP_GID" app \
 && useradd --uid "$APP_UID" --gid "$APP_GID" --no-create-home --home-dir /tmp/home --shell /usr/sbin/nologin app \
 && mkdir -p /data/context /data/jobs /data/state \
 && chown -R "$APP_UID:$APP_GID" /data

COPY --from=build /app/.venv /app/.venv
COPY --chmod=755 scripts/verify-isolation.sh /usr/local/bin/verify-isolation.sh
COPY --chmod=755 scripts/container-entrypoint.sh /usr/local/bin/container-entrypoint.sh

# The root filesystem can be read-only: everything written goes to /data (volumes) or
# /tmp (tmpfs). HOME and caches point at /tmp so tools that expect them still work.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/home \
    XDG_CACHE_HOME=/tmp/cache \
    CONTEXT_DIR=/data/context \
    JOBS_DIR=/data/jobs \
    STATE_DIR=/data/state

USER app
WORKDIR /data
VOLUME ["/data/context", "/data/jobs", "/data/state"]

ENTRYPOINT ["container-entrypoint.sh"]
CMD ["bot"]
