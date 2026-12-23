FROM python:3.13-slim-bookworm

# Optional: pin a specific uv release tag (e.g. ghcr.io/astral-sh/uv:0.14.0) for strict reproducibility
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    UV_NO_PROGRESS=1 \
    PATH="/app/.venv/bin:$PATH"

# Runtime archive/image fallbacks (7zip for .7z/.cb7/.rar, ffmpeg for video & broken-image fallbacks)
RUN apt-get update && apt-get install -y --no-install-recommends \
        7zip \
        ffmpeg \
        libarchive-tools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install only headless core + server dependencies (excludes PyQt6 gui extra)
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --extra server

# Copy application code
COPY pandashelf.py pandashelf_cli.py ./
COPY modules/ ./modules/
COPY plugins/ ./plugins/
COPY tools/ ./tools/
COPY web/ ./web/

RUN mkdir -p /data /media

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)" || exit 1

CMD ["python", "pandashelf.py", "--config", "/config/pandashelf.toml", "--host", "0.0.0.0", "--port", "8080"]
