"""Verifies finished downloads, moves them safely to Completed/ (or Downloads_Mismatch/), and logs to ledger.sqlite."""

import contextlib
import errno
import os
import shutil
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

from core.archives import inspect_media_payload
from core.config import (
    ARCHIVE_EXTS,
    ZIP_EXTS,
    AppPaths,
    LibraryConfig,
    make_library_rel_path,
    resolve_libraries,
)
from core.database import open_master_ro
from core.providers import compute_fingerprint
from core.utils import COLLISION_GID_RE, fmt_bytes
from pipeline.state_db import init_ledger_db, init_pipeline_db, upsert_ledger_record

_PACKAGABLE_EXTS = (".cbz", *sorted((ZIP_EXTS | ARCHIVE_EXTS) - {".cbz"}))


def _unique_dest_path(dest_dir: str, name: str, is_dir: bool) -> str:
    cand = os.path.join(dest_dir, name)
    if not os.path.lexists(cand):
        return cand
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    idx = 2
    while True:
        cand = os.path.join(dest_dir, f"{stem} ({idx}){ext}")
        if not os.path.lexists(cand):
            return cand
        idx += 1


def _find_stem_collision(dest_dir: str, target_name: str, is_dir: bool) -> str | None:
    """Returns path of an existing packagable sibling in dest_dir sharing the same CBZ stem."""
    if not os.path.isdir(dest_dir):
        return None
    ext = "" if is_dir else os.path.splitext(target_name)[1].lower()
    if not is_dir and ext not in (ZIP_EXTS | ARCHIVE_EXTS):
        return None
    stem = target_name if is_dir else os.path.splitext(target_name)[0]
    if not stem:
        return None
    for cand in [*(f"{stem}{e}" for e in _PACKAGABLE_EXTS), stem]:
        if cand == target_name:
            continue
        cand_path = os.path.join(dest_dir, cand)
        if os.path.lexists(cand_path):
            return cand_path
    return None


def _find_completed_library(paths: AppPaths, config: dict[str, Any] | None) -> LibraryConfig | None:
    if not config:
        return None
    comp_real = os.path.realpath(paths.completed_dir)
    for lib in resolve_libraries(config, paths):
        if os.path.realpath(lib.root_dir) == comp_real:
            return lib
    return None


def get_payload_stats(path: str) -> tuple[int, int]:
    """Returns (total_bytes, file_count) for a file or directory payload."""
    if os.path.isfile(path):
        try:
            return os.path.getsize(path), 1
        except OSError:
            return 0, 1
    total_size = 0
    total_files = 0
    for root, _, files in os.walk(path):
        for fn in files:
            total_files += 1
            with contextlib.suppress(OSError):
                total_size += os.path.getsize(os.path.join(root, fn))
    return total_size, total_files


def safe_move_payload(src: str, dst: str) -> None:
    """
    Moves a file or directory safely across same-FS or cross-FS mounts,
    resolving target parent symlinks so files land on the real storage volume.
    """
    dst_parent = os.path.realpath(os.path.dirname(os.path.abspath(dst)))
    os.makedirs(dst_parent, exist_ok=True)
    real_dst = os.path.join(dst_parent, os.path.basename(dst))
    was_symlink = os.path.islink(src)
    real_src = os.path.realpath(src)

    if os.path.lexists(real_dst):
        raise FileExistsError(f"Destination already exists: {real_dst}")

    try:
        os.rename(real_src, real_dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Cross-device atomic-style staging on destination filesystem
        tmp_dst = f"{real_dst}.moving.{os.getpid()}"
        try:
            if os.path.isdir(real_src):
                shutil.copytree(real_src, tmp_dst)
                os.rename(tmp_dst, real_dst)
                shutil.rmtree(real_src)
            else:
                shutil.copy2(real_src, tmp_dst)
                os.replace(tmp_dst, real_dst)
                os.remove(real_src)
        except Exception:
            if os.path.isdir(tmp_dst):
                shutil.rmtree(tmp_dst, ignore_errors=True)
            elif os.path.exists(tmp_dst):
                with contextlib.suppress(OSError):
                    os.remove(tmp_dst)
            raise

    if was_symlink and os.path.lexists(src):
        with contextlib.suppress(OSError):
            os.remove(src)


def promote_single_item(
    paths: AppPaths,
    pconn: sqlite3.Connection,
    lconn: sqlite3.Connection,
    *,
    info_hash: str,
    gid: int | None,
    lineage_root: int | None,
    target_name: str,
    target_subdir: str,
    expected_bytes: int,
    expected_files: int,
    compute_fp: bool = True,
    dry_run: bool = False,
    config: dict[str, Any] | None = None,
    comp_lib: LibraryConfig | None = None,
) -> tuple[str, str]:
    """
    Verifies and promotes a single finished download.
    Returns (outcome, detail_msg) where outcome is:
      'completed' | 'invalid' | 'mismatch' | 'incomplete_aria2' | 'missing' | 'dest_exists' | 'error'
    """
    src_dir = (
        os.path.join(paths.downloads_dir, target_subdir) if target_subdir else paths.downloads_dir
    )
    src_path = os.path.join(src_dir, target_name)

    if os.path.exists(src_path + ".aria2"):
        return "incomplete_aria2", "live .aria2 control file present"
    if not os.path.exists(src_path):
        return "missing", f"payload not found at {src_path}"

    disk_bytes, disk_files = get_payload_stats(src_path)
    verified = (expected_bytes > 0 and disk_bytes == expected_bytes) and (
        expected_files <= 0 or disk_files == expected_files
    )

    invalid_action = (
        str((config or {}).get("validation", {}).get("invalid_action", "quarantine"))
        .strip()
        .lower()
    )
    invalid_reason = ""
    if verified and invalid_action == "quarantine":
        is_valid, inv_reason, _, _ = inspect_media_payload(src_path)
        if not is_valid:
            invalid_reason = inv_reason

    if not verified:
        dest_root = paths.mismatch_dir
        outcome = "mismatch"
    elif invalid_reason:
        dest_root = paths.invalid_dir
        outcome = "invalid"
    else:
        dest_root = paths.completed_dir
        outcome = "completed"

    dst_subdir = target_subdir
    dst_dir = os.path.join(dest_root, dst_subdir) if dst_subdir else dest_root
    src_is_dir = os.path.isdir(src_path)

    if outcome in ("mismatch", "invalid"):
        dst_path = _unique_dest_path(dst_dir, target_name, src_is_dir)
    else:
        dst_path = os.path.join(dst_dir, target_name)
        if os.path.lexists(dst_path):
            return "dest_exists", f"destination already exists: {dst_path}"

    stem_routed = ""
    if outcome == "completed":
        conflict = _find_stem_collision(dst_dir, target_name, src_is_dir)
        if conflict is not None:
            if not dst_subdir:
                tag = (
                    f"gid_{gid}"
                    if gid is not None
                    else f"stem_{info_hash[:12] if info_hash else int(time.time())}"
                )
                dst_subdir = f"_collisions/{tag}"
                dst_dir = os.path.join(dest_root, dst_subdir)
                dst_path = os.path.join(dst_dir, target_name)
                if os.path.lexists(dst_path):
                    return "dest_exists", f"destination already exists: {dst_path}"
                sub_conflict = _find_stem_collision(dst_dir, target_name, src_is_dir)
                if sub_conflict is not None:
                    return "dest_exists", f"stem collision with existing: {sub_conflict}"
                stem_routed = f" [stem collision with {os.path.basename(conflict)}]"
            else:
                return "dest_exists", f"stem collision with existing: {conflict}"

    if dry_run:
        extra = f" [{invalid_reason}]" if invalid_reason else stem_routed
        return outcome, f"{fmt_bytes(disk_bytes)} ({disk_files}f){extra} -> {dst_path}"

    try:
        safe_move_payload(src_path, dst_path)
    except Exception as exc:
        return "error", str(exc)

    # Clean up empty collision source subdir
    if target_subdir and os.path.isdir(src_dir):
        with contextlib.suppress(OSError):
            if not os.listdir(src_dir):
                os.rmdir(src_dir)

    now = int(time.time())
    if verified:
        is_dir = os.path.isdir(dst_path)
        fp = compute_fingerprint(dst_path, is_dir)[0] if compute_fp else ""
        if outcome == "invalid":
            rel_final = os.path.relpath(dst_path, paths.base_dir).replace("\\", "/")
        else:
            lib = comp_lib if comp_lib is not None else _find_completed_library(paths, config)
            rel_final = make_library_rel_path(dst_path, paths, lib)
        upsert_ledger_record(
            lconn,
            {
                "source": "ehentai" if gid is not None else "local",
                "source_id": str(gid) if gid is not None else "",
                "lineage_root": str(lineage_root)
                if lineage_root is not None
                else (str(gid) if gid is not None else ""),
                "info_hash": info_hash,
                "orig_filename": target_name,
                "orig_size": disk_bytes,
                "orig_file_count": disk_files,
                "final_path": rel_final,
                "fingerprint": fp,
                "packaged": 0,
                "acquired_at": now,
            },
        )
        lconn.commit()
        if info_hash:
            if outcome == "invalid":
                pconn.execute(
                    "UPDATE queue_items SET status = 'invalid', last_error = ?, updated_at = ? WHERE info_hash = ?;",
                    (invalid_reason, now, info_hash),
                )
            else:
                pconn.execute(
                    "UPDATE queue_items SET status = 'completed', last_error = '', updated_at = ? WHERE info_hash = ?;",
                    (now, info_hash),
                )
            pconn.commit()
        if outcome == "invalid":
            return "invalid", f"{invalid_reason} -> {rel_final}"
        return "completed", f"{fmt_bytes(disk_bytes)}{stem_routed} -> {rel_final}"

    msg = f"size/file mismatch: disk={disk_bytes}B/{disk_files}f vs expected={expected_bytes}B/{expected_files}f"
    if info_hash:
        pconn.execute(
            "UPDATE queue_items SET status = 'mismatch', last_error = ?, updated_at = ? WHERE info_hash = ?;",
            (msg, now, info_hash),
        )
        pconn.commit()
    return "mismatch", msg


def _scan_finished_in_downloads(downloads_dir: str) -> list[tuple[str, str]]:
    """Returns (subdir, name) for items in Downloads/ and Downloads/_collisions/gid_*/ with no .aria2 file."""
    found: list[tuple[str, str]] = []
    if not os.path.isdir(downloads_dir):
        return found

    with os.scandir(downloads_dir) as top:
        entries = list(top)
    aria2_top = {e.name[:-6] for e in entries if e.name.endswith(".aria2") and len(e.name) > 6}

    for e in entries:
        if e.name.startswith(".") or e.name.endswith(".aria2"):
            continue
        if e.name == "_collisions" and e.is_dir():
            with os.scandir(e.path) as cit:
                for sub in cit:
                    if not sub.is_dir():
                        continue
                    with os.scandir(sub.path) as pit:
                        sub_entries = list(pit)
                    aria2_sub = {
                        p.name[:-6]
                        for p in sub_entries
                        if p.name.endswith(".aria2") and len(p.name) > 6
                    }
                    for p in sub_entries:
                        if (
                            p.name.startswith(".")
                            or p.name.endswith(".aria2")
                            or p.name in aria2_sub
                        ):
                            continue
                        found.append((f"_collisions/{sub.name}", p.name))
            continue
        if e.name not in aria2_top:
            found.append(("", e.name))

    return sorted(found)


def run_promote(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if not os.path.isdir(paths.downloads_dir):
        print(f"[ERROR] Downloads directory not found: {paths.downloads_dir}")
        return

    candidates = _scan_finished_in_downloads(paths.downloads_dir)
    if not candidates:
        print("[✓] No completed (non-.aria2) items waiting in Downloads/.")
        return

    comp_lib = _find_completed_library(paths, config)
    pconn = init_pipeline_db(paths.pipeline_db)
    pconn.row_factory = sqlite3.Row
    lconn = init_ledger_db(paths.ledger_db)

    try:
        # Index queue_items and torrent_files for verification metadata
        queue_by_target: dict[tuple[str, str], dict[str, Any]] = {}
        for row in pconn.execute(
            """
            SELECT info_hash, gid, lineage_root, target_name, target_subdir, size_bytes, file_count
            FROM queue_items
            ORDER BY CASE status
                WHEN 'downloading' THEN 3
                WHEN 'pending' THEN 2
                WHEN 'stalled' THEN 1
                ELSE 0
            END ASC, updated_at ASC;
            """
        ):
            queue_by_target[(row["target_subdir"] or "", row["target_name"])] = dict(row)

        tor_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in pconn.execute(
            "SELECT info_hash, name, payload_size, file_count FROM torrent_files WHERE valid = 1;"
        ):
            if row["name"] and row["info_hash"]:
                tor_by_name[row["name"]].append(
                    {
                        "info_hash": str(row["info_hash"]).lower(),
                        "payload_size": int(row["payload_size"] or 0),
                        "file_count": int(row["file_count"] or 0),
                    }
                )

        # Optional eh_db lookup for unmatched hashes
        hash_to_gid: dict[str, int] = {}
        if paths.eh_db and os.path.isfile(paths.eh_db):
            with contextlib.suppress(sqlite3.Error):
                mconn = open_master_ro(paths.eh_db)
                try:
                    tables = {
                        str(r["name"])
                        for r in mconn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table';"
                        )
                    }
                    if "torrent" in tables:
                        needed = {
                            t["info_hash"] for _, nm in candidates for t in tor_by_name.get(nm, [])
                        }
                        hlist = list(needed)
                        for i in range(0, len(hlist), 900):
                            chunk = hlist[i : i + 900]
                            qm = ",".join("?" for _ in chunk)
                            for r in mconn.execute(
                                f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                            ):
                                if r["hash"]:
                                    hash_to_gid[str(r["hash"]).lower()] = int(r["gid"])
                        miss_h = [h.upper() for h in hlist if h not in hash_to_gid]
                        for i in range(0, len(miss_h), 900):
                            chunk = miss_h[i : i + 900]
                            qm = ",".join("?" for _ in chunk)
                            for r in mconn.execute(
                                f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                            ):
                                if r["hash"]:
                                    hash_to_gid[str(r["hash"]).lower()] = int(r["gid"])
                finally:
                    mconn.close()

        compute_fp = (
            bool(config.get("providers", {}).get("compute_fingerprints", True))
            and not args.no_fingerprint
        )
        counts: Counter[str] = Counter()

        for subdir, name in candidates:
            qrow = queue_by_target.get((subdir, name))
            if qrow:
                ih = qrow["info_hash"]
                gid = qrow["gid"]
                lroot = qrow["lineage_root"]
                exp_b = qrow["size_bytes"]
                exp_f = qrow["file_count"]
            else:
                src_p = (
                    os.path.join(paths.downloads_dir, subdir, name)
                    if subdir
                    else os.path.join(paths.downloads_dir, name)
                )
                disk_b, disk_f = get_payload_stats(src_p)
                cands = tor_by_name.get(name, [])
                exact = [
                    c for c in cands if c["payload_size"] == disk_b and c["file_count"] == disk_f
                ]
                chosen = exact[0] if exact else (cands[0] if cands else None)
                if chosen is None:
                    counts["unmatched"] += 1
                    print(
                        f"  [UNMATCHED] {subdir + '/' if subdir else ''}{name} ({fmt_bytes(disk_b)})"
                    )
                    continue
                ih = chosen["info_hash"]
                exp_b = chosen["payload_size"]
                exp_f = chosen["file_count"]
                gid = hash_to_gid.get(ih)
                if gid is None and subdir:
                    m_gid = COLLISION_GID_RE.match(os.path.basename(subdir))
                    if m_gid:
                        gid = int(m_gid.group(1))
                lroot = gid

            outcome, detail = promote_single_item(
                paths,
                pconn,
                lconn,
                info_hash=ih or "",
                gid=gid,
                lineage_root=lroot,
                target_name=name,
                target_subdir=subdir,
                expected_bytes=int(exp_b or 0),
                expected_files=int(exp_f or 0),
                compute_fp=compute_fp,
                dry_run=args.dry_run,
                config=config,
                comp_lib=comp_lib,
            )
            counts[outcome] += 1
            if outcome != "completed" or args.verbose or "[stem collision" in detail:
                print(f"  [{outcome.upper()}] {name}: {detail}")
    finally:
        pconn.close()
        lconn.close()

    mode = "DRY-RUN" if args.dry_run else "COMPLETE"
    print(f"\n=== PROMOTE {mode} ===")
    for k, v in counts.most_common():
        print(f"  {k:<20}: {v:,}")
