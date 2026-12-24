"""In-app image/archive viewer (Single, Double+RTL, Vertical Scroll, async decode/scale, Zoom/Pan)."""

import contextlib
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from modules.archives import GallerySource
from modules.config import DEFAULT_CONFIG, key_event_matches
from modules.qt_compat import QtCore, QtGui, QtWidgets, Signal
from modules.utils import clean_archive_basename, open_with_system, reveal_in_folder


def _calc_target_scale(
    iw: int, ih: int, vw: int, vh: int, fit_mode: str, zoom_factor: float
) -> float:
    if iw <= 0 or ih <= 0:
        return 1.0
    if fit_mode == "fit_window":
        scale = min(vw / iw, vh / ih)
    elif fit_mode == "fit_width":
        scale = vw / iw
    elif fit_mode == "fit_height":
        scale = vh / ih
    elif fit_mode == "original":
        scale = 1.0
    else:
        scale = zoom_factor
    return max(0.05, min(10.0, scale))


class _PageRenderSignals(QtCore.QObject):
    # gen, indices, scaled_qimage, effective_scale, primary_kind, primary_display
    ready = Signal(int, object, object, float, str, str)


class _PageRenderTask(QtCore.QRunnable):
    def __init__(
        self,
        gen: int,
        is_stale: Callable[[int], bool],
        start_idx: int,
        layout_mode: str,
        rtl: bool,
        solo_cover: bool,
        fit_mode: str,
        zoom_factor: float,
        vw: int,
        vh: int,
        compute_spread: Callable[[int, str, bool], list[int]],
        compose_pages: Callable[[list[int], bool], tuple[QtGui.QImage, dict[str, Any]]],
        signals: _PageRenderSignals,
    ):
        super().__init__()
        self.setAutoDelete(True)
        self.gen = gen
        self.is_stale = is_stale
        self.start_idx = start_idx
        self.layout_mode = layout_mode
        self.rtl = rtl
        self.solo_cover = solo_cover
        self.fit_mode = fit_mode
        self.zoom_factor = zoom_factor
        self.vw = vw
        self.vh = vh
        self.compute_spread = compute_spread
        self.compose_pages = compose_pages
        self.signals = signals

    def run(self) -> None:
        if self.is_stale(self.gen):
            return
        indices = self.compute_spread(self.start_idx, self.layout_mode, self.solo_cover)
        if not indices or self.is_stale(self.gen):
            return
        img, primary = self.compose_pages(indices, self.rtl)
        if self.is_stale(self.gen):
            return

        if img.isNull():
            with contextlib.suppress(RuntimeError):
                self.signals.ready.emit(
                    self.gen, indices, QtGui.QImage(), 1.0, primary["kind"], primary["display"]
                )
            return

        scale = _calc_target_scale(
            img.width(), img.height(), self.vw, self.vh, self.fit_mode, self.zoom_factor
        )
        tw = max(1, int(round(img.width() * scale)))
        th = max(1, int(round(img.height() * scale)))

        if tw == img.width() and th == img.height():
            scaled = img
        else:
            scaled = img.scaled(
                tw,
                th,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )

        if self.is_stale(self.gen):
            return
        with contextlib.suppress(RuntimeError):
            self.signals.ready.emit(
                self.gen, indices, scaled, scale, primary["kind"], primary["display"]
            )


class _PrefetchTask(QtCore.QRunnable):
    def __init__(
        self,
        gen: int,
        is_stale: Callable[[int], bool],
        index: int,
        loader: Callable[[int], dict[str, Any]],
    ):
        super().__init__()
        self.setAutoDelete(True)
        self.gen = gen
        self.is_stale = is_stale
        self.index = index
        self.loader = loader

    def run(self) -> None:
        if self.is_stale(self.gen):
            return
        self.loader(self.index)


class _VertPageSignals(QtCore.QObject):
    # gen, idx, scaled_qimage, orig_w, orig_h, kind, display
    ready = Signal(int, int, object, int, int, str, str)


class _VertPageTask(QtCore.QRunnable):
    def __init__(
        self,
        gen: int,
        is_stale: Callable[[int], bool],
        idx: int,
        fit_mode: str,
        zoom_factor: float,
        vw: int,
        vh: int,
        loader: Callable[[int], dict[str, Any]],
        signals: _VertPageSignals,
    ):
        super().__init__()
        self.setAutoDelete(True)
        self.gen = gen
        self.is_stale = is_stale
        self.idx = idx
        self.fit_mode = fit_mode
        self.zoom_factor = zoom_factor
        self.vw = vw
        self.vh = vh
        self.loader = loader
        self.signals = signals

    def run(self) -> None:
        if self.is_stale(self.gen):
            return
        page = self.loader(self.idx)
        if self.is_stale(self.gen):
            return
        img: QtGui.QImage = page["image"]
        if img.isNull():
            with contextlib.suppress(RuntimeError):
                self.signals.ready.emit(
                    self.gen, self.idx, QtGui.QImage(), 0, 0, page["kind"], page["display"]
                )
            return

        iw, ih = img.width(), img.height()
        scale = _calc_target_scale(iw, ih, self.vw, self.vh, self.fit_mode, self.zoom_factor)
        tw = max(60, int(round(iw * scale)))
        th = max(60, int(round(ih * scale)))
        if tw == iw and th == ih:
            scaled = img
        else:
            scaled = img.scaled(
                tw,
                th,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
        if self.is_stale(self.gen):
            return
        with contextlib.suppress(RuntimeError):
            self.signals.ready.emit(
                self.gen, self.idx, scaled, iw, ih, page["kind"], page["display"]
            )


class PageScrollArea(QtWidgets.QScrollArea):
    """Single & Double-page canvas with drag-to-pan, Ctrl+Wheel zoom, double-click fullscreen, and smart wheel turn."""

    wheel_turn = Signal(int)
    wheel_zoom = Signal(float)
    double_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.setWidgetResizable(False)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setStyleSheet("QScrollArea { background-color: #141418; }")
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)

        self.label = QtWidgets.QLabel()
        self.label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.label.setStyleSheet("background-color: transparent; color: #cccccc;")
        self.label.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setWidget(self.label)

        self._dragging = False
        self._drag_pos = QtCore.QPoint()
        self._last_edge_turn = 0.0
        self._can_pan = False

    def set_pixmap_scaled(self, pix: QtGui.QPixmap) -> None:
        self.label.setPixmap(pix)
        self.label.resize(pix.size())
        self._update_cursor()

    def set_message(self, text: str) -> None:
        self.label.setPixmap(QtGui.QPixmap())
        self.label.setText(text)
        self.label.adjustSize()
        self.label.resize(max(420, self.label.width() + 40), max(160, self.label.height() + 40))
        self._can_pan = False
        self.viewport().setCursor(QtCore.Qt.CursorShape.ArrowCursor)

    def _update_cursor(self) -> None:
        hb = self.horizontalScrollBar()
        vb = self.verticalScrollBar()
        self._can_pan = (hb.maximum() > hb.minimum()) or (vb.maximum() > vb.minimum())
        if not self._dragging:
            self.viewport().setCursor(
                QtCore.Qt.CursorShape.OpenHandCursor
                if self._can_pan
                else QtCore.Qt.CursorShape.ArrowCursor
            )

    def keyPressEvent(self, event) -> None:
        event.ignore()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._dragging = False
            self._update_cursor()
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self._can_pan:
            self._dragging = True
            self._drag_pos = event.position().toPoint()
            self.viewport().setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            pos = event.position().toPoint()
            delta = pos - self._drag_pos
            self._drag_pos = pos
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self._update_cursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:
        dy = event.angleDelta().y()
        if dy == 0:
            super().wheelEvent(event)
            return

        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            self.wheel_zoom.emit(1.15 if dy > 0 else (1.0 / 1.15))
            event.accept()
            return

        vb = self.verticalScrollBar()
        if vb.maximum() > vb.minimum():
            if dy < 0:
                if vb.value() < vb.maximum():
                    vb.setValue(min(vb.maximum(), vb.value() + max(60, abs(dy))))
                    event.accept()
                    return
                now = time.monotonic()
                if now - self._last_edge_turn > 0.22:
                    self._last_edge_turn = now
                    self.wheel_turn.emit(1)
                event.accept()
                return
            if vb.value() > vb.minimum():
                vb.setValue(max(vb.minimum(), vb.value() - max(60, abs(dy))))
                event.accept()
                return
            now = time.monotonic()
            if now - self._last_edge_turn > 0.22:
                self._last_edge_turn = now
                self.wheel_turn.emit(-1)
            event.accept()
            return

        self.wheel_turn.emit(1 if dy < 0 else -1)
        event.accept()


class VerticalScrollCanvas(QtWidgets.QScrollArea):
    """Async lazy-loaded vertical canvas with drag-to-pan, Ctrl+Wheel zoom, and double-click fullscreen."""

    current_page_changed = Signal(int)
    scale_changed = Signal(float)
    wheel_zoom = Signal(float)
    open_external_page = Signal(int)
    double_clicked = Signal()

    def __init__(self, pool: QtCore.QThreadPool, parent=None):
        super().__init__(parent)
        self._pool = pool
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setStyleSheet("QScrollArea { background-color: #141418; }")
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)

        self.container = QtWidgets.QWidget()
        self.container.setStyleSheet("background-color: #141418;")
        self.vbox = QtWidgets.QVBoxLayout(self.container)
        self.vbox.setContentsMargins(0, 12, 0, 12)
        self.vbox.setSpacing(10)
        self.vbox.setAlignment(
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop
        )
        self.setWidget(self.container)

        self._slots: list[tuple[QtWidgets.QFrame, QtWidgets.QLabel, QtWidgets.QPushButton]] = []
        self._natural_sizes: dict[int, tuple[int, int]] = {}
        self._page_scales: dict[int, float] = {}
        self._active_idx: int = 0
        self._loaded_idxs: set[int] = set()
        self._pending_idxs: set[int] = set()
        self._loader_cb: Callable[[int], dict[str, Any]] | None = None
        self._fit_mode = "fit_window"
        self._zoom = 1.0
        self._dragging = False
        self._drag_pos = QtCore.QPoint()
        self._suppress_sync = False
        self._gen = 0
        self._closed = False

        self._signals = _VertPageSignals()
        self._signals.ready.connect(self._on_page_ready)

        self._scroll_timer = QtCore.QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.setInterval(25)
        self._scroll_timer.timeout.connect(self._refresh_visible)

        self._resize_timer = QtCore.QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(60)
        self._resize_timer.timeout.connect(self._on_resize_debounced)

        self.verticalScrollBar().valueChanged.connect(self._on_scroll)

    def cancel_pending(self) -> None:
        self._closed = True
        self._gen += 1
        self._pending_idxs.clear()

    def setup_pages(self, count: int, loader_cb: Callable[[int], dict[str, Any]]) -> None:
        self._gen += 1
        self._loader_cb = loader_cb
        self._natural_sizes.clear()
        self._page_scales.clear()
        self._active_idx = 0
        self._loaded_idxs.clear()
        self._pending_idxs.clear()
        while self.vbox.count():
            it = self.vbox.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._slots.clear()

        vw = max(400, self.viewport().width() - 32)
        est_h = int(vw * 1.35)
        for i in range(count):
            frame = QtWidgets.QFrame()
            frame.setStyleSheet("background-color: #1c1c22;")
            fl = QtWidgets.QVBoxLayout(frame)
            fl.setContentsMargins(0, 0, 0, 0)
            fl.setSpacing(2)

            lbl = QtWidgets.QLabel(f"Page {i + 1}")
            lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("color: #777782; background: transparent;")
            lbl.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            fl.addWidget(lbl)

            btn_ext = QtWidgets.QPushButton("Open Externally")
            btn_ext.setVisible(False)
            btn_ext.setStyleSheet(
                "padding: 4px 12px; background: #2d5a9e; color: white; border-radius: 4px;"
            )
            btn_ext.clicked.connect(lambda _=False, idx=i: self.open_external_page.emit(idx))
            fl.addWidget(btn_ext, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

            frame.setFixedSize(vw, est_h)
            self.vbox.addWidget(frame)
            self._slots.append((frame, lbl, btn_ext))

    def set_zoom_state(self, fit_mode: str, zoom: float, *, refresh: bool = True) -> None:
        self._gen += 1
        self._fit_mode = fit_mode
        self._zoom = zoom
        self._page_scales.clear()
        self._loaded_idxs.clear()
        self._pending_idxs.clear()
        if refresh:
            self._refresh_visible()

    def scroll_to_page(self, idx: int) -> None:
        if not (0 <= idx < len(self._slots)):
            return
        self._gen += 1
        self._active_idx = idx
        self._pending_idxs.clear()
        self._suppress_sync = True
        frame = self._slots[idx][0]
        self.verticalScrollBar().setValue(max(0, frame.y() - 8))
        self._suppress_sync = False
        self._refresh_visible()

    def _on_scroll(self) -> None:
        if not self._scroll_timer.isActive():
            self._scroll_timer.start()

    def _on_resize_debounced(self) -> None:
        if not self._slots:
            return
        self._gen += 1
        self._page_scales.clear()
        self._loaded_idxs.clear()
        self._pending_idxs.clear()
        self._refresh_visible()

    def _is_stale(self, gen: int) -> bool:
        return self._closed or gen != self._gen

    def _refresh_visible(self) -> None:
        if self._closed or not self._slots or self._loader_cb is None:
            return
        top = self.verticalScrollBar().value()
        vh = max(300, self.viewport().height())
        vw = max(200, self.viewport().width() - 24)
        bot = top + vh
        mid = top + vh // 2

        best_idx = 0
        best_dist = 10**12
        to_dispatch: list[tuple[int, int]] = []

        for i, (frame, lbl, _btn_ext) in enumerate(self._slots):
            fy = frame.y()
            fh = frame.height()
            dist = abs((fy + fh // 2) - mid)
            if dist < best_dist:
                best_dist = dist
                best_idx = i

            in_load = (fy + fh >= top - vh) and (fy <= bot + 2 * vh)
            in_keep = (fy + fh >= top - 4 * vh) and (fy <= bot + 4 * vh)

            if in_load and i not in self._loaded_idxs and i not in self._pending_idxs:
                to_dispatch.append((dist, i))
            elif not in_keep and i in self._loaded_idxs:
                lbl.setPixmap(QtGui.QPixmap())
                lbl.setText(f"Page {i + 1}")
                self._loaded_idxs.discard(i)

        # Load pages closest to viewport center first
        to_dispatch.sort()
        gen = self._gen
        for _, idx in to_dispatch:
            self._pending_idxs.add(idx)
            task = _VertPageTask(
                gen=gen,
                is_stale=self._is_stale,
                idx=idx,
                fit_mode=self._fit_mode,
                zoom_factor=self._zoom,
                vw=vw,
                vh=max(200, vh - 24),
                loader=self._loader_cb,
                signals=self._signals,
            )
            self._pool.start(task)

        self._active_idx = best_idx
        if best_idx in self._page_scales:
            self.scale_changed.emit(self._page_scales[best_idx])
        if not self._suppress_sync:
            self.current_page_changed.emit(best_idx)

    def _on_page_ready(
        self,
        gen: int,
        idx: int,
        scaled: QtGui.QImage,
        orig_w: int,
        orig_h: int,
        kind: str,
        display: str,
    ) -> None:
        self._pending_idxs.discard(idx)
        if self._is_stale(gen) or not (0 <= idx < len(self._slots)):
            return

        frame, lbl, btn_ext = self._slots[idx]
        vb = self.verticalScrollBar()
        top = vb.value()
        vh = max(300, self.viewport().height())
        bot = top + vh
        fy = frame.y()
        old_h = frame.height()

        if fy + old_h < top - 4 * vh or fy > bot + 4 * vh:
            return

        if not scaled.isNull():
            self._natural_sizes[idx] = (orig_w, orig_h)
            if orig_w > 0:
                eff_scale = scaled.width() / orig_w
                self._page_scales[idx] = eff_scale
                if idx == self._active_idx:
                    self.scale_changed.emit(eff_scale)
            extra_h = 34 if kind in ("video", "animated") else 0
            new_w, new_h = scaled.width(), scaled.height() + extra_h
            if frame.width() != new_w or old_h != new_h:
                frame.setFixedSize(new_w, new_h)
                if fy < top:
                    self._suppress_sync = True
                    vb.setValue(max(0, top + (new_h - old_h)))
                    self._suppress_sync = False
            lbl.setPixmap(QtGui.QPixmap.fromImage(scaled))
            lbl.setText("")
        else:
            tw = max(360, min(680, self.viewport().width() - 40))
            if frame.width() != tw or old_h != 200:
                frame.setFixedSize(tw, 200)
            lbl.setPixmap(QtGui.QPixmap())
            tag = "Video" if kind == "video" else "Media"
            lbl.setText(f"{tag}: {clean_archive_basename(display)}\n(No preview frame available)")

        if kind in ("video", "animated"):
            tag = "Video" if kind == "video" else "Animated Preview"
            btn_ext.setText(f"{tag}: Open Externally ({clean_archive_basename(display)})")
            btn_ext.setVisible(True)
        else:
            btn_ext.setVisible(False)
        self._loaded_idxs.add(idx)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._resize_timer.start()

    def keyPressEvent(self, event) -> None:
        event.ignore()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._dragging = False
            self.viewport().setCursor(QtCore.Qt.CursorShape.ArrowCursor)
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_pos = event.position().toPoint()
            self.viewport().setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            pos = event.position().toPoint()
            delta = pos - self._drag_pos
            self._drag_pos = pos
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.viewport().setCursor(QtCore.Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            dy = event.angleDelta().y()
            if dy != 0:
                self.wheel_zoom.emit(1.15 if dy > 0 else (1.0 / 1.15))
                event.accept()
                return
        super().wheelEvent(event)


class ViewerWidget(QtWidgets.QWidget):
    """Self-contained gallery reader widget usable inside a Tab or a Separate Window."""

    flags_changed = Signal(str, int, int, str)
    fav_folder_menu_requested = Signal(str, object)
    last_page_changed = Signal(str, int)
    pop_out_requested = Signal(object)
    fullscreen_requested = Signal()
    close_requested = Signal()

    def __init__(
        self,
        item: dict[str, Any],
        abs_path: str,
        settings: dict[str, Any],
        is_tab: bool = True,
        source: Any | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.item = dict(item)
        self.abs_path = abs_path
        self.settings = settings
        self.is_tab = is_tab

        self.source = source if source is not None else GallerySource(abs_path)
        self._page_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._cache_lock = threading.Lock()

        self._pool = QtCore.QThreadPool(self)
        self._pool.setMaxThreadCount(min(6, max(2, os.cpu_count() or 4)))
        self._render_gen = 0
        self._closed = False

        self._render_signals = _PageRenderSignals()
        self._render_signals.ready.connect(self._on_render_ready)

        self._resize_timer = QtCore.QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(40)
        self._resize_timer.timeout.connect(self.render_current)

        vcfg = settings.get("viewer", DEFAULT_CONFIG["viewer"])
        self.layout_mode = vcfg.get("default_layout", "single")
        self.fit_mode = vcfg.get("default_fit", "fit_window")
        self.zoom_factor = 1.0
        self.effective_scale = 1.0
        item_rtl = self.item.get("rtl")
        self.rtl = bool(vcfg.get("default_rtl", False)) if item_rtl is None else bool(item_rtl)
        self.solo_cover = bool(vcfg.get("default_solo_cover", True))

        total = self.source.page_count()
        saved_p = (
            int(self.item.get("last_page") or 0) if vcfg.get("remember_last_page", True) else 0
        )
        self.current_index = max(0, min(saved_p, total - 1)) if total > 0 else 0
        self._shown_indices: list[int] = []
        self._last_rendered_index: int = -1
        self._syncing_controls = False
        self.btn_pop: QtWidgets.QPushButton | None = None

        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self._build_ui()
        self._apply_layout_mode(initial=True)

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QtWidgets.QFrame()
        bar.setStyleSheet(
            "QFrame { background-color: palette(window); border-bottom: 1px solid palette(mid); }"
        )
        bl = QtWidgets.QHBoxLayout(bar)
        bl.setContentsMargins(6, 4, 6, 4)
        bl.setSpacing(5)

        self.btn_prev = QtWidgets.QPushButton("◀")
        self.btn_prev.setFixedWidth(30)
        self.btn_prev.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_prev.clicked.connect(self.prev_page)
        bl.addWidget(self.btn_prev)

        self.page_spin = QtWidgets.QSpinBox()
        total = max(1, self.source.page_count())
        self.page_spin.setRange(1, total)
        self.page_spin.setValue(self.current_index + 1)
        self.page_spin.setSuffix(f" / {self.source.page_count()}")
        self.page_spin.setMinimumWidth(95)
        self.page_spin.editingFinished.connect(self._on_spin_jump)
        bl.addWidget(self.page_spin)

        self.btn_next = QtWidgets.QPushButton("▶")
        self.btn_next.setFixedWidth(30)
        self.btn_next.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_next.clicked.connect(self.next_page)
        bl.addWidget(self.btn_next)

        self.layout_combo = QtWidgets.QComboBox()
        self.layout_combo.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.layout_combo.addItems(["Single Page", "Double Page", "Vertical Scroll"])
        self.layout_combo.setCurrentIndex(
            {"single": 0, "double": 1, "vertical": 2}.get(self.layout_mode, 0)
        )
        self.layout_combo.currentIndexChanged.connect(self._on_layout_changed)
        bl.addWidget(self.layout_combo)

        self.chk_rtl = QtWidgets.QCheckBox("RTL")
        self.chk_rtl.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.chk_rtl.setChecked(self.rtl)
        self.chk_rtl.toggled.connect(self._on_rtl_toggled)
        bl.addWidget(self.chk_rtl)

        self.chk_cover = QtWidgets.QCheckBox("Solo Cover")
        self.chk_cover.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.chk_cover.setChecked(self.solo_cover)
        self.chk_cover.toggled.connect(self._on_cover_toggled)
        bl.addWidget(self.chk_cover)

        self.fit_combo = QtWidgets.QComboBox()
        self.fit_combo.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.fit_combo.addItems(["Fit Window", "Fit Width", "Fit Height", "100%", "Custom"])
        self.fit_combo.setCurrentIndex(
            {"fit_window": 0, "fit_width": 1, "fit_height": 2, "original": 3, "custom": 4}.get(
                self.fit_mode, 0
            )
        )
        self.fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        bl.addWidget(self.fit_combo)

        btn_zout = QtWidgets.QPushButton("−")
        btn_zout.setFixedWidth(26)
        btn_zout.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        btn_zout.clicked.connect(lambda: self.adjust_zoom(1.0 / 1.15))
        bl.addWidget(btn_zout)

        self.lbl_zoom = QtWidgets.QLabel("Fit")
        self.lbl_zoom.setMinimumWidth(46)
        self.lbl_zoom.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        bl.addWidget(self.lbl_zoom)

        btn_zin = QtWidgets.QPushButton("+")
        btn_zin.setFixedWidth(26)
        btn_zin.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        btn_zin.clicked.connect(lambda: self.adjust_zoom(1.15))
        bl.addWidget(btn_zin)

        bl.addStretch(1)

        self.btn_fav = QtWidgets.QPushButton("★")
        self.btn_fav.setCheckable(True)
        self.btn_fav.setFixedWidth(32)
        self.btn_fav.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_fav.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_fav.customContextMenuRequested.connect(self._on_fav_btn_context_menu)
        self.btn_fav.clicked.connect(self.toggle_favorite)
        self._refresh_fav_btn_ui()
        bl.addWidget(self.btn_fav)

        self.btn_hide = QtWidgets.QPushButton("⊘")
        self.btn_hide.setToolTip("Toggle Hide (H)")
        self.btn_hide.setCheckable(True)
        self.btn_hide.setFixedWidth(32)
        self.btn_hide.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_hide.setChecked(bool(self.item.get("hidden")))
        self.btn_hide.clicked.connect(self.toggle_hidden)
        bl.addWidget(self.btn_hide)

        if self.is_tab:
            self.btn_pop = QtWidgets.QPushButton("Pop Out")
            self.btn_pop.setToolTip("Move this viewer into a separate window")
            self.btn_pop.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
            self.btn_pop.clicked.connect(lambda: self.pop_out_requested.emit(self))
            bl.addWidget(self.btn_pop)

        btn_fs = QtWidgets.QPushButton("Fullscreen")
        btn_fs.setToolTip("Toggle Fullscreen (F11 or double-click page)")
        btn_fs.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        btn_fs.clicked.connect(self.fullscreen_requested.emit)
        bl.addWidget(btn_fs)

        self.top_bar = bar
        root.addWidget(bar)

        self.media_banner = QtWidgets.QFrame()
        self.media_banner.setStyleSheet(
            "QFrame { background-color: #243044; border-bottom: 1px solid #3c5478; }"
        )
        mbl = QtWidgets.QHBoxLayout(self.media_banner)
        mbl.setContentsMargins(10, 4, 10, 4)
        self.lbl_media_info = QtWidgets.QLabel("")
        self.lbl_media_info.setStyleSheet("color: #e6eefc; font-weight: bold;")
        mbl.addWidget(self.lbl_media_info, stretch=1)
        self.btn_media_ext = QtWidgets.QPushButton("Open Externally")
        self.btn_media_ext.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_media_ext.setStyleSheet(
            "padding: 3px 12px; background: #3668b3; color: white; border-radius: 4px;"
        )
        self.btn_media_ext.clicked.connect(self._open_current_media_externally)
        mbl.addWidget(self.btn_media_ext)
        self.media_banner.setVisible(False)
        root.addWidget(self.media_banner)

        self.stack = QtWidgets.QStackedWidget()
        self.page_canvas = PageScrollArea()
        self.page_canvas.wheel_turn.connect(self._on_wheel_turn)
        self.page_canvas.wheel_zoom.connect(self.adjust_zoom)
        self.page_canvas.double_clicked.connect(self.fullscreen_requested.emit)
        self.page_canvas.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.page_canvas.customContextMenuRequested.connect(self._show_context_menu)

        self.vert_canvas = VerticalScrollCanvas(self._pool)
        self.vert_canvas.wheel_zoom.connect(self.adjust_zoom)
        self.vert_canvas.double_clicked.connect(self.fullscreen_requested.emit)
        self.vert_canvas.current_page_changed.connect(self._on_vert_page_changed)
        self.vert_canvas.scale_changed.connect(self._on_vert_scale_changed)
        self.vert_canvas.open_external_page.connect(self._open_entry_externally)
        self.vert_canvas.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.vert_canvas.customContextMenuRequested.connect(self._show_context_menu)

        self.stack.addWidget(self.page_canvas)
        self.stack.addWidget(self.vert_canvas)
        root.addWidget(self.stack, stretch=1)

        bot = QtWidgets.QFrame()
        bot.setStyleSheet(
            "QFrame { background-color: palette(window); border-top: 1px solid palette(mid); }"
        )
        botl = QtWidgets.QHBoxLayout(bot)
        botl.setContentsMargins(8, 3, 8, 3)
        botl.setSpacing(8)

        self.scrubber = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.scrubber.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.scrubber.setRange(0, max(0, self.source.page_count() - 1))
        self.scrubber.setValue(self.current_index)
        self.scrubber.valueChanged.connect(self._on_scrubber_changed)
        botl.addWidget(self.scrubber, stretch=1)

        self.lbl_page_name = QtWidgets.QLabel("")
        self.lbl_page_name.setStyleSheet("color: gray; font-size: 11px;")
        self.lbl_page_name.setMaximumWidth(360)
        botl.addWidget(self.lbl_page_name)

        self.bot_bar = bot
        root.addWidget(bot)

    def set_fullscreen_state(self, is_fullscreen: bool) -> None:
        self.top_bar.setVisible(not is_fullscreen)

    def _is_render_stale(self, gen: int) -> bool:
        return self._closed or gen != self._render_gen

    def _get_page(self, idx: int) -> dict[str, Any]:
        with self._cache_lock:
            if idx in self._page_cache:
                self._page_cache.move_to_end(idx)
                return self._page_cache[idx]
        page = self.source.load_page(idx)
        with self._cache_lock:
            self._page_cache[idx] = page
            self._page_cache.move_to_end(idx)
            while len(self._page_cache) > 20:
                self._page_cache.popitem(last=False)
        return page

    def _get_cached_page(self, idx: int) -> dict[str, Any] | None:
        with self._cache_lock:
            return self._page_cache.get(idx)

    def _prefetch_around(self, gen: int, idx: int) -> None:
        total = self.source.page_count()
        targets = [i for i in (idx + 1, idx + 2, idx + 3, idx - 1) if 0 <= i < total]
        for t in targets:
            if self._get_cached_page(t) is not None or self.source.entries[t]["is_video"]:
                continue
            task = _PrefetchTask(gen, self._is_render_stale, t, self._get_page)
            self._pool.start(task, -1)

    def _apply_layout_mode(self, initial: bool = False) -> None:
        is_double = self.layout_mode == "double"
        self.chk_rtl.setVisible(is_double)
        self.chk_cover.setVisible(is_double)

        if self.source.error:
            self.stack.setCurrentWidget(self.page_canvas)
            self.page_canvas.set_message(self.source.error)
            return
        if self.source.page_count() == 0:
            self.stack.setCurrentWidget(self.page_canvas)
            self.page_canvas.set_message("No supported image or video files found in this gallery.")
            return

        if self.layout_mode == "vertical":
            self._render_gen += 1
            self.media_banner.setVisible(False)
            self.stack.setCurrentWidget(self.vert_canvas)
            if not self.vert_canvas._slots:
                self.vert_canvas.setup_pages(self.source.page_count(), self._get_page)
            self.vert_canvas.set_zoom_state(self.fit_mode, self.zoom_factor, refresh=False)
            QtCore.QTimer.singleShot(0, self._scroll_vert_to_current)
        else:
            self.stack.setCurrentWidget(self.page_canvas)
            if initial:
                QtCore.QTimer.singleShot(0, self.render_current)
            else:
                self.render_current()

    def _scroll_vert_to_current(self) -> None:
        if not self._closed and self.layout_mode == "vertical":
            self.vert_canvas.scroll_to_page(self.current_index)

    def _compute_spread_indices(
        self, idx: int, layout_mode: str | None = None, solo_cover: bool | None = None
    ) -> list[int]:
        mode = self.layout_mode if layout_mode is None else layout_mode
        cover = self.solo_cover if solo_cover is None else solo_cover
        total = self.source.page_count()
        if total == 0:
            return []
        idx = max(0, min(idx, total - 1))
        if mode != "double":
            return [idx]
        if cover and idx == 0:
            return [0]
        p1 = self._get_page(idx)
        if p1["kind"] != "image" or p1["image"].isNull():
            return [idx]
        if p1["image"].width() > p1["image"].height() * 1.15:
            return [idx]
        if idx + 1 >= total:
            return [idx]
        p2 = self._get_page(idx + 1)
        if p2["kind"] != "image" or p2["image"].isNull():
            return [idx]
        if p2["image"].width() > p2["image"].height() * 1.15:
            return [idx]
        return [idx, idx + 1]

    def _compose_pages(
        self, indices: list[int], rtl: bool | None = None
    ) -> tuple[QtGui.QImage, dict[str, Any]]:
        use_rtl = self.rtl if rtl is None else rtl
        pages = [self._get_page(i) for i in indices]
        if len(pages) == 1:
            return pages[0]["image"], pages[0]

        img_a, img_b = pages[0]["image"], pages[1]["image"]
        left_img, right_img = (img_b, img_a) if use_rtl else (img_a, img_b)

        target_h = max(left_img.height(), right_img.height())
        if left_img.height() != target_h:
            left_img = left_img.scaledToHeight(
                target_h, QtCore.Qt.TransformationMode.SmoothTransformation
            )
        if right_img.height() != target_h:
            right_img = right_img.scaledToHeight(
                target_h, QtCore.Qt.TransformationMode.SmoothTransformation
            )

        gap = 8
        canvas = QtGui.QImage(
            left_img.width() + right_img.width() + gap,
            target_h,
            QtGui.QImage.Format.Format_ARGB32,
        )
        canvas.fill(QtGui.QColor(20, 20, 24))
        painter = QtGui.QPainter(canvas)
        painter.drawImage(0, 0, left_img)
        painter.drawImage(left_img.width() + gap, 0, right_img)
        painter.end()
        return canvas, pages[0]

    def render_current(self) -> None:
        if self._closed or self.source.error or self.source.page_count() == 0:
            return

        if self.layout_mode == "vertical":
            self.vert_canvas.set_zoom_state(self.fit_mode, self.zoom_factor)
            self._update_zoom_label()
            return

        self._render_gen += 1
        gen = self._render_gen
        vw = max(120, self.page_canvas.viewport().width() - 4)
        vh = max(120, self.page_canvas.viewport().height() - 4)

        self._shown_indices = [self.current_index]
        self._sync_page_controls()

        if self.settings.get("viewer", {}).get("remember_last_page", True):
            self.last_page_changed.emit(self.item["rel_path"], self.current_index)

        # Instant low-cost preview if single page is already decoded in RAM cache
        if self.layout_mode == "single":
            cached = self._get_cached_page(self.current_index)
            if cached is not None and not cached["image"].isNull():
                img: QtGui.QImage = cached["image"]
                scale = _calc_target_scale(
                    img.width(), img.height(), vw, vh, self.fit_mode, self.zoom_factor
                )
                self.effective_scale = scale
                tw = max(1, int(round(img.width() * scale)))
                th = max(1, int(round(img.height() * scale)))
                self._apply_media_banner(cached["kind"], cached["display"])
                page_changed = self.current_index != self._last_rendered_index
                if tw == img.width() and th == img.height():
                    self._last_rendered_index = self.current_index
                    self.page_canvas.set_pixmap_scaled(QtGui.QPixmap.fromImage(img))
                    if page_changed:
                        self._reset_scroll_position()
                    self._update_zoom_label()
                    self._prefetch_around(gen, self.current_index)
                    return
                fast_img = img.scaled(
                    tw,
                    th,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.FastTransformation,
                )
                self.page_canvas.set_pixmap_scaled(QtGui.QPixmap.fromImage(fast_img))
                if page_changed:
                    self._reset_scroll_position()
                self._update_zoom_label()

        # Dispatch off-thread decode + smooth scale
        task = _PageRenderTask(
            gen=gen,
            is_stale=self._is_render_stale,
            start_idx=self.current_index,
            layout_mode=self.layout_mode,
            rtl=self.rtl,
            solo_cover=self.solo_cover,
            fit_mode=self.fit_mode,
            zoom_factor=self.zoom_factor,
            vw=vw,
            vh=vh,
            compute_spread=self._compute_spread_indices,
            compose_pages=self._compose_pages,
            signals=self._render_signals,
        )
        self._pool.start(task, 1)

    def _apply_media_banner(self, kind: str, display: str) -> None:
        bn = clean_archive_basename(display)
        if kind == "video":
            self.lbl_media_info.setText(f"Video Preview: {bn}")
            self.media_banner.setVisible(True)
        elif kind == "animated":
            self.lbl_media_info.setText(f"Animated GIF/WebP (static frame preview): {bn}")
            self.media_banner.setVisible(True)
        else:
            self.media_banner.setVisible(False)

    def _reset_scroll_position(self) -> None:
        self.page_canvas.verticalScrollBar().setValue(0)
        self.page_canvas.horizontalScrollBar().setValue(
            max(0, self.page_canvas.horizontalScrollBar().maximum() // 2)
        )

    def _on_render_ready(
        self,
        gen: int,
        indices: list[int],
        scaled: QtGui.QImage,
        effective_scale: float,
        kind: str,
        display: str,
    ) -> None:
        if self._is_render_stale(gen):
            return

        self._shown_indices = indices
        self.effective_scale = effective_scale
        self._apply_media_banner(kind, display)

        if scaled.isNull():
            kind_lbl = "Video" if kind == "video" else "Image"
            self.page_canvas.set_message(
                f"{kind_lbl}: {display}\n\n(Preview unavailable — click 'Open Externally' above)"
            )
        else:
            page_changed = indices[0] != self._last_rendered_index
            self._last_rendered_index = indices[0]
            self.page_canvas.set_pixmap_scaled(QtGui.QPixmap.fromImage(scaled))
            if page_changed:
                self._reset_scroll_position()

        self._sync_page_controls()
        self._update_zoom_label()
        self._prefetch_around(gen, indices[-1])

    def _sync_page_controls(self) -> None:
        self._syncing_controls = True
        self.page_spin.setValue(self.current_index + 1)
        self.scrubber.setValue(self.current_index)
        if 0 <= self.current_index < self.source.page_count():
            disp = self.source.entries[self.current_index]["display"]
            if len(self._shown_indices) == 2:
                disp = (
                    f"Pages {self._shown_indices[0] + 1}-{self._shown_indices[1] + 1}: "
                    f"{clean_archive_basename(disp)}"
                )
            self.lbl_page_name.setText(disp)
        self._syncing_controls = False

    def _update_zoom_label(self) -> None:
        if self.fit_mode == "custom":
            self.lbl_zoom.setText(f"{int(round(self.zoom_factor * 100))}%")
        elif self.fit_mode == "original":
            self.lbl_zoom.setText("100%")
        else:
            self.lbl_zoom.setText(f"{int(round(self.effective_scale * 100))}%")

    def go_to_page(self, idx: int) -> None:
        total = self.source.page_count()
        if total == 0:
            return
        idx = max(0, min(idx, total - 1))
        self.current_index = idx
        if self.layout_mode == "vertical":
            self.vert_canvas.scroll_to_page(idx)
            self._sync_page_controls()
            if self.settings.get("viewer", {}).get("remember_last_page", True):
                self.last_page_changed.emit(self.item["rel_path"], idx)
        else:
            self.render_current()

    def next_page(self) -> None:
        total = self.source.page_count()
        if total == 0:
            return
        step = (
            len(self._shown_indices)
            if (self.layout_mode == "double" and self._shown_indices)
            else 1
        )
        if self.current_index + step < total:
            self.go_to_page(self.current_index + step)

    def prev_page(self) -> None:
        if self.current_index <= 0:
            return
        if self.layout_mode == "double":
            if self.solo_cover and self.current_index == 1:
                self.go_to_page(0)
                return
            floor = 1 if self.solo_cover else 0
            cand = max(floor, self.current_index - 2)
            # Avoid blocking the GUI thread if cand isn't cached yet
            if (
                self._get_cached_page(cand) is not None
                and self._get_cached_page(self.current_index - 1) is not None
            ):
                spread = self._compute_spread_indices(cand)
                self.go_to_page(
                    cand if (self.current_index - 1 in spread) else self.current_index - 1
                )
            else:
                self.go_to_page(cand)
        else:
            self.go_to_page(self.current_index - 1)

    def adjust_zoom(self, mult: float) -> None:
        base = self.zoom_factor if self.fit_mode == "custom" else self.effective_scale
        self.zoom_factor = max(0.10, min(8.0, base * mult))
        self.fit_mode = "custom"
        self.fit_combo.blockSignals(True)
        self.fit_combo.setCurrentIndex(4)
        self.fit_combo.blockSignals(False)
        self.render_current()

    def reset_zoom(self) -> None:
        self.fit_mode = self.settings.get("viewer", {}).get("default_fit", "fit_window")
        fit_map = {"fit_window": 0, "fit_width": 1, "fit_height": 2, "original": 3}
        self.fit_combo.blockSignals(True)
        self.fit_combo.setCurrentIndex(fit_map.get(self.fit_mode, 0))
        self.fit_combo.blockSignals(False)
        self.render_current()

    def _on_wheel_turn(self, direction: int) -> None:
        if direction > 0:
            self.next_page()
        else:
            self.prev_page()

    def _on_spin_jump(self) -> None:
        if not self._syncing_controls:
            self.go_to_page(self.page_spin.value() - 1)
            self.setFocus()

    def _on_scrubber_changed(self, val: int) -> None:
        if not self._syncing_controls:
            self.go_to_page(val)

    def _on_vert_page_changed(self, idx: int) -> None:
        if idx != self.current_index:
            self.current_index = idx
            self._sync_page_controls()
            if self.settings.get("viewer", {}).get("remember_last_page", True):
                self.last_page_changed.emit(self.item["rel_path"], idx)

    def _on_vert_scale_changed(self, scale: float) -> None:
        if self.layout_mode == "vertical" and scale > 0:
            self.effective_scale = scale
            self._update_zoom_label()

    def _on_layout_changed(self, idx: int) -> None:
        self.layout_mode = ("single", "double", "vertical")[idx]
        self._apply_layout_mode()

    def _on_rtl_toggled(self, checked: bool) -> None:
        self.rtl = checked
        if self.layout_mode == "double":
            self.render_current()

    def _on_cover_toggled(self, checked: bool) -> None:
        self.solo_cover = checked
        if self.layout_mode == "double":
            self.render_current()

    def _on_fit_changed(self, idx: int) -> None:
        modes = ("fit_window", "fit_width", "fit_height", "original", "custom")
        self.fit_mode = modes[idx]
        if self.fit_mode == "custom":
            self.zoom_factor = self.effective_scale
        self.render_current()

    def _refresh_fav_btn_ui(self) -> None:
        fav = bool(self.item.get("favorite"))
        self.btn_fav.setChecked(fav)
        if fav:
            fname = str(self.item.get("favorite_folder_name") or "Unsorted")
            self.btn_fav.setToolTip(
                f"Favorited ({fname})\nLeft-click / F: unfavorite | Right-click: choose folder"
            )
        else:
            self.btn_fav.setToolTip("Left-click / F: favorite | Right-click: favorite to folder")

    def _on_fav_btn_context_menu(self, _pos) -> None:
        anchor = self.btn_fav.mapToGlobal(QtCore.QPoint(self.btn_fav.width(), 0))
        self.fav_folder_menu_requested.emit(self.item["rel_path"], anchor)

    def sync_flags_ui(
        self,
        fav: int,
        hid: int,
        folder_id: int | None = None,
        folder_name: str = "",
        *,
        update_folder: bool = False,
    ) -> None:
        self.item["favorite"] = fav
        self.item["hidden"] = hid
        if update_folder or not fav:
            self.item["favorite_folder_id"] = folder_id if fav else None
            self.item["favorite_folder_name"] = folder_name if fav else ""
        self._refresh_fav_btn_ui()
        self.btn_hide.setChecked(bool(hid))

    def toggle_favorite(self) -> None:
        new_fav = 0 if self.item.get("favorite") else 1
        cur_hid = int(self.item.get("hidden") or 0)
        self.sync_flags_ui(new_fav, cur_hid)
        self.flags_changed.emit(self.item["rel_path"], new_fav, cur_hid, "favorite")

    def toggle_hidden(self) -> None:
        cur_fav = int(self.item.get("favorite") or 0)
        new_hid = 0 if self.item.get("hidden") else 1
        self.sync_flags_ui(cur_fav, new_hid)
        self.flags_changed.emit(self.item["rel_path"], cur_fav, new_hid, "hidden")

    def _open_current_media_externally(self) -> None:
        self._open_entry_externally(self.current_index)

    def _open_entry_externally(self, idx: int) -> None:
        path = self.source.materialize_for_external(idx)
        if path and os.path.exists(path) and not open_with_system(path):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def _open_gallery_externally(self) -> None:
        if os.path.exists(self.abs_path):
            if not open_with_system(self.abs_path):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(self.abs_path))
            return
        if hasattr(self.source, "download_item"):
            try:
                dl_path = self.source.download_item()
            except Exception as exc:
                QtWidgets.QMessageBox.warning(
                    self, "Download Failed", f"Could not download remote item:\n{exc}"
                )
                return
            if dl_path and os.path.exists(dl_path) and not open_with_system(dl_path):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(dl_path))

    def _reveal_in_folder(self) -> None:
        if not os.path.exists(self.abs_path):
            return
        if not reveal_in_folder(self.abs_path):
            QtGui.QDesktopServices.openUrl(
                QtCore.QUrl.fromLocalFile(os.path.dirname(self.abs_path))
            )

    def _show_context_menu(self, pos) -> None:
        sender = self.sender()
        is_local = os.path.exists(self.abs_path)
        menu = QtWidgets.QMenu(self)
        act_ext_page = menu.addAction("Open Current Page Externally")
        act_ext_gal = menu.addAction(
            "Open Gallery Externally" if is_local else "Download & Open Externally"
        )
        act_reveal = menu.addAction("Show Gallery in Folder")
        act_reveal.setEnabled(is_local)
        act_copy = menu.addAction("Copy Gallery Path" if is_local else "Copy Remote URL")
        menu.addSeparator()
        act_fav = menu.addAction(
            "Unmark Favorite" if self.item.get("favorite") else "Mark Favorite"
        )
        act_fav_folder = menu.addAction("Favorite Folder...")
        act_hide = menu.addAction("Unhide" if self.item.get("hidden") else "Hide")
        menu.addSeparator()
        act_fs = menu.addAction("Toggle Fullscreen")

        chosen = menu.exec(sender.mapToGlobal(pos))
        if chosen == act_ext_page:
            self._open_current_media_externally()
        elif chosen == act_ext_gal:
            self._open_gallery_externally()
        elif chosen == act_reveal:
            self._reveal_in_folder()
        elif chosen == act_copy:
            QtWidgets.QApplication.clipboard().setText(self.abs_path)
        elif chosen == act_fav:
            self.toggle_favorite()
        elif chosen == act_fav_folder:
            self.fav_folder_menu_requested.emit(self.item["rel_path"], sender.mapToGlobal(pos))
        elif chosen == act_hide:
            self.toggle_hidden()
        elif chosen == act_fs:
            self.fullscreen_requested.emit()

    def keyPressEvent(self, event) -> None:
        fw = QtWidgets.QApplication.focusWidget()
        if isinstance(fw, (QtWidgets.QLineEdit, QtWidgets.QAbstractSpinBox)):
            super().keyPressEvent(event)
            return

        if self.layout_mode == "vertical":
            vb = self.vert_canvas.verticalScrollBar()
            k = event.key()
            if k == QtCore.Qt.Key.Key_Down:
                vb.setValue(vb.value() + 80)
                return
            if k == QtCore.Qt.Key.Key_Up:
                vb.setValue(vb.value() - 80)
                return
            if k == QtCore.Qt.Key.Key_PageDown:
                vb.setValue(vb.value() + max(120, vb.pageStep() - 40))
                return
            if k == QtCore.Qt.Key.Key_PageUp:
                vb.setValue(vb.value() - max(120, vb.pageStep() - 40))
                return
            if k == QtCore.Qt.Key.Key_Space:
                step = max(120, vb.pageStep() - 40)
                if event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier:
                    vb.setValue(vb.value() - step)
                else:
                    vb.setValue(vb.value() + step)
                return

        keys = self.settings.get("keys", DEFAULT_CONFIG["keys"])
        if key_event_matches(event, keys.get("prev_page")) or key_event_matches(
            event, keys.get("prev_page_alt")
        ):
            self.prev_page()
            return
        if key_event_matches(event, keys.get("next_page")) or key_event_matches(
            event, keys.get("next_page_alt")
        ):
            self.next_page()
            return
        if key_event_matches(event, keys.get("fullscreen")):
            self.fullscreen_requested.emit()
            return
        if key_event_matches(event, keys.get("zoom_in")):
            self.adjust_zoom(1.15)
            return
        if key_event_matches(event, keys.get("zoom_out")):
            self.adjust_zoom(1.0 / 1.15)
            return
        if key_event_matches(event, keys.get("zoom_reset")):
            self.reset_zoom()
            return
        if key_event_matches(event, keys.get("toggle_fav")):
            self.toggle_favorite()
            return
        if key_event_matches(event, keys.get("toggle_hide")):
            self.toggle_hidden()
            return
        if key_event_matches(event, keys.get("close_viewer")):
            self.close_requested.emit()
            return
        if event.key() == QtCore.Qt.Key.Key_Home:
            self.go_to_page(0)
            return
        if event.key() == QtCore.Qt.Key.Key_End:
            self.go_to_page(self.source.page_count() - 1)
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.layout_mode != "vertical" and self.fit_mode in (
            "fit_window",
            "fit_width",
            "fit_height",
        ):
            self._resize_timer.start()

    def cleanup(self) -> None:
        self._closed = True
        self._render_gen += 1
        self._resize_timer.stop()
        self.vert_canvas.cancel_pending()
        self._pool.clear()
        self._pool.waitForDone(2000)
        self.source.close()


class ViewerWindow(QtWidgets.QMainWindow):
    closed = Signal(str)

    def __init__(self, viewer: ViewerWidget, parent=None):
        super().__init__(parent)
        self.viewer = viewer
        self.viewer.is_tab = False
        if self.viewer.btn_pop is not None:
            self.viewer.btn_pop.setVisible(False)
        self.setCentralWidget(viewer)
        title = viewer.item.get("title") or viewer.item.get("name")
        self.setWindowTitle(f"{title} — pandashelf")
        self.resize(1240, 860)

        self.viewer.fullscreen_requested.connect(self.toggle_fullscreen)
        self.viewer.close_requested.connect(self.close)

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self.viewer.set_fullscreen_state(False)
        else:
            self.viewer.set_fullscreen_state(True)
            self.showFullScreen()

    def keyPressEvent(self, event) -> None:
        if event.key() == QtCore.Qt.Key.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        rel = self.viewer.item["rel_path"]
        self.viewer.cleanup()
        self.closed.emit(rel)
        super().closeEvent(event)
