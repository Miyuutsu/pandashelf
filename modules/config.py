"""Application constants, TOML/JSON configuration loading/saving, paths, and keybind matching."""

import contextlib
import json
import os
import tomllib
from dataclasses import dataclass
from typing import Any

from modules.qt_compat import QtCore, QtGui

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
    "artist",
    "character",
    "parody",
    "group",
    "female",
    "male",
    "language",
    "genre",
    "series",
    "mixed",
    "translator",
    "other",
    "cosplayer",
    "rest",
]

NS_COLORS = {
    "artist": "rgba(235, 160, 50, 0.22)",
    "character": "rgba(80, 190, 120, 0.22)",
    "parody": "rgba(165, 110, 235, 0.22)",
    "group": "rgba(230, 120, 90, 0.22)",
    "female": "rgba(230, 95, 150, 0.20)",
    "male": "rgba(80, 150, 235, 0.20)",
    "language": "rgba(90, 195, 200, 0.20)",
    "genre": "rgba(120, 175, 220, 0.20)",
    "series": "rgba(180, 130, 225, 0.20)",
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
}
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".wmv", ".flv"}
ZIP_EXTS = {".zip", ".cbz"}
ARCHIVE_EXTS = {".rar", ".cbr", ".7z", ".cb7"}

DEFAULT_CONFIG: dict[str, Any] = {
    "paths": {
        "base_dir": "./data",
        "completed_dir": "Completed",
        "local_db": "local_library.sqlite",
        "thumb_cache_dir": ".thumb_cache",
        "plugins_dir": "plugins",
        "files_db": "files.sqlite",
        "files_jsonl": "files.jsonl",
        "master_db": "",
        "torrent_cache": "",
        "downloads_audit_csv": "",
    },
    "providers": {
        "enabled": ["files_sqlite", "files_jsonl", "comicinfo", "sidecar", "eh_sqlite"],
        "stop_on_first_match": True,
        "compute_fingerprints": True,
    },
    "ui": {
        "open_mode": "tab",
        "single_click_open": True,
        "view_mode": "list",
        "thumb_size": 180,
        "show_info_pane": True,
        "show_hover_thumb": True,
    },
    "viewer": {
        "default_layout": "single",
        "default_fit": "fit_window",
        "default_rtl": False,
        "default_solo_cover": True,
        "remember_last_page": True,
    },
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
    },
}

CONFIG_FILENAMES = ("pandashelf.toml", "pandashelf.json", "ehviewer.toml", "ehviewer.json")


@dataclass(frozen=True)
class AppPaths:
    base_dir: str
    completed_dir: str
    local_db: str
    thumb_cache_dir: str
    plugins_dir: str
    files_db: str
    files_jsonl: str
    master_db: str
    torrent_cache: str
    downloads_audit_csv: str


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
    for section in ("paths", "providers", "ui", "viewer", "keys"):
        sub = raw.get(section)
        if isinstance(sub, dict):
            for k, v in sub.items():
                if k in cfg[section]:
                    cfg[section][k] = v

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


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, tuple)):
        inner = ", ".join(_format_toml_value(v) for v in val)
        return f"[{inner}]"
    return json.dumps(str(val), ensure_ascii=False)


def _dump_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = []
    for section in ("paths", "providers", "ui", "viewer", "keys"):
        sub = cfg.get(section)
        if not isinstance(sub, dict):
            continue
        lines.append(f"[{section}]")
        for k, v in sub.items():
            lines.append(f"{k} = {_format_toml_value(v)}")
        lines.append("")
    return "\n".join(lines)


def save_config(config_path: str, cfg: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(config_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    tmp_path = f"{config_path}.tmp.{os.getpid()}"
    if config_path.lower().endswith(".json"):
        payload = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    else:
        payload = _dump_toml(cfg)

    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(payload)
    os.replace(tmp_path, config_path)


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

    return AppPaths(
        base_dir=base_dir,
        completed_dir=res(p.get("completed_dir", "Completed")),
        local_db=res(p.get("local_db", "local_library.sqlite")),
        thumb_cache_dir=res(p.get("thumb_cache_dir", ".thumb_cache")),
        plugins_dir=res(p.get("plugins_dir", "plugins"), anchor=repo_root),
        files_db=res(p.get("files_db", "files.sqlite"), optional=True),
        files_jsonl=res(p.get("files_jsonl", "files.jsonl"), optional=True),
        master_db=res(p.get("master_db", ""), optional=True),
        torrent_cache=res(p.get("torrent_cache", ""), optional=True),
        downloads_audit_csv=res(p.get("downloads_audit_csv", ""), optional=True),
    )


def key_event_matches(event: QtGui.QKeyEvent, seq_str: str | None) -> bool:
    if not seq_str:
        return False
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
        if seq_str == "=" and key == QtCore.Qt.Key.Key_Plus:
            return True
    return False
