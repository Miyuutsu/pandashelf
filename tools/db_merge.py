"""Parameterized merger for external SQLite databases and MySQL .sql dumps into eh_database.sqlite."""

import ast
import contextlib
import os
import sqlite3
from collections.abc import Iterator
from typing import Any

from modules.config import AppPaths

_SUPPORTED_TABLES = {"gallery", "tag", "gid_tid", "thumbnail", "torrent"}


def _iter_mysql_tuples(
    first_chunk: str, file_iter: Iterator[str], expected_cols: int
) -> Iterator[tuple[Any, ...]]:
    buf = first_chunk
    pos = 0
    n = len(buf)

    while True:
        while True:
            while pos < n and buf[pos] not in "(;":
                pos += 1
            if pos < n:
                break
            nxt = next(file_iter, None)
            if nxt is None:
                return
            buf, pos, n = nxt, 0, len(nxt)

        if buf[pos] == ";":
            return

        pos += 1
        row: list[Any] = []
        while True:
            while True:
                while pos < n and buf[pos] in " \t\r\n":
                    pos += 1
                if pos < n:
                    break
                nxt = next(file_iter, None)
                if nxt is None:
                    return
                buf, pos, n = nxt, 0, len(nxt)

            if buf[pos] == "'":
                pos += 1
                chars: list[str] = []
                while True:
                    start = pos
                    while pos < n and buf[pos] not in "'\\":
                        pos += 1
                    if pos > start:
                        chars.append(buf[start:pos])
                    if pos >= n:
                        nxt = next(file_iter, None)
                        if nxt is None:
                            break
                        buf, pos, n = nxt, 0, len(nxt)
                        continue
                    if buf[pos] == "'":
                        pos += 1
                        if pos < n and buf[pos] == "'":
                            chars.append("'")
                            pos += 1
                        else:
                            break
                    elif buf[pos] == "\\":
                        pos += 1
                        if pos >= n:
                            nxt = next(file_iter, None)
                            if nxt is None:
                                break
                            buf, pos, n = nxt, 0, len(nxt)
                        esc = buf[pos]
                        chars.append({"n": "\n", "r": "\r", "t": "\t", "0": "\0"}.get(esc, esc))
                        pos += 1
                row.append("".join(chars))
            else:
                start = pos
                while pos < n and buf[pos] not in ",)":
                    pos += 1
                tok = buf[start:pos].strip()
                if tok in ("NULL", ""):
                    row.append(None)
                elif tok.startswith("b'") and tok.endswith("'"):
                    inner = tok[2:-1]
                    row.append(int(inner, 2) if inner else 0)
                else:
                    try:
                        row.append(float(tok) if "." in tok else int(tok))
                    except ValueError:
                        row.append(tok)

            while True:
                while pos < n and buf[pos] not in ",)":
                    pos += 1
                if pos < n:
                    break
                nxt = next(file_iter, None)
                if nxt is None:
                    return
                buf, pos, n = nxt, 0, len(nxt)

            if buf[pos] == ",":
                pos += 1
            elif buf[pos] == ")":
                pos += 1
                break

        if len(row) == expected_cols:
            yield tuple(row)


def _upsert_sql_for_table(table: str, cols: list[str]) -> str | None:
    if not cols:
        return None
    col_list = ", ".join(f"`{c}`" for c in cols)
    ph = ", ".join("?" for _ in cols)
    if table == "gallery":
        if "gid" not in cols:
            return None
        updates = [
            f"`{c}` = CASE WHEN gallery.`{c}` IS NULL OR gallery.`{c}` = '' THEN excluded.`{c}` ELSE gallery.`{c}` END"
            for c in cols
            if c != "gid"
        ]
        if not updates:
            return f"INSERT OR IGNORE INTO gallery ({col_list}) VALUES ({ph})"
        return f"INSERT INTO gallery ({col_list}) VALUES ({ph}) ON CONFLICT(gid) DO UPDATE SET {', '.join(updates)}"
    if table in ("tag", "gid_tid"):
        return f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({ph})"
    if table == "thumbnail":
        if "id" not in cols:
            return None
        updates = [
            (
                f"`{c}` = COALESCE(NULLIF(thumbnail.`{c}`, ''), excluded.`{c}`)"
                if c == "thumb"
                else f"`{c}` = COALESCE(thumbnail.`{c}`, excluded.`{c}`)"
            )
            for c in cols
            if c != "id"
        ]
        if not updates:
            return f"INSERT OR IGNORE INTO thumbnail ({col_list}) VALUES ({ph})"
        return f"INSERT INTO thumbnail ({col_list}) VALUES ({ph}) ON CONFLICT(id) DO UPDATE SET {', '.join(updates)}"
    if table == "torrent":
        if not {"gid", "hash"}.issubset(cols):
            return None
        updates = [
            (
                f"`{c}` = COALESCE(NULLIF(torrent.`{c}`, ''), excluded.`{c}`)"
                if c == "name"
                else f"`{c}` = COALESCE(torrent.`{c}`, excluded.`{c}`)"
            )
            for c in cols
            if c not in ("gid", "hash")
        ]
        if not updates:
            return f"INSERT OR IGNORE INTO torrent ({col_list}) VALUES ({ph})"
        return f"INSERT INTO torrent ({col_list}) VALUES ({ph}) ON CONFLICT(gid, hash) DO UPDATE SET {', '.join(updates)}"
    return None


def _ensure_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS gallery (
            gid INTEGER PRIMARY KEY NOT NULL, token TEXT, archiver_key TEXT, title TEXT,
            title_jpn TEXT, posted INTEGER, uploader TEXT, category TEXT, rating FLOAT,
            thumb TEXT, thumbnail_id INTEGER, filesize INTEGER, filecount INTEGER,
            torrentcount INTEGER, torrents TEXT, artist TEXT, `group` TEXT, parody TEXT,
            `character` TEXT, female TEXT, male TEXT, language TEXT, mixed TEXT, other TEXT,
            cosplayer TEXT, rest TEXT, root_gid INTEGER, parent_gid INTEGER, parent_key TEXT,
            first_gid INTEGER, first_key TEXT, current_gid INTEGER, current_key TEXT,
            expunged INTEGER, disowned INTEGER, removed INTEGER, replaced INTEGER,
            bytorrent INTEGER, dumped INTEGER
        );
        CREATE TABLE IF NOT EXISTS tag (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE IF NOT EXISTS gid_tid (gid INTEGER, tid INTEGER, UNIQUE(gid, tid));
        CREATE TABLE IF NOT EXISTS torrent (
            id INTEGER, gid INTEGER, name TEXT, hash TEXT, added INTEGER,
            tsize INTEGER, fsize INTEGER, addedstr TEXT, fsizestr TEXT,
            uploader TEXT, expunged INTEGER, UNIQUE(gid, hash)
        );
        CREATE TABLE IF NOT EXISTS thumbnail (
            id INTEGER PRIMARY KEY, thumb TEXT, ph0 INTEGER, ph1 INTEGER,
            ph2 INTEGER, ph3 INTEGER, bitcount INTEGER
        );
    """)
    existing = {r[1] for r in cur.execute("PRAGMA table_info(gallery);")}
    for col, ctype in (
        ("archiver_key", "TEXT"),
        ("thumbnail_id", "INTEGER"),
        ("root_gid", "INTEGER"),
        ("replaced", "INTEGER"),
        ("bytorrent", "INTEGER"),
    ):
        if col not in existing:
            cur.execute(f"ALTER TABLE gallery ADD COLUMN `{col}` {ctype};")
    conn.commit()


def _merge_sqlite_source(conn: sqlite3.Connection, src_path: str, out_db: str) -> None:
    abs_src = os.path.abspath(src_path)
    if not os.path.isfile(abs_src):
        print(f"[SKIP] SQLite source not found: {src_path}")
        return
    if os.path.realpath(abs_src) == os.path.realpath(out_db):
        print(f"[SKIP] Refusing to merge output DB into itself: {src_path}")
        return
    print(f"[*] Merging SQLite source: {src_path}")
    cur = conn.cursor()
    cur.execute("ATTACH DATABASE ? AS src_db;", (abs_src,))
    try:
        src_tables = {
            r[0] for r in cur.execute("SELECT name FROM src_db.sqlite_master WHERE type = 'table';")
        }
        dst_gal_cols = {r[1] for r in cur.execute("PRAGMA main.table_info(gallery);")}

        if "gallery" in src_tables:
            src_gal_cols = [
                r[1]
                for r in cur.execute("PRAGMA src_db.table_info(gallery);")
                if r[1] in dst_gal_cols
            ]
            if "gid" in src_gal_cols:
                col_sql = ", ".join(f"`{c}`" for c in src_gal_cols)
                updates = [
                    f"`{c}` = CASE WHEN main.gallery.`{c}` IS NULL OR main.gallery.`{c}` = '' THEN excluded.`{c}` ELSE main.gallery.`{c}` END"
                    for c in src_gal_cols
                    if c != "gid"
                ]
                if updates:
                    cur.execute(
                        f"INSERT INTO main.gallery ({col_sql}) SELECT {col_sql} FROM src_db.gallery "
                        f"WHERE gid IS NOT NULL ON CONFLICT(gid) DO UPDATE SET {', '.join(updates)};"
                    )
                else:
                    cur.execute(
                        f"INSERT OR IGNORE INTO main.gallery ({col_sql}) SELECT {col_sql} FROM src_db.gallery "
                        "WHERE gid IS NOT NULL;"
                    )
        if "tag" in src_tables:
            cur.execute("CREATE INDEX IF NOT EXISTS tag_name ON main.tag(name);")
            cur.execute(
                """
                INSERT INTO main.tag (name)
                SELECT DISTINCT st.name
                FROM src_db.tag st
                WHERE st.name IS NOT NULL AND st.name != ''
                  AND NOT EXISTS (SELECT 1 FROM main.tag mt WHERE mt.name = st.name);
                """
            )
        if "gid_tid" in src_tables:
            if "tag" in src_tables:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO main.gid_tid (gid, tid)
                    SELECT sgt.gid, (SELECT mt.id FROM main.tag mt WHERE mt.name = st.name LIMIT 1)
                    FROM src_db.gid_tid sgt
                    JOIN src_db.tag st ON st.id = sgt.tid
                    WHERE st.name IS NOT NULL AND st.name != ''
                      AND EXISTS (SELECT 1 FROM main.tag mt WHERE mt.name = st.name);
                    """
                )
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO main.gid_tid (gid, tid) SELECT gid, tid FROM src_db.gid_tid;"
                )
        if "torrent" in src_tables:
            dst_t_cols = {r[1] for r in cur.execute("PRAGMA main.table_info(torrent);")}
            src_t_cols = [
                r[1]
                for r in cur.execute("PRAGMA src_db.table_info(torrent);")
                if r[1] in dst_t_cols
            ]
            if {"gid", "hash"} <= set(src_t_cols):
                col_sql = ", ".join(f"`{c}`" for c in src_t_cols)
                t_updates = [
                    (
                        f"`{c}` = COALESCE(NULLIF(main.torrent.`{c}`, ''), excluded.`{c}`)"
                        if c == "name"
                        else f"`{c}` = COALESCE(main.torrent.`{c}`, excluded.`{c}`)"
                    )
                    for c in src_t_cols
                    if c not in ("gid", "hash")
                ]
                if t_updates:
                    cur.execute(
                        f"INSERT INTO main.torrent ({col_sql}) SELECT {col_sql} FROM src_db.torrent "
                        f"WHERE gid IS NOT NULL ON CONFLICT(gid, hash) DO UPDATE SET {', '.join(t_updates)};"
                    )
                else:
                    cur.execute(
                        f"INSERT OR IGNORE INTO main.torrent ({col_sql}) SELECT {col_sql} FROM src_db.torrent WHERE gid IS NOT NULL;"
                    )
        if "thumbnail" in src_tables:
            dst_th_cols = {r[1] for r in cur.execute("PRAGMA main.table_info(thumbnail);")}
            src_th_cols = [
                r[1]
                for r in cur.execute("PRAGMA src_db.table_info(thumbnail);")
                if r[1] in dst_th_cols
            ]
            if "id" in src_th_cols:
                col_sql = ", ".join(f"`{c}`" for c in src_th_cols)
                th_updates = [
                    (
                        f"`{c}` = COALESCE(NULLIF(main.thumbnail.`{c}`, ''), excluded.`{c}`)"
                        if c == "thumb"
                        else f"`{c}` = COALESCE(main.thumbnail.`{c}`, excluded.`{c}`)"
                    )
                    for c in src_th_cols
                    if c != "id"
                ]
                if th_updates:
                    cur.execute(
                        f"INSERT INTO main.thumbnail ({col_sql}) SELECT {col_sql} FROM src_db.thumbnail "
                        f"WHERE id IS NOT NULL ON CONFLICT(id) DO UPDATE SET {', '.join(th_updates)};"
                    )
                else:
                    cur.execute(
                        f"INSERT OR IGNORE INTO main.thumbnail ({col_sql}) SELECT {col_sql} FROM src_db.thumbnail WHERE id IS NOT NULL;"
                    )

        conn.commit()
    finally:
        with contextlib.suppress(sqlite3.Error):
            cur.execute("DETACH DATABASE src_db;")


def _stream_sql_dump(conn: sqlite3.Connection, sql_path: str) -> None:
    if not os.path.isfile(sql_path):
        print(f"[SKIP] SQL dump not found: {sql_path}")
        return
    print(f"[*] Streaming SQL dump: {sql_path}")
    cur = conn.cursor()
    table_cols_cache: dict[str, list[str]] = {}
    warned_tables: set[str] = set()
    row_counter = 0
    with open(sql_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.startswith("INSERT INTO"):
                continue
            parts = line.split("`")
            table = parts[1] if len(parts) > 1 else None
            val_idx = line.find("VALUES")
            if not table or table not in _SUPPORTED_TABLES or val_idx == -1:
                continue

            if table not in table_cols_cache:
                table_cols_cache[table] = [
                    str(r[1]) for r in cur.execute(f"PRAGMA table_info(`{table}`);")
                ]
            target_cols = table_cols_cache[table]
            target_col_set = set(target_cols)

            hdr = line[:val_idx]
            c_start, c_end = hdr.find("("), hdr.find(")")
            inferred_cols = False
            if c_start != -1 and c_end != -1 and c_end > c_start:
                raw_cols = [c.strip(" `") for c in hdr[c_start + 1 : c_end].split(",")]
                expected_tuple_len = len(raw_cols)
                valid_pairs = [(i, c) for i, c in enumerate(raw_cols) if c in target_col_set]
                keep_indices = [i for i, _ in valid_pairs]
                cols = [c for _, c in valid_pairs]
            else:
                cols = target_cols
                expected_tuple_len = len(target_cols)
                keep_indices = list(range(expected_tuple_len))
                inferred_cols = True

            sql = _upsert_sql_for_table(table, cols) if cols else None
            if not sql:
                continue
            need_project = len(keep_indices) != expected_tuple_len
            batch: list[tuple[Any, ...]] = []
            stmt_rows = 0
            for row in _iter_mysql_tuples(line[val_idx + 6 :], f, expected_tuple_len):
                batch.append(tuple(row[i] for i in keep_indices) if need_project else row)
                stmt_rows += 1
                row_counter += 1
                if len(batch) >= 10000:
                    cur.executemany(sql, batch)
                    batch.clear()
                    print(f"    ({table}) {row_counter:,} rows...", end="\r")
            if batch:
                cur.executemany(sql, batch)
            if inferred_cols and stmt_rows == 0 and table not in warned_tables:
                warned_tables.add(table)
                print(
                    f"\n[WARN] {os.path.basename(sql_path)}: INSERT INTO `{table}` has no column "
                    f"list and did not match target schema ({len(cols)} cols) — rows skipped."
                )
    conn.commit()
    print(f"    Finished {os.path.basename(sql_path)}: {row_counter:,} rows.          ")


def _sync_torrents_and_indexes(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    read_cur = conn.cursor()
    tor_batch: list[tuple[Any, ...]] = []
    for gid, raw_tor in read_cur.execute(
        "SELECT gid, torrents FROM gallery WHERE torrents IS NOT NULL AND torrents != '';"
    ):
        with contextlib.suppress(Exception):
            t_list = ast.literal_eval(raw_tor)
            if isinstance(t_list, list):
                for t in t_list:
                    if isinstance(t, dict) and t.get("hash"):
                        tor_batch.append(
                            (
                                gid,
                                t.get("name"),
                                str(t["hash"]).lower(),
                                int(t["added"]) if str(t.get("added", "")).isdigit() else None,
                                int(t["tsize"]) if str(t.get("tsize", "")).isdigit() else None,
                                int(t["fsize"]) if str(t.get("fsize", "")).isdigit() else None,
                            )
                        )
        if len(tor_batch) >= 10000:
            cur.executemany(
                """
                INSERT INTO torrent (gid, name, hash, added, tsize, fsize)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(gid, hash) DO UPDATE SET
                    name = COALESCE(NULLIF(torrent.name, ''), excluded.name),
                    added = COALESCE(torrent.added, excluded.added),
                    tsize = COALESCE(torrent.tsize, excluded.tsize),
                    fsize = COALESCE(torrent.fsize, excluded.fsize);
                """,
                tor_batch,
            )
            tor_batch.clear()
    if tor_batch:
        cur.executemany(
            """
            INSERT INTO torrent (gid, name, hash, added, tsize, fsize)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(gid, hash) DO UPDATE SET
                name = COALESCE(NULLIF(torrent.name, ''), excluded.name),
                added = COALESCE(torrent.added, excluded.added),
                tsize = COALESCE(torrent.tsize, excluded.tsize),
                fsize = COALESCE(torrent.fsize, excluded.fsize);
            """,
            tor_batch,
        )
    cur.executescript("""
        CREATE INDEX IF NOT EXISTS gallery_token ON gallery(token);
        CREATE INDEX IF NOT EXISTS gallery_posted ON gallery(posted DESC);
        CREATE INDEX IF NOT EXISTS gallery_dumped ON gallery(dumped);
        CREATE INDEX IF NOT EXISTS gallery_category ON gallery(category);
        CREATE INDEX IF NOT EXISTS gallery_thumb_id ON gallery(thumbnail_id);
        CREATE INDEX IF NOT EXISTS tag_name ON tag(name);
        CREATE INDEX IF NOT EXISTS gid_tid_tid_gid ON gid_tid(tid, gid);
        CREATE INDEX IF NOT EXISTS torrent_gid ON torrent(gid);
        CREATE INDEX IF NOT EXISTS torrent_hash ON torrent(hash);
    """)
    conn.commit()


def run_db_merge(paths: AppPaths, _config: dict[str, Any], args: Any) -> None:
    out_db = os.path.abspath(
        args.out or paths.eh_db or os.path.join(paths.base_dir, "eh_database.sqlite")
    )
    os.makedirs(os.path.dirname(out_db), exist_ok=True)

    if args.base_db:
        src_base = os.path.abspath(args.base_db)
        if not os.path.isfile(src_base):
            print(f"[ERROR] Base DB not found: {src_base}")
            return
        if os.path.realpath(src_base) != os.path.realpath(out_db):
            print(f"[*] Copying base DB {src_base} -> {out_db}...")
            for sidecar in (out_db, out_db + "-wal", out_db + "-shm"):
                if os.path.isfile(sidecar):
                    os.remove(sidecar)
            src_conn = sqlite3.connect(src_base)
            dst_conn = sqlite3.connect(out_db)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

    conn = sqlite3.connect(out_db, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -500000;")

        _ensure_schema(conn)

        for sq in args.sqlite or []:
            _merge_sqlite_source(conn, sq, out_db)
        for dump in args.sql or []:
            _stream_sql_dump(conn, dump)

        if args.strip_personal:
            conn.execute("DROP TABLE IF EXISTS gallery_personal;")
            conn.commit()
            print("[*] Dropped gallery_personal table for sanitized sharing.")

        print("[*] Syncing torrent index & rebuilding indexes...")
        _sync_torrents_and_indexes(conn)

        g_cnt = conn.execute("SELECT COUNT(*) FROM gallery;").fetchone()[0]
        t_cnt = conn.execute("SELECT COUNT(*) FROM torrent;").fetchone()[0]
        tag_cnt = conn.execute("SELECT COUNT(*) FROM tag;").fetchone()[0]
        print(
            f"[✓] Merge complete -> {out_db} ({g_cnt:,} galleries, {t_cnt:,} torrents, {tag_cnt:,} tags)"
        )
    finally:
        conn.close()
