"""Ledger-aware queue builder with config-driven filters and inline collision isolation."""

import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any

from core.config import TAG_COLS, AppPaths
from core.database import open_master_ro
from core.utils import COLLISION_GID_RE, fmt_bytes, get_path_size
from pipeline.filters import GalleryFilter, collect_gallery_tags
from pipeline.state_db import init_pipeline_db, resolve_log_path
from pipeline.torrents import index_torrent_pools

MULTIPART_RE = re.compile(
    r"(?:part|pt|vol|volume|disc|disk|cd|bonus|extra|psd|video|movie|animation|uncensored|raw|omake|fix|patch)\s*[\d#._-]?",
    re.IGNORECASE,
)

DOWNSCALED_RE = re.compile(
    r"(?:^|[\s\[\(\-_.+])("
    r"x?(?:720|960|1080|1200|1280|1600|1920|2000|2400)(?:x|px|p|w)"
    r"|x(?:720|960|1080|1200|1280|1600|1920|2000|2400)"
    r"|resampled|resized|downscaled|downscale|compressed|lowres|low[-_\s]?res"
    r"|webp|avif"
    r")(?:$|[\s\]\)\-_.+])",
    re.IGNORECASE,
)


def _nz(val: Any) -> int | None:
    return val if isinstance(val, int) and val > 0 else None


def _safe_int(val: Any) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _sort_gallery_torrents(
    cands: list[tuple[dict[str, Any], dict[str, Any]]], prefer_full: bool
) -> None:
    def is_downscaled(pair: tuple[dict[str, Any], dict[str, Any]]) -> bool:
        m, r = pair
        label = f"{m['name']} {r['name'] or ''} {os.path.basename(m['path'])}"
        return bool(DOWNSCALED_RE.search(label))

    if not prefer_full:
        cands.sort(
            key=lambda p: (_safe_int(p[1]["added"]), _safe_int(p[0]["payload_size"])),
            reverse=True,
        )
        return

    non_downscaled = [p for p in cands if not is_downscaled(p)]
    ref_pool = non_downscaled if non_downscaled else cands
    max_size = max(_safe_int(p[0]["payload_size"]) for p in ref_pool)
    full_size_floor = int(max_size * 0.85)

    def rank_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, int, int, int, int]:
        m, r = pair
        sz = _safe_int(m["payload_size"])
        added = _safe_int(r["added"])
        not_ds = 0 if is_downscaled(pair) else 1
        in_full = 1 if (not_ds and sz >= full_size_floor) else 0
        return (not_ds, in_full, added if in_full else 0, sz, added)

    cands.sort(key=rank_key, reverse=True)


def _fetch_torrents_by_hash(
    cur: sqlite3.Cursor, hashes: set[str]
) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    hlist = list(hashes)

    def run(cands: list[str]) -> None:
        for i in range(0, len(cands), 900):
            chunk = cands[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            for row in cur.execute(
                f"SELECT gid, hash, name, added, tsize, fsize, expunged FROM torrent WHERE hash IN ({qm});",
                chunk,
            ):
                if row["hash"]:
                    found[str(row["hash"]).lower()].append(dict(row))

    run(hlist)
    miss = [h for h in hlist if h not in found]
    if miss:
        run([h.upper() for h in miss])
    return found


def _fetch_galleries(
    cur: sqlite3.Cursor, gids: set[int], avail_cols: set[str]
) -> dict[int, dict[str, Any]]:
    wanted = [
        "gid",
        "title",
        "category",
        "posted",
        "rating",
        "filesize",
        "filecount",
        "root_gid",
        "parent_gid",
        "first_gid",
        "current_gid",
        "expunged",
        "removed",
        "replaced",
        *TAG_COLS,
    ]
    cols = [c for c in wanted if c in avail_cols]
    col_sql = ", ".join(f"`{c}`" for c in cols)
    out: dict[int, dict[str, Any]] = {}
    glist = list(gids)
    for i in range(0, len(glist), 900):
        chunk = glist[i : i + 900]
        qm = ",".join("?" for _ in chunk)
        for row in cur.execute(f"SELECT {col_sql} FROM gallery WHERE gid IN ({qm});", chunk):
            d = dict(row)
            out[int(d["gid"])] = d
    return out


def _fetch_rel_tags(cur: sqlite3.Cursor, gids: set[int]) -> dict[int, set[str]]:
    rel: dict[int, set[str]] = defaultdict(set)
    glist = list(gids)
    for i in range(0, len(glist), 900):
        chunk = glist[i : i + 900]
        qm = ",".join("?" for _ in chunk)
        for row in cur.execute(
            f"SELECT gt.gid, t.name FROM gid_tid gt JOIN tag t ON t.id = gt.tid WHERE gt.gid IN ({qm});",
            chunk,
        ):
            if row["name"]:
                rel[int(row["gid"])].add(str(row["name"]).strip().lower())
    return rel


def _scan_active_aria2(downloads_dir: str) -> list[tuple[str, str]]:
    """Returns list of (subdir, payload_name) for active .aria2 partials in Downloads/ and _collisions/."""
    found: list[tuple[str, str]] = []
    if not os.path.isdir(downloads_dir):
        return found
    with os.scandir(downloads_dir) as it:
        for e in it:
            if e.name.endswith(".aria2") and len(e.name) > 6:
                found.append(("", e.name[:-6]))
            elif e.name == "_collisions" and e.is_dir():
                with os.scandir(e.path) as cit:
                    for sub in cit:
                        if not sub.is_dir():
                            continue
                        with os.scandir(sub.path) as pit:
                            for p in pit:
                                if p.name.endswith(".aria2") and len(p.name) > 6:
                                    found.append((f"_collisions/{sub.name}", p.name[:-6]))
    return found


def run_queue(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if not paths.eh_db or not os.path.isfile(paths.eh_db):
        print(f"[ERROR] EH reference DB not found: {paths.eh_db}")
        return

    if not args.no_reindex:
        index_torrent_pools(paths, workers=args.workers)

    pconn = init_pipeline_db(paths.pipeline_db)
    pconn.row_factory = sqlite3.Row
    try:
        pcur = pconn.cursor()

        # Load best local .torrent per info_hash from pipeline.sqlite
        by_hash: dict[str, dict[str, Any]] = {}
        for row in pcur.execute(
            """
            SELECT path, info_hash, name, payload_size, file_count, pool_priority
            FROM torrent_files
            WHERE valid = 1 AND info_hash != ''
            ORDER BY pool_priority ASC, path ASC;
            """
        ):
            ih = str(row["info_hash"]).lower()
            if ih not in by_hash:
                by_hash[ih] = {
                    "path": row["path"],
                    "info_hash": ih,
                    "name": row["name"],
                    "payload_size": int(row["payload_size"] or 0),
                    "file_count": int(row["file_count"] or 0),
                }

        if not by_hash:
            print(
                "[ERROR] No indexed .torrent files found in pipeline.sqlite. Check paths.torrent_dirs."
            )
            return

        name_to_metas: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for m in by_hash.values():
            name_to_metas[m["name"]].append(m)

        # Load permanent ownership from state/ledger.sqlite + raw Completed/
        acquired_gids: set[int] = set()
        acquired_hashes: set[str] = set()
        owned_name_sizes: dict[str, set[int]] = defaultdict(set)
        owned_top_names: set[str] = set()

        if os.path.isfile(paths.ledger_db):
            lconn = open_master_ro(paths.ledger_db)
            try:
                for row in lconn.execute(
                    "SELECT source, source_id, info_hash, orig_filename, orig_size, final_path FROM acquired;"
                ):
                    sid = row["source_id"]
                    if row["source"] == "ehentai" and sid and str(sid).isdigit():
                        acquired_gids.add(int(sid))
                    if row["info_hash"]:
                        acquired_hashes.add(str(row["info_hash"]).lower())
                    orig_nm = row["orig_filename"]
                    if orig_nm:
                        owned_name_sizes[orig_nm].add(int(row["orig_size"] or 0))
                        if "/_collisions/" not in str(row["final_path"] or ""):
                            owned_top_names.add(orig_nm)
            finally:
                lconn.close()

        if os.path.isdir(paths.completed_dir):
            with os.scandir(paths.completed_dir) as it:
                for e in it:
                    if e.name.startswith(".") or e.name == "_collisions":
                        continue
                    owned_top_names.add(e.name)

        gfilter = GalleryFilter(config.get("filters"))
        qcfg = config.get("queue", {})
        prefer_full = bool(qcfg.get("prefer_full_resolution", True))
        skip_exact_dupes = (
            args.skip_exact_size_dupes
            if args.skip_exact_size_dupes is not None
            else bool(qcfg.get("skip_exact_size_dupes", True))
        )

        # Query eh_database.sqlite
        mconn = open_master_ro(paths.eh_db)
        try:
            mcur = mconn.cursor()
            eh_tables = {
                str(r["name"])
                for r in mcur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
            }
            if not {"gallery", "torrent"}.issubset(eh_tables):
                print(f"[ERROR] Required 'gallery'/'torrent' tables missing in {paths.eh_db}")
                return
            has_rel_tags = {"gid_tid", "tag"}.issubset(eh_tables)
            avail_cols = {r["name"] for r in mcur.execute("PRAGMA table_info(gallery);")}

            print(
                f"[*] Querying {os.path.basename(paths.eh_db)} for {len(by_hash):,} local torrent hashes..."
            )
            db_tor_map = _fetch_torrents_by_hash(mcur, set(by_hash.keys()))

            gid_local_tors: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(
                list
            )
            for ih, rows in db_tor_map.items():
                meta = by_hash[ih]
                for r in rows:
                    gid_local_tors[int(r["gid"])].append((meta, r))

            all_gids = set(gid_local_tors.keys()) | acquired_gids
            print(f"[*] Evaluating {len(all_gids):,} galleries against [filters]...")
            galleries = _fetch_galleries(mcur, all_gids, avail_cols)
            rel_tags = _fetch_rel_tags(mcur, all_gids) if has_rel_tags else {}

            reject_stats: Counter[str] = Counter()
            passing_gids: dict[int, tuple[dict[str, Any], set[str]]] = {}

            for gid in gid_local_tors:
                g = galleries.get(gid)
                if not g:
                    reject_stats["missing_in_gallery_table"] += 1
                    continue
                tags = collect_gallery_tags(g, rel_tags.get(gid))
                ok, reason = gfilter.evaluate(g, tags)
                if not ok:
                    reject_stats[reason] += 1
                    continue
                non_exp = [(m, r) for m, r in gid_local_tors[gid] if not r["expunged"]]
                if not non_exp:
                    reject_stats["all_torrents_expunged"] += 1
                    continue
                passing_gids[gid] = (g, tags)

            # Collapse revision chains -> newest non-replaced GID per lineage root
            chains: dict[int, list[int]] = defaultdict(list)
            for gid, (g, _) in passing_gids.items():
                root = _nz(g.get("first_gid")) or _nz(g.get("root_gid")) or gid
                chains[root].append(gid)

            completed_latest_roots: set[int] = set()
            for cgid in acquired_gids:
                g = galleries.get(cgid)
                if not g:
                    continue
                root = _nz(g.get("first_gid")) or _nz(g.get("root_gid")) or cgid
                cg_ptr = _nz(g.get("current_gid"))
                if not g.get("replaced") and (cg_ptr is None or cg_ptr == cgid):
                    completed_latest_roots.add(root)

            selected_gids: list[tuple[int, int]] = []  # (gid, lineage_root)
            superseded_missing_newer: list[tuple[int, int]] = []
            skipped_acquired = 0
            skipped_superseded = 0

            def chain_key(g_id: int) -> tuple[bool, int]:
                gd = passing_gids[g_id][0]
                cg = _nz(gd.get("current_gid"))
                sup = bool(gd.get("replaced")) or (cg is not None and cg != g_id)
                return (sup, -g_id)

            for root, gids_in_chain in chains.items():
                if root in completed_latest_roots:
                    skipped_acquired += len(gids_in_chain)
                    continue

                gids_in_chain.sort(key=chain_key)
                best_gid = gids_in_chain[0]
                skipped_superseded += len(gids_in_chain) - 1

                g_best = passing_gids[best_gid][0]
                cg_ptr = _nz(g_best.get("current_gid"))
                is_sup = bool(g_best.get("replaced")) or (cg_ptr is not None and cg_ptr != best_gid)
                if is_sup:
                    reject_stats["replaced_no_local_newer"] += 1
                    if cg_ptr and cg_ptr != best_gid:
                        superseded_missing_newer.append((best_gid, cg_ptr))
                    continue

                if best_gid in acquired_gids:
                    skipped_acquired += 1
                    continue

                selected_gids.append((best_gid, root))

            # Lookup newer replacement URLs for human review log
            newer_urls: list[str] = []
            if superseded_missing_newer:
                new_gids = {ng for _, ng in superseded_missing_newer}
                new_gals = _fetch_galleries(mcur, new_gids, avail_cols)
                new_rel = _fetch_rel_tags(mcur, new_gids) if has_rel_tags else {}
                new_tors: dict[int, list[dict[str, Any]]] = defaultdict(list)
                glist = list(new_gids)
                for i in range(0, len(glist), 900):
                    chunk = glist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for row in mcur.execute(
                        f"SELECT gid, hash, name, added, tsize, fsize, expunged FROM torrent WHERE gid IN ({qm});",
                        chunk,
                    ):
                        new_tors[int(row["gid"])].append(dict(row))

                seen_new: set[int] = set()
                for _, new_gid in sorted(superseded_missing_newer, key=lambda x: x[1]):
                    if new_gid in seen_new or new_gid in acquired_gids:
                        continue
                    ng = new_gals.get(new_gid)
                    if not ng:
                        continue
                    ok, _ = gfilter.evaluate(ng, collect_gallery_tags(ng, new_rel.get(new_gid)))
                    if not ok:
                        continue
                    nt_list = [
                        r for r in new_tors.get(new_gid, []) if not r["expunged"] and r["hash"]
                    ]
                    if not nt_list:
                        continue
                    nt_list.sort(
                        key=lambda r: (_safe_int(r["added"]), _safe_int(r["fsize"])),
                        reverse=True,
                    )
                    seen_new.add(new_gid)
                    newer_urls.append(
                        f"https://ehtracker.org/get/{new_gid}/{str(nt_list[0]['hash']).lower()}.torrent"
                    )
        finally:
            mconn.close()

        # Pick 1 best torrent per selected GID
        selected_torrents: list[tuple[int, int, dict[str, Any]]] = []
        multi_tor_review: list[tuple[bool, int, list[tuple[dict[str, Any], dict[str, Any]]]]] = []
        selected_hashes: set[str] = set()

        for gid, lroot in sorted(selected_gids, key=lambda x: x[0], reverse=True):
            cands = [(m, r) for m, r in gid_local_tors[gid] if not r["expunged"]]
            _sort_gallery_torrents(cands, prefer_full=prefer_full)
            chosen_m, _ = cands[0]
            if chosen_m["info_hash"] in selected_hashes or chosen_m["info_hash"] in acquired_hashes:
                continue
            selected_hashes.add(chosen_m["info_hash"])
            selected_torrents.append((gid, lroot, chosen_m))

            if len(cands) > 1:
                names = [m["name"] for m, _ in cands]
                looks_multi = any(MULTIPART_RE.search(nm) for nm in names) and len(set(names)) > 1
                multi_tor_review.append((looks_multi, gid, cands))

        # Match active .aria2 partials in Downloads/ -> high priority resume items
        passing_by_hash = {m["info_hash"]: (gid, lroot, m) for gid, lroot, m in selected_torrents}
        active_partials = _scan_active_aria2(paths.downloads_dir)
        resume_rows: list[dict[str, Any]] = []
        resume_filtered: list[tuple[str, str]] = []
        resume_hashes: set[str] = set()

        for subdir, pname in sorted(active_partials):
            meta = None
            cands = name_to_metas.get(pname, [])
            if cands:
                # Prefer candidate matching collision GID if inside _collisions/gid_<N>
                if subdir:
                    m_gid = COLLISION_GID_RE.match(os.path.basename(subdir))
                    if m_gid:
                        want_gid = int(m_gid.group(1))
                        for c in cands:
                            if any(
                                int(r["gid"]) == want_gid
                                for r in db_tor_map.get(c["info_hash"], [])
                            ):
                                meta = c
                                break
                if meta is None:
                    meta = next((c for c in cands if c["info_hash"] in passing_by_hash), cands[0])

            if not meta:
                resume_filtered.append((pname, "no_local_torrent_found"))
                continue

            ih = meta["info_hash"]
            if args.resume_all or ih in passing_by_hash:
                gid_v, lroot_v = (
                    (passing_by_hash[ih][0], passing_by_hash[ih][1])
                    if ih in passing_by_hash
                    else (None, None)
                )
                if gid_v is None and ih in db_tor_map:
                    gid_v = int(db_tor_map[ih][0]["gid"])
                resume_rows.append(
                    {
                        "info_hash": ih,
                        "gid": gid_v,
                        "lineage_root": lroot_v,
                        "torrent_path": meta["path"],
                        "target_name": meta["name"],
                        "target_subdir": subdir,
                        "size_bytes": meta["payload_size"],
                        "file_count": meta["file_count"],
                        "priority": 100,
                        "is_collision": 1 if subdir else 0,
                    }
                )
                resume_hashes.add(ih)
            else:
                trows = db_tor_map.get(ih, [])
                reason = "filtered_or_replaced_or_duplicate"
                if trows and int(trows[0]["gid"]) in galleries:
                    g0 = galleries[int(trows[0]["gid"])]
                    ok, why = gfilter.evaluate(
                        g0, collect_gallery_tags(g0, rel_tags.get(int(g0["gid"])))
                    )
                    if not ok:
                        reason = why
                resume_filtered.append((pname, f"{reason} | {meta['path']}"))

        # Assign normal vs. inline-isolated collision targets (skipping exact-size dupes if enabled)
        queued_top_names = set(owned_top_names) | {
            r["target_name"] for r in resume_rows if not r["target_subdir"]
        }
        seen_name_sizes: dict[str, set[int]] = defaultdict(set)
        for nm, szs in owned_name_sizes.items():
            seen_name_sizes[nm].update(szs)
        for r in resume_rows:
            seen_name_sizes[r["target_name"]].add(r["size_bytes"])

        # Lazy disk check for Completed/ sizes not yet in ledger
        completed_size_cache: dict[str, int] = {}
        used_coll_dirs: set[str] = {r["target_subdir"] for r in resume_rows if r["target_subdir"]}
        for root_dir in (paths.completed_dir, paths.downloads_dir):
            coll_root = os.path.join(root_dir, "_collisions")
            if os.path.isdir(coll_root):
                with os.scandir(coll_root) as cit:
                    for sub in cit:
                        if sub.is_dir():
                            used_coll_dirs.add(f"_collisions/{sub.name}")

        queue_rows: list[dict[str, Any]] = list(resume_rows)
        normal_cnt = 0
        coll_cnt = 0
        skipped_exact_cnt = 0

        for gid, lroot, m in selected_torrents:
            ih = m["info_hash"]
            if ih in resume_hashes:
                continue
            nm = m["name"]
            sz = m["payload_size"]

            is_coll = nm in queued_top_names
            if is_coll:
                if nm not in completed_size_cache:
                    cpath = os.path.join(paths.completed_dir, nm)
                    completed_size_cache[nm] = get_path_size(cpath) if os.path.exists(cpath) else -1
                if completed_size_cache[nm] > 0:
                    seen_name_sizes[nm].add(completed_size_cache[nm])

                if skip_exact_dupes and sz > 0 and sz in seen_name_sizes[nm]:
                    skipped_exact_cnt += 1
                    continue

                sub = f"_collisions/gid_{gid}"
                if sub in used_coll_dirs:
                    sub = f"_collisions/gid_{gid}_{ih[:8]}"
                used_coll_dirs.add(sub)
                coll_cnt += 1
                queue_rows.append(
                    {
                        "info_hash": ih,
                        "gid": gid,
                        "lineage_root": lroot,
                        "torrent_path": m["path"],
                        "target_name": nm,
                        "target_subdir": sub,
                        "size_bytes": sz,
                        "file_count": m["file_count"],
                        "priority": 0,
                        "is_collision": 1,
                    }
                )
            else:
                queued_top_names.add(nm)
                normal_cnt += 1
                queue_rows.append(
                    {
                        "info_hash": ih,
                        "gid": gid,
                        "lineage_root": lroot,
                        "torrent_path": m["path"],
                        "target_name": nm,
                        "target_subdir": "",
                        "size_bytes": sz,
                        "file_count": m["file_count"],
                        "priority": 10,
                        "is_collision": 0,
                    }
                )
            seen_name_sizes[nm].add(sz)

        # Write human-readable inspection logs (never parsed by scripts)
        pruned_stale = 0
        live_status_str = ""
        if not args.dry_run:
            if resume_filtered:
                lp = resolve_log_path(paths.logs_dir, None, "resume_filtered_out.txt")
                with open(lp, "w", encoding="utf-8") as f:
                    for pname, why in resume_filtered:
                        f.write(f"{pname}  ## {why}\n")
            if multi_tor_review:
                multi_tor_review.sort(key=lambda x: (not x[0], -len(x[2]), -x[1]))
                lp = resolve_log_path(paths.logs_dir, None, "multi_torrent_review.txt")
                with open(lp, "w", encoding="utf-8") as f:
                    for looks_multi, gid, cands in multi_tor_review:
                        tag = "[MULTI-PART/PURPOSE?] " if looks_multi else ""
                        f.write(f"\n{tag}gid={gid} ({len(cands)} torrents):\n")
                        for idx, (m, _) in enumerate(cands):
                            st = "KEPT   " if idx == 0 else "SKIPPED"
                            f.write(
                                f"  [{st}] {fmt_bytes(m['payload_size']):>10} | {m['file_count']:>4}f | {m['name']} | {m['path']}\n"
                            )
            if newer_urls:
                lp = resolve_log_path(paths.logs_dir, None, "missing_newer_revisions.txt")
                with open(lp, "w", encoding="utf-8") as f:
                    for url in newer_urls:
                        f.write(url + "\n")

            now = int(time.time())
            if args.reset:
                pcur.execute(
                    "DELETE FROM queue_items WHERE status IN ('pending', 'stalled', 'downloading');"
                )
            else:
                pcur.execute("DELETE FROM queue_items WHERE status = 'pending';")

            # Prune stalled / missing-torrent rows that no longer pass [filters] or were acquired
            pcur.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _active_queue_hashes (info_hash TEXT PRIMARY KEY);"
            )
            pcur.execute("DELETE FROM _active_queue_hashes;")
            if queue_rows:
                pcur.executemany(
                    "INSERT OR IGNORE INTO _active_queue_hashes (info_hash) VALUES (?);",
                    [(r["info_hash"],) for r in queue_rows],
                )
            pcur.execute(
                """
                DELETE FROM queue_items
                WHERE (status = 'stalled' OR (status = 'skipped' AND last_error = 'missing .torrent'))
                  AND info_hash NOT IN (SELECT info_hash FROM _active_queue_hashes);
                """
            )
            pruned_stale = max(0, int(pcur.rowcount or 0))

            pcur.executemany(
                """
                INSERT INTO queue_items (
                    info_hash, gid, lineage_root, torrent_path, target_name,
                    target_subdir, size_bytes, file_count, priority, is_collision,
                    status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(info_hash) DO UPDATE SET
                    gid = excluded.gid,
                    lineage_root = excluded.lineage_root,
                    torrent_path = excluded.torrent_path,
                    target_name = excluded.target_name,
                    target_subdir = excluded.target_subdir,
                    size_bytes = excluded.size_bytes,
                    file_count = excluded.file_count,
                    priority = excluded.priority,
                    is_collision = excluded.is_collision,
                    status = CASE
                        WHEN queue_items.status = 'skipped' AND queue_items.last_error = 'missing .torrent'
                        THEN 'pending'
                        WHEN queue_items.status IN ('completed', 'stalled', 'skipped', 'mismatch', 'invalid', 'downloading')
                        THEN queue_items.status
                        ELSE 'pending'
                    END,
                    last_error = CASE
                        WHEN queue_items.status = 'skipped' AND queue_items.last_error = 'missing .torrent'
                        THEN ''
                        ELSE queue_items.last_error
                    END,
                    updated_at = excluded.updated_at;
                """,
                [
                    (
                        r["info_hash"],
                        r["gid"],
                        r["lineage_root"],
                        r["torrent_path"],
                        r["target_name"],
                        r["target_subdir"],
                        r["size_bytes"],
                        r["file_count"],
                        r["priority"],
                        r["is_collision"],
                        now,
                    )
                    for r in queue_rows
                ],
            )
            pconn.commit()

            st_rows = pcur.execute(
                "SELECT status, COUNT(*) AS cnt FROM queue_items GROUP BY status ORDER BY cnt DESC;"
            ).fetchall()
            live_status_str = ", ".join(f"{r['status']}={int(r['cnt']):,}" for r in st_rows)
    finally:
        pconn.close()

    total_bytes = sum(r["size_bytes"] for r in queue_rows)
    mode = "DRY-RUN" if args.dry_run else "SAVED TO state/pipeline.sqlite"
    print("\n" + "=" * 72)
    print(f"QUEUE BUILD SUMMARY ({mode})")
    print("=" * 72)
    print(
        f"Resume partials (priority 100)  : {len(resume_rows):,} ({len(resume_filtered):,} filtered out)"
    )
    print(f"New normal downloads            : {normal_cnt:,}")
    print(
        f"Inline-isolated collisions      : {coll_cnt:,} ({skipped_exact_cnt:,} exact-size dupes skipped)"
    )
    print(f"Total queued payload            : {len(queue_rows):,} items ({fmt_bytes(total_bytes)})")
    if live_status_str:
        print(f"Live queue_items statuses       : {live_status_str}")
    if pruned_stale:
        print(f"Pruned stale stalled/skipped    : {pruned_stale:,}")
    print(f"Skipped (already acquired)      : {skipped_acquired:,} GIDs")
    print(f"Skipped (older in chain)        : {skipped_superseded:,} GIDs")
    print(f"Newer DB replacements available : {len(newer_urls):,} (logged to logs/)")
    if reject_stats:
        print("\nFiltered-out GID breakdown:")
        for k, v in reject_stats.most_common():
            print(f"  {k:<32}: {v:>7,}")
