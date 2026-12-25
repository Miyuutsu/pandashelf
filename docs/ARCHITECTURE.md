# PandaShelf Architecture

PandaShelf is a local-only Python desktop library browser, image/archive reader, and media acquisition/packaging CLI backed by SQLite.

## Entrypoints

* `pandashelf_ui.py` — PyQt6 desktop library browser and in-app gallery/PDF reader.
* `pandashelf_cli.py` — Unified CLI for scanning, thumbnails, enrichment, manifests, and the E-Hentai torrent/packaging pipeline.

## Package Layout & Dependency Rules

Dependencies flow strictly downward so you can edit one subsystem without loading the others into your head:

```text
ui/  ──────────┐
               ├──▶ metadata/ ──┐
pipeline/ ─────┘                ├──▶ core/  ◀── plugins/
```

* **`core/`** never imports from `ui/`, `metadata/`, or `pipeline/`.
* **`pipeline/`** never imports from `ui/`.
* **`ui/`** talks to SQLite through `ui/library_queries.py` and `core/database.py` rather than embedding raw SQL in widgets.

### `core/` — Shared Primitives

| File | Responsibility |
| :--- | :--- |
| `core/config.py` | TOML/JSON config loading & atomic saving, `AppPaths`, `LibraryConfig`, path/keybind helpers |
| `core/database.py` | `local_library.sqlite` schema, migrations, `open_master_ro()`, favorite folders, user flags |
| `core/providers.py` | Plugin loader, `DiskItem`/`MetadataRecord` dataclasses, fingerprinting, tag normalization |
| `core/archives.py` | Folder, ZIP/CBZ, RAR/CBR, 7Z/CB7, and PDF (`pypdfium2`) page reader + payload validator |
| `core/ebooks.py` | EPUB OPF/cover extraction, PDF metadata/render, ISBN checksum validation, series/volume parsing |
| `core/thumb_core.py` | Headless cover extraction, JPEG thumbnail generation, per-path locking, CLI pregen |
| `core/utils.py` | Natural sorting, byte/timestamp formatting, OS open/reveal helpers |
| `core/qt_compat.py` | Thin PyQt6 import shim |

### `ui/` — Desktop Browser & Reader (PyQt6)

| File | Responsibility |
| :--- | :--- |
| `ui/main_window.py` | Thin coordinator connecting toolbar, facet sidebar, views, Info Pane, and viewer tabs/windows |
| `ui/library_queries.py` | Pure-Python SQLite search, filter, facet, and reading-progress queries (no Qt deps) |
| `ui/info_pane.py` | Right-hand cover preview, metadata summary, external links, and tag pills widget |
| `ui/fav_folders.py` | Favorite folder CRUD dialog and context-menu builder |
| `ui/viewer.py` | `ViewerWidget` and `ViewerWindow` (navigation, spreads, RTL, zoom, shortcuts) |
| `ui/viewer_canvases.py` | Async `QRunnable` decode/scale tasks, `PageScrollArea`, and `VerticalScrollCanvas` |
| `ui/widgets.py` | `ResultsTableModel`, `LibraryTableView`, `LibraryThumbView`, `ThumbItemDelegate`, `FlowLayout` |
| `ui/thumbnails.py` | Async Qt RAM + disk thumbnail cache (`ThumbnailManager`) and GUI pregen thread |
| `ui/metadata_dialogs.py` | Manual metadata editor (`EditMetadataDialog`) and external search (`MatchMetadataDialog`) |
| `ui/settings_dialog.py` | Settings dialog (General/Viewer, Providers, Paths, Keybindings) |
| `ui/indexer.py` | Thin `QThread` wrapper around `metadata.library_indexer.index_libraries()` |

### `metadata/` — Scanning, RanobeDB & Enrichment

| File | Responsibility |
| :--- | :--- |
| `metadata/library_indexer.py` | Multi-library scan orchestrator, provider resolution, lock/flag preservation, DB writes |
| `metadata/library_fs.py` | Disk traversal (`gallery`/`book`/`mixed`), media-type detection, invalid-payload quarantine |
| `metadata/series_sync.py` | Series slugging, grouping, cover assignment, and orphan cleanup |
| `metadata/ranobedb.py` | Offline mmap-backed RanobeDB SQLite query engine and title/author similarity scoring |
| `metadata/ranobedb_import.py` | Streaming PostgreSQL `COPY` dump importer and CLI downloader for `ranobedb.sqlite` |
| `metadata/external_metadata.py` | Opt-in per-library guardrails, SQLite cache, field locks, and DB apply/edit helpers |
| `metadata/external_clients.py` | Pure HTTPS API clients (RanobeDB API, AniList, MangaDex, OpenLibrary, Google Books) |
| `metadata/enrich.py` | CLI subcommand for ad-hoc external search and batch series/item enrichment |
| `metadata/export_manifest.py` | Exports `local_library.sqlite` to portable `files.sqlite` or `files.jsonl(.gz)` |

### `pipeline/` — E-Hentai Acquisition & `.cbz` Packaging

| File | Responsibility |
| :--- | :--- |
| `pipeline/state_db.py` | `state/ledger.sqlite` & `state/pipeline.sqlite` schemas, bencode `.torrent` parser, disk-order sort |
| `pipeline/filters.py` | `[filters]` and per-category override evaluator for E-Hentai galleries |
| `pipeline/status.py` | Read-only health dashboard across disk directories and all SQLite DBs |
| `pipeline/ledger.py` | Immutable acquisition ledger maintenance (`seed`, `verify`, `stats`) |
| `pipeline/torrents.py` | Local `.torrent` pool indexer, hash deduplicator, and HTTP/magnet fetcher |
| `pipeline/queue.py` | Ledger-aware download queue builder with inline `_collisions/` isolation |
| `pipeline/download.py` | Managed local `aria2c` JSON-RPC runner with live verification and promotion |
| `pipeline/promote.py` | Finished download verifier, safe cross-FS mover, and ledger recorder |
| `pipeline/cleanup.py` | Stale `.aria2` partial purger (dry-run by default) |
| `pipeline/discover.py` | Resumable E-Hentai/ExHentai discovery DB, cursor state, and `gdata` batch enrichment |
| `pipeline/discover_parse.py` | Pure-Python `[filters]` -> `f_search`/`f_cats` query compiler, ban check, and HTML parser |
| `pipeline/check_alive.py` | Resumable EH batch API checker for no-torrent galleries |
| `pipeline/db_merge.py` | Merges external SQLite DBs and MySQL `.sql` dumps into `eh_database.sqlite` |
| `pipeline/package.py` | Per-file atomic Kavita `.cbz` packaging orchestrator and ledger/DB sync |
| `pipeline/cbz_builder.py` | `ComicInfo.xml` builder, archive extraction, ZIP/CBZ repacking, tail-append, CRC verification |

### `plugins/` & `tests/`

* **`plugins/`:** Pluggable metadata resolvers (`files_sqlite`, `files_jsonl`, `epub`, `pdf`, `ranobedb_sqlite`, `comicinfo`, `sidecar`, `eh_sqlite`).
* **`tests/`:** Headless `pytest` suite (`test_filters`, `test_ebooks`, `test_plugins`, `test_state_db`, `test_library_queries`).

## The Three SQLite Databases

| Database | Role | Rebuildable? |
| :--- | :--- | :--- |
| `local_library.sqlite` | Desktop UI index, tags, series, metadata locks/cache, favorites, hidden flags, reading progress | Items/tags/series are rebuildable via `scan --force`; **back up** for favorites, locks, and reading progress |
| `state/ledger.sqlite` | Permanent, append-focused record of every acquired gallery/torrent (`acquired` table) | **Treat as permanent** — prevents re-downloading renamed or repacked `.cbz` files |
| `state/pipeline.sqlite` | Operational state: `.torrent` index, download queue, EH API check cache, failed package jobs | **Disposable** — can be deleted and rebuilt via `torrents index` + `queue` |

Optional read-only/reference databases configured under `[paths]`: `eh_database.sqlite`, `eh_discover.sqlite`, `ranobedb.sqlite`, `files.sqlite`, and `files.jsonl`.

## Data Flows

### 1. Library Scan & Desktop UI

```text
Disk folders ([[libraries]])
  -> metadata/library_fs.py -> metadata/library_indexer.py
  -> plugins/* (resolve -> enrich, honoring metadata_locks)
  -> metadata/series_sync.py -> local_library.sqlite
  -> ui/library_queries.py -> ui/main_window.py (InfoPaneWidget + ViewerWidget)
```

### 2. E-Hentai Acquisition & Packaging Pipeline

```text
discover / db-merge -> eh_database.sqlite
torrent_dirs/*.torrent -> torrents index -> state/pipeline.sqlite (torrent_files)
eh_database + pipeline + ledger + [filters] -> queue -> pipeline.sqlite (queue_items)
queue_items -> download (aria2c RPC) -> Downloads/
Downloads/ -> promote (verify bytes/files/media)
  ├── valid    -> Completed/ + state/ledger.sqlite
  ├── invalid  -> Completed_Invalid/ + state/ledger.sqlite
  └── mismatch -> Downloads_Mismatch/
Completed/ -> package (cbz_builder.py) -> updates ledger.sqlite & local_library.sqlite
```

## Quick "Where Do I Edit X?" Guide

* **Search syntax or sort orders:** `ui/library_queries.py`
* **Info Pane layout or metadata display:** `ui/info_pane.py`
* **Favorite folders UI or DB behavior:** `ui/fav_folders.py` and `core/database.py`
* **Viewer hotkeys, spread logic, or zoom:** `ui/viewer.py` and `ui/viewer_canvases.py`
* **Thumbnail sizing or HiDPI rendering:** `ui/widgets.py` (`ThumbItemDelegate`) and `core/thumb_core.py`
* **EPUB/PDF parsing or volume/series detection:** `core/ebooks.py`, `plugins/epub.py`, `plugins/pdf.py`
* **External book/manga scrapers or RanobeDB scoring:** `metadata/external_clients.py` and `metadata/ranobedb.py`
* **EH filter rules or search query compilation:** `pipeline/filters.py` and `pipeline/discover_parse.py`
* **`ComicInfo.xml` fields or CBZ repacking:** `pipeline/cbz_builder.py`
* **Config defaults or new TOML keys:** `core/config.py` and `pandashelf.example.toml`