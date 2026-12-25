"""Filesystem discovery, media-type helpers, and invalid-payload quarantine for library scans."""

import contextlib
import errno
import os
import posixpath
import shutil
import sqlite3
from typing import Any

from core.config import (
    ARCHIVE_EXTS,
    BOOK_EXTS,
    EPUB_EXTS,
    IMAGE_EXTS,
    PDF_EXTS,
    VIDEO_EXTS,
    ZIP_EXTS,
    AppPaths,
    LibraryConfig,
    make_library_rel_path,
)
from core.providers import MetadataRecord
from core.utils import COLLISION_GID_RE

_ALL_ARCHIVE_EXTS = ZIP_EXTS | ARCHIVE_EXTS
_MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS


def _move_payload_cross_fs(src: str, dst: str) -> None:
    dst_parent = os.path.realpath(os.path.dirname(os.path.abspath(dst)))
    os.makedirs(dst_parent, exist_ok=True)
    real_dst = os.path.join(dst_parent, os.path.basename(dst))
    real_src = os.path.realpath(src)

    try:
        os.rename(real_src, real_dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    tmp_dst = f"{real_dst}.moving.{os.getpid()}"
    try:
        if os.path.isdir(real_src):
            shutil.copytree(real_src, tmp_dst)
            os.rename(tmp_dst, real_dst)
            shutil.rmtree(real_src)
        else:
            shutil.copy2(real_src, tmp_dst)
            os.replace(tmp_dst, real_dst)
            os.remove(real_src)
    except Exception:
        if os.path.isdir(tmp_dst):
            shutil.rmtree(tmp_dst, ignore_errors=True)
        elif os.path.exists(tmp_dst):
            with contextlib.suppress(OSError):
                os.remove(tmp_dst)
        raise


def _unique_dest_path(dest_dir: str, name: str, is_dir: bool) -> str:
    cand = os.path.join(dest_dir, name)
    if not os.path.lexists(cand):
        return cand
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    idx = 2
    while True:
        cand = os.path.join(dest_dir, f"{stem} ({idx}){ext}")
        if not os.path.lexists(cand):
            return cand
        idx += 1


def quarantine_invalid_payload(
    paths: AppPaths,
    abs_path: str,
    rel_path: str,
    reason: str,
    *,
    target_subdir: str = "",
    ledger_conn: sqlite3.Connection | None = None,
    local_conn: sqlite3.Connection | None = None,
) -> str:
    """
    Moves an invalid/unviewable file or folder into paths.invalid_dir,
    updates ledger.sqlite final_path so queue will not re-download it,
    and prunes any existing row from local_library.sqlite.
    """
    norm_rel = rel_path.replace("\\", "/")
    subdir = target_subdir.strip("/")
    if not subdir and "/_collisions/" in f"/{norm_rel}":
        parts = norm_rel.split("/")
        with contextlib.suppress(ValueError):
            c_idx = parts.index("_collisions")
            if c_idx + 1 < len(parts) - 1:
                subdir = f"_collisions/{parts[c_idx + 1]}"

    dest_dir = os.path.join(paths.invalid_dir, subdir) if subdir else paths.invalid_dir
    os.makedirs(dest_dir, exist_ok=True)
    is_dir = os.path.isdir(abs_path)
    dst_path = _unique_dest_path(dest_dir, os.path.basename(abs_path), is_dir)

    was_symlink = os.path.islink(abs_path)
    src_parent = os.path.dirname(abs_path)
    _move_payload_cross_fs(abs_path, dst_path)
    if was_symlink and os.path.lexists(abs_path):
        with contextlib.suppress(OSError):
            os.remove(abs_path)

    if subdir and os.path.isdir(src_parent):
        with contextlib.suppress(OSError):
            if not os.listdir(src_parent):
                os.rmdir(src_parent)

    inv_rel = os.path.relpath(dst_path, paths.base_dir).replace("\\", "/")

    # Keep ledger record intact (updating final_path) so broken torrents aren't re-queued
    own_ledger = ledger_conn is None and os.path.isfile(paths.ledger_db)
    lconn = ledger_conn
    if own_ledger:
        with contextlib.suppress(sqlite3.Error):
            lconn = sqlite3.connect(paths.ledger_db, timeout=30.0)
            lconn.execute("PRAGMA busy_timeout = 5000;")
    if lconn is not None:
        with contextlib.suppress(sqlite3.Error):
            lconn.execute(
                "UPDATE acquired SET final_path = ? WHERE final_path = ?;",
                (inv_rel, norm_rel),
            )
            lconn.commit()
        if own_ledger:
            lconn.close()

    if local_conn is not None:
        with contextlib.suppress(sqlite3.Error):
            cur = local_conn.cursor()
            cur.row_factory = sqlite3.Row
            row = cur.execute("SELECT id FROM items WHERE rel_path = ?;", (norm_rel,)).fetchone()
            if row:
                iid = int(row["id"])
                cur.execute("DELETE FROM item_tags WHERE item_id = ?;", (iid,))
                cur.execute("DELETE FROM reading_progress WHERE item_id = ?;", (iid,))
                cur.execute("DELETE FROM user_favorites WHERE item_id = ?;", (iid,))
                cur.execute(
                    "DELETE FROM metadata_locks WHERE entity_type = 'item' AND entity_id = ?;",
                    (iid,),
                )
                cur.execute("DELETE FROM items WHERE id = ?;", (iid,))
                local_conn.commit()

    return dst_path


def detect_media_type(abs_path: str, is_dir: bool) -> str:
    if is_dir:
        return "comic"
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in EPUB_EXTS:
        return "epub"
    if ext in PDF_EXTS:
        return "pdf"
    return "comic"


def parse_sort_order(rec: MetadataRecord) -> float:
    if rec.sort_order:
        return float(rec.sort_order)
    for raw in (rec.volume, rec.number):
        s = str(raw or "").strip()
        if s:
            with contextlib.suppress(ValueError):
                return float(s)
    return 0.0


def rel_dir_stem(rel_path: str, is_dir: bool) -> tuple[str, str]:
    norm = rel_path.replace("\\", "/").strip("/")
    parent = posixpath.dirname(norm)
    base = posixpath.basename(norm)
    stem = base if is_dir else os.path.splitext(base)[0]
    return parent, stem


def _discover_gallery_entries(
    lib: LibraryConfig, paths: AppPaths
) -> list[tuple[str, str, str, bool, int, int | None]]:
    entries: list[tuple[str, str, str, bool, int, int | None]] = []
    with os.scandir(lib.root_dir) as top_iter:
        for entry in top_iter:
            if entry.name.startswith(".") or entry.name.endswith((".aria2", ".tmp")):
                continue
            if entry.name == "_collisions" and entry.is_dir():
                with os.scandir(entry.path) as coll_iter:
                    for sub in coll_iter:
                        if not sub.is_dir():
                            continue
                        m = COLLISION_GID_RE.match(sub.name)
                        egid = int(m.group(1)) if m else None
                        with os.scandir(sub.path) as pay_iter:
                            for payload in pay_iter:
                                if payload.name.startswith(".") or payload.name.endswith(
                                    (".aria2", ".tmp")
                                ):
                                    continue
                                try:
                                    st = payload.stat()
                                    is_d = payload.is_dir()
                                except OSError:
                                    continue
                                rel = make_library_rel_path(payload.path, paths, lib)
                                entries.append(
                                    (rel, payload.path, payload.name, is_d, st.st_mtime_ns, egid)
                                )
                continue
            try:
                st = entry.stat()
                is_d = entry.is_dir()
            except OSError:
                continue
            rel = make_library_rel_path(entry.path, paths, lib)
            entries.append((rel, entry.path, entry.name, is_d, st.st_mtime_ns, None))
    return entries


def _discover_book_entries(
    lib: LibraryConfig, paths: AppPaths
) -> list[tuple[str, str, str, bool, int, int | None]]:
    entries: list[tuple[str, str, str, bool, int, int | None]] = []
    visited: set[tuple[int, int]] = set()
    for root, dirs, files in os.walk(lib.root_dir, followlinks=True):
        try:
            rst = os.stat(root)
            dir_id = (rst.st_dev, rst.st_ino)
            if dir_id in visited:
                dirs[:] = []
                continue
            visited.add(dir_id)
        except OSError:
            dirs[:] = []
            continue

        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith(".") or fn.endswith((".aria2", ".tmp")):
                continue
            if os.path.splitext(fn)[1].lower() not in BOOK_EXTS:
                continue
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = make_library_rel_path(full, paths, lib)
            entries.append((rel, full, fn, False, st.st_mtime_ns, None))
    return entries


def _subtree_has_books_or_archives(root_dir: str, subdirs: list[str]) -> bool:
    for sub in subdirs:
        for _, dnames, fnames in os.walk(os.path.join(root_dir, sub)):
            dnames[:] = [d for d in dnames if not d.startswith(".")]
            for fn in fnames:
                if fn.startswith(".") or fn.endswith((".aria2", ".tmp")):
                    continue
                if os.path.splitext(fn)[1].lower() in (BOOK_EXTS | _ALL_ARCHIVE_EXTS):
                    return True
    return False


def _discover_mixed_entries(
    lib: LibraryConfig, paths: AppPaths
) -> list[tuple[str, str, str, bool, int, int | None]]:
    entries: list[tuple[str, str, str, bool, int, int | None]] = []
    visited: set[tuple[int, int]] = set()
    root_abs = os.path.abspath(lib.root_dir)

    for root, dirs, files in os.walk(lib.root_dir, followlinks=True):
        try:
            rst = os.stat(root)
            dir_id = (rst.st_dev, rst.st_ino)
            if dir_id in visited:
                dirs[:] = []
                continue
            visited.add(dir_id)
        except OSError:
            dirs[:] = []
            continue

        dirs[:] = sorted(d for d in dirs if not d.startswith("."))

        # Handle top-level _collisions/ if present
        if os.path.abspath(root) == root_abs and "_collisions" in dirs:
            dirs.remove("_collisions")
            coll_root = os.path.join(root, "_collisions")
            with contextlib.suppress(OSError), os.scandir(coll_root) as coll_iter:
                for sub in coll_iter:
                    if not sub.is_dir():
                        continue
                    m = COLLISION_GID_RE.match(sub.name)
                    egid = int(m.group(1)) if m else None
                    with os.scandir(sub.path) as pay_iter:
                        for payload in pay_iter:
                            if payload.name.startswith(".") or payload.name.endswith(
                                (".aria2", ".tmp")
                            ):
                                continue
                            try:
                                st = payload.stat()
                                is_d = payload.is_dir()
                            except OSError:
                                continue
                            rel = make_library_rel_path(payload.path, paths, lib)
                            entries.append(
                                (rel, payload.path, payload.name, is_d, st.st_mtime_ns, egid)
                            )

        clean_files = [
            fn
            for fn in sorted(files)
            if not fn.startswith(".") and not fn.endswith((".aria2", ".tmp"))
        ]
        direct_items = [
            fn
            for fn in clean_files
            if os.path.splitext(fn)[1].lower() in (BOOK_EXTS | _ALL_ARCHIVE_EXTS)
        ]
        direct_media = [fn for fn in clean_files if os.path.splitext(fn)[1].lower() in _MEDIA_EXTS]

        # Treat a folder of loose images as one gallery only if no subfolder holds books/archives
        if (
            os.path.abspath(root) != root_abs
            and direct_media
            and not direct_items
            and (not dirs or not _subtree_has_books_or_archives(root, dirs))
        ):
            rel = make_library_rel_path(root, paths, lib)
            entries.append((rel, root, os.path.basename(root), True, rst.st_mtime_ns, None))
            dirs[:] = []
            continue

        for fn in direct_items:
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = make_library_rel_path(full, paths, lib)
            entries.append((rel, full, fn, False, st.st_mtime_ns, None))

    return entries


def discover_library_entries(
    lib: LibraryConfig, paths: AppPaths
) -> list[tuple[str, str, str, bool, int, int | None]]:
    if lib.lib_type == "book":
        return _discover_book_entries(lib, paths)
    if lib.lib_type == "mixed":
        return _discover_mixed_entries(lib, paths)
    return _discover_gallery_entries(lib, paths)


def build_provider_config(
    config: dict[str, Any],
    lib: LibraryConfig,
    *,
    has_epub: bool,
    has_pdf: bool,
) -> dict[str, Any]:
    pcfg = dict(config.get("providers", {}))
    if lib.providers:
        pcfg["enabled"] = list(lib.providers)
        return {**config, "providers": pcfg}

    enabled = list(pcfg.get("enabled") or [])
    if not has_epub:
        enabled = [p for p in enabled if p != "epub"]
    if not has_pdf:
        enabled = [p for p in enabled if p != "pdf"]
    if not has_epub and not has_pdf:
        enabled = [p for p in enabled if p != "ranobedb_sqlite"]

    if lib.lib_type == "gallery":
        book_provs = [p for p in ("epub", "pdf") if p in enabled]
        other_provs = [p for p in enabled if p not in ("epub", "pdf")]
        enabled = other_provs + book_provs
    else:
        for name, present in (("pdf", has_pdf), ("epub", has_epub)):
            if present:
                enabled = [name, *(p for p in enabled if p != name)]

    pcfg["enabled"] = enabled
    return {**config, "providers": pcfg}
