"""Application constants, TOML/JSON configuration loading/saving, paths, and keybind matching."""

import contextlib
import json
import os
import re
import threading
import tomllib
from dataclasses import dataclass
from typing import Any

TAG_COLS = (
    "artist",
    "group",
    "parody",
    "character",
    "female",
    "male",
    "language",
    "mixed",
    "other",
    "cosplayer",
    "rest",
)

NS_ORDER = [
    "author",
    "artist",
    "character",
    "parody",
    "group",
    "publisher",
    "female",
    "male",
    "language",
    "genre",
    "series",
    "format",
    "mixed",
    "translator",
    "other",
    "cosplayer",
    "rest",
]

NS_COLORS = {
    "author": "rgba(235, 160, 50, 0.22)",
    "artist": "rgba(235, 160, 50, 0.22)",
    "character": "rgba(80, 190, 120, 0.22)",
    "parody": "rgba(165, 110, 235, 0.22)",
    "group": "rgba(230, 120, 90, 0.22)",
    "publisher": "rgba(210, 135, 95, 0.22)",
    "female": "rgba(230, 95, 150, 0.20)",
    "male": "rgba(80, 150, 235, 0.20)",
    "language": "rgba(90, 195, 200, 0.20)",
    "genre": "rgba(120, 175, 220, 0.20)",
    "series": "rgba(180, 130, 225, 0.20)",
    "format": "rgba(220, 145, 70, 0.24)",
    "mixed": "rgba(195, 175, 80, 0.20)",
    "other": "rgba(140, 140, 150, 0.20)",
}

IMAGE_EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".bmp",
    ".webp",
    ".avif",
    ".tif",
    ".tiff",
    ".jfif",
    ".gif",
    ".psd",
}
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".wmv", ".flv"}
ZIP_EXTS = {".zip", ".cbz"}
ARCHIVE_EXTS = {".rar", ".cbr", ".7z", ".cb7"}
EPUB_EXTS = {".epub"}
PDF_EXTS = {".pdf"}
BOOK_EXTS = EPUB_EXTS | PDF_EXTS

DEFAULT_CONFIG: dict[str, Any] = {
    "paths": {
        "base_dir": "./data",
        "completed_dir": "Completed",
        "invalid_dir": "Completed_Invalid",
        "downloads_dir": "Downloads",
        "mismatch_dir": "Downloads_Mismatch",
        "local_db": "local_library.sqlite",
        "thumb_cache_dir": ".thumb_cache",
        "state_dir": "state",
        "logs_dir": "logs",
        "scratch_dir": "",
        "plugins_dir": "plugins",
        "files_db": "files.sqlite",
        "files_jsonl": "files.jsonl",
        "eh_db": "eh_database.sqlite",
        "discover_db": "eh_discover.sqlite",
        "ranobedb_db": "ranobedb.sqlite",
        "torrent_dirs": ["torrent_files_dl"],
        "torrent_cache": "",
        "downloads_audit_csv": "",
    },
    "providers": {
        "enabled": [
            "files_sqlite",
            "files_jsonl",
            "epub",
            "pdf",
            "ranobedb_sqlite",
            "comicinfo",
            "sidecar",
            "eh_sqlite",
        ],
        "stop_on_first_match": True,
        "compute_fingerprints": True,
    },
    "filters": {
        "include_categories": [],
        "required_any_tags": [],
        "required_all_tags": [],
        "exclude_any_tags": [],
        "exclude_all_tags": [],
        "exclude_gids": [],
        "require_any_language": [],
        "allow_expunged": False,
        "allow_removed": False,
        "categories": {},
    },
    "discover": {
        "site": "e-hentai",
        "queries": [],
        "use_filter_categories": True,
        "f_cats": 0,
        "only_with_torrents": False,
        "max_pages": 25,
        "page_delay": 5.0,
        "api_delay": 2.0,
        "stop_after_known": 25,
        "until_gid": 0,
        "cookie": "",
        "ipb_member_id": "",
        "ipb_pass_hash": "",
        "igneous": "",
        "sk": "",
    },
    "queue": {
        "skip_exact_size_dupes": True,
        "prefer_full_resolution": True,
    },
    "download": {
        "max_concurrent": 25,
        "bt_stop_timeout": 60,
        "bt_tracker_timeout": 15,
        "bt_max_peers": 40,
        "bt_max_open_files": 256,
        "max_upload_limit": "500K",
        "disk_cache": "512M",
        "file_allocation": "falloc",
        "dht_entry_point": "dht.transmissionbt.com:6881",
        "listen_port": "7000-7199",
        "rpc_port": 6811,
        "gid_tracker_template": "http://ehtracker.org/{gid}/announce",
        "extra_trackers": [
            "udp://tracker.opentrackr.org:1337/announce",
            "udp://open.stealth.si:80/announce",
            "udp://exodus.desync.com:6969/announce",
            "http://nyaa.tracker.wf:7777/announce",
        ],
    },
    "package": {
        "zip_mode": "append",
        "repack_compression": "store",
        "verify_crc": True,
    },
    "validation": {
        # "quarantine" (move to paths.invalid_dir), "ignore" (skip in DB), or "keep"
        "invalid_action": "quarantine",
    },
    "ui": {
        "open_mode": "tab",
        "single_click_open": True,
        "view_mode": "list",
        "thumb_size": 180,
        "show_info_pane": True,
        "show_hover_thumb": True,
        "browse_paging": "infinite",
        "page_size": 48,
        "remember_sort": True,
        "remember_filters": True,
        "remember_search_history": False,
        "last_sort": "Posted (Newest)",
        "last_library": "",
        "last_category": "All Categories",
        "last_include_tags": [],
        "last_exclude_tags": [],
        "search_history": [],
    },
    "viewer": {
        "default_layout": "single",
        "default_fit": "fit_window",
        "default_rtl": False,
        "default_solo_cover": True,
        "remember_last_page": True,
    },
    "server": {
        "host": "127.0.0.1",
        "port": 8080,
        "base_url": "",
        "auth_enabled": True,
        "session_ttl_days": 30,
    },
    "client": {
        "mode": "local",
        "server_url": "http://127.0.0.1:8080",
        "api_key": "",
        "verify_tls": True,
    },
    "libraries": [],
    "keys": {
        "prev_page": "Left",
        "prev_page_alt": "Down",
        "next_page": "Right",
        "next_page_alt": "Up",
        "fullscreen": "F11",
        "zoom_in": "=",
        "zoom_out": "-",
        "zoom_reset": "0",
        "toggle_fav": "F",
        "toggle_hide": "H",
        "close_viewer": "Ctrl+W",
        "quit_app": "Ctrl+Q",
    },
}

CONFIG_FILENAMES = ("pandashelf.toml", "pandashelf.json", "ehviewer.toml", "ehviewer.json")
_KNOWN_SECTIONS = (
    "paths",
    "providers",
    "filters",
    "discover",
    "queue",
    "download",
    "package",
    "validation",
    "server",
    "client",
    "ui",
    "viewer",
    "keys",
)
_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


EXTERNAL_METADATA_PROVIDERS = ("ranobedb", "anilist", "mangadex", "openlibrary", "google_books")


@dataclass(frozen=True)
class LibraryConfig:
    slug: str
    name: str
    root_dir: str
    lib_type: str = "gallery"  # "gallery" | "book" | "mixed"
    series_mode: str = "auto"  # "auto" | "folder" | "top_folder" | "flat" | "metadata_only"
    providers: tuple[str, ...] = ()
    external_providers: tuple[str, ...] = ()  # Disabled by default; opt-in per library
    enabled: bool = True


@dataclass(frozen=True)
class AppPaths:
    base_dir: str
    completed_dir: str
    invalid_dir: str
    downloads_dir: str
    mismatch_dir: str
    local_db: str
    thumb_cache_dir: str
    state_dir: str
    logs_dir: str
    scratch_dir: str
    plugins_dir: str
    files_db: str
    files_jsonl: str
    eh_db: str
    discover_db: str
    ranobedb_db: str
    torrent_dirs: tuple[str, ...]
    torrent_cache: str
    downloads_audit_csv: str

    @property
    def ledger_db(self) -> str:
        return os.path.join(self.state_dir, "ledger.sqlite")

    @property
    def pipeline_db(self) -> str:
        return os.path.join(self.state_dir, "pipeline.sqlite")

    @property
    def master_db(self) -> str:
        """Backward-compatible alias for eh_db."""
        return self.eh_db


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_config_path(explicit_path: str | None = None) -> str:
    if explicit_path:
        return os.path.abspath(os.path.expanduser(explicit_path))

    search_dirs: list[str] = [os.getcwd()]
    root = _project_root()
    if os.path.abspath(root) != os.path.abspath(search_dirs[0]):
        search_dirs.append(root)

    for d in search_dirs:
        for fname in CONFIG_FILENAMES:
            cand = os.path.join(d, fname)
            if os.path.isfile(cand):
                return os.path.abspath(cand)

    return os.path.join(root, "pandashelf.toml")


def _merge_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = json.loads(json.dumps(DEFAULT_CONFIG))

    for section in _KNOWN_SECTIONS:
        sub = raw.get(section)
        if not isinstance(sub, dict):
            continue
        for k, v in sub.items():
            if section == "paths" and k == "master_db":
                # Migrate legacy master_db key if eh_db wasn't explicitly set
                if "eh_db" not in sub and v:
                    cfg["paths"]["eh_db"] = v
                continue
            if section == "filters" and k == "exclude_tags":
                if "exclude_any_tags" not in sub:
                    cfg["filters"]["exclude_any_tags"] = v
                continue
            if section == "filters" and k == "categories" and isinstance(v, dict):
                cfg["filters"]["categories"] = {
                    str(cat): dict(rules) for cat, rules in v.items() if isinstance(rules, dict)
                }
                continue
            if k in cfg[section]:
                cfg[section][k] = v

    raw_libs = raw.get("libraries")
    if isinstance(raw_libs, list):
        cfg["libraries"] = [json.loads(json.dumps(x)) for x in raw_libs if isinstance(x, dict)]

    # Preserve extra custom CLI sections (e.g. [defaults], [ledger], [status])
    for k, v in raw.items():
        if k not in cfg and isinstance(v, dict):
            cfg[k] = json.loads(json.dumps(v))

    # Tolerate flat top-level keys (e.g. hand-written flat JSON)
    for section in ("paths", "providers", "ui", "viewer"):
        for k in cfg[section]:
            if k in raw and not isinstance(raw[k], dict):
                cfg[section][k] = raw[k]

    return cfg


def load_config(config_path: str) -> dict[str, Any]:
    if not os.path.isfile(config_path):
        return json.loads(json.dumps(DEFAULT_CONFIG))

    try:
        if config_path.lower().endswith(".json"):
            with open(config_path, encoding="utf-8") as f:
                raw = json.load(f)
        else:
            with open(config_path, "rb") as f:
                raw = tomllib.load(f)
        if isinstance(raw, dict):
            return _merge_config(raw)
    except Exception as exc:
        print(f"[WARN] Failed to load config '{config_path}' ({exc}); using defaults.")

    return json.loads(json.dumps(DEFAULT_CONFIG))


def _format_toml_key(key: str) -> str:
    if _TOML_BARE_KEY_RE.match(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, tuple)):
        inner = ", ".join(_format_toml_value(v) for v in val if v is not None)
        return f"[{inner}]"
    return json.dumps(str(val), ensure_ascii=False)


def _emit_toml_table(header_parts: list[str], data: dict[str, Any], lines: list[str]) -> None:
    scalars = [(k, v) for k, v in data.items() if v is not None and not isinstance(v, dict)]
    subtables = [(k, v) for k, v in data.items() if isinstance(v, dict)]

    if scalars or not subtables:
        header = ".".join(_format_toml_key(p) for p in header_parts)
        lines.append(f"[{header}]")
        for k, v in scalars:
            lines.append(f"{_format_toml_key(k)} = {_format_toml_value(v)}")
        lines.append("")

    for k, sub in subtables:
        if sub:
            _emit_toml_table([*header_parts, k], sub, lines)


def _emit_toml_array_of_tables(name: str, items: list[dict[str, Any]], lines: list[str]) -> None:
    header = _format_toml_key(name)
    for entry in items:
        if not isinstance(entry, dict):
            continue
        lines.append(f"[[{header}]]")
        for k, v in entry.items():
            if v is not None and not isinstance(v, dict):
                lines.append(f"{_format_toml_key(k)} = {_format_toml_value(v)}")
        lines.append("")


def _dump_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = []
    ordered = list(_KNOWN_SECTIONS) + [k for k in cfg if k not in _KNOWN_SECTIONS]
    for section in ordered:
        sub = cfg.get(section)
        if isinstance(sub, dict):
            _emit_toml_table([section], sub, lines)
        elif isinstance(sub, list) and sub and all(isinstance(x, dict) for x in sub):
            _emit_toml_array_of_tables(section, sub, lines)
    return "\n".join(lines)


def save_config(config_path: str, cfg: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(config_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    tmp_path = f"{config_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    if config_path.lower().endswith(".json"):
        payload = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    else:
        payload = _dump_toml(cfg)

    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_path, config_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
        raise


def resolve_paths(cfg: dict[str, Any], base_override: str | None = None) -> AppPaths:
    p = cfg.get("paths", DEFAULT_CONFIG["paths"])
    raw_base = base_override if base_override is not None else p.get("base_dir", "./data")
    base_dir = os.path.abspath(os.path.expanduser(str(raw_base or ".")))
    repo_root = _project_root()

    def res(val: str, optional: bool = False, anchor: str = base_dir) -> str:
        s = str(val or "").strip()
        if not s:
            return "" if optional else anchor
        expanded = os.path.expanduser(s)
        if os.path.isabs(expanded):
            return os.path.abspath(expanded)
        return os.path.abspath(os.path.join(anchor, expanded))

    raw_tor_dirs = p.get("torrent_dirs", [])
    if isinstance(raw_tor_dirs, str):
        raw_tor_dirs = [raw_tor_dirs]
    tor_dirs = tuple(res(d, optional=True) for d in raw_tor_dirs if str(d).strip())

    eh_db_raw = p.get("eh_db")
    if eh_db_raw is None:
        eh_db_raw = p.get("master_db", "")

    return AppPaths(
        base_dir=base_dir,
        completed_dir=res(p.get("completed_dir", "Completed")),
        invalid_dir=res(p.get("invalid_dir", "Completed_Invalid")),
        downloads_dir=res(p.get("downloads_dir", "Downloads")),
        mismatch_dir=res(p.get("mismatch_dir", "Downloads_Mismatch")),
        local_db=res(p.get("local_db", "local_library.sqlite")),
        thumb_cache_dir=res(p.get("thumb_cache_dir", ".thumb_cache")),
        state_dir=res(p.get("state_dir", "state")),
        logs_dir=res(p.get("logs_dir", "logs")),
        scratch_dir=res(p.get("scratch_dir", ""), optional=True),
        plugins_dir=res(p.get("plugins_dir", "plugins"), anchor=repo_root),
        files_db=res(p.get("files_db", "files.sqlite"), optional=True),
        files_jsonl=res(p.get("files_jsonl", "files.jsonl"), optional=True),
        eh_db=res(eh_db_raw, optional=True),
        discover_db=res(p.get("discover_db", "eh_discover.sqlite"), optional=True),
        ranobedb_db=res(p.get("ranobedb_db", "ranobedb.sqlite"), optional=True),
        torrent_dirs=tor_dirs,
        torrent_cache=res(p.get("torrent_cache", ""), optional=True),
        downloads_audit_csv=res(p.get("downloads_audit_csv", ""), optional=True),
    )


_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _slugify_library(raw: str, fallback: str) -> str:
    slug = _SLUG_CLEAN_RE.sub("_", raw.strip().lower()).strip("_")
    return slug or fallback


def resolve_libraries(cfg: dict[str, Any], paths: AppPaths) -> tuple[LibraryConfig, ...]:
    """Resolves [[libraries]] entries, falling back to a single default gallery library."""
    raw_libs = cfg.get("libraries")
    if not isinstance(raw_libs, list) or not raw_libs:
        return (
            LibraryConfig(
                slug="completed",
                name="Library",
                root_dir=paths.completed_dir,
                lib_type="gallery",
                series_mode="auto",
                providers=(),
                enabled=True,
            ),
        )

    out: list[LibraryConfig] = []
    seen_slugs: set[str] = set()
    valid_types = {"gallery", "book", "mixed"}
    valid_series = {"auto", "folder", "top_folder", "flat", "metadata_only"}

    for idx, entry in enumerate(raw_libs, 1):
        if not isinstance(entry, dict):
            continue
        raw_path = str(entry.get("path") or "").strip()
        if not raw_path:
            continue
        expanded = os.path.expanduser(raw_path)
        root_dir = (
            os.path.abspath(expanded)
            if os.path.isabs(expanded)
            else os.path.abspath(os.path.join(paths.base_dir, expanded))
        )
        name = str(entry.get("name") or os.path.basename(root_dir) or f"Library {idx}").strip()
        base_slug = _slugify_library(str(entry.get("slug") or name), f"lib_{idx}")
        slug = base_slug
        suffix = 2
        while slug in seen_slugs:
            slug = f"{base_slug}_{suffix}"
            suffix += 1
        seen_slugs.add(slug)

        lib_type = str(entry.get("type") or "gallery").strip().lower()
        if lib_type not in valid_types:
            lib_type = "gallery"
        series_mode = str(entry.get("series_mode") or "auto").strip().lower()
        if series_mode not in valid_series:
            series_mode = "auto"

        raw_provs = entry.get("providers")
        provs = (
            tuple(str(p).strip() for p in raw_provs if str(p).strip())
            if isinstance(raw_provs, (list, tuple))
            else ()
        )
        raw_ext = entry.get("external_providers")
        ext_provs: tuple[str, ...] = ()
        if isinstance(raw_ext, (list, tuple)):
            seen_ext: list[str] = []
            for p in raw_ext:
                pname = str(p).strip().lower()
                if pname in EXTERNAL_METADATA_PROVIDERS and pname not in seen_ext:
                    seen_ext.append(pname)
            ext_provs = tuple(seen_ext)

        out.append(
            LibraryConfig(
                slug=slug,
                name=name,
                root_dir=root_dir,
                lib_type=lib_type,
                series_mode=series_mode,
                providers=provs,
                external_providers=ext_provs,
                enabled=bool(entry.get("enabled", True)),
            )
        )

    if not out:
        return (
            LibraryConfig(
                slug="completed",
                name="Library",
                root_dir=paths.completed_dir,
                lib_type="gallery",
                series_mode="auto",
                providers=(),
                enabled=True,
            ),
        )
    return tuple(out)


def make_library_rel_path(
    abs_path: str, paths: AppPaths, library: LibraryConfig | None = None
) -> str:
    """Returns a portable '<prefix>/<subpath>' key independent of base_dir or symlinks."""
    norm_abs = os.path.abspath(abs_path)
    if library is not None and library.slug != "completed":
        prefix = library.slug
        roots = (os.path.abspath(library.root_dir), os.path.realpath(library.root_dir))
    else:
        prefix = "Completed"
        roots = (os.path.abspath(paths.completed_dir), os.path.realpath(paths.completed_dir))

    for root in roots:
        try:
            rel = os.path.relpath(norm_abs, root).replace("\\", "/")
            if rel != ".." and not rel.startswith("../"):
                return f"{prefix}/{rel}" if rel != "." else prefix
        except ValueError:
            continue
    return os.path.relpath(norm_abs, paths.base_dir).replace("\\", "/")


def resolve_library_path(
    paths: AppPaths, rel_path: str, libraries: tuple[LibraryConfig, ...] = ()
) -> str:
    """Resolves a stored library-prefixed (or base_dir-relative) path back to an absolute path."""
    norm = str(rel_path or "").replace("\\", "/")
    for lib in libraries:
        prefix = "Completed" if lib.slug == "completed" else lib.slug
        if norm == prefix:
            return lib.root_dir
        if norm.startswith(f"{prefix}/"):
            return os.path.normpath(os.path.join(lib.root_dir, norm[len(prefix) + 1 :]))
    if norm == "Completed":
        return paths.completed_dir
    if norm.startswith("Completed/"):
        return os.path.normpath(os.path.join(paths.completed_dir, norm[len("Completed/") :]))
    return os.path.normpath(os.path.join(paths.base_dir, norm))


def key_event_matches(event: Any, seq_str: str | None) -> bool:
    if not seq_str:
        return False
    from modules.qt_compat import QtCore, QtGui

    seq = QtGui.QKeySequence(seq_str)
    if seq.isEmpty():
        return False
    key = event.key()
    clean_mods = event.modifiers() & (
        QtCore.Qt.KeyboardModifier.ControlModifier
        | QtCore.Qt.KeyboardModifier.AltModifier
        | QtCore.Qt.KeyboardModifier.ShiftModifier
        | QtCore.Qt.KeyboardModifier.MetaModifier
    )
    with contextlib.suppress(Exception):
        comb = QtCore.QKeyCombination(clean_mods, QtCore.Qt.Key(key))
        if seq[0] == comb:
            return True
        if (
            seq_str == "="
            and key == QtCore.Qt.Key.Key_Plus
            and clean_mods
            in (
                QtCore.Qt.KeyboardModifier.NoModifier,
                QtCore.Qt.KeyboardModifier.ShiftModifier,
            )
        ):
            return True
    return False
