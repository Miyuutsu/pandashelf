# PandaShelf

Local-only Python desktop library browser, image/archive/PDF reader, and media acquisition/packaging CLI backed by SQLite.

## Quick Start

```bash
# Install dependencies (including PyQt6 GUI and pytest dev tools)
uv sync --extra gui

# Launch the desktop browser & reader
uv run pandashelf-ui

# Check database, ledger, and pipeline health
uv run pandashelf status

# Run formatter, linter, and unit tests
uv run ruff format .
uv run ruff check .
uv run pytest
```

## Documentation

* **[Architecture & Directory Map](docs/ARCHITECTURE.md)** — Package layout (`core/`, `ui/`, `metadata/`, `pipeline/`, `plugins/`), dependency rules, and where to edit specific features.
* **[Daily Workflows](docs/WORKFLOWS.md)** — Copy-pasteable commands for scanning, RanobeDB/external enrichment, the E-Hentai pipeline, ledger management, and `.cbz` packaging.
* **[SQLite Schema Reference](docs/SCHEMA.md)** — Table-by-table reference for `local_library.sqlite`, `state/ledger.sqlite`, and `state/pipeline.sqlite`.