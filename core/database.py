"""SQLite database initialization, non-destructive migrations, favorites/flags, and read-only DB helpers."""

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def open_master_ro(db_path: str) -> sqlite3.Connection:
    abs_path = os.path.abspath(db_path)
    if not os.path.isfile(abs_path):
        raise FileNotFoundError(f"Database file not found: {abs_path}")

    wal_exists = os.path.exists(abs_path + "-wal")
    shm_exists = os.path.exists(abs_path + "-shm")

    # Opening writable DBs RW with query_only=ON blocks all SQL writes while
    # allowing SQLite to safely read live WAL frames and unlink -wal/-shm on close().
    if os.access(abs_path, os.W_OK) and os.access(os.path.dirname(abs_path) or ".", os.W_OK):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(abs_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;")
            return conn
        except sqlite3.OperationalError:
            if conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()

    # Fallback for read-only files/mounts: use immutable=1 only if no live WAL/SHM exists
    suffix = "?mode=ro" if (wal_exists or shm_exists) else "?mode=ro&immutable=1"
    uri = Path(abs_path).as_uri() + suffix
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;")
        return conn
    except sqlite3.OperationalError:
        conn = sqlite3.connect(abs_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA query_only = ON;")
        return conn


def get_default_user_id(conn: sqlite3.Connection) -> int:
    """Returns the primary local user ID (preserving favorites/progress from existing DBs)."""
    with contextlib.suppress(sqlite3.Error):
        row = conn.execute(
            """
            SELECT id FROM users
            WHERE is_active = 1
            ORDER BY CASE WHEN role = 'admin' THEN 0 ELSE 1 END, id ASC
            LIMIT 1;
            """
        ).fetchone()
        if row:
            return int(row["id"])
    return 1


def init_local_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            is_dir INTEGER NOT NULL DEFAULT 0,
            mtime_ns INTEGER NOT NULL DEFAULT 0,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            fingerprint TEXT DEFAULT '',
            source TEXT DEFAULT '',
            source_id TEXT DEFAULT '',
            gid INTEGER,
            token TEXT DEFAULT '',
            title TEXT DEFAULT '',
            alt_title TEXT DEFAULT '',
            title_jpn TEXT DEFAULT '',
            series TEXT DEFAULT '',
            volume TEXT DEFAULT '',
            number TEXT DEFAULT '',
            category TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            language_iso TEXT DEFAULT '',
            rtl INTEGER,
            age_rating TEXT DEFAULT '',
            posted INTEGER DEFAULT 0,
            rating REAL DEFAULT 0.0,
            filecount INTEGER DEFAULT 0,
            artists_text TEXT DEFAULT '',
            urls_json TEXT DEFAULT '[]',
            extra_json TEXT DEFAULT '{}',
            info_hash TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS item_tags (
            item_id INTEGER NOT NULL,
            ns TEXT NOT NULL,
            tag TEXT NOT NULL,
            full_tag TEXT NOT NULL,
            PRIMARY KEY (item_id, full_tag)
        );

        CREATE TABLE IF NOT EXISTS user_flags (
            rel_path TEXT PRIMARY KEY,
            favorite INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0,
            last_page INTEGER NOT NULL DEFAULT 0,
            fingerprint TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS libraries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            root_dir TEXT NOT NULL,
            lib_type TEXT NOT NULL DEFAULT 'gallery',
            series_mode TEXT NOT NULL DEFAULT 'auto',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_scanned INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS series (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            library_id INTEGER NOT NULL,
            slug TEXT NOT NULL,
            title TEXT NOT NULL,
            sort_title TEXT DEFAULT '',
            alt_title TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            publisher TEXT DEFAULT '',
            status TEXT DEFAULT '',
            cover_item_id INTEGER,
            external_ids_json TEXT DEFAULT '{}',
            updated_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(library_id, slug)
        );

        CREATE TABLE IF NOT EXISTS reading_progress (
            user_id INTEGER NOT NULL DEFAULT 1,
            item_id INTEGER NOT NULL,
            rel_path TEXT NOT NULL DEFAULT '',
            page INTEGER NOT NULL DEFAULT 0,
            total_pages INTEGER NOT NULL DEFAULT 0,
            location TEXT DEFAULT '',
            progress_pct REAL NOT NULL DEFAULT 0.0,
            completed INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, item_id)
        );

        CREATE TABLE IF NOT EXISTS metadata_locks (
            entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            field_name TEXT NOT NULL,
            locked_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (entity_type, entity_id, field_name)
        );

        CREATE TABLE IF NOT EXISTS metadata_cache (
            provider TEXT NOT NULL,
            cache_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            fetched_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (provider, cache_key)
        );

        CREATE TABLE IF NOT EXISTS favorite_folders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, name COLLATE NOCASE)
        );

        CREATE TABLE IF NOT EXISTS user_favorites (
            user_id INTEGER NOT NULL DEFAULT 1,
            item_id INTEGER NOT NULL,
            folder_id INTEGER,
            rel_path TEXT NOT NULL DEFAULT '',
            fingerprint TEXT DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, item_id)
        );

        CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);
        CREATE INDEX IF NOT EXISTS idx_items_gid ON items(gid);
        CREATE INDEX IF NOT EXISTS idx_items_posted ON items(posted DESC);
        CREATE INDEX IF NOT EXISTS idx_item_tags_full ON item_tags(full_tag, item_id);
        CREATE INDEX IF NOT EXISTS idx_item_tags_ns_full ON item_tags(ns, full_tag, item_id);
    """)

    # Non-destructive column migrations for older local_library.sqlite files
    item_cols = {r["name"] for r in conn.execute("PRAGMA table_info(items);")}
    item_migrations = [
        ("token", "TEXT DEFAULT ''"),
        ("fingerprint", "TEXT DEFAULT ''"),
        ("source", "TEXT DEFAULT ''"),
        ("source_id", "TEXT DEFAULT ''"),
        ("alt_title", "TEXT DEFAULT ''"),
        ("series", "TEXT DEFAULT ''"),
        ("volume", "TEXT DEFAULT ''"),
        ("number", "TEXT DEFAULT ''"),
        ("summary", "TEXT DEFAULT ''"),
        ("language_iso", "TEXT DEFAULT ''"),
        ("rtl", "INTEGER"),
        ("age_rating", "TEXT DEFAULT ''"),
        ("urls_json", "TEXT DEFAULT '[]'"),
        ("extra_json", "TEXT DEFAULT '{}'"),
        ("library_id", "INTEGER NOT NULL DEFAULT 1"),
        ("series_id", "INTEGER"),
        ("media_type", "TEXT NOT NULL DEFAULT 'comic'"),
        ("publisher", "TEXT DEFAULT ''"),
        ("isbn", "TEXT DEFAULT ''"),
        ("sort_order", "REAL DEFAULT 0.0"),
    ]
    for col, col_def in item_migrations:
        if col not in item_cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {col} {col_def};")

    lib_cols = {r["name"] for r in conn.execute("PRAGMA table_info(libraries);")}
    if "external_providers_json" not in lib_cols:
        conn.execute(
            "ALTER TABLE libraries ADD COLUMN external_providers_json TEXT NOT NULL DEFAULT '[]';"
        )

    flag_cols = {r["name"] for r in conn.execute("PRAGMA table_info(user_flags);")}
    if "last_page" not in flag_cols:
        conn.execute("ALTER TABLE user_flags ADD COLUMN last_page INTEGER NOT NULL DEFAULT 0;")
    if "fingerprint" not in flag_cols:
        conn.execute("ALTER TABLE user_flags ADD COLUMN fingerprint TEXT DEFAULT '';")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_source_id ON items(source_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_fp ON items(fingerprint);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_library ON items(library_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_series ON items(series_id, sort_order);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_media_type ON items(media_type);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_series_library ON series(library_id, sort_title);")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reading_progress_updated ON reading_progress(user_id, updated_at DESC);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reading_progress_item ON reading_progress(item_id);"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_flags_fp ON user_flags(fingerprint);")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fav_folders_user ON favorite_folders(user_id, sort_order, name);"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_favorites_folder ON user_favorites(user_id, folder_id);"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_favorites_item ON user_favorites(item_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_favorites_fp ON user_favorites(fingerprint);")

    # One-time backfill of source-agnostic fields from legacy EH columns
    eh_mig_row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migrated_legacy_eh_v1';"
    ).fetchone()
    if eh_mig_row is None:
        conn.execute(
            """
            UPDATE items
            SET source = 'ehentai', source_id = CAST(gid AS TEXT)
            WHERE (source IS NULL OR source = '') AND gid IS NOT NULL;
            """
        )
        conn.execute(
            """
            UPDATE items
            SET alt_title = title_jpn
            WHERE (alt_title IS NULL OR alt_title = '') AND title_jpn IS NOT NULL AND title_jpn != '';
            """
        )
        legacy_urls = conn.execute(
            """
            SELECT id, gid, token FROM items
            WHERE (urls_json IS NULL OR urls_json = '' OR urls_json = '[]')
              AND gid IS NOT NULL AND token IS NOT NULL AND token != '';
            """
        ).fetchall()
        if legacy_urls:
            conn.executemany(
                "UPDATE items SET urls_json = ? WHERE id = ?;",
                [
                    (
                        json.dumps(
                            [
                                f"https://e-hentai.org/g/{r['gid']}/{r['token']}/",
                                f"https://exhentai.org/g/{r['gid']}/{r['token']}/",
                            ]
                        ),
                        r["id"],
                    )
                    for r in legacy_urls
                ],
            )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('migrated_legacy_eh_v1', '1');"
        )

    # One-time migration of legacy user_flags.favorite rows into user_favorites
    mig_row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'migrated_user_favorites_v1';"
    ).fetchone()
    if mig_row is None:
        default_uid = get_default_user_id(conn)
        now_ts = int(time.time())
        conn.execute(
            """
            INSERT OR IGNORE INTO user_favorites (
                user_id, item_id, folder_id, rel_path, fingerprint, created_at
            )
            SELECT
                ?, i.id, NULL, i.rel_path,
                COALESCE(NULLIF(i.fingerprint, ''), uf.fingerprint, ''),
                ?
            FROM items i
            JOIN user_flags uf ON uf.rel_path = i.rel_path
            WHERE uf.favorite = 1;
            """,
            (default_uid, now_ts),
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('migrated_user_favorites_v1', '1');"
        )

    conn.commit()
    return conn


def sync_libraries_table(conn: sqlite3.Connection, libraries: Iterable[Any]) -> dict[str, int]:
    """Upserts configured LibraryConfig objects, disables removed slugs, and returns {slug: id}."""
    mapping: dict[str, int] = {}
    configured_slugs: list[str] = []
    for lib in libraries:
        configured_slugs.append(lib.slug)
        ext_json = json.dumps(list(getattr(lib, "external_providers", ())), ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO libraries (
                slug, name, root_dir, lib_type, series_mode, enabled, external_providers_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                name = excluded.name,
                root_dir = excluded.root_dir,
                lib_type = excluded.lib_type,
                series_mode = excluded.series_mode,
                enabled = excluded.enabled,
                external_providers_json = excluded.external_providers_json;
            """,
            (
                lib.slug,
                lib.name,
                lib.root_dir,
                lib.lib_type,
                lib.series_mode,
                1 if lib.enabled else 0,
                ext_json,
            ),
        )
        row = conn.execute("SELECT id FROM libraries WHERE slug = ?;", (lib.slug,)).fetchone()
        if row:
            mapping[lib.slug] = int(row["id"])

    if configured_slugs:
        qm = ",".join("?" for _ in configured_slugs)
        conn.execute(
            f"UPDATE libraries SET enabled = 0 WHERE slug NOT IN ({qm}) AND enabled != 0;",
            configured_slugs,
        )
    else:
        conn.execute("UPDATE libraries SET enabled = 0 WHERE enabled != 0;")

    conn.commit()
    return mapping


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
    total_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM user_favorites uf
        JOIN items i ON i.id = uf.item_id
        WHERE uf.user_id = ?;
        """,
        (user_id,),
    ).fetchone()
    unsorted_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM user_favorites uf
        JOIN items i ON i.id = uf.item_id
        WHERE uf.user_id = ? AND uf.folder_id IS NULL;
        """,
        (user_id,),
    ).fetchone()
    return {
        "total_favorites": int(total_row["cnt"]) if total_row else 0,
        "unsorted_count": int(unsorted_row["cnt"]) if unsorted_row else 0,
        "folders": [
            {
                "id": int(r["id"]),
                "name": str(r["name"]),
                "sort_order": int(r["sort_order"] or 0),
                "created_at": int(r["created_at"] or 0),
                "item_count": int(r["item_count"] or 0),
            }
            for r in rows
        ],
    }


def create_favorite_folder(
    conn: sqlite3.Connection, *, user_id: int = 1, name: str
) -> dict[str, Any]:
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
    max_row = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS max_ord FROM favorite_folders WHERE user_id = ?;",
        (user_id,),
    ).fetchone()
    next_ord = int(max_row["max_ord"]) + 1 if max_row else 1
    now = int(time.time())
    cur = conn.execute(
        """
        INSERT INTO favorite_folders (user_id, name, sort_order, created_at)
        VALUES (?, ?, ?, ?);
        """,
        (user_id, clean, next_ord, now),
    )
    conn.commit()
    return {
        "id": int(cur.lastrowid or 0),
        "name": clean,
        "sort_order": next_ord,
        "created_at": now,
        "item_count": 0,
    }


def rename_favorite_folder(
    conn: sqlite3.Connection, *, user_id: int = 1, folder_id: int, name: str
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
    cnt_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM user_favorites uf
        JOIN items i ON i.id = uf.item_id
        WHERE uf.user_id = ? AND uf.folder_id = ?;
        """,
        (user_id, folder_id),
    ).fetchone()
    return {
        "id": int(row["id"]),
        "name": clean,
        "sort_order": int(row["sort_order"] or 0),
        "created_at": int(row["created_at"] or 0),
        "item_count": int(cnt_row["cnt"]) if cnt_row else 0,
    }


def delete_favorite_folder(conn: sqlite3.Connection, *, user_id: int = 1, folder_id: int) -> bool:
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
    rel_path = str(row["rel_path"])
    fp = str(row["fingerprint"] or "")
    cur_flag = conn.execute(
        "SELECT favorite, hidden, last_page FROM user_flags WHERE rel_path = ?;",
        (rel_path,),
    ).fetchone()
    cur_uf_fav = int(cur_flag["favorite"]) if cur_flag else 0
    cur_hid = int(cur_flag["hidden"]) if cur_flag else 0
    cur_lp = int(cur_flag["last_page"]) if cur_flag else 0

    cur_fav_row = conn.execute(
        "SELECT folder_id FROM user_favorites WHERE user_id = ? AND item_id = ?;",
        (user_id, item_id),
    ).fetchone()
    res_fav = cur_fav_row is not None
    res_folder_id: int | None = (
        int(cur_fav_row["folder_id"])
        if (cur_fav_row and cur_fav_row["folder_id"] is not None)
        else None
    )

    # Favorite + single-folder assignment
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
                target_fid = int(frow["id"])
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
    mirror_fav = user_id == get_default_user_id(conn) and (
        favorite is not None or favorite_folder_id is not None
    )
    new_uf_fav = (1 if res_fav else 0) if mirror_fav else cur_uf_fav

    if hidden is not None or mirror_fav:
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
            folder_name = str(fn_row["name"])

    return {
        "item_id": item_id,
        "favorite": res_fav,
        "favorite_folder_id": res_folder_id,
        "favorite_folder_name": folder_name,
        "hidden": bool(new_hid),
    }
