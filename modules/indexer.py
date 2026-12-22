"""Background library indexer driven by the modular ./plugins/ provider pipeline."""

import json
import os
import threading
from typing import Any

from modules.config import AppPaths
from modules.database import init_local_db
from modules.providers import (
    DiskItem,
    MetadataRecord,
    compute_fingerprint,
    load_providers,
    merge_records,
)
from modules.qt_compat import QtCore, Signal
from modules.utils import COLLISION_GID_RE, get_path_size


class IndexerThread(QtCore.QThread):
    progress = Signal(str)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, paths: AppPaths, config: dict[str, Any], force_full: bool = False):
        super().__init__()
        self.paths = paths
        self.config = config
        self.force_full = force_full
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            self._run_index()
        except Exception as exc:
            self.failed.emit(str(exc))

    def _discover_disk_entries(self) -> list[tuple[str, str, str, bool, int, int | None]]:
        completed_dir = self.paths.completed_dir
        disk_entries: list[tuple[str, str, str, bool, int, int | None]] = []

        with os.scandir(completed_dir) as top_iter:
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
                                    if payload.name.startswith(".") or payload.name.endswith(
                                        ".aria2"
                                    ):
                                        continue
                                    try:
                                        st = payload.stat()
                                        is_d = payload.is_dir()
                                    except OSError:
                                        continue
                                    rel = os.path.relpath(
                                        payload.path, self.paths.base_dir
                                    ).replace("\\", "/")
                                    disk_entries.append(
                                        (
                                            rel,
                                            payload.path,
                                            payload.name,
                                            is_d,
                                            st.st_mtime_ns,
                                            egid,
                                        )
                                    )
                    continue
                try:
                    st = entry.stat()
                    is_d = entry.is_dir()
                except OSError:
                    continue
                rel = os.path.relpath(entry.path, self.paths.base_dir).replace("\\", "/")
                disk_entries.append((rel, entry.path, entry.name, is_d, st.st_mtime_ns, None))

        return disk_entries

    def _run_index(self) -> None:
        if not os.path.isdir(self.paths.completed_dir):
            self.failed.emit(f"Library directory not found at {self.paths.completed_dir}")
            return

        self.progress.emit("Scanning library directory...")
        raw_entries = self._discover_disk_entries()

        local_conn = init_local_db(self.paths.local_db)
        lcur = local_conn.cursor()

        # Existing items map for incremental skipping
        existing: dict[str, tuple[int, int, str, str]] = {}
        if not self.force_full:
            for row in lcur.execute(
                "SELECT id, rel_path, mtime_ns, fingerprint, source FROM items;"
            ):
                existing[row[1].replace("\\", "/")] = (row[0], row[2], row[3] or "", row[4] or "")

        disk_rel_set = {e[0] for e in raw_entries}
        removed_ids = [
            row[0]
            for row in lcur.execute("SELECT id, rel_path FROM items;")
            if row[1].replace("\\", "/") not in disk_rel_set
        ]
        if removed_ids:
            for i in range(0, len(removed_ids), 900):
                chunk = removed_ids[i : i + 900]
                qm = ",".join("?" for _ in chunk)
                lcur.execute(f"DELETE FROM item_tags WHERE item_id IN ({qm});", chunk)
                lcur.execute(f"DELETE FROM items WHERE id IN ({qm});", chunk)
            local_conn.commit()

        pcfg = self.config.get("providers", {})
        want_fp = bool(pcfg.get("compute_fingerprints", True))
        stop_on_first = bool(pcfg.get("stop_on_first_match", True))

        to_process_raw = []
        for e in raw_entries:
            rel, _, _, _, mtime_ns, _ = e
            prev = existing.get(rel)
            if prev and prev[1] == mtime_ns and (not want_fp or prev[2]):
                continue
            to_process_raw.append(e)

        if not to_process_raw:
            total_cnt = lcur.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
            local_conn.close()
            self.finished_ok.emit(
                f"Up to date ({total_cnt:,} items, {len(removed_ids):,} removed)."
            )
            return

        # Build DiskItem objects (+ optional lightweight fingerprint)
        disk_items: list[DiskItem] = []
        for idx, (rel, abs_p, name, is_dir, mtime_ns, egid) in enumerate(to_process_raw, 1):
            if self._cancel.is_set():
                local_conn.close()
                return
            if idx % 200 == 0 or idx == len(to_process_raw):
                self.progress.emit(f"Inspecting files {idx:,}/{len(to_process_raw):,}...")
            if want_fp:
                fp, size_bytes = compute_fingerprint(abs_p, is_dir)
            else:
                fp = ""
                size_bytes = get_path_size(abs_p)
            disk_items.append(
                DiskItem(
                    rel_path=rel,
                    abs_path=abs_p,
                    name=name,
                    is_dir=is_dir,
                    mtime_ns=mtime_ns,
                    size_bytes=size_bytes,
                    fingerprint=fp,
                    collision_gid=egid,
                )
            )

        # Carry over user_flags (favorites/hidden/last_page) for renamed/moved files via fingerprint
        if want_fp:
            orphaned_flags = {
                row[0]: (row[1], row[2], row[3], row[4])
                for row in lcur.execute(
                    "SELECT fingerprint, rel_path, favorite, hidden, last_page FROM user_flags WHERE fingerprint != '';"
                )
                if row[1].replace("\\", "/") not in disk_rel_set
            }
            if orphaned_flags:
                existing_flag_paths = {
                    r[0].replace("\\", "/")
                    for r in lcur.execute("SELECT rel_path FROM user_flags;")
                }
                for it in disk_items:
                    if (
                        it.fingerprint
                        and it.rel_path not in existing_flag_paths
                        and it.fingerprint in orphaned_flags
                    ):
                        old_rel, fav, hid, lp = orphaned_flags.pop(it.fingerprint)
                        lcur.execute(
                            """
                            INSERT OR REPLACE INTO user_flags (rel_path, favorite, hidden, last_page, fingerprint)
                            VALUES (?, ?, ?, ?, ?);
                            """,
                            (it.rel_path, fav, hid, lp, it.fingerprint),
                        )
                        lcur.execute("DELETE FROM user_flags WHERE rel_path = ?;", (old_rel,))
                local_conn.commit()

        # Run staged metadata provider pipeline
        providers = load_providers(self.paths, self.config)
        records: dict[str, MetadataRecord] = {}
        unmatched = list(disk_items)

        for provider in providers:
            if self._cancel.is_set():
                local_conn.close()
                return
            targets = unmatched if stop_on_first else disk_items
            if not targets:
                break
            self.progress.emit(
                f"Resolving metadata via '{provider.name}' ({len(targets):,} items)..."
            )
            try:
                provider.prepare(targets)
                still_unmatched: list[DiskItem] = []
                for it in targets:
                    if self._cancel.is_set():
                        local_conn.close()
                        return
                    rec = provider.resolve(it)
                    if rec and rec.has_data():
                        if it.rel_path in records:
                            merge_records(records[it.rel_path], rec)
                        else:
                            records[it.rel_path] = rec
                    elif stop_on_first:
                        still_unmatched.append(it)
                if stop_on_first:
                    unmatched = still_unmatched
            finally:
                provider.close()

        self.progress.emit("Writing local library index...")
        matched_batch = 0
        for it in disk_items:
            rec = records.get(it.rel_path)
            if rec:
                matched_batch += 1
            else:
                rec = MetadataRecord(source="local")

            artists = sorted({val for ns, val in rec.tags if ns == "artist"})
            artists_text = ", ".join(artists[:6]) + ("..." if len(artists) > 6 else "")
            rtl_int = None if rec.rtl is None else (1 if rec.rtl else 0)
            gid_int = (
                int(rec.source_id)
                if (rec.source == "ehentai" and rec.source_id.isdigit())
                else None
            )

            lcur.execute(
                """
                INSERT INTO items (
                    rel_path, name, is_dir, mtime_ns, size_bytes, fingerprint,
                    source, source_id, gid, token,
                    title, alt_title, title_jpn, series, volume, number,
                    category, summary, language_iso, rtl, age_rating,
                    posted, rating, filecount, artists_text, urls_json, extra_json, info_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    name = excluded.name,
                    is_dir = excluded.is_dir,
                    mtime_ns = excluded.mtime_ns,
                    size_bytes = excluded.size_bytes,
                    fingerprint = excluded.fingerprint,
                    source = excluded.source,
                    source_id = excluded.source_id,
                    gid = excluded.gid,
                    token = excluded.token,
                    title = excluded.title,
                    alt_title = excluded.alt_title,
                    title_jpn = excluded.title_jpn,
                    series = excluded.series,
                    volume = excluded.volume,
                    number = excluded.number,
                    category = excluded.category,
                    summary = excluded.summary,
                    language_iso = excluded.language_iso,
                    rtl = excluded.rtl,
                    age_rating = excluded.age_rating,
                    posted = excluded.posted,
                    rating = excluded.rating,
                    filecount = excluded.filecount,
                    artists_text = excluded.artists_text,
                    urls_json = excluded.urls_json,
                    extra_json = excluded.extra_json,
                    info_hash = excluded.info_hash
                """,
                (
                    it.rel_path,
                    it.name,
                    1 if it.is_dir else 0,
                    it.mtime_ns,
                    it.size_bytes,
                    it.fingerprint,
                    rec.source or "local",
                    rec.source_id,
                    gid_int,
                    str(rec.extra.get("token") or ""),
                    rec.title,
                    rec.alt_title,
                    rec.alt_title,
                    rec.series,
                    rec.volume,
                    rec.number,
                    rec.category,
                    rec.summary,
                    rec.language_iso,
                    rtl_int,
                    rec.age_rating,
                    int(rec.posted or 0),
                    float(rec.rating or 0.0),
                    int(rec.page_count or 0),
                    artists_text,
                    json.dumps(rec.urls, ensure_ascii=False),
                    json.dumps(rec.extra, ensure_ascii=False),
                    str(rec.extra.get("info_hash") or ""),
                ),
            )
            item_id = lcur.execute(
                "SELECT id FROM items WHERE rel_path = ?;", (it.rel_path,)
            ).fetchone()[0]

            lcur.execute("DELETE FROM item_tags WHERE item_id = ?;", (item_id,))
            if rec.tags:
                lcur.executemany(
                    "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                    [(item_id, ns, val, f"{ns}:{val}") for ns, val in rec.tags],
                )

            # Keep user_flags fingerprint synced if a flag row already exists
            if it.fingerprint:
                lcur.execute(
                    "UPDATE user_flags SET fingerprint = ? WHERE rel_path = ?;",
                    (it.fingerprint, it.rel_path),
                )

        local_conn.commit()
        total_cnt = lcur.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
        prov_names = ", ".join(p.name for p in providers) or "none"
        local_conn.close()

        self.finished_ok.emit(
            f"Indexed {len(disk_items):,} items ({matched_batch:,} enriched via [{prov_names}], "
            f"{len(removed_ids):,} removed). Library total: {total_cnt:,}."
        )
