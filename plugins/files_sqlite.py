"""Portable source-agnostic files.sqlite metadata provider and schema helpers."""

import contextlib
import json
import math
import os
import sqlite3
from typing import Any

from modules.database import open_master_ro
from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "" or isinstance(val, bool):
        return default
    with contextlib.suppress(TypeError, ValueError):
        return int(val)
    with contextlib.suppress(TypeError, ValueError):
        f = float(val)
        return int(f) if math.isfinite(f) else default
    return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return default
    with contextlib.suppress(TypeError, ValueError):
        f = float(val)
        return f if math.isfinite(f) else default
    return default


def init_files_db(db_path: str) -> sqlite3.Connection:
    """Creates or opens a portable files.sqlite manifest database for writing."""
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE,
            filename TEXT DEFAULT '',
            fingerprint TEXT DEFAULT '',
            source TEXT DEFAULT '',
            source_id TEXT DEFAULT '',
            title TEXT DEFAULT '',
            alt_title TEXT DEFAULT '',
            series TEXT DEFAULT '',
            volume TEXT DEFAULT '',
            number TEXT DEFAULT '',
            category TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            language_iso TEXT DEFAULT '',
            rtl INTEGER,
            posted INTEGER DEFAULT 0,
            rating REAL DEFAULT 0.0,
            page_count INTEGER DEFAULT 0,
            age_rating TEXT DEFAULT '',
            publisher TEXT DEFAULT '',
            isbn TEXT DEFAULT '',
            media_type TEXT DEFAULT '',
            sort_order REAL DEFAULT 0.0,
            urls_json TEXT DEFAULT '[]',
            extra_json TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ns TEXT NOT NULL,
            tag TEXT NOT NULL,
            full_tag TEXT UNIQUE NOT NULL
        );

        CREATE TABLE IF NOT EXISTS entry_tags (
            entry_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            PRIMARY KEY (entry_id, tag_id)
        );

        CREATE INDEX IF NOT EXISTS idx_entries_path ON entries(path);
        CREATE INDEX IF NOT EXISTS idx_entries_filename ON entries(filename);
        CREATE INDEX IF NOT EXISTS idx_entries_fp ON entries(fingerprint);
        CREATE INDEX IF NOT EXISTS idx_entry_tags_entry ON entry_tags(entry_id);
    """)

    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(entries);")}
    for col, col_def in (
        ("publisher", "TEXT DEFAULT ''"),
        ("isbn", "TEXT DEFAULT ''"),
        ("media_type", "TEXT DEFAULT ''"),
        ("sort_order", "REAL DEFAULT 0.0"),
    ):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE entries ADD COLUMN {col} {col_def};")

    conn.commit()
    return conn


def upsert_entry(conn: sqlite3.Connection, rec: dict[str, Any]) -> int:
    """Inserts or updates one manifest entry + normalized tags in files.sqlite."""
    raw_path = str(rec.get("path") or "").replace("\\", "/").strip()
    filename = str(rec.get("filename") or (os.path.basename(raw_path) if raw_path else "")).strip()
    fp = str(rec.get("fingerprint") or "").strip()
    path_key = raw_path or None

    rtl_raw = rec.get("rtl")
    rtl_val = None if rtl_raw is None else (1 if rtl_raw else 0)

    urls = rec.get("urls") or []
    if isinstance(urls, str):
        urls = [u for u in urls.split() if u]
    extra = rec.get("extra") if isinstance(rec.get("extra"), dict) else {}

    title = str(rec.get("title") or "")
    alt_title = str(
        rec.get("alt_title") or rec.get("localized_series") or rec.get("title_jpn") or ""
    )
    series = str(rec.get("series") or "")
    volume = str(rec.get("volume") or "")
    number = str(rec.get("number") or "")
    if series == title and not volume and not number:
        series = ""

    sort_order = _safe_float(rec.get("sort_order"))

    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO entries (
            path, filename, fingerprint, source, source_id,
            title, alt_title, series, volume, number,
            category, summary, language_iso, rtl, posted,
            rating, page_count, age_rating, publisher, isbn,
            media_type, sort_order, urls_json, extra_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            filename = excluded.filename,
            fingerprint = excluded.fingerprint,
            source = excluded.source,
            source_id = excluded.source_id,
            title = excluded.title,
            alt_title = excluded.alt_title,
            series = excluded.series,
            volume = excluded.volume,
            number = excluded.number,
            category = excluded.category,
            summary = excluded.summary,
            language_iso = excluded.language_iso,
            rtl = excluded.rtl,
            posted = excluded.posted,
            rating = excluded.rating,
            page_count = excluded.page_count,
            age_rating = excluded.age_rating,
            publisher = excluded.publisher,
            isbn = excluded.isbn,
            media_type = excluded.media_type,
            sort_order = excluded.sort_order,
            urls_json = excluded.urls_json,
            extra_json = excluded.extra_json
        """,
        (
            path_key,
            filename,
            fp,
            str(rec.get("source") or ""),
            str(rec.get("source_id") or ""),
            title,
            alt_title,
            series,
            volume,
            number,
            str(rec.get("category") or ""),
            str(rec.get("summary") or ""),
            str(rec.get("language_iso") or ""),
            rtl_val,
            _safe_int(rec.get("posted")),
            _safe_float(rec.get("rating")),
            max(0, _safe_int(rec.get("page_count"))),
            str(rec.get("age_rating") or ""),
            str(rec.get("publisher") or ""),
            str(rec.get("isbn") or ""),
            str(rec.get("media_type") or ""),
            sort_order,
            json.dumps(urls, ensure_ascii=False),
            json.dumps(extra, ensure_ascii=False),
        ),
    )

    if path_key:
        entry_id = cur.execute("SELECT id FROM entries WHERE path = ?;", (path_key,)).fetchone()[0]
    else:
        entry_id = int(cur.lastrowid or 0)

    tag_pairs = normalize_tag_list(rec.get("tags"))
    creators = rec.get("creators")
    if isinstance(creators, dict):
        for role, names in creators.items():
            tag_pairs.update(normalize_tag_list(names, default_ns=str(role).lower()))
    tag_pairs.update(normalize_tag_list(rec.get("characters"), default_ns="character"))
    tag_pairs.update(normalize_tag_list(rec.get("parodies"), default_ns="parody"))

    cur.execute("DELETE FROM entry_tags WHERE entry_id = ?;", (entry_id,))
    for ns, val in tag_pairs:
        full = f"{ns}:{val}"
        cur.execute(
            "INSERT OR IGNORE INTO tags (ns, tag, full_tag) VALUES (?, ?, ?);", (ns, val, full)
        )
        tid = cur.execute("SELECT id FROM tags WHERE full_tag = ?;", (full,)).fetchone()[0]
        cur.execute(
            "INSERT OR IGNORE INTO entry_tags (entry_id, tag_id) VALUES (?, ?);", (entry_id, tid)
        )
    return entry_id


class Provider(MetadataProvider):
    name = "files_sqlite"

    def __init__(self, paths, config):
        super().__init__(paths, config)
        self._by_path: dict[str, MetadataRecord] = {}
        self._by_fp: dict[str, MetadataRecord] = {}
        self._by_name: dict[str, MetadataRecord] = {}

    def is_available(self) -> bool:
        return bool(self.paths.files_db) and os.path.isfile(self.paths.files_db)

    def prepare(self, items: list[DiskItem]) -> None:
        self._by_path.clear()
        self._by_fp.clear()
        self._by_name.clear()
        if not items or not self.is_available():
            return

        rows_by_id: dict[int, dict[str, Any]] = {}
        tags_by_entry: dict[int, set[tuple[str, str]]] = {}

        conn = open_master_ro(self.paths.files_db)
        try:
            cur = conn.cursor()
            tables = {
                str(r[0])
                for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
            }
            if "entries" not in tables:
                return

            avail = {r[1] for r in cur.execute("PRAGMA table_info(entries);")}
            wanted_cols = (
                "id",
                "path",
                "filename",
                "fingerprint",
                "source",
                "source_id",
                "title",
                "alt_title",
                "series",
                "volume",
                "number",
                "category",
                "summary",
                "language_iso",
                "rtl",
                "posted",
                "rating",
                "page_count",
                "age_rating",
                "publisher",
                "isbn",
                "media_type",
                "sort_order",
                "urls_json",
                "extra_json",
            )
            cols = [c for c in wanted_cols if c in avail]
            if "id" not in cols:
                return
            col_sql = ", ".join(cols)

            def fetch_by(field_name: str, values: list[str]) -> None:
                if field_name not in avail:
                    return
                uniq = list({v for v in values if v})
                for i in range(0, len(uniq), 900):
                    chunk = uniq[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for row in cur.execute(
                        f"SELECT {col_sql} FROM entries WHERE {field_name} IN ({qm});", chunk
                    ):
                        d = dict(zip(cols, row, strict=True))
                        rows_by_id[d["id"]] = d

            fetch_by("path", [it.rel_path.replace("\\", "/") for it in items])
            fetch_by("fingerprint", [it.fingerprint for it in items if it.fingerprint])
            fetch_by("filename", [it.name for it in items])

            if not rows_by_id:
                return

            tags_by_entry = {eid: set() for eid in rows_by_id}
            if {"entry_tags", "tags"}.issubset(tables):
                eids = list(rows_by_id.keys())
                for i in range(0, len(eids), 900):
                    chunk = eids[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for eid, ns, val in cur.execute(
                        f"""
                        SELECT et.entry_id, t.ns, t.tag
                        FROM entry_tags et
                        JOIN tags t ON t.id = et.tag_id
                        WHERE et.entry_id IN ({qm});
                        """,
                        chunk,
                    ):
                        if ns and val:
                            tags_by_entry[eid].add((str(ns), str(val)))
        finally:
            conn.close()

        for eid, d in rows_by_id.items():
            urls: list[str] = []
            with contextlib.suppress(Exception):
                parsed_u = json.loads(d.get("urls_json") or "[]")
                if isinstance(parsed_u, list):
                    urls = [str(u) for u in parsed_u if u]

            extra: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                parsed_e = json.loads(d.get("extra_json") or "{}")
                if isinstance(parsed_e, dict):
                    extra = parsed_e
            if d.get("media_type"):
                extra.setdefault("media_type", str(d["media_type"]))

            rtl_val = None if d.get("rtl") is None else bool(d["rtl"])
            rec = MetadataRecord(
                source=d.get("source") or "",
                source_id=d.get("source_id") or "",
                title=d.get("title") or "",
                alt_title=d.get("alt_title") or "",
                series=d.get("series") or "",
                volume=d.get("volume") or "",
                number=d.get("number") or "",
                category=d.get("category") or "",
                summary=d.get("summary") or "",
                language_iso=d.get("language_iso") or "",
                rtl=rtl_val,
                posted=_safe_int(d.get("posted")),
                rating=_safe_float(d.get("rating")),
                page_count=max(0, _safe_int(d.get("page_count"))),
                age_rating=d.get("age_rating") or "",
                publisher=str(d.get("publisher") or ""),
                isbn=str(d.get("isbn") or ""),
                sort_order=_safe_float(d.get("sort_order")),
                urls=urls,
                tags=tags_by_entry.get(eid, set()),
                extra=extra,
            )

            if d.get("path"):
                self._by_path[str(d["path"]).replace("\\", "/")] = rec
            if d.get("fingerprint"):
                self._by_fp[str(d["fingerprint"])] = rec
            if d.get("filename"):
                self._by_name.setdefault(str(d["filename"]), rec)

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        rel_norm = item.rel_path.replace("\\", "/")
        if rel_norm in self._by_path:
            return self._by_path[rel_norm]
        if item.fingerprint and item.fingerprint in self._by_fp:
            return self._by_fp[item.fingerprint]
        return self._by_name.get(item.name)

    def close(self) -> None:
        self._by_path.clear()
        self._by_fp.clear()
        self._by_name.clear()
