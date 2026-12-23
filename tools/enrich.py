"""CLI tool for opt-in external metadata search & batch enrichment."""

import argparse
import sys
from typing import Any

from modules.config import AppPaths, LibraryConfig, resolve_libraries
from modules.database import init_local_db, sync_libraries_table
from modules.external_metadata import (
    apply_match_to_item,
    apply_match_to_series,
    search_external_for_library,
)


def run_enrich_cli(
    paths: AppPaths,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> None:
    libraries: tuple[LibraryConfig, ...] = resolve_libraries(config, paths)
    conn = init_local_db(paths.local_db)
    try:
        lib_map = sync_libraries_table(conn, libraries)
        slug = args.library.strip().lower()
        if slug not in lib_map:
            avail = ", ".join(sorted(lib_map)) or "(none)"
            print(f"[ERROR] Unknown library slug '{slug}'. Configured: {avail}", file=sys.stderr)
            sys.exit(1)
        lib_id = lib_map[slug]

        req_provs = [p.strip().lower() for p in (args.provider or []) if p.strip()] or None

        # Mode 1: Ad-hoc search test against a library's enabled providers
        if args.search:
            try:
                res = search_external_for_library(
                    conn,
                    lib_id,
                    args.search,
                    isbn=args.isbn or "",
                    providers=req_provs,
                    limit_per_provider=args.max_results,
                    refresh=args.refresh,
                )
            except PermissionError as exc:
                print(f"[BLOCKED] {exc}", file=sys.stderr)
                sys.exit(1)

            for prov, err in res["errors"].items():
                print(f"[WARN] {prov}: {err}", file=sys.stderr)
            hits = res["results"]
            if not hits:
                print(f"No external matches found for '{args.search}'.")
                return
            for idx, m in enumerate(hits, 1):
                yr = f" ({m['year']})" if m.get("year") else ""
                pub = f" • {m['publisher']}" if m.get("publisher") else ""
                print(
                    f"{idx:>2}. [{m['provider']}] {m['title']}{yr}{pub} "
                    f"(score={m['score']:.2f}, id={m['external_id']})"
                )
                if m.get("authors"):
                    print(f"    Authors: {', '.join(m['authors'][:4])}")
                if m.get("url"):
                    print(f"    URL    : {m['url']}")
            return

        # Mode 2: Target series or items in the opted-in library
        min_score = float(args.min_score)
        if args.target == "series":
            if args.id is not None:
                targets = conn.execute(
                    "SELECT id, title, '' FROM series WHERE library_id = ? AND id = ?;",
                    (lib_id, args.id),
                ).fetchall()
            else:
                where_extra = (
                    ""
                    if args.force
                    else "AND (external_ids_json IS NULL OR external_ids_json = '' OR external_ids_json = '{}')"
                )
                targets = conn.execute(
                    f"""
                    SELECT id, title, ''
                    FROM series
                    WHERE library_id = ? {where_extra}
                    ORDER BY sort_title ASC
                    LIMIT ?;
                    """,
                    (lib_id, args.limit),
                ).fetchall()
        else:
            if args.id is not None:
                targets = conn.execute(
                    "SELECT id, COALESCE(NULLIF(title, ''), name), isbn FROM items WHERE library_id = ? AND id = ?;",
                    (lib_id, args.id),
                ).fetchall()
            else:
                where_extra = (
                    ""
                    if args.force
                    else "AND summary = '' AND (extra_json IS NULL OR extra_json NOT LIKE '%\"external_ids\"%')"
                )
                targets = conn.execute(
                    f"""
                    SELECT id, COALESCE(NULLIF(title, ''), name), isbn
                    FROM items
                    WHERE library_id = ? {where_extra}
                    ORDER BY id ASC
                    LIMIT ?;
                    """,
                    (lib_id, args.limit),
                ).fetchall()

        if not targets:
            print(f"No {args.target} needing enrichment in library '{slug}'.")
            return

        matched = 0
        applied = 0
        for tid, title, isbn in targets:
            try:
                res = search_external_for_library(
                    conn,
                    lib_id,
                    str(title),
                    isbn=str(isbn or ""),
                    providers=req_provs,
                    limit_per_provider=4,
                    refresh=args.refresh,
                )
            except PermissionError as exc:
                print(f"[BLOCKED] {exc}", file=sys.stderr)
                sys.exit(1)

            hits = res["results"]
            if not hits or float(hits[0].get("score") or 0.0) < min_score:
                top_s = f" (best={hits[0]['score']:.2f})" if hits else ""
                print(f"[SKIP] #{tid} {title}{top_s}")
                continue

            best = hits[0]
            matched += 1
            action_lbl = "WOULD APPLY" if args.dry_run else "APPLY"
            print(
                f"[{action_lbl}] #{tid} '{title}' -> [{best['provider']}] "
                f"'{best['title']}' (score={best['score']:.2f})"
            )
            if args.dry_run:
                continue

            if args.target == "series":
                apply_match_to_series(
                    conn,
                    int(tid),
                    best,
                    lock_fields=not args.no_lock,
                    force_locked=args.force,
                )
            else:
                apply_match_to_item(
                    conn,
                    int(tid),
                    best,
                    lock_fields=not args.no_lock,
                    force_locked=args.force,
                )
            applied += 1

        print(
            f"[✓] Processed {len(targets):,} {args.target} in '{slug}': "
            f"matched={matched:,}, applied={applied:,}."
        )
    finally:
        conn.close()
