"""Headless SQLite query, series, reading-progress, and cover helpers for server & OPDS."""

import contextlib
import json
import os
import shlex
import sqlite3
import time
from typing import Any

from modules.config import AppPaths, LibraryConfig, resolve_library_path
from modules.thumb_core import generate_cover_thumbnail, get_thumb_cache_path

_ITEM_SORT_SQL: dict[str, str] = {
    "posted_desc": "i.posted DESC, i.id DESC",
    "posted_asc": "i.posted ASC, i.id ASC",
    "title_asc": "LOWER(COALESCE(NULLIF(i.title, ''), i.name)) ASC, i.id ASC",
    "title_desc": "LOWER(COALESCE(NULLIF(i.title, ''), i.name)) DESC, i.id DESC",
    "added_desc": "i.mtime_ns DESC, i.id DESC",
    "added_asc": "i.mtime_ns ASC, i.id ASC",
    "rating_desc": "i.rating DESC, i.posted DESC",
    "size_desc": "i.size_bytes DESC, i.id DESC",
    "size_asc": "i.size_bytes ASC, i.id ASC",
    "pages_desc": "i.filecount DESC, i.id DESC",
    "random": "RANDOM()",
    "order_asc": (
        "CASE WHEN i.sort_order > 0 THEN 0 ELSE 1 END ASC, i.sort_order ASC, LOWER(i.name) ASC"
    ),
}

_SERIES_SORT_SQL: dict[str, str] = {
    "title_asc": "LOWER(COALESCE(NULLIF(s.sort_title, ''), s.title)) ASC, s.id ASC",
    "title_desc": "LOWER(COALESCE(NULLIF(s.sort_title, ''), s.title)) DESC, s.id DESC",
    "updated_desc": "s.updated_at DESC, s.id DESC",
    "count_desc": "item_count DESC, LOWER(s.title) ASC",
}


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    with contextlib.suppress(ValueError, TypeError):
        return json.loads(raw)
    return fallback


def list_libraries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT
            l.id, l.slug, l.name, l.root_dir, l.lib_type, l.series_mode,
            l.enabled, l.last_scanned,
            (SELECT COUNT(*) FROM items i WHERE i.library_id = l.id) AS item_count,
            (SELECT COUNT(*) FROM series s WHERE s.library_id = l.id) AS series_count,
            l.external_providers_json
        FROM libraries l
        WHERE l.enabled = 1
        ORDER BY l.id ASC;
        """
    ).fetchall()
    return [
        {
            "id": int(r[0]),
            "slug": str(r[1]),
            "name": str(r[2]),
            "root_dir": str(r[3]),
            "lib_type": str(r[4]),
            "series_mode": str(r[5]),
            "enabled": bool(r[6]),
            "last_scanned": int(r[7]),
            "item_count": int(r[8]),
            "series_count": int(r[9]),
            "external_providers": _safe_json_loads(r[10], []),
        }
        for r in rows
    ]


def get_library(conn: sqlite3.Connection, library_id: int) -> dict[str, Any] | None:
    for lib in list_libraries(conn):
        if lib["id"] == library_id:
            return lib
    return None


def list_series(
    conn: sqlite3.Connection,
    *,
    library_id: int | None = None,
    q: str = "",
    tag: str = "",
    sort: str = "title_asc",
    limit: int = 50,
    offset: int = 0,
) -> tuple[int, list[dict[str, Any]]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []

    if library_id is not None:
        where.append("s.library_id = ?")
        params.append(library_id)

    clean_q = q.strip()
    if clean_q:
        like = f"%{clean_q}%"
        where.append(
            "(s.title LIKE ? OR s.alt_title LIKE ? OR s.publisher LIKE ? OR s.summary LIKE ?)"
        )
        params.extend([like, like, like, like])

    clean_tag = tag.strip().lower()
    if clean_tag:
        where.append(
            """
            EXISTS (
                SELECT 1
                FROM items it
                JOIN item_tags t ON t.item_id = it.id
                WHERE it.series_id = s.id AND t.full_tag = ?
            )
            """
        )
        params.append(clean_tag)

    where_sql = " AND ".join(where)
    total = int(
        conn.execute(f"SELECT COUNT(*) FROM series s WHERE {where_sql};", params).fetchone()[0]
    )

    order_sql = _SERIES_SORT_SQL.get(sort, _SERIES_SORT_SQL["title_asc"])
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))

    rows = conn.execute(
        f"""
        SELECT
            s.id, s.library_id, s.slug, s.title, s.sort_title, s.alt_title,
            s.summary, s.publisher, s.status, s.cover_item_id, s.updated_at,
            (SELECT COUNT(*) FROM items it WHERE it.series_id = s.id) AS item_count
        FROM series s
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?;
        """,
        [*params, lim, off],
    ).fetchall()

    items = [
        {
            "id": int(r[0]),
            "library_id": int(r[1]),
            "slug": str(r[2]),
            "title": str(r[3]),
            "sort_title": str(r[4] or ""),
            "alt_title": str(r[5] or ""),
            "summary": str(r[6] or ""),
            "publisher": str(r[7] or ""),
            "status": str(r[8] or ""),
            "cover_item_id": int(r[9]) if r[9] is not None else None,
            "updated_at": int(r[10]),
            "item_count": int(r[11]),
        }
        for r in rows
    ]
    return total, items


def _row_to_item_summary(r: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": int(r[0]),
        "library_id": int(r[1]),
        "series_id": int(r[2]) if r[2] is not None else None,
        "rel_path": str(r[3]),
        "name": str(r[4]),
        "is_dir": bool(r[5]),
        "media_type": str(r[6] or "comic"),
        "size_bytes": int(r[7] or 0),
        "title": str(r[8] or r[4]),
        "alt_title": str(r[9] or ""),
        "series": str(r[10] or ""),
        "volume": str(r[11] or ""),
        "number": str(r[12] or ""),
        "category": str(r[13] or ""),
        "publisher": str(r[14] or ""),
        "isbn": str(r[15] or ""),
        "language_iso": str(r[16] or ""),
        "rtl": None if r[17] is None else bool(r[17]),
        "posted": int(r[18] or 0),
        "rating": float(r[19] or 0.0),
        "page_count": int(r[20] or 0),
        "artists_text": str(r[21] or ""),
        "sort_order": float(r[22] or 0.0),
        "favorite": bool(r[23]),
        "hidden": bool(r[24]),
        "progress_page": int(r[25] or 0),
        "progress_location": str(r[26] or ""),
        "progress_pct": float(r[27] or 0.0),
        "completed": bool(r[28]),
        "progress_updated_at": int(r[29] or 0),
        "favorite_folder_id": int(r[30]) if len(r) > 30 and r[30] is not None else None,
        "favorite_folder_name": str(r[31] or "") if len(r) > 31 else "",
    }


def _parse_search_tokens(text: str) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    try:
        return shlex.split(clean)
    except ValueError:
        return clean.split()


def _build_items_where(
    *,
    library_id: int | None = None,
    series_id: int | None = None,
    media_type: str = "",
    category: str = "",
    q: str = "",
    include_tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    fav_only: bool = False,
    fav_folder_id: int | None = None,
    include_hidden: bool = False,
) -> tuple[str, list[Any]]:
    where: list[str] = ["1=1"]
    params: list[Any] = []

    if library_id is not None:
        where.append("i.library_id = ?")
        params.append(library_id)

    if series_id is not None:
        where.append("i.series_id = ?")
        params.append(series_id)

    clean_mtype = media_type.strip().lower()
    if clean_mtype:
        where.append("i.media_type = ?")
        params.append(clean_mtype)

    clean_cat = category.strip()
    if clean_cat:
        where.append("i.category = ?")
        params.append(clean_cat)

    if fav_only or fav_folder_id is not None:
        where.append("ufav.item_id IS NOT NULL")
    if fav_folder_id is not None:
        if int(fav_folder_id) == 0:
            where.append("ufav.folder_id IS NULL")
        else:
            where.append("ufav.folder_id = ?")
            params.append(int(fav_folder_id))

    if not include_hidden:
        where.append("COALESCE(uf.hidden, 0) = 0")

    for tok in _parse_search_tokens(q):
        neg = tok.startswith("-") and len(tok) > 1
        term = tok[1:] if neg else tok
        low = term.lower()
        like = f"%{low}%"
        if low.startswith("source:"):
            expr = "LOWER(i.source) LIKE ?"
            tparams: list[Any] = [f"%{low[7:]}%"]
        elif low.startswith("isbn:"):
            expr = "LOWER(i.isbn) LIKE ?"
            tparams = [f"%{low[5:]}%"]
        elif term.isdigit() and len(term) <= 18:
            expr = (
                "(i.source_id = ? OR i.gid = ? OR LOWER(i.title) LIKE ? "
                "OR LOWER(i.name) LIKE ? OR LOWER(i.isbn) LIKE ?)"
            )
            tparams = [term, int(term), like, like, like]
        elif ":" in term:
            expr = (
                "EXISTS (SELECT 1 FROM item_tags tq WHERE tq.item_id = i.id AND tq.full_tag LIKE ?)"
            )
            tparams = [like]
        else:
            expr = (
                "(LOWER(i.title) LIKE ? OR LOWER(i.alt_title) LIKE ? OR LOWER(i.name) LIKE ? "
                "OR LOWER(i.series) LIKE ? OR LOWER(i.artists_text) LIKE ? "
                "OR LOWER(i.publisher) LIKE ? OR LOWER(i.isbn) LIKE ? "
                "OR EXISTS (SELECT 1 FROM item_tags tq "
                "WHERE tq.item_id = i.id AND tq.full_tag LIKE ?))"
            )
            tparams = [like, like, like, like, like, like, like, like]
        where.append(f"NOT {expr}" if neg else expr)
        params.extend(tparams)

    for tag in include_tags or []:
        t = tag.strip().lower()
        if not t:
            continue
        where.append(
            "EXISTS (SELECT 1 FROM item_tags ti WHERE ti.item_id = i.id AND ti.full_tag = ?)"
        )
        params.append(t)

    for tag in exclude_tags or []:
        t = tag.strip().lower()
        if not t:
            continue
        where.append(
            "NOT EXISTS (SELECT 1 FROM item_tags te WHERE te.item_id = i.id AND te.full_tag = ?)"
        )
        params.append(t)

    return " AND ".join(where), params


def list_items(
    conn: sqlite3.Connection,
    *,
    library_id: int | None = None,
    series_id: int | None = None,
    media_type: str = "",
    category: str = "",
    q: str = "",
    include_tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    fav_only: bool = False,
    fav_folder_id: int | None = None,
    include_hidden: bool = False,
    sort: str = "posted_desc",
    limit: int = 50,
    offset: int = 0,
    user_id: int = 1,
    max_limit: int = 200,
) -> tuple[int, list[dict[str, Any]]]:
    where_sql, params = _build_items_where(
        library_id=library_id,
        series_id=series_id,
        media_type=media_type,
        category=category,
        q=q,
        include_tags=include_tags,
        exclude_tags=exclude_tags,
        fav_only=fav_only,
        fav_folder_id=fav_folder_id,
        include_hidden=include_hidden,
    )
    total = int(
        conn.execute(
            f"""
            SELECT COUNT(*)
            FROM items i
            LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
            LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
            WHERE {where_sql};
            """,
            [user_id, *params],
        ).fetchone()[0]
    )

    order_sql = _ITEM_SORT_SQL.get(sort, _ITEM_SORT_SQL["posted_desc"])
    lim = max(1, min(max(1, int(max_limit)), int(limit)))
    off = max(0, int(offset))

    rows = conn.execute(
        f"""
        SELECT
            i.id, i.library_id, i.series_id, i.rel_path, i.name, i.is_dir,
            i.media_type, i.size_bytes, i.title, i.alt_title, i.series,
            i.volume, i.number, i.category, i.publisher, i.isbn,
            i.language_iso, i.rtl, i.posted, i.rating, i.filecount,
            i.artists_text, i.sort_order,
            CASE WHEN ufav.item_id IS NOT NULL THEN 1 ELSE 0 END,
            COALESCE(uf.hidden, 0),
            CASE
                WHEN rp.page IS NOT NULL THEN rp.page
                WHEN COALESCE(uf.last_page, 0) > 0 THEN uf.last_page + 1
                ELSE 0
            END,
            COALESCE(rp.location, ''),
            COALESCE(rp.progress_pct, 0.0),
            COALESCE(rp.completed, 0),
            COALESCE(rp.updated_at, 0),
            ufav.folder_id,
            COALESCE(ff.name, '')
        FROM items i
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
        LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
        LEFT JOIN reading_progress rp ON rp.item_id = i.id AND rp.user_id = ?
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?;
        """,
        [user_id, user_id, user_id, *params, lim, off],
    ).fetchall()

    return total, [_row_to_item_summary(r) for r in rows]


def get_series_detail(
    conn: sqlite3.Connection, series_id: int, *, user_id: int = 1
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT
            id, library_id, slug, title, sort_title, alt_title,
            summary, publisher, status, cover_item_id, external_ids_json, updated_at
        FROM series
        WHERE id = ?;
        """,
        (series_id,),
    ).fetchone()
    if not row:
        return None
    _, items = list_items(
        conn,
        series_id=series_id,
        include_hidden=True,
        sort="order_asc",
        limit=2000,
        max_limit=2000,
        offset=0,
        user_id=user_id,
    )
    locks = [
        str(r[0])
        for r in conn.execute(
            "SELECT field_name FROM metadata_locks WHERE entity_type = 'series' AND entity_id = ?;",
            (series_id,),
        )
    ]
    return {
        "id": int(row[0]),
        "library_id": int(row[1]),
        "slug": str(row[2]),
        "title": str(row[3]),
        "sort_title": str(row[4] or ""),
        "alt_title": str(row[5] or ""),
        "summary": str(row[6] or ""),
        "publisher": str(row[7] or ""),
        "status": str(row[8] or ""),
        "cover_item_id": int(row[9]) if row[9] is not None else None,
        "external_ids": _safe_json_loads(row[10], {}),
        "updated_at": int(row[11]),
        "locked_fields": locks,
        "items": items,
    }


def get_item_detail(
    conn: sqlite3.Connection, item_id: int, *, user_id: int = 1
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT
            i.id, i.library_id, i.series_id, i.rel_path, i.name, i.is_dir,
            i.media_type, i.size_bytes, i.title, i.alt_title, i.series,
            i.volume, i.number, i.category, i.publisher, i.isbn,
            i.language_iso, i.rtl, i.posted, i.rating, i.filecount,
            i.artists_text, i.sort_order,
            CASE WHEN ufav.item_id IS NOT NULL THEN 1 ELSE 0 END,
            COALESCE(uf.hidden, 0),
            CASE
                WHEN rp.page IS NOT NULL THEN rp.page
                WHEN COALESCE(uf.last_page, 0) > 0 THEN uf.last_page + 1
                ELSE 0
            END,
            COALESCE(rp.location, ''),
            COALESCE(rp.progress_pct, 0.0),
            COALESCE(rp.completed, 0),
            COALESCE(rp.updated_at, 0),
            ufav.folder_id,
            COALESCE(ff.name, ''),
            i.summary, i.age_rating, i.source, i.source_id, i.urls_json, i.extra_json
        FROM items i
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
        LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
        LEFT JOIN reading_progress rp ON rp.item_id = i.id AND rp.user_id = ?
        WHERE i.id = ?;
        """,
        (user_id, user_id, user_id, item_id),
    ).fetchone()
    if not row:
        return None

    item = _row_to_item_summary(row[:32])
    item["summary"] = str(row[32] or "")
    item["age_rating"] = str(row[33] or "")
    item["source"] = str(row[34] or "")
    item["source_id"] = str(row[35] or "")
    item["urls"] = _safe_json_loads(row[36], [])
    item["extra"] = _safe_json_loads(row[37], {})
    item["tags"] = [
        {"ns": str(r[0]), "tag": str(r[1]), "full_tag": str(r[2])}
        for r in conn.execute(
            "SELECT ns, tag, full_tag FROM item_tags WHERE item_id = ? ORDER BY ns, tag;",
            (item_id,),
        )
    ]
    item["locked_fields"] = [
        str(r[0])
        for r in conn.execute(
            "SELECT field_name FROM metadata_locks WHERE entity_type = 'item' AND entity_id = ?;",
            (item_id,),
        )
    ]
    return item


def list_categories(
    conn: sqlite3.Connection,
    *,
    library_id: int | None = None,
) -> list[str]:
    where = ["category IS NOT NULL", "category != ''"]
    params: list[Any] = []
    if library_id is not None:
        where.append("library_id = ?")
        params.append(library_id)
    rows = conn.execute(
        f"SELECT DISTINCT category FROM items WHERE {' AND '.join(where)} ORDER BY category COLLATE NOCASE;",
        params,
    ).fetchall()
    return [str(r[0]) for r in rows]


def list_tags(
    conn: sqlite3.Connection,
    *,
    library_id: int | None = None,
    series_id: int | None = None,
    media_type: str = "",
    category: str = "",
    item_q: str = "",
    include_tags: list[str] | None = None,
    exclude_tags: list[str] | None = None,
    fav_only: bool = False,
    fav_folder_id: int | None = None,
    include_hidden: bool = False,
    ns: str = "",
    q: str = "",
    limit: int = 100,
    user_id: int = 1,
) -> list[dict[str, Any]]:
    item_where, params = _build_items_where(
        library_id=library_id,
        series_id=series_id,
        media_type=media_type,
        category=category,
        q=item_q,
        include_tags=include_tags,
        exclude_tags=exclude_tags,
        fav_only=fav_only,
        fav_folder_id=fav_folder_id,
        include_hidden=include_hidden,
    )
    where_parts = [item_where]
    if ns.strip():
        where_parts.append("t.ns = ?")
        params.append(ns.strip().lower())
    if q.strip():
        where_parts.append("t.full_tag LIKE ?")
        params.append(f"%{q.strip().lower()}%")

    lim = max(1, min(500, int(limit)))
    rows = conn.execute(
        f"""
        SELECT t.ns, t.tag, t.full_tag, COUNT(*) AS cnt
        FROM item_tags t
        JOIN items i ON i.id = t.item_id
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
        WHERE {" AND ".join(where_parts)}
        GROUP BY t.full_tag
        ORDER BY cnt DESC, t.full_tag ASC
        LIMIT ?;
        """,
        [user_id, *params, lim],
    ).fetchall()
    return [
        {"ns": str(r[0]), "tag": str(r[1]), "full_tag": str(r[2]), "count": int(r[3])} for r in rows
    ]


def _default_admin_user_id(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT id FROM users
        WHERE is_active = 1
        ORDER BY CASE WHEN role = 'admin' THEN 0 ELSE 1 END, id ASC
        LIMIT 1;
        """
    ).fetchone()
    return int(row[0]) if row else 1


def upsert_reading_progress(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    item_id: int,
    page: int = 0,
    total_pages: int = 0,
    location: str = "",
    progress_pct: float = 0.0,
    completed: bool = False,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT rel_path, fingerprint, filecount FROM items WHERE id = ?;",
        (item_id,),
    ).fetchone()
    if not row:
        return None
    rel_path = str(row[0])
    fingerprint = str(row[1] or "")
    tot = max(int(total_pages or 0), int(row[2] or 0))
    pg = max(0, int(page or 0))
    pct = max(0.0, min(100.0, float(progress_pct or 0.0)))
    if pct == 0.0 and tot > 0 and pg > 0:
        pct = min(100.0, round((pg / tot) * 100.0, 2))
    is_done = 1 if (completed or pct >= 99.5) else 0
    now = int(time.time())

    conn.execute(
        """
        INSERT INTO reading_progress (
            user_id, item_id, rel_path, page, total_pages, location,
            progress_pct, completed, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, item_id) DO UPDATE SET
            rel_path = excluded.rel_path,
            page = excluded.page,
            total_pages = MAX(reading_progress.total_pages, excluded.total_pages),
            location = excluded.location,
            progress_pct = excluded.progress_pct,
            completed = excluded.completed,
            updated_at = excluded.updated_at;
        """,
        (user_id, item_id, rel_path, pg, tot, location.strip(), pct, is_done, now),
    )

    # Mirror default admin reads into user_flags.last_page (0-based) for local Qt parity
    if user_id == _default_admin_user_id(conn):
        last_page_zero = max(0, pg - 1) if pg > 0 else 0
        conn.execute(
            """
            INSERT INTO user_flags (rel_path, favorite, hidden, last_page, fingerprint)
            VALUES (?, 0, 0, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                last_page = excluded.last_page,
                fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_flags.fingerprint);
            """,
            (rel_path, last_page_zero, fingerprint),
        )
    conn.commit()
    return {
        "user_id": user_id,
        "item_id": item_id,
        "page": pg,
        "total_pages": tot,
        "location": location.strip(),
        "progress_pct": pct,
        "completed": bool(is_done),
        "updated_at": now,
    }


def count_continue_reading(conn: sqlite3.Connection, *, user_id: int = 1) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*)
        FROM reading_progress rp
        JOIN items i ON i.id = rp.item_id
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        WHERE rp.user_id = ?
          AND rp.completed = 0
          AND COALESCE(uf.hidden, 0) = 0
          AND (rp.page > 0 OR rp.progress_pct > 0 OR rp.location != '');
        """,
        (user_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def list_continue_reading(
    conn: sqlite3.Connection, *, user_id: int = 1, limit: int = 20, offset: int = 0
) -> list[dict[str, Any]]:
    lim = max(1, min(100, int(limit)))
    off = max(0, int(offset))
    rows = conn.execute(
        """
        SELECT
            i.id, i.library_id, i.series_id, i.rel_path, i.name, i.is_dir,
            i.media_type, i.size_bytes, i.title, i.alt_title, i.series,
            i.volume, i.number, i.category, i.publisher, i.isbn,
            i.language_iso, i.rtl, i.posted, i.rating, i.filecount,
            i.artists_text, i.sort_order,
            CASE WHEN ufav.item_id IS NOT NULL THEN 1 ELSE 0 END,
            COALESCE(uf.hidden, 0),
            rp.page, rp.location, rp.progress_pct, rp.completed, rp.updated_at,
            ufav.folder_id,
            COALESCE(ff.name, '')
        FROM reading_progress rp
        JOIN items i ON i.id = rp.item_id
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
        LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
        WHERE rp.user_id = ?
          AND rp.completed = 0
          AND COALESCE(uf.hidden, 0) = 0
          AND (rp.page > 0 OR rp.progress_pct > 0 OR rp.location != '')
        ORDER BY rp.updated_at DESC
        LIMIT ? OFFSET ?;
        """,
        (user_id, user_id, user_id, lim, off),
    ).fetchall()
    return [_row_to_item_summary(r) for r in rows]


def list_favorite_folders(conn: sqlite3.Connection, *, user_id: int = 1) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT
            ff.id, ff.name, ff.sort_order, ff.created_at,
            (
                SELECT COUNT(*)
                FROM user_favorites uf
                JOIN items i ON i.id = uf.item_id
                WHERE uf.user_id = ff.user_id AND uf.folder_id = ff.id
            ) AS item_count
        FROM favorite_folders ff
        WHERE ff.user_id = ?
        ORDER BY ff.sort_order ASC, LOWER(ff.name) ASC, ff.id ASC;
        """,
        (user_id,),
    ).fetchall()
    total_favs = int(
        conn.execute(
            """
            SELECT COUNT(*)
            FROM user_favorites uf
            JOIN items i ON i.id = uf.item_id
            WHERE uf.user_id = ?;
            """,
            (user_id,),
        ).fetchone()[0]
    )
    unsorted_cnt = int(
        conn.execute(
            """
            SELECT COUNT(*)
            FROM user_favorites uf
            JOIN items i ON i.id = uf.item_id
            WHERE uf.user_id = ? AND uf.folder_id IS NULL;
            """,
            (user_id,),
        ).fetchone()[0]
    )
    return {
        "total_favorites": total_favs,
        "unsorted_count": unsorted_cnt,
        "folders": [
            {
                "id": int(r[0]),
                "name": str(r[1]),
                "sort_order": int(r[2] or 0),
                "created_at": int(r[3] or 0),
                "item_count": int(r[4] or 0),
            }
            for r in rows
        ],
    }


def create_favorite_folder(conn: sqlite3.Connection, *, user_id: int, name: str) -> dict[str, Any]:
    clean = " ".join(name.strip().split())
    if not clean:
        raise ValueError("Folder name cannot be empty")
    if len(clean) > 80:
        raise ValueError("Folder name must be 80 characters or fewer")
    exists = conn.execute(
        "SELECT id FROM favorite_folders WHERE user_id = ? AND LOWER(name) = LOWER(?);",
        (user_id, clean),
    ).fetchone()
    if exists:
        raise ValueError(f"Folder '{clean}' already exists")
    max_ord = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) FROM favorite_folders WHERE user_id = ?;",
        (user_id,),
    ).fetchone()[0]
    now = int(time.time())
    cur = conn.execute(
        """
        INSERT INTO favorite_folders (user_id, name, sort_order, created_at)
        VALUES (?, ?, ?, ?);
        """,
        (user_id, clean, int(max_ord) + 1, now),
    )
    conn.commit()
    return {
        "id": int(cur.lastrowid or 0),
        "name": clean,
        "sort_order": int(max_ord) + 1,
        "created_at": now,
        "item_count": 0,
    }


def rename_favorite_folder(
    conn: sqlite3.Connection, *, user_id: int, folder_id: int, name: str
) -> dict[str, Any] | None:
    clean = " ".join(name.strip().split())
    if not clean:
        raise ValueError("Folder name cannot be empty")
    if len(clean) > 80:
        raise ValueError("Folder name must be 80 characters or fewer")
    row = conn.execute(
        "SELECT id, sort_order, created_at FROM favorite_folders WHERE id = ? AND user_id = ?;",
        (folder_id, user_id),
    ).fetchone()
    if not row:
        return None
    dup = conn.execute(
        "SELECT id FROM favorite_folders WHERE user_id = ? AND LOWER(name) = LOWER(?) AND id != ?;",
        (user_id, clean, folder_id),
    ).fetchone()
    if dup:
        raise ValueError(f"Folder '{clean}' already exists")
    conn.execute(
        "UPDATE favorite_folders SET name = ? WHERE id = ? AND user_id = ?;",
        (clean, folder_id, user_id),
    )
    conn.commit()
    cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM user_favorites WHERE user_id = ? AND folder_id = ?;",
            (user_id, folder_id),
        ).fetchone()[0]
    )
    return {
        "id": int(row[0]),
        "name": clean,
        "sort_order": int(row[1] or 0),
        "created_at": int(row[2] or 0),
        "item_count": cnt,
    }


def delete_favorite_folder(conn: sqlite3.Connection, *, user_id: int, folder_id: int) -> bool:
    row = conn.execute(
        "SELECT id FROM favorite_folders WHERE id = ? AND user_id = ?;",
        (folder_id, user_id),
    ).fetchone()
    if not row:
        return False
    conn.execute(
        "UPDATE user_favorites SET folder_id = NULL WHERE user_id = ? AND folder_id = ?;",
        (user_id, folder_id),
    )
    conn.execute(
        "DELETE FROM favorite_folders WHERE id = ? AND user_id = ?;",
        (folder_id, user_id),
    )
    conn.commit()
    return True


def set_user_flag(
    conn: sqlite3.Connection,
    item_id: int,
    *,
    user_id: int = 1,
    favorite: bool | None = None,
    favorite_folder_id: int | None = None,
    hidden: bool | None = None,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT rel_path, fingerprint FROM items WHERE id = ?;", (item_id,)
    ).fetchone()
    if not row:
        return None
    rel_path, fp = str(row[0]), str(row[1] or "")
    cur_flag = conn.execute(
        "SELECT favorite, hidden, last_page FROM user_flags WHERE rel_path = ?;",
        (rel_path,),
    ).fetchone()
    cur_uf_fav = int(cur_flag[0]) if cur_flag else 0
    cur_hid = int(cur_flag[1]) if cur_flag else 0
    cur_lp = int(cur_flag[2]) if cur_flag else 0

    cur_fav_row = conn.execute(
        "SELECT folder_id FROM user_favorites WHERE user_id = ? AND item_id = ?;",
        (user_id, item_id),
    ).fetchone()
    res_fav = cur_fav_row is not None
    res_folder_id: int | None = (
        int(cur_fav_row[0]) if (cur_fav_row and cur_fav_row[0] is not None) else None
    )

    # Per-user favorite + single-folder assignment
    if favorite is not None or favorite_folder_id is not None:
        want_fav = (favorite is not False) if favorite_folder_id is not None else bool(favorite)
        if want_fav:
            target_fid: int | None
            if favorite_folder_id is None:
                target_fid = res_folder_id
            elif int(favorite_folder_id) > 0:
                frow = conn.execute(
                    "SELECT id FROM favorite_folders WHERE id = ? AND user_id = ?;",
                    (int(favorite_folder_id), user_id),
                ).fetchone()
                if not frow:
                    raise ValueError("Favorite folder not found")
                target_fid = int(frow[0])
            else:
                target_fid = None
            conn.execute(
                """
                INSERT INTO user_favorites (
                    user_id, item_id, folder_id, rel_path, fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, item_id) DO UPDATE SET
                    folder_id = excluded.folder_id,
                    rel_path = excluded.rel_path,
                    fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_favorites.fingerprint);
                """,
                (user_id, item_id, target_fid, rel_path, fp, int(time.time())),
            )
            res_fav = True
            res_folder_id = target_fid
        else:
            conn.execute(
                "DELETE FROM user_favorites WHERE user_id = ? AND item_id = ?;",
                (user_id, item_id),
            )
            res_fav = False
            res_folder_id = None

    new_hid = cur_hid if hidden is None else (1 if hidden else 0)
    mirror_admin_fav = user_id == _default_admin_user_id(conn) and (
        favorite is not None or favorite_folder_id is not None
    )
    new_uf_fav = (1 if res_fav else 0) if mirror_admin_fav else cur_uf_fav

    if hidden is not None or mirror_admin_fav:
        conn.execute(
            """
            INSERT INTO user_flags (rel_path, favorite, hidden, last_page, fingerprint)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                favorite = excluded.favorite,
                hidden = excluded.hidden,
                fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_flags.fingerprint);
            """,
            (rel_path, new_uf_fav, new_hid, cur_lp, fp),
        )

    conn.commit()
    folder_name = ""
    if res_fav and res_folder_id is not None:
        fn_row = conn.execute(
            "SELECT name FROM favorite_folders WHERE id = ? AND user_id = ?;",
            (res_folder_id, user_id),
        ).fetchone()
        if fn_row:
            folder_name = str(fn_row[0])

    return {
        "item_id": item_id,
        "favorite": res_fav,
        "favorite_folder_id": res_folder_id,
        "favorite_folder_name": folder_name,
        "hidden": bool(new_hid),
    }


def resolve_item_abs_path(
    conn: sqlite3.Connection,
    paths: AppPaths,
    libraries: tuple[LibraryConfig, ...],
    item_id: int,
) -> tuple[dict[str, Any] | None, str]:
    row = conn.execute(
        "SELECT id, rel_path, name, is_dir, media_type, title FROM items WHERE id = ?;",
        (item_id,),
    ).fetchone()
    if not row:
        return None, ""
    info = {
        "id": int(row[0]),
        "rel_path": str(row[1]),
        "name": str(row[2]),
        "is_dir": bool(row[3]),
        "media_type": str(row[4] or "comic"),
        "title": str(row[5] or row[2]),
    }
    return info, resolve_library_path(paths, info["rel_path"], libraries)


def ensure_item_thumb(
    conn: sqlite3.Connection,
    paths: AppPaths,
    libraries: tuple[LibraryConfig, ...],
    item_id: int,
) -> str | None:
    row = conn.execute("SELECT rel_path FROM items WHERE id = ?;", (item_id,)).fetchone()
    if not row:
        return None
    rel_path = str(row[0])
    cpath = get_thumb_cache_path(paths.thumb_cache_dir, rel_path)
    if os.path.isfile(cpath):
        return cpath
    abs_path = resolve_library_path(paths, rel_path, libraries)
    if not abs_path or not os.path.exists(abs_path):
        return None
    if generate_cover_thumbnail(abs_path, cpath, force=False) and os.path.isfile(cpath):
        return cpath
    return None
