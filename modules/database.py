"""SQLite database initialization, non-destructive migrations, and read-only DB helpers."""

import contextlib
import json
import os
import sqlite3
from pathlib import Path


def open_master_ro(db_path: str) -> sqlite3.Connection:
    abs_path = os.path.abspath(db_path)
    wal_exists = os.path.exists(abs_path + "-wal")
    shm_exists = os.path.exists(abs_path + "-shm")

    # Opening writable DBs RW with query_only=ON blocks all SQL writes while
    # allowing SQLite to safely read live WAL frames and unlink -wal/-shm on close().
    if os.access(abs_path, os.W_OK) and os.access(os.path.dirname(abs_path) or ".", os.W_OK):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(abs_path, timeout=30.0)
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
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;")
        return conn
    except sqlite3.OperationalError:
        conn = sqlite3.connect(abs_path, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA query_only = ON;")
        return conn


def init_local_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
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

        CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);
        CREATE INDEX IF NOT EXISTS idx_items_gid ON items(gid);
        CREATE INDEX IF NOT EXISTS idx_items_posted ON items(posted DESC);
        CREATE INDEX IF NOT EXISTS idx_item_tags_full ON item_tags(full_tag, item_id);
        CREATE INDEX IF NOT EXISTS idx_item_tags_ns_full ON item_tags(ns, full_tag, item_id);
    """)

    # Non-destructive column migrations for older local_library.sqlite files
    item_cols = {r[1] for r in conn.execute("PRAGMA table_info(items);")}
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
    ]
    for col, col_def in item_migrations:
        if col not in item_cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {col} {col_def};")

    flag_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_flags);")}
    if "last_page" not in flag_cols:
        conn.execute("ALTER TABLE user_flags ADD COLUMN last_page INTEGER NOT NULL DEFAULT 0;")
    if "fingerprint" not in flag_cols:
        conn.execute("ALTER TABLE user_flags ADD COLUMN fingerprint TEXT DEFAULT '';")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_source_id ON items(source_id);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_fp ON items(fingerprint);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_flags_fp ON user_flags(fingerprint);")

    # Backfill source-agnostic fields from legacy EH columns if present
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
                            f"https://e-hentai.org/g/{gid}/{tok}/",
                            f"https://exhentai.org/g/{gid}/{tok}/",
                        ]
                    ),
                    iid,
                )
                for iid, gid, tok in legacy_urls
            ],
        )

    conn.commit()
    return conn
