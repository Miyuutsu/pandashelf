"""CLI tool for opt-in external metadata search & batch enrichment."""

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
from typing import Any

from core.config import AppPaths, LibraryConfig, resolve_libraries
from core.database import init_local_db, sync_libraries_table
from metadata.external_metadata import (
    apply_match_to_item,
    apply_match_to_series,
    search_external_for_library,
)
from metadata.ranobedb import norm_title, strip_volume_suffix


def _series_member_hints(
    conn: sqlite3.Connection, series_id: int
) -> tuple[list[str], list[str], list[str]]:
    """Collects (isbns, authors, alt_queries) from member items of a series."""
    rows = conn.execute(
        """
        SELECT id, COALESCE(NULLIF(title, ''), name) AS title, isbn, artists_text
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

    for r in rows:
        item_ids.append(int(r["id"]))
        i_isbn = str(r["isbn"] or "").strip()
        if i_isbn:
            isbns.append(i_isbn)
        artists_txt = str(r["artists_text"] or "").strip()
        if artists_txt:
            authors.append(artists_txt)
        if len(alt_queries) < 2 and r["title"]:
            cleaned = strip_volume_suffix(str(r["title"]))
            if cleaned and cleaned not in alt_queries:
                alt_queries.append(cleaned)

    if item_ids:
        qm = ",".join("?" for _ in item_ids[:40])
        for r in conn.execute(
            f"""
            SELECT DISTINCT tag FROM item_tags
            WHERE item_id IN ({qm}) AND ns IN ('author', 'artist')
            LIMIT 10;
            """,
            item_ids[:40],
        ):
            tag_val = str(r["tag"] or "").strip()
            if tag_val and tag_val not in authors:
                authors.append(tag_val)

    return list(dict.fromkeys(isbns)), list(dict.fromkeys(authors)), alt_queries


def _item_author_hints(conn: sqlite3.Connection, item_id: int) -> list[str]:
    authors = [
        str(r["tag"]).strip()
        for r in conn.execute(
            "SELECT DISTINCT tag FROM item_tags WHERE item_id = ? AND ns IN ('author', 'artist');",
            (item_id,),
        )
        if r["tag"]
    ]
    if not authors:
        row = conn.execute("SELECT artists_text FROM items WHERE id = ?;", (item_id,)).fetchone()
        if row and row["artists_text"]:
            authors.append(str(row["artists_text"]).strip())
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


def _load_targets(
    conn: sqlite3.Connection,
    lib_id: int,
    *,
    target_kind: str,
    target_id: int | None,
    force: bool,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[int, int]]:
    """Loads target series or items as dicts plus optional {series_id: ranobedb_series_id} map."""
    limit_sql = "LIMIT ?" if limit > 0 else ""
    series_rdb_map: dict[int, int] = {}

    if target_kind == "series":
        if target_id is not None:
            rows = conn.execute(
                "SELECT id, title FROM series WHERE library_id = ? AND id = ?;",
                (lib_id, target_id),
            ).fetchall()
        else:
            where_extra = (
                ""
                if force
                else "AND (external_ids_json IS NULL OR external_ids_json = '' OR external_ids_json = '{}')"
            )
            q_params: list[Any] = [lib_id, limit] if limit > 0 else [lib_id]
            rows = conn.execute(
                f"""
                SELECT id, title
                FROM series
                WHERE library_id = ? {where_extra}
                ORDER BY sort_title ASC
                {limit_sql};
                """,
                q_params,
            ).fetchall()
        return [dict(r) for r in rows], series_rdb_map

    for r in conn.execute(
        "SELECT id, external_ids_json FROM series WHERE library_id = ? AND external_ids_json LIKE '%ranobedb%';",
        (lib_id,),
    ):
        with contextlib.suppress(ValueError, TypeError):
            ext_obj = json.loads(r["external_ids_json"] or "{}")
            rdb_id = str((ext_obj.get("ranobedb") or {}).get("id") or "")
            if rdb_id.isdigit():
                series_rdb_map[int(r["id"])] = int(rdb_id)

    if target_id is not None:
        rows = conn.execute(
            """
            SELECT id, COALESCE(NULLIF(title, ''), name) AS title, name, series, isbn, series_id
            FROM items
            WHERE library_id = ? AND id = ?;
            """,
            (lib_id, target_id),
        ).fetchall()
    else:
        where_extra = (
            "" if force else "AND (extra_json IS NULL OR extra_json NOT LIKE '%\"external_ids\"%')"
        )
        q_params = [lib_id, limit] if limit > 0 else [lib_id]
        rows = conn.execute(
            f"""
            SELECT id, COALESCE(NULLIF(title, ''), name) AS title, name, series, isbn, series_id
            FROM items
            WHERE library_id = ? {where_extra}
            ORDER BY id ASC
            {limit_sql};
            """,
            q_params,
        ).fetchall()
    return [dict(r) for r in rows], series_rdb_map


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

        # Mode 2: Batch enrich series or items in the opted-in library
        min_score = float(args.min_score)
        targets, series_rdb_map = _load_targets(
            conn,
            lib_id,
            target_kind=args.target,
            target_id=args.id,
            force=bool(args.force),
            limit=int(args.limit or 0),
        )
        if not targets:
            print(f"No {args.target} needing enrichment in library '{slug}'.")
            return

        t0 = time.monotonic()
        matched = 0
        applied = 0
        warned_errors: set[str] = set()

        for target in targets:
            tid = int(target["id"])
            title = str(target["title"] or "")
            if args.target == "series":
                m_isbns, m_authors, m_alts = _series_member_hints(conn, tid)
                isbn = ""
                search_target = "series"
                rdb_sid = None
            else:
                isbn = str(target.get("isbn") or "")
                m_isbns = [isbn] if isbn else []
                m_authors = _item_author_hints(conn, tid)
                m_alts = _build_item_alt_queries(
                    title, str(target.get("name") or ""), str(target.get("series") or "")
                )
                search_target = "item"
                parent_sid = target.get("series_id")
                rdb_sid = series_rdb_map.get(int(parent_sid)) if parent_sid is not None else None

            try:
                res = search_external_for_library(
                    conn,
                    lib_id,
                    title,
                    isbn=isbn,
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
                    tid,
                    best,
                    lock_fields=not args.no_lock,
                    force_locked=args.force,
                    commit=False,
                )
            else:
                apply_match_to_item(
                    conn,
                    tid,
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
