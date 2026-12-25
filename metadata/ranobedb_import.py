"""Streaming PostgreSQL COPY dump importer and downloader for local ranobedb.sqlite."""

import argparse
import contextlib
import gzip
import os
import re
import sqlite3
import threading
import time
import urllib.request
from collections import Counter
from typing import Any

from core.config import find_config_path, load_config, resolve_paths
from metadata.ranobedb import clean_isbn, norm_title, split_aliases

RANOBEDB_DUMP_URL = "https://dumps.ranobedb.org/rndb-db-public-latest.dump.gz"
_USER_AGENT = "PandaShelf/0.1 (self-hosted library manager)"

_COPY_HEADER_RE = re.compile(
    r'^COPY\s+(?:(?:"?public"?\.)?"?([a-z_][a-z0-9_]*)"?)\s*\(([^)]+)\)\s+FROM\s+stdin;',
    re.IGNORECASE,
)
_PG_ESC_RE = re.compile(r"\\(?:([bfnrtv\\])|x([0-9a-fA-F]{1,2})|([0-7]{1,3}))")
_PG_SIMPLE_ESC = {
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
}
_IMPORT_TABLES = {
    "series",
    "series_title",
    "series_book",
    "series_tag",
    "tag",
    "book",
    "book_title",
    "book_staff_alias",
    "staff_alias",
    "release",
    "release_book",
    "release_publisher",
    "publisher",
    "image",
}


def _pg_unescape(val: str) -> str | None:
    if val == r"\N":
        return None
    if "\\" not in val:
        return val

    def _repl(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            return _PG_SIMPLE_ESC[m.group(1)]
        if m.group(2) is not None:
            return chr(int(m.group(2), 16))
        return chr(int(m.group(3), 8))

    return _PG_ESC_RE.sub(_repl, val)


def _as_int(val: str | None) -> int | None:
    if val is None or val == "":
        return None
    with contextlib.suppress(ValueError):
        return int(val)
    with contextlib.suppress(ValueError):
        return int(float(val))
    return None


def _as_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    with contextlib.suppress(ValueError):
        return float(val)
    return None


def _as_bool_int(val: str | None) -> int:
    return 1 if val in ("t", "true", "1", "T", "TRUE") else 0


def _init_ranobedb_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE series (
            id INTEGER PRIMARY KEY,
            olang TEXT DEFAULT '',
            publication_status TEXT DEFAULT '',
            aliases TEXT DEFAULT '',
            description TEXT DEFAULT '',
            start_date INTEGER,
            c_start_date INTEGER,
            end_date INTEGER,
            c_num_books INTEGER DEFAULT 0,
            c_average REAL,
            mal_id INTEGER,
            anilist_id INTEGER,
            website TEXT DEFAULT '',
            hidden INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE series_title (
            series_id INTEGER NOT NULL,
            lang TEXT DEFAULT '',
            official INTEGER NOT NULL DEFAULT 0,
            title TEXT DEFAULT '',
            romaji TEXT DEFAULT '',
            title_norm TEXT DEFAULT '',
            romaji_norm TEXT DEFAULT ''
        );

        CREATE TABLE series_alias (
            series_id INTEGER NOT NULL,
            alias TEXT NOT NULL,
            alias_norm TEXT NOT NULL
        );

        CREATE TABLE series_book (
            series_id INTEGER NOT NULL,
            book_id INTEGER NOT NULL,
            sort_order REAL DEFAULT 0.0,
            book_type TEXT DEFAULT ''
        );

        CREATE TABLE series_tag (
            series_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL
        );

        CREATE TABLE tag (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            ttype TEXT DEFAULT ''
        );

        CREATE TABLE book (
            id INTEGER PRIMARY KEY,
            olang TEXT DEFAULT '',
            release_date INTEGER,
            c_release_date INTEGER,
            description TEXT DEFAULT '',
            image_id INTEGER,
            c_image_id INTEGER,
            hidden INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE book_title (
            book_id INTEGER NOT NULL,
            lang TEXT DEFAULT '',
            official INTEGER NOT NULL DEFAULT 0,
            title TEXT DEFAULT '',
            romaji TEXT DEFAULT '',
            title_norm TEXT DEFAULT '',
            romaji_norm TEXT DEFAULT ''
        );

        CREATE TABLE book_staff_alias (
            book_id INTEGER NOT NULL,
            staff_alias_id INTEGER NOT NULL,
            role_type TEXT DEFAULT ''
        );

        CREATE TABLE staff_alias (
            id INTEGER PRIMARY KEY,
            staff_id INTEGER,
            main_alias INTEGER NOT NULL DEFAULT 0,
            name TEXT DEFAULT '',
            romaji TEXT DEFAULT '',
            name_norm TEXT DEFAULT '',
            romaji_norm TEXT DEFAULT ''
        );

        CREATE TABLE release (
            id INTEGER PRIMARY KEY,
            release_date INTEGER,
            pages INTEGER,
            format TEXT DEFAULT '',
            lang TEXT DEFAULT '',
            description TEXT DEFAULT '',
            title TEXT DEFAULT '',
            romaji TEXT DEFAULT '',
            title_norm TEXT DEFAULT '',
            isbn13 TEXT DEFAULT '',
            website TEXT DEFAULT '',
            image_id INTEGER,
            hidden INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE release_book (
            release_id INTEGER NOT NULL,
            book_id INTEGER NOT NULL,
            rtype TEXT DEFAULT ''
        );

        CREATE TABLE release_publisher (
            release_id INTEGER NOT NULL,
            publisher_id INTEGER NOT NULL,
            publisher_type TEXT DEFAULT ''
        );

        CREATE TABLE publisher (
            id INTEGER PRIMARY KEY,
            name TEXT DEFAULT '',
            romaji TEXT DEFAULT '',
            lang TEXT DEFAULT ''
        );

        CREATE TABLE image (
            id INTEGER PRIMARY KEY,
            filename TEXT DEFAULT '',
            nsfw INTEGER NOT NULL DEFAULT 0,
            spoiler INTEGER NOT NULL DEFAULT 0
        );
        """
    )


def _create_ranobedb_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_series_title_sid ON series_title(series_id);
        CREATE INDEX idx_series_title_tnorm ON series_title(title_norm);
        CREATE INDEX idx_series_title_rnorm ON series_title(romaji_norm);
        CREATE INDEX idx_series_alias_sid ON series_alias(series_id);
        CREATE INDEX idx_series_alias_norm ON series_alias(alias_norm);
        CREATE INDEX idx_series_book_sid ON series_book(series_id, sort_order);
        CREATE INDEX idx_series_book_bid ON series_book(book_id);
        CREATE INDEX idx_series_tag_sid ON series_tag(series_id);
        CREATE INDEX idx_book_title_bid ON book_title(book_id);
        CREATE INDEX idx_book_title_tnorm ON book_title(title_norm);
        CREATE INDEX idx_book_title_rnorm ON book_title(romaji_norm);
        CREATE INDEX idx_book_staff_bid ON book_staff_alias(book_id);
        CREATE INDEX idx_book_staff_said ON book_staff_alias(staff_alias_id);
        CREATE INDEX idx_staff_alias_rnorm ON staff_alias(romaji_norm);
        CREATE INDEX idx_staff_alias_nnorm ON staff_alias(name_norm);
        CREATE INDEX idx_release_isbn13 ON release(isbn13) WHERE isbn13 != '';
        CREATE INDEX idx_release_tnorm ON release(title_norm);
        CREATE INDEX idx_release_book_rid ON release_book(release_id);
        CREATE INDEX idx_release_book_bid ON release_book(book_id);
        CREATE INDEX idx_release_pub_rid ON release_publisher(release_id);
        """
    )
    with contextlib.suppress(sqlite3.OperationalError):
        conn.executescript(
            """
            CREATE VIRTUAL TABLE series_title_fts USING fts5(
                series_id UNINDEXED, text, tokenize = 'unicode61'
            );
            INSERT INTO series_title_fts(series_id, text)
            SELECT series_id, title_norm FROM series_title WHERE title_norm != ''
            UNION ALL
            SELECT series_id, romaji_norm FROM series_title WHERE romaji_norm != ''
            UNION ALL
            SELECT series_id, alias_norm FROM series_alias WHERE alias_norm != '';

            CREATE VIRTUAL TABLE book_title_fts USING fts5(
                book_id UNINDEXED, text, tokenize = 'unicode61'
            );
            INSERT INTO book_title_fts(book_id, text)
            SELECT book_id, title_norm FROM book_title WHERE title_norm != ''
            UNION ALL
            SELECT book_id, romaji_norm FROM book_title WHERE romaji_norm != ''
            UNION ALL
            SELECT rb.book_id, r.title_norm
            FROM release r
            JOIN release_book rb ON rb.release_id = r.id
            WHERE r.hidden = 0 AND r.title_norm != '';

            CREATE VIRTUAL TABLE staff_alias_fts USING fts5(
                staff_alias_id UNINDEXED, text, tokenize = 'unicode61'
            );
            INSERT INTO staff_alias_fts(staff_alias_id, text)
            SELECT id, romaji_norm FROM staff_alias WHERE romaji_norm != '';
            """
        )


def _insert_sql_for(table: str) -> str:
    return {
        "series": (
            "INSERT OR REPLACE INTO series "
            "(id, olang, publication_status, aliases, description, start_date, c_start_date, "
            "end_date, c_num_books, c_average, mal_id, anilist_id, website, hidden) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);"
        ),
        "series_title": (
            "INSERT INTO series_title "
            "(series_id, lang, official, title, romaji, title_norm, romaji_norm) "
            "VALUES (?, ?, ?, ?, ?, ?, ?);"
        ),
        "series_alias": (
            "INSERT INTO series_alias (series_id, alias, alias_norm) VALUES (?, ?, ?);"
        ),
        "series_book": (
            "INSERT INTO series_book (series_id, book_id, sort_order, book_type) "
            "VALUES (?, ?, ?, ?);"
        ),
        "series_tag": "INSERT INTO series_tag (series_id, tag_id) VALUES (?, ?);",
        "tag": "INSERT OR REPLACE INTO tag (id, name, ttype) VALUES (?, ?, ?);",
        "book": (
            "INSERT OR REPLACE INTO book "
            "(id, olang, release_date, c_release_date, description, image_id, c_image_id, hidden) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?);"
        ),
        "book_title": (
            "INSERT INTO book_title "
            "(book_id, lang, official, title, romaji, title_norm, romaji_norm) "
            "VALUES (?, ?, ?, ?, ?, ?, ?);"
        ),
        "book_staff_alias": (
            "INSERT INTO book_staff_alias (book_id, staff_alias_id, role_type) VALUES (?, ?, ?);"
        ),
        "staff_alias": (
            "INSERT OR REPLACE INTO staff_alias "
            "(id, staff_id, main_alias, name, romaji, name_norm, romaji_norm) "
            "VALUES (?, ?, ?, ?, ?, ?, ?);"
        ),
        "release": (
            "INSERT OR REPLACE INTO release "
            "(id, release_date, pages, format, lang, description, title, romaji, title_norm, "
            "isbn13, website, image_id, hidden) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);"
        ),
        "release_book": "INSERT INTO release_book (release_id, book_id, rtype) VALUES (?, ?, ?);",
        "release_publisher": (
            "INSERT INTO release_publisher (release_id, publisher_id, publisher_type) "
            "VALUES (?, ?, ?);"
        ),
        "publisher": (
            "INSERT OR REPLACE INTO publisher (id, name, romaji, lang) VALUES (?, ?, ?, ?);"
        ),
        "image": (
            "INSERT OR REPLACE INTO image (id, filename, nsfw, spoiler) VALUES (?, ?, ?, ?);"
        ),
    }[table]


def import_ranobedb_dump(dump_path: str, db_path: str) -> dict[str, int]:
    """
    Streams a RanobeDB plain-text pg_dump (.dump.gz or .dump/.sql) directly into SQLite
    atomically with zero PostgreSQL server dependencies.
    """
    if not os.path.isfile(dump_path):
        raise FileNotFoundError(f"RanobeDB dump not found: {dump_path}")

    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_db = f"{db_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    with contextlib.suppress(OSError):
        os.remove(tmp_db)

    t0 = time.monotonic()
    counts: Counter[str] = Counter()

    conn = sqlite3.connect(tmp_db)
    try:
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA journal_mode = MEMORY;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        _init_ranobedb_schema(conn)

        opener = gzip.open if dump_path.lower().endswith(".gz") else open

        cur_table: str | None = None
        col_idx: dict[str, int] = {}
        batch: list[tuple[Any, ...]] = []
        alias_batch: list[tuple[Any, ...]] = []

        def _flush() -> None:
            nonlocal batch, alias_batch
            if cur_table and batch:
                conn.executemany(_insert_sql_for(cur_table), batch)
                counts[cur_table] += len(batch)
                batch = []
            if alias_batch:
                conn.executemany(_insert_sql_for("series_alias"), alias_batch)
                counts["series_alias"] += len(alias_batch)
                alias_batch = []

        def _get(fields: list[str], name: str) -> str | None:
            idx = col_idx.get(name)
            if idx is None or idx >= len(fields):
                return None
            return _pg_unescape(fields[idx])

        with opener(dump_path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                if cur_table is None:
                    m = _COPY_HEADER_RE.match(line)
                    if not m:
                        continue
                    tbl = m.group(1).lower()
                    if tbl not in _IMPORT_TABLES:
                        cur_table = "__skip__"
                        continue
                    cols = [c.strip().strip('"').lower() for c in m.group(2).split(",")]
                    col_idx = {c: i for i, c in enumerate(cols)}
                    cur_table = tbl
                    continue

                if line in ("\\.\n", "\\.\r\n", "\\."):
                    if cur_table != "__skip__":
                        _flush()
                    cur_table = None
                    col_idx = {}
                    continue

                if cur_table == "__skip__":
                    continue

                fields = line.rstrip("\r\n").split("\t")
                row: tuple[Any, ...] | None = None

                if cur_table == "series":
                    sid = _as_int(_get(fields, "id"))
                    if sid is None:
                        continue
                    aliases_raw = _get(fields, "aliases") or ""
                    row = (
                        sid,
                        _get(fields, "olang") or "",
                        _get(fields, "publication_status") or "",
                        aliases_raw,
                        _get(fields, "description") or "",
                        _as_int(_get(fields, "start_date")),
                        _as_int(_get(fields, "c_start_date")),
                        _as_int(_get(fields, "end_date")),
                        _as_int(_get(fields, "c_num_books")) or 0,
                        _as_float(_get(fields, "c_average")),
                        _as_int(_get(fields, "mal_id")),
                        _as_int(_get(fields, "anilist_id")),
                        _get(fields, "website") or "",
                        _as_bool_int(_get(fields, "hidden")),
                    )
                    for al in split_aliases(aliases_raw):
                        anorm = norm_title(al)
                        if anorm:
                            alias_batch.append((sid, al, anorm))
                elif cur_table == "series_title":
                    sid = _as_int(_get(fields, "series_id"))
                    if sid is None:
                        continue
                    t = _get(fields, "title") or ""
                    r = _get(fields, "romaji") or ""
                    row = (
                        sid,
                        _get(fields, "lang") or "",
                        _as_bool_int(_get(fields, "official")),
                        t,
                        r,
                        norm_title(t),
                        norm_title(r),
                    )
                elif cur_table == "series_book":
                    sid = _as_int(_get(fields, "series_id"))
                    bid = _as_int(_get(fields, "book_id"))
                    if sid is None or bid is None:
                        continue
                    row = (
                        sid,
                        bid,
                        _as_float(_get(fields, "sort_order")) or 0.0,
                        _get(fields, "book_type") or "",
                    )
                elif cur_table == "series_tag":
                    sid = _as_int(_get(fields, "series_id"))
                    tid = _as_int(_get(fields, "tag_id"))
                    if sid is not None and tid is not None:
                        row = (sid, tid)
                elif cur_table == "tag":
                    tid = _as_int(_get(fields, "id"))
                    name = _get(fields, "name") or ""
                    if tid is not None and name:
                        row = (tid, name, _get(fields, "ttype") or "")
                elif cur_table == "book":
                    bid = _as_int(_get(fields, "id"))
                    if bid is None:
                        continue
                    row = (
                        bid,
                        _get(fields, "olang") or "",
                        _as_int(_get(fields, "release_date")),
                        _as_int(_get(fields, "c_release_date")),
                        _get(fields, "description") or "",
                        _as_int(_get(fields, "image_id")),
                        _as_int(_get(fields, "c_image_id")),
                        _as_bool_int(_get(fields, "hidden")),
                    )
                elif cur_table == "book_title":
                    bid = _as_int(_get(fields, "book_id"))
                    if bid is None:
                        continue
                    t = _get(fields, "title") or ""
                    r = _get(fields, "romaji") or ""
                    row = (
                        bid,
                        _get(fields, "lang") or "",
                        _as_bool_int(_get(fields, "official")),
                        t,
                        r,
                        norm_title(t),
                        norm_title(r),
                    )
                elif cur_table == "book_staff_alias":
                    bid = _as_int(_get(fields, "book_id"))
                    said = _as_int(_get(fields, "staff_alias_id"))
                    if bid is not None and said is not None:
                        row = (bid, said, (_get(fields, "role_type") or "").lower())
                elif cur_table == "staff_alias":
                    said = _as_int(_get(fields, "id"))
                    if said is None:
                        continue
                    nm = _get(fields, "name") or ""
                    rm = _get(fields, "romaji") or ""
                    row = (
                        said,
                        _as_int(_get(fields, "staff_id")),
                        _as_bool_int(_get(fields, "main_alias")),
                        nm,
                        rm,
                        norm_title(nm),
                        norm_title(rm),
                    )
                elif cur_table == "release":
                    rid = _as_int(_get(fields, "id"))
                    if rid is None:
                        continue
                    t = _get(fields, "title") or ""
                    r = _get(fields, "romaji") or ""
                    isbn = clean_isbn(_get(fields, "isbn13") or "")
                    row = (
                        rid,
                        _as_int(_get(fields, "release_date")),
                        _as_int(_get(fields, "pages")),
                        (_get(fields, "format") or "").lower(),
                        (_get(fields, "lang") or "").lower(),
                        _get(fields, "description") or "",
                        t,
                        r,
                        norm_title(t),
                        isbn,
                        _get(fields, "website") or "",
                        _as_int(_get(fields, "image_id")),
                        _as_bool_int(_get(fields, "hidden")),
                    )
                elif cur_table == "release_book":
                    rid = _as_int(_get(fields, "release_id"))
                    bid = _as_int(_get(fields, "book_id"))
                    if rid is not None and bid is not None:
                        row = (rid, bid, _get(fields, "rtype") or "")
                elif cur_table == "release_publisher":
                    rid = _as_int(_get(fields, "release_id"))
                    pid = _as_int(_get(fields, "publisher_id"))
                    if rid is not None and pid is not None:
                        row = (rid, pid, _get(fields, "publisher_type") or "")
                elif cur_table == "publisher":
                    pid = _as_int(_get(fields, "id"))
                    if pid is None:
                        continue
                    row = (
                        pid,
                        _get(fields, "name") or "",
                        _get(fields, "romaji") or "",
                        (_get(fields, "lang") or "").lower(),
                    )
                elif cur_table == "image":
                    iid = _as_int(_get(fields, "id"))
                    if iid is None:
                        continue
                    row = (
                        iid,
                        _get(fields, "filename") or "",
                        _as_bool_int(_get(fields, "nsfw")),
                        _as_bool_int(_get(fields, "spoiler")),
                    )

                if row is not None:
                    batch.append(row)
                    if len(batch) >= 5000:
                        _flush()

        _flush()
        _create_ranobedb_indexes(conn)

        max_avg_row = conn.execute(
            "SELECT MAX(c_average) FROM series WHERE c_average IS NOT NULL;"
        ).fetchone()
        max_avg = float(max_avg_row[0]) if max_avg_row and max_avg_row[0] is not None else 10.0

        conn.executemany(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?);",
            [
                ("imported_at", str(int(time.time()))),
                ("source_file", os.path.basename(dump_path)),
                ("max_c_average", f"{max_avg:.3f}"),
                ("series_count", str(counts["series"])),
                ("book_count", str(counts["book"])),
                ("release_count", str(counts["release"])),
            ],
        )
        conn.commit()
    except Exception:
        conn.close()
        with contextlib.suppress(OSError):
            os.remove(tmp_db)
        raise
    else:
        conn.close()

    os.replace(tmp_db, db_path)
    counts["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return dict(counts)


def download_ranobedb_dump(dest_path: str, url: str = RANOBEDB_DUMP_URL) -> str:
    if not url.startswith("https://"):
        raise ValueError("Refusing non-HTTPS RanobeDB dump URL")
    parent = os.path.dirname(os.path.abspath(dest_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{dest_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp, open(tmp, "wb") as out:  # noqa: S310
            while True:
                chunk = resp.read(131072)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(tmp, dest_path)
        return dest_path
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download and/or import a RanobeDB dump into local ranobedb.sqlite"
    )
    parser.add_argument(
        "dump_path",
        nargs="?",
        default="",
        help="Path to local rndb-db-public-latest.dump.gz (or omit with --download)",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help=f"Download latest dump from {RANOBEDB_DUMP_URL} first",
    )
    parser.add_argument("-c", "--config", default=None, help="Path to pandashelf.toml")
    parser.add_argument("-o", "--output", default="", help="Override output SQLite path")
    args = parser.parse_args()

    cfg = load_config(find_config_path(args.config))
    paths = resolve_paths(cfg)
    out_db = os.path.abspath(args.output) if args.output else paths.ranobedb_db
    if not out_db:
        out_db = os.path.join(paths.base_dir, "ranobedb.sqlite")

    dump_path = args.dump_path
    cleanup_dump = False
    if args.download or not dump_path:
        if not args.download and not dump_path:
            parser.error("Provide a dump_path or pass --download")
        dump_path = dump_path or os.path.join(paths.base_dir, "rndb-db-public-latest.dump.gz")
        cleanup_dump = not bool(args.dump_path)
        print(f"[*] Downloading {RANOBEDB_DUMP_URL} -> {dump_path}...")
        download_ranobedb_dump(dump_path)

    print(f"[*] Importing {dump_path} -> {out_db}...")
    try:
        stats = import_ranobedb_dump(dump_path, out_db)
    finally:
        if cleanup_dump:
            with contextlib.suppress(OSError):
                os.remove(dump_path)

    dt_s = stats.get("elapsed_ms", 0) / 1000.0
    print(
        f"[✓] Built {out_db} in {dt_s:.1f}s | "
        f"series={stats.get('series', 0):,}, books={stats.get('book', 0):,}, "
        f"releases={stats.get('release', 0):,}, staff={stats.get('staff_alias', 0):,}"
    )


if __name__ == "__main__":
    main()
