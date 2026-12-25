"""Exports local_library.sqlite into portable files.sqlite, files.jsonl, or files.jsonl.gz."""

import contextlib
import gzip
import json
import os
import sqlite3
import time
from collections import defaultdict
from typing import Any

from core.config import AppPaths
from core.database import open_master_ro
from core.utils import fmt_bytes
from plugins.files_sqlite import init_files_db, upsert_entry


def _unlink_sqlite_files(base_path: str) -> None:
    for p in (base_path, base_path + "-wal", base_path + "-shm"):
        with contextlib.suppress(OSError):
            if os.path.lexists(p):
                os.remove(p)


def _row_to_manifest_dict(row: sqlite3.Row, tags: list[str]) -> dict[str, Any]:
    urls: list[str] = []
    with contextlib.suppress(Exception):
        parsed_u = json.loads(row["urls_json"] or "[]")
        if isinstance(parsed_u, list):
            urls = parsed_u
    extra: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        parsed_e = json.loads(row["extra_json"] or "{}")
        if isinstance(parsed_e, dict):
            extra = parsed_e

    return {
        "path": row["rel_path"],
        "filename": row["name"],
        "fingerprint": row["fingerprint"],
        "source": row["source"],
        "source_id": row["source_id"],
        "title": row["title"],
        "alt_title": row["alt_title"],
        "series": row["series"],
        "volume": row["volume"],
        "number": row["number"],
        "category": row["category"],
        "summary": row["summary"],
        "language_iso": row["language_iso"],
        "rtl": None if row["rtl"] is None else bool(row["rtl"]),
        "posted": row["posted"],
        "rating": row["rating"],
        "page_count": row["filecount"],
        "age_rating": row["age_rating"],
        "publisher": row["publisher"],
        "isbn": row["isbn"],
        "media_type": row["media_type"],
        "sort_order": row["sort_order"],
        "urls": urls,
        "tags": tags,
        "extra": extra,
    }


def _compact_jsonl_record(full: dict[str, Any]) -> dict[str, Any]:
    """Drops empty fields and filename from a manifest entry to keep JSONL compact."""
    rec: dict[str, Any] = {"path": full["path"]}
    for k, v in full.items():
        if k in ("path", "filename", "rtl"):
            continue
        if v:
            rec[k] = v
    if full["rtl"] is not None:
        rec["rtl"] = full["rtl"]
    return rec


def run_export_manifest(paths: AppPaths, _config: dict[str, Any], args: Any) -> None:
    if not os.path.isfile(paths.local_db):
        print(
            f"[ERROR] Local library DB not found: {paths.local_db}. "
            "Run `pandashelf_cli.py scan` or `pandashelf_ui.py` once to index."
        )
        return

    t0 = time.monotonic()
    conn = open_master_ro(paths.local_db)
    try:
        avail_cols = {r["name"] for r in conn.execute("PRAGMA table_info(items);")}

        def _opt(col: str, default_sql: str) -> str:
            return col if col in avail_cols else f"{default_sql} AS {col}"

        items = conn.execute(
            f"""
            SELECT id, rel_path, name, fingerprint, source, source_id,
                   title, alt_title, series, volume, number,
                   category, summary, language_iso, rtl, posted,
                   rating, filecount, age_rating, urls_json, extra_json,
                   {_opt("publisher", "''")},
                   {_opt("isbn", "''")},
                   {_opt("media_type", "'comic'")},
                   {_opt("sort_order", "0.0")}
            FROM items
            ORDER BY rel_path;
            """
        ).fetchall()

        tags_by_item: dict[int, list[str]] = defaultdict(list)
        for r in conn.execute("SELECT item_id, full_tag FROM item_tags ORDER BY full_tag;"):
            tags_by_item[int(r["item_id"])].append(str(r["full_tag"]))
    finally:
        conn.close()

    fmt = args.format
    if args.out:
        out_path = os.path.abspath(args.out)
    elif fmt == "sqlite":
        out_path = paths.files_db or os.path.join(paths.base_dir, "files.sqlite")
    elif fmt == "jsonl.gz":
        base_j = paths.files_jsonl or os.path.join(paths.base_dir, "files.jsonl")
        out_path = base_j if base_j.endswith(".gz") else (base_j + ".gz")
    else:
        out_path = paths.files_jsonl or os.path.join(paths.base_dir, "files.jsonl")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    print(f"[*] Exporting {len(items):,} items -> {out_path} ({fmt})...")

    if fmt == "sqlite":
        target_db = f"{out_path}.tmp.{os.getpid()}" if args.fresh else out_path
        if args.fresh:
            _unlink_sqlite_files(target_db)
        fconn = init_files_db(target_db)
        try:
            for row in items:
                iid = int(row["id"])
                upsert_entry(fconn, _row_to_manifest_dict(row, tags_by_item.get(iid, [])))
            fconn.commit()
            if args.fresh:
                fconn.execute("PRAGMA journal_mode = DELETE;")
        except Exception:
            fconn.close()
            if args.fresh:
                _unlink_sqlite_files(target_db)
            raise
        else:
            fconn.close()

        if args.fresh:
            for sidecar in (out_path + "-wal", out_path + "-shm"):
                with contextlib.suppress(OSError):
                    if os.path.lexists(sidecar):
                        os.remove(sidecar)
            os.replace(target_db, out_path)
    else:
        tmp_path = f"{out_path}.tmp.{os.getpid()}"
        opener = gzip.open if fmt == "jsonl.gz" else open
        try:
            with opener(tmp_path, "wt", encoding="utf-8") as f:
                for row in items:
                    iid = int(row["id"])
                    rec = _compact_jsonl_record(
                        _row_to_manifest_dict(row, tags_by_item.get(iid, []))
                    )
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            os.replace(tmp_path, out_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
            raise

    sz = os.path.getsize(out_path)
    print(f"[✓] Exported {len(items):,} entries ({fmt_bytes(sz)}) in {time.monotonic() - t0:.2f}s.")
