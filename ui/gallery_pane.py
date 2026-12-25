"""Self-contained bottom Gallery Pane widget with lazy, RAM-only page thumbnails."""

import contextlib
import threading
from collections import OrderedDict

from core.archives import GallerySource
from core.qt_compat import QtCore, QtGui, QtWidgets, Signal
from core.utils import clean_archive_basename


class _PageThumbSignals(QtCore.QObject):
    # page_index, decoded QImage (null on failure)
    ready = Signal(int, object)


class _PageThumbWorker(QtCore.QRunnable):
    def __init__(self, pane: "GalleryPaneWidget"):
        super().__init__()
        self.setAutoDelete(True)
        self.pane = pane

    def run(self) -> None:
        self.pane._worker_loop()


class _PageThumbModel(QtCore.QAbstractListModel):
    def __init__(self, source: GallerySource, parent=None):
        super().__init__(parent)
        self._source = source
        self._count = source.page_count()

    def rowCount(self, parent=QtCore.QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return self._count

    def data(self, index: QtCore.QModelIndex, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        idx = index.row()
        if not (0 <= idx < self._count):
            return None
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return str(idx + 1)
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            if 0 <= idx < len(self._source.entries):
                name = clean_archive_basename(self._source.entries[idx]["display"])
                return f"Page {idx + 1} — {name}"
            return f"Page {idx + 1}"
        return None

    def notify_page_updated(self, idx: int) -> None:
        if 0 <= idx < self._count:
            mi = self.index(idx, 0)
            self.dataChanged.emit(mi, mi)


class _PageThumbDelegate(QtWidgets.QStyledItemDelegate):
    """Paints HiDPI aspect-ratio page cards matching the library Thumbnail View."""

    def __init__(self, pane: "GalleryPaneWidget", card_width: int = 140, parent=None):
        super().__init__(parent)
        self._pane = pane
        self.card_width = card_width
        self._scaled_cache: OrderedDict[tuple[int, int, float], QtGui.QPixmap] = OrderedDict()

    def set_card_width(self, width: int) -> None:
        clamped = max(96, min(260, width))
        if clamped != self.card_width:
            self.card_width = clamped
            self._scaled_cache.clear()

    def clear_scaled_cache(self) -> None:
        self._scaled_cache.clear()

    def sizeHint(self, option, index) -> QtCore.QSize:
        img_h = int(self.card_width * 1.33)
        return QtCore.QSize(self.card_width + 14, img_h + 32)

    def paint(self, painter: QtGui.QPainter, option, index: QtCore.QModelIndex) -> None:
        idx = index.row()
        painter.save()

        rect = option.rect.adjusted(4, 4, -4, -4)
        is_active = idx in self._pane.active_pages
        is_current = idx == self._pane.current_page
        is_hov = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)

        if is_active:
            bg = QtGui.QColor(65, 115, 195, 85)
            border = QtGui.QColor(110, 175, 255, 230 if is_current else 160)
        elif is_hov:
            bg = QtGui.QColor(255, 255, 255, 24)
            border = QtGui.QColor(160, 165, 180, 110)
        else:
            bg = QtGui.QColor(128, 128, 138, 18)
            border = QtGui.QColor(128, 128, 138, 55)

        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(bg)
        pen = QtGui.QPen(border, 2 if is_current else 1)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, 6, 6)

        img_h = int(self.card_width * 1.33)
        img_rect = QtCore.QRect(rect.left() + 4, rect.top() + 4, rect.width() - 8, img_h)

        dev = painter.device()
        dpr = max(1.0, float(dev.devicePixelRatioF())) if dev is not None else 1.0
        cache_key = (idx, self.card_width, round(dpr, 2))
        scaled = self._scaled_cache.get(cache_key)
        if scaled is not None:
            self._scaled_cache.move_to_end(cache_key)
        else:
            pix = self._pane.get_thumbnail(idx)
            if pix is not None and not pix.isNull():
                phys_size = QtCore.QSize(
                    max(1, int(round(img_rect.width() * dpr))),
                    max(1, int(round(img_rect.height() * dpr))),
                )
                scaled = pix.scaled(
                    phys_size,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
                scaled.setDevicePixelRatio(dpr)
                self._scaled_cache[cache_key] = scaled
                while len(self._scaled_cache) > 300:
                    self._scaled_cache.popitem(last=False)

        if scaled is not None and not scaled.isNull():
            log_w = int(round(scaled.width() / dpr))
            log_h = int(round(scaled.height() / dpr))
            px = img_rect.left() + (img_rect.width() - log_w) // 2
            py = img_rect.top() + (img_rect.height() - log_h) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            painter.setPen(QtGui.QColor(130, 130, 140))
            placeholder = "—" if self._pane.is_failed(idx) else "..."
            painter.drawText(img_rect, QtCore.Qt.AlignmentFlag.AlignCenter, placeholder)

        text_rect = QtCore.QRect(
            rect.left() + 4,
            img_rect.bottom() + 2,
            rect.width() - 8,
            rect.bottom() - img_rect.bottom() - 3,
        )
        font = QtGui.QFont(option.font)
        font.setPointSize(9)
        font.setBold(is_active)
        painter.setFont(font)
        painter.setPen(
            QtGui.QColor(235, 242, 255) if is_active else QtGui.QColor(185, 185, 195)
        )
        painter.drawText(text_rect, QtCore.Qt.AlignmentFlag.AlignCenter, str(idx + 1))

        painter.restore()


class GalleryPaneWidget(QtWidgets.QListView):
    """Multi-row archive page thumbnail grid with on-demand bounded RAM decoding."""

    page_selected = Signal(int)

    def __init__(
        self,
        source: GallerySource,
        pool: QtCore.QThreadPool,
        *,
        card_width: int = 140,
        max_ram_items: int = 250,
        max_pending: int = 64,
        parent=None,
    ):
        super().__init__(parent)
        self._source = source
        self._pool = pool
        self._max_ram = max_ram_items
        self._max_pending = max_pending
        self._decode_max_size = (320, 420)

        self._pix_cache: OrderedDict[int, QtGui.QPixmap] = OrderedDict()
        self._failed: set[int] = set()
        self._lock = threading.Lock()
        self._pending: OrderedDict[int, None] = OrderedDict()
        self._in_flight: set[int] = set()
        self._active_workers = 0
        self._max_workers = 2
        self._paused = False
        self._closed = False

        self.current_page: int = 0
        self.active_pages: set[int] = {0} if source.page_count() > 0 else set()

        self._signals = _PageThumbSignals(self)
        self._signals.ready.connect(self._on_thumb_ready)

        self._pending_repaints: set[int] = set()
        self._repaint_timer = QtCore.QTimer(self)
        self._repaint_timer.setSingleShot(True)
        self._repaint_timer.setInterval(25)
        self._repaint_timer.timeout.connect(self._flush_repaints)

        self._model = _PageThumbModel(source, self)
        self.setModel(self._model)

        self._delegate = _PageThumbDelegate(self, card_width=card_width, parent=self)
        self.setItemDelegate(self._delegate)

        self.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        self.setWrapping(True)
        self.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        self.setMovement(QtWidgets.QListView.Movement.Static)
        self.setUniformItemSizes(True)
        self.setSpacing(6)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setMinimumHeight(140)
        self.setStyleSheet(
            "QListView { background-color: #18181e; border-top: 1px solid palette(mid); }"
        )

        self.clicked.connect(self._on_index_clicked)

    def _on_index_clicked(self, index: QtCore.QModelIndex) -> None:
        if index.isValid():
            self.page_selected.emit(index.row())

    def is_failed(self, idx: int) -> bool:
        return idx in self._failed

    def set_card_width(self, width: int) -> None:
        self._delegate.set_card_width(width)
        self.doItemsLayout()
        self.viewport().update()

    def set_active_pages(self, indices: list[int], current: int) -> None:
        total = self._model.rowCount()
        if total == 0:
            return
        current = max(0, min(current, total - 1))
        new_active = {i for i in indices if 0 <= i < total} or {current}
        page_changed = current != self.current_page
        dirty = (self.active_pages ^ new_active) | ({self.current_page, current} if page_changed else set())

        self.current_page = current
        self.active_pages = new_active

        for idx in dirty:
            self._model.notify_page_updated(idx)

        if page_changed and self.isVisible():
            mi = self._model.index(current, 0)
            self.scrollTo(mi, QtWidgets.QAbstractItemView.ScrollHint.EnsureVisible)

    def get_thumbnail(self, idx: int) -> QtGui.QPixmap | None:
        """Non-blocking RAM lookup; queues visible pages for background decode on miss."""
        if idx in self._pix_cache:
            self._pix_cache.move_to_end(idx)
            return self._pix_cache[idx]
        if idx in self._failed or self._closed or not self.isVisible():
            return None

        spawn = False
        with self._lock:
            if self._closed or self._paused or idx in self._in_flight:
                return None
            if idx in self._pending:
                self._pending.move_to_end(idx)
            else:
                self._pending[idx] = None
                while len(self._pending) > self._max_pending:
                    self._pending.popitem(last=False)
            if self._active_workers < self._max_workers:
                self._active_workers += 1
                spawn = True

        if spawn:
            self._pool.start(_PageThumbWorker(self), -2)
        return None

    def _worker_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed or self._paused or not self._pending:
                    self._active_workers -= 1
                    return
                idx, _ = self._pending.popitem(last=True)
                self._in_flight.add(idx)

            try:
                page = self._source.load_page(idx, max_size=self._decode_max_size)
                img: QtGui.QImage = page["image"]
            except Exception:
                img = QtGui.QImage()

            with self._lock:
                self._in_flight.discard(idx)
                closed = self._closed
            if not closed:
                with contextlib.suppress(RuntimeError):
                    self._signals.ready.emit(idx, img)

    def _on_thumb_ready(self, idx: int, img: QtGui.QImage) -> None:
        if self._closed:
            return
        if not img.isNull():
            pix = QtGui.QPixmap.fromImage(img)
            if not pix.isNull():
                self._pix_cache[idx] = pix
                self._pix_cache.move_to_end(idx)
                while len(self._pix_cache) > self._max_ram:
                    self._pix_cache.popitem(last=False)
            else:
                self._failed.add(idx)
        else:
            self._failed.add(idx)

        self._pending_repaints.add(idx)
        if not self._repaint_timer.isActive():
            self._repaint_timer.start()

    def _flush_repaints(self) -> None:
        if self._closed or not self._pending_repaints:
            return
        batch = list(self._pending_repaints)
        self._pending_repaints.clear()
        for idx in batch:
            self._model.notify_page_updated(idx)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        with self._lock:
            self._paused = False
        if 0 <= self.current_page < self._model.rowCount():
            mi = self._model.index(self.current_page, 0)
            self.scrollTo(mi, QtWidgets.QAbstractItemView.ScrollHint.EnsureVisible)
        self.viewport().update()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        with self._lock:
            self._paused = True
            self._pending.clear()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            dy = event.angleDelta().y()
            if dy != 0:
                delta = 16 if dy > 0 else -16
                self.set_card_width(self._delegate.card_width + delta)
                event.accept()
                return
        super().wheelEvent(event)

    def keyPressEvent(self, event) -> None:
        event.ignore()

    def cleanup(self) -> None:
        with self._lock:
            self._closed = True
            self._paused = True
            self._pending.clear()
        self._repaint_timer.stop()
        self._pending_repaints.clear()
        self._pix_cache.clear()
        self._delegate.clear_scaled_cache()
