"""CLI tool for opt-in external metadata search & batch enrichment."""

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
from typing import Any

from modules.config import AppPaths, LibraryConfig, resolve_libraries
from modules.database import init_local_db, sync_libraries_table
from modules.external_metadata import (
    apply_match_to_item,
    apply_match_to_series,
    search_external_for_library,
)
from modules.ranobedb import norm_title, strip_volume_suffix


def _series_member_hints(
    conn: sqlite3.Connection, series_id: int
) -> tuple[list[str], list[str], list[str]]:
    """Collects (isbns, authors, alt_queries) from member items of a series."""
    rows = conn.execute(
        """
        SELECT id, COALESCE(NULLIF(title, ''), name), isbn, artists_text
        FROM items
        WHERE series_id = ?
        ORDER BY CASE WHEN sort_order > 0 THEN 0 ELSE 1 END, sort_order ASC, id ASC;
        """,
        (series_id,),
    ).fetchall()
    isbns: list[str] = []
    authors: list[str] = []
    alt_queries: list[str] = []
    item_ids: list[int] = []

    for iid, ititle, i_isbn, artists_txt in rows:
        item_ids.append(int(iid))
        if i_isbn and str(i_isbn).strip():
            isbns.append(str(i_isbn).strip())
        if artists_txt and str(artists_txt).strip():
            authors.append(str(artists_txt).strip())
        if len(alt_queries) < 2 and ititle:
            cleaned = strip_volume_suffix(str(ititle))
            if cleaned and cleaned not in alt_queries:
                alt_queries.append(cleaned)

    if item_ids:
        qm = ",".join("?" for _ in item_ids[:40])
        for (tag_val,) in conn.execute(
            f"""
            SELECT DISTINCT tag FROM item_tags
            WHERE item_id IN ({qm}) AND ns IN ('author', 'artist')
            LIMIT 10;
            """,
            item_ids[:40],
        ):
            if tag_val and str(tag_val).strip() not in authors:
                authors.append(str(tag_val).strip())

    return list(dict.fromkeys(isbns)), list(dict.fromkeys(authors)), alt_queries


def _item_author_hints(conn: sqlite3.Connection, item_id: int) -> list[str]:
    authors = [
        str(r[0]).strip()
        for r in conn.execute(
            "SELECT DISTINCT tag FROM item_tags WHERE item_id = ? AND ns IN ('author', 'artist');",
            (item_id,),
        )
        if r[0]
    ]
    if not authors:
        row = conn.execute("SELECT artists_text FROM items WHERE id = ?;", (item_id,)).fetchone()
        if row and row[0]:
            authors.append(str(row[0]).strip())
    return authors


def _build_item_alt_queries(title: str, item_name: str, series_name: str) -> list[str]:
    alts: list[str] = []
    t_norm = norm_title(title)
    s_clean = series_name.strip()
    if s_clean and norm_title(s_clean) not in t_norm:
        alts.append(f"{s_clean} {title}")
    stem = os.path.splitext(item_name.strip())[0].strip()
    if stem and norm_title(stem) != t_norm:
        alts.append(stem)
    return alts


def run_enrich_cli(
    paths: AppPaths,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> None:
    libraries: tuple[LibraryConfig, ...] = resolve_libraries(config, paths)
    conn = init_local_db(paths.local_db)
    uncommitted = 0
    try:
        lib_map = sync_libraries_table(conn, libraries)
        slug = args.library.strip().lower()
        if slug not in lib_map:
            avail = ", ".join(sorted(lib_map)) or "(none)"
            print(f"[ERROR] Unknown library slug '{slug}'. Configured: {avail}", file=sys.stderr)
            sys.exit(1)
        lib_id = lib_map[slug]
        lib_cfg = next((lb for lb in libraries if lb.slug == slug), None)
        prefer_novel = lib_cfg is not None and lib_cfg.lib_type == "book"

        req_provs = [p.strip().lower() for p in (args.provider or []) if p.strip()] or None

        # Mode 1: Ad-hoc search test against a library's enabled providers
        if args.search or args.isbn:
            try:
                res = search_external_for_library(
                    conn,
                    lib_id,
                    args.search or "",
                    isbn=args.isbn or "",
                    target="item" if args.target == "items" else "series",
                    prefer_novel=prefer_novel,
                    ranobedb_path=paths.ranobedb_db,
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
                label = args.search or f"ISBN {args.isbn}"
                print(f"No external matches found for '{label}'.")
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
        limit_val = int(args.limit or 0)
        limit_sql = "LIMIT ?" if limit_val > 0 else ""
        series_rdb_map: dict[int, int] = {}

        if args.target == "series":
            if args.id is not None:
                targets = conn.execute(
                    "SELECT id, title, '', '', '', NULL FROM series WHERE library_id = ? AND id = ?;",
                    (lib_id, args.id),
                ).fetchall()
            else:
                where_extra = (
                    ""
                    if args.force
                    else "AND (external_ids_json IS NULL OR external_ids_json = '' OR external_ids_json = '{}')"
                )
                q_params: list[Any] = [lib_id, limit_val] if limit_val > 0 else [lib_id]
                targets = conn.execute(
                    f"""
                    SELECT id, title, '', '', '', NULL
                    FROM series
                    WHERE library_id = ? {where_extra}
                    ORDER BY sort_title ASC
                    {limit_sql};
                    """,
                    q_params,
                ).fetchall()
        else:
            for sid, ext_raw in conn.execute(
                "SELECT id, external_ids_json FROM series WHERE library_id = ? AND external_ids_json LIKE '%ranobedb%';",
                (lib_id,),
            ):
                with contextlib.suppress(ValueError, TypeError):
                    ext_obj = json.loads(ext_raw or "{}")
                    rdb_id = str((ext_obj.get("ranobedb") or {}).get("id") or "")
                    if rdb_id.isdigit():
                        series_rdb_map[int(sid)] = int(rdb_id)

            if args.id is not None:
                targets = conn.execute(
                    """
                    SELECT id, COALESCE(NULLIF(title, ''), name), name, series, isbn, series_id
                    FROM items
                    WHERE library_id = ? AND id = ?;
                    """,
                    (lib_id, args.id),
                ).fetchall()
            else:
                where_extra = (
                    ""
                    if args.force
                    else "AND (extra_json IS NULL OR extra_json NOT LIKE '%\"external_ids\"%')"
                )
                q_params = [lib_id, limit_val] if limit_val > 0 else [lib_id]
                targets = conn.execute(
                    f"""
                    SELECT id, COALESCE(NULLIF(title, ''), name), name, series, isbn, series_id
                    FROM items
                    WHERE library_id = ? {where_extra}
                    ORDER BY id ASC
                    {limit_sql};
                    """,
                    q_params,
                ).fetchall()

        if not targets:
            print(f"No {args.target} needing enrichment in library '{slug}'.")
            return

        t0 = time.monotonic()
        matched = 0
        applied = 0
        warned_errors: set[str] = set()
        for tid, title, item_name, item_series, isbn, parent_sid in targets:
            if args.target == "series":
                m_isbns, m_authors, m_alts = _series_member_hints(conn, int(tid))
                search_target = "series"
                rdb_sid = None
            else:
                m_isbns = [str(isbn)] if isbn else []
                m_authors = _item_author_hints(conn, int(tid))
                m_alts = _build_item_alt_queries(
                    str(title), str(item_name or ""), str(item_series or "")
                )
                search_target = "item"
                rdb_sid = series_rdb_map.get(int(parent_sid)) if parent_sid is not None else None

            try:
                res = search_external_for_library(
                    conn,
                    lib_id,
                    str(title),
                    isbn=str(isbn or ""),
                    isbns=m_isbns,
                    authors=m_authors,
                    alt_queries=m_alts,
                    target=search_target,
                    prefer_novel=prefer_novel,
                    ranobedb_path=paths.ranobedb_db,
                    ranobedb_series_id=rdb_sid,
                    providers=req_provs,
                    limit_per_provider=4,
                    refresh=args.refresh,
                )
            except PermissionError as exc:
                print(f"[BLOCKED] {exc}", file=sys.stderr)
                sys.exit(1)

            for prov, err in (res.get("errors") or {}).items():
                key = f"{prov}:{err}"
                if key not in warned_errors:
                    warned_errors.add(key)
                    print(f"[WARN] {prov}: {err}", file=sys.stderr)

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
                    commit=False,
                )
            else:
                apply_match_to_item(
                    conn,
                    int(tid),
                    best,
                    lock_fields=not args.no_lock,
                    force_locked=args.force,
                    commit=False,
                )
            applied += 1
            uncommitted += 1
            if uncommitted >= 100:
                conn.commit()
                uncommitted = 0

        if uncommitted > 0:
            conn.commit()
            uncommitted = 0

        dt = time.monotonic() - t0
        print(
            f"[✓] Processed {len(targets):,} {args.target} in '{slug}' ({dt:.1f}s): "
            f"matched={matched:,}, applied={applied:,}."
        )
    finally:
        if uncommitted > 0:
            with contextlib.suppress(sqlite3.Error):
                conn.commit()
        conn.close()
