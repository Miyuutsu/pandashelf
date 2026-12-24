"""Exports local_library.sqlite into portable files.sqlite, files.jsonl, or files.jsonl.gz."""

import contextlib
import gzip
import json
import os
import time
from collections import defaultdict
from typing import Any

from modules.config import AppPaths
from modules.database import open_master_ro
from modules.utils import fmt_bytes
from plugins.files_sqlite import init_files_db, upsert_entry


def _unlink_sqlite_files(base_path: str) -> None:
    for p in (base_path, base_path + "-wal", base_path + "-shm"):
        with contextlib.suppress(OSError):
            if os.path.lexists(p):
                os.remove(p)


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
        avail_cols = {r[1] for r in conn.execute("PRAGMA table_info(items);")}

        def _opt(col: str, default_sql: str) -> str:
            return col if col in avail_cols else default_sql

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
        for iid, full_tag in conn.execute(
            "SELECT item_id, full_tag FROM item_tags ORDER BY full_tag;"
        ):
            tags_by_item[int(iid)].append(str(full_tag))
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
                iid = int(row[0])
                urls: list[str] = []
                with contextlib.suppress(Exception):
                    urls = json.loads(row[19] or "[]")
                extra: dict[str, Any] = {}
                with contextlib.suppress(Exception):
                    extra = json.loads(row[20] or "{}")
                upsert_entry(
                    fconn,
                    {
                        "path": row[1],
                        "filename": row[2],
                        "fingerprint": row[3],
                        "source": row[4],
                        "source_id": row[5],
                        "title": row[6],
                        "alt_title": row[7],
                        "series": row[8],
                        "volume": row[9],
                        "number": row[10],
                        "category": row[11],
                        "summary": row[12],
                        "language_iso": row[13],
                        "rtl": None if row[14] is None else bool(row[14]),
                        "posted": row[15],
                        "rating": row[16],
                        "page_count": row[17],
                        "age_rating": row[18],
                        "publisher": row[21],
                        "isbn": row[22],
                        "media_type": row[23],
                        "sort_order": row[24],
                        "urls": urls,
                        "tags": tags_by_item.get(iid, []),
                        "extra": extra,
                    },
                )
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
                    iid = int(row[0])
                    urls = []
                    with contextlib.suppress(Exception):
                        urls = json.loads(row[19] or "[]")
                    extra = {}
                    with contextlib.suppress(Exception):
                        extra = json.loads(row[20] or "{}")

                    # Omit empty fields to keep JSONL compact
                    rec: dict[str, Any] = {"path": row[1]}
                    for k, v in (
                        ("fingerprint", row[3]),
                        ("source", row[4]),
                        ("source_id", row[5]),
                        ("title", row[6]),
                        ("alt_title", row[7]),
                        ("series", row[8]),
                        ("volume", row[9]),
                        ("number", row[10]),
                        ("category", row[11]),
                        ("summary", row[12]),
                        ("language_iso", row[13]),
                        ("posted", row[15]),
                        ("rating", row[16]),
                        ("page_count", row[17]),
                        ("age_rating", row[18]),
                        ("publisher", row[21]),
                        ("isbn", row[22]),
                        ("media_type", row[23]),
                        ("sort_order", row[24]),
                        ("urls", urls),
                        ("tags", tags_by_item.get(iid, [])),
                        ("extra", extra),
                    ):
                        if v:
                            rec[k] = v
                    if row[14] is not None:
                        rec["rtl"] = bool(row[14])
                    f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            os.replace(tmp_path, out_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
            raise

    sz = os.path.getsize(out_path)
    print(f"[✓] Exported {len(items):,} entries ({fmt_bytes(sz)}) in {time.monotonic() - t0:.2f}s.")
