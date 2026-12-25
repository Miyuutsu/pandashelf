"""Qt QThread wrapper around the headless multi-library indexer."""

import threading
from typing import Any

from core.config import AppPaths
from core.qt_compat import QtCore, Signal
from metadata.library_indexer import index_libraries


class IndexerThread(QtCore.QThread):
    progress = Signal(str)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        paths: AppPaths,
        config: dict[str, Any],
        force_full: bool = False,
        library_slugs: set[str] | None = None,
    ):
        super().__init__()
        self.paths = paths
        self.config = config
        self.force_full = force_full
        self.library_slugs = library_slugs
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            res = index_libraries(
                self.paths,
                self.config,
                force_full=self.force_full,
                library_slugs=self.library_slugs,
                progress_cb=self.progress.emit,
                cancel_event=self._cancel,
            )
            if not res.cancelled:
                self.finished_ok.emit(res.summary_line())
        except Exception as exc:
            self.failed.emit(str(exc))
