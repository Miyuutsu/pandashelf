# PandaShelf Daily Workflows

All commands run via `uv run` from the repository root and auto-discover `pandashelf.toml` (override with `-c path/to/config.toml` or `--base path/to/data`).

## Desktop App & Health Check

```bash
# Launch desktop browser & reader
uv run python pandashelf_ui.py

# Read-only health summary of disk dirs, SQLite DBs, ledger, and queue
uv run python pandashelf_cli.py status
```

## Library Scanning & Thumbnails

```bash
# Incremental scan of all enabled [[libraries]]
uv run python pandashelf_cli.py scan

# Scan one specific library slug (or force full metadata refresh)
uv run python pandashelf_cli.py scan --library light_novels
uv run python pandashelf_cli.py scan --library light_novels --force

# Headlessly pre-generate missing cover thumbnails into .thumb_cache/
uv run python pandashelf_cli.py pregen-thumbs --workers 4
```

## Metadata Enrichment & Portable Manifests

Libraries must opt in by setting `external_providers = [...]` on their `[[libraries]]` block in `pandashelf.toml`.

```bash
# Download & import (or import a local) offline RanobeDB dump
uv run python -m metadata.ranobedb_import --download
uv run python -m metadata.ranobedb_import /path/to/rndb-db-public-latest.dump.gz -o data/ranobedb.sqlite

# Test a lookup without writing to DB
uv run python pandashelf_cli.py enrich --library light_novels --search "No Game No Life"
uv run python pandashelf_cli.py enrich --library light_novels --isbn 9780316383110

# Preview and apply batch enrichment (series first, then individual volumes)
uv run python pandashelf_cli.py enrich --library light_novels --target series --dry-run
uv run python pandashelf_cli.py enrich --library light_novels --target series --limit 100
uv run python pandashelf_cli.py enrich --library light_novels --target items --limit 200

# Export portable manifests from local_library.sqlite
uv run python pandashelf_cli.py export-manifest --format sqlite --fresh
uv run python pandashelf_cli.py export-manifest --format jsonl.gz
```

## E-Hentai Acquisition Pipeline

```bash
# 1. Discover newer galleries using rules derived from [filters]
uv run python pandashelf_cli.py discover --dry-run
uv run python pandashelf_cli.py discover --max-pages 25
uv run python pandashelf_cli.py discover --status

# 2. Merge discoveries (or external SQLite / MySQL .sql dumps) into eh_database.sqlite
uv run python pandashelf_cli.py db-merge --sqlite data/eh_discover.sqlite

# 3. Index local .torrent pools, optionally dedup or fetch missing .torrents
uv run python pandashelf_cli.py torrents index --workers 4
uv run python pandashelf_cli.py torrents dedup                 # dry-run
uv run python pandashelf_cli.py torrents dedup --execute
uv run python pandashelf_cli.py torrents fetch --method http --dry-run

# 4. Build ledger-aware download queue in state/pipeline.sqlite
uv run python pandashelf_cli.py queue --dry-run
uv run python pandashelf_cli.py queue

# 5. Run managed aria2c downloader (auto-verifies & promotes each finished item)
uv run python pandashelf_cli.py download
uv run python pandashelf_cli.py download --retry-stalled

# 6. Manually promote any leftover finished items or purge stalled .aria2 partials
uv run python pandashelf_cli.py promote --dry-run
uv run python pandashelf_cli.py promote
uv run python pandashelf_cli.py cleanup --stalled-only         # dry-run
uv run python pandashelf_cli.py cleanup --stalled-only --execute

# 7. Check no-torrent galleries via EH batch API for newly uploaded torrents
uv run python pandashelf_cli.py check-alive --limit 500 --export-alive
```

## Ledger & Kavita `.cbz` Packaging

```bash
# Seed or verify immutable acquisition ledger (strictly read-only on Completed/)
uv run python pandashelf_cli.py ledger seed --dry-run
uv run python pandashelf_cli.py ledger seed
uv run python pandashelf_cli.py ledger verify
uv run python pandashelf_cli.py ledger stats

# Embed ComicInfo.xml and convert archives/folders to .cbz atomically
uv run python pandashelf_cli.py package --dry-run
uv run python pandashelf_cli.py package --limit 50
uv run python pandashelf_cli.py package --only-types zip
```

## Code Quality & Tests

```bash
uv run ruff format .
uv run ruff check .
uv run pytest
```