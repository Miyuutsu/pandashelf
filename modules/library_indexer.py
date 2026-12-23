"""Headless multi-library scanner, metadata resolver, and series grouper."""

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from modules.config import (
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
    resolve_libraries,
)
from modules.database import init_local_db, sync_libraries_table
from modules.providers import (
    DiskItem,
    MetadataRecord,
    compute_fingerprint,
    load_providers,
    merge_records,
)
from modules.utils import COLLISION_GID_RE, get_path_size, natural_path_key

_SERIES_SLUG_RE = re.compile(r"[^a-z0-9]+")
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|an?)\s+", re.IGNORECASE)
_ALL_ARCHIVE_EXTS = ZIP_EXTS | ARCHIVE_EXTS
_MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
_LOCKABLE_ITEM_FIELDS = (
    "title",
    "alt_title",
    "series",
    "volume",
    "number",
    "category",
    "summary",
    "language_iso",
    "rtl",
    "age_rating",
    "posted",
    "rating",
    "publisher",
    "isbn",
    "sort_order",
)


@dataclass(frozen=True)
class IndexResult:
    scanned_libraries: int
    indexed_items: int
    enriched_items: int
    removed_items: int
    total_items: int
    total_series: int
    providers_used: tuple[str, ...]
    cancelled: bool = False

    def summary_line(self) -> str:
        if self.cancelled:
            return "Library scan cancelled."
        if self.indexed_items == 0:
            return (
                f"Up to date ({self.total_items:,} items, {self.total_series:,} series, "
                f"{self.removed_items:,} removed)."
            )
        prov_names = ", ".join(self.providers_used) or "none"
        return (
            f"Indexed {self.indexed_items:,} items ({self.enriched_items:,} enriched via "
            f"[{prov_names}], {self.removed_items:,} removed). "
            f"Library total: {self.total_items:,} items, {self.total_series:,} series."
        )


def _slugify_series(title: str) -> str:
    slug = _SERIES_SLUG_RE.sub("-", title.strip().lower()).strip("-")
    return slug or "untitled"


def _make_sort_title(title: str) -> str:
    stripped = _LEADING_ARTICLE_RE.sub("", title.strip())
    return (stripped or title.strip()).lower()


def _detect_media_type(abs_path: str, is_dir: bool) -> str:
    if is_dir:
        return "comic"
    ext = os.path.splitext(abs_path)[1].lower()
    if ext in EPUB_EXTS:
        return "epub"
    if ext in PDF_EXTS:
        return "pdf"
    return "comic"


def _parse_sort_order(rec: MetadataRecord) -> float:
    if rec.sort_order:
        return float(rec.sort_order)
    for raw in (rec.volume, rec.number):
        s = str(raw or "").strip()
        if s:
            with contextlib.suppress(ValueError):
                return float(s)
    return 0.0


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
            ext = os.path.splitext(fn)[1].lower()
            if ext not in BOOK_EXTS:
                continue
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            rel = make_library_rel_path(full, paths, lib)
            entries.append((rel, full, fn, False, st.st_mtime_ns, None))
    return entries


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

        # Treat a folder of loose images (with no nested books/archives) as one gallery item
        if os.path.abspath(root) != root_abs and direct_media and not direct_items:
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


def _discover_library_entries(
    lib: LibraryConfig, paths: AppPaths
) -> list[tuple[str, str, str, bool, int, int | None]]:
    if lib.lib_type == "book":
        return _discover_book_entries(lib, paths)
    if lib.lib_type == "mixed":
        return _discover_mixed_entries(lib, paths)
    return _discover_gallery_entries(lib, paths)


def _build_provider_config(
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


def _sync_library_series(conn: sqlite3.Connection, lib_id: int, lib_type: str) -> None:
    cur = conn.cursor()
    rows = cur.execute(
        """
        SELECT id, name, title, alt_title, series, summary, publisher, sort_order
        FROM items
        WHERE library_id = ?;
        """,
        (lib_id,),
    ).fetchall()

    grouped: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    ungrouped_ids: list[int] = []

    for row in rows:
        iid, name, title, alt_title, series_name, summary, publisher, sort_order = row
        s_title = str(series_name or "").strip()
        if not s_title and lib_type == "book":
            s_title = str(title or name or "").strip()
        if not s_title:
            ungrouped_ids.append(int(iid))
            continue
        grouped[_slugify_series(s_title)].append(
            (
                int(iid),
                name,
                title,
                alt_title,
                s_title,
                summary,
                publisher,
                float(sort_order or 0.0),
            )
        )

    series_locks: dict[int, set[str]] = defaultdict(set)
    for eid, fname in cur.execute(
        "SELECT entity_id, field_name FROM metadata_locks WHERE entity_type = 'series';"
    ):
        series_locks[int(eid)].add(str(fname))

    now = int(time.time())
    active_series_ids: set[int] = set()

    for slug, members in grouped.items():
        members.sort(key=lambda m: (0 if m[7] > 0 else 1, m[7], natural_path_key(str(m[1]))))
        cover_item_id = members[0][0]
        s_title = str(members[0][4])
        sort_title = _make_sort_title(s_title)
        alt_title = next((str(m[3]) for m in members if m[3]), "")
        summary = next((str(m[5]) for m in members if m[5]), "")
        publisher = next((str(m[6]) for m in members if m[6]), "")

        existing = cur.execute(
            """
            SELECT id, title, sort_title, alt_title, summary, publisher, cover_item_id
            FROM series
            WHERE library_id = ? AND slug = ?;
            """,
            (lib_id, slug),
        ).fetchone()

        if existing:
            sid = int(existing[0])
            locks = series_locks.get(sid, set())
            member_ids = {m[0] for m in members}
            new_title = existing[1] if "title" in locks else s_title
            new_sort = existing[2] if "sort_title" in locks else sort_title
            new_alt = existing[3] if ("alt_title" in locks or not alt_title) else alt_title
            new_sum = existing[4] if ("summary" in locks or not summary) else summary
            new_pub = existing[5] if ("publisher" in locks or not publisher) else publisher
            old_cover = existing[6]
            new_cover = (
                old_cover
                if ("cover_item_id" in locks and old_cover in member_ids)
                or (old_cover in member_ids and old_cover is not None)
                else cover_item_id
            )
            cur.execute(
                """
                UPDATE series
                SET title = ?, sort_title = ?, alt_title = ?, summary = ?,
                    publisher = ?, cover_item_id = ?, updated_at = ?
                WHERE id = ?;
                """,
                (new_title, new_sort, new_alt, new_sum, new_pub, new_cover, now, sid),
            )
        else:
            cur.execute(
                """
                INSERT INTO series (
                    library_id, slug, title, sort_title, alt_title,
                    summary, publisher, cover_item_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    lib_id,
                    slug,
                    s_title,
                    sort_title,
                    alt_title,
                    summary,
                    publisher,
                    cover_item_id,
                    now,
                ),
            )
            sid = int(cur.lastrowid or 0)

        active_series_ids.add(sid)
        cur.executemany(
            "UPDATE items SET series_id = ? WHERE id = ? AND (series_id IS NULL OR series_id != ?);",
            [(sid, m[0], sid) for m in members],
        )

    if ungrouped_ids:
        for i in range(0, len(ungrouped_ids), 900):
            chunk = ungrouped_ids[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            cur.execute(
                f"UPDATE items SET series_id = NULL WHERE id IN ({qm}) AND series_id IS NOT NULL;",
                chunk,
            )

    existing_sids = {
        int(r[0]) for r in cur.execute("SELECT id FROM series WHERE library_id = ?;", (lib_id,))
    }
    orphan_sids = list(existing_sids - active_series_ids)
    if orphan_sids:
        for i in range(0, len(orphan_sids), 900):
            chunk = orphan_sids[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            cur.execute(f"DELETE FROM series WHERE id IN ({qm});", chunk)


def index_libraries(
    paths: AppPaths,
    config: dict[str, Any],
    *,
    force_full: bool = False,
    library_slugs: set[str] | None = None,
    progress_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> IndexResult:
    """Scans configured libraries into local_library.sqlite (headless & thread-safe)."""

    def emit(msg: str) -> None:
        if progress_cb is not None:
            progress_cb(msg)

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    all_libs = resolve_libraries(config, paths)
    target_libs = [
        lib
        for lib in all_libs
        if lib.enabled and (library_slugs is None or lib.slug in library_slugs)
    ]

    local_parent = os.path.dirname(paths.local_db)
    if local_parent:
        os.makedirs(local_parent, exist_ok=True)

    local_conn = init_local_db(paths.local_db)
    try:
        lib_id_map = sync_libraries_table(local_conn, all_libs)
        lcur = local_conn.cursor()

        item_locks: dict[int, set[str]] = defaultdict(set)
        for eid, fname in lcur.execute(
            "SELECT entity_id, field_name FROM metadata_locks WHERE entity_type = 'item';"
        ):
            item_locks[int(eid)].add(str(fname))

        pcfg = config.get("providers", {})
        want_fp = bool(pcfg.get("compute_fingerprints", True))
        stop_on_first = bool(pcfg.get("stop_on_first_match", True))

        scanned_libs = 0
        total_indexed = 0
        total_enriched = 0
        total_removed = 0
        used_providers: list[str] = []

        for lib in target_libs:
            if cancelled():
                return IndexResult(
                    scanned_libraries=scanned_libs,
                    indexed_items=total_indexed,
                    enriched_items=total_enriched,
                    removed_items=total_removed,
                    total_items=0,
                    total_series=0,
                    providers_used=tuple(used_providers),
                    cancelled=True,
                )

            if not os.path.isdir(lib.root_dir):
                emit(f"Skipping '{lib.name}': directory not found ({lib.root_dir})")
                continue

            lib_id = lib_id_map[lib.slug]
            scanned_libs += 1

            # Ensure legacy Completed/* items adopt the 'completed' library_id cleanly
            if lib.slug == "completed":
                lcur.execute(
                    "UPDATE items SET library_id = ? WHERE rel_path LIKE 'Completed/%' AND library_id != ?;",
                    (lib_id, lib_id),
                )

            emit(f"[{lib.name}] Scanning {lib.root_dir}...")
            raw_entries = _discover_library_entries(lib, paths)

            existing: dict[str, tuple[int, int, str, str]] = {}
            if not force_full:
                for row in lcur.execute(
                    "SELECT id, rel_path, mtime_ns, fingerprint, media_type FROM items WHERE library_id = ?;",
                    (lib_id,),
                ):
                    existing[row[1].replace("\\", "/")] = (
                        int(row[0]),
                        int(row[2]),
                        row[3] or "",
                        row[4] or "comic",
                    )

            disk_rel_set = {e[0] for e in raw_entries}
            removed_ids = [
                int(row[0])
                for row in lcur.execute(
                    "SELECT id, rel_path FROM items WHERE library_id = ?;", (lib_id,)
                )
                if row[1].replace("\\", "/") not in disk_rel_set
            ]
            if removed_ids:
                for i in range(0, len(removed_ids), 900):
                    chunk = removed_ids[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    lcur.execute(f"DELETE FROM item_tags WHERE item_id IN ({qm});", chunk)
                    lcur.execute(f"DELETE FROM items WHERE id IN ({qm});", chunk)
                local_conn.commit()
                total_removed += len(removed_ids)

            to_process_raw = []
            for e in raw_entries:
                rel, abs_p, _, is_d, mtime_ns, _ = e
                prev = existing.get(rel)
                mtype = _detect_media_type(abs_p, is_d)
                if prev and prev[1] == mtime_ns and prev[3] == mtype and (not want_fp or prev[2]):
                    continue
                to_process_raw.append(e)

            if not to_process_raw:
                _sync_library_series(local_conn, lib_id, lib.lib_type)
                lcur.execute(
                    "UPDATE libraries SET last_scanned = ? WHERE id = ?;",
                    (int(time.time()), lib_id),
                )
                local_conn.commit()
                continue

            disk_items: list[DiskItem] = []
            for idx, (rel, abs_p, name, is_dir, mtime_ns, egid) in enumerate(to_process_raw, 1):
                if cancelled():
                    return IndexResult(
                        scanned_libraries=scanned_libs,
                        indexed_items=total_indexed,
                        enriched_items=total_enriched,
                        removed_items=total_removed,
                        total_items=0,
                        total_series=0,
                        providers_used=tuple(used_providers),
                        cancelled=True,
                    )
                if idx % 200 == 0 or idx == len(to_process_raw):
                    emit(f"[{lib.name}] Inspecting files {idx:,}/{len(to_process_raw):,}...")
                if want_fp:
                    fp, size_bytes = compute_fingerprint(abs_p, is_dir)
                else:
                    fp = ""
                    size_bytes = get_path_size(abs_p)
                disk_items.append(
                    DiskItem(
                        rel_path=rel,
                        abs_path=abs_p,
                        name=name,
                        is_dir=is_dir,
                        mtime_ns=mtime_ns,
                        size_bytes=size_bytes,
                        fingerprint=fp,
                        collision_gid=egid,
                        library_slug=lib.slug,
                        series_mode=lib.series_mode,
                    )
                )

            # Carry over user_flags across renamed/moved files via fingerprint
            if want_fp:
                all_active_rels = {
                    r[0].replace("\\", "/") for r in lcur.execute("SELECT rel_path FROM items;")
                } | disk_rel_set
                orphaned_flags = {
                    row[0]: (row[1], row[2], row[3], row[4])
                    for row in lcur.execute(
                        "SELECT fingerprint, rel_path, favorite, hidden, last_page "
                        "FROM user_flags WHERE fingerprint != '';"
                    )
                    if row[1].replace("\\", "/") not in all_active_rels
                }
                if orphaned_flags:
                    existing_flag_paths = {
                        r[0].replace("\\", "/")
                        for r in lcur.execute("SELECT rel_path FROM user_flags;")
                    }
                    for it in disk_items:
                        if (
                            it.fingerprint
                            and it.rel_path not in existing_flag_paths
                            and it.fingerprint in orphaned_flags
                        ):
                            old_rel, fav, hid, lp = orphaned_flags.pop(it.fingerprint)
                            lcur.execute(
                                """
                                INSERT OR REPLACE INTO user_flags
                                    (rel_path, favorite, hidden, last_page, fingerprint)
                                VALUES (?, ?, ?, ?, ?);
                                """,
                                (it.rel_path, fav, hid, lp, it.fingerprint),
                            )
                            lcur.execute("DELETE FROM user_flags WHERE rel_path = ?;", (old_rel,))
                    local_conn.commit()

            has_epub = any(
                not it.is_dir and os.path.splitext(it.abs_path)[1].lower() in EPUB_EXTS
                for it in disk_items
            )
            has_pdf = any(
                not it.is_dir and os.path.splitext(it.abs_path)[1].lower() in PDF_EXTS
                for it in disk_items
            )
            prov_cfg = _build_provider_config(config, lib, has_epub=has_epub, has_pdf=has_pdf)
            providers = load_providers(paths, prov_cfg)

            records: dict[str, MetadataRecord] = {}
            unmatched = list(disk_items)

            for provider in providers:
                if cancelled():
                    return IndexResult(
                        scanned_libraries=scanned_libs,
                        indexed_items=total_indexed,
                        enriched_items=total_enriched,
                        removed_items=total_removed,
                        total_items=0,
                        total_series=0,
                        providers_used=tuple(used_providers),
                        cancelled=True,
                    )
                targets = unmatched if stop_on_first else disk_items
                if not targets:
                    break
                emit(
                    f"[{lib.name}] Resolving metadata via '{provider.name}' ({len(targets):,} items)..."
                )
                matched_here = 0
                try:
                    provider.prepare(targets)
                    still_unmatched: list[DiskItem] = []
                    for it in targets:
                        if cancelled():
                            return IndexResult(
                                scanned_libraries=scanned_libs,
                                indexed_items=total_indexed,
                                enriched_items=total_enriched,
                                removed_items=total_removed,
                                total_items=0,
                                total_series=0,
                                providers_used=tuple(used_providers),
                                cancelled=True,
                            )
                        rec = provider.resolve(it)
                        if rec and rec.has_data():
                            matched_here += 1
                            if it.rel_path in records:
                                merge_records(records[it.rel_path], rec)
                            else:
                                records[it.rel_path] = rec
                        elif stop_on_first:
                            still_unmatched.append(it)
                    if stop_on_first:
                        unmatched = still_unmatched
                finally:
                    provider.close()
                if matched_here > 0 and provider.name not in used_providers:
                    used_providers.append(provider.name)
                emit(f"[{lib.name}] '{provider.name}': matched {matched_here:,}/{len(targets):,}")

            emit(f"[{lib.name}] Writing {len(disk_items):,} items to library index...")
            for it in disk_items:
                rec = records.get(it.rel_path)
                if rec:
                    total_enriched += 1
                else:
                    rec = MetadataRecord(source="local")

                media_type = _detect_media_type(it.abs_path, it.is_dir)
                creators = sorted({val for ns, val in rec.tags if ns in ("artist", "author")})
                artists_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
                rtl_int = None if rec.rtl is None else (1 if rec.rtl else 0)
                gid_int = (
                    int(rec.source_id)
                    if (rec.source == "ehentai" and rec.source_id.isdigit())
                    else None
                )
                sort_order = _parse_sort_order(rec)

                values: dict[str, Any] = {
                    "title": rec.title,
                    "alt_title": rec.alt_title,
                    "series": rec.series,
                    "volume": rec.volume,
                    "number": rec.number,
                    "category": rec.category,
                    "summary": rec.summary,
                    "language_iso": rec.language_iso,
                    "rtl": rtl_int,
                    "age_rating": rec.age_rating,
                    "posted": int(rec.posted or 0),
                    "rating": float(rec.rating or 0.0),
                    "publisher": rec.publisher,
                    "isbn": rec.isbn,
                    "sort_order": sort_order,
                }

                # Preserve any user-locked fields on existing items
                prev_row = lcur.execute(
                    f"SELECT id, {', '.join(_LOCKABLE_ITEM_FIELDS)} FROM items WHERE rel_path = ?;",
                    (it.rel_path,),
                ).fetchone()
                locked: set[str] = set()
                if prev_row:
                    locked = item_locks.get(int(prev_row[0]), set())
                    if locked:
                        prev_vals = dict(zip(_LOCKABLE_ITEM_FIELDS, prev_row[1:], strict=True))
                        for fld in locked:
                            if fld in values:
                                values[fld] = prev_vals[fld]

                lcur.execute(
                    """
                    INSERT INTO items (
                        rel_path, name, is_dir, mtime_ns, size_bytes, fingerprint,
                        source, source_id, gid, token,
                        title, alt_title, title_jpn, series, volume, number,
                        category, summary, language_iso, rtl, age_rating,
                        posted, rating, filecount, artists_text, urls_json, extra_json, info_hash,
                        library_id, media_type, publisher, isbn, sort_order
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?
                    )
                    ON CONFLICT(rel_path) DO UPDATE SET
                        name = excluded.name,
                        is_dir = excluded.is_dir,
                        mtime_ns = excluded.mtime_ns,
                        size_bytes = excluded.size_bytes,
                        fingerprint = excluded.fingerprint,
                        source = excluded.source,
                        source_id = excluded.source_id,
                        gid = excluded.gid,
                        token = excluded.token,
                        title = excluded.title,
                        alt_title = excluded.alt_title,
                        title_jpn = excluded.title_jpn,
                        series = excluded.series,
                        volume = excluded.volume,
                        number = excluded.number,
                        category = excluded.category,
                        summary = excluded.summary,
                        language_iso = excluded.language_iso,
                        rtl = excluded.rtl,
                        age_rating = excluded.age_rating,
                        posted = excluded.posted,
                        rating = excluded.rating,
                        filecount = excluded.filecount,
                        artists_text = excluded.artists_text,
                        urls_json = excluded.urls_json,
                        extra_json = excluded.extra_json,
                        info_hash = excluded.info_hash,
                        library_id = excluded.library_id,
                        media_type = excluded.media_type,
                        publisher = excluded.publisher,
                        isbn = excluded.isbn,
                        sort_order = excluded.sort_order
                    """,
                    (
                        it.rel_path,
                        it.name,
                        1 if it.is_dir else 0,
                        it.mtime_ns,
                        it.size_bytes,
                        it.fingerprint,
                        rec.source or "local",
                        rec.source_id,
                        gid_int,
                        str(rec.extra.get("token") or ""),
                        values["title"],
                        values["alt_title"],
                        values["alt_title"],
                        values["series"],
                        values["volume"],
                        values["number"],
                        values["category"],
                        values["summary"],
                        values["language_iso"],
                        values["rtl"],
                        values["age_rating"],
                        values["posted"],
                        values["rating"],
                        int(rec.page_count or 0),
                        artists_text,
                        json.dumps(rec.urls, ensure_ascii=False),
                        json.dumps(rec.extra, ensure_ascii=False),
                        str(rec.extra.get("info_hash") or ""),
                        lib_id,
                        media_type,
                        values["publisher"],
                        values["isbn"],
                        values["sort_order"],
                    ),
                )
                item_id = int(
                    lcur.execute(
                        "SELECT id FROM items WHERE rel_path = ?;", (it.rel_path,)
                    ).fetchone()[0]
                )

                if "tags" not in locked:
                    lcur.execute("DELETE FROM item_tags WHERE item_id = ?;", (item_id,))
                    if rec.tags:
                        lcur.executemany(
                            "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) "
                            "VALUES (?, ?, ?, ?);",
                            [(item_id, ns, val, f"{ns}:{val}") for ns, val in rec.tags],
                        )

                if it.fingerprint:
                    lcur.execute(
                        "UPDATE user_flags SET fingerprint = ? WHERE rel_path = ?;",
                        (it.fingerprint, it.rel_path),
                    )
                total_indexed += 1

            emit(f"[{lib.name}] Grouping series...")
            _sync_library_series(local_conn, lib_id, lib.lib_type)
            lcur.execute(
                "UPDATE libraries SET last_scanned = ? WHERE id = ?;",
                (int(time.time()), lib_id),
            )
            local_conn.commit()

        total_items = int(lcur.execute("SELECT COUNT(*) FROM items;").fetchone()[0])
        total_series = int(lcur.execute("SELECT COUNT(*) FROM series;").fetchone()[0])
        return IndexResult(
            scanned_libraries=scanned_libs,
            indexed_items=total_indexed,
            enriched_items=total_enriched,
            removed_items=total_removed,
            total_items=total_items,
            total_series=total_series,
            providers_used=tuple(used_providers),
        )
    finally:
        local_conn.close()
