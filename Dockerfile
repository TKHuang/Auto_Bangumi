# syntax=docker/dockerfile:1

# WebUI: build the static files.
FROM node:26-alpine AS webui-builder

WORKDIR /webui

# Node 26 ships no Corepack. HUSKY=0 skips the git hooks pnpm install sets up.
RUN npm install -g pnpm@12.25.1
ENV HUSKY=0

# pnpm-workspace.yaml carries allowBuilds; without it the install fails.
COPY webui/package.json webui/pnpm-lock.yaml webui/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile

COPY webui/ ./
RUN pnpm build


# Backend dependencies: the locked venv, from the lock file alone, so a
# change to the Python source reuses this layer. No ARG VERSION here: opencc's
# setup reads a VERSION variable from the environment.
FROM python:3.14-slim-trixie AS backend-builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project


# Runtime: the venv, the source and the WebUI; no compiler, no uv.
FROM python:3.14-slim-trixie AS runtime

ENV LANG="C.UTF-8" \
    TZ=Asia/Shanghai \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    AB_BACKEND_DIR=/app \
    PATH="/app/.venv/bin:$PATH"

RUN set -ex && \
    apt-get update && \
    apt-get install -y --no-install-recommends tini gosu tzdata && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --system -g 911 ab && \
    useradd --system -g ab -d /home/ab -s /usr/sbin/nologin -u 911 ab && \
    mkdir -p /home/ab /app/config /app/data

WORKDIR /app

COPY --from=backend-builder /app/.venv /app/.venv
# The app does not run as root, and COPY keeps the modes of the host: a file
# only its owner can read (600) would stop the start.
COPY --chmod=u=rwX,go=rX backend/src/. ./
COPY --chmod=u=rwX,go=rX backend/alembic ./alembic
COPY --chmod=u=rwX,go=rX backend/alembic.ini ./alembic.ini
COPY --chmod=u=rwX,go=rX --from=webui-builder /webui/dist ./dist
COPY --chmod=755 entrypoint.sh /entrypoint.sh

# Set last, so a new version only rebuilds this layer. Bytecode is compiled
# here because the code is owned by root and the app cannot write it later.
ARG VERSION=0.0.0
RUN echo "VERSION='${VERSION}'" > module/__version__.py && \
    python -m compileall -q /app/module /app/main.py /app/alembic

ENTRYPOINT ["tini", "-g", "--", "/entrypoint.sh"]

EXPOSE 7892
VOLUME [ "/app/config" , "/app/data" ]
