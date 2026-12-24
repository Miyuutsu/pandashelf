"""Safe dry-run-by-default cleaner for stale .aria2 partials in Downloads/ and _collisions/."""

import contextlib
import os
import shutil
import time
from typing import Any

from modules.config import AppPaths
from modules.state_db import init_pipeline_db
from modules.utils import fmt_bytes, get_path_size


def _collect_partials(downloads_dir: str) -> list[tuple[str, str, str]]:
    """Returns list of (subdir, payload_name, aria2_path), ignoring bare '.aria2' files."""
    found: list[tuple[str, str, str]] = []
    if not os.path.isdir(downloads_dir):
        return found
    with os.scandir(downloads_dir) as top:
        for e in top:
            if e.name.endswith(".aria2") and len(e.name) > 6:
                found.append(("", e.name[:-6], e.path))
            elif e.name == "_collisions" and e.is_dir():
                with os.scandir(e.path) as cit:
                    for sub in cit:
                        if not sub.is_dir():
                            continue
                        with os.scandir(sub.path) as pit:
                            for p in pit:
                                if p.name.endswith(".aria2") and len(p.name) > 6:
                                    found.append((f"_collisions/{sub.name}", p.name[:-6], p.path))
    return sorted(found)


def _is_safe_child_path(parent_dir: str, candidate: str) -> bool:
    parent_abs = os.path.abspath(parent_dir)
    cand_abs = os.path.abspath(candidate)
    if cand_abs == parent_abs:
        return False
    return os.path.dirname(cand_abs) == parent_abs


def run_cleanup(paths: AppPaths, _config: dict[str, Any], args: Any) -> None:
    if not os.path.isdir(paths.downloads_dir):
        print(f"[ERROR] Downloads directory not found: {paths.downloads_dir}")
        return

    partials = _collect_partials(paths.downloads_dir)
    if not partials:
        print("[✓] No .aria2 partials found in Downloads/.")
        return

    pconn = init_pipeline_db(paths.pipeline_db)
    try:
        stalled_targets: set[tuple[str, str]] = set()
        if args.stalled_only:
            stalled_targets = {
                (r[0] or "", r[1])
                for r in pconn.execute(
                    "SELECT target_subdir, target_name FROM queue_items WHERE status = 'stalled';"
                )
            }

        targets: list[tuple[str, str, str, str, int]] = []
        for subdir, pname, aria2_p in partials:
            if args.stalled_only and (subdir, pname) not in stalled_targets:
                continue
            expected_parent = (
                os.path.join(paths.downloads_dir, subdir) if subdir else paths.downloads_dir
            )
            payload_p = aria2_p[:-6]
            if not _is_safe_child_path(expected_parent, payload_p):
                print(f"  [SKIP] Unsafe partial target skipped: {aria2_p}")
                continue
            sz = get_path_size(payload_p) if os.path.exists(payload_p) else 0
            targets.append((subdir, pname, aria2_p, payload_p, sz))

        total_bytes = sum(t[4] for t in targets)
        mode = "EXECUTE" if args.execute else "DRY-RUN"
        print(f"=== CLEANUP ({mode}) ===")
        print(f"Partials matched : {len(targets):,} / {len(partials):,} ({fmt_bytes(total_bytes)})")

        if not args.execute or not targets:
            if not args.execute and targets:
                for subdir, pname, _, _, sz in targets[:20]:
                    prefix = f"{subdir}/" if subdir else ""
                    print(f"  - {prefix}{pname} ({fmt_bytes(sz)})")
                if len(targets) > 20:
                    print(f"  ... and {len(targets) - 20:,} more")
                print("\nDry-run complete. Re-run with --execute to delete these partials.")
            return

        removed = 0
        errors = 0
        reclaimed_bytes = 0
        now = int(time.time())
        new_status = "skipped" if args.retire else "pending"
        new_err = "purged_partial" if args.retire else ""

        for subdir, pname, aria2_p, payload_p, sz in targets:
            try:
                if os.path.isdir(payload_p) and not os.path.islink(payload_p):
                    shutil.rmtree(payload_p)
                elif os.path.lexists(payload_p):
                    os.remove(payload_p)
                if os.path.lexists(aria2_p):
                    os.remove(aria2_p)
            except OSError as exc:
                errors += 1
                print(f"  [ERROR] Failed to purge {pname}: {exc}")
                continue

            removed += 1
            reclaimed_bytes += sz
            pconn.execute(
                """
                UPDATE queue_items
                SET status = ?, last_error = ?, updated_at = ?
                WHERE target_subdir = ? AND target_name = ? AND status != 'completed';
                """,
                (new_status, new_err, now, subdir, pname),
            )

        # Remove empty _collisions/* directories
        empty_dirs = 0
        coll_dir = os.path.join(paths.downloads_dir, "_collisions")
        if os.path.isdir(coll_dir):
            with os.scandir(coll_dir) as cit:
                for sub in list(cit):
                    if sub.is_dir():
                        with contextlib.suppress(OSError):
                            if not os.listdir(sub.path):
                                os.rmdir(sub.path)
                                empty_dirs += 1

        pconn.commit()
        print(
            f"[✓] Purged {removed:,} partials ({fmt_bytes(reclaimed_bytes)}, {errors:,} errors), "
            f"removed {empty_dirs:,} empty collision folders, marked queue rows '{new_status}'."
        )
    finally:
        pconn.close()
