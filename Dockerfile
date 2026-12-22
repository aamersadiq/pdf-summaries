# syntax=docker/dockerfile:1
# The app image. Built from the lock file, so every build installs the same versions.
#   runtime: production libraries only. The worker, migrate and init use it.
#   dev:     adds the development tools and tests/. Only `docker compose run --rm test` uses it.

ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.11.31

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# --- Build stage: installs libraries into /app/.venv ---
FROM python:${PYTHON_VERSION}-slim AS build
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
FROM python:${PYTHON_VERSION}-slim AS runtime
RUN groupadd --system --gid 10001 pdfsum \
    && useradd --system --uid 10001 --gid pdfsum --create-home pdfsum
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER pdfsum
ENTRYPOINT ["pdfsum"]

# --- Dev: the same app plus the checks ---
FROM build AS dev-build
COPY --from=uv /uv /usr/local/bin/uv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-editable

FROM runtime AS dev
USER root
COPY --from=dev-build /app/.venv /app/.venv
COPY pyproject.toml ./
COPY src ./src
COPY tests ./tests
COPY .env.example compose.yaml compose.langfuse.yaml ./
RUN chown -R pdfsum:pdfsum /app
USER pdfsum
ENV MYPY_CACHE_DIR=/tmp/mypy_cache \
    RUFF_CACHE_DIR=/tmp/ruff_cache \
    PYTHONPATH=/app
ENTRYPOINT []
CMD ["pytest", "-m", "not live"]
