# syntax=docker/dockerfile:1
# The app image. Built from the lock file, so every build installs the same versions.
#   runtime: production libraries only. The worker, migrate and init use it.
#   dev:     adds the development tools, uv, git and tests/. `docker compose run --rm test` and
#            the dev container (`dev` in compose.yaml) use it.

# Python 3.12.16, pinned by digest. To upgrade, change both the tag and the digest.
ARG PYTHON_IMAGE=python:3.12.16-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
ARG UV_VERSION=0.11.31

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# --- Build stage: installs libraries into /app/.venv ---
FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Libraries first, so a code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --no-editable

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- Runtime ---
FROM ${PYTHON_IMAGE} AS runtime
RUN groupadd --system --gid 10001 pdfsum \
    && useradd --system --uid 10001 --gid pdfsum --create-home pdfsum
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY prompts ./prompts
COPY config ./config
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER pdfsum
ENTRYPOINT ["pdfsum"]

# --- Dev: the same app plus the checks ---
# Same install as `build`, plus the dev tools; the app is installed like in production.
FROM build AS dev-build
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable

FROM runtime AS dev
USER root
# git for the editor's source control; uv so the dev container can `uv sync` its own .venv.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=dev-build /app/.venv /app/.venv
COPY pyproject.toml ./
COPY src ./src
COPY tests ./tests
# Config files and docs the tests check (compose, dev container, VS Code, documented commands).
COPY .env.example .gitignore compose.yaml compose.langfuse.yaml Dockerfile .dockerignore ./
COPY .devcontainer ./.devcontainer
COPY .vscode/launch.json .vscode/settings.json ./.vscode/
COPY README.md ./
# The committed test-set files (the PDFs are excluded by .dockerignore).
COPY evals ./evals
COPY docs/ARCHITECTURE.md docs/TECH_STACK.md ./docs/
RUN chown -R pdfsum:pdfsum /app
USER pdfsum
ENV MYPY_CACHE_DIR=/tmp/mypy_cache \
    RUFF_CACHE_DIR=/tmp/ruff_cache
ENTRYPOINT []
CMD ["pytest", "-m", "not live"]
