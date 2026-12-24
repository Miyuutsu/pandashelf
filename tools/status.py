"""Read-only health dashboard for pandashelf databases, ledger, and pipeline queues."""

import contextlib
import os
import sqlite3
from typing import Any

from modules.config import AppPaths
from modules.database import open_master_ro
from modules.utils import fmt_bytes


def _safe_file_size(path: str) -> str:
    if not path or not os.path.isfile(path):
        return "missing"
    try:
        return fmt_bytes(os.path.getsize(path))
    except OSError:
        return "unreadable"


def _count_dir_entries(path: str) -> tuple[int, int]:
    """Returns (payload_entries, aria2_control_files)."""
    if not path or not os.path.isdir(path):
        return 0, 0
    payloads = 0
    aria2 = 0
    with contextlib.suppress(OSError), os.scandir(path) as it:
        for e in it:
            if e.name.startswith("."):
                continue
            if e.name.endswith(".aria2"):
                aria2 += 1
            else:
                payloads += 1
    return payloads, aria2


def run_status(paths: AppPaths, _config: dict[str, Any], _args: Any) -> None:
    print("=" * 72)
    print("pandashelf status")
    print("=" * 72)
    print(f"Base dir          : {paths.base_dir}")
    print(f"Completed dir     : {paths.completed_dir}")
    print(f"Downloads dir     : {paths.downloads_dir}")
    print(f"State dir         : {paths.state_dir}")
    print()

    # 1. Disk overview
    comp_n, _ = _count_dir_entries(paths.completed_dir)
    inv_n, _ = _count_dir_entries(paths.invalid_dir)
    dl_n, dl_aria = _count_dir_entries(paths.downloads_dir)
    inv_str = f" | Completed_Invalid/: {inv_n:,} items" if inv_n else ""
    print(
        f"[Disk] Completed/: {comp_n:,} top-level entries{inv_str} | Downloads/: {dl_n:,} items ({dl_aria:,} .aria2)"
    )

    # 2. Local GUI library DB
    if os.path.isfile(paths.local_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.local_db)
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
                }
                total = conn.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
                with_fp = conn.execute(
                    "SELECT COUNT(*) FROM items WHERE fingerprint != '';"
                ).fetchone()[0]
                if "user_favorites" in tables:
                    favs = conn.execute(
                        """
                        SELECT COUNT(DISTINCT uf.item_id)
                        FROM user_favorites uf
                        JOIN items i ON i.id = uf.item_id;
                        """
                    ).fetchone()[0]
                else:
                    favs = conn.execute(
                        "SELECT COUNT(*) FROM user_flags WHERE favorite = 1;"
                    ).fetchone()[0]
                hid = conn.execute("SELECT COUNT(*) FROM user_flags WHERE hidden = 1;").fetchone()[
                    0
                ]
                sources = conn.execute(
                    "SELECT COALESCE(NULLIF(source, ''), 'local'), COUNT(*) FROM items GROUP BY 1 ORDER BY 2 DESC;"
                ).fetchall()
                lib_cnt = 0
                ser_cnt = 0
                if "libraries" in tables:
                    lib_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM libraries WHERE enabled = 1;"
                        ).fetchone()[0]
                    )
                if "series" in tables:
                    ser_cnt = int(conn.execute("SELECT COUNT(*) FROM series;").fetchone()[0])
            finally:
                conn.close()
            src_str = ", ".join(f"{s}={c:,}" for s, c in sources)
            extra_str = f", {lib_cnt:,} libs, {ser_cnt:,} series" if lib_cnt else ""
            print(
                f"[Library DB] {_safe_file_size(paths.local_db)} | {total:,} items "
                f"({with_fp:,} fingerprinted, {favs:,} favs, {hid:,} hidden{extra_str})"
            )
            if src_str:
                print(f"             Sources: {src_str}")
    else:
        print(f"[Library DB] Not created yet ({paths.local_db})")

    # 3. Permanent ledger
    if os.path.isfile(paths.ledger_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.ledger_db)
            try:
                tot = conn.execute("SELECT COUNT(*) FROM acquired;").fetchone()[0]
                pkg = conn.execute("SELECT COUNT(*) FROM acquired WHERE packaged = 1;").fetchone()[
                    0
                ]
                with_gid = conn.execute(
                    "SELECT COUNT(*) FROM acquired WHERE source_id != '';"
                ).fetchone()[0]
                with_hash = conn.execute(
                    "SELECT COUNT(*) FROM acquired WHERE info_hash != '';"
                ).fetchone()[0]
                tot_b = conn.execute(
                    "SELECT COALESCE(SUM(orig_size), 0) FROM acquired;"
                ).fetchone()[0]
            finally:
                conn.close()
            print(
                f"[Ledger DB]  {_safe_file_size(paths.ledger_db)} | {tot:,} acquired "
                f"({pkg:,} packaged, {with_gid:,} with ID, {with_hash:,} with hash, {fmt_bytes(tot_b)})"
            )
    else:
        print("[Ledger DB]  Not seeded yet — run: pandashelf_cli.py ledger seed")

    # 4. Operational pipeline DB
    if os.path.isfile(paths.pipeline_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.pipeline_db)
            try:
                tors = conn.execute(
                    "SELECT COUNT(*) FROM torrent_files WHERE valid = 1;"
                ).fetchone()[0]
                q_rows = conn.execute(
                    "SELECT status, COUNT(*), COALESCE(SUM(size_bytes), 0) FROM queue_items GROUP BY status ORDER BY 2 DESC;"
                ).fetchall()
                api_cnt = conn.execute("SELECT COUNT(*) FROM api_checks;").fetchone()[0]
                pkg_fail = conn.execute(
                    "SELECT COUNT(*) FROM package_jobs WHERE stage = 'failed';"
                ).fetchone()[0]
            finally:
                conn.close()
            fail_str = f" | {pkg_fail:,} failed package jobs" if pkg_fail else ""
            print(
                f"[Pipeline]   {_safe_file_size(paths.pipeline_db)} | {tors:,} indexed torrents | "
                f"{api_cnt:,} API checks cached{fail_str}"
            )
            if q_rows:
                q_str = ", ".join(f"{st}={cnt:,} ({fmt_bytes(sz)})" for st, cnt, sz in q_rows)
                print(f"             Queue: {q_str}")
    else:
        print(f"[Pipeline]   Not initialized yet ({paths.pipeline_db})")

    # 5. Optional external / portable metadata sources
    eh_info = _safe_file_size(paths.eh_db) if paths.eh_db else "disabled"
    if paths.eh_db and os.path.isfile(paths.eh_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.eh_db)
            try:
                g_cnt = conn.execute("SELECT COUNT(*) FROM gallery;").fetchone()[0]
                t_cnt = conn.execute("SELECT COUNT(*) FROM torrent;").fetchone()[0]
            finally:
                conn.close()
            eh_info = f"{eh_info} ({g_cnt:,} galleries, {t_cnt:,} torrents)"

    files_info = _safe_file_size(paths.files_db) if paths.files_db else "disabled"
    if paths.files_db and os.path.isfile(paths.files_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.files_db)
            try:
                e_cnt = conn.execute("SELECT COUNT(*) FROM entries;").fetchone()[0]
            finally:
                conn.close()
            files_info = f"{files_info} ({e_cnt:,} entries)"

    print(f"[EH Ref DB]  {eh_info}")
    if paths.discover_db and os.path.isfile(paths.discover_db):
        disc_info = _safe_file_size(paths.discover_db)
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.discover_db)
            try:
                dg = conn.execute("SELECT COUNT(*) FROM gallery;").fetchone()[0]
                dt = conn.execute("SELECT COUNT(*) FROM torrent;").fetchone()[0]
                dp = conn.execute(
                    "SELECT COUNT(*) FROM discover_candidates WHERE fetched = 0;"
                ).fetchone()[0]
            finally:
                conn.close()
            disc_info = f"{disc_info} ({dg:,} galleries, {dt:,} torrents, {dp:,} pending gdata)"
        print(f"[Discover]   {disc_info}")
    if paths.ranobedb_db and os.path.isfile(paths.ranobedb_db):
        rdb_info = _safe_file_size(paths.ranobedb_db)
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.ranobedb_db)
            try:
                rs = conn.execute("SELECT COUNT(*) FROM series;").fetchone()[0]
                rb = conn.execute("SELECT COUNT(*) FROM book;").fetchone()[0]
                rr = conn.execute("SELECT COUNT(*) FROM release;").fetchone()[0]
            finally:
                conn.close()
            rdb_info = f"{rdb_info} ({rs:,} series, {rb:,} books, {rr:,} releases)"
        print(f"[RanobeDB]   {rdb_info}")
    print(f"[Files DB]   {files_info}")
    if paths.files_jsonl and os.path.isfile(paths.files_jsonl):
        print(f"[Files JSONL] {_safe_file_size(paths.files_jsonl)} ({paths.files_jsonl})")
