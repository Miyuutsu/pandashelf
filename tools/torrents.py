"""Torrent pool indexer, hash deduplicator, and missing .torrent metadata fetcher."""

import concurrent.futures
import contextlib
import html
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from modules.config import TAG_COLS, AppPaths
from modules.database import open_master_ro
from modules.state_db import init_pipeline_db, parse_torrent_bytes, parse_torrent_file
from tools.filters import GalleryFilter, collect_gallery_tags

HEX40_RE = re.compile(r"^[a-fA-F0-9]{40}\.torrent$")
_HEX40_HASH_RE = re.compile(r"^[0-9a-f]{40}$")
_ABORT_HTTP_CODES = {403, 429, 503, 509}


def _clean_tracker_host(raw: str) -> str:
    s = (raw or "ehtracker.org").strip()
    if "://" in s:
        parsed = urllib.parse.urlsplit(s)
        host = parsed.netloc or parsed.path.split("/", 1)[0]
    else:
        host = s.split("/", 1)[0]
    return host.strip() or "ehtracker.org"


def index_torrent_pools(paths: AppPaths, workers: int = 4, quiet: bool = False) -> int:
    """Incrementally indexes all configured paths.torrent_dirs (recursively) into pipeline.sqlite."""
    workers = max(1, int(workers))
    pconn = init_pipeline_db(paths.pipeline_db)
    try:
        pcur = pconn.cursor()

        cached = {
            row[0]: (int(row[1]), int(row[2]))
            for row in pcur.execute("SELECT path, mtime_ns, fsize FROM torrent_files;")
        }

        active_paths: dict[str, int] = {}
        to_parse: list[tuple[str, int]] = []

        for pool_prio, tdir in enumerate(paths.torrent_dirs):
            if not tdir or not os.path.isdir(tdir):
                continue
            visited_dirs: set[tuple[int, int]] = set()
            for root, dirs, files in os.walk(tdir, followlinks=True):
                try:
                    rst = os.stat(root)
                    dir_id = (rst.st_dev, rst.st_ino)
                    if dir_id in visited_dirs:
                        dirs[:] = []
                        continue
                    visited_dirs.add(dir_id)
                except OSError:
                    dirs[:] = []
                    continue
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                for fn in files:
                    if not fn.endswith(".torrent"):
                        continue
                    full = os.path.join(root, fn)
                    try:
                        if not os.path.isfile(full):
                            continue
                        st = os.stat(full)
                    except OSError:
                        continue
                    abs_p = os.path.abspath(full)
                    if abs_p not in active_paths:
                        active_paths[abs_p] = pool_prio
                        prev = cached.get(abs_p)
                        if prev != (st.st_mtime_ns, st.st_size):
                            to_parse.append((abs_p, pool_prio))

        stale_paths = [p for p in cached if p not in active_paths]
        if stale_paths:
            for i in range(0, len(stale_paths), 900):
                chunk = stale_paths[i : i + 900]
                qm = ",".join("?" for _ in chunk)
                pcur.execute(f"DELETE FROM torrent_files WHERE path IN ({qm});", chunk)

        if to_parse:
            if not quiet:
                print(
                    f"[*] Parsing {len(to_parse):,} new/changed .torrent files ({workers} workers)..."
                )
            prio_map = dict(to_parse)
            paths_only = [p for p, _ in to_parse]
            batch: list[tuple[Any, ...]] = []
            done = 0

            with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
                for abs_p, res in ex.map(parse_torrent_file, paths_only, chunksize=64):
                    done += 1
                    if res is not None:
                        batch.append(
                            (
                                abs_p,
                                int(res.get("mtime_ns") or 0),
                                int(res.get("fsize") or 0),
                                1 if res.get("valid") else 0,
                                str(res.get("info_hash") or ""),
                                str(res.get("name") or ""),
                                int(res.get("payload_size") or 0),
                                int(res.get("file_count") or 0),
                                prio_map[abs_p],
                            )
                        )
                    if len(batch) >= 1000:
                        pcur.executemany(
                            """
                            INSERT OR REPLACE INTO torrent_files (
                                path, mtime_ns, fsize, valid, info_hash,
                                name, payload_size, file_count, pool_priority
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            batch,
                        )
                        batch.clear()
                    if not quiet and (done % 2500 == 0 or done == len(paths_only)):
                        print(f"    Parsed {done:,}/{len(paths_only):,}...", end="\r")
            if batch:
                pcur.executemany(
                    """
                    INSERT OR REPLACE INTO torrent_files (
                        path, mtime_ns, fsize, valid, info_hash,
                        name, payload_size, file_count, pool_priority
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    batch,
                )
            if not quiet:
                print()

        # Keep pool_priority synced if torrent_dirs order changed in config
        pcur.executemany(
            "UPDATE torrent_files SET pool_priority = ? WHERE path = ? AND pool_priority != ?;",
            [(prio, p, prio) for p, prio in active_paths.items()],
        )
        pconn.commit()

        valid_cnt = pcur.execute(
            "SELECT COUNT(DISTINCT info_hash) FROM torrent_files WHERE valid = 1;"
        ).fetchone()[0]
        invalid_cnt = pcur.execute(
            "SELECT COUNT(*) FROM torrent_files WHERE valid = 0;"
        ).fetchone()[0]
    finally:
        pconn.close()

    if not quiet:
        print(
            f"[✓] Indexed {len(active_paths):,} .torrent files -> {valid_cnt:,} unique valid hashes "
            f"({invalid_cnt:,} invalid, {len(stale_paths):,} pruned)."
        )
    return int(valid_cnt)


def _dedup_torrents(paths: AppPaths, args: Any) -> None:
    index_torrent_pools(paths, workers=args.workers)
    pconn = init_pipeline_db(paths.pipeline_db)
    try:
        rows = pconn.execute(
            """
            SELECT path, info_hash, valid, pool_priority
            FROM torrent_files
            ORDER BY info_hash, pool_priority ASC, path ASC;
            """
        ).fetchall()

        by_hash: dict[str, list[tuple[str, int]]] = {}
        invalid_files: list[str] = []
        for path, ih, valid, prio in rows:
            if not valid or not ih:
                invalid_files.append(path)
                continue
            by_hash.setdefault(ih, []).append((path, int(prio)))

        dupes: list[str] = []
        for entries in by_hash.values():
            if len(entries) <= 1:
                continue
            # Prefer: lower pool_priority, titled filename over 40-hex, then lexicographical path
            entries.sort(
                key=lambda e: (e[1], 1 if HEX40_RE.match(os.path.basename(e[0])) else 0, e[0])
            )
            dupes.extend(p for p, _ in entries[1:])

        to_remove = list(dupes)
        if args.remove_invalid:
            to_remove.extend(invalid_files)

        mode = "EXECUTE" if args.execute else "DRY-RUN"
        print(f"\n=== TORRENT DEDUP ({mode}) ===")
        print(f"Unique valid hashes     : {len(by_hash):,}")
        print(f"Duplicate .torrent files: {len(dupes):,}")
        print(
            f"Invalid .torrent files  : {len(invalid_files):,} ({'removing' if args.remove_invalid else 'keeping'})"
        )

        if not args.execute or not to_remove:
            if not args.execute and to_remove:
                print("Dry-run complete. Re-run with --execute to delete duplicate files.")
            return

        removed = 0
        for p in to_remove:
            with contextlib.suppress(OSError):
                os.remove(p)
                pconn.execute("DELETE FROM torrent_files WHERE path = ?;", (p,))
                removed += 1
        pconn.commit()
        print(f"[✓] Removed {removed:,} files and updated pipeline.sqlite.")
    finally:
        pconn.close()


def _fetch_missing_torrents(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if not paths.eh_db or not os.path.isfile(paths.eh_db):
        print(f"[ERROR] EH reference DB not found: {paths.eh_db}")
        return
    if not paths.torrent_dirs:
        print("[ERROR] No paths.torrent_dirs configured in pandashelf.toml.")
        return

    dest_dir = os.path.abspath(args.dest or paths.torrent_dirs[0])
    os.makedirs(dest_dir, exist_ok=True)
    index_torrent_pools(paths, workers=args.workers)

    pconn = init_pipeline_db(paths.pipeline_db)
    try:
        have_hashes = {
            r[0].lower()
            for r in pconn.execute("SELECT info_hash FROM torrent_files WHERE valid = 1;")
            if r[0]
        }
    finally:
        pconn.close()

    # Skip already-acquired hashes and GIDs in ledger.sqlite
    acquired_hashes: set[str] = set()
    acquired_gids: set[int] = set()
    if os.path.isfile(paths.ledger_db):
        lconn = open_master_ro(paths.ledger_db)
        try:
            for src, sid, ih in lconn.execute("SELECT source, source_id, info_hash FROM acquired;"):
                if ih:
                    acquired_hashes.add(str(ih).lower())
                if src == "ehentai" and sid and str(sid).isdigit():
                    acquired_gids.add(int(sid))
        finally:
            lconn.close()

    candidates: list[tuple[int, str, str]] = []
    mconn = open_master_ro(paths.eh_db)
    try:
        mcur = mconn.cursor()
        eh_tables = {
            str(r[0]) for r in mcur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
        }
        if not {"gallery", "torrent"}.issubset(eh_tables):
            print(f"[ERROR] Required 'gallery'/'torrent' tables missing in {paths.eh_db}")
            return
        has_rel_tags = {"gid_tid", "tag"}.issubset(eh_tables)

        gfilter = GalleryFilter(config.get("filters"))
        avail_cols = {r[1] for r in mcur.execute("PRAGMA table_info(gallery);")}
        tag_cols = [c for c in TAG_COLS if c in avail_cols]
        sel_cols = [
            c
            for c in (
                "gid",
                "category",
                "expunged",
                "removed",
                "replaced",
                "current_gid",
                *tag_cols,
            )
            if c in avail_cols
        ]
        col_sql = ", ".join(f"`{c}`" for c in sel_cols)

        # Candidate torrents in DB not already on disk or acquired
        print("[*] Scanning eh_database.sqlite for missing .torrent files...")
        missing_by_gid: dict[int, list[tuple[str, str, int]]] = {}
        for gid, thash, tname, added, exp in mcur.execute(
            "SELECT gid, hash, name, added, expunged FROM torrent WHERE hash IS NOT NULL AND hash != '';"
        ):
            if exp or int(gid) in acquired_gids:
                continue
            h = str(thash).strip().lower()
            if not _HEX40_HASH_RE.match(h) or h in have_hashes or h in acquired_hashes:
                continue
            missing_by_gid.setdefault(int(gid), []).append((h, str(tname or h), int(added or 0)))

        gids = sorted(missing_by_gid.keys(), reverse=True)
        for i in range(0, len(gids), 900):
            chunk = gids[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            gals: dict[int, dict[str, Any]] = {}
            for row in mcur.execute(f"SELECT {col_sql} FROM gallery WHERE gid IN ({qm});", chunk):
                d = dict(zip(sel_cols, row, strict=True))
                gals[int(d["gid"])] = d

            rel_tags: dict[int, set[str]] = {}
            if has_rel_tags:
                for g_v, tname in mcur.execute(
                    f"SELECT gt.gid, t.name FROM gid_tid gt JOIN tag t ON t.id = gt.tid WHERE gt.gid IN ({qm});",
                    chunk,
                ):
                    if tname:
                        rel_tags.setdefault(int(g_v), set()).add(tname.strip().lower())

            for gid in chunk:
                g = gals.get(gid)
                if not g:
                    continue
                if not args.all_torrents:
                    if g.get("replaced"):
                        continue
                    cg = g.get("current_gid")
                    if isinstance(cg, int) and cg > 0 and cg != gid:
                        continue
                    tags = collect_gallery_tags(g, rel_tags.get(gid))
                    ok, _ = gfilter.evaluate(g, tags)
                    if not ok:
                        continue
                tors = sorted(missing_by_gid[gid], key=lambda x: x[2], reverse=True)
                best_h, best_name, _ = tors[0]
                candidates.append((gid, best_h, best_name))
    finally:
        mconn.close()

    if args.limit > 0:
        candidates = candidates[: args.limit]

    print(f"[*] Missing matching torrents to fetch: {len(candidates):,} -> {dest_dir}")
    if not candidates or args.dry_run:
        return

    tracker_host = _clean_tracker_host(args.tracker)

    if args.method == "http":
        stop_flag = False

        def _on_sig(_s: int, _f: Any) -> None:
            nonlocal stop_flag
            if not stop_flag:
                stop_flag = True
                print("\n[!] Stopping cleanly after current request...")

        prev_int = signal.signal(signal.SIGINT, _on_sig)
        prev_term = signal.signal(signal.SIGTERM, _on_sig)
        delay = max(0.0, float(args.delay))
        ok = fail = 0
        try:
            for idx, (gid, thash, _) in enumerate(candidates, 1):
                if stop_flag:
                    break
                url = f"https://{tracker_host}/get/{gid}/{thash}.torrent"
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                try:
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        raw = resp.read()
                    parsed = parse_torrent_bytes(raw)
                    if parsed and parsed["info_hash"] == thash:
                        out_p = os.path.join(dest_dir, f"{thash}.torrent")
                        tmp_p = f"{out_p}.tmp.{os.getpid()}"
                        try:
                            with open(tmp_p, "wb") as f:
                                f.write(raw)
                            os.replace(tmp_p, out_p)
                        except OSError:
                            with contextlib.suppress(OSError):
                                os.remove(tmp_p)
                            fail += 1
                        else:
                            ok += 1
                    else:
                        fail += 1
                except urllib.error.HTTPError as exc:
                    if exc.code in _ABORT_HTTP_CODES:
                        print(
                            f"\n[ABORT] Tracker returned HTTP {exc.code} ({exc.reason}) — "
                            "stopping to protect IP."
                        )
                        break
                    fail += 1
                except Exception:
                    fail += 1
                if idx % 10 == 0 or idx == len(candidates):
                    print(
                        f"    HTTP fetched {idx:,}/{len(candidates):,} | ok={ok:,} fail={fail:,}",
                        end="\r",
                    )
                if delay > 0 and idx < len(candidates) and not stop_flag:
                    time.sleep(delay)
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        print(f"\n[✓] HTTP fetch done: {ok:,} saved, {fail:,} failed.")
        index_torrent_pools(paths, workers=args.workers)
        return

    # Magnet metadata-only fetch via aria2c (no permanent magnets_split_* files left behind)
    aria2 = shutil.which("aria2c")
    if not aria2:
        print("[ERROR] aria2c not found on PATH.")
        return

    dl_cfg = config.get("download", {})
    extra_tr = dl_cfg.get("extra_trackers", [])
    extra_tr_str = "".join(f"&tr={urllib.parse.quote(tr, safe='')}" for tr in extra_tr)
    dht_path = os.path.join(paths.state_dir, "dht_meta.dat")
    os.makedirs(paths.state_dir, exist_ok=True)

    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", prefix="pandashelf_mag_", suffix=".txt", delete=False
    ) as tf:
        mag_file = tf.name
        for gid, thash, tname in candidates:
            eh_tr = f"http://{tracker_host}/{gid}/announce"
            clean_nm = urllib.parse.quote(html.unescape(tname), safe="")
            tr_q = f"&tr={urllib.parse.quote(eh_tr, safe='')}{extra_tr_str}"
            tf.write(f"magnet:?xt=urn:btih:{thash}&dn={clean_nm}{tr_q}\n")

    try:
        cmd = [
            aria2,
            "-i",
            mag_file,
            "-d",
            dest_dir,
            "--bt-metadata-only=true",
            "--bt-save-metadata=true",
            "--follow-torrent=false",
            "--bt-stop-timeout=30",
            "--bt-tracker-connect-timeout=10",
            "--bt-tracker-timeout=10",
            "-j",
            "50",
            "--enable-dht=true",
            f"--dht-file-path={dht_path}",
            "--listen-port=6881-6999",
            "--dht-listen-port=6881-6999",
            "--peer-id-prefix=-TR2940-",
            "--peer-agent=Transmission/2.94",
            "--auto-file-renaming=false",
            "--allow-overwrite=false",
        ]
        subprocess.run(cmd, check=False)
    finally:
        with contextlib.suppress(OSError):
            os.remove(mag_file)

    index_torrent_pools(paths, workers=args.workers)


def run_torrents(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if args.action == "index":
        index_torrent_pools(paths, workers=args.workers)
    elif args.action == "dedup":
        _dedup_torrents(paths, args)
    elif args.action == "fetch":
        _fetch_missing_torrents(paths, config, args)
