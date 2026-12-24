"""Qt GUI thumbnail manager (bounded LIFO async queue) backed by headless thumb_core."""

import concurrent.futures
import contextlib
import os
import threading
import time
from collections import OrderedDict

from modules.config import AppPaths, LibraryConfig, resolve_library_path
from modules.qt_compat import QtCore, QtGui, Signal
from modules.remote_client import RemoteClient
from modules.thumb_core import generate_cover_thumbnail, get_thumb_cache_path, run_cli_pregen

__all__ = [
    "ThumbPregenThread",
    "ThumbnailManager",
    "generate_cover_thumbnail",
    "get_thumb_cache_path",
    "run_cli_pregen",
]


class _ThumbSignals(QtCore.QObject):
    # gen, item_id, rel_path, decoded QImage (null on failure)
    ready = Signal(int, int, str, object)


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

    def __init__(self, thumb_cache_dir: str, max_ram_items: int = 1200, max_pending: int = 96):
        super().__init__()
        self.thumb_cache_dir = thumb_cache_dir
        self.max_ram = max_ram_items
        self._max_pending = max_pending

        self._pix_cache: OrderedDict[str, QtGui.QPixmap] = OrderedDict()
        self._failed: set[str] = set()
        self._remote_client: RemoteClient | None = None

        self._lock = threading.Lock()
        self._gen = 0
        self._pending: OrderedDict[str, tuple[int, str]] = OrderedDict()
        self._in_flight: set[str] = set()
        self._active_workers = 0
        self._max_workers = min(8, max(4, os.cpu_count() or 4))
        self._closed = False

        self._pool = QtCore.QThreadPool(self)
        self._pool.setMaxThreadCount(self._max_workers)
        self._signals = _ThumbSignals()
        self._signals.ready.connect(self._on_ready)

    def set_remote_client(self, client: RemoteClient | None) -> None:
        with self._lock:
            self._gen += 1
            self._remote_client = client
            self._pending.clear()
        self._pix_cache.clear()
        self._failed.clear()

    def clear_failed(self) -> None:
        self._failed.clear()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._gen += 1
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
                gen = self._gen
                remote = self._remote_client
                rel_path, (item_id, abs_path) = self._pending.popitem(last=True)
                self._in_flight.add(rel_path)

            img = self._load_or_generate_qimage(item_id, abs_path, rel_path, remote)

            with self._lock:
                self._in_flight.discard(rel_path)
                stale = self._closed or gen != self._gen
            if not stale:
                with contextlib.suppress(RuntimeError):
                    self._signals.ready.emit(gen, item_id, rel_path, img)

    def _load_or_generate_qimage(
        self,
        item_id: int,
        abs_path: str,
        rel_path: str,
        remote: RemoteClient | None,
    ) -> QtGui.QImage:
        if remote is not None:
            cpath = remote.ensure_remote_thumb(item_id, self.thumb_cache_dir)
            if cpath and os.path.isfile(cpath):
                img = QtGui.QImage(cpath)
                if not img.isNull():
                    return img
            return QtGui.QImage()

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

    def _on_ready(self, gen: int, item_id: int, rel_path: str, img: QtGui.QImage) -> None:
        if self._closed or gen != self._gen:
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

    def __init__(
        self,
        paths: AppPaths,
        items_list: list[tuple[int, str]],
        libraries: tuple[LibraryConfig, ...] = (),
    ):
        super().__init__()
        self.paths = paths
        self.libraries = libraries
        self.thumb_cache_dir = paths.thumb_cache_dir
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
                abs_p = resolve_library_path(self.paths, rel, self.libraries)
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
                try:
                    item_id, rel, res = fut.result()
                except Exception:
                    done += 1
                    failed += 1
                    continue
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
