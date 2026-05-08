FROM python:3.12-slim AS base

# Don't write .pyc files, don't buffer stdout (logs appear immediately).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# uv is the dependency manager. Copy the standalone binary from the official image.
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv

WORKDIR /app

# Copy lockfile first so Docker caches the install layer when only source changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Now copy source. This layer rebuilds whenever code changes, but deps stay cached.
COPY src ./src
COPY README.md ./README.md
RUN uv sync --frozen --no-dev

# Non-root user. no container ever runs as root in prod.
RUN useradd --create-home --shell /bin/bash app && chown -R app:app /app
USER app

ENV PATH="/app/.venv/bin:$PATH"

# Default command is the API. The worker service overrides it in compose.
CMD ["uvicorn", "job_queue.main:app", "--host", "0.0.0.0", "--port", "8000"]