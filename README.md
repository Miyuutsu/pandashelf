# pandashelf

A fast, read-only Linux desktop browser and reader for large local comic, manga, and image-archive libraries (Qt 6), paired with an optional pure-stdlib CLI toolkit for Kavita-compatible `.cbz` packaging and archive library management.

Built to stay responsive across multi-terabyte libraries and tens of thousands of archives without modifying files during browsing.

---

## Architecture & Safety Boundary

The repository is strictly split into two entry points:

* **`pandashelf.py` (GUI Reader — strictly read-only):** Indexes, searches, thumbnails, and reads your library. It never moves, edits, or deletes source archives or folders, and never imports anything from `tools/`.
* **`pandashelf_cli.py` (CLI Toolkit — optional):** Standalone pure-Python-stdlib command-line suite for packaging archives into Kavita-ready `.cbz` files (`ComicInfo.xml`), exporting portable manifests, and managing optional torrent/metadata pipelines.

Users who only want a desktop archive browser and reader can ignore `pandashelf_cli.py` and `tools/` entirely.

---

## Features

### Desktop Reader (`pandashelf.py`)
* **Multi-format archive support:** Reads folders, `.zip`/`.cbz`, `.rar`/`.cbr`, `.7z`/`.cb7`, nested archives, multi-volume series directories, and single images/videos.
* **Lock-free ZIP/CBZ paging:** Caches ZIP central-directory byte offsets once per archive and serves concurrent `os.pread()` reads across worker threads without re-parsing headers.
* **Responsive large-library UI:** List View and Thumbnail Grid View with a bounded LIFO async thumbnail cache (`.thumb_cache/`), debounced hover info pane, collapsible tag facet sidebar, favorites, hidden items, and per-gallery last-read page tracking.
* **Flexible viewer:** Tabbed or standalone window modes; Single Page, Double Page (with solo cover & RTL toggle), and Vertical Scroll layouts; fit-window/width/height/100% zoom; animated GIF/WebP playback and video preview frames.
* **Plugin-based metadata (`./plugins/`):** Source-agnostic, Kavita-aligned library schema. Works out of the box on bare folders/archives with no external database required, or enriches items via drop-in plugins.

### CLI Toolkit (`pandashelf_cli.py`)
* **Kavita `.cbz` Packager (`package`):** Per-file atomic staging (copy → embed `ComicInfo.xml` v2.1 → CRC & XML verification → atomic replace). Fast append+rename for `.zip`, `ZIP_STORED` (level 0) repack for solid `.7z`/`.rar`/folders, and multi-volume `.cbz` series conversion for multi-archive folders. Symlink-safe for SSD-to-HDD setups.
* **Immutable Acquisition Ledger (`ledger`):** Tracks original filenames, byte sizes, hashes, and post-repack fingerprints in `state/ledger.sqlite` so renaming or converting archives never causes duplicate downloads.
* **Portable Manifests (`export-manifest`):** Exports library metadata to compact `files.sqlite`, `files.jsonl`, or `files.jsonl.gz` snapshots.
* **Optional Acquisition Pipeline (`torrents`, `queue`, `download`, `promote`, `cleanup`, `check-alive`, `db-merge`):** WAL-mode SQLite pipeline (`state/pipeline.sqlite`) with config-driven global and per-category tag/language filters and a managed local `aria2c` JSON-RPC runner with live size-verified promotion.

---

## Requirements

* **OS:** Linux (tested on Arch Linux / Wayland + KDE Plasma)
* **Python:** 3.11+ (3.13 recommended)
* **GUI Dependency:** `PyQt6` (or `PySide6`) — system distro package recommended for native Wayland/Qt theme integration
* **CLI Dependency:** None (pure Python standard library)
* **Optional External Tools (on `PATH`):**
  * `7z` / `7zz`, `unrar`, or `bsdtar` — reading/repacking `.7z`, `.cb7`, `.rar`, `.cbr`
  * `ffmpeg` — extracting preview frames for video entries
  * `aria2c` — required only if using `pandashelf_cli.py download` or magnet metadata fetching

---

## Quick Start

1. **Clone and install Python dependencies:**

   Using system packages (recommended on Arch Linux for native Wayland theming):
   ```bash
   sudo pacman -S python-pyqt6 7zip
   ```

   Or with `uv` / `pip`:
   ```bash
   uv pip install -r requirements.txt
   ```

2. **Create your local config:**
   ```bash
   cp pandashelf.example.toml pandashelf.toml
   ```
   Edit `pandashelf.toml` and point `paths.base_dir` / `paths.completed_dir` to your library directory. All optional metadata sources (`files.sqlite`, `files.jsonl`, `eh_database.sqlite`) are automatically skipped if absent.

3. **Launch the GUI:**
   ```bash
   python3 pandashelf.py
   ```
   On first launch, `pandashelf` scans your library directory into `local_library.sqlite` using any available plugins. Use **Rescan** for fast incremental updates, or **Shift+Click Rescan** for a full re-index.

---

## Metadata Plugins (`./plugins/`)

Providers run in the priority order configured under `[providers].enabled` in `pandashelf.toml`:

| Plugin | Backing Source | Notes |
| :--- | :--- | :--- |
| `files_sqlite` | `files.sqlite` | Portable source-agnostic SQLite manifest matched by path, fingerprint, or filename. |
| `files_jsonl` | `files.jsonl` / `.jsonl.gz` / `.json` | Lightweight streaming JSONL manifest for custom scripts or overrides. |
| `comicinfo` | Embedded `ComicInfo.xml` | Kavita / Anansi v2.1 XML inside folders, `.cbz`/`.zip`, `.cbr`/`.rar`, or `.cb7`/`.7z`. |
| `sidecar` | `info.json`, `<file>.json`, `galleryinfo.txt` | Supports `gallery-dl` JSON sidecars and H@H `galleryinfo.txt`. |
| `eh_sqlite` | `eh_database.sqlite` *(optional)* | Optional E-Hentai reference catalog matcher. |

Set `stop_on_first_match = false` under `[providers]` to merge metadata across multiple providers instead of stopping at the first hit.

---

## CLI Usage (`pandashelf_cli.py`)

Run `python3 pandashelf_cli.py --help` or `--help-all` for full options, or generate shell completions with `--completion zsh` / `--completion bash`.

| Command | Description |
| :--- | :--- |
| `status` | Read-only dashboard of disk counts, `local_library.sqlite`, `ledger.sqlite`, `pipeline.sqlite`, and optional metadata DBs. |
| `ledger {seed,verify,stats}` | Seed `state/ledger.sqlite` from existing files (read-only on library), verify paths on disk, or print stats. |
| `package` | Per-file atomic conversion to Kavita-compatible `.cbz` with embedded `ComicInfo.xml` (supports `--dry-run`, `--only-types`, `--limit`). |
| `export-manifest` | Export `local_library.sqlite` to `files.sqlite`, `files.jsonl`, or `files.jsonl.gz`. |
| `pregen-thumbs` | Headless multi-process cover thumbnail generator for `.thumb_cache/`. |
| `torrents {index,dedup,fetch}` | Index `.torrent` pools into `pipeline.sqlite`, deduplicate identical hashes, or fetch missing `.torrent` files. |
| `queue` | Build a ledger-aware download queue in `pipeline.sqlite` using `[filters]` (supports global + per-category overrides and inline collision isolation). |
| `download` | Run a managed local `aria2c` JSON-RPC instance with clean `Ctrl+C` shutdown and live verification/promotion to `Completed/`. |
| `promote` | Manually verify finished downloads in `Downloads/`, move verified items to `Completed/` (mismatches to `Downloads_Mismatch/`), and record them in `ledger.sqlite`. |
| `cleanup` | Dry-run-by-default cleaner for stale `.aria2` partial files synced with `pipeline.sqlite`. |
| `check-alive` | Resumably check no-torrent galleries via batch API and record newly found torrents. |
| `db-merge` | Merge external SQLite databases or MySQL `.sql` dumps into `eh_database.sqlite` (supports `--strip-personal`). |

### Typical Packaging Flow
```bash
# 1. Seed the acquisition ledger before modifying any archive
python3 pandashelf_cli.py ledger seed

# 2. Preview what will be converted/embedded
python3 pandashelf_cli.py package --dry-run --limit 25

# 3. Package archives (safe to interrupt with Ctrl+C and resume later)
python3 pandashelf_cli.py package
```

---

## Configuration & Filter Engine

All settings live in `pandashelf.toml` (see `pandashelf.example.toml` for every option).

The `[filters]` section used by `queue`, `torrents fetch`, and `check-alive` supports global rules plus per-category overrides (`[filters.categories."<Category>"]`):

* `include_categories`: Whitelist of allowed categories (empty = all).
* `required_any_tags` / `required_all_tags`: OR-match / AND-match tag requirements.
* `exclude_any_tags` / `exclude_all_tags`: Exclude if any tag matches, or only when all tags in a combo group match (supports `["a", "b"]` or `[["a", "b"], ["c", "d"]]`).
* `require_any_language`: Language whitelist (bare `"english"` or `"language:english"`).
* `exclude_gids`: Explicit gallery ID exclusions.

Bare tag names (e.g., `"ai generated"`) match across any namespace; prefixed tags (e.g., `"other:ai generated"`) match exact `namespace:value`. Any key omitted inside a category block inherits from `[filters]`; any explicitly set key overrides it for that category.

---

## Search Syntax & Default Shortcuts

* **Search bar:** Space-separated terms (AND logic), `"quoted phrases"`, `-negation`, `namespace:tag` (e.g. `artist:foo -male:bar`), `source:<name>`, or numeric IDs.
* **Tag pills & facets:** Left-click to include (`+`), right-click to exclude (`-`).
* **Viewer defaults** *(all customizable in Settings or `pandashelf.toml`)*:
  * `Left` / `Down` — Previous page
  * `Right` / `Up` — Next page
  * `=` / `-` / `0` — Zoom in / out / reset
  * `F11` — Fullscreen
  * `F` / `H` — Toggle favorite / hidden
  * `Ctrl+W` — Close viewer tab/window

---

## Project Layout

```text
pandashelf/
├── pandashelf.py            # Read-only Qt 6 desktop GUI
├── pandashelf_cli.py        # Pure-stdlib CLI entry point
├── pandashelf.example.toml  # Shareable configuration template
├── modules/                 # Shared core, archive reader, DB helpers, Qt UI
├── plugins/                 # Drop-in metadata providers
└── tools/                   # CLI subcommands (never imported by GUI)
```

---

## License

This project is licensed under the GNU General Public License v3.0. See the LICENSE file for details.
