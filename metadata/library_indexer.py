"""Headless multi-library indexer: provider resolution, lock/state preservation, and DB writes."""

import contextlib
import json
import os
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.archives import inspect_media_payload
from core.config import EPUB_EXTS, PDF_EXTS, AppPaths, LibraryConfig, resolve_libraries
from core.database import init_local_db, sync_libraries_table
from core.providers import (
    DiskItem,
    MetadataRecord,
    compute_fingerprint,
    load_providers,
    merge_records,
)
from core.utils import get_path_size
from metadata.library_fs import (
    build_provider_config,
    detect_media_type,
    discover_library_entries,
    parse_sort_order,
    quarantine_invalid_payload,
    rel_dir_stem,
)
from metadata.series_sync import sync_library_series

__all__ = [
    "IndexResult",
    "index_libraries",
    "quarantine_invalid_payload",
    "sync_library_series",
]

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
_sync_library_series = sync_library_series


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
    quarantined_items: int = 0
    ignored_items: int = 0

    def summary_line(self) -> str:
        if self.cancelled:
            return "Library scan cancelled."
        inv_bits = []
        if self.quarantined_items:
            inv_bits.append(f"{self.quarantined_items:,} quarantined")
        if self.ignored_items:
            inv_bits.append(f"{self.ignored_items:,} invalid ignored")
        inv_suffix = f", {', '.join(inv_bits)}" if inv_bits else ""
        if self.indexed_items == 0:
            return (
                f"Up to date ({self.total_items:,} items, {self.total_series:,} series, "
                f"{self.removed_items:,} removed{inv_suffix})."
            )
        prov_names = ", ".join(self.providers_used) or "none"
        return (
            f"Indexed {self.indexed_items:,} items ({self.enriched_items:,} enriched via "
            f"[{prov_names}], {self.removed_items:,} removed{inv_suffix}). "
            f"Library total: {self.total_items:,} items, {self.total_series:,} series."
        )


def _delete_items_cascade(lcur: sqlite3.Cursor, item_ids: list[int]) -> None:
    for i in range(0, len(item_ids), 900):
        chunk = item_ids[i : i + 900]
        qm = ",".join("?" for _ in chunk)
        lcur.execute(f"DELETE FROM item_tags WHERE item_id IN ({qm});", chunk)
        lcur.execute(f"DELETE FROM reading_progress WHERE item_id IN ({qm});", chunk)
        lcur.execute(f"DELETE FROM user_favorites WHERE item_id IN ({qm});", chunk)
        lcur.execute(
            f"DELETE FROM metadata_locks WHERE entity_type = 'item' AND entity_id IN ({qm});",
            chunk,
        )
        lcur.execute(f"DELETE FROM items WHERE id IN ({qm});", chunk)


def _capture_removed_state(
    lcur: sqlite3.Cursor, removed_rows: list[sqlite3.Row]
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], str]]:
    """Captures progress, favorites, locks, locked values, and tags for removed items before deletion."""
    by_rel: dict[str, dict[str, Any]] = {}
    stem_counts: dict[tuple[str, str], int] = defaultdict(int)
    stem_to_rel: dict[tuple[str, str], str] = {}

    for row in removed_rows:
        old_id = int(row["id"])
        norm_rel = str(row["rel_path"]).replace("\\", "/")
        old_fp = str(row["fingerprint"] or "")
        dstem = rel_dir_stem(norm_rel, bool(row["is_dir"]))
        stem_counts[dstem] += 1
        stem_to_rel[dstem] = norm_rel

        prog = lcur.execute(
            """
            SELECT user_id, page, total_pages, location, progress_pct, completed, updated_at
            FROM reading_progress
            WHERE item_id = ?;
            """,
            (old_id,),
        ).fetchall()
        favs = lcur.execute(
            "SELECT user_id, folder_id, created_at FROM user_favorites WHERE item_id = ?;",
            (old_id,),
        ).fetchall()
        locks = lcur.execute(
            "SELECT field_name, locked_at FROM metadata_locks WHERE entity_type = 'item' AND entity_id = ?;",
            (old_id,),
        ).fetchall()
        flag_row = lcur.execute(
            "SELECT favorite, hidden, last_page FROM user_flags WHERE rel_path = ?;",
            (norm_rel,),
        ).fetchone()
        prev_fields_row = lcur.execute(
            f"SELECT {', '.join(_LOCKABLE_ITEM_FIELDS)}, artists_text, urls_json, extra_json "
            "FROM items WHERE id = ?;",
            (old_id,),
        ).fetchone()
        prev_tags = (
            lcur.execute(
                "SELECT ns, tag, full_tag FROM item_tags WHERE item_id = ?;", (old_id,)
            ).fetchall()
            if any(str(f["field_name"]) == "tags" for f in locks)
            else []
        )

        by_rel[norm_rel] = {
            "old_id": old_id,
            "rel_path": norm_rel,
            "fingerprint": old_fp,
            "progress": prog,
            "favs": favs,
            "locks": locks,
            "flag": flag_row,
            "prev_fields": dict(prev_fields_row) if prev_fields_row else None,
            "prev_tags": prev_tags,
        }

    unique_stems = {k: v for k, v in stem_to_rel.items() if stem_counts[k] == 1}
    return by_rel, unique_stems


def _match_migrated_items(
    disk_items: list[DiskItem],
    removed_state_by_rel: dict[str, dict[str, Any]],
    removed_unique_stems: dict[tuple[str, str], str],
    removed_by_fp: dict[str, str],
    cross_lib_removed_by_fp: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Matches new items to removed items via fingerprint, cross-library move, or unique repack stem."""
    migrated: dict[str, dict[str, Any]] = {}
    if not removed_state_by_rel and not cross_lib_removed_by_fp:
        return migrated

    new_stem_counts: dict[tuple[str, str], int] = defaultdict(int)
    for it in disk_items:
        new_stem_counts[rel_dir_stem(it.rel_path, it.is_dir)] += 1

    for it in disk_items:
        if it.fingerprint and it.fingerprint in removed_by_fp:
            matched_old_rel = removed_by_fp.pop(it.fingerprint)
            cross_lib_removed_by_fp.pop(it.fingerprint, None)
            if matched_old_rel in removed_state_by_rel:
                migrated[it.rel_path] = removed_state_by_rel.pop(matched_old_rel)
            continue
        if it.fingerprint and it.fingerprint in cross_lib_removed_by_fp:
            migrated[it.rel_path] = cross_lib_removed_by_fp.pop(it.fingerprint)
            continue
        dstem = rel_dir_stem(it.rel_path, it.is_dir)
        if new_stem_counts[dstem] == 1 and dstem in removed_unique_stems:
            matched_old_rel = removed_unique_stems.pop(dstem)
            if matched_old_rel in removed_state_by_rel:
                old_info = removed_state_by_rel.pop(matched_old_rel)
                if old_info["fingerprint"]:
                    cross_lib_removed_by_fp.pop(old_info["fingerprint"], None)
                migrated[it.rel_path] = old_info
    return migrated


def _carry_over_orphaned_flags(
    local_conn: sqlite3.Connection,
    lcur: sqlite3.Cursor,
    disk_items: list[DiskItem],
    disk_rel_set: set[str],
) -> None:
    """Re-attaches orphaned user_flags rows to renamed/moved files sharing a fingerprint."""
    all_active_rels = {
        str(r["rel_path"]).replace("\\", "/") for r in lcur.execute("SELECT rel_path FROM items;")
    } | disk_rel_set
    orphaned_flags = {
        str(row["fingerprint"]): dict(row)
        for row in lcur.execute(
            "SELECT fingerprint, rel_path, favorite, hidden, last_page "
            "FROM user_flags WHERE fingerprint != '';"
        )
        if str(row["rel_path"]).replace("\\", "/") not in all_active_rels
    }
    if not orphaned_flags:
        return

    existing_flag_paths = {
        str(r["rel_path"]).replace("\\", "/")
        for r in lcur.execute("SELECT rel_path FROM user_flags;")
    }
    for it in disk_items:
        if (
            it.fingerprint
            and it.rel_path not in existing_flag_paths
            and it.fingerprint in orphaned_flags
        ):
            old = orphaned_flags.pop(it.fingerprint)
            lcur.execute(
                """
                INSERT OR REPLACE INTO user_flags
                    (rel_path, favorite, hidden, last_page, fingerprint)
                VALUES (?, ?, ?, ?, ?);
                """,
                (it.rel_path, old["favorite"], old["hidden"], old["last_page"], it.fingerprint),
            )
            lcur.execute("DELETE FROM user_flags WHERE rel_path = ?;", (old["rel_path"],))
    local_conn.commit()


def _resolve_library_providers(
    paths: AppPaths,
    config: dict[str, Any],
    lib: LibraryConfig,
    disk_items: list[DiskItem],
    *,
    stop_on_first: bool,
    emit: Callable[[str], None],
    cancelled: Callable[[], bool],
    used_providers: list[str],
) -> tuple[dict[str, MetadataRecord], bool]:
    has_epub = any(
        not it.is_dir and os.path.splitext(it.abs_path)[1].lower() in EPUB_EXTS for it in disk_items
    )
    has_pdf = any(
        not it.is_dir and os.path.splitext(it.abs_path)[1].lower() in PDF_EXTS for it in disk_items
    )
    prov_cfg = build_provider_config(config, lib, has_epub=has_epub, has_pdf=has_pdf)
    providers = load_providers(paths, prov_cfg)
    providers.sort(key=lambda p: 1 if getattr(p, "is_enricher", False) else 0)

    records: dict[str, MetadataRecord] = {}
    unmatched = list(disk_items)

    for provider in providers:
        if cancelled():
            return records, True
        is_enricher = bool(getattr(provider, "is_enricher", False))
        targets = disk_items if (is_enricher or not stop_on_first) else unmatched
        if not targets:
            break
        emit(f"[{lib.name}] Resolving metadata via '{provider.name}' ({len(targets):,} items)...")
        matched_here = 0
        try:
            provider.prepare(targets)
            still_unmatched: list[DiskItem] = []
            for it in targets:
                if cancelled():
                    return records, True
                if is_enricher and hasattr(provider, "enrich"):
                    rec = provider.enrich(it, records.get(it.rel_path))
                else:
                    rec = provider.resolve(it)
                if rec and rec.has_data():
                    matched_here += 1
                    if it.rel_path in records:
                        merge_records(records[it.rel_path], rec)
                    else:
                        records[it.rel_path] = rec
                elif stop_on_first and not is_enricher:
                    still_unmatched.append(it)
            if stop_on_first and not is_enricher:
                unmatched = still_unmatched
        finally:
            provider.close()
        if matched_here > 0 and provider.name not in used_providers:
            used_providers.append(provider.name)
        emit(f"[{lib.name}] '{provider.name}': matched {matched_here:,}/{len(targets):,}")

    return records, False


def _write_indexed_item(
    lcur: sqlite3.Cursor,
    *,
    it: DiskItem,
    lib_id: int,
    rec: MetadataRecord,
    detected_pages: int,
    has_psd: bool,
    item_locks: dict[int, set[str]],
    mig: dict[str, Any] | None,
) -> None:
    item_tags = list(rec.tags)
    if has_psd and ("format", "psd") not in item_tags:
        item_tags.append(("format", "psd"))

    media_type = detect_media_type(it.abs_path, it.is_dir)
    creators = sorted({val for ns, val in item_tags if ns in ("artist", "author")})
    artists_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
    rtl_int = None if rec.rtl is None else (1 if rec.rtl else 0)
    raw_extra_gid = rec.extra.get("gid")
    if isinstance(raw_extra_gid, int) and raw_extra_gid > 0:
        gid_int: int | None = raw_extra_gid
    elif rec.source == "ehentai" and rec.source_id.isdigit():
        gid_int = int(rec.source_id)
    else:
        gid_int = None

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
        "sort_order": parse_sort_order(rec),
    }
    merged_urls = list(rec.urls)
    merged_extra = dict(rec.extra)

    prev_row = lcur.execute(
        f"SELECT id, {', '.join(_LOCKABLE_ITEM_FIELDS)}, artists_text, urls_json, extra_json "
        "FROM items WHERE rel_path = ?;",
        (it.rel_path,),
    ).fetchone()

    locked: set[str] = set()
    prev_vals: dict[str, Any] | None = None
    if prev_row:
        locked = item_locks.get(int(prev_row["id"]), set())
        prev_vals = dict(prev_row)
    elif mig is not None:
        locked = {str(f["field_name"]) for f in mig["locks"]}
        prev_vals = mig["prev_fields"]

    if prev_vals is not None:
        for fld in locked:
            if fld in values:
                values[fld] = prev_vals[fld]
        if "tags" in locked:
            artists_text = str(prev_vals["artists_text"] or "")

        with contextlib.suppress(ValueError, TypeError):
            prev_extra = json.loads(str(prev_vals["extra_json"] or "{}"))
            if isinstance(prev_extra, dict) and isinstance(prev_extra.get("external_ids"), dict):
                cur_ext = merged_extra.get("external_ids")
                merged_ext = (
                    {**prev_extra["external_ids"], **cur_ext}
                    if isinstance(cur_ext, dict)
                    else dict(prev_extra["external_ids"])
                )
                merged_extra["external_ids"] = merged_ext
                for info in merged_ext.values():
                    u = str(info.get("url") or "").strip() if isinstance(info, dict) else ""
                    if u and u not in merged_urls:
                        merged_urls.append(u)
        if not merged_urls:
            with contextlib.suppress(ValueError, TypeError):
                prev_u = json.loads(str(prev_vals["urls_json"] or "[]"))
                if isinstance(prev_u, list) and prev_u:
                    merged_urls = [str(u) for u in prev_u if u]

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
            sort_order = excluded.sort_order;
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
            str(merged_extra.get("token") or ""),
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
            int(rec.page_count or detected_pages or 0),
            artists_text,
            json.dumps(merged_urls, ensure_ascii=False),
            json.dumps(merged_extra, ensure_ascii=False),
            str(merged_extra.get("info_hash") or ""),
            lib_id,
            media_type,
            values["publisher"],
            values["isbn"],
            values["sort_order"],
        ),
    )
    item_id = int(
        lcur.execute("SELECT id FROM items WHERE rel_path = ?;", (it.rel_path,)).fetchone()["id"]
    )

    if mig is not None:
        if mig["flag"] is not None:
            flg = mig["flag"]
            lcur.execute(
                """
                INSERT OR REPLACE INTO user_flags
                    (rel_path, favorite, hidden, last_page, fingerprint)
                VALUES (?, ?, ?, ?, ?);
                """,
                (it.rel_path, flg["favorite"], flg["hidden"], flg["last_page"], it.fingerprint),
            )
            lcur.execute("DELETE FROM user_flags WHERE rel_path = ?;", (mig["rel_path"],))
        if mig["progress"]:
            lcur.executemany(
                """
                INSERT OR REPLACE INTO reading_progress (
                    user_id, item_id, rel_path, page, total_pages,
                    location, progress_pct, completed, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        p["user_id"],
                        item_id,
                        it.rel_path,
                        p["page"],
                        p["total_pages"],
                        p["location"],
                        p["progress_pct"],
                        p["completed"],
                        p["updated_at"],
                    )
                    for p in mig["progress"]
                ],
            )
        if mig["favs"]:
            lcur.executemany(
                """
                INSERT OR REPLACE INTO user_favorites (
                    user_id, item_id, folder_id, rel_path, fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        f["user_id"],
                        item_id,
                        f["folder_id"],
                        it.rel_path,
                        it.fingerprint,
                        f["created_at"],
                    )
                    for f in mig["favs"]
                ],
            )
        if mig["locks"]:
            lcur.executemany(
                """
                INSERT OR REPLACE INTO metadata_locks
                    (entity_type, entity_id, field_name, locked_at)
                VALUES ('item', ?, ?, ?);
                """,
                [(item_id, lk["field_name"], lk["locked_at"]) for lk in mig["locks"]],
            )
        if "tags" in locked and mig["prev_tags"]:
            lcur.executemany(
                "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                [(item_id, t["ns"], t["tag"], t["full_tag"]) for t in mig["prev_tags"]],
            )

    if "tags" not in locked:
        lcur.execute("DELETE FROM item_tags WHERE item_id = ?;", (item_id,))
        if item_tags:
            lcur.executemany(
                "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                [(item_id, ns, val, f"{ns}:{val}") for ns, val in item_tags],
            )

    if it.fingerprint:
        lcur.execute(
            "UPDATE user_flags SET fingerprint = ? WHERE rel_path = ?;",
            (it.fingerprint, it.rel_path),
        )
        lcur.execute(
            "UPDATE user_favorites SET rel_path = ?, fingerprint = ? WHERE item_id = ?;",
            (it.rel_path, it.fingerprint, item_id),
        )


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
        for row in lcur.execute(
            "SELECT entity_id, field_name FROM metadata_locks WHERE entity_type = 'item';"
        ):
            item_locks[int(row["entity_id"])].add(str(row["field_name"]))

        pcfg = config.get("providers", {})
        want_fp = bool(pcfg.get("compute_fingerprints", True))
        stop_on_first = bool(pcfg.get("stop_on_first_match", True))

        vcfg = config.get("validation", {})
        invalid_action = str(vcfg.get("invalid_action", "quarantine")).strip().lower()
        if invalid_action not in ("quarantine", "ignore", "keep"):
            invalid_action = "quarantine"
        comp_real = os.path.realpath(paths.completed_dir)

        scanned_libs = 0
        total_indexed = 0
        total_enriched = 0
        total_removed = 0
        total_quarantined = 0
        total_ignored = 0
        used_providers: list[str] = []
        cross_lib_removed_by_fp: dict[str, dict[str, Any]] = {}

        def _cancelled_result() -> IndexResult:
            return IndexResult(
                scanned_libraries=scanned_libs,
                indexed_items=total_indexed,
                enriched_items=total_enriched,
                removed_items=total_removed,
                total_items=0,
                total_series=0,
                providers_used=tuple(used_providers),
                cancelled=True,
                quarantined_items=total_quarantined,
                ignored_items=total_ignored,
            )

        for lib in target_libs:
            if cancelled():
                return _cancelled_result()
            if not os.path.isdir(lib.root_dir):
                emit(f"Skipping '{lib.name}': directory not found ({lib.root_dir})")
                continue

            lib_id = lib_id_map[lib.slug]
            scanned_libs += 1

            if lib.slug == "completed":
                lcur.execute(
                    "UPDATE items SET library_id = ? WHERE rel_path LIKE 'Completed/%' AND library_id != ?;",
                    (lib_id, lib_id),
                )

            emit(f"[{lib.name}] Scanning {lib.root_dir}...")
            raw_entries = discover_library_entries(lib, paths)

            prev_count = int(
                lcur.execute(
                    "SELECT COUNT(*) AS cnt FROM items WHERE library_id = ?;", (lib_id,)
                ).fetchone()["cnt"]
            )
            if not raw_entries and prev_count > 0 and not force_full:
                emit(
                    f"[{lib.name}] Warning: directory is empty (possible unmounted drive) while "
                    f"{prev_count:,} items are indexed; skipping deletion. Pass --force to clear."
                )
                continue

            existing: dict[str, sqlite3.Row] = {}
            if not force_full:
                for row in lcur.execute(
                    "SELECT id, rel_path, mtime_ns, fingerprint, media_type FROM items WHERE library_id = ?;",
                    (lib_id,),
                ):
                    existing[str(row["rel_path"]).replace("\\", "/")] = row

            disk_rel_set = {e[0] for e in raw_entries}
            removed_rows = [
                row
                for row in lcur.execute(
                    "SELECT id, rel_path, is_dir, fingerprint FROM items WHERE library_id = ?;",
                    (lib_id,),
                )
                if str(row["rel_path"]).replace("\\", "/") not in disk_rel_set
            ]
            removed_state_by_rel: dict[str, dict[str, Any]] = {}
            removed_unique_stems: dict[tuple[str, str], str] = {}
            removed_by_fp: dict[str, str] = {}
            if removed_rows:
                removed_state_by_rel, removed_unique_stems = _capture_removed_state(
                    lcur, removed_rows
                )
                for rrel, info in removed_state_by_rel.items():
                    if info["fingerprint"]:
                        removed_by_fp[info["fingerprint"]] = rrel
                        cross_lib_removed_by_fp[info["fingerprint"]] = info

                removed_ids = [int(r["id"]) for r in removed_rows]
                _delete_items_cascade(lcur, removed_ids)
                local_conn.commit()
                total_removed += len(removed_ids)

            to_process_raw = []
            for e in raw_entries:
                rel, abs_p, _, is_d, mtime_ns, _ = e
                prev = existing.get(rel)
                mtype = detect_media_type(abs_p, is_d)
                if (
                    prev
                    and int(prev["mtime_ns"]) == mtime_ns
                    and (prev["media_type"] or "comic") == mtype
                    and (not want_fp or prev["fingerprint"])
                ):
                    continue
                to_process_raw.append(e)

            if not to_process_raw:
                sync_library_series(local_conn, lib_id, lib.lib_type, lib.series_mode)
                lcur.execute(
                    "UPDATE libraries SET last_scanned = ? WHERE id = ?;",
                    (int(time.time()), lib_id),
                )
                local_conn.commit()
                continue

            can_quarantine = (
                invalid_action == "quarantine" and os.path.realpath(lib.root_dir) == comp_real
            )
            disk_items: list[DiskItem] = []
            payload_meta: dict[str, tuple[int, bool]] = {}
            for idx, (rel, abs_p, name, is_dir, mtime_ns, egid) in enumerate(to_process_raw, 1):
                if cancelled():
                    return _cancelled_result()
                if idx % 200 == 0 or idx == len(to_process_raw):
                    emit(f"[{lib.name}] Inspecting files {idx:,}/{len(to_process_raw):,}...")

                is_valid, inv_reason, detected_pages, has_psd = inspect_media_payload(abs_p)
                if not is_valid and invalid_action != "keep":
                    if can_quarantine:
                        try:
                            quarantine_invalid_payload(
                                paths, abs_p, rel, inv_reason, local_conn=local_conn
                            )
                            total_quarantined += 1
                            emit(f"[{lib.name}] Quarantined invalid item: {name} ({inv_reason})")
                            continue
                        except OSError as exc:
                            emit(f"[{lib.name}] Failed to quarantine {name}: {exc}")
                    else:
                        row = lcur.execute(
                            "SELECT id FROM items WHERE rel_path = ?;", (rel,)
                        ).fetchone()
                        if row:
                            _delete_items_cascade(lcur, [int(row["id"])])
                            local_conn.commit()
                        total_ignored += 1
                        emit(f"[{lib.name}] Ignoring invalid item: {name} ({inv_reason})")
                        continue

                payload_meta[rel] = (detected_pages, has_psd)
                if want_fp:
                    fp, size_bytes = compute_fingerprint(abs_p, is_dir)
                else:
                    fp, size_bytes = "", get_path_size(abs_p)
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

            if not disk_items:
                sync_library_series(local_conn, lib_id, lib.lib_type, lib.series_mode)
                lcur.execute(
                    "UPDATE libraries SET last_scanned = ? WHERE id = ?;",
                    (int(time.time()), lib_id),
                )
                local_conn.commit()
                continue

            migrated_from = _match_migrated_items(
                disk_items,
                removed_state_by_rel,
                removed_unique_stems,
                removed_by_fp,
                cross_lib_removed_by_fp,
            )
            if want_fp:
                _carry_over_orphaned_flags(local_conn, lcur, disk_items, disk_rel_set)

            records, was_cancelled = _resolve_library_providers(
                paths,
                config,
                lib,
                disk_items,
                stop_on_first=stop_on_first,
                emit=emit,
                cancelled=cancelled,
                used_providers=used_providers,
            )
            if was_cancelled:
                return _cancelled_result()

            emit(f"[{lib.name}] Writing {len(disk_items):,} items to library index...")
            for it in disk_items:
                rec = records.get(it.rel_path)
                if rec:
                    total_enriched += 1
                else:
                    rec = MetadataRecord(source="local")
                detected_pages, has_psd = payload_meta.get(it.rel_path, (0, False))
                _write_indexed_item(
                    lcur,
                    it=it,
                    lib_id=lib_id,
                    rec=rec,
                    detected_pages=detected_pages,
                    has_psd=has_psd,
                    item_locks=item_locks,
                    mig=migrated_from.get(it.rel_path),
                )
                total_indexed += 1

            emit(f"[{lib.name}] Grouping series...")
            sync_library_series(local_conn, lib_id, lib.lib_type, lib.series_mode)
            lcur.execute(
                "UPDATE libraries SET last_scanned = ? WHERE id = ?;",
                (int(time.time()), lib_id),
            )
            local_conn.commit()

        total_items = int(lcur.execute("SELECT COUNT(*) AS cnt FROM items;").fetchone()["cnt"])
        total_series = int(lcur.execute("SELECT COUNT(*) AS cnt FROM series;").fetchone()["cnt"])
        return IndexResult(
            scanned_libraries=scanned_libs,
            indexed_items=total_indexed,
            enriched_items=total_enriched,
            removed_items=total_removed,
            total_items=total_items,
            total_series=total_series,
            providers_used=tuple(used_providers),
            quarantined_items=total_quarantined,
            ignored_items=total_ignored,
        )
    finally:
        local_conn.close()
