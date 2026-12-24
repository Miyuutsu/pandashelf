"""Resumable E-Hentai gdata batch-API checker backed by pipeline.sqlite and eh_database.sqlite."""

import json
import os
import signal
import time
import urllib.error
import urllib.request
from typing import Any

from modules.config import TAG_COLS, AppPaths
from modules.database import open_master_ro
from modules.state_db import init_pipeline_db, open_wal_db, resolve_log_path
from tools.filters import GalleryFilter, collect_gallery_tags

API_URL = "https://api.e-hentai.org/api.php"
_ABORT_HTTP_CODES = {403, 429, 503, 509}


def _export_alive_urls(paths: AppPaths, pconn: Any) -> None:
    out_log = resolve_log_path(paths.logs_dir, None, "alive_to_scrape.txt")
    rows = pconn.execute(
        "SELECT gid, token FROM api_checks WHERE status = 'alive_no_torrent' ORDER BY gid DESC;"
    ).fetchall()
    with open(out_log, "w", encoding="utf-8") as f:
        for gid, tok in rows:
            f.write(f"https://exhentai.org/g/{gid}/{tok}/\n")
    print(f"\n[*] Wrote {len(rows):,} alive no-torrent URLs to {out_log}")


def run_check_alive(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if not paths.eh_db or not os.path.isfile(paths.eh_db):
        print(f"[ERROR] EH reference DB not found: {paths.eh_db}")
        return

    pconn = init_pipeline_db(paths.pipeline_db)
    try:
        already_checked = (
            set()
            if args.recheck
            else {int(r[0]) for r in pconn.execute("SELECT gid FROM api_checks;")}
        )

        candidates: list[tuple[int, str]] = []
        ro_conn = open_master_ro(paths.eh_db)
        try:
            ro_cur = ro_conn.cursor()
            tables = {
                str(r[0])
                for r in ro_cur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
            }
            if "gallery" not in tables:
                print(f"[ERROR] No 'gallery' table in {paths.eh_db}")
                return
            has_torrent = "torrent" in tables
            has_rel_tags = {"gid_tid", "tag"}.issubset(tables)

            avail_cols = {r[1] for r in ro_cur.execute("PRAGMA table_info(gallery);")}
            tag_cols = [c for c in TAG_COLS if c in avail_cols]
            sel_cols = [
                c
                for c in (
                    "gid",
                    "token",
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
            tor_filter = (
                """
                  AND NOT EXISTS (
                      SELECT 1 FROM torrent t WHERE t.gid = g.gid AND COALESCE(t.expunged, 0) = 0
                  )
                """
                if has_torrent
                else ""
            )

            print("[*] Finding no-torrent galleries in eh_database.sqlite...")
            raw_rows = ro_cur.execute(
                f"""
                SELECT {col_sql}
                FROM gallery g
                WHERE g.token IS NOT NULL AND g.token != ''
                {tor_filter}
                ORDER BY g.gid DESC;
                """
            ).fetchall()

            gfilter = GalleryFilter(config.get("filters"))
            for i in range(0, len(raw_rows), 900):
                chunk = [dict(zip(sel_cols, r, strict=True)) for r in raw_rows[i : i + 900]]
                gids = [int(d["gid"]) for d in chunk if int(d["gid"]) not in already_checked]
                if not gids:
                    continue

                rel_tags: dict[int, set[str]] = {}
                if not args.all_galleries and has_rel_tags:
                    qm = ",".join("?" for _ in gids)
                    for g_v, tname in ro_cur.execute(
                        f"SELECT gt.gid, t.name FROM gid_tid gt JOIN tag t ON t.id = gt.tid WHERE gt.gid IN ({qm});",
                        gids,
                    ):
                        if tname:
                            rel_tags.setdefault(int(g_v), set()).add(tname.strip().lower())

                for d in chunk:
                    gid = int(d["gid"])
                    if gid in already_checked:
                        continue
                    if not args.all_galleries:
                        if d.get("replaced"):
                            continue
                        cg = d.get("current_gid")
                        if isinstance(cg, int) and cg > 0 and cg != gid:
                            continue
                        ok, _ = gfilter.evaluate(d, collect_gallery_tags(d, rel_tags.get(gid)))
                        if not ok:
                            continue
                    candidates.append((gid, str(d["token"])))
                    if args.limit > 0 and len(candidates) >= args.limit:
                        break
                if args.limit > 0 and len(candidates) >= args.limit:
                    break
        finally:
            ro_conn.close()

        print(f"[*] Queued {len(candidates):,} unchecked galleries for batch API lookup (25/req).")
        if not candidates or args.dry_run:
            if args.export_alive and not args.dry_run:
                _export_alive_urls(paths, pconn)
            return

        mconn = open_wal_db(paths.eh_db)
        try:
            mcur = mconn.cursor()
            stop_flag = False

            def _on_sig(_s: int, _f: Any) -> None:
                nonlocal stop_flag
                stop_flag = True
                print("\n[!] Stopping cleanly after current batch...")

            prev_int = signal.signal(signal.SIGINT, _on_sig)
            prev_term = signal.signal(signal.SIGTERM, _on_sig)
            alive_cnt = tor_found_cnt = dead_cnt = checked_cnt = 0

            try:
                for i in range(0, len(candidates), 25):
                    if stop_flag:
                        break
                    chunk = candidates[i : i + 25]
                    payload = json.dumps(
                        {"method": "gdata", "gidlist": [[g, t] for g, t in chunk], "namespace": 1}
                    ).encode("utf-8")
                    req = urllib.request.Request(
                        API_URL,
                        data=payload,
                        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                            data = json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        if exc.code in _ABORT_HTTP_CODES:
                            print(
                                f"\n[ABORT] EH API returned HTTP {exc.code} ({exc.reason}) — "
                                "stopping to protect IP."
                            )
                            break
                        print(f"\n[WARN] Batch {i // 25} failed (HTTP {exc.code}); sleeping 10s...")
                        time.sleep(10)
                        continue
                    except Exception as exc:
                        print(f"\n[WARN] Batch {i // 25} failed ({exc}); sleeping 10s...")
                        time.sleep(10)
                        continue

                    if (
                        not isinstance(data, dict)
                        or data.get("error")
                        or not isinstance(data.get("gmetadata"), list)
                    ):
                        err_msg = (
                            data.get("error") if isinstance(data, dict) else "unexpected response"
                        )
                        print(
                            f"\n[ERROR] EH API error ({err_msg}) — stopping without marking batch dead."
                        )
                        break

                    now = int(time.time())
                    meta_map = {
                        int(g["gid"]): g
                        for g in data["gmetadata"]
                        if isinstance(g, dict) and "gid" in g
                    }

                    for gid, tok in chunk:
                        checked_cnt += 1
                        g = meta_map.get(gid)
                        if not g or g.get("error"):
                            dead_cnt += 1
                            pconn.execute(
                                "INSERT OR REPLACE INTO api_checks (gid, token, status, torrents_found, checked_at) VALUES (?, ?, 'dead', 0, ?);",
                                (gid, tok, now),
                            )
                            continue

                        tors = [
                            t
                            for t in g.get("torrents", [])
                            if isinstance(t, dict) and t.get("hash")
                        ]
                        if tors:
                            tor_found_cnt += len(tors)
                            for t in tors:
                                mcur.execute(
                                    """
                                    INSERT INTO torrent (gid, name, hash, added, tsize, fsize, expunged)
                                    VALUES (?, ?, ?, ?, ?, ?, 0)
                                    ON CONFLICT(gid, hash) DO UPDATE SET
                                        name = COALESCE(NULLIF(torrent.name, ''), excluded.name),
                                        added = COALESCE(torrent.added, excluded.added),
                                        tsize = COALESCE(torrent.tsize, excluded.tsize),
                                        fsize = COALESCE(torrent.fsize, excluded.fsize),
                                        expunged = 0;
                                    """,
                                    (
                                        gid,
                                        t.get("name"),
                                        str(t["hash"]).lower(),
                                        int(t["added"])
                                        if str(t.get("added", "")).isdigit()
                                        else None,
                                        int(t["tsize"])
                                        if str(t.get("tsize", "")).isdigit()
                                        else None,
                                        int(t["fsize"])
                                        if str(t.get("fsize", "")).isdigit()
                                        else None,
                                    ),
                                )
                            pconn.execute(
                                "INSERT OR REPLACE INTO api_checks (gid, token, status, torrents_found, checked_at) VALUES (?, ?, 'found_torrent', ?, ?);",
                                (gid, tok, len(tors), now),
                            )
                        else:
                            alive_cnt += 1
                            pconn.execute(
                                "INSERT OR REPLACE INTO api_checks (gid, token, status, torrents_found, checked_at) VALUES (?, ?, 'alive_no_torrent', 0, ?);",
                                (gid, tok, now),
                            )

                    mconn.commit()
                    pconn.commit()
                    print(
                        f"  Checked {checked_cnt:,}/{len(candidates):,} | "
                        f"Alive(no tor)={alive_cnt:,} | NewTorrents={tor_found_cnt:,} | Dead={dead_cnt:,}   ",
                        end="\r",
                    )
                    if i + 25 < len(candidates) and not stop_flag:
                        time.sleep(max(0.0, float(args.delay)))
            finally:
                signal.signal(signal.SIGINT, prev_int)
                signal.signal(signal.SIGTERM, prev_term)
        finally:
            mconn.close()

        if args.export_alive:
            _export_alive_urls(paths, pconn)

        print(
            f"\n[✓] API check complete: checked={checked_cnt:,}, alive_no_torrent={alive_cnt:,}, "
            f"new_torrents_inserted={tor_found_cnt:,}, dead={dead_cnt:,}."
        )
    finally:
        pconn.close()
