"""Local RanobeDB SQLite importer (streaming pg_dump COPY parser) and offline query engine."""

import argparse
import atexit
import contextlib
import difflib
import gzip
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.request
from collections import Counter
from typing import Any

from modules.config import find_config_path, load_config, resolve_paths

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
_NORM_RE = re.compile(r"[\W_]+")
_ISBN_RE = re.compile(r"[^0-9Xx]")
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|an?)\s+", re.IGNORECASE)
_VOL_SUFFIX_RE = re.compile(
    r"(?:[\s,:\-–—]+(?:vol(?:ume)?\.?|v\.?|book|part|pt\.?)\s*\d+(?:\.\d+)?)\b.*$",
    re.IGNORECASE,
)
_VOL_NUM_RE = re.compile(r"\b(?:vol(?:ume)?\.?|v\.?|book)\s*0*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_PART_NUM_RE = re.compile(r"\b(?:part|pt\.?)\s*0*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_SUBTITLE_SEP_RE = re.compile(r"^[\s]*[:\-–—―~|/]")
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "your",
    "about",
    "after",
    "before",
    "vol",
    "volume",
    "novel",
    "light",
    "edition",
    "series",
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


def norm_title(raw: str) -> str:
    return _NORM_RE.sub(" ", unicodedata.normalize("NFKC", raw or "").lower()).strip()


def strip_leading_article(norm: str) -> str:
    return _LEADING_ARTICLE_RE.sub("", norm).strip()


def strip_volume_suffix(title: str) -> str:
    cleaned = _VOL_SUFFIX_RE.sub("", (title or "").strip()).strip(" -–—:,")
    return cleaned or (title or "").strip()


def clean_isbn(raw: str) -> str:
    return _ISBN_RE.sub("", raw or "").upper()


def _extract_vol_signature(raw: str) -> tuple[str, str]:
    """Returns (part_num, vol_num) extracted from a book title, or ('', '')."""
    pm = _PART_NUM_RE.search(raw or "")
    vm = _VOL_NUM_RE.search(raw or "")
    return (pm.group(1) if pm else "", vm.group(1) if vm else "")


def _prefix_bounds(prefix: str) -> tuple[str, str]:
    """Returns inclusive/exclusive bounds for B-tree indexed prefix queries in SQLite."""
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _fts_match_expr(tokens: list[str]) -> str:
    cleaned = [t.replace('"', "").strip() for t in tokens if t and t.strip()]
    return " AND ".join(f'"{t}"*' for t in cleaned)


def _author_token_sets(authors: list[str] | None) -> list[set[str]]:
    out: list[set[str]] = []
    for raw in authors or []:
        for part in re.split(r"[,;/&]+", str(raw or "")):
            toks = {t for t in norm_title(part).split() if len(t) >= 2}
            if toks:
                out.append(toks)
    return out


def authors_overlap(local_authors: list[str] | None, cand_authors: list[str] | None) -> bool | None:
    """
    Returns True if any author matches (order-insensitive for Western vs JP name order),
    False if both sides have authors and none overlap, or None if either side is empty.
    """
    loc = _author_token_sets(local_authors)
    cand = _author_token_sets(cand_authors)
    if not loc or not cand:
        return None
    for lt in loc:
        for ct in cand:
            if lt == ct:
                return True
            if len(lt) >= 2 and len(ct) >= 2 and (lt.issubset(ct) or ct.issubset(lt)):
                return True
            shared = lt & ct
            if len(shared) >= 2:
                return True
            if len(shared) == 1 and len(next(iter(shared))) >= 5 and (len(lt) == 1 or len(ct) == 1):
                return True
    return False


def score_title_and_authors(
    queries: list[str],
    cand_titles: list[str],
    *,
    local_authors: list[str] | None = None,
    cand_authors: list[str] | None = None,
    target: str = "series",
) -> float:
    """
    Start-anchored title + subtitle-prefix similarity with author cross-checking.
    Fixes short LN folder names (e.g. '7th Time Loop') while preventing suffix false positives
    (e.g. '!Side Stories' matching 'Durarara!! Side Stories?!').
    """
    clean_queries = [q.strip() for q in queries if q and q.strip()]
    clean_cands = [c.strip() for c in cand_titles if c and c.strip()]
    if not clean_queries or not clean_cands:
        return 0.0

    best = 0.0
    exact_hit = False
    best_aligned = False
    author_match = authors_overlap(local_authors, cand_authors)

    for raw_q in clean_queries:
        nq = norm_title(raw_q)
        if not nq:
            continue
        nq_no_art = strip_leading_article(nq)
        q_is_digits = nq.isdigit()
        q_has_vol = bool(_VOL_SUFFIX_RE.search(raw_q))
        q_part, q_vol = _extract_vol_signature(raw_q) if target == "item" else ("", "")
        q_lead = (nq_no_art or nq).split()[0]

        for raw_c in clean_cands:
            nc = norm_title(raw_c)
            if not nc:
                continue
            nc_no_art = strip_leading_article(nc)
            c_lead = (nc_no_art or nc).split()[0]
            aligned = q_lead == c_lead

            if nq == nc or (nq_no_art and nq_no_art == nc_no_art):
                score = 1.0
                exact_hit = True
                aligned = True
            else:
                ratio = max(
                    difflib.SequenceMatcher(None, nq, nc).ratio(),
                    difflib.SequenceMatcher(None, nq_no_art, nc_no_art).ratio()
                    if (nq_no_art and nc_no_art)
                    else 0.0,
                )
                score = ratio

                # Start-anchored prefix matching (short folder title -> full LN title with subtitle)
                for qv, cv in ((nq, nc), (nq_no_art, nc_no_art)):
                    if not qv or not cv:
                        continue
                    q_words = qv.split()
                    if cv.startswith(qv + " ") and (len(qv) >= 8 or len(q_words) >= 2):
                        aligned = True
                        pos = raw_c.lower().find(raw_q.lower())
                        tail = raw_c[pos + len(raw_q) :] if pos >= 0 else ""
                        if pos == 0 and _SUBTITLE_SEP_RE.match(tail):
                            score = max(score, 0.93)
                        else:
                            score = max(score, 0.87)
                    elif cv.startswith(qv) and len(qv) >= 18:
                        aligned = True
                        score = max(score, 0.88)
                    elif qv.startswith(cv + " ") and (len(cv) >= 8 or len(cv.split()) >= 2):
                        aligned = True
                        score = max(score, 0.86)
                    elif q_is_digits and cv.startswith(qv + " ") and len(qv) >= 2:
                        aligned = True
                        if author_match is True:
                            score = max(score, 0.95)
                        elif raw_c.lower().startswith(raw_q.lower()) and _SUBTITLE_SEP_RE.match(
                            raw_c[len(raw_q) :]
                        ):
                            score = max(score, 0.85)

            # Guard volume/part numbers on item matches so Vol. 2 never matches Vol. 12
            if target == "item" and (q_vol or q_part):
                c_part, c_vol = _extract_vol_signature(raw_c)
                if (q_vol and c_vol and q_vol != c_vol) or (q_part and c_part and q_part != c_part):
                    score = min(score, 0.45)
                elif (
                    q_vol
                    and c_vol == q_vol
                    and (not q_part or not c_part or q_part == c_part)
                    and score >= 0.65
                ):
                    score = min(0.99, score + 0.05)

            # Penalize single-volume hits when enriching a series (unless query specifies a volume)
            if target == "series" and not q_has_vol and _VOL_SUFFIX_RE.search(raw_c):
                score = max(0.0, score - 0.16)

            # Penalize very short generic or single-digit queries unless author confirms them
            if (len(nq) <= 2 or q_is_digits) and author_match is not True and not exact_hit:
                score = min(score, 0.50)

            if score > best or (score == best and aligned and not best_aligned):
                best = score
                best_aligned = aligned

    if author_match is True and best >= 0.42:
        if exact_hit or best_aligned:
            best = min(1.0 if exact_hit else 0.99, best + 0.15)
        else:
            # Same author but different leading title word (e.g. sequel/spinoff): keep below auto-apply
            best = min(0.82, best + 0.06)
    elif author_match is False and not exact_hit and best < 0.94:
        best = max(0.0, best - 0.22)

    return round(best, 3)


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


def _parse_year(val: Any) -> int:
    if val is None:
        return 0
    if isinstance(val, int):
        if 10000000 <= val <= 99999999:
            return val // 10000
        if 1900 <= val <= 2100:
            return val
        return 0
    s = str(val).strip()
    if not s:
        return 0
    if s.isdigit():
        return _parse_year(int(s))
    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    return int(m.group(1)) if m else 0


def _parse_pg_array_elements(inner: str) -> list[str]:
    """Parses the body of a PostgreSQL TEXT[] literal (e.g. a,"b, c","d\\"e")."""
    items: list[str] = []
    buf: list[str] = []
    in_quote = False
    was_quoted = False
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quote = False
            else:
                buf.append(ch)
        elif ch == '"':
            in_quote = True
            was_quoted = True
        elif ch == ",":
            val = "".join(buf)
            if was_quoted or val.upper() != "NULL":
                items.append(val)
            buf = []
            was_quoted = False
        else:
            buf.append(ch)
        i += 1
    if buf or was_quoted:
        val = "".join(buf)
        if was_quoted or val.upper() != "NULL":
            items.append(val)
    return items


def _split_aliases(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if not text:
        return []
    raw_items = (
        _parse_pg_array_elements(text[1:-1])
        if (text.startswith("{") and text.endswith("}"))
        else [text]
    )
    out: list[str] = []
    seen: set[str] = set()
    for chunk in raw_items:
        for line in re.split(r"[\r\n]+", chunk):
            cleaned = line.strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                out.append(cleaned)
    return out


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
        "release_book": ("INSERT INTO release_book (release_id, book_id, rtype) VALUES (?, ?, ?);"),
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

        is_gz = dump_path.lower().endswith(".gz")
        opener = gzip.open if is_gz else open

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

                if line == "\\.\n" or line == "\\.\r\n" or line == "\\.":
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
                    for al in _split_aliases(aliases_raw):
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


# ------------------------------------------------------------------
# Offline Local SQLite Query Engine
# ------------------------------------------------------------------
def _open_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA cache_size = -32000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA mmap_size = 268435456;")
    return conn


def _normalize_rating(raw: float | None, max_scale: float) -> float:
    if raw is None or raw <= 0:
        return 0.0
    if max_scale > 12.0:
        return round(min(5.0, raw / 20.0), 2)
    if max_scale > 5.5:
        return round(min(5.0, raw / 2.0), 2)
    return round(min(5.0, raw), 2)


def _distinctive_tokens(query: str) -> list[str]:
    toks = [t for t in norm_title(query).split() if len(t) >= 3]
    non_stop = [t for t in toks if t not in _STOPWORDS]
    pool = non_stop if non_stop else toks
    pool.sort(key=len, reverse=True)
    return pool[:2]


def _hydrate_series(
    conn: sqlite3.Connection,
    series_id: int,
    *,
    max_rating_scale: float,
    queries: list[str],
    local_authors: list[str] | None,
    forced_score: float | None = None,
) -> dict[str, Any] | None:
    srow = conn.execute(
        """
        SELECT id, olang, publication_status, aliases, description,
               start_date, c_start_date, c_average, mal_id, anilist_id, hidden
        FROM series
        WHERE id = ? AND hidden = 0;
        """,
        (series_id,),
    ).fetchone()
    if not srow:
        return None

    trows = conn.execute(
        """
        SELECT lang, official, title, romaji
        FROM series_title
        WHERE series_id = ?;
        """,
        (series_id,),
    ).fetchall()

    en_off = [str(r[2]).strip() for r in trows if r[0] == "en" and r[1] and r[2]]
    en_any = [str(r[2]).strip() for r in trows if r[0] == "en" and r[2]]
    romajis = [str(r[3]).strip() for r in trows if r[3]]
    natives = [str(r[2]).strip() for r in trows if r[0] != "en" and r[2]]
    all_titles = [
        t
        for t in (
            *en_off,
            *en_any,
            *romajis,
            *natives,
            *_split_aliases(str(srow[3] or "")),
        )
        if t
    ]

    title = (en_off or en_any or romajis or natives or [f"RanobeDB #{series_id}"])[0]
    alt_title = ""
    for cand in (*natives, *romajis):
        if cand and cand != title:
            alt_title = cand
            break

    # Staff (authors & illustrators) via series_book -> book_staff_alias -> staff_alias
    staff_rows = conn.execute(
        """
        SELECT DISTINCT bsa.role_type, COALESCE(NULLIF(sa.romaji, ''), sa.name)
        FROM series_book sb
        JOIN book_staff_alias bsa ON bsa.book_id = sb.book_id
        JOIN staff_alias sa ON sa.id = bsa.staff_alias_id
        WHERE sb.series_id = ?;
        """,
        (series_id,),
    ).fetchall()
    authors: list[str] = []
    artists: list[str] = []
    for rtype, sname in staff_rows:
        clean_nm = str(sname or "").strip()
        if not clean_nm:
            continue
        rt = str(rtype or "").lower()
        if "artist" in rt or "illust" in rt or "art" in rt:
            if clean_nm not in artists:
                artists.append(clean_nm)
        elif clean_nm not in authors:
            authors.append(clean_nm)

    # Prefer English publisher via releases, fallback to any publisher
    pub_row = conn.execute(
        """
        SELECT COALESCE(NULLIF(p.name, ''), p.romaji), COUNT(*) AS cnt
        FROM series_book sb
        JOIN release_book rb ON rb.book_id = sb.book_id
        JOIN release r ON r.id = rb.release_id AND r.hidden = 0
        JOIN release_publisher rp ON rp.release_id = r.id
        JOIN publisher p ON p.id = rp.publisher_id
        WHERE sb.series_id = ?
        GROUP BY p.id
        ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC, cnt DESC
        LIMIT 1;
        """,
        (series_id,),
    ).fetchone()
    publisher = str(pub_row[0]).strip() if pub_row and pub_row[0] else ""

    # Tags & genres
    tag_rows = conn.execute(
        """
        SELECT t.name, LOWER(COALESCE(t.ttype, ''))
        FROM series_tag st
        JOIN tag t ON t.id = st.tag_id
        WHERE st.series_id = ?
        ORDER BY t.name ASC;
        """,
        (series_id,),
    ).fetchall()
    genres = [str(r[0]).strip() for r in tag_rows if r[0] and r[1] == "genre"]
    tags = [str(r[0]).strip() for r in tag_rows if r[0] and r[1] != "genre"]

    # Summary fallback: first volume English release/book description if series description empty
    summary = str(srow[4] or "").strip()
    if not summary:
        drow = conn.execute(
            """
            SELECT r.description
            FROM series_book sb
            JOIN release_book rb ON rb.book_id = sb.book_id
            JOIN release r ON r.id = rb.release_id AND r.hidden = 0
            WHERE sb.series_id = ? AND r.description != ''
            ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC, sb.sort_order ASC
            LIMIT 1;
            """,
            (series_id,),
        ).fetchone()
        if drow and drow[0]:
            summary = str(drow[0]).strip()

    # Cover image from first book
    cov_row = conn.execute(
        """
        SELECT img.filename
        FROM series_book sb
        JOIN book b ON b.id = sb.book_id AND b.hidden = 0
        JOIN image img ON img.id = COALESCE(b.c_image_id, b.image_id)
        WHERE sb.series_id = ? AND img.filename != ''
        ORDER BY sb.sort_order ASC, sb.book_id ASC
        LIMIT 1;
        """,
        (series_id,),
    ).fetchone()
    cover_url = f"https://images.ranobedb.org/{cov_row[0]}" if cov_row and cov_row[0] else ""

    raw_status = str(srow[2] or "").strip().lower()
    status = "" if raw_status in ("", "unknown") else raw_status.replace("_", " ").title()
    year = _parse_year(srow[6]) or _parse_year(srow[5])
    rating = _normalize_rating(srow[7], max_rating_scale)

    score = (
        forced_score
        if forced_score is not None
        else score_title_and_authors(
            queries,
            all_titles,
            local_authors=local_authors,
            cand_authors=[*authors, *artists],
            target="series",
        )
    )

    return {
        "provider": "ranobedb",
        "external_id": str(series_id),
        "title": title,
        "alt_title": alt_title,
        "summary": summary,
        "publisher": publisher,
        "status": status,
        "year": year,
        "rating": rating,
        "language_iso": "en" if (en_off or en_any) else str(srow[1] or ""),
        "isbn": "",
        "media_format": "Light Novel",
        "authors": authors[:6],
        "artists": artists[:4],
        "genres": genres[:12],
        "tags": tags[:15],
        "cover_url": cover_url,
        "url": f"https://ranobedb.org/series/{series_id}",
        "score": score,
    }


def _hydrate_book_release(
    conn: sqlite3.Connection,
    book_id: int,
    release_id: int | None,
    *,
    max_rating_scale: float,
    queries: list[str],
    local_authors: list[str] | None,
    forced_score: float | None = None,
) -> dict[str, Any] | None:
    brow = conn.execute(
        """
        SELECT id, olang, release_date, c_release_date, description, image_id, c_image_id
        FROM book
        WHERE id = ? AND hidden = 0;
        """,
        (book_id,),
    ).fetchone()
    if not brow:
        return None

    rrow = None
    if release_id is not None:
        rrow = conn.execute(
            """
            SELECT id, release_date, lang, description, title, romaji, isbn13, image_id
            FROM release
            WHERE id = ? AND hidden = 0;
            """,
            (release_id,),
        ).fetchone()
    if rrow is None:
        rrow = conn.execute(
            """
            SELECT r.id, r.release_date, r.lang, r.description, r.title, r.romaji, r.isbn13, r.image_id
            FROM release_book rb
            JOIN release r ON r.id = rb.release_id AND r.hidden = 0
            WHERE rb.book_id = ?
            ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC,
                     CASE
                         WHEN (SELECT COUNT(*) FROM release_book rb2 WHERE rb2.release_id = r.id) = 1
                         THEN 0 ELSE 1
                     END ASC,
                     CASE WHEN r.description != '' THEN 0 ELSE 1 END ASC,
                     r.id ASC
            LIMIT 1;
            """,
            (book_id,),
        ).fetchone()

    btrows = conn.execute(
        "SELECT lang, official, title, romaji FROM book_title WHERE book_id = ?;", (book_id,)
    ).fetchall()
    en_bt = [str(r[2]).strip() for r in btrows if r[0] == "en" and r[2]]
    rom_bt = [str(r[3]).strip() for r in btrows if r[3]]
    nat_bt = [str(r[2]).strip() for r in btrows if r[0] != "en" and r[2]]

    rel_title = str(rrow[4] or "").strip() if rrow else ""
    rel_rom = str(rrow[5] or "").strip() if rrow else ""
    title = rel_title or (en_bt or rom_bt or nat_bt or [f"RanobeDB Book #{book_id}"])[0]
    alt_title = next((t for t in (*nat_bt, rel_rom, *rom_bt) if t and t != title), "")
    all_titles = [t for t in (rel_title, rel_rom, *en_bt, *rom_bt, *nat_bt) if t]

    staff_rows = conn.execute(
        """
        SELECT DISTINCT bsa.role_type, COALESCE(NULLIF(sa.romaji, ''), sa.name)
        FROM book_staff_alias bsa
        JOIN staff_alias sa ON sa.id = bsa.staff_alias_id
        WHERE bsa.book_id = ?;
        """,
        (book_id,),
    ).fetchall()
    authors: list[str] = []
    artists: list[str] = []
    for rtype, sname in staff_rows:
        clean_nm = str(sname or "").strip()
        if not clean_nm:
            continue
        rt = str(rtype or "").lower()
        if "artist" in rt or "illust" in rt or "art" in rt:
            if clean_nm not in artists:
                artists.append(clean_nm)
        elif clean_nm not in authors:
            authors.append(clean_nm)

    publisher = ""
    if rrow is not None:
        prow = conn.execute(
            """
            SELECT COALESCE(NULLIF(p.name, ''), p.romaji)
            FROM release_publisher rp
            JOIN publisher p ON p.id = rp.publisher_id
            WHERE rp.release_id = ?
            LIMIT 1;
            """,
            (int(rrow[0]),),
        ).fetchone()
        if prow and prow[0]:
            publisher = str(prow[0]).strip()

    s_row = conn.execute(
        """
        SELECT s.id, s.c_average, s.description
        FROM series_book sb
        JOIN series s ON s.id = sb.series_id
        WHERE sb.book_id = ?
        LIMIT 1;
        """,
        (book_id,),
    ).fetchone()
    series_id = int(s_row[0]) if s_row else None
    rating = _normalize_rating(s_row[1], max_rating_scale) if s_row else 0.0

    genres: list[str] = []
    tags: list[str] = []
    if series_id is not None:
        for tname, ttype in conn.execute(
            """
            SELECT t.name, LOWER(COALESCE(t.ttype, ''))
            FROM series_tag st
            JOIN tag t ON t.id = st.tag_id
            WHERE st.series_id = ?
            ORDER BY t.name ASC;
            """,
            (series_id,),
        ):
            if tname:
                (genres if ttype == "genre" else tags).append(str(tname).strip())

    summary = (
        (str(rrow[3] or "").strip() if rrow else "")
        or str(brow[4] or "").strip()
        or (str(s_row[2] or "").strip() if s_row else "")
    )

    img_id = (rrow[7] if rrow and rrow[7] else None) or brow[6] or brow[5]
    cover_url = ""
    if img_id:
        irow = conn.execute("SELECT filename FROM image WHERE id = ?;", (img_id,)).fetchone()
        if irow and irow[0]:
            cover_url = f"https://images.ranobedb.org/{irow[0]}"

    year = _parse_year(rrow[1] if rrow else None) or _parse_year(brow[3]) or _parse_year(brow[2])
    score = (
        forced_score
        if forced_score is not None
        else score_title_and_authors(
            queries,
            all_titles,
            local_authors=local_authors,
            cand_authors=[*authors, *artists],
            target="item",
        )
    )

    return {
        "provider": "ranobedb",
        "external_id": f"book:{book_id}",
        "title": title,
        "alt_title": alt_title,
        "summary": summary,
        "publisher": publisher,
        "status": "",
        "year": year,
        "rating": rating,
        "language_iso": str(rrow[2] or "") if rrow else str(brow[1] or ""),
        "isbn": str(rrow[6] or "") if rrow else "",
        "media_format": "Light Novel",
        "authors": authors[:6],
        "artists": artists[:4],
        "genres": genres[:12],
        "tags": tags[:15],
        "cover_url": cover_url,
        "url": f"https://ranobedb.org/book/{book_id}",
        "score": score,
    }


_READERS_LOCK = threading.Lock()
_OPEN_READERS: set["RanobeDBReader"] = set()


class RanobeDBReader:
    """Reusable, mmap-backed read-only handle for fast offline RanobeDB lookups."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self.conn = _open_ro(self.db_path)
        with _READERS_LOCK:
            _OPEN_READERS.add(self)
        m_row = self.conn.execute("SELECT value FROM meta WHERE key = 'max_c_average';").fetchone()
        self.max_scale = float(m_row[0]) if m_row and m_row[0] else 10.0
        tables = {
            str(r[0])
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
            )
        }
        self._has_series_fts = "series_title_fts" in tables
        self._has_book_fts = "book_title_fts" in tables
        self._has_staff_fts = "staff_alias_fts" in tables

    def close(self) -> None:
        with _READERS_LOCK:
            _OPEN_READERS.discard(self)
        with contextlib.suppress(sqlite3.Error):
            self.conn.close()

    def search(
        self,
        query: str,
        *,
        isbns: list[str] | None = None,
        authors: list[str] | None = None,
        alt_queries: list[str] | None = None,
        target: str = "series",
        ranobedb_series_id: int | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        all_queries = [q.strip() for q in [query, *(alt_queries or [])] if q and q.strip()]
        norm_queries = list(dict.fromkeys(norm_title(q) for q in all_queries if norm_title(q)))
        clean_isbns = list(dict.fromkeys(clean_isbn(x) for x in (isbns or []) if clean_isbn(x)))
        conn = self.conn

        # ---- Item / Volume target ----
        if target == "item":
            results: list[dict[str, Any]] = []
            seen_books: set[int] = set()

            if clean_isbns:
                qm = ",".join("?" for _ in clean_isbns)
                for rid, bid in conn.execute(
                    f"""
                    SELECT r.id, rb.book_id
                    FROM release r
                    JOIN release_book rb ON rb.release_id = r.id
                    WHERE r.isbn13 IN ({qm}) AND r.hidden = 0;
                    """,
                    clean_isbns,
                ):
                    bid_i = int(bid)
                    if bid_i in seen_books:
                        continue
                    seen_books.add(bid_i)
                    hit = _hydrate_book_release(
                        conn,
                        bid_i,
                        int(rid),
                        max_rating_scale=self.max_scale,
                        queries=all_queries,
                        local_authors=authors,
                        forced_score=1.0,
                    )
                    if hit:
                        results.append(hit)
                if results:
                    return results[:limit]

            # Fast path: when parent series is already matched to RanobeDB, only score its books
            if ranobedb_series_id is not None:
                scoped_results: list[dict[str, Any]] = []
                for (bid,) in conn.execute(
                    "SELECT book_id FROM series_book WHERE series_id = ? ORDER BY sort_order ASC;",
                    (int(ranobedb_series_id),),
                ):
                    bid_i = int(bid)
                    if bid_i in seen_books:
                        continue
                    seen_books.add(bid_i)
                    hit = _hydrate_book_release(
                        conn,
                        bid_i,
                        None,
                        max_rating_scale=self.max_scale,
                        queries=all_queries,
                        local_authors=authors,
                    )
                    if hit:
                        scoped_results.append(hit)
                if scoped_results:
                    scoped_results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
                    if scoped_results[0]["score"] >= 0.78:
                        return scoped_results[:limit]
                    results.extend(scoped_results)

            cand_books: list[int] = []

            def _add_bid(bid_val: int) -> None:
                if bid_val not in seen_books:
                    seen_books.add(bid_val)
                    cand_books.append(bid_val)

            for nq in norm_queries[:3]:
                for (bid,) in conn.execute(
                    """
                    SELECT book_id FROM book_title WHERE title_norm = ?
                    UNION
                    SELECT book_id FROM book_title WHERE romaji_norm = ?
                    UNION
                    SELECT rb.book_id
                    FROM release r
                    JOIN release_book rb ON rb.release_id = r.id
                    WHERE r.hidden = 0 AND r.title_norm = ?
                    LIMIT 20;
                    """,
                    (nq, nq, nq),
                ):
                    _add_bid(int(bid))
                if len(nq) >= 5 and len(cand_books) < 25:
                    lo, hi = _prefix_bounds(nq)
                    for (bid,) in conn.execute(
                        """
                        SELECT book_id FROM book_title WHERE title_norm >= ? AND title_norm < ?
                        UNION
                        SELECT book_id FROM book_title WHERE romaji_norm >= ? AND romaji_norm < ?
                        UNION
                        SELECT rb.book_id
                        FROM release r
                        JOIN release_book rb ON rb.release_id = r.id
                        WHERE r.hidden = 0 AND r.title_norm >= ? AND r.title_norm < ?
                        LIMIT 25;
                        """,
                        (lo, hi, lo, hi, lo, hi),
                    ):
                        _add_bid(int(bid))
                if len(cand_books) < 25:
                    toks = _distinctive_tokens(nq)
                    if toks:
                        if self._has_book_fts:
                            expr = _fts_match_expr(toks)
                            if expr:
                                with contextlib.suppress(sqlite3.OperationalError):
                                    for (bid,) in conn.execute(
                                        """
                                        SELECT DISTINCT book_id FROM book_title_fts
                                        WHERE book_title_fts MATCH ?
                                        LIMIT 30;
                                        """,
                                        (expr,),
                                    ):
                                        _add_bid(int(bid))
                        else:
                            where = " AND ".join("title_norm LIKE ?" for _ in toks)
                            params = [f"%{t}%" for t in toks]
                            for (bid,) in conn.execute(
                                f"SELECT DISTINCT book_id FROM book_title WHERE {where} LIMIT 30;",
                                params,
                            ):
                                _add_bid(int(bid))

            for bid in cand_books[:35]:
                hit = _hydrate_book_release(
                    conn,
                    bid,
                    None,
                    max_rating_scale=self.max_scale,
                    queries=all_queries,
                    local_authors=authors,
                )
                if hit:
                    results.append(hit)
            results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
            return results[:limit]

        # ---- Series target ----
        isbn_series_hits: Counter[int] = Counter()
        if clean_isbns:
            for i in range(0, len(clean_isbns), 500):
                chunk = clean_isbns[i : i + 500]
                qm = ",".join("?" for _ in chunk)
                for sid, _isbn_val in conn.execute(
                    f"""
                    SELECT DISTINCT sb.series_id, r.isbn13
                    FROM release r
                    JOIN release_book rb ON rb.release_id = r.id
                    JOIN series_book sb ON sb.book_id = rb.book_id
                    WHERE r.isbn13 IN ({qm}) AND r.hidden = 0;
                    """,
                    chunk,
                ):
                    isbn_series_hits[int(sid)] += 1

        results = []
        seen_sids: set[int] = set()
        if isbn_series_hits:
            for sid, _cnt in isbn_series_hits.most_common(limit):
                seen_sids.add(sid)
                hit = _hydrate_series(
                    conn,
                    sid,
                    max_rating_scale=self.max_scale,
                    queries=all_queries,
                    local_authors=authors,
                    forced_score=1.0,
                )
                if hit:
                    results.append(hit)
            if results:
                return results[:limit]

        cand_sids: list[int] = []

        def _add_sid(sid_val: int) -> None:
            if sid_val not in seen_sids:
                seen_sids.add(sid_val)
                cand_sids.append(sid_val)

        # 1. Exact title & alias matches (B-tree indexed)
        for nq in norm_queries[:3]:
            for variant in dict.fromkeys((nq, strip_leading_article(nq))):
                if not variant:
                    continue
                for (sid,) in conn.execute(
                    """
                    SELECT series_id FROM series_title WHERE title_norm = ?
                    UNION
                    SELECT series_id FROM series_title WHERE romaji_norm = ?
                    UNION
                    SELECT series_id FROM series_alias WHERE alias_norm = ?
                    LIMIT 20;
                    """,
                    (variant, variant, variant),
                ):
                    _add_sid(int(sid))

        # 2. Start-anchored prefix matches (B-tree range indexed)
        for nq in norm_queries[:3]:
            if len(nq) < 4:
                continue
            for variant in dict.fromkeys((nq, strip_leading_article(nq))):
                if len(variant) < 4:
                    continue
                lo, hi = _prefix_bounds(variant)
                for (sid,) in conn.execute(
                    """
                    SELECT series_id FROM series_title WHERE title_norm >= ? AND title_norm < ?
                    UNION
                    SELECT series_id FROM series_title WHERE romaji_norm >= ? AND romaji_norm < ?
                    UNION
                    SELECT series_id FROM series_alias WHERE alias_norm >= ? AND alias_norm < ?
                    LIMIT 25;
                    """,
                    (lo, hi, lo, hi, lo, hi),
                ):
                    _add_sid(int(sid))

        # 3. Distinctive-token fallback (FTS5 when available, else LIKE)
        if len(cand_sids) < 15:
            for nq in norm_queries[:2]:
                toks = _distinctive_tokens(nq)
                if not toks:
                    continue
                if self._has_series_fts:
                    expr = _fts_match_expr(toks)
                    if expr:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for (sid,) in conn.execute(
                                """
                                SELECT DISTINCT series_id FROM series_title_fts
                                WHERE series_title_fts MATCH ?
                                LIMIT 30;
                                """,
                                (expr,),
                            ):
                                _add_sid(int(sid))
                else:
                    w_title = " AND ".join("title_norm LIKE ?" for _ in toks)
                    w_rom = " AND ".join("romaji_norm LIKE ?" for _ in toks)
                    params = [f"%{t}%" for t in toks]
                    for (sid,) in conn.execute(
                        f"""
                        SELECT DISTINCT series_id FROM series_title
                        WHERE ({w_title}) OR ({w_rom})
                        LIMIT 30;
                        """,
                        [*params, *params],
                    ):
                        _add_sid(int(sid))

        # 4. Author-assisted discovery (FTS5 when available, else LIKE)
        if authors and len(cand_sids) < 25:
            for tset in _author_token_sets(authors)[:2]:
                longest = sorted(tset, key=len, reverse=True)[:2]
                if not longest or len(longest[0]) < 4:
                    continue
                if self._has_staff_fts:
                    expr = _fts_match_expr(longest)
                    if expr:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for (sid,) in conn.execute(
                                """
                                SELECT DISTINCT sb.series_id
                                FROM staff_alias_fts fts
                                JOIN book_staff_alias bsa ON bsa.staff_alias_id = fts.staff_alias_id
                                JOIN series_book sb ON sb.book_id = bsa.book_id
                                WHERE staff_alias_fts MATCH ?
                                LIMIT 30;
                                """,
                                (expr,),
                            ):
                                _add_sid(int(sid))
                else:
                    w = " AND ".join("romaji_norm LIKE ?" for _ in longest)
                    p = [f"%{t}%" for t in longest]
                    for (sid,) in conn.execute(
                        f"""
                        SELECT DISTINCT sb.series_id
                        FROM staff_alias sa
                        JOIN book_staff_alias bsa ON bsa.staff_alias_id = sa.id
                        JOIN series_book sb ON sb.book_id = bsa.book_id
                        WHERE {w}
                        LIMIT 30;
                        """,
                        p,
                    ):
                        _add_sid(int(sid))

        for sid in cand_sids[:40]:
            hit = _hydrate_series(
                conn,
                sid,
                max_rating_scale=self.max_scale,
                queries=all_queries,
                local_authors=authors,
            )
            if hit:
                results.append(hit)

        results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
        return results[:limit]


def _close_all_readers() -> None:
    with _READERS_LOCK:
        readers = list(_OPEN_READERS)
        _OPEN_READERS.clear()
    for reader in readers:
        with contextlib.suppress(sqlite3.Error):
            reader.conn.close()


atexit.register(_close_all_readers)

_THREAD_READERS = threading.local()


def _get_cached_reader(db_path: str) -> RanobeDBReader | None:
    if not db_path or not os.path.isfile(db_path):
        return None
    abs_p = os.path.abspath(db_path)
    try:
        st = os.stat(abs_p)
        sig = (st.st_mtime_ns, st.st_ino)
    except OSError:
        return None
    cache: dict[str, tuple[tuple[int, int], RanobeDBReader]] | None = getattr(
        _THREAD_READERS, "cache", None
    )
    if cache is None:
        cache = {}
        _THREAD_READERS.cache = cache
    cached = cache.get(abs_p)
    if cached is not None:
        old_sig, reader = cached
        if old_sig == sig:
            return reader
        reader.close()
    reader = RanobeDBReader(abs_p)
    cache[abs_p] = (sig, reader)
    return reader


def search_ranobedb_local(
    db_path: str,
    query: str,
    *,
    isbns: list[str] | None = None,
    authors: list[str] | None = None,
    alt_queries: list[str] | None = None,
    target: str = "series",
    ranobedb_series_id: int | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Instant offline RanobeDB search backed by a thread-local mmap connection."""
    reader = _get_cached_reader(db_path)
    if reader is None:
        return []
    return reader.search(
        query,
        isbns=isbns,
        authors=authors,
        alt_queries=alt_queries,
        target=target,
        ranobedb_series_id=ranobedb_series_id,
        limit=limit,
    )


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
