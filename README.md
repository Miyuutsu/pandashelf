# pandashelf

A native Qt 6 desktop tag browser and read-only archive reader for local gallery collections, backed by a SQLite metadata index (`local_library.sqlite`) and a portable cover thumbnail cache (`.thumb_cache/`).

It is strictly **read-only** on source archives and folders: no deleting, resizing, re-encoding, or saving changes back into your library files.

## Features

* **Faceted tag browsing:** Filter by namespace (`artist`, `character`, `parody`, `group`, `female`, `male`, `language`, `mixed`, `other`, `cosplayer`, `rest`), left-click to include (`+`), right-click to exclude (`-`), and recalculate counts against the active result set.
* **In-app search (`Ctrl+F`):** Matches titles, Japanese titles, filenames, GIDs, and tags; supports `"quoted phrases"`, `-exclusions`, and `namespace:term` queries.
* **List & Thumbnail views:** Switch between a sortable table view and a scalable thumbnail grid, with an optional right-hand **Information Pane** that retains the last hovered item and shows hover thumbnails, metadata, and gallery links.
* **Persistent user state:** Favorite (`F`) and Hide (`H`) toggles plus optional last-read page tracking are stored in `local_library.sqlite` across rescans.
* **Tabs or separate windows:** Open galleries in closable tabs (middle-click to close, **Pop Out** to detach) or separate viewer windows.
* **Read-only archive & media reader:**
  * Loose folders (recursive natural sort, including nested archives)
  * `.zip` / `.cbz` (including nested `.zip` / `.cbz` entries)
  * `.rar` / `.cbr` / `.7z` / `.cb7` via external fallback tools (`unrar`, `bsdtar`, `7z` / `7zz`)
  * Single-page, double-page spread (with **RTL** and **Solo Cover** toggles), and lazy-loaded **Vertical Scroll**
  * Locked zoom across page turns, drag-to-pan, `Ctrl+Wheel` zoom, smart edge-turn wheel scrolling, configurable keybinds, and fullscreen (`F11`)
  * Static preview + **Open Externally** fallback for animated GIF/WebP and video files
* **Portable thumbnail pre-generation:** Generate covers in-app (**Pregen Thumbs**, `Shift+Click` for filtered items) or headlessly across multiple processes.

## Requirements

* Python `>= 3.13`
* `PyQt6` or `PySide6` (e.g., `sudo pacman -S python-pyqt6` on Arch Linux)
* Optional CLI tools:
  * `unrar`, `bsdtar`, or `7z` / `7zz` for `.rar` / `.7z` archives
  * `ffmpeg` for video preview frames
  * `xdg-open` (`xdg-utils`) for opening files externally and opening containing folders in your default native file manager

## Project Layout

```text
pandashelf/
├── pyproject.toml                 # Project metadata & Ruff configuration
├── pandashelf.py                # CLI & GUI entry point
├── pandashelf.toml.example      # Shareable config template
├── .gitignore
└── modules/
    ├── __init__.py
    ├── qt_compat.py               # PyQt6 / PySide6 compatibility shim
    ├── config.py                  # TOML/JSON config loading, saving & keybind matching
    ├── utils.py                   # Natural sorting, formatting, tag parsing & sizing helpers
    ├── database.py                # SQLite schema, migrations & gallery token backfill
    ├── archives.py                # Read-only GallerySource reader & CLI archive fallbacks
    ├── thumbnails.py              # .thumb_cache/ manager & background/CLI pre-generation
    ├── indexer.py                 # Background incremental library indexer
    ├── widgets.py                 # FlowLayout, TagPillButton, FacetTree, views, model & delegate
    ├── viewer.py                  # Canvases, ViewerWidget & ViewerWindow
    ├── settings_dialog.py         # Settings dialog (General/Viewer, Paths, Keybindings)
    └── main_window.py             # MainWindow (Library tab, Info Pane & viewer tabs/windows)
```

## Configuration

Copy the template and point `paths.base_dir` (and any custom paths) at your dataset:

```bash
cp pandashelf.toml.example pandashelf.toml
```

Both **TOML** (`pandashelf.toml`) and **JSON** (`pandashelf.json`) are supported. Auto-discovery checks the current working directory first, then the repository root, or you can pass an explicit file with `-c` / `--config`. Changes made in the GUI **Settings** dialog write back to the active config file.

## Usage

```bash
# Launch GUI (auto-discovers pandashelf.toml or pandashelf.json)
python3 pandashelf.py

# Use a specific config file and/or override base_dir for this session
python3 pandashelf.py -c /path/to/pandashelf.toml --base /path/to/dataset

# Headlessly pre-generate missing cover thumbnails
python3 pandashelf.py --pregen-thumbs --workers 8

# Force-regenerate all cover thumbnails
python3 pandashelf.py --pregen-thumbs --force-thumbs --workers 8
```
