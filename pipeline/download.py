"""Managed local aria2c JSON-RPC download runner with live per-file verification and promotion."""

import base64
import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
import urllib.request
from typing import Any

from core.config import AppPaths
from core.utils import fmt_bytes
from pipeline.promote import promote_single_item
from pipeline.state_db import init_ledger_db, init_pipeline_db


def _pick_free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return preferred


class _Aria2RPC:
    def __init__(self, port: int, secret: str):
        self.url = f"http://127.0.0.1:{port}/jsonrpc"
        self.token = f"token:{secret}"
        self._id = 0

    def call(self, method: str, params: list[Any] | None = None, timeout: float = 15.0) -> Any:
        self._id += 1
        full_params = [self.token, *(params or [])]
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": str(self._id), "method": method, "params": full_params}
        ).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = json.loads(resp.read().decode("utf-8"))
        if "error" in body:
            raise RuntimeError(body["error"].get("message", str(body["error"])))
        return body.get("result")


def _wait_for_rpc(rpc: _Aria2RPC, proc: subprocess.Popen[bytes], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        with contextlib.suppress(Exception):
            rpc.call("aria2.getVersion", timeout=2.0)
            return True
        time.sleep(0.25)
    return False


def _stop_aria2(rpc: _Aria2RPC, proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(Exception):
        rpc.call("aria2.shutdown", timeout=5.0)
    try:
        proc.wait(timeout=15)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(Exception):
        rpc.call("aria2.forceShutdown", timeout=3.0)
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


def _collect_stopped(
    rpc: _Aria2RPC,
    in_flight: dict[str, dict[str, Any]],
    waiting_promote: dict[str, tuple[dict[str, Any], int]],
    pconn: sqlite3.Connection,
    stats: dict[str, int],
) -> None:
    try:
        stopped = rpc.call(
            "aria2.tellStopped", [0, 500, ["gid", "status", "errorCode", "errorMessage"]]
        )
    except Exception:
        stopped = []

    dirty = False
    now = int(time.time())
    for st_item in stopped or []:
        rgid = str(st_item.get("gid") or "")
        item = in_flight.pop(rgid, None)
        with contextlib.suppress(Exception):
            rpc.call("aria2.removeDownloadResult", [rgid], timeout=5.0)
        if item is None:
            continue

        st_val = st_item.get("status")
        if st_val == "complete":
            waiting_promote[rgid] = (item, 0)
        else:
            err_msg = (
                st_item.get("errorMessage")
                or f"aria2 status={st_val} code={st_item.get('errorCode')}"
            )
            pconn.execute(
                "UPDATE queue_items SET status = 'stalled', last_error = ?, updated_at = ? WHERE info_hash = ?;",
                (str(err_msg), now, item["info_hash"]),
            )
            stats["stalled"] += 1
            dirty = True

    if dirty:
        pconn.commit()


def run_download(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    aria2 = shutil.which("aria2c")
    if not aria2:
        print("[ERROR] aria2c not found on PATH. Install aria2 first.")
        return

    dl_cfg = config.get("download", {})
    max_concurrent = max(1, int(args.max_concurrent or dl_cfg.get("max_concurrent", 25)))
    rpc_port = _pick_free_port(int(args.rpc_port or dl_cfg.get("rpc_port", 6811)))
    secret = secrets.token_hex(16)
    compute_fp = bool(config.get("providers", {}).get("compute_fingerprints", True))

    os.makedirs(paths.downloads_dir, exist_ok=True)
    os.makedirs(paths.completed_dir, exist_ok=True)
    os.makedirs(paths.state_dir, exist_ok=True)

    pconn = init_pipeline_db(paths.pipeline_db)
    pconn.row_factory = sqlite3.Row
    lconn = init_ledger_db(paths.ledger_db)

    try:
        # Include previously interrupted 'downloading' items first, then 'pending'
        statuses = ["downloading", "pending"]
        if args.retry_stalled:
            statuses.append("stalled")
        qm = ",".join("?" for _ in statuses)

        query = f"""
            SELECT info_hash, gid, lineage_root, torrent_path, target_name,
                   target_subdir, size_bytes, file_count, priority
            FROM queue_items
            WHERE status IN ({qm})
            ORDER BY priority DESC, gid DESC
        """
        pending_rows = [dict(r) for r in pconn.execute(query, statuses).fetchall()]
        if args.limit > 0:
            pending_rows = pending_rows[: args.limit]

        if not pending_rows:
            print("[✓] No queued torrents to download. Run `pandashelf_cli.py queue` first.")
            return

        total_bytes = sum(int(r["size_bytes"] or 0) for r in pending_rows)
        print(
            f"[*] Starting managed aria2c RPC on 127.0.0.1:{rpc_port} | "
            f"{len(pending_rows):,} queued torrents ({fmt_bytes(total_bytes)}) | max_concurrent={max_concurrent}"
        )

        extra_trackers = [
            str(t).strip() for t in dl_cfg.get("extra_trackers", []) if str(t).strip()
        ]
        extra_tr = ",".join(extra_trackers)
        gid_tracker_tpl = str(
            dl_cfg.get("gid_tracker_template", "http://ehtracker.org/{gid}/announce") or ""
        ).strip()
        dht_path = os.path.join(paths.state_dir, "dht_dl.dat")
        aria2_log = os.path.join(paths.logs_dir, "aria2_rpc.log")
        os.makedirs(paths.logs_dir, exist_ok=True)

        cmd = [
            aria2,
            "--enable-rpc=true",
            "--rpc-listen-all=false",
            f"--rpc-listen-port={rpc_port}",
            f"--rpc-secret={secret}",
            f"--dir={paths.downloads_dir}",
            f"--max-concurrent-downloads={max_concurrent}",
            "--seed-time=0",
            f"--bt-stop-timeout={int(dl_cfg.get('bt_stop_timeout', 60))}",
            f"--bt-tracker-connect-timeout={int(dl_cfg.get('bt_tracker_timeout', 15))}",
            f"--bt-tracker-timeout={int(dl_cfg.get('bt_tracker_timeout', 15))}",
            f"--max-overall-upload-limit={dl_cfg.get('max_upload_limit', '50K')}",
            f"--bt-max-peers={int(dl_cfg.get('bt_max_peers', 40))}",
            f"--bt-max-open-files={int(dl_cfg.get('bt_max_open_files', 256))}",
            f"--file-allocation={dl_cfg.get('file_allocation', 'falloc')}",
            f"--disk-cache={dl_cfg.get('disk_cache', '512M')}",
            "--enable-dht=true",
            f"--listen-port={dl_cfg.get('listen_port', '7000-7199')}",
            f"--dht-listen-port={dl_cfg.get('listen_port', '7000-7199')}",
            "--bt-enable-lpd=false",
            f"--dht-file-path={dht_path}",
            *(
                [f"--dht-entry-point={dl_cfg['dht_entry_point']}"]
                if dl_cfg.get("dht_entry_point")
                else []
            ),
            "--peer-id-prefix=-TR2940-",
            "--peer-agent=Transmission/2.94",
            "--continue=true",
            "--auto-file-renaming=false",
            "--allow-overwrite=false",
            "--bt-hash-check-seed=false",
            "--bt-remove-unselected-file=true",
            "--summary-interval=0",
            "--console-log-level=warn",
            f"--log={aria2_log}",
            "--log-level=notice",
        ]
        if extra_tr:
            cmd.append(f"--bt-tracker={extra_tr}")

        # Isolate aria2c into its own session so terminal Ctrl+C triggers clean RPC shutdown
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        rpc = _Aria2RPC(rpc_port, secret)

        stop_requested = False

        def _on_signal(_signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            if not stop_requested:
                stop_requested = True
                print(
                    "\n[!] Signal received — shutting down aria2c cleanly and flushing checkpoints..."
                )

        prev_sigint = signal.signal(signal.SIGINT, _on_signal)
        prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)

        # Track live RPC jobs: rpc_gid -> queue item dict
        in_flight: dict[str, dict[str, Any]] = {}
        waiting_promote: dict[str, tuple[dict[str, Any], int]] = {}  # rpc_gid -> (item, retries)
        cursor = 0
        stats = {"completed": 0, "mismatch": 0, "invalid": 0, "stalled": 0, "skipped": 0}
        feed_limit = max_concurrent + 5

        try:
            if not _wait_for_rpc(rpc, proc):
                print(f"[ERROR] aria2c RPC failed to start. Check {aria2_log}.")
                return

            while not stop_requested:
                if proc.poll() is not None:
                    print("\n[WARN] aria2c exited unexpectedly.")
                    break

                # 1. Feed new torrents up to feed_limit (batched DB commit)
                feed_dirty = False
                while (
                    cursor < len(pending_rows)
                    and len(in_flight) < feed_limit
                    and not stop_requested
                ):
                    row = pending_rows[cursor]
                    cursor += 1
                    item = {
                        "info_hash": row["info_hash"],
                        "gid": row["gid"],
                        "lineage_root": row["lineage_root"],
                        "torrent_path": row["torrent_path"],
                        "target_name": row["target_name"],
                        "target_subdir": row["target_subdir"] or "",
                        "size_bytes": int(row["size_bytes"] or 0),
                        "file_count": int(row["file_count"] or 0),
                    }
                    if not os.path.isfile(item["torrent_path"]):
                        pconn.execute(
                            "UPDATE queue_items SET status = 'skipped', last_error = 'missing .torrent', updated_at = ? WHERE info_hash = ?;",
                            (int(time.time()), item["info_hash"]),
                        )
                        stats["skipped"] += 1
                        feed_dirty = True
                        continue

                    try:
                        with open(item["torrent_path"], "rb") as tf:
                            raw_tor = tf.read()
                        b64_tor = base64.b64encode(raw_tor).decode("ascii")
                    except OSError as exc:
                        pconn.execute(
                            "UPDATE queue_items SET status = 'skipped', last_error = ?, updated_at = ? WHERE info_hash = ?;",
                            (f"unreadable .torrent: {exc}", int(time.time()), item["info_hash"]),
                        )
                        stats["skipped"] += 1
                        feed_dirty = True
                        continue

                    target_dir = (
                        os.path.join(paths.downloads_dir, item["target_subdir"])
                        if item["target_subdir"]
                        else paths.downloads_dir
                    )
                    os.makedirs(target_dir, exist_ok=True)

                    rpc_opts: dict[str, str] = {"dir": target_dir}
                    if gid_tracker_tpl:
                        raw_low = raw_tor.lower()
                        gid_trackers: list[str] = []
                        for cand_gid in (item["lineage_root"], item["gid"]):
                            if not cand_gid:
                                continue
                            tr_url = gid_tracker_tpl.replace("{gid}", str(cand_gid))
                            if (
                                tr_url not in gid_trackers
                                and tr_url.lower().encode("utf-8") not in raw_low
                            ):
                                gid_trackers.append(tr_url)
                        if gid_trackers:
                            per_dl_trackers = [
                                *gid_trackers,
                                *(t for t in extra_trackers if t not in gid_trackers),
                            ]
                            rpc_opts["bt-tracker"] = ",".join(per_dl_trackers)

                    try:
                        rpc_gid = rpc.call("aria2.addTorrent", [b64_tor, [], rpc_opts])
                        in_flight[str(rpc_gid)] = item
                        pconn.execute(
                            "UPDATE queue_items SET status = 'downloading', attempts = attempts + 1, updated_at = ? WHERE info_hash = ?;",
                            (int(time.time()), item["info_hash"]),
                        )
                        feed_dirty = True
                    except Exception as exc:
                        pconn.execute(
                            "UPDATE queue_items SET status = 'stalled', last_error = ?, updated_at = ? WHERE info_hash = ?;",
                            (str(exc), int(time.time()), item["info_hash"]),
                        )
                        stats["stalled"] += 1
                        feed_dirty = True

                if feed_dirty:
                    pconn.commit()

                # 2. Poll stopped downloads and queue for promotion
                _collect_stopped(rpc, in_flight, waiting_promote, pconn, stats)

                # 3. Run promotion for completed items (retrying briefly if .aria2 unlink lags)
                promote_dirty = False
                for rgid in list(waiting_promote.keys()):
                    item, tries = waiting_promote[rgid]
                    outcome, detail = promote_single_item(
                        paths,
                        pconn,
                        lconn,
                        info_hash=item["info_hash"],
                        gid=item["gid"],
                        lineage_root=item["lineage_root"],
                        target_name=item["target_name"],
                        target_subdir=item["target_subdir"],
                        expected_bytes=item["size_bytes"],
                        expected_files=item["file_count"],
                        compute_fp=compute_fp,
                        dry_run=False,
                        config=config,
                    )
                    if outcome == "incomplete_aria2" and tries < 5:
                        waiting_promote[rgid] = (item, tries + 1)
                        continue
                    waiting_promote.pop(rgid, None)
                    if outcome == "completed":
                        stats["completed"] += 1
                        print(f"\n  [✓] Promoted: {item['target_name'][:72]} ({detail})")
                    elif outcome == "mismatch":
                        stats["mismatch"] += 1
                        print(
                            f"\n  [!] Mismatch -> Downloads_Mismatch/: {item['target_name'][:64]} ({detail})"
                        )
                    elif outcome in ("invalid", "quarantined"):
                        stats["invalid"] += 1
                        print(
                            f"\n  [!] Invalid -> Completed_Invalid/: {item['target_name'][:64]} ({detail})"
                        )
                    else:
                        stats["stalled"] += 1
                        pconn.execute(
                            "UPDATE queue_items SET status = 'stalled', last_error = ?, updated_at = ? WHERE info_hash = ?;",
                            (f"promote:{outcome}: {detail}", int(time.time()), item["info_hash"]),
                        )
                        promote_dirty = True
                        print(
                            f"\n  [WARN] Promote {outcome}: {item['target_name'][:64]} ({detail})"
                        )
                if promote_dirty:
                    pconn.commit()

                # 4. Print live status line
                try:
                    gstat = rpc.call("aria2.getGlobalStat", timeout=5.0) or {}
                    dl_spd = int(gstat.get("downloadSpeed") or 0)
                    up_spd = int(gstat.get("uploadSpeed") or 0)
                    num_act = int(gstat.get("numActive") or 0)
                    num_wait = int(gstat.get("numWaiting") or 0)
                except Exception:
                    dl_spd = up_spd = num_act = num_wait = 0

                remaining = (len(pending_rows) - cursor) + len(in_flight)
                print(
                    f"  Active={num_act:>2} Wait={num_wait:>2} Rem={remaining:,} | "
                    f"Done={stats['completed']:,} Mis={stats['mismatch']:,} "
                    f"Inv={stats['invalid']:,} Stall={stats['stalled']:,} | "
                    f"DL={fmt_bytes(dl_spd)}/s UL={fmt_bytes(up_spd)}/s   ",
                    end="\r",
                )

                if cursor >= len(pending_rows) and not in_flight and not waiting_promote:
                    break
                time.sleep(2.0)

        finally:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)
            # Collect any downloads that finished right before shutdown signal
            if proc.poll() is None and in_flight:
                _collect_stopped(rpc, in_flight, waiting_promote, pconn, stats)
            _stop_aria2(rpc, proc)

            # Finish promoting any completed downloads queued before signal
            for item, _ in list(waiting_promote.values()):
                outcome, detail = promote_single_item(
                    paths,
                    pconn,
                    lconn,
                    info_hash=item["info_hash"],
                    gid=item["gid"],
                    lineage_root=item["lineage_root"],
                    target_name=item["target_name"],
                    target_subdir=item["target_subdir"],
                    expected_bytes=item["size_bytes"],
                    expected_files=item["file_count"],
                    compute_fp=compute_fp,
                    dry_run=False,
                    config=config,
                )
                if outcome == "completed":
                    stats["completed"] += 1
                elif outcome == "mismatch":
                    stats["mismatch"] += 1
                elif outcome in ("invalid", "quarantined"):
                    stats["invalid"] += 1

            # Reset still-in-flight rows back to 'pending' so next run resumes cleanly
            if in_flight:
                now = int(time.time())
                pconn.executemany(
                    "UPDATE queue_items SET status = 'pending', updated_at = ? WHERE info_hash = ? AND status = 'downloading';",
                    [(now, it["info_hash"]) for it in in_flight.values()],
                )
                pconn.commit()

        print(
            f"\n[✓] Download session ended | promoted={stats['completed']:,} | "
            f"mismatch={stats['mismatch']:,} | invalid={stats['invalid']:,} | "
            f"stalled={stats['stalled']:,} | skipped={stats['skipped']:,}"
        )
    finally:
        pconn.close()
        lconn.close()
