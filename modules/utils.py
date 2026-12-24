"""Pure utility helpers for natural sorting, formatting, tag parsing, and path sizing."""

import ast
import contextlib
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime

COLLISION_GID_RE = re.compile(r"^gid_(\d+)(?:_[0-9a-fA-F]+)?$")
NAT_SPLIT_RE = re.compile(r"([0-9]+)")


def natural_path_key(path: str) -> list[list[int | str]]:
    parts = path.replace("\\", "/").split("/")
    return [
        [int(c) if (c.isascii() and c.isdigit()) else c.lower() for c in NAT_SPLIT_RE.split(p)]
        for p in parts
    ]


def fmt_bytes(num: int | float | None) -> str:
    val = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} PB"


def fmt_ts(ts: int | None) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")
    except Exception:
        return ""


def parse_tag_col(col_name: str, raw_val: object) -> list[tuple[str, str]]:
    if not raw_val:
        return []
    s = str(raw_val).strip()
    if not s or s == "[]":
        return []

    items: list[str] | None = None
    if s.startswith("[") and s.endswith("]"):
        with contextlib.suppress(Exception):
            parsed = ast.literal_eval(s)
            if isinstance(parsed, (list, tuple)):
                items = [str(x).strip().lower() for x in parsed if str(x).strip()]
    if items is None:
        items = [x.strip().lower() for x in s.split(",") if x.strip()]

    out: list[tuple[str, str]] = []
    for t in items:
        if ":" in t:
            ns, val = t.split(":", 1)
            ns, val = ns.strip(), val.strip()
            if ns and val:
                out.append((ns, val))
        elif t:
            out.append((col_name, t))
    return out


def get_path_size(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, fn))
    return total


def clean_archive_basename(raw_name: str) -> str:
    norm = raw_name.replace("\\", "/")
    if norm.endswith("/"):
        return ""
    return norm.rsplit("/", 1)[-1]


def open_with_system(path: str) -> bool:
    """Opens a file or directory with xdg-open (or platform equivalent)."""
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        return False
    xdg = shutil.which("xdg-open")
    if xdg:
        subprocess.Popen(
            [xdg, abs_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    if sys.platform == "darwin" and shutil.which("open"):
        subprocess.Popen(
            ["open", abs_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    if sys.platform == "win32" and hasattr(os, "startfile"):
        os.startfile(abs_path)  # type: ignore[attr-defined]
        return True
    return False


def reveal_in_folder(path: str) -> bool:
    """Opens the containing directory in the user's default native file manager via xdg-open."""
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        return False
    parent = os.path.dirname(abs_path) or abs_path
    return open_with_system(parent)
