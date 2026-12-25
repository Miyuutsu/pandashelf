"""WAL-mode SQLite state databases (ledger.sqlite, pipeline.sqlite) and shared pipeline helpers."""

import atexit
import contextlib
import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_WRITE_LOCK = threading.Lock()
_OPEN_CONNS: set[sqlite3.Connection] = set()
_MAX_BENCODE_DEPTH = 64


def _close_all_conns() -> None:
    with _WRITE_LOCK:
        conns = list(_OPEN_CONNS)
        _OPEN_CONNS.clear()
    for conn in conns:
        with contextlib.suppress(sqlite3.Error):
            conn.close()


atexit.register(_close_all_conns)


class _TrackedConnection(sqlite3.Connection):
    def close(self) -> None:
        with _WRITE_LOCK:
            _OPEN_CONNS.discard(self)
        super().close()


def open_wal_db(db_path: str | Path) -> sqlite3.Connection:
    """Opens a WAL-mode SQLite database with busy_timeout and registers cleanup on exit."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30.0, factory=_TrackedConnection)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    with _WRITE_LOCK:
        _OPEN_CONNS.add(conn)
    return conn


def init_ledger_db(db_path: str | Path) -> sqlite3.Connection:
    """Initializes state/ledger.sqlite (permanent acquisition & packaging ledger)."""
    conn = open_wal_db(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS acquired (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL DEFAULT 'local',
            source_id TEXT NOT NULL DEFAULT '',
            lineage_root TEXT NOT NULL DEFAULT '',
            info_hash TEXT NOT NULL DEFAULT '',
            orig_filename TEXT NOT NULL DEFAULT '',
            orig_size INTEGER NOT NULL DEFAULT 0,
            orig_file_count INTEGER NOT NULL DEFAULT 0,
            final_path TEXT UNIQUE NOT NULL,
            fingerprint TEXT NOT NULL DEFAULT '',
            packaged INTEGER NOT NULL DEFAULT 0,
            package_format TEXT NOT NULL DEFAULT '',
            acquired_at INTEGER NOT NULL DEFAULT 0,
            packaged_at INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT ''
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_acquired_hash_unique
            ON acquired(source, source_id, info_hash)
            WHERE info_hash != '';
        CREATE INDEX IF NOT EXISTS idx_acquired_source_id ON acquired(source, source_id);
        CREATE INDEX IF NOT EXISTS idx_acquired_lineage ON acquired(lineage_root);
        CREATE INDEX IF NOT EXISTS idx_acquired_hash ON acquired(info_hash);
        CREATE INDEX IF NOT EXISTS idx_acquired_orig_name ON acquired(orig_filename);
        CREATE INDEX IF NOT EXISTS idx_acquired_fp ON acquired(fingerprint);
    """)
    conn.commit()
    return conn


def init_pipeline_db(db_path: str | Path) -> sqlite3.Connection:
    """Initializes state/pipeline.sqlite (ephemeral operational state replacing text handoffs)."""
    conn = open_wal_db(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS torrent_files (
            path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL DEFAULT 0,
            fsize INTEGER NOT NULL DEFAULT 0,
            valid INTEGER NOT NULL DEFAULT 0,
            info_hash TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            payload_size INTEGER NOT NULL DEFAULT 0,
            file_count INTEGER NOT NULL DEFAULT 0,
            pool_priority INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS queue_items (
            info_hash TEXT PRIMARY KEY,
            gid INTEGER,
            lineage_root INTEGER,
            torrent_path TEXT NOT NULL,
            target_name TEXT NOT NULL,
            target_subdir TEXT NOT NULL DEFAULT '',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            file_count INTEGER NOT NULL DEFAULT 0,
            priority INTEGER NOT NULL DEFAULT 0,
            is_collision INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS api_checks (
            gid INTEGER PRIMARY KEY,
            token TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            torrents_found INTEGER NOT NULL DEFAULT 0,
            checked_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS package_jobs (
            rel_path TEXT PRIMARY KEY,
            real_path TEXT NOT NULL DEFAULT '',
            stage TEXT NOT NULL DEFAULT '',
            tmp_path TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_tor_hash ON torrent_files(info_hash);
        CREATE INDEX IF NOT EXISTS idx_tor_name ON torrent_files(name);
        CREATE INDEX IF NOT EXISTS idx_queue_status ON queue_items(status, priority DESC);
        CREATE INDEX IF NOT EXISTS idx_queue_gid ON queue_items(gid);
        CREATE INDEX IF NOT EXISTS idx_api_status ON api_checks(status);
    """)
    conn.commit()
    return conn


def _merge_source_name(existing_source: str, incoming_source: str) -> str:
    if existing_source == "ehentai" or incoming_source == "ehentai":
        return "ehentai"
    if existing_source not in ("", "local", "comicinfo") and incoming_source in (
        "",
        "local",
        "comicinfo",
    ):
        return existing_source
    return incoming_source if (incoming_source and incoming_source != "local") else existing_source


def upsert_ledger_record(conn: sqlite3.Connection, rec: dict[str, Any]) -> None:
    """Inserts or updates an acquired item in state/ledger.sqlite, preserving original identity."""
    now = int(time.time())
    source = str(rec.get("source") or "local")
    source_id = str(rec.get("source_id") or "")
    lineage_root = str(rec.get("lineage_root") or "")
    info_hash = str(rec.get("info_hash") or "").lower()
    orig_filename = str(rec.get("orig_filename") or "")
    orig_size = int(rec.get("orig_size") or 0)
    orig_file_count = int(rec.get("orig_file_count") or 0)
    final_path = str(rec["final_path"]).replace("\\", "/")
    fingerprint = str(rec.get("fingerprint") or "")
    packaged = int(rec.get("packaged") or 0)
    package_format = str(rec.get("package_format") or "")
    acquired_at = int(rec.get("acquired_at") or now)
    packaged_at = int(rec.get("packaged_at") or 0)
    notes = str(rec.get("notes") or "")

    # Avoid violating idx_acquired_hash_unique across both direct inserts and ON CONFLICT merges
    path_row = conn.execute(
        "SELECT source, source_id, info_hash FROM acquired WHERE final_path = ?;",
        (final_path,),
    ).fetchone()
    eff_source = _merge_source_name(str(path_row[0]), source) if path_row else source
    eff_source_id = source_id or (str(path_row[1]) if path_row else "")
    eff_hash = info_hash or (str(path_row[2]) if path_row else "")

    if eff_hash:
        owner = conn.execute(
            "SELECT final_path FROM acquired WHERE source = ? AND source_id = ? AND info_hash = ?;",
            (eff_source, eff_source_id, eff_hash),
        ).fetchone()
        if owner and str(owner[0]) != final_path:
            if path_row is None:
                final_path = str(owner[0])
            else:
                # Another row already owns this (source, source_id, info_hash); skip duplicating hash
                info_hash = ""

    conn.execute(
        """
        INSERT INTO acquired (
            source, source_id, lineage_root, info_hash,
            orig_filename, orig_size, orig_file_count,
            final_path, fingerprint, packaged, package_format,
            acquired_at, packaged_at, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(final_path) DO UPDATE SET
            source = CASE
                WHEN acquired.source = 'ehentai' THEN 'ehentai'
                WHEN excluded.source = 'ehentai' THEN 'ehentai'
                WHEN acquired.source NOT IN ('', 'local', 'comicinfo')
                     AND excluded.source IN ('', 'local', 'comicinfo')
                THEN acquired.source
                ELSE COALESCE(NULLIF(excluded.source, 'local'), acquired.source)
            END,
            source_id = COALESCE(NULLIF(excluded.source_id, ''), acquired.source_id),
            lineage_root = COALESCE(NULLIF(excluded.lineage_root, ''), acquired.lineage_root),
            info_hash = COALESCE(NULLIF(excluded.info_hash, ''), acquired.info_hash),
            orig_filename = COALESCE(NULLIF(acquired.orig_filename, ''), excluded.orig_filename),
            orig_size = CASE WHEN acquired.orig_size > 0 THEN acquired.orig_size ELSE excluded.orig_size END,
            orig_file_count = CASE WHEN acquired.orig_file_count > 0 THEN acquired.orig_file_count ELSE excluded.orig_file_count END,
            fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), acquired.fingerprint),
            packaged = MAX(acquired.packaged, excluded.packaged),
            package_format = COALESCE(NULLIF(excluded.package_format, ''), acquired.package_format),
            packaged_at = CASE WHEN excluded.packaged_at > 0 THEN excluded.packaged_at ELSE acquired.packaged_at END,
            notes = COALESCE(NULLIF(excluded.notes, ''), acquired.notes)
        """,
        (
            source,
            source_id,
            lineage_root,
            info_hash,
            orig_filename,
            orig_size,
            orig_file_count,
            final_path,
            fingerprint,
            packaged,
            package_format,
            acquired_at,
            packaged_at,
            notes,
        ),
    )


def disk_order_key(path: str | Path) -> str:
    """Returns underlying symlink target path for sequential HDD traversal without extra stat calls."""
    p = str(path)
    try:
        return os.path.realpath(p) if os.path.islink(p) else p
    except OSError:
        return p


def sort_paths_by_disk_order(paths: Iterable[str | Path]) -> list[str]:
    """Orders paths by their underlying physical path to minimize HDD seeks."""
    return sorted((str(p) for p in paths), key=disk_order_key)


def resolve_log_path(logs_dir: str | Path, explicit_path: str | None, default_name: str) -> Path:
    """Routes default log/report files into logs_dir while honoring explicit user paths."""
    target = Path(explicit_path).expanduser() if explicit_path else (Path(logs_dir) / default_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def parse_torrent_bytes(data: bytes) -> dict[str, Any] | None:
    """Parses raw bencoded .torrent bytes and returns info_hash, name, payload_size, and file_count."""
    n = len(data)
    if n < 50 or data[0:1] != b"d":
        return None

    info_span: list[int | None] = [None, None]

    def decode(pos: int, depth: int) -> tuple[Any, int]:
        if depth > _MAX_BENCODE_DEPTH:
            raise ValueError("Bencode nesting too deep")
        ch = data[pos : pos + 1]
        if ch == b"i":
            end = data.index(b"e", pos + 1)
            return int(data[pos + 1 : end]), end + 1
        if ch == b"l":
            pos += 1
            out: list[Any] = []
            while data[pos : pos + 1] != b"e":
                val, pos = decode(pos, depth + 1)
                out.append(val)
            return out, pos + 1
        if ch == b"d":
            pos += 1
            out_d: dict[Any, Any] = {}
            while data[pos : pos + 1] != b"e":
                key, pos = decode(pos, depth + 1)
                val_start = pos
                val, pos = decode(pos, depth + 1)
                if depth == 0 and key == b"info":
                    info_span[0] = val_start
                    info_span[1] = pos
                if key != b"pieces":
                    out_d[key] = val
            return out_d, pos + 1
        if b"0" <= ch <= b"9":
            colon = data.index(b":", pos)
            length = int(data[pos:colon])
            if length < 0:
                raise ValueError("Negative bencode string length")
            start = colon + 1
            end = start + length
            if end > n:
                raise ValueError("Truncated bencode string")
            return data[start:end], end
        raise ValueError(f"Bad bencode token at {pos}")

    try:
        meta, _ = decode(0, 0)
        info = meta.get(b"info") if isinstance(meta, dict) else None
        if info_span[0] is None or info_span[1] is None or not isinstance(info, dict):
            return None
        ih = hashlib.sha1(data[info_span[0] : info_span[1]]).hexdigest().lower()
        raw_name = info.get(b"name.utf-8") or info.get(b"name") or b""
        name = (
            raw_name.decode("utf-8", errors="replace")
            if isinstance(raw_name, bytes)
            else str(raw_name)
        )
        if b"files" in info and isinstance(info[b"files"], list):
            size = sum(int(x.get(b"length", 0)) for x in info[b"files"] if isinstance(x, dict))
            fcount = len(info[b"files"])
        else:
            raw_len = info.get(b"length", 0)
            size = int(raw_len) if isinstance(raw_len, int) else 0
            fcount = 1
        return {
            "info_hash": ih,
            "name": name,
            "payload_size": size,
            "file_count": fcount,
        }
    except Exception:
        return None


def parse_torrent_file(path: str) -> tuple[str, dict[str, Any] | None]:
    """Reads and parses a .torrent file on disk; safe for ProcessPoolExecutor workers."""
    try:
        st = os.stat(path)
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return path, None

    parsed = parse_torrent_bytes(data)
    if not parsed:
        return path, {"valid": False, "mtime_ns": st.st_mtime_ns, "fsize": st.st_size}
    return path, {
        "valid": True,
        "mtime_ns": st.st_mtime_ns,
        "fsize": st.st_size,
        "path": os.path.abspath(path),
        **parsed,
    }
