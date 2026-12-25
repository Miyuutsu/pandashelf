# PandaShelf Architecture

PandaShelf is a strictly local-only Python desktop library browser, image/archive reader, and media acquisition/packaging CLI backed by SQLite.

## Entrypoints

* `pandashelf_ui.py` — PyQt6 desktop library browser and in-app gallery/PDF reader.
* `pandashelf_cli.py` — Unified CLI for scanning, thumbnails, enrichment, manifests, and the E-Hentai torrent/packaging pipeline.

## Directory Map

| Path | Responsibility |
| :--- | :--- |
| `modules/config.py` | TOML/JSON config loading & atomic saving, `AppPaths`, `LibraryConfig`, path/keybind helpers |
| `modules/database.py` | `local_library.sqlite` schema, migrations, `open_master_ro()`, favorite folders, user flags |
| `modules/library_queries.py` | Pure-Python SQLite search, filter, facet, and reading-progress queries (no Qt deps) |
| `modules/library_indexer.py` | Multi-library disk scanner, provider orchestration, series grouping, invalid-file quarantine |
| `modules/providers.py` | Plugin loader, `DiskItem`/`MetadataRecord` dataclasses, fingerprinting, tag normalization |
| `modules/archives.py` | Folder, ZIP/CBZ, RAR/CBR, 7Z/CB7, and PDF (`pypdfium2`) page reader + payload validator |
| `modules/ebooks.py` | EPUB OPF/cover extraction, PDF metadata/render, ISBN checksum validation, series/volume parsing |
| `modules/thumb_core.py` | Headless cover extraction, JPEG thumbnail generation, per-path locking, CLI pregen |
| `modules/ranobedb.py` | Offline RanobeDB `pg_dump` COPY importer and mmap-backed SQLite search engine |
| `modules/external_metadata.py` | Opt-in metadata lookup (RanobeDB, AniList, MangaDex, OpenLibrary, Google Books) + field locks |
| `modules/state_db.py` | `state/ledger.sqlite` & `state/pipeline.sqlite` schemas, bencode `.torrent` parser, disk-order sort |
| `modules/main_window.py` | Thin PyQt6 coordinator connecting toolbar, facets, views, Info Pane, and viewer tabs/windows |
| `modules/info_pane.py` | Right-hand cover preview, metadata summary, external links, and tag pills widget |
| `modules/fav_folders.py` | Favorite folder CRUD dialog and context-menu builder |
| `modules/viewer.py` | `ViewerWidget` and `ViewerWindow` (navigation, spreads, RTL, zoom, shortcuts) |
| `modules/viewer_canvases.py` | Async `QRunnable` decode/scale tasks, `PageScrollArea`, and `VerticalScrollCanvas` |
| `modules/widgets.py` | `ResultsTableModel`, `LibraryTableView`, `LibraryThumbView`, `ThumbItemDelegate`, `FlowLayout` |
| `modules/thumbnails.py` | Async Qt RAM + disk thumbnail cache (`ThumbnailManager`) and GUI pregen thread |
| `modules/metadata_dialogs.py` | Manual metadata editor (`EditMetadataDialog`) and external search (`MatchMetadataDialog`) |
| `modules/settings_dialog.py` | Settings dialog (General/Viewer, Providers, Paths, Keybindings) |
| `modules/indexer.py` | Thin `QThread` wrapper around `library_indexer.index_libraries()` |
| `plugins/` | Pluggable metadata providers (`files_sqlite`, `files_jsonl`, `epub`, `pdf`, `ranobedb_sqlite`, `comicinfo`, `sidecar`, `eh_sqlite`) |
| `tools/` | CLI subcommands (`status`, `ledger`, `torrents`, `queue`, `download`, `promote`, `cleanup`, `check_alive`, `discover`, `db_merge`, `package`, `enrich`, `export_manifest`, `filters`) |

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
  -> library_indexer.index_libraries()
  -> plugins/* (resolve -> enrich, honoring metadata_locks)
  -> local_library.sqlite (items, item_tags, series)
  -> library_queries.py -> MainWindow (List/Thumb views + InfoPaneWidget + ViewerWidget)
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
Completed/ -> package (ComicInfo.xml + .cbz) -> updates ledger.sqlite & local_library.sqlite
```

## Quick "Where Do I Edit X?" Guide

* **Search syntax or sort orders:** `modules/library_queries.py`
* **Info Pane layout or metadata display:** `modules/info_pane.py`
* **Viewer hotkeys, spread logic, or zoom:** `modules/viewer.py` and `modules/viewer_canvases.py`
* **Thumbnail sizing or HiDPI rendering:** `modules/widgets.py` (`ThumbItemDelegate`) and `modules/thumb_core.py`
* **EPUB/PDF parsing or volume/series detection:** `modules/ebooks.py`, `plugins/epub.py`, `plugins/pdf.py`
* **EH filter rules (`[filters]`):** `tools/filters.py`
* **Config defaults or new TOML keys:** `modules/config.py` and `pandashelf.example.toml`