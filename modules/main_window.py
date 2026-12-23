"""Main application window hosting the Library browser tab, Info Pane, and Viewer tabs/windows."""

import contextlib
import html
import json
import os
import shlex
from typing import Any
from urllib.parse import urlparse

from modules.config import (
    DEFAULT_CONFIG,
    NS_COLORS,
    NS_ORDER,
    resolve_libraries,
    resolve_library_path,
    resolve_paths,
    save_config,
)
from modules.database import init_local_db
from modules.indexer import IndexerThread
from modules.qt_compat import QtCore, QtGui, QtWidgets
from modules.settings_dialog import SettingsDialog
from modules.thumbnails import ThumbnailManager, ThumbPregenThread
from modules.utils import fmt_bytes, fmt_ts, open_with_system, reveal_in_folder
from modules.viewer import ViewerWidget, ViewerWindow
from modules.widgets import (
    FacetTreeWidget,
    FlowLayout,
    LibraryTableView,
    LibraryThumbView,
    ResultsTableModel,
    TagPillButton,
    ThumbItemDelegate,
    build_tag_pill_stylesheet,
)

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


def _format_urls_html(urls: list[str]) -> str:
    links: list[str] = []
    for u in urls:
        parsed = urlparse(u)
        host = parsed.netloc.lower()
        label = URL_HOST_LABELS.get(host)
        if not label:
            label = "FANBOX" if host.endswith(".fanbox.cc") else (host or "Link")
        links.append(f"<a href='{html.escape(u, quote=True)}'>{html.escape(label)}</a>")
    return "  |  ".join(links)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(
        self,
        config_path: str,
        config: dict[str, Any],
        base_override: str | None = None,
    ):
        super().__init__()
        self.config_path = config_path
        self.config = config
        self.base_override = base_override
        self.paths = resolve_paths(config, base_override=base_override)
        self.libraries = resolve_libraries(config, self.paths)

        local_parent = os.path.dirname(self.paths.local_db)
        if local_parent:
            os.makedirs(local_parent, exist_ok=True)
        self.conn = init_local_db(self.paths.local_db)

        self.thumb_mgr = ThumbnailManager(self.paths.thumb_cache_dir)
        self.thumb_mgr.thumb_ready.connect(self._on_thumb_ready)

        self.include_tags: set[str] = set()
        self.exclude_tags: set[str] = set()
        self.indexer: IndexerThread | None = None
        self.pregen_thread: ThumbPregenThread | None = None
        self._info_item: dict[str, Any] | None = None
        self._viewer_tabs: dict[str, ViewerWidget] = {}
        self._viewer_windows: dict[str, ViewerWindow] = {}
        self._tab_fullscreen_active = False
        self._state_restored = False

        self.setWindowTitle("pandashelf — Tag Browser & Reader")
        self.resize(1540, 920)

        self._search_timer = QtCore.QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self.refresh_results)

        self._facet_timer = QtCore.QTimer(self)
        self._facet_timer.setSingleShot(True)
        self._facet_timer.setInterval(120)
        self._facet_timer.timeout.connect(self.refresh_facets_only)

        self._pending_last_pages: dict[str, int] = {}
        self._last_page_timer = QtCore.QTimer(self)
        self._last_page_timer.setSingleShot(True)
        self._last_page_timer.setInterval(500)
        self._last_page_timer.timeout.connect(self._flush_last_pages)

        self._pending_hover_item: dict[str, Any] | None = None
        self._hover_timer = QtCore.QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(80)
        self._hover_timer.timeout.connect(self._apply_pending_hover)

        self._pending_thumb_updates: set[str] = set()
        self._thumb_update_timer = QtCore.QTimer(self)
        self._thumb_update_timer.setSingleShot(True)
        self._thumb_update_timer.setInterval(35)
        self._thumb_update_timer.timeout.connect(self._flush_thumb_updates)

        self._config_save_timer = QtCore.QTimer(self)
        self._config_save_timer.setSingleShot(True)
        self._config_save_timer.setInterval(300)
        self._config_save_timer.timeout.connect(self._save_current_config)

        self._build_ui()
        self._setup_shortcuts()
        self._sync_search_completer()

        cnt = self.conn.execute("SELECT COUNT(*) FROM items;").fetchone()[0]
        if cnt == 0:
            self.start_rescan(force_full=False)
        else:
            self._restore_browse_state()
            self.refresh_results()

    def _abs_item_path(self, rel_path: str) -> str:
        return resolve_library_path(self.paths, rel_path, self.libraries)

    def _get_keys(self) -> dict[str, Any]:
        return self.config.get("keys", DEFAULT_CONFIG["keys"])

    def _build_ui(self) -> None:
        ui_cfg = self.config["ui"]

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.tabBarClicked.connect(self._on_tab_bar_clicked)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.setCentralWidget(self.tabs)

        lib_page = QtWidgets.QWidget()
        root_layout = QtWidgets.QVBoxLayout(lib_page)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(6)

        # Top Control Bar
        top_bar = QtWidgets.QHBoxLayout()
        top_bar.setSpacing(6)

        self.search_input = QtWidgets.QLineEdit()
        self.search_input.setPlaceholderText(
            'Search title, filename, GID, artist:name, character:name, -exclude, "exact phrase" (Ctrl+F)...'
        )
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._search_timer.start)
        self.search_input.returnPressed.connect(self._on_search_submitted)
        self._search_history_model = QtCore.QStringListModel(self)
        self._search_completer = QtWidgets.QCompleter(self._search_history_model, self)
        self._search_completer.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
        self._search_completer.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
        self.search_input.setCompleter(self._search_completer)
        top_bar.addWidget(self.search_input, stretch=4)

        self.cat_combo = QtWidgets.QComboBox()
        self.cat_combo.addItems(
            [
                "All Categories",
                "Doujinshi",
                "Manga",
                "Artist CG",
                "Image Set",
                "Game CG",
                "Non-H",
                "Misc",
            ]
        )
        self.cat_combo.currentIndexChanged.connect(self._on_category_changed)
        top_bar.addWidget(self.cat_combo)

        self.sort_combo = QtWidgets.QComboBox()
        self.sort_combo.addItems(
            [
                "Posted (Newest)",
                "Posted (Oldest)",
                "Rating (High)",
                "Size (Largest)",
                "Size (Smallest)",
                "Title (A-Z)",
                "Random",
            ]
        )
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        top_bar.addWidget(self.sort_combo)

        self.chk_fav_only = QtWidgets.QCheckBox("★ Favs")
        self.chk_fav_only.stateChanged.connect(self.refresh_results)
        top_bar.addWidget(self.chk_fav_only)

        self.chk_show_hidden = QtWidgets.QCheckBox("Hidden")
        self.chk_show_hidden.stateChanged.connect(self.refresh_results)
        top_bar.addWidget(self.chk_show_hidden)

        self.cmb_view = QtWidgets.QComboBox()
        self.cmb_view.addItems(["List View", "Thumbnail View"])
        self.cmb_view.setCurrentIndex(0 if ui_cfg["view_mode"] == "list" else 1)
        self.cmb_view.currentIndexChanged.connect(self._on_view_mode_changed)
        top_bar.addWidget(self.cmb_view)

        self.thumb_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.thumb_slider.setRange(120, 300)
        self.thumb_slider.setValue(int(ui_cfg.get("thumb_size", 180)))
        self.thumb_slider.setFixedWidth(85)
        self.thumb_slider.setToolTip("Thumbnail size")
        self.thumb_slider.valueChanged.connect(self._on_thumb_size_changed)
        self.thumb_slider.setVisible(ui_cfg["view_mode"] == "thumbs")
        top_bar.addWidget(self.thumb_slider)

        self.chk_info_pane = QtWidgets.QCheckBox("Info Pane")
        self.chk_info_pane.setChecked(bool(ui_cfg.get("show_info_pane", True)))
        self.chk_info_pane.toggled.connect(self._on_info_pane_toggled)
        top_bar.addWidget(self.chk_info_pane)

        self.chk_hover_thumb = QtWidgets.QCheckBox("Hover Thumb")
        self.chk_hover_thumb.setToolTip("Show thumbnail on hover inside the Information Pane")
        self.chk_hover_thumb.setChecked(bool(ui_cfg.get("show_hover_thumb", True)))
        self.chk_hover_thumb.toggled.connect(self._on_hover_thumb_toggled)
        top_bar.addWidget(self.chk_hover_thumb)

        self.btn_pregen = QtWidgets.QPushButton("Pregen Thumbs")
        self.btn_pregen.setToolTip(
            "Pre-generate missing cover thumbnails for library (Shift-click: filtered items only)"
        )
        self.btn_pregen.clicked.connect(self._on_pregen_clicked)
        top_bar.addWidget(self.btn_pregen)

        self.btn_settings = QtWidgets.QPushButton("Settings")
        self.btn_settings.clicked.connect(self._open_settings)
        top_bar.addWidget(self.btn_settings)

        self.btn_rescan = QtWidgets.QPushButton("Rescan")
        self.btn_rescan.setToolTip("Incremental scan of Completed/ (Shift-click for full rebuild)")
        self.btn_rescan.clicked.connect(self._on_rescan_clicked)
        top_bar.addWidget(self.btn_rescan)

        root_layout.addLayout(top_bar)

        pill_qss = build_tag_pill_stylesheet(NS_COLORS)

        # Active Tag Chips Bar
        self.chips_container = QtWidgets.QWidget()
        self.chips_container.setStyleSheet(pill_qss)
        self.chips_layout = FlowLayout(self.chips_container, margin=2, h_spacing=4, v_spacing=4)
        self.chips_container.setVisible(False)
        root_layout.addWidget(self.chips_container)

        # 3-Column Horizontal Splitter
        self.main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root_layout.addWidget(self.main_split, stretch=1)

        # Col 1: Faceted Tag Sidebar
        left_panel = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(4)

        ns_row = QtWidgets.QHBoxLayout()
        ns_row.addWidget(QtWidgets.QLabel("Namespace:"))
        self.ns_combo = QtWidgets.QComboBox()
        self.ns_combo.addItems(["All Tags", *NS_ORDER])
        self.ns_combo.currentIndexChanged.connect(self.refresh_facets_only)
        ns_row.addWidget(self.ns_combo, stretch=1)
        left_layout.addLayout(ns_row)

        self.tag_filter_input = QtWidgets.QLineEdit()
        self.tag_filter_input.setPlaceholderText("Filter tags / artists / characters...")
        self.tag_filter_input.setClearButtonEnabled(True)
        self.tag_filter_input.textChanged.connect(self._facet_timer.start)
        left_layout.addWidget(self.tag_filter_input)

        self.facet_tree = FacetTreeWidget()
        self.facet_tree.setColumnCount(2)
        self.facet_tree.setHeaderLabels(["Tag", "Count"])
        self.facet_tree.setRootIsDecorated(False)
        self.facet_tree.setUniformRowHeights(True)
        self.facet_tree.header().setStretchLastSection(False)
        self.facet_tree.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.facet_tree.header().setSectionResizeMode(
            1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents
        )
        self.facet_tree.tag_left_clicked.connect(self.toggle_include_tag)
        self.facet_tree.tag_right_clicked.connect(self.toggle_exclude_tag)
        left_layout.addWidget(self.facet_tree, stretch=1)

        hint = QtWidgets.QLabel("Left-click: +include  |  Right-click: -exclude")
        hint.setStyleSheet("color: gray; font-size: 11px;")
        left_layout.addWidget(hint)
        self.main_split.addWidget(left_panel)

        # Col 2: Stacked List View & Thumbnail View
        self.model = ResultsTableModel()
        self.view_stack = QtWidgets.QStackedWidget()

        self.table = LibraryTableView(self._get_keys)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setMouseTracking(True)
        self.table.viewport().setMouseTracking(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(24)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(
            lambda p: self._show_item_context_menu(self.table, p)
        )
        self.table.entered.connect(self._on_item_hovered)
        self.table.clicked.connect(self._on_item_clicked)
        self.table.doubleClicked.connect(self._on_item_double_clicked)
        self.table.open_requested.connect(self._open_current_selected)
        self.table.fav_requested.connect(self.toggle_active_favorite)
        self.table.hide_requested.connect(self.toggle_active_hidden)
        self.table.selectionModel().currentRowChanged.connect(self._on_selection_changed)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Interactive)
        for col, width in enumerate((42, 390, 88, 155, 52, 52, 78, 86, 72)):
            self.table.setColumnWidth(col, width)
        self.view_stack.addWidget(self.table)

        self.thumb_view = LibraryThumbView(self._get_keys)
        self.thumb_view.setModel(self.model)
        self.thumb_view.setModelColumn(1)
        self.thumb_view.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        self.thumb_view.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        self.thumb_view.setMovement(QtWidgets.QListView.Movement.Static)
        self.thumb_view.setUniformItemSizes(True)
        self.thumb_view.setWrapping(True)
        self.thumb_view.setSpacing(6)
        self.thumb_view.setMouseTracking(True)
        self.thumb_view.viewport().setMouseTracking(True)
        self.thumb_delegate = ThumbItemDelegate(
            self.thumb_mgr, self.paths, self.libraries, self.thumb_view
        )
        self.thumb_delegate.set_card_width(int(ui_cfg.get("thumb_size", 180)))
        self.thumb_view.setItemDelegate(self.thumb_delegate)
        self.thumb_view.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumb_view.customContextMenuRequested.connect(
            lambda p: self._show_item_context_menu(self.thumb_view, p)
        )
        self.thumb_view.entered.connect(self._on_item_hovered)
        self.thumb_view.clicked.connect(self._on_item_clicked)
        self.thumb_view.doubleClicked.connect(self._on_item_double_clicked)
        self.thumb_view.open_requested.connect(self._open_current_selected)
        self.thumb_view.fav_requested.connect(self.toggle_active_favorite)
        self.thumb_view.hide_requested.connect(self.toggle_active_hidden)
        self.thumb_view.selectionModel().currentRowChanged.connect(self._on_selection_changed)
        self.view_stack.addWidget(self.thumb_view)

        self.view_stack.setCurrentIndex(0 if ui_cfg["view_mode"] == "list" else 1)
        self.main_split.addWidget(self.view_stack)

        # Col 3: Optional Right-Hand Information Pane
        self.info_panel = QtWidgets.QFrame()
        self.info_panel.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        info_layout = QtWidgets.QVBoxLayout(self.info_panel)
        info_layout.setContentsMargins(8, 8, 8, 8)
        info_layout.setSpacing(6)

        self.info_thumb_label = QtWidgets.QLabel("Hover an item to preview")
        self.info_thumb_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.info_thumb_label.setMinimumHeight(260)
        self.info_thumb_label.setMaximumHeight(360)
        self.info_thumb_label.setStyleSheet(
            "background-color: rgba(0, 0, 0, 0.22); border-radius: 6px; color: gray;"
        )
        self.info_thumb_label.setVisible(bool(ui_cfg.get("show_hover_thumb", True)))
        info_layout.addWidget(self.info_thumb_label)

        self.lbl_info_title = QtWidgets.QLabel("Hover or select a gallery")
        tf = self.lbl_info_title.font()
        tf.setBold(True)
        self.lbl_info_title.setFont(tf)
        self.lbl_info_title.setWordWrap(True)
        self.lbl_info_title.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        info_layout.addWidget(self.lbl_info_title)

        self.lbl_info_jp = QtWidgets.QLabel("")
        self.lbl_info_jp.setWordWrap(True)
        self.lbl_info_jp.setStyleSheet("color: gray; font-size: 11px;")
        self.lbl_info_jp.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        info_layout.addWidget(self.lbl_info_jp)

        self.lbl_info_meta = QtWidgets.QLabel("")
        self.lbl_info_meta.setWordWrap(True)
        self.lbl_info_meta.setStyleSheet("font-size: 11px;")
        self.lbl_info_meta.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        info_layout.addWidget(self.lbl_info_meta)

        self.lbl_info_links = QtWidgets.QLabel("")
        self.lbl_info_links.setOpenExternalLinks(True)
        self.lbl_info_links.setWordWrap(True)
        self.lbl_info_links.setStyleSheet("font-size: 11px;")
        info_layout.addWidget(self.lbl_info_links)

        act_row1 = QtWidgets.QHBoxLayout()
        self.btn_info_open = QtWidgets.QPushButton("Open Viewer")
        self.btn_info_open.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_open.clicked.connect(
            lambda: self._info_item and self.open_gallery_item(self._info_item)
        )
        self.btn_info_ext = QtWidgets.QPushButton("External")
        self.btn_info_ext.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_ext.clicked.connect(
            lambda: self._info_item and self.open_externally(self._info_item)
        )
        self.btn_info_dir = QtWidgets.QPushButton("Folder")
        self.btn_info_dir.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_dir.clicked.connect(
            lambda: self._info_item and self.reveal_item(self._info_item)
        )
        for b in (self.btn_info_open, self.btn_info_ext, self.btn_info_dir):
            b.setEnabled(False)
            act_row1.addWidget(b)
        info_layout.addLayout(act_row1)

        act_row2 = QtWidgets.QHBoxLayout()
        self.btn_info_fav = QtWidgets.QPushButton("★ Favorite")
        self.btn_info_fav.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_fav.setCheckable(True)
        self.btn_info_fav.clicked.connect(self._toggle_info_favorite)
        self.btn_info_hide = QtWidgets.QPushButton("⊘ Hide")
        self.btn_info_hide.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_hide.setCheckable(True)
        self.btn_info_hide.clicked.connect(self._toggle_info_hidden)
        for b in (self.btn_info_fav, self.btn_info_hide):
            b.setEnabled(False)
            act_row2.addWidget(b)
        info_layout.addLayout(act_row2)

        self.info_tags_scroll = QtWidgets.QScrollArea()
        self.info_tags_scroll.setWidgetResizable(True)
        self.info_tags_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.info_tags_scroll.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.info_tags_scroll.viewport().setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.info_tags_scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        self.info_tags_widget = QtWidgets.QWidget()
        self.info_tags_widget.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.info_tags_widget.setStyleSheet("QWidget { background: transparent; }\n" + pill_qss)
        self.info_tags_layout = FlowLayout(
            self.info_tags_widget, margin=2, h_spacing=4, v_spacing=4
        )
        self.info_tags_scroll.setWidget(self.info_tags_widget)
        info_layout.addWidget(self.info_tags_scroll, stretch=1)

        self.info_panel.setVisible(bool(ui_cfg.get("show_info_pane", True)))
        self.main_split.addWidget(self.info_panel)
        self.main_split.setSizes([290, 910, 330])

        self.tabs.addTab(lib_page, "Library")
        tb = self.tabs.tabBar()
        tb.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.RightSide, None)
        tb.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.LeftSide, None)

        self.status_bar = self.statusBar()

    def _setup_shortcuts(self) -> None:
        sc_find = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+F"), self)
        sc_find.activated.connect(self._focus_search)
        sc_tag = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+T"), self)
        sc_tag.activated.connect(self._focus_tag_filter)

        quit_seq = str(self.config.get("keys", {}).get("quit_app", "Ctrl+Q") or "")
        self._sc_quit = QtGui.QShortcut(QtGui.QKeySequence(quit_seq), self)
        self._sc_quit.setContext(QtCore.Qt.ShortcutContext.ApplicationShortcut)
        self._sc_quit.activated.connect(self.close)

    # ---- Saved Browse State & Search History ----
    @staticmethod
    def _sanitize_str_list(raw: Any, max_items: int = 0) -> list[str]:
        if not isinstance(raw, (list, tuple)):
            return []
        seen: set[str] = set()
        cleaned: list[str] = []
        for entry in raw:
            if not isinstance(entry, str):
                continue
            s = entry.strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
                if max_items > 0 and len(cleaned) >= max_items:
                    break
        return cleaned

    def _existing_tags_in_db(self, tags: set[str]) -> set[str]:
        if not tags:
            return set()
        valid: set[str] = set()
        tlist = list(tags)
        for i in range(0, len(tlist), 900):
            chunk = tlist[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT DISTINCT full_tag FROM item_tags WHERE full_tag IN ({qm});",
                chunk,
            ).fetchall()
            valid.update(str(r[0]) for r in rows)
        return valid

    def _restore_browse_state(self) -> None:
        self._state_restored = True
        ui_cfg = self.config["ui"]
        dirty = False

        self._sync_category_dropdown()

        if ui_cfg.get("remember_sort", True):
            saved_sort = ui_cfg.get("last_sort")
            s_idx = self.sort_combo.findText(saved_sort) if isinstance(saved_sort, str) else -1
            self.sort_combo.blockSignals(True)
            if s_idx >= 0:
                self.sort_combo.setCurrentIndex(s_idx)
            else:
                self.sort_combo.setCurrentIndex(0)
                ui_cfg["last_sort"] = self.sort_combo.currentText()
                dirty = True
            self.sort_combo.blockSignals(False)

        if ui_cfg.get("remember_filters", True):
            saved_cat = ui_cfg.get("last_category")
            c_idx = self.cat_combo.findText(saved_cat) if isinstance(saved_cat, str) else -1
            self.cat_combo.blockSignals(True)
            if c_idx >= 0:
                self.cat_combo.setCurrentIndex(c_idx)
            else:
                self.cat_combo.setCurrentIndex(0)
                ui_cfg["last_category"] = "All Categories"
                dirty = True
            self.cat_combo.blockSignals(False)

            raw_inc = set(self._sanitize_str_list(ui_cfg.get("last_include_tags")))
            raw_exc = set(self._sanitize_str_list(ui_cfg.get("last_exclude_tags"))) - raw_inc
            valid = self._existing_tags_in_db(raw_inc | raw_exc)
            self.include_tags = raw_inc & valid
            self.exclude_tags = raw_exc & valid

            clean_inc = sorted(self.include_tags)
            clean_exc = sorted(self.exclude_tags)
            if (
                ui_cfg.get("last_include_tags") != clean_inc
                or ui_cfg.get("last_exclude_tags") != clean_exc
            ):
                ui_cfg["last_include_tags"] = clean_inc
                ui_cfg["last_exclude_tags"] = clean_exc
                dirty = True
            self._rebuild_active_chips()

        if dirty:
            self._config_save_timer.start()

    def _prune_invalid_active_filters(self) -> None:
        if not (self.include_tags or self.exclude_tags):
            return
        valid = self._existing_tags_in_db(self.include_tags | self.exclude_tags)
        new_inc = self.include_tags & valid
        new_exc = self.exclude_tags & valid
        if new_inc != self.include_tags or new_exc != self.exclude_tags:
            self.include_tags = new_inc
            self.exclude_tags = new_exc
            self._rebuild_active_chips()
            self._persist_filter_state()

    def _persist_filter_state(self) -> None:
        ui_cfg = self.config["ui"]
        if not ui_cfg.get("remember_filters", True):
            return
        ui_cfg["last_category"] = self.cat_combo.currentText()
        ui_cfg["last_include_tags"] = sorted(self.include_tags)
        ui_cfg["last_exclude_tags"] = sorted(self.exclude_tags)
        self._config_save_timer.start()

    def _on_sort_changed(self, _idx: int) -> None:
        if self.config["ui"].get("remember_sort", True):
            self.config["ui"]["last_sort"] = self.sort_combo.currentText()
            self._config_save_timer.start()
        self.refresh_results()

    def _on_category_changed(self, _idx: int) -> None:
        self._persist_filter_state()
        self.refresh_results()

    def _sync_search_completer(self) -> None:
        ui_cfg = self.config["ui"]
        cleaned = self._sanitize_str_list(ui_cfg.get("search_history"), max_items=50)
        if ui_cfg.get("search_history") != cleaned:
            ui_cfg["search_history"] = cleaned
        if ui_cfg.get("remember_search_history", False):
            self._search_history_model.setStringList(cleaned)
        else:
            self._search_history_model.setStringList([])

    def _record_search_history(self, query: str) -> None:
        ui_cfg = self.config["ui"]
        if not ui_cfg.get("remember_search_history", False):
            return
        q = query.strip()
        if not q:
            return
        hist = [
            h for h in self._sanitize_str_list(ui_cfg.get("search_history"), max_items=50) if h != q
        ]
        hist.insert(0, q)
        hist = hist[:50]
        ui_cfg["search_history"] = hist
        self._search_history_model.setStringList(hist)
        self._config_save_timer.start()

    def _on_search_submitted(self) -> None:
        self._search_timer.stop()
        self._record_search_history(self.search_input.text())
        self.refresh_results()

    def _focus_search(self) -> None:
        self.tabs.setCurrentIndex(0)
        self.search_input.setFocus()
        self.search_input.selectAll()

    def _focus_tag_filter(self) -> None:
        self.tabs.setCurrentIndex(0)
        self.tag_filter_input.setFocus()
        self.tag_filter_input.selectAll()

    # ---- View, Pregen & Settings Controls ----
    def _save_current_config(self) -> None:
        with contextlib.suppress(OSError):
            save_config(self.config_path, self.config)

    def _on_view_mode_changed(self, idx: int) -> None:
        mode = "list" if idx == 0 else "thumbs"
        self.config["ui"]["view_mode"] = mode
        self._save_current_config()
        self.view_stack.setCurrentIndex(idx)
        self.thumb_slider.setVisible(mode == "thumbs")

    def _on_thumb_size_changed(self, val: int) -> None:
        self.config["ui"]["thumb_size"] = val
        self._config_save_timer.start()
        self.thumb_delegate.set_card_width(val)
        self.thumb_view.doItemsLayout()

    def _on_info_pane_toggled(self, checked: bool) -> None:
        self.config["ui"]["show_info_pane"] = checked
        self._save_current_config()
        self.info_panel.setVisible(checked)
        if checked and self._info_item:
            self._populate_info_pane(self._info_item)

    def _on_hover_thumb_toggled(self, checked: bool) -> None:
        self.config["ui"]["show_hover_thumb"] = checked
        self._save_current_config()
        self.info_thumb_label.setVisible(checked)
        if checked and self._info_item:
            self._update_info_thumbnail(self._info_item)

    def _on_pregen_clicked(self) -> None:
        if self.pregen_thread and self.pregen_thread.isRunning():
            self.pregen_thread.cancel()
            self.btn_pregen.setEnabled(False)
            self.status_bar.showMessage("Stopping thumbnail pre-generation...")
            return

        mods = QtWidgets.QApplication.keyboardModifiers()
        filtered_only = bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)
        if filtered_only:
            items_list = [(r["id"], r["rel_path"]) for r in self.model.get_all_rows()]
        else:
            items_list = self.conn.execute("SELECT id, rel_path FROM items ORDER BY id;").fetchall()

        if not items_list:
            self.status_bar.showMessage("No items to pre-generate thumbnails for.", 5000)
            return

        self.thumb_mgr.clear_failed()
        self.btn_pregen.setText("Stop Pregen")
        self.status_bar.showMessage(
            f"Starting thumbnail pre-generation for {len(items_list):,} items..."
        )
        self.pregen_thread = ThumbPregenThread(self.paths, items_list, self.libraries)
        self.pregen_thread.progress.connect(self.status_bar.showMessage)
        self.pregen_thread.thumb_created.connect(self._on_thumb_ready)
        self.pregen_thread.finished_msg.connect(self._on_pregen_done)
        self.pregen_thread.start()

    def _on_pregen_done(self, msg: str) -> None:
        self.btn_pregen.setText("Pregen Thumbs")
        self.btn_pregen.setEnabled(True)
        self.status_bar.showMessage(msg, 12000)
        self.thumb_view.viewport().update()

    def _open_settings(self) -> None:
        old_paths = dict(self.config["paths"])
        self._sc_quit.setEnabled(False)
        try:
            dlg = SettingsDialog(self.config, self.config_path, self)
            accepted = dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted
        finally:
            self._sc_quit.setEnabled(True)

        if accepted:
            self.config = dlg.get_config()
            ui_cfg = self.config["ui"]
            if ui_cfg.get("remember_sort", True):
                ui_cfg["last_sort"] = self.sort_combo.currentText()
            if ui_cfg.get("remember_filters", True):
                ui_cfg["last_category"] = self.cat_combo.currentText()
                ui_cfg["last_include_tags"] = sorted(self.include_tags)
                ui_cfg["last_exclude_tags"] = sorted(self.exclude_tags)

            quit_seq = str(self.config.get("keys", {}).get("quit_app", "Ctrl+Q") or "")
            self._sc_quit.setKey(QtGui.QKeySequence(quit_seq))
            self._sync_search_completer()
            self._save_current_config()

            for v in list(self._viewer_tabs.values()):
                v.settings = self.config
            for w in list(self._viewer_windows.values()):
                w.viewer.settings = self.config
            if self.config["paths"] != old_paths:
                self.status_bar.showMessage(
                    f"Saved to {self.config_path}. Restart pandashelf to apply changed paths.",
                    10000,
                )
            else:
                self.status_bar.showMessage(f"Settings saved to {self.config_path}.", 5000)

    # ---- Rescanning ----
    def _on_rescan_clicked(self) -> None:
        mods = QtWidgets.QApplication.keyboardModifiers()
        force = bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)
        self.start_rescan(force_full=force)

    def start_rescan(self, force_full: bool = False) -> None:
        if self.indexer and self.indexer.isRunning():
            return
        self.btn_rescan.setEnabled(False)
        self.status_bar.showMessage("Starting library scan...")
        self.indexer = IndexerThread(self.paths, self.config, force_full=force_full)
        self.indexer.progress.connect(self.status_bar.showMessage)
        self.indexer.finished_ok.connect(self._on_rescan_done)
        self.indexer.failed.connect(self._on_rescan_failed)
        self.indexer.start()

    def _on_rescan_done(self, msg: str) -> None:
        self.btn_rescan.setEnabled(True)
        self.thumb_mgr.clear_failed()
        if not self._state_restored:
            self._restore_browse_state()
        else:
            self._prune_invalid_active_filters()
        self.refresh_results()
        self.status_bar.showMessage(msg, 12000)

    def _on_rescan_failed(self, err: str) -> None:
        self.btn_rescan.setEnabled(True)
        self.status_bar.showMessage(f"Scan failed: {err}")
        QtWidgets.QMessageBox.warning(self, "Scan Error", err)

    # ---- Tag Filters ----
    def _refresh_after_tag_change(self) -> None:
        self._persist_filter_state()
        self._rebuild_active_chips()
        self.refresh_results()
        if self._info_item and self.info_panel.isVisible():
            self._populate_info_pane(self._info_item)

    def toggle_include_tag(self, full_tag: str) -> None:
        if full_tag in self.include_tags:
            self.include_tags.remove(full_tag)
        else:
            self.exclude_tags.discard(full_tag)
            self.include_tags.add(full_tag)
        self._refresh_after_tag_change()

    def toggle_exclude_tag(self, full_tag: str) -> None:
        if full_tag in self.exclude_tags:
            self.exclude_tags.remove(full_tag)
        else:
            self.include_tags.discard(full_tag)
            self.exclude_tags.add(full_tag)
        self._refresh_after_tag_change()

    def clear_all_tags(self) -> None:
        self.include_tags.clear()
        self.exclude_tags.clear()
        self._refresh_after_tag_change()

    def _clear_layout(self, layout: QtWidgets.QLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _rebuild_active_chips(self) -> None:
        self._clear_layout(self.chips_layout)
        has_any = bool(self.include_tags or self.exclude_tags)
        self.chips_container.setVisible(has_any)
        if not has_any:
            return
        self.chips_container.setUpdatesEnabled(False)
        for tag in sorted(self.include_tags):
            btn = TagPillButton(f"+ {tag}  ×", tag, state="chip_inc")
            btn.left_clicked.connect(self.toggle_include_tag)
            btn.right_clicked.connect(self.toggle_exclude_tag)
            self.chips_layout.addWidget(btn)
        for tag in sorted(self.exclude_tags):
            btn = TagPillButton(f"- {tag}  ×", tag, state="chip_exc")
            btn.left_clicked.connect(self.toggle_exclude_tag)
            btn.right_clicked.connect(self.toggle_include_tag)
            self.chips_layout.addWidget(btn)
        clr = QtWidgets.QPushButton("Clear Tags")
        clr.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        clr.setStyleSheet("padding: 2px 8px; font-size: 11px;")
        clr.clicked.connect(self.clear_all_tags)
        self.chips_layout.addWidget(clr)
        self.chips_container.setUpdatesEnabled(True)

    # ---- Querying & Facets ----
    def _parse_search_tokens(self, text: str) -> list[str]:
        text = text.strip()
        if not text:
            return []
        try:
            return shlex.split(text)
        except ValueError:
            return text.split()

    def _build_where(self) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not self.chk_show_hidden.isChecked():
            clauses.append("COALESCE(uf.hidden, 0) = 0")
        if self.chk_fav_only.isChecked():
            clauses.append("COALESCE(uf.favorite, 0) = 1")

        cat = self.cat_combo.currentText()
        if cat != "All Categories":
            clauses.append("i.category = ?")
            params.append(cat)

        for tag in sorted(self.include_tags):
            clauses.append(
                "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag = ?)"
            )
            params.append(tag)
        for tag in sorted(self.exclude_tags):
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag = ?)"
            )
            params.append(tag)

        for tok in self._parse_search_tokens(self.search_input.text()):
            neg = tok.startswith("-") and len(tok) > 1
            term = tok[1:] if neg else tok
            like = f"%{term.lower()}%"
            if term.lower().startswith("source:"):
                expr = "lower(i.source) LIKE ?"
                tparams: list[Any] = [f"%{term[7:].lower()}%"]
            elif term.isdigit() and len(term) <= 18:
                expr = "(i.source_id = ? OR i.gid = ? OR lower(i.title) LIKE ? OR lower(i.name) LIKE ?)"
                tparams = [term, int(term), like, like]
            elif ":" in term:
                expr = "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag LIKE ?)"
                tparams = [like]
            else:
                expr = (
                    "(lower(i.title) LIKE ? OR lower(i.alt_title) LIKE ? "
                    "OR lower(i.series) LIKE ? OR lower(i.name) LIKE ? OR EXISTS ("
                    "SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag LIKE ?))"
                )
                tparams = [like, like, like, like, like]
            clauses.append(f"NOT {expr}" if neg else expr)
            params.extend(tparams)

        return ("WHERE " + " AND ".join(clauses)) if clauses else "", params

    def refresh_results(self) -> None:
        where_sql, params = self._build_where()
        sort_map = {
            "Posted (Newest)": "i.posted DESC, i.id DESC",
            "Posted (Oldest)": "i.posted ASC, i.id ASC",
            "Rating (High)": "i.rating DESC, i.posted DESC",
            "Size (Largest)": "i.size_bytes DESC",
            "Size (Smallest)": "i.size_bytes ASC",
            "Title (A-Z)": "lower(COALESCE(NULLIF(i.title, ''), i.name)) ASC",
            "Random": "RANDOM()",
        }
        order_sql = sort_map.get(self.sort_combo.currentText(), "i.posted DESC")

        sql = f"""
            SELECT i.id, i.rel_path, i.name, i.is_dir, i.size_bytes, i.fingerprint,
                   i.source, i.source_id, i.gid, i.token,
                   i.title, i.alt_title, i.series, i.volume, i.number,
                   i.category, i.summary, i.language_iso, i.rtl, i.age_rating,
                   i.posted, i.rating, i.filecount, i.artists_text, i.urls_json,
                   COALESCE(uf.favorite, 0), COALESCE(uf.hidden, 0), COALESCE(uf.last_page, 0)
            FROM items i
            LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
            {where_sql}
            ORDER BY {order_sql}
        """
        cur = self.conn.cursor()
        raw_rows = cur.execute(sql, params).fetchall()
        cols = (
            "id",
            "rel_path",
            "name",
            "is_dir",
            "size_bytes",
            "fingerprint",
            "source",
            "source_id",
            "gid",
            "token",
            "title",
            "alt_title",
            "series",
            "volume",
            "number",
            "category",
            "summary",
            "language_iso",
            "rtl",
            "age_rating",
            "posted",
            "rating",
            "filecount",
            "artists_text",
            "urls_json",
            "favorite",
            "hidden",
            "last_page",
        )
        rows = [dict(zip(cols, r, strict=True)) for r in raw_rows]
        self.model.set_rows(rows)
        self._sync_category_dropdown()

        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _matched (id INTEGER PRIMARY KEY);")
        cur.execute("DELETE FROM _matched;")
        if rows:
            cur.executemany("INSERT INTO _matched (id) VALUES (?);", [(r["id"],) for r in rows])
        self.conn.commit()

        total_bytes = sum(r["size_bytes"] for r in rows)
        self.status_bar.showMessage(f"Showing {len(rows):,} galleries ({fmt_bytes(total_bytes)})")

        if rows and self._info_item is None:
            self._populate_info_pane(rows[0])
        elif not rows:
            self._populate_info_pane(None)

        self.refresh_facets_only()

    def _sync_category_dropdown(self) -> None:
        cats = [
            r[0]
            for r in self.conn.execute(
                "SELECT DISTINCT category FROM items WHERE category IS NOT NULL AND category != '' ORDER BY category COLLATE NOCASE;"
            )
        ]
        desired = ["All Categories", *cats]
        current_items = [self.cat_combo.itemText(i) for i in range(self.cat_combo.count())]
        if desired == current_items:
            return
        cur_sel = self.cat_combo.currentText()
        self.cat_combo.blockSignals(True)
        self.cat_combo.clear()
        self.cat_combo.addItems(desired)
        idx = self.cat_combo.findText(cur_sel)
        self.cat_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.cat_combo.blockSignals(False)
        if idx < 0 and cur_sel != "All Categories":
            self._persist_filter_state()

    def refresh_facets_only(self) -> None:
        ns = self.ns_combo.currentText()
        q = self.tag_filter_input.text().strip().lower()
        f_clauses: list[str] = []
        f_params: list[str] = []
        if ns != "All Tags":
            f_clauses.append("it.ns = ?")
            f_params.append(ns)
        if q:
            f_clauses.append("it.full_tag LIKE ?")
            f_params.append(f"%{q}%")
        f_where = ("WHERE " + " AND ".join(f_clauses)) if f_clauses else ""

        cur = self.conn.cursor()
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _matched (id INTEGER PRIMARY KEY);")
        facet_rows = cur.execute(
            f"""
            SELECT it.full_tag, it.tag, COUNT(*) AS cnt
            FROM item_tags it
            JOIN _matched m ON m.id = it.item_id
            {f_where}
            GROUP BY it.full_tag
            ORDER BY cnt DESC, it.full_tag ASC
            LIMIT 500
            """,
            f_params,
        ).fetchall()

        self.facet_tree.setUpdatesEnabled(False)
        self.facet_tree.clear()
        show_short = ns != "All Tags"
        for full_tag, short_tag, cnt in facet_rows:
            display = short_tag if show_short else full_tag
            prefix, color = "", None
            if full_tag in self.include_tags:
                prefix, color = "+ ", QtGui.QColor(70, 195, 115)
            elif full_tag in self.exclude_tags:
                prefix, color = "- ", QtGui.QColor(230, 90, 90)
            it = QtWidgets.QTreeWidgetItem([prefix + display, f"{cnt:,}"])
            it.setData(0, QtCore.Qt.ItemDataRole.UserRole, full_tag)
            it.setTextAlignment(
                1, int(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
            )
            it.setToolTip(0, full_tag)
            if color:
                it.setForeground(0, color)
                it.setForeground(1, color)
            self.facet_tree.addTopLevelItem(it)
        self.facet_tree.setUpdatesEnabled(True)

    # ---- Hover, Selection & Info Pane ----
    def _active_view(self) -> LibraryTableView | LibraryThumbView:
        return self.table if self.view_stack.currentIndex() == 0 else self.thumb_view

    def _on_item_hovered(self, index: QtCore.QModelIndex) -> None:
        if not index.isValid() or not self.info_panel.isVisible():
            return
        row = self.model.get_row(index.row())
        if row and (self._info_item is None or self._info_item["rel_path"] != row["rel_path"]):
            self._pending_hover_item = row
            self._hover_timer.start()

    def _apply_pending_hover(self) -> None:
        item = self._pending_hover_item
        self._pending_hover_item = None
        if item and (self._info_item is None or self._info_item["rel_path"] != item["rel_path"]):
            self._populate_info_pane(item)

    def _on_selection_changed(self, current: QtCore.QModelIndex, _prev) -> None:
        if current.isValid() and self.info_panel.isVisible():
            row = self.model.get_row(current.row())
            if row and (self._info_item is None or self._info_item["rel_path"] != row["rel_path"]):
                self._hover_timer.stop()
                self._pending_hover_item = None
                self._populate_info_pane(row)

    def _on_item_clicked(self, index: QtCore.QModelIndex) -> None:
        if (
            not index.isValid()
            or not self.config["ui"].get("single_click_open", True)
            or QtWidgets.QApplication.keyboardModifiers() != QtCore.Qt.KeyboardModifier.NoModifier
        ):
            return
        row = self.model.get_row(index.row())
        if row:
            self.open_gallery_item(row)

    def _on_item_double_clicked(self, index: QtCore.QModelIndex) -> None:
        if not index.isValid() or self.config["ui"].get("single_click_open", True):
            return
        row = self.model.get_row(index.row())
        if row:
            self.open_gallery_item(row)

    def _open_current_selected(self) -> None:
        idx = self._active_view().currentIndex()
        if idx.isValid():
            row = self.model.get_row(idx.row())
            if row:
                self.open_gallery_item(row)

    def _on_thumb_ready(self, _item_id: int, rel_path: str) -> None:
        self._pending_thumb_updates.add(rel_path)
        if not self._thumb_update_timer.isActive():
            self._thumb_update_timer.start()

    def _flush_thumb_updates(self) -> None:
        if not self._pending_thumb_updates:
            return
        batch = list(self._pending_thumb_updates)
        self._pending_thumb_updates.clear()
        info_rel = self._info_item["rel_path"] if self._info_item else None
        for rel in batch:
            self.model.notify_thumb_updated(rel)
            if info_rel == rel and self.chk_hover_thumb.isChecked():
                self._update_info_thumbnail(self._info_item)

    def _update_info_thumbnail(self, item: dict[str, Any]) -> None:
        if not self.chk_hover_thumb.isChecked():
            return
        abs_p = self._abs_item_path(item["rel_path"])
        pix = self.thumb_mgr.get_pixmap(item["id"], item["rel_path"], abs_p)
        if pix and not pix.isNull():
            target = QtCore.QSize(max(180, self.info_thumb_label.width() - 8), 340)
            scaled = pix.scaled(
                target,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            self.info_thumb_label.setPixmap(scaled)
            self.info_thumb_label.setText("")
        else:
            self.info_thumb_label.setPixmap(QtGui.QPixmap())
            self.info_thumb_label.setText("Loading preview...")

    def _populate_info_pane(self, item: dict[str, Any] | None) -> None:
        self._info_item = item
        self._clear_layout(self.info_tags_layout)

        btns = (
            self.btn_info_open,
            self.btn_info_ext,
            self.btn_info_dir,
            self.btn_info_fav,
            self.btn_info_hide,
        )
        if not item:
            self.info_thumb_label.setPixmap(QtGui.QPixmap())
            self.info_thumb_label.setText("No gallery selected")
            self.lbl_info_title.setText("No gallery selected")
            self.lbl_info_jp.setText("")
            self.lbl_info_meta.setText("")
            self.lbl_info_links.setText("")
            for b in btns:
                b.setEnabled(False)
            self.btn_info_fav.setChecked(False)
            self.btn_info_hide.setChecked(False)
            return

        for b in btns:
            b.setEnabled(True)
        self.btn_info_fav.setChecked(bool(item["favorite"]))
        self.btn_info_hide.setChecked(bool(item["hidden"]))

        if self.info_panel.isVisible() and self.chk_hover_thumb.isChecked():
            self._update_info_thumbnail(item)

        title = item["title"] or item["name"]
        self.lbl_info_title.setText(title)
        alt = item.get("alt_title") or ""
        self.lbl_info_jp.setText(alt if alt and alt != title else "")
        self.lbl_info_jp.setVisible(bool(alt and alt != title))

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
        self.lbl_info_meta.setText("  •  ".join(meta) + footer)

        urls: list[str] = []
        with contextlib.suppress(Exception):
            parsed_u = json.loads(item.get("urls_json") or "[]")
            if isinstance(parsed_u, list):
                urls = [str(u) for u in parsed_u if u]
        if urls:
            self.lbl_info_links.setText(_format_urls_html(urls))
            self.lbl_info_links.setVisible(True)
        else:
            self.lbl_info_links.setText("")
            self.lbl_info_links.setVisible(False)

        tags = self.conn.execute(
            "SELECT ns, tag, full_tag FROM item_tags WHERE item_id = ?;", (item["id"],)
        ).fetchall()
        ns_rank = {ns: idx for idx, ns in enumerate(NS_ORDER)}
        tags.sort(key=lambda t: (ns_rank.get(t[0], 99), t[2]))

        self.info_tags_widget.setUpdatesEnabled(False)
        for ns, _val, full_tag in tags:
            label = full_tag
            state = ""
            if full_tag in self.include_tags:
                label, state = f"+ {full_tag}", "inc"
            elif full_tag in self.exclude_tags:
                label, state = f"- {full_tag}", "exc"
            pill = TagPillButton(label, full_tag, ns=ns, state=state)
            pill.setToolTip("Left-click: include tag | Right-click: exclude tag")
            pill.left_clicked.connect(self.toggle_include_tag)
            pill.right_clicked.connect(self.toggle_exclude_tag)
            self.info_tags_layout.addWidget(pill)
        self.info_tags_widget.setUpdatesEnabled(True)

    # ---- Opening Viewers ----
    def open_gallery_item(self, item: dict[str, Any], mode_override: str | None = None) -> None:
        if self.search_input.text().strip():
            self._record_search_history(self.search_input.text())
        mode = mode_override or self.config["ui"].get("open_mode", "tab")
        rel = item["rel_path"]
        abs_p = self._abs_item_path(rel)
        if not os.path.exists(abs_p):
            QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{abs_p}")
            return

        frow = self.conn.execute(
            "SELECT favorite, hidden, last_page FROM user_flags WHERE rel_path = ?;", (rel,)
        ).fetchone()
        item_copy = dict(item)
        if frow:
            item_copy["favorite"], item_copy["hidden"], item_copy["last_page"] = frow

        if mode == "tab":
            if rel in self._viewer_tabs:
                idx = self.tabs.indexOf(self._viewer_tabs[rel])
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
                    self._viewer_tabs[rel].setFocus()
                    return
            viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=True)
            viewer.flags_changed.connect(self._on_viewer_flags_changed)
            viewer.last_page_changed.connect(self._on_last_page_changed)
            viewer.pop_out_requested.connect(self._pop_out_viewer_tab)
            viewer.fullscreen_requested.connect(self._toggle_tab_fullscreen)
            viewer.close_requested.connect(lambda v=viewer: self._close_viewer_widget(v))

            label = item_copy["title"] or item_copy["name"]
            short = (label[:28] + "…") if len(label) > 29 else label
            tab_idx = self.tabs.addTab(viewer, short)
            self.tabs.setTabToolTip(tab_idx, label)
            self._viewer_tabs[rel] = viewer
            self.tabs.setCurrentIndex(tab_idx)
            viewer.setFocus()
            return

        if rel in self._viewer_windows:
            w = self._viewer_windows[rel]
            w.showNormal()
            w.raise_()
            w.activateWindow()
            return
        viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=False)
        viewer.flags_changed.connect(self._on_viewer_flags_changed)
        viewer.last_page_changed.connect(self._on_last_page_changed)
        win = ViewerWindow(viewer)
        win.closed.connect(self._on_viewer_window_closed)
        self._viewer_windows[rel] = win
        win.show()
        viewer.setFocus()

    def _pop_out_viewer_tab(self, viewer: ViewerWidget) -> None:
        rel = viewer.item["rel_path"]
        idx = self.tabs.indexOf(viewer)
        if idx > 0:
            if self._tab_fullscreen_active:
                self._toggle_tab_fullscreen()
            self.tabs.removeTab(idx)
        self._viewer_tabs.pop(rel, None)
        with contextlib.suppress(Exception):
            viewer.fullscreen_requested.disconnect(self._toggle_tab_fullscreen)
        with contextlib.suppress(Exception):
            viewer.pop_out_requested.disconnect(self._pop_out_viewer_tab)
        with contextlib.suppress(Exception):
            viewer.close_requested.disconnect()
        win = ViewerWindow(viewer)
        win.closed.connect(self._on_viewer_window_closed)
        self._viewer_windows[rel] = win
        win.show()
        viewer.setFocus()

    def _close_viewer_widget(self, viewer: ViewerWidget) -> None:
        idx = self.tabs.indexOf(viewer)
        if idx > 0:
            self._close_tab(idx)

    def _close_tab(self, index: int) -> None:
        if index <= 0:
            return
        w = self.tabs.widget(index)
        if isinstance(w, ViewerWidget):
            self._viewer_tabs.pop(w.item["rel_path"], None)
            w.cleanup()
        self.tabs.removeTab(index)
        if w is not None:
            w.deleteLater()
        if self._tab_fullscreen_active and self.tabs.currentIndex() == 0:
            self._toggle_tab_fullscreen()

    def _on_tab_bar_clicked(self, index: int) -> None:
        if (
            index > 0
            and QtWidgets.QApplication.mouseButtons() == QtCore.Qt.MouseButton.MiddleButton
        ):
            self._close_tab(index)

    def _on_tab_changed(self, index: int) -> None:
        if index == 0 and self._tab_fullscreen_active:
            self._toggle_tab_fullscreen()
            return
        w = self.tabs.widget(index)
        if isinstance(w, ViewerWidget):
            w.set_fullscreen_state(self._tab_fullscreen_active)
            w.setFocus()

    def _on_viewer_window_closed(self, rel_path: str) -> None:
        self._viewer_windows.pop(rel_path, None)

    def _toggle_tab_fullscreen(self) -> None:
        cur_w = self.tabs.currentWidget()
        if self.isFullScreen():
            self._tab_fullscreen_active = False
            self.tabs.tabBar().setVisible(True)
            self.status_bar.setVisible(True)
            for v in self._viewer_tabs.values():
                v.set_fullscreen_state(False)
            self.showNormal()
        else:
            self._tab_fullscreen_active = True
            self.tabs.tabBar().setVisible(False)
            self.status_bar.setVisible(False)
            if isinstance(cur_w, ViewerWidget):
                cur_w.set_fullscreen_state(True)
            self.showFullScreen()

    def keyPressEvent(self, event) -> None:
        if event.key() == QtCore.Qt.Key.Key_Escape and self.isFullScreen():
            self._toggle_tab_fullscreen()
            return
        super().keyPressEvent(event)

    # ---- Flags & Last-Read Persistence ----
    def _persist_flags(self, rel_path: str, fav: int, hid: int) -> None:
        fp_row = self.conn.execute(
            "SELECT fingerprint FROM items WHERE rel_path = ?;", (rel_path,)
        ).fetchone()
        fp = fp_row[0] if fp_row and fp_row[0] else ""
        self.conn.execute(
            """
            INSERT INTO user_flags (rel_path, favorite, hidden, fingerprint)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                favorite = excluded.favorite,
                hidden = excluded.hidden,
                fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_flags.fingerprint)
            """,
            (rel_path, int(fav), int(hid), fp),
        )
        self.conn.commit()

        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            self.model.update_row_flags(row_idx, int(fav), int(hid))

        if self._info_item and self._info_item["rel_path"] == rel_path:
            self._info_item["favorite"] = int(fav)
            self._info_item["hidden"] = int(hid)
            self.btn_info_fav.setChecked(bool(fav))
            self.btn_info_hide.setChecked(bool(hid))

        if rel_path in self._viewer_tabs:
            self._viewer_tabs[rel_path].sync_flags_ui(int(fav), int(hid))
        if rel_path in self._viewer_windows:
            self._viewer_windows[rel_path].viewer.sync_flags_ui(int(fav), int(hid))

        if (hid == 1 and not self.chk_show_hidden.isChecked()) or (
            fav == 0 and self.chk_fav_only.isChecked()
        ):
            self.refresh_results()

    def _on_viewer_flags_changed(self, rel_path: str, fav: int, hid: int) -> None:
        self._persist_flags(rel_path, fav, hid)

    def _on_last_page_changed(self, rel_path: str, page_idx: int) -> None:
        self._pending_last_pages[rel_path] = int(page_idx)
        self._last_page_timer.start()
        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            row = self.model.get_row(row_idx)
            if row:
                row["last_page"] = int(page_idx)

    def _flush_last_pages(self) -> None:
        if not self._pending_last_pages:
            return
        batch = list(self._pending_last_pages.items())
        self._pending_last_pages.clear()
        self.conn.executemany(
            """
            INSERT INTO user_flags (rel_path, last_page, fingerprint)
            VALUES (?, ?, COALESCE((SELECT fingerprint FROM items WHERE rel_path = ?), ''))
            ON CONFLICT(rel_path) DO UPDATE SET
                last_page = excluded.last_page,
                fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_flags.fingerprint)
            """,
            [(rel, page, rel) for rel, page in batch],
        )
        self.conn.commit()

    def _toggle_info_favorite(self) -> None:
        if self._info_item:
            self._persist_flags(
                self._info_item["rel_path"],
                0 if self._info_item["favorite"] else 1,
                int(self._info_item["hidden"]),
            )

    def _toggle_info_hidden(self) -> None:
        if self._info_item:
            self._persist_flags(
                self._info_item["rel_path"],
                int(self._info_item["favorite"]),
                0 if self._info_item["hidden"] else 1,
            )

    def toggle_active_favorite(self) -> None:
        idx = self._active_view().currentIndex()
        row = self.model.get_row(idx.row()) if idx.isValid() else self._info_item
        if row:
            self._persist_flags(row["rel_path"], 0 if row["favorite"] else 1, int(row["hidden"]))

    def toggle_active_hidden(self) -> None:
        idx = self._active_view().currentIndex()
        row = self.model.get_row(idx.row()) if idx.isValid() else self._info_item
        if row:
            self._persist_flags(row["rel_path"], int(row["favorite"]), 0 if row["hidden"] else 1)

    # ---- External Actions & Context Menu ----
    def open_externally(self, item: dict[str, Any]) -> None:
        path = self._abs_item_path(item["rel_path"])
        if not os.path.exists(path):
            QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{path}")
            return
        if not open_with_system(path):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def reveal_item(self, item: dict[str, Any]) -> None:
        path = self._abs_item_path(item["rel_path"])
        if not os.path.exists(path):
            QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{path}")
            return
        if not reveal_in_folder(path):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(os.path.dirname(path)))

    def _show_item_context_menu(self, view: LibraryTableView | LibraryThumbView, pos) -> None:
        index = view.indexAt(pos)
        if not index.isValid():
            return
        row = self.model.get_row(index.row())
        if not row:
            return
        if self._info_item is None or self._info_item["rel_path"] != row["rel_path"]:
            self._populate_info_pane(row)

        menu = QtWidgets.QMenu(self)
        act_tab = menu.addAction("Open in Tab")
        act_win = menu.addAction("Open in Separate Window")
        menu.addSeparator()
        act_ext = menu.addAction("Open Externally (Default App)")
        act_reveal = menu.addAction("Show in Folder")
        act_copy = menu.addAction("Copy Full Path")
        menu.addSeparator()
        keys = self._get_keys()
        fav_k = keys.get("toggle_fav") or ""
        hide_k = keys.get("toggle_hide") or ""
        fav_hint = f" ({fav_k})" if fav_k else ""
        hide_hint = f" ({hide_k})" if hide_k else ""
        act_fav = menu.addAction(
            f"Unmark Favorite{fav_hint}" if row["favorite"] else f"Mark Favorite{fav_hint}"
        )
        act_hide = menu.addAction(f"Unhide{hide_hint}" if row["hidden"] else f"Hide{hide_hint}")

        quick_tags = self.conn.execute(
            "SELECT full_tag FROM item_tags WHERE item_id = ? AND ns IN ('artist', 'character', 'parody') ORDER BY ns, tag;",
            (row["id"],),
        ).fetchall()
        quick_map: dict[QtGui.QAction, str] = {}
        if quick_tags:
            menu.addSeparator()
            sub = menu.addMenu("Filter by Tag...")
            for (ft,) in quick_tags[:25]:
                a = sub.addAction(f"+ {ft}")
                quick_map[a] = ft

        chosen = menu.exec(view.viewport().mapToGlobal(pos))
        if not chosen:
            return
        if chosen == act_tab:
            self.open_gallery_item(row, mode_override="tab")
        elif chosen == act_win:
            self.open_gallery_item(row, mode_override="window")
        elif chosen == act_ext:
            self.open_externally(row)
        elif chosen == act_reveal:
            self.reveal_item(row)
        elif chosen == act_copy:
            QtWidgets.QApplication.clipboard().setText(self._abs_item_path(row["rel_path"]))
        elif chosen == act_fav:
            self._persist_flags(row["rel_path"], 0 if row["favorite"] else 1, int(row["hidden"]))
        elif chosen == act_hide:
            self._persist_flags(row["rel_path"], int(row["favorite"]), 0 if row["hidden"] else 1)
        elif chosen in quick_map:
            self.toggle_include_tag(quick_map[chosen])

    def closeEvent(self, event) -> None:
        if self.pregen_thread and self.pregen_thread.isRunning():
            self.pregen_thread.cancel()
            self.pregen_thread.wait(2000)
        for w in list(self._viewer_windows.values()):
            w.close()
        for v in list(self._viewer_tabs.values()):
            v.cleanup()
        if self.indexer and self.indexer.isRunning():
            self.indexer.cancel()
            self.indexer.wait(2000)
        self.thumb_mgr.shutdown()
        for timer in (
            self._search_timer,
            self._facet_timer,
            self._hover_timer,
            self._thumb_update_timer,
            self._last_page_timer,
        ):
            timer.stop()
        if self._config_save_timer.isActive():
            self._config_save_timer.stop()
            self._save_current_config()
        self._flush_last_pages()
        self.conn.close()
        super().closeEvent(event)
