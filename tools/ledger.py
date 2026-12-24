"""Immutable acquisition ledger management (seed, verify, stats) — strictly read-only on Completed/."""

import contextlib
import csv
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

from modules.config import (
    AppPaths,
    LibraryConfig,
    make_library_rel_path,
    resolve_libraries,
    resolve_library_path,
)
from modules.database import open_master_ro
from modules.providers import compute_fingerprint
from modules.state_db import (
    disk_order_key,
    init_ledger_db,
    upsert_ledger_record,
)
from modules.utils import COLLISION_GID_RE, fmt_bytes, get_path_size


def _find_completed_library(
    paths: AppPaths, libraries: tuple[LibraryConfig, ...]
) -> LibraryConfig | None:
    comp_real = os.path.realpath(paths.completed_dir)
    for lib in libraries:
        if os.path.realpath(lib.root_dir) == comp_real:
            return lib
    return None


def _count_files_and_size(abs_path: str, is_dir: bool) -> tuple[int, int]:
    if not is_dir:
        try:
            return os.path.getsize(abs_path), 1
        except OSError:
            return 0, 1
    total_size = 0
    total_files = 0
    for root, _, files in os.walk(abs_path):
        for fn in files:
            if fn.startswith(".") or fn.endswith(".aria2"):
                continue
            total_files += 1
            with contextlib.suppress(OSError):
                total_size += os.path.getsize(os.path.join(root, fn))
    return total_size, total_files


def _discover_completed(
    paths: AppPaths, comp_lib: LibraryConfig | None = None
) -> list[dict[str, Any]]:
    """Discovers all gallery payloads in Completed/ and Completed/_collisions/gid_*/."""
    items: list[dict[str, Any]] = []
    with os.scandir(paths.completed_dir) as top_iter:
        for entry in top_iter:
            if entry.name.startswith(".") or entry.name.endswith(".aria2"):
                continue
            if entry.name == "_collisions" and entry.is_dir():
                with os.scandir(entry.path) as coll_iter:
                    for sub in coll_iter:
                        if not sub.is_dir():
                            continue
                        m = COLLISION_GID_RE.match(sub.name)
                        egid = int(m.group(1)) if m else None
                        with os.scandir(sub.path) as pay_iter:
                            for payload in pay_iter:
                                if payload.name.startswith(".") or payload.name.endswith(".aria2"):
                                    continue
                                try:
                                    st = payload.stat()
                                    is_d = payload.is_dir()
                                except OSError:
                                    continue
                                rel = make_library_rel_path(payload.path, paths, comp_lib)
                                items.append(
                                    {
                                        "rel_path": rel,
                                        "abs_path": payload.path,
                                        "name": payload.name,
                                        "is_dir": is_d,
                                        "mtime_ns": st.st_mtime_ns,
                                        "stat_size": st.st_size,
                                        "collision_gid": egid,
                                    }
                                )
                continue

            try:
                st = entry.stat()
                is_d = entry.is_dir()
            except OSError:
                continue
            rel = make_library_rel_path(entry.path, paths, comp_lib)
            items.append(
                {
                    "rel_path": rel,
                    "abs_path": entry.path,
                    "name": entry.name,
                    "is_dir": is_d,
                    "mtime_ns": st.st_mtime_ns,
                    "stat_size": st.st_size,
                    "collision_gid": None,
                }
            )

    # Sort by physical disk path to avoid HDD seek thrashing across symlinks
    items.sort(key=lambda x: disk_order_key(x["abs_path"]))
    return items


def _load_local_db_reuse(local_db: str) -> dict[str, tuple[int, int, str, str, str]]:
    """Loads (mtime_ns, size_bytes, fingerprint, source, source_id) from local_library.sqlite."""
    out: dict[str, tuple[int, int, str, str, str]] = {}
    if not os.path.isfile(local_db):
        return out
    with contextlib.suppress(sqlite3.Error):
        conn = open_master_ro(local_db)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(items);")}
            if {"rel_path", "mtime_ns", "size_bytes", "fingerprint", "source", "source_id"} <= cols:
                for row in conn.execute(
                    "SELECT rel_path, mtime_ns, size_bytes, fingerprint, source, source_id FROM items;"
                ):
                    rel = str(row[0]).replace("\\", "/")
                    out[rel] = (
                        int(row[1] or 0),
                        int(row[2] or 0),
                        str(row[3] or ""),
                        str(row[4] or ""),
                        str(row[5] or ""),
                    )
        finally:
            conn.close()
    return out


def _load_torrent_lookup(paths: AppPaths) -> dict[str, list[tuple[str, int, int]]]:
    """Maps torrent payload name -> [(info_hash, payload_size, file_count)]."""
    by_name: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    if os.path.isfile(paths.pipeline_db):
        with contextlib.suppress(sqlite3.Error):
            conn = open_master_ro(paths.pipeline_db)
            try:
                for nm, ih, sz, fc in conn.execute(
                    "SELECT name, info_hash, payload_size, file_count FROM torrent_files WHERE valid = 1;"
                ):
                    if nm and ih:
                        by_name[nm].append((str(ih).lower(), int(sz or 0), int(fc or 0)))
            finally:
                conn.close()

    if not by_name and paths.torrent_cache and os.path.isfile(paths.torrent_cache):
        with contextlib.suppress(Exception), open(paths.torrent_cache, encoding="utf-8") as f:
            raw = json.load(f)
            if isinstance(raw, dict):
                for rec in raw.values():
                    if isinstance(rec, dict) and rec.get("valid") and rec.get("info_hash"):
                        by_name[str(rec.get("name") or "")].append(
                            (
                                str(rec["info_hash"]).lower(),
                                int(rec.get("size") or 0),
                                int(rec.get("file_count") or 0),
                            )
                        )
    return by_name


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _load_audit_csv(paths: AppPaths) -> dict[str, tuple[int | None, str, int, int]]:
    """Loads legacy downloads_audit.csv if configured and present."""
    out: dict[str, tuple[int | None, str, int, int]] = {}
    csv_path = paths.downloads_audit_csv
    if not csv_path or not os.path.isfile(csv_path):
        return out
    with contextlib.suppress(OSError, csv.Error), open(csv_path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            nm = (r.get("download_name") or "").strip()
            if not nm:
                continue
            gid_val: int | None = None
            raw_gid = (r.get("gid") or "").strip()
            if raw_gid:
                with contextlib.suppress(ValueError):
                    gid_val = int(raw_gid)
            out[nm] = (
                gid_val,
                (r.get("info_hash") or "").strip().lower(),
                _safe_int(r.get("disk_bytes")),
                _safe_int(r.get("disk_files")),
            )
    return out


def _seed_ledger(paths: AppPaths, libraries: tuple[LibraryConfig, ...], args: Any) -> None:
    if not os.path.isdir(paths.completed_dir):
        print(f"[ERROR] Completed directory not found: {paths.completed_dir}")
        return

    comp_lib = _find_completed_library(paths, libraries)
    t0 = time.monotonic()
    print(f"[*] Scanning {paths.completed_dir} (read-only)...")
    items = _discover_completed(paths, comp_lib)
    print(f"    Found {len(items):,} items on disk.")
    if not items:
        return

    local_reuse = _load_local_db_reuse(paths.local_db)
    tor_by_name = _load_torrent_lookup(paths)
    audit_csv = _load_audit_csv(paths)

    existing_paths: set[str] = set()
    if os.path.isfile(paths.ledger_db) and not args.force:
        with contextlib.suppress(sqlite3.Error):
            ro = open_master_ro(paths.ledger_db)
            try:
                existing_paths = {
                    str(r[0]).replace("\\", "/")
                    for r in ro.execute("SELECT final_path FROM acquired;")
                }
            finally:
                ro.close()

    to_process = [it for it in items if args.force or it["rel_path"] not in existing_paths]
    if not to_process:
        print(f"[✓] Ledger already up to date ({len(existing_paths):,} records).")
        return

    print(f"[*] Resolving metadata & fingerprints for {len(to_process):,} items...")
    reused_fp = 0
    computed_fp = 0
    needed_hashes: set[str] = set()
    fallback_names: set[str] = set()
    staged: list[dict[str, Any]] = []

    for idx, it in enumerate(to_process, 1):
        if idx % 250 == 0 or idx == len(to_process):
            print(f"    Progress: {idx:,}/{len(to_process):,}...", end="\r")

        rel = it["rel_path"]
        prev_local = local_reuse.get(rel)
        fp = ""
        size_bytes = 0
        file_count = 0

        if prev_local and prev_local[0] == it["mtime_ns"] and prev_local[2]:
            fp = prev_local[2]
            size_bytes = prev_local[1]
            reused_fp += 1
        elif not args.no_fingerprint:
            fp, size_bytes = compute_fingerprint(it["abs_path"], it["is_dir"])
            computed_fp += 1
        else:
            size_bytes = get_path_size(it["abs_path"])

        if it["is_dir"]:
            if size_bytes == 0 or file_count == 0:
                dir_sz, file_count = _count_files_and_size(it["abs_path"], True)
                if size_bytes == 0:
                    size_bytes = dir_sz
        else:
            file_count = 1
            if size_bytes == 0:
                size_bytes = it["stat_size"]

        gid: int | None = it["collision_gid"]
        ih = ""
        csv_hit = audit_csv.get(it["name"]) if gid is None else None
        if csv_hit:
            if gid is None:
                gid = csv_hit[0]
            if not ih:
                ih = csv_hit[1]
            if file_count == 0 and csv_hit[3] > 0:
                file_count = csv_hit[3]

        if not ih:
            cands = tor_by_name.get(it["name"], [])
            if cands:
                exact = [c for c in cands if c[1] == size_bytes]
                chosen = exact[0] if exact else cands[0]
                ih = chosen[0]
                if file_count == 0 and chosen[2] > 0:
                    file_count = chosen[2]
                if gid is None:
                    needed_hashes.add(ih)
            elif gid is None:
                fallback_names.add(it["name"])

        source = "ehentai" if gid is not None else ""
        source_id = str(gid) if gid is not None else ""
        if not source and prev_local and prev_local[3]:
            source = prev_local[3]
            source_id = prev_local[4]
            if source == "ehentai" and source_id.isdigit() and gid is None:
                gid = int(source_id)

        staged.append(
            {
                "rel_path": rel,
                "name": it["name"],
                "size_bytes": size_bytes,
                "file_count": file_count,
                "fingerprint": fp,
                "gid": gid,
                "info_hash": ih,
                "source": source,
                "source_id": source_id,
                "lineage_root": "",
            }
        )
    print()

    # Cross-reference eh_database.sqlite if available
    if paths.eh_db and os.path.isfile(paths.eh_db):
        mconn = open_master_ro(paths.eh_db)
        try:
            mcur = mconn.cursor()
            tables = {
                str(r[0])
                for r in mcur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
            }

            hash_to_gid: dict[str, int] = {}
            if "torrent" in tables and needed_hashes:
                hlist = list(needed_hashes)
                for i in range(0, len(hlist), 900):
                    chunk = hlist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for g_v, h_v in mcur.execute(
                        f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                    ):
                        if h_v:
                            hash_to_gid[str(h_v).lower()] = int(g_v)
                miss = [h.upper() for h in hlist if h not in hash_to_gid]
                for i in range(0, len(miss), 900):
                    chunk = miss[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for g_v, h_v in mcur.execute(
                        f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                    ):
                        if h_v:
                            hash_to_gid[str(h_v).lower()] = int(g_v)

            name_to_tor: dict[str, tuple[int, str]] = {}
            if "torrent" in tables and fallback_names:
                nlist = list(fallback_names)
                for i in range(0, len(nlist), 900):
                    chunk = nlist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for g_v, nm_v, h_v in mcur.execute(
                        f"SELECT gid, name, hash FROM torrent WHERE name IN ({qm});", chunk
                    ):
                        if nm_v:
                            name_to_tor.setdefault(str(nm_v), (int(g_v), str(h_v or "").lower()))

            all_gids: set[int] = set()
            for s in staged:
                if s["gid"] is None and s["info_hash"]:
                    s["gid"] = hash_to_gid.get(s["info_hash"])
                if s["gid"] is None and s["name"] in name_to_tor:
                    s["gid"], found_h = name_to_tor[s["name"]]
                    if not s["info_hash"]:
                        s["info_hash"] = found_h
                if s["gid"] is not None:
                    s["source"] = "ehentai"
                    s["source_id"] = str(s["gid"])
                    all_gids.add(s["gid"])

            # Resolve lineage roots (first_gid / root_gid)
            if "gallery" in tables and all_gids:
                avail_cols = {r[1] for r in mcur.execute("PRAGMA table_info(gallery);")}
                has_first = "first_gid" in avail_cols
                has_root = "root_gid" in avail_cols
                root_map: dict[int, int] = {}
                if has_first or has_root:
                    sel_cols = ["gid"]
                    if has_first:
                        sel_cols.append("first_gid")
                    if has_root:
                        sel_cols.append("root_gid")
                    glist = list(all_gids)
                    for i in range(0, len(glist), 900):
                        chunk = glist[i : i + 900]
                        qm = ",".join("?" for _ in chunk)
                        for row in mcur.execute(
                            f"SELECT {', '.join(sel_cols)} FROM gallery WHERE gid IN ({qm});",
                            chunk,
                        ):
                            g_v = int(row[0])
                            r_cand = next(
                                (int(x) for x in row[1:] if isinstance(x, int) and x > 0), g_v
                            )
                            root_map[g_v] = r_cand
                for s in staged:
                    if s["gid"] is not None:
                        s["lineage_root"] = str(root_map.get(s["gid"], s["gid"]))
        finally:
            mconn.close()

    matched_id = sum(1 for s in staged if s["source_id"])
    matched_hash = sum(1 for s in staged if s["info_hash"])
    total_bytes = sum(s["size_bytes"] for s in staged)

    if args.dry_run:
        print("\n=== LEDGER SEED (DRY-RUN) ===")
        print(f"Would record          : {len(staged):,} items ({fmt_bytes(total_bytes)})")
        print(f"Matched Source ID     : {matched_id:,}")
        print(f"Matched Info Hash     : {matched_hash:,}")
        print(
            f"Fingerprints          : {reused_fp:,} reused from local_library.sqlite, {computed_fp:,} computed"
        )
        print(f"Elapsed               : {time.monotonic() - t0:.2f}s")
        return

    lconn = init_ledger_db(paths.ledger_db)
    try:
        for s in staged:
            upsert_ledger_record(
                lconn,
                {
                    "source": s["source"] or "local",
                    "source_id": s["source_id"],
                    "lineage_root": s["lineage_root"],
                    "info_hash": s["info_hash"],
                    "orig_filename": s["name"],
                    "orig_size": s["size_bytes"],
                    "orig_file_count": s["file_count"],
                    "final_path": s["rel_path"],
                    "fingerprint": s["fingerprint"],
                    "packaged": 0,
                },
            )
        lconn.commit()
        total_in_db = lconn.execute("SELECT COUNT(*) FROM acquired;").fetchone()[0]
    finally:
        lconn.close()

    print("\n=== LEDGER SEED COMPLETE ===")
    print(f"Ledger DB             : {paths.ledger_db}")
    print(f"Processed this run    : {len(staged):,} ({fmt_bytes(total_bytes)})")
    print(f"Matched Source ID     : {matched_id:,} | Matched Info Hash: {matched_hash:,}")
    print(f"Fingerprints          : {reused_fp:,} reused, {computed_fp:,} computed")
    print(f"Total ledger records  : {total_in_db:,} (elapsed {time.monotonic() - t0:.2f}s)")


def _verify_ledger(paths: AppPaths, libraries: tuple[LibraryConfig, ...]) -> None:
    if not os.path.isfile(paths.ledger_db):
        print(f"[ERROR] Ledger DB not found: {paths.ledger_db}")
        return

    conn = open_master_ro(paths.ledger_db)
    try:
        rows = conn.execute(
            "SELECT id, final_path, source, source_id, packaged FROM acquired ORDER BY final_path;"
        ).fetchall()
    finally:
        conn.close()

    present = 0
    missing: list[str] = []
    for _, rel_path, _, _, _ in rows:
        abs_p = resolve_library_path(paths, rel_path, libraries)
        if os.path.exists(abs_p):
            present += 1
        else:
            missing.append(rel_path)

    print(
        f"Verified {len(rows):,} ledger entries: {present:,} present on disk, {len(missing):,} missing."
    )
    if missing:
        print("First 20 missing paths:")
        for p in missing[:20]:
            print(f"  - {p}")


def _stats_ledger(paths: AppPaths) -> None:
    if not os.path.isfile(paths.ledger_db):
        print(f"[ERROR] Ledger DB not found: {paths.ledger_db}")
        return

    conn = open_master_ro(paths.ledger_db)
    try:
        rows = conn.execute(
            "SELECT source, packaged, package_format, orig_size FROM acquired;"
        ).fetchall()
    finally:
        conn.close()

    by_src: Counter[str] = Counter()
    by_pkg: Counter[str] = Counter()
    total_bytes = 0
    for src, pkg, fmt, sz in rows:
        by_src[src or "local"] += 1
        by_pkg[f"packaged:{fmt or 'cbz'}" if pkg else "raw"] += 1
        total_bytes += int(sz or 0)

    print(f"Ledger DB: {paths.ledger_db} ({len(rows):,} entries, {fmt_bytes(total_bytes)})")
    print("By source  :", dict(by_src.most_common()))
    print("By state   :", dict(by_pkg.most_common()))


def run_ledger(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    libraries = resolve_libraries(config, paths)
    if args.action == "seed":
        _seed_ledger(paths, libraries, args)
    elif args.action == "verify":
        _verify_ledger(paths, libraries)
    elif args.action == "stats":
        _stats_ledger(paths)
