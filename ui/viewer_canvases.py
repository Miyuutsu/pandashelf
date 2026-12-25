"""Async page-render tasks and scroll canvases for Single, Double, and Vertical viewer modes."""

import contextlib
import time
from collections.abc import Callable
from typing import Any

from core.qt_compat import QtCore, QtGui, QtWidgets, Signal
from core.utils import clean_archive_basename


def calc_target_scale(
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


class PageRenderSignals(QtCore.QObject):
    # gen, indices, scaled_qimage, effective_scale, primary_kind, primary_display
    ready = Signal(int, object, object, float, str, str)


class PageRenderTask(QtCore.QRunnable):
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
        signals: PageRenderSignals,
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

        scale = calc_target_scale(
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


class PrefetchTask(QtCore.QRunnable):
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


class VertPageSignals(QtCore.QObject):
    # gen, idx, scaled_qimage, orig_w, orig_h, kind, display
    ready = Signal(int, int, object, int, int, str, str)


class VertPageTask(QtCore.QRunnable):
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
        signals: VertPageSignals,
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
        scale = calc_target_scale(iw, ih, self.vw, self.vh, self.fit_mode, self.zoom_factor)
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

        self._signals = VertPageSignals()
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

    @property
    def has_pages(self) -> bool:
        return bool(self._slots)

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
            task = VertPageTask(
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
