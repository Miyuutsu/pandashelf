"""Portable thumbnail cache manager (bounded LIFO async queue), background & CLI pre-generation."""

import concurrent.futures
import contextlib
import hashlib
import multiprocessing
import os
import sys
import threading
import time
from collections import OrderedDict

from modules.archives import GallerySource
from modules.config import AppPaths
from modules.database import init_local_db
from modules.qt_compat import QtCore, QtGui, Signal

_WORKER_STATE: dict[str, object] = {}


def get_thumb_cache_path(thumb_cache_dir: str, rel_path: str) -> str:
    h = hashlib.sha1(rel_path.encode("utf-8", errors="replace")).hexdigest()
    return os.path.join(thumb_cache_dir, h[:2], f"{h}.jpg")


def generate_cover_thumbnail(abs_path: str, cache_path: str, force: bool = False) -> bool:
    if not force and os.path.isfile(cache_path):
        return True
    src = GallerySource(abs_path)
    try:
        if src.error or src.page_count() == 0:
            return False
        img_indices = [i for i, e in enumerate(src.entries) if not e["is_video"]][:5]
        vid_indices = [i for i, e in enumerate(src.entries) if e["is_video"]][:1]
        img = QtGui.QImage()
        for idx in img_indices + vid_indices:
            page = src.load_page(idx, max_size=(360, 480))
            if not page["image"].isNull():
                img = page["image"]
                break
        if img.isNull():
            return False
        if img.width() > 360 or img.height() > 480:
            img = img.scaled(
                360,
                480,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        if img.save(tmp, "JPG", 82):
            os.replace(tmp, cache_path)
            return True
        with contextlib.suppress(OSError):
            os.remove(tmp)
        return False
    finally:
        src.close()


def _pregen_process_init() -> None:
    if QtCore.QCoreApplication.instance() is None:
        _WORKER_STATE["app"] = QtCore.QCoreApplication([])


def _pregen_process_worker(task: tuple[str, str, bool]) -> str:
    abs_path, cache_path, force = task
    if not force and os.path.isfile(cache_path):
        return "skipped"
    return "ok" if generate_cover_thumbnail(abs_path, cache_path, force=force) else "failed"


def run_cli_pregen(paths: AppPaths, workers: int, force: bool) -> None:
    if not os.path.isfile(paths.local_db):
        print(
            f"[ERROR] {paths.local_db} not found. Launch pandashelf.py once to index the library first."
        )
        sys.exit(1)

    conn = init_local_db(paths.local_db)
    rows = conn.execute("SELECT rel_path FROM items ORDER BY id;").fetchall()
    conn.close()

    tasks: list[tuple[str, str, bool]] = []
    already = 0
    for (rel,) in rows:
        cpath = get_thumb_cache_path(paths.thumb_cache_dir, rel)
        if not force and os.path.isfile(cpath):
            already += 1
            continue
        abs_p = os.path.normpath(os.path.join(paths.base_dir, rel))
        tasks.append((abs_p, cpath, force))

    total = len(rows)
    print(f"Library items: {total:,} | Already cached: {already:,} | To generate: {len(tasks):,}")
    if not tasks:
        print("All thumbnails are already cached.")
        return

    t0 = time.monotonic()
    ok = failed = done = 0
    ctx = multiprocessing.get_context("spawn")
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=workers, mp_context=ctx, initializer=_pregen_process_init
    ) as ex:
        for res in ex.map(_pregen_process_worker, tasks, chunksize=8):
            done += 1
            if res == "ok":
                ok += 1
            elif res != "skipped":
                failed += 1
            if done % 25 == 0 or done == len(tasks):
                dt = max(0.01, time.monotonic() - t0)
                rate = done / dt
                eta = (len(tasks) - done) / max(0.01, rate)
                print(
                    f"  Progress: {done:,}/{len(tasks):,} | ok={ok:,} | fail={failed:,} | "
                    f"{rate:.1f}/s | ETA {int(eta)}s   ",
                    end="\r",
                )
    print(
        f"\nDone in {time.monotonic() - t0:.1f}s! "
        f"Generated {ok:,}, failed {failed:,}, already cached {already:,}."
    )


class _ThumbSignals(QtCore.QObject):
    # item_id, rel_path, decoded QImage (null on failure)
    ready = Signal(int, str, object)


class _ThumbLoopWorker(QtCore.QRunnable):
    def __init__(self, mgr: "ThumbnailManager"):
        super().__init__()
        self.setAutoDelete(True)
        self.mgr = mgr

    def run(self) -> None:
        self.mgr._worker_loop()


class ThumbnailManager(QtCore.QObject):
    """Non-blocking RAM + disk thumbnail cache backed by a bounded LIFO worker stack."""

    thumb_ready = Signal(int, str)  # item_id, rel_path

    def __init__(self, thumb_cache_dir: str, max_ram_items: int = 1200, max_pending: int = 64):
        super().__init__()
        self.thumb_cache_dir = thumb_cache_dir
        self.max_ram = max_ram_items
        self._max_pending = max_pending

        self._pix_cache: OrderedDict[str, QtGui.QPixmap] = OrderedDict()
        self._failed: set[str] = set()

        self._lock = threading.Lock()
        self._pending: OrderedDict[str, tuple[int, str]] = OrderedDict()
        self._in_flight: set[str] = set()
        self._active_workers = 0
        self._max_workers = min(4, max(2, os.cpu_count() or 4))
        self._closed = False

        self._pool = QtCore.QThreadPool(self)
        self._pool.setMaxThreadCount(self._max_workers)
        self._signals = _ThumbSignals()
        self._signals.ready.connect(self._on_ready)

    def clear_failed(self) -> None:
        self._failed.clear()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._pending.clear()
        self._pool.clear()
        self._pool.waitForDone(2000)

    def get_pixmap(self, item_id: int, rel_path: str, abs_path: str) -> QtGui.QPixmap | None:
        """Pure RAM lookup on GUI thread; disk reads and archive extractions run asynchronously."""
        if rel_path in self._pix_cache:
            self._pix_cache.move_to_end(rel_path)
            return self._pix_cache[rel_path]
        if rel_path in self._failed:
            return None

        spawn = False
        with self._lock:
            if self._closed or rel_path in self._in_flight:
                return None
            if rel_path in self._pending:
                self._pending.move_to_end(rel_path)
            else:
                self._pending[rel_path] = (item_id, abs_path)
                while len(self._pending) > self._max_pending:
                    self._pending.popitem(last=False)
            if self._active_workers < self._max_workers:
                self._active_workers += 1
                spawn = True

        if spawn:
            self._pool.start(_ThumbLoopWorker(self))
        return None

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed or not self._pending:
                    self._active_workers -= 1
                    return
                rel_path, (item_id, abs_path) = self._pending.popitem(last=True)
                self._in_flight.add(rel_path)

            img = self._load_or_generate_qimage(abs_path, rel_path)

            with self._lock:
                self._in_flight.discard(rel_path)
                closed = self._closed
            if not closed:
                self._signals.ready.emit(item_id, rel_path, img)

    def _load_or_generate_qimage(self, abs_path: str, rel_path: str) -> QtGui.QImage:
        cpath = get_thumb_cache_path(self.thumb_cache_dir, rel_path)
        if os.path.isfile(cpath):
            img = QtGui.QImage(cpath)
            if not img.isNull():
                return img
        if generate_cover_thumbnail(abs_path, cpath):
            img = QtGui.QImage(cpath)
            if not img.isNull():
                return img
        return QtGui.QImage()

    def _put_ram(self, rel_path: str, pix: QtGui.QPixmap) -> None:
        self._pix_cache[rel_path] = pix
        self._pix_cache.move_to_end(rel_path)
        while len(self._pix_cache) > self.max_ram:
            self._pix_cache.popitem(last=False)

    def _on_ready(self, item_id: int, rel_path: str, img: QtGui.QImage) -> None:
        if self._closed:
            return
        if not img.isNull():
            pix = QtGui.QPixmap.fromImage(img)
            if not pix.isNull():
                self._put_ram(rel_path, pix)
                self.thumb_ready.emit(item_id, rel_path)
                return
        self._failed.add(rel_path)


class ThumbPregenThread(QtCore.QThread):
    progress = Signal(str)
    thumb_created = Signal(int, str)  # item_id, rel_path
    finished_msg = Signal(str)

    def __init__(self, base_dir: str, thumb_cache_dir: str, items_list: list[tuple[int, str]]):
        super().__init__()
        self.base_dir = base_dir
        self.thumb_cache_dir = thumb_cache_dir
        self.items_list = items_list
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        pending: list[tuple[int, str, str, str]] = []
        skipped = 0
        for item_id, rel in self.items_list:
            cpath = get_thumb_cache_path(self.thumb_cache_dir, rel)
            if os.path.isfile(cpath):
                skipped += 1
            else:
                abs_p = os.path.normpath(os.path.join(self.base_dir, rel))
                pending.append((item_id, rel, abs_p, cpath))

        if not pending:
            self.finished_msg.emit(f"All {skipped:,} thumbnails are already cached.")
            return

        workers = min(4, max(2, os.cpu_count() or 4))
        ok = failed = done = 0
        total = len(pending)
        t0 = time.monotonic()

        def work(entry: tuple[int, str, str, str]) -> tuple[int, str, bool | None]:
            if self._cancel.is_set():
                return entry[0], entry[1], None
            res = generate_cover_thumbnail(entry[2], entry[3])
            return entry[0], entry[1], res

        ex = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [ex.submit(work, e) for e in pending]
            for fut in concurrent.futures.as_completed(futures):
                if self._cancel.is_set():
                    break
                item_id, rel, res = fut.result()
                if res is None:
                    continue
                done += 1
                if res:
                    ok += 1
                    self.thumb_created.emit(item_id, rel)
                else:
                    failed += 1
                if done % 10 == 0 or done == total:
                    rate = done / max(0.01, time.monotonic() - t0)
                    eta = int((total - done) / max(0.01, rate))
                    self.progress.emit(
                        f"Pre-generating thumbnails: {done:,}/{total:,} "
                        f"(ok={ok:,}, fail={failed:,}, {rate:.1f}/s, ETA {eta}s)"
                    )
        finally:
            ex.shutdown(wait=True, cancel_futures=self._cancel.is_set())

        state = "Stopped" if self._cancel.is_set() else "Complete"
        self.finished_msg.emit(
            f"Thumbnail pre-gen {state}: {ok:,} generated, {failed:,} failed, {skipped:,} already cached."
        )
