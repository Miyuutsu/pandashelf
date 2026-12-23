# pandashelf

A fast, read-only Linux desktop browser/reader (Qt 6), optional self-hosted web/OPDS/Kindle server (FastAPI), and CLI toolkit for large comic, manga, light novel, and ebook libraries.

Built to stay responsive across multi-terabyte libraries and tens of thousands of archives without mutating source files during browsing or serving.

---

## Architecture & Entry Points

The repository is split into three clean entry points sharing `modules/` and `plugins/`:

* **`pandashelf_ui.py` (Qt 6 Desktop Client):** Browse and read directly from local disk/SQLite (**Local Mode**) or connect over HTTP to a running `pandashelf.py` instance (**Thin Client Mode**). Never modifies source archives.
* **`pandashelf.py` (Optional Web / OPDS / Kindle Server):** FastAPI + WebSocket backend with a responsive Web UI (comic/PDF/reflowable EPUB reader), OPDS 1.2 feeds, a zero-JS Kindle Paperwhite catalog, authentication, and cross-device reading sync.
* **`pandashelf_cli.py` (CLI Toolkit):** Headless library scanner, thumbnail pre-generator, user/token manager, opt-in external metadata enricher, Kavita `.cbz` packager, immutable acquisition ledger, portable manifest exporter, and optional acquisition pipeline.

Desktop-only users never need the `server` extras, and headless server deployments never need PyQt6.

---

## Features

### Multi-Library Support
* Configure one or many `[[libraries]]` blocks (`gallery`, `book`, or `mixed`) with flexible series grouping (`auto`, `folder`, `top_folder`, `flat`, `metadata_only`).
* Supports folders, `.zip`/`.cbz`, `.rar`/`.cbr`, `.7z`/`.cb7`, nested archives, `.epub`, `.pdf`, and single images/videos.

### Desktop Reader (`pandashelf_ui.py`)
* **Local & Thin Client Modes:** Switch between direct local SQLite/disk access and a remote `pandashelf.py` server in **Settings → Connection**.
* **Lock-free ZIP/CBZ paging:** Caches ZIP central-directory byte offsets once per archive and serves concurrent `os.pread()` reads across worker threads.
* **Responsive large-library UI:** List View and Thumbnail Grid View with a bounded LIFO async thumbnail cache (`.thumb_cache/`), debounced hover Info Pane, collapsible tag facet sidebar, favorites, hidden items, Continue Reading filter, and per-item progress tracking.
* **Flexible viewer:** Tabbed or standalone window modes; Single Page, Double Page (solo cover & RTL toggle), and Vertical Scroll layouts; fit-window/width/height/100%/custom zoom; PDF page rendering (with `pypdfium2`), animated GIF/WebP previews, and video preview frames.
* **Metadata editing & field locks:** Edit metadata inline and lock individual fields so future rescans or external matches never overwrite manual edits.

### Optional Web Server (`pandashelf.py`)
* **Web UI (`/`):** Grid & List views, optional right-hand Info Pane, namespace-colored tag pills, faceted tag sidebar, live WebSocket scan progress and reading sync, full-screen comic/PDF/webtoon reader, and sandboxed reflowable EPUB reader with TOC drawer and typography/theme controls.
* **OPDS 1.2 (`/opds` and `/opds/t/{token}`):** Compatible with KOReader, Moon+ Reader, Panels, and other OPDS clients via HTTP Basic Auth or personal tokenized URLs.
* **Kindle Paperwhite Catalog (`/kindle` and `/kindle/t/{token}`):** Zero-JavaScript, high-contrast e-ink HTML catalog with search and direct downloads.
* **Auth & Security:** `scrypt` password hashing, SHA-256 session cookies, rate-limited logins, and admin-scoped mutation endpoints.

### Metadata Plugins (`./plugins/`) & Opt-In External Enrichment
* Built-in local metadata plugins run in configurable priority order (missing optional databases are skipped automatically):

| Plugin | Backing Source | Notes |
| :--- | :--- | :--- |
| `files_sqlite` | `files.sqlite` | Portable source-agnostic SQLite manifest matched by path, fingerprint, or filename. |
| `files_jsonl` | `files.jsonl` / `.jsonl.gz` / `.json` | Lightweight streaming JSONL manifest for custom scripts or overrides. |
| `epub` | `.epub` OPF + folder hierarchy | Reads EPUB 2/3 metadata, series/volume, ISBN, and cover images. |
| `pdf` | `.pdf` metadata + folder hierarchy | Reads PDF metadata and page counts via `pypdfium2`. |
| `comicinfo` | Embedded `ComicInfo.xml` | Kavita / Anansi v2.1 XML inside folders, `.cbz`/`.zip`, `.cbr`/`.rar`, or `.cb7`/`.7z`. |
| `sidecar` | `info.json`, `<file>.json`, `galleryinfo.txt` | Supports `gallery-dl` JSON sidecars and H@H `galleryinfo.txt`. |
| `eh_sqlite` | `eh_database.sqlite` *(optional)* | Optional E-Hentai reference catalog matcher. |

* **Opt-in external lookup (`external_providers`):** Disabled by default on every library. Enable `"anilist"`, `"mangadex"`, `"openlibrary"`, or `"google_books"` per `[[libraries]]` block to use **Match Metadata** in the Web/Qt UI or batch enrichment via `pandashelf_cli.py enrich`.

---

## Requirements

* **OS:** Linux (tested on Arch Linux / Wayland + KDE Plasma)
* **Python:** 3.13+
* **Core Python dependency:** `pillow>=11.0`
* **Optional extras (`pyproject.toml`):**
  * `gui`: `PyQt6>=6.5` (or system `python-pyqt6` / `PySide6`)
  * `server`: `fastapi`, `uvicorn[standard]`, `python-multipart`, `pypdfium2` (also enables local PDF rendering)
* **Optional External Tools (on `PATH`):**
  * `7z` / `7zz`, `unrar`, or `bsdtar` — reading/repacking `.7z`, `.cb7`, `.rar`, `.cbr`
  * `ffmpeg` — extracting preview frames for video entries and fallback image decoding
  * `aria2c` — required only if using `pandashelf_cli.py download` or magnet metadata fetching

---

## Quick Start

1. **Install dependencies with `uv`:**
   ```bash
   # Desktop + Server + CLI (everything):
   uv sync --all-extras

   # Or install only what you need:
   uv sync --extra gui      # Desktop reader + CLI
   uv sync --extra server   # Web/OPDS/Kindle server + PDF support + CLI
   ```

2. **Create your local config:**
   ```bash
   cp pandashelf.example.toml pandashelf.toml
   ```
   Edit `pandashelf.toml` to point `paths.base_dir`, `paths.completed_dir`, and optional `[[libraries]]` blocks at your media directories.

3. **Run the Desktop GUI:**
   ```bash
   uv run python pandashelf_ui.py
   ```

4. **Or run the Web / OPDS / Kindle Server:**
   ```bash
   uv run python pandashelf_cli.py scan
   uv run python pandashelf_cli.py user create admin
   uv run python pandashelf.py --host 127.0.0.1 --port 8080
   ```

---

## Container Deployment (Podman / Docker)

Ready-to-use templates live in `Containerfile`, `compose.yaml`, `deploy/pandashelf.container.toml`, `deploy/nginx.conf`, and `deploy/apache-httpd.conf`:

```bash
# 1. Edit compose.yaml and deploy/pandashelf.container.toml to mount your media paths read-only
# 2. Build and start the container:
podman compose up -d --build

# 3. Scan libraries and create an admin account inside the container:
podman exec -it pandashelf python pandashelf_cli.py --config /config/pandashelf.toml scan
podman exec -it pandashelf python pandashelf_cli.py --config /config/pandashelf.toml user create admin
```

---

## CLI Usage (`pandashelf_cli.py`)

Run `uv run python pandashelf_cli.py --help` or `--help-all` for full options, or generate shell completions with `--completion zsh` / `--completion bash`.

| Command | Description |
| :--- | :--- |
| `status` | Read-only dashboard of disk counts, `local_library.sqlite`, `ledger.sqlite`, `pipeline.sqlite`, and optional metadata DBs. |
| `scan` | Headlessly scan configured libraries into `local_library.sqlite` and build series groups. |
| `user {list,create,passwd,rotate-token,enable,disable}` | Manage server user accounts and OPDS/API tokens. |
| `enrich` | Search and batch-apply metadata from opted-in external providers (`anilist`, `mangadex`, `openlibrary`, `google_books`). |
| `pregen-thumbs` | Headless multi-process cover thumbnail generator for `.thumb_cache/`. |
| `ledger {seed,verify,stats}` | Seed `state/ledger.sqlite` from existing files (read-only on library), verify paths on disk, or print stats. |
| `package` | Per-file atomic conversion to Kavita-compatible `.cbz` with embedded `ComicInfo.xml` (supports `--dry-run`, `--only-types`, `--limit`). |
| `export-manifest` | Export `local_library.sqlite` to portable `files.sqlite`, `files.jsonl`, or `files.jsonl.gz`. |
| `torrents {index,dedup,fetch}` | Index `.torrent` pools into `pipeline.sqlite`, deduplicate identical hashes, or fetch missing `.torrent` files. |
| `queue` | Build a ledger-aware download queue in `pipeline.sqlite` using `[filters]` (global + per-category overrides and inline collision isolation). |
| `download` | Run a managed local `aria2c` JSON-RPC instance with clean `Ctrl+C` shutdown and live verification/promotion to `Completed/`. |
| `promote` | Manually verify finished downloads in `Downloads/`, move verified items to `Completed/` (mismatches to `Downloads_Mismatch/`), and record them in `ledger.sqlite`. |
| `cleanup` | Dry-run-by-default cleaner for stale `.aria2` partial files synced with `pipeline.sqlite`. |
| `check-alive` | Resumably check no-torrent galleries via batch API and record newly found torrents. |
| `db-merge` | Merge external SQLite databases or MySQL `.sql` dumps into `eh_database.sqlite` (supports `--strip-personal`). |

---

## Search Syntax & Default Shortcuts

* **Search bar:** Space-separated terms (AND logic), `"quoted phrases"`, `-negation`, `namespace:tag` (e.g. `artist:foo -male:bar`), `source:<name>`, `isbn:<num>`, or numeric IDs.
* **Tag pills & facets:** Left-click to include (`+`), right-click to exclude (`-`).
* **Viewer defaults** *(shared between Desktop and Web readers, customizable in Settings or `pandashelf.toml`)*:
  * `Left` / `Down` — Previous page
  * `Right` / `Up` — Next page
  * `=` / `-` / `0` — Zoom in / out / reset
  * `F11` / Double-click — Fullscreen
  * `F` / `H` — Toggle favorite / hidden
  * `Ctrl+W` — Close viewer tab/window

---

## Project Layout

```text
pandashelf/
├── pandashelf.py            # Optional FastAPI server (Web UI, OPDS 1.2, Kindle)
├── pandashelf_ui.py         # Qt 6 desktop GUI (Local & Thin Client modes)
├── pandashelf_cli.py        # CLI toolkit entry point
├── pandashelf.example.toml  # Shareable configuration template
├── Containerfile            # Headless server container image
├── compose.yaml             # Podman / Docker Compose template
├── deploy/                  # Container config, Nginx & Apache reverse-proxy examples
├── modules/                 # Shared core, archive/ebook readers, DB, auth, Qt UI
├── plugins/                 # Drop-in metadata providers
├── tools/                   # CLI subcommands
└── web/                     # Zero-build Web UI & reader (HTML/CSS/ES modules)
```

---

## License

This project is licensed under the GNU General Public License v3.0. See the LICENSE file for details.