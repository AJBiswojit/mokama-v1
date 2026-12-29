# MoKama API image — multi-stage, non-root.
#
# NOT VERIFIED IN THE ARENA SANDBOX: Docker is not installed there
# (docs/CAPABILITY_REPORT.md). This file is validated for syntax and consistency
# by `make docker-validate` in CI and on a developer machine; it must not be
# reported as built or run until `docker build` actually executed.

ARG PYTHON_VERSION=3.12

# ---------- Stage 1: build wheels ----------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install --no-install-recommends -y build-essential libpq-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml README.md ./
COPY app ./app
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install .

# ---------- Stage 2: runtime ----------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}" \
    APP_ENV=prod \
    PORT=8000

RUN apt-get update \
 && apt-get install --no-install-recommends -y libpq5 curl \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 1001 mokama \
 && useradd --system --uid 1001 --gid mokama --create-home mokama

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=mokama:mokama alembic.ini ./
COPY --chown=mokama:mokama app ./app

USER mokama
EXPOSE 8000

# Liveness only: readiness needs PostgreSQL and Redis, which must not make the
# container restart-loop when a dependency is down.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT}/healthz" || exit 1

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-access-log"]
