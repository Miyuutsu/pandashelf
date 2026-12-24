"""Reusable Qt widgets, models, and delegates for the library browser."""

from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from modules.config import (
    DEFAULT_CONFIG,
    AppPaths,
    LibraryConfig,
    key_event_matches,
    resolve_library_path,
)
from modules.qt_compat import QtCore, QtGui, QtWidgets, Signal
from modules.thumbnails import ThumbnailManager
from modules.utils import fmt_bytes, fmt_ts


class FlowLayout(QtWidgets.QLayout):
    def __init__(self, parent=None, margin: int = 4, h_spacing: int = 4, v_spacing: int = 4):
        super().__init__(parent)
        self._items: list[QtWidgets.QLayoutItem] = []
        self._h_space = h_spacing
        self._v_space = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QtCore.QRect(0, 0, width, 0), True)

    def setGeometry(self, rect: QtCore.QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self) -> QtCore.QSize:
        return self.minimumSize()

    def minimumSize(self) -> QtCore.QSize:
        size = QtCore.QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        left, top, right, bottom = self.getContentsMargins()
        size += QtCore.QSize(left + right, top + bottom)
        return size

    def _do_layout(self, rect: QtCore.QRect, test_only: bool) -> int:
        left, top, right, bottom = self.getContentsMargins()
        eff = rect.adjusted(left, top, -right, -bottom)
        x, y, line_h = eff.x(), eff.y(), 0
        for item in self._items:
            sz = item.sizeHint()
            next_x = x + sz.width() + self._h_space
            if next_x - self._h_space > eff.right() and line_h > 0:
                x = eff.x()
                y += line_h + self._v_space
                next_x = x + sz.width() + self._h_space
                line_h = 0
            if not test_only:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), sz))
            x = next_x
            line_h = max(line_h, sz.height())
        return y + line_h - rect.y() + bottom


def build_tag_pill_stylesheet(ns_colors: dict[str, str]) -> str:
    """Builds one container-level stylesheet so individual TagPillButtons never parse QSS."""
    rules = [
        "QPushButton[tagPill='true'] {"
        "  padding: 2px 7px; border-radius: 10px; font-size: 11px;"
        "  background-color: rgba(140, 140, 150, 0.20);"
        "  border: 1px solid rgba(150, 150, 160, 0.45);"
        "}",
        "QPushButton[tagPill='true']:hover { border: 1px solid rgba(255, 255, 255, 0.75); }",
    ]
    for ns, rgba in ns_colors.items():
        rules.append(f"QPushButton[tagPill='true'][ns='{ns}'] {{ background-color: {rgba}; }}")
    rules.extend(
        [
            "QPushButton[tagPill='true'][pillState='inc'] {"
            "  border: 1px solid rgba(60, 200, 110, 0.90);"
            "}",
            "QPushButton[tagPill='true'][pillState='exc'] {"
            "  border: 1px solid rgba(235, 85, 85, 0.90);"
            "}",
            "QPushButton[tagPill='true'][pillState='chip_inc'] {"
            "  background-color: rgba(60, 175, 100, 0.28);"
            "  border: 1px solid rgba(60, 195, 110, 0.65);"
            "}",
            "QPushButton[tagPill='true'][pillState='chip_exc'] {"
            "  background-color: rgba(220, 75, 75, 0.28);"
            "  border: 1px solid rgba(235, 90, 90, 0.65);"
            "}",
        ]
    )
    return "\n".join(rules)


class TagPillButton(QtWidgets.QPushButton):
    left_clicked = Signal(str)
    right_clicked = Signal(str)

    def __init__(self, text: str, tag_key: str, ns: str = "other", state: str = ""):
        super().__init__(text)
        self.tag_key = tag_key
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setProperty("tagPill", "true")
        self.setProperty("ns", ns)
        if state:
            self.setProperty("pillState", state)

    def mousePressEvent(self, event) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.left_clicked.emit(self.tag_key)
            return
        if event.button() == QtCore.Qt.MouseButton.RightButton:
            self.right_clicked.emit(self.tag_key)
            return
        super().mousePressEvent(event)


class FacetTreeWidget(QtWidgets.QTreeWidget):
    tag_left_clicked = Signal(str)
    tag_right_clicked = Signal(str)

    def mousePressEvent(self, event) -> None:
        item = self.itemAt(event.position().toPoint())
        if item is not None:
            full_tag = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
            if full_tag:
                if event.button() == QtCore.Qt.MouseButton.LeftButton:
                    self.tag_left_clicked.emit(full_tag)
                    return
                if event.button() == QtCore.Qt.MouseButton.RightButton:
                    self.tag_right_clicked.emit(full_tag)
                    return
        super().mousePressEvent(event)


class LibraryTableView(QtWidgets.QTableView):
    open_requested = Signal()
    fav_requested = Signal()
    hide_requested = Signal()

    def __init__(self, keys_provider: Callable[[], dict[str, Any]] | None = None, parent=None):
        super().__init__(parent)
        self._keys_provider = keys_provider

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
            self.open_requested.emit()
            return
        keys = self._keys_provider() if self._keys_provider else DEFAULT_CONFIG["keys"]
        if key_event_matches(event, keys.get("toggle_fav")):
            self.fav_requested.emit()
            return
        if key_event_matches(event, keys.get("toggle_hide")):
            self.hide_requested.emit()
            return
        super().keyPressEvent(event)


class LibraryThumbView(QtWidgets.QListView):
    open_requested = Signal()
    fav_requested = Signal()
    hide_requested = Signal()

    def __init__(self, keys_provider: Callable[[], dict[str, Any]] | None = None, parent=None):
        super().__init__(parent)
        self._keys_provider = keys_provider

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
            self.open_requested.emit()
            return
        keys = self._keys_provider() if self._keys_provider else DEFAULT_CONFIG["keys"]
        if key_event_matches(event, keys.get("toggle_fav")):
            self.fav_requested.emit()
            return
        if key_event_matches(event, keys.get("toggle_hide")):
            self.hide_requested.emit()
            return
        super().keyPressEvent(event)


class ThumbItemDelegate(QtWidgets.QStyledItemDelegate):
    """Draws cover thumbnails with HiDPI aspect-ratio scaling, badges, and 2-line captions."""

    def __init__(
        self,
        thumb_mgr: ThumbnailManager,
        paths: AppPaths,
        libraries: tuple[LibraryConfig, ...] = (),
        parent=None,
    ):
        super().__init__(parent)
        self.thumb_mgr = thumb_mgr
        self.paths = paths
        self.libraries = libraries
        self.card_w = 180
        self._scaled_cache: OrderedDict[tuple[str, int, float], QtGui.QPixmap] = OrderedDict()

    def set_card_width(self, w: int) -> None:
        new_w = max(110, min(340, w))
        if new_w != self.card_w:
            self.card_w = new_w
            self._scaled_cache.clear()

    def clear_scaled_cache(self) -> None:
        self._scaled_cache.clear()

    def sizeHint(self, option, index) -> QtCore.QSize:
        img_h = int(self.card_w * 1.33)
        return QtCore.QSize(self.card_w + 16, img_h + 52)

    def paint(self, painter, option, index) -> None:
        painter.save()
        row = index.model().get_row(index.row())
        if not row:
            painter.restore()
            return

        rect = option.rect.adjusted(6, 6, -6, -6)
        is_sel = bool(option.state & QtWidgets.QStyle.StateFlag.State_Selected)
        is_hov = bool(option.state & QtWidgets.QStyle.StateFlag.State_MouseOver)

        bg = (
            QtGui.QColor(65, 115, 195, 70)
            if is_sel
            else (QtGui.QColor(255, 255, 255, 18) if is_hov else QtGui.QColor(128, 128, 138, 18))
        )
        border = QtGui.QColor(100, 165, 255, 180) if is_sel else QtGui.QColor(128, 128, 138, 55)

        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(bg)
        painter.setPen(border)
        painter.drawRoundedRect(rect, 6, 6)

        img_h = int(self.card_w * 1.33)
        img_rect = QtCore.QRect(rect.left() + 4, rect.top() + 4, rect.width() - 8, img_h)

        dev = painter.device()
        dpr = max(1.0, float(dev.devicePixelRatioF())) if dev is not None else 1.0
        cache_key = (row["rel_path"], self.card_w, round(dpr, 2))
        scaled = self._scaled_cache.get(cache_key)
        if scaled is not None:
            self._scaled_cache.move_to_end(cache_key)
        else:
            abs_p = resolve_library_path(self.paths, row["rel_path"], self.libraries)
            pix = self.thumb_mgr.get_pixmap(row["id"], row["rel_path"], abs_p)
            if pix and not pix.isNull():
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
                while len(self._scaled_cache) > 400:
                    self._scaled_cache.popitem(last=False)

        if scaled is not None and not scaled.isNull():
            log_w = int(round(scaled.width() / dpr))
            log_h = int(round(scaled.height() / dpr))
            px = img_rect.left() + (img_rect.width() - log_w) // 2
            py = img_rect.top() + (img_rect.height() - log_h) // 2
            painter.drawPixmap(px, py, scaled)
        else:
            painter.setPen(QtGui.QColor(145, 145, 155))
            painter.drawText(
                img_rect, QtCore.Qt.AlignmentFlag.AlignCenter, row["category"] or "..."
            )

        badge_y = img_rect.top() + 4
        if row["favorite"] or row["hidden"]:
            flags = ("★" if row["favorite"] else "") + ("⊘" if row["hidden"] else "")
            b_rect = QtCore.QRect(img_rect.left() + 4, badge_y, 34, 18)
            painter.fillRect(b_rect, QtGui.QColor(0, 0, 0, 175))
            painter.setPen(
                QtGui.QColor(245, 195, 55) if row["favorite"] else QtGui.QColor(220, 120, 120)
            )
            painter.drawText(b_rect, QtCore.Qt.AlignmentFlag.AlignCenter, flags)

        if row["filecount"]:
            p_text = f"{row['filecount']}p"
            p_rect = QtCore.QRect(img_rect.right() - 46, badge_y, 42, 18)
            painter.fillRect(p_rect, QtGui.QColor(0, 0, 0, 165))
            painter.setPen(QtGui.QColor(235, 235, 240))
            bf = QtGui.QFont(option.font)
            bf.setPointSize(8)
            painter.setFont(bf)
            painter.drawText(p_rect, QtCore.Qt.AlignmentFlag.AlignCenter, p_text)

        pct = float(row.get("progress_pct") or 0.0)
        if pct <= 0.0 and row.get("last_page") and row.get("filecount"):
            pct = min(100.0, ((int(row["last_page"]) + 1) / int(row["filecount"])) * 100.0)
        if row.get("completed"):
            pct = 100.0
        if pct > 0.0:
            bar_h = 4
            bar_y = img_rect.bottom() - bar_h + 1
            painter.fillRect(
                QtCore.QRect(img_rect.left(), bar_y, img_rect.width(), bar_h),
                QtGui.QColor(0, 0, 0, 175),
            )
            fill_w = max(2, int(round(img_rect.width() * min(100.0, pct) / 100.0)))
            fill_color = (
                QtGui.QColor(76, 195, 138) if row.get("completed") else QtGui.QColor(76, 141, 255)
            )
            painter.fillRect(
                QtCore.QRect(img_rect.left(), bar_y, fill_w, bar_h),
                fill_color,
            )

        text_rect = QtCore.QRect(
            rect.left() + 5,
            img_rect.bottom() + 4,
            rect.width() - 10,
            rect.bottom() - img_rect.bottom() - 6,
        )
        tf = QtGui.QFont(option.font)
        tf.setPointSize(9)
        painter.setFont(tf)
        painter.setPen(
            QtGui.QColor(140, 140, 150) if row["hidden"] else option.palette.text().color()
        )
        title = row["title"] or row["name"]
        painter.drawText(
            text_rect,
            int(
                QtCore.Qt.AlignmentFlag.AlignHCenter
                | QtCore.Qt.AlignmentFlag.AlignTop
                | QtCore.Qt.TextFlag.TextWordWrap
            ),
            title,
        )
        painter.restore()


class ResultsTableModel(QtCore.QAbstractTableModel):
    HEADERS = [
        "Flags",
        "Title / Filename",
        "Category",
        "Artist(s)",
        "Rating",
        "Pages",
        "Size",
        "Posted",
        "ID",
    ]

    def __init__(self):
        super().__init__()
        self._rows: list[dict[str, Any]] = []
        self._rel_to_row: dict[str, int] = {}

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._rel_to_row = {r["rel_path"]: i for i, r in enumerate(rows)}
        self.endResetModel()

    def append_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        start = len(self._rows)
        end = start + len(rows) - 1
        self.beginInsertRows(QtCore.QModelIndex(), start, end)
        for idx, r in enumerate(rows, start=start):
            self._rows.append(r)
            self._rel_to_row[r["rel_path"]] = idx
        self.endInsertRows()

    def get_row(self, row_idx: int) -> dict[str, Any] | None:
        return self._rows[row_idx] if 0 <= row_idx < len(self._rows) else None

    def get_all_rows(self) -> list[dict[str, Any]]:
        return self._rows

    def find_row_by_rel(self, rel_path: str) -> int:
        return self._rel_to_row.get(rel_path, -1)

    def notify_thumb_updated(self, rel_path: str) -> None:
        r = self._rel_to_row.get(rel_path, -1)
        if r >= 0:
            idx = self.index(r, 1)
            self.dataChanged.emit(idx, idx)

    def update_row_flags(self, row_idx: int, fav: int, hid: int) -> None:
        if 0 <= row_idx < len(self._rows):
            self._rows[row_idx]["favorite"] = fav
            self._rows[row_idx]["hidden"] = hid
            self.dataChanged.emit(
                self.index(row_idx, 0), self.index(row_idx, len(self.HEADERS) - 1)
            )

    def rowCount(self, parent=None) -> int:
        return len(self._rows)

    def columnCount(self, parent=None) -> int:
        return len(self.HEADERS)

    def headerData(self, section: int, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if (
            orientation == QtCore.Qt.Orientation.Horizontal
            and role == QtCore.Qt.ItemDataRole.DisplayRole
        ):
            return self.HEADERS[section]
        return None

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r = self._rows[index.row()]
        col = index.column()

        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return ("★" if r["favorite"] else "") + ("⊘" if r["hidden"] else "")
            if col == 1:
                return r["title"] or r["name"]
            if col == 2:
                return r["category"]
            if col == 3:
                return r["artists_text"]
            if col == 4:
                return f"{r['rating']:.2f}" if r["rating"] else ""
            if col == 5:
                return str(r["filecount"]) if r["filecount"] else ""
            if col == 6:
                return fmt_bytes(r["size_bytes"])
            if col == 7:
                return fmt_ts(r["posted"])
            if col == 8:
                return str(r.get("source_id") or r.get("gid") or "")

        if role == QtCore.Qt.ItemDataRole.TextAlignmentRole:
            if col in (0, 4, 5, 6, 7, 8):
                return int(
                    QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
                )
            return int(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)

        if role == QtCore.Qt.ItemDataRole.ForegroundRole:
            if r["hidden"]:
                return QtGui.QColor(135, 135, 145)
            if col == 0 and r["favorite"]:
                return QtGui.QColor(235, 185, 45)

        if role == QtCore.Qt.ItemDataRole.ToolTipRole and col == 1:
            return f"{r['title'] or r['name']}\nFile: {r['rel_path']}"

        return None
