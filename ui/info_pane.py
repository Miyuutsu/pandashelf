"""Right-hand Information Pane widget displaying cover preview, metadata, links, and tag pills."""

import contextlib
import html
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from core.config import NS_COLORS
from core.qt_compat import QtCore, QtGui, QtWidgets, Signal
from core.utils import fmt_bytes, fmt_ts
from ui.thumbnails import ThumbnailManager
from ui.widgets import FlowLayout, TagPillButton, build_tag_pill_stylesheet

URL_HOST_LABELS = {
    "e-hentai.org": "E-Hentai",
    "exhentai.org": "ExHentai",
    "www.pixiv.net": "Pixiv",
    "pixiv.net": "Pixiv",
    "mangadex.org": "MangaDex",
    "nhentai.net": "nHentai",
    "danbooru.donmai.us": "Danbooru",
    "www.patreon.com": "Patreon",
    "patreon.com": "Patreon",
}


def format_urls_html(urls: list[str]) -> str:
    links: list[str] = []
    for u in urls:
        parsed = urlparse(u)
        host = parsed.netloc.lower()
        label = URL_HOST_LABELS.get(host)
        if not label:
            label = "FANBOX" if host.endswith(".fanbox.cc") else (host or "Link")
        links.append(f"<a href='{html.escape(u, quote=True)}'>{html.escape(label)}</a>")
    return "  |  ".join(links)


class InfoPaneWidget(QtWidgets.QFrame):
    """Displays metadata, cover preview, quick actions, and interactive tag pills for one item."""

    open_requested = Signal(dict)
    open_external_requested = Signal(dict)
    reveal_requested = Signal(dict)
    toggle_favorite_requested = Signal()
    fav_folder_menu_requested = Signal(dict, object)
    toggle_hidden_requested = Signal()
    edit_metadata_requested = Signal(dict)
    match_metadata_requested = Signal(dict)
    tag_include_toggled = Signal(str)
    tag_exclude_toggled = Signal(str)

    def __init__(
        self,
        thumb_mgr: ThumbnailManager,
        abs_path_resolver: Callable[[str], str],
        *,
        show_hover_thumb: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self._thumb_mgr = thumb_mgr
        self._abs_path_resolver = abs_path_resolver
        self._hover_thumb_enabled = bool(show_hover_thumb)
        self._item: dict[str, Any] | None = None

        self.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        self._build_ui()

    @property
    def current_item(self) -> dict[str, Any] | None:
        return self._item

    def _build_ui(self) -> None:
        pill_qss = build_tag_pill_stylesheet(NS_COLORS)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self.thumb_label = QtWidgets.QLabel("Hover an item to preview")
        self.thumb_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.thumb_label.setMinimumHeight(260)
        self.thumb_label.setMaximumHeight(360)
        self.thumb_label.setStyleSheet(
            "background-color: rgba(0, 0, 0, 0.22); border-radius: 6px; color: gray;"
        )
        self.thumb_label.setVisible(self._hover_thumb_enabled)
        layout.addWidget(self.thumb_label)

        self.lbl_title = QtWidgets.QLabel("Hover or select a gallery")
        tf = self.lbl_title.font()
        tf.setBold(True)
        self.lbl_title.setFont(tf)
        self.lbl_title.setWordWrap(True)
        self.lbl_title.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_title)

        self.lbl_jp = QtWidgets.QLabel("")
        self.lbl_jp.setWordWrap(True)
        self.lbl_jp.setStyleSheet("color: gray; font-size: 11px;")
        self.lbl_jp.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_jp)

        self.lbl_meta = QtWidgets.QLabel("")
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setStyleSheet("font-size: 11px;")
        self.lbl_meta.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_meta)

        self.lbl_links = QtWidgets.QLabel("")
        self.lbl_links.setOpenExternalLinks(True)
        self.lbl_links.setWordWrap(True)
        self.lbl_links.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.lbl_links)

        act_row1 = QtWidgets.QHBoxLayout()
        self.btn_open = QtWidgets.QPushButton("Open Viewer")
        self.btn_open.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_open.clicked.connect(lambda: self._item and self.open_requested.emit(self._item))
        self.btn_ext = QtWidgets.QPushButton("External")
        self.btn_ext.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_ext.clicked.connect(
            lambda: self._item and self.open_external_requested.emit(self._item)
        )
        self.btn_dir = QtWidgets.QPushButton("Folder")
        self.btn_dir.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_dir.clicked.connect(lambda: self._item and self.reveal_requested.emit(self._item))
        for b in (self.btn_open, self.btn_ext, self.btn_dir):
            b.setEnabled(False)
            act_row1.addWidget(b)
        layout.addLayout(act_row1)

        act_row2 = QtWidgets.QHBoxLayout()
        self.btn_fav = QtWidgets.QPushButton("☆ Favorite")
        self.btn_fav.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_fav.setCheckable(True)
        self.btn_fav.setToolTip("Left-click: favorite | Right-click: choose folder")
        self.btn_fav.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_fav.customContextMenuRequested.connect(self._on_fav_context_menu)
        self.btn_fav.clicked.connect(self.toggle_favorite_requested.emit)
        self.btn_hide = QtWidgets.QPushButton("⊘ Hide")
        self.btn_hide.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_hide.setCheckable(True)
        self.btn_hide.clicked.connect(self.toggle_hidden_requested.emit)
        for b in (self.btn_fav, self.btn_hide):
            b.setEnabled(False)
            act_row2.addWidget(b)
        layout.addLayout(act_row2)

        act_row3 = QtWidgets.QHBoxLayout()
        self.btn_edit = QtWidgets.QPushButton("Edit Metadata")
        self.btn_edit.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_edit.setEnabled(False)
        self.btn_edit.clicked.connect(
            lambda: self._item and self.edit_metadata_requested.emit(self._item)
        )
        self.btn_match = QtWidgets.QPushButton("Match Metadata")
        self.btn_match.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_match.setVisible(False)
        self.btn_match.clicked.connect(
            lambda: self._item and self.match_metadata_requested.emit(self._item)
        )
        act_row3.addWidget(self.btn_edit)
        act_row3.addWidget(self.btn_match)
        layout.addLayout(act_row3)

        self.tags_scroll = QtWidgets.QScrollArea()
        self.tags_scroll.setWidgetResizable(True)
        self.tags_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.tags_scroll.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.tags_scroll.viewport().setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.tags_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        self.tags_widget = QtWidgets.QWidget()
        self.tags_widget.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.tags_widget.setStyleSheet("QWidget { background: transparent; }\n" + pill_qss)
        self.tags_layout = FlowLayout(self.tags_widget, margin=2, h_spacing=4, v_spacing=4)
        self.tags_scroll.setWidget(self.tags_widget)
        layout.addWidget(self.tags_scroll, stretch=1)

    def _on_fav_context_menu(self, _pos) -> None:
        if not self._item:
            return
        anchor = self.btn_fav.mapToGlobal(QtCore.QPoint(self.btn_fav.width(), 0))
        self.fav_folder_menu_requested.emit(self._item, anchor)

    def _clear_tags(self) -> None:
        while self.tags_layout.count():
            item = self.tags_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def set_hover_thumb_enabled(self, enabled: bool) -> None:
        self._hover_thumb_enabled = bool(enabled)
        self.thumb_label.setVisible(self._hover_thumb_enabled)
        if self._hover_thumb_enabled and self._item:
            self._update_thumbnail(self._item)

    def refresh_thumbnail_if_matching(self, rel_path: str) -> None:
        if self._item and self._item["rel_path"] == rel_path and self._hover_thumb_enabled:
            self._update_thumbnail(self._item)

    def _update_thumbnail(self, item: dict[str, Any]) -> None:
        if not self._hover_thumb_enabled:
            return
        abs_p = self._abs_path_resolver(item["rel_path"])
        pix = self._thumb_mgr.get_pixmap(item["id"], item["rel_path"], abs_p)
        if pix and not pix.isNull():
            target = QtCore.QSize(max(180, self.thumb_label.width() - 8), 340)
            scaled = pix.scaled(
                target,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            self.thumb_label.setPixmap(scaled)
            self.thumb_label.setText("")
        else:
            self.thumb_label.setPixmap(QtGui.QPixmap())
            self.thumb_label.setText("Loading preview...")

    def sync_flags(self, item: dict[str, Any] | None) -> None:
        if not item:
            self.btn_fav.setChecked(False)
            self.btn_fav.setText("☆ Favorite")
            self.btn_fav.setToolTip("Left-click: favorite | Right-click: choose folder")
            self.btn_hide.setChecked(False)
            return
        fav = bool(item.get("favorite"))
        self.btn_fav.setChecked(fav)
        if fav:
            fname = str(item.get("favorite_folder_name") or "")
            short = (fname[:14] + "…") if len(fname) > 15 else fname
            self.btn_fav.setText(f"★ {short}" if short else "★ Favorited")
            self.btn_fav.setToolTip(
                f"Favorited ({fname or 'Unsorted'})\n"
                "Left-click: unfavorite | Right-click: change folder"
            )
        else:
            self.btn_fav.setText("☆ Favorite")
            self.btn_fav.setToolTip("Left-click: favorite | Right-click: favorite to folder")
        self.btn_hide.setChecked(bool(item.get("hidden")))

    def populate(
        self,
        item: dict[str, Any] | None,
        *,
        tags: list[tuple[str, str, str]] = (),
        include_tags: set[str] | None = None,
        exclude_tags: set[str] | None = None,
        has_external_providers: bool = False,
    ) -> None:
        self._item = item
        self._clear_tags()

        action_btns = (
            self.btn_open,
            self.btn_ext,
            self.btn_dir,
            self.btn_fav,
            self.btn_hide,
            self.btn_edit,
        )
        if not item:
            self.thumb_label.setPixmap(QtGui.QPixmap())
            self.thumb_label.setText("No gallery selected")
            self.lbl_title.setText("No gallery selected")
            self.lbl_jp.setText("")
            self.lbl_meta.setText("")
            self.lbl_links.setText("")
            for b in action_btns:
                b.setEnabled(False)
            self.btn_match.setVisible(False)
            self.sync_flags(None)
            return

        for b in action_btns:
            b.setEnabled(True)
        self.btn_match.setVisible(has_external_providers)
        self.sync_flags(item)

        if self.isVisible() and self._hover_thumb_enabled:
            self._update_thumbnail(item)

        title = item["title"] or item["name"]
        self.lbl_title.setText(title)
        alt = item.get("alt_title") or ""
        self.lbl_jp.setText(alt if alt and alt != title else "")
        self.lbl_jp.setVisible(bool(alt and alt != title))

        meta = [
            f"<b>Category:</b> {html.escape(item['category'] or 'Uncategorized')}",
            f"<b>Size:</b> {fmt_bytes(item['size_bytes'])}",
        ]
        if item.get("series"):
            s_lbl = item["series"]
            if item.get("volume"):
                s_lbl += f" Vol.{item['volume']}"
            if item.get("number"):
                s_lbl += f" #{item['number']}"
            meta.append(f"<b>Series:</b> {html.escape(s_lbl)}")
        if item["filecount"]:
            meta.append(f"<b>Pages:</b> {item['filecount']}")
        if item["rating"]:
            meta.append(f"<b>Rating:</b> {item['rating']:.2f}")
        if item.get("language_iso"):
            meta.append(f"<b>Lang:</b> {html.escape(item['language_iso'])}")
        if item["posted"]:
            meta.append(f"<b>Date:</b> {fmt_ts(item['posted'])}")
        src_id = item.get("source_id") or (str(item["gid"]) if item.get("gid") else "")
        if item.get("source") or src_id:
            src_txt = (
                f"{item.get('source') or 'local'}:{src_id}"
                if src_id
                else (item.get("source") or "")
            )
            meta.append(f"<b>Source:</b> {html.escape(src_txt)}")
        if item.get("last_page"):
            meta.append(f"<b>Last Page:</b> {item['last_page'] + 1}")
        footer = f"<br><span style='color:gray;'>{html.escape(item['rel_path'])}</span>"
        if item.get("summary"):
            short_sum = item["summary"][:260] + ("…" if len(item["summary"]) > 260 else "")
            footer += f"<br><i>{html.escape(short_sum)}</i>"
        self.lbl_meta.setText("  •  ".join(meta) + footer)

        urls: list[str] = []
        with contextlib.suppress(Exception):
            parsed_u = json.loads(item.get("urls_json") or "[]")
            if isinstance(parsed_u, list):
                urls = [str(u) for u in parsed_u if u]
        if urls:
            self.lbl_links.setText(format_urls_html(urls))
            self.lbl_links.setVisible(True)
        else:
            self.lbl_links.setText("")
            self.lbl_links.setVisible(False)

        inc = include_tags or set()
        exc = exclude_tags or set()
        self.tags_widget.setUpdatesEnabled(False)
        for ns, _val, full_tag in tags:
            label = full_tag
            state = ""
            if full_tag in inc:
                label, state = f"+ {full_tag}", "inc"
            elif full_tag in exc:
                label, state = f"- {full_tag}", "exc"
            pill = TagPillButton(label, full_tag, ns=ns, state=state)
            pill.setToolTip("Left-click: include tag | Right-click: exclude tag")
            pill.left_clicked.connect(self.tag_include_toggled.emit)
            pill.right_clicked.connect(self.tag_exclude_toggled.emit)
            self.tags_layout.addWidget(pill)
        self.tags_widget.setUpdatesEnabled(True)
