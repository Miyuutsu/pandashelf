"""Main application window hosting the Library browser tab, Info Pane, and Viewer tabs/windows."""

import contextlib
import html
import json
import os
import shlex
import shutil
import tempfile
import time
from collections import OrderedDict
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
from modules.database import init_local_db, sync_libraries_table
from modules.indexer import IndexerThread
from modules.metadata_dialogs import (
    EditMetadataDialog,
    MatchMetadataDialog,
    get_local_library_external_providers,
)
from modules.qt_compat import QtCore, QtGui, QtWidgets
from modules.remote_client import RemoteClient, RemoteClientError
from modules.remote_source import RemoteGallerySource
from modules.server_store import (
    create_favorite_folder,
    delete_favorite_folder,
    list_favorite_folders,
    rename_favorite_folder,
    set_user_flag,
)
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

_REMOTE_SORT_MAP = {
    "Posted (Newest)": "posted_desc",
    "Posted (Oldest)": "posted_asc",
    "Recently Added": "added_desc",
    "Rating (High)": "rating_desc",
    "Size (Largest)": "size_desc",
    "Size (Smallest)": "size_asc",
    "Title (A-Z)": "title_asc",
    "Title (Z-A)": "title_desc",
    "Most Pages": "pages_desc",
    "Random": "random",
}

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
        sync_libraries_table(self.conn, self.libraries)

        self.thumb_mgr = ThumbnailManager(self.paths.thumb_cache_dir)
        self.thumb_mgr.thumb_ready.connect(self._on_thumb_ready)

        self.include_tags: set[str] = set()
        self.exclude_tags: set[str] = set()
        self.indexer: IndexerThread | None = None
        self.pregen_thread: ThumbPregenThread | None = None
        self._info_item: dict[str, Any] | None = None
        self._fav_folders: list[dict[str, Any]] = []
        self._fav_total: int = 0
        self._fav_unsorted: int = 0
        self._selected_fav_folder_id: int | None = None
        self._viewer_tabs: dict[str, ViewerWidget] = {}
        self._viewer_windows: dict[str, ViewerWindow] = {}
        self._tab_fullscreen_active = False
        self._state_restored = False

        # Unified Local / Remote pagination & infinite-scroll state
        ui_cfg = self.config["ui"]
        saved_paging = str(ui_cfg.get("browse_paging", "infinite")).strip().lower()
        self._paging_mode: str = "paged" if saved_paging == "paged" else "infinite"
        saved_ps = int(ui_cfg.get("page_size", 48) or 48)
        self._page_size: int = saved_ps if saved_ps in (24, 48, 72, 96) else 48
        self._current_page: int = 1
        self._total_items: int = 0
        self._local_all_rows: list[dict[str, Any]] = []
        self._local_total_bytes: int = 0

        # Deluge-style Local / Thin Client mode state
        self.client_mode: str = "local"
        self.remote_client: RemoteClient | None = None
        self._remote_libraries: list[dict[str, Any]] = []
        self._library_slug_by_id: dict[int, str] = {}
        self._remote_detail_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._remote_offset: int = 0
        self._remote_infinite_batch: int = 72
        self._remote_total: int = 0
        self._remote_loaded_ids: set[int] = set()
        self._remote_has_more: bool = False
        self._remote_loading_more: bool = False
        self._remote_tmp_dir: str | None = None
        self._pending_remote_pages: dict[int, tuple[int, int]] = {}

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

        desired_mode = str(self.config.get("client", {}).get("mode") or "local").strip().lower()
        if desired_mode == "remote":
            self._apply_client_mode("remote", initial=True)
        else:
            self._apply_client_mode("local", initial=True)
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
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self._on_search_submitted)
        self._search_history_model = QtCore.QStringListModel(self)
        self._search_completer = QtWidgets.QCompleter(self._search_history_model, self)
        self._search_completer.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
        self._search_completer.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
        self.search_input.setCompleter(self._search_completer)
        top_bar.addWidget(self.search_input, stretch=4)

        self.lib_combo = QtWidgets.QComboBox()
        self.lib_combo.addItem("All Libraries", None)
        self.lib_combo.setToolTip("Filter by library")
        self.lib_combo.currentIndexChanged.connect(self._on_library_changed)
        self.lib_combo.setVisible(False)
        top_bar.addWidget(self.lib_combo)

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
        self.sort_combo.addItems(list(_REMOTE_SORT_MAP.keys()))
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        top_bar.addWidget(self.sort_combo)

        self.chk_fav_only = QtWidgets.QCheckBox("★ Favs")
        self.chk_fav_only.stateChanged.connect(self._on_fav_only_toggled)
        top_bar.addWidget(self.chk_fav_only)

        self.fav_folder_combo = QtWidgets.QComboBox()
        self.fav_folder_combo.setToolTip("Filter favorites by folder (or manage folders)")
        self.fav_folder_combo.currentIndexChanged.connect(self._on_fav_folder_changed)
        self.fav_folder_combo.setVisible(False)
        top_bar.addWidget(self.fav_folder_combo)

        self.chk_continue = QtWidgets.QCheckBox("Continue")
        self.chk_continue.setToolTip("Show items currently in progress (Continue Reading)")
        self.chk_continue.stateChanged.connect(self._on_filter_toggled)
        top_bar.addWidget(self.chk_continue)

        self.chk_show_hidden = QtWidgets.QCheckBox("Hidden")
        self.chk_show_hidden.stateChanged.connect(self._on_filter_toggled)
        top_bar.addWidget(self.chk_show_hidden)

        self.cmb_view = QtWidgets.QComboBox()
        self.cmb_view.addItems(["List View", "Thumbnail View"])
        self.cmb_view.setCurrentIndex(0 if ui_cfg["view_mode"] == "list" else 1)
        self.cmb_view.currentIndexChanged.connect(self._on_view_mode_changed)
        top_bar.addWidget(self.cmb_view)

        self.cmb_paging = QtWidgets.QComboBox()
        self.cmb_paging.addItem("Infinite", "infinite")
        self.cmb_paging.addItem("Pages", "paged")
        self.cmb_paging.setToolTip("Switch between Infinite Scroll and Paginated browsing")
        self.cmb_paging.setCurrentIndex(1 if self._paging_mode == "paged" else 0)
        self.cmb_paging.currentIndexChanged.connect(self._on_paging_mode_changed)
        top_bar.addWidget(self.cmb_paging)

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

        self.btn_mode = QtWidgets.QPushButton("Mode: Local")
        self.btn_mode.setToolTip(
            "Switch between Local Mode and Thin Client Mode (Connection Settings)"
        )
        self.btn_mode.clicked.connect(self._open_connection_settings)
        top_bar.addWidget(self.btn_mode)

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
        self.table.verticalScrollBar().valueChanged.connect(self._check_remote_infinite_scroll)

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
        self.thumb_view.verticalScrollBar().valueChanged.connect(self._check_remote_infinite_scroll)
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
        self.btn_info_fav = QtWidgets.QPushButton("☆ Favorite")
        self.btn_info_fav.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_fav.setCheckable(True)
        self.btn_info_fav.setToolTip("Left-click: favorite | Right-click: choose folder")
        self.btn_info_fav.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_info_fav.customContextMenuRequested.connect(self._on_info_fav_context_menu)
        self.btn_info_fav.clicked.connect(self._toggle_info_favorite)
        self.btn_info_hide = QtWidgets.QPushButton("⊘ Hide")
        self.btn_info_hide.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_hide.setCheckable(True)
        self.btn_info_hide.clicked.connect(self._toggle_info_hidden)
        for b in (self.btn_info_fav, self.btn_info_hide):
            b.setEnabled(False)
            act_row2.addWidget(b)
        info_layout.addLayout(act_row2)

        act_row3 = QtWidgets.QHBoxLayout()
        self.btn_info_edit = QtWidgets.QPushButton("Edit Metadata")
        self.btn_info_edit.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_edit.setEnabled(False)
        self.btn_info_edit.clicked.connect(
            lambda: self._info_item and self._open_edit_metadata(self._info_item)
        )
        self.btn_info_match = QtWidgets.QPushButton("Match Metadata")
        self.btn_info_match.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.btn_info_match.setVisible(False)
        self.btn_info_match.clicked.connect(
            lambda: self._info_item and self._open_match_metadata(self._info_item)
        )
        act_row3.addWidget(self.btn_info_edit)
        act_row3.addWidget(self.btn_info_match)
        info_layout.addLayout(act_row3)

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

        # Unified pagination bar (visible in Paginated mode for both Local and Remote)
        self.pager_bar = QtWidgets.QWidget()
        pb_layout = QtWidgets.QHBoxLayout(self.pager_bar)
        pb_layout.setContentsMargins(0, 2, 0, 0)
        pb_layout.setSpacing(8)
        pb_layout.addStretch(1)

        self.btn_prev_page = QtWidgets.QPushButton("« Previous")
        self.btn_prev_page.clicked.connect(self._on_prev_page)
        pb_layout.addWidget(self.btn_prev_page)

        self.ed_page_jump = QtWidgets.QLineEdit("1")
        self.ed_page_jump.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.ed_page_jump.setFixedWidth(58)
        self.ed_page_jump.setValidator(QtGui.QIntValidator(1, 999999, self))
        self.ed_page_jump.setToolTip("Enter page number and press Enter")
        self.ed_page_jump.returnPressed.connect(self._on_page_jump_submitted)
        self.ed_page_jump.editingFinished.connect(self._on_page_jump_submitted)
        pb_layout.addWidget(self.ed_page_jump)

        self.lbl_page_total = QtWidgets.QLabel("of 1")
        pb_layout.addWidget(self.lbl_page_total)

        self.btn_next_page = QtWidgets.QPushButton("Next »")
        self.btn_next_page.clicked.connect(self._on_next_page)
        pb_layout.addWidget(self.btn_next_page)

        pb_layout.addSpacing(12)
        self.cmb_page_size = QtWidgets.QComboBox()
        for ps in (24, 48, 72, 96):
            self.cmb_page_size.addItem(f"{ps} / page", ps)
        ps_idx = self.cmb_page_size.findData(self._page_size)
        self.cmb_page_size.setCurrentIndex(ps_idx if ps_idx >= 0 else 1)
        self.cmb_page_size.setToolTip("Items displayed per page")
        self.cmb_page_size.currentIndexChanged.connect(self._on_page_size_changed)
        pb_layout.addWidget(self.cmb_page_size)

        pb_layout.addStretch(1)
        self.pager_bar.setVisible(False)
        root_layout.addWidget(self.pager_bar)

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

        saved_lib = str(ui_cfg.get("last_library") or "").strip()
        if saved_lib:
            target_lid = next(
                (lid for lid, slug in self._library_slug_by_id.items() if slug == saved_lib),
                None,
            )
            self.lib_combo.blockSignals(True)
            l_idx = self.lib_combo.findData(target_lid) if target_lid is not None else -1
            if l_idx >= 0:
                self.lib_combo.setCurrentIndex(l_idx)
            else:
                self.lib_combo.setCurrentIndex(0)
                ui_cfg["last_library"] = ""
                dirty = True
            self.lib_combo.blockSignals(False)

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
            if self._is_remote():
                self.include_tags = raw_inc
                self.exclude_tags = raw_exc
            else:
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

    # ---- Local / Thin Client Mode Management ----
    def _is_remote(self) -> bool:
        return self.client_mode == "remote" and self.remote_client is not None

    def _selected_library_id(self) -> int | None:
        val = self.lib_combo.currentData()
        return int(val) if isinstance(val, int) else None

    def _selected_library_slug(self) -> str:
        lid = self._selected_library_id()
        if lid is None:
            return ""
        return self._library_slug_by_id.get(lid, "")

    def _sync_library_dropdown(self) -> None:
        cur_slug = self._selected_library_slug()
        cur_val = self.lib_combo.currentData()
        entries: list[tuple[str, int, str]] = []
        if self._is_remote():
            for lib in self._remote_libraries:
                lid = int(lib["id"])
                slug = str(lib.get("slug") or lib.get("name") or lid)
                entries.append((f"{lib['name']} ({lib.get('item_count', 0):,})", lid, slug))
        else:
            with contextlib.suppress(Exception):
                rows = self.conn.execute(
                    "SELECT id, slug, name FROM libraries WHERE enabled = 1 ORDER BY id ASC;"
                ).fetchall()
                entries = [(str(r[2]), int(r[0]), str(r[1] or r[2] or r[0])) for r in rows]

        self._library_slug_by_id = {lid: slug for _label, lid, slug in entries}

        self.lib_combo.blockSignals(True)
        self.lib_combo.clear()
        self.lib_combo.addItem("All Libraries", None)
        for label, lid, _slug in entries:
            self.lib_combo.addItem(label, lid)
        target_lid = (
            next((lid for lid, slug in self._library_slug_by_id.items() if slug == cur_slug), None)
            if cur_slug
            else cur_val
        )
        idx = self.lib_combo.findData(target_lid)
        self.lib_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.lib_combo.blockSignals(False)
        self.lib_combo.setVisible(len(entries) > 1 or self._is_remote())

    def _close_all_viewers(self) -> None:
        for w in list(self._viewer_windows.values()):
            w.close()
        self._viewer_windows.clear()
        while self.tabs.count() > 1:
            self._close_tab(self.tabs.count() - 1)
        self._viewer_tabs.clear()

    def _apply_client_mode(self, mode: str, *, initial: bool = False) -> None:
        self._flush_last_pages()
        if not initial:
            self._close_all_viewers()
        self._remote_detail_cache.clear()
        self._current_page = 1
        self._total_items = 0
        self._local_all_rows = []
        self._local_total_bytes = 0
        self._remote_offset = 0
        self._remote_total = 0
        self._remote_loaded_ids.clear()
        self._remote_has_more = False
        self._remote_loading_more = False
        self._info_item = None
        self.thumb_delegate.clear_scaled_cache()

        if mode == "remote":
            ccfg = self.config.get("client", DEFAULT_CONFIG["client"])
            try:
                client = RemoteClient(
                    str(ccfg.get("server_url") or "http://127.0.0.1:8080"),
                    str(ccfg.get("api_key") or ""),
                    verify_tls=bool(ccfg.get("verify_tls", True)),
                )
                libs_resp = client.list_libraries()
            except (ValueError, RemoteClientError) as exc:
                self.client_mode = "local"
                self.remote_client = None
                self.thumb_mgr.set_remote_client(None)
                self._update_mode_ui()
                QtWidgets.QMessageBox.warning(
                    self,
                    "Remote Connection Failed",
                    f"Could not connect to remote server:\n{exc}\n\n"
                    "Falling back to Local Mode. Open Settings → Connection to edit server details.",
                )
                self.config.setdefault("client", {})["mode"] = "local"
                self._save_current_config()
                self._sync_library_dropdown()
                if initial:
                    self._restore_browse_state()
                self.refresh_results()
                return

            self.client_mode = "remote"
            self.remote_client = client
            self._remote_libraries = list(libs_resp.get("libraries") or [])
            self.thumb_mgr.set_remote_client(client)
            self._update_mode_ui()
            self._sync_library_dropdown()
            self._sync_category_dropdown()
            self._load_favorite_folders()
            if initial:
                self._restore_browse_state()
            self.refresh_results()
            return

        self.client_mode = "local"
        self.remote_client = None
        self._remote_libraries = []
        self.thumb_mgr.set_remote_client(None)
        self._update_mode_ui()
        self._sync_library_dropdown()
        self._sync_category_dropdown()
        self._load_favorite_folders()
        if not initial:
            self.refresh_results()

    def _update_mode_ui(self) -> None:
        remote = self._is_remote()
        if remote and self.remote_client is not None:
            host = urlparse(self.remote_client.server_url).netloc or self.remote_client.server_url
            self.setWindowTitle(f"pandashelf — Thin Client ({host})")
            self.btn_mode.setText("Mode: Remote")
            self.btn_mode.setStyleSheet("font-weight: bold; color: #7aaeff;")
            self.btn_pregen.setEnabled(False)
            self.btn_pregen.setToolTip("Server generates thumbnails on demand in Thin Client mode")
            self.btn_rescan.setToolTip(
                "Trigger library scan on remote server (Shift-click: full rebuild)"
            )
            self.btn_info_dir.setEnabled(False)
        else:
            self.setWindowTitle("pandashelf — Tag Browser & Reader (Local)")
            self.btn_mode.setText("Mode: Local")
            self.btn_mode.setStyleSheet("")
            self.btn_pregen.setEnabled(True)
            self.btn_pregen.setToolTip(
                "Pre-generate missing cover thumbnails for library (Shift-click: filtered items only)"
            )
            self.btn_rescan.setToolTip(
                "Incremental scan of configured libraries (Shift-click for full rebuild)"
            )

    def _on_library_changed(self, _idx: int) -> None:
        self._current_page = 1
        self.config["ui"]["last_library"] = self._selected_library_slug()
        self._config_save_timer.start()
        self._sync_category_dropdown()
        self.refresh_results()

    def _local_user_id(self) -> int:
        urow = self.conn.execute(
            """
            SELECT id FROM users
            WHERE is_active = 1
            ORDER BY CASE WHEN role = 'admin' THEN 0 ELSE 1 END, id ASC
            LIMIT 1;
            """
        ).fetchone()
        return int(urow[0]) if urow else 1

    def _active_fav_folder_id(self) -> int | None:
        if not self.chk_fav_only.isChecked():
            return None
        return self._selected_fav_folder_id

    def _load_favorite_folders(self) -> None:
        try:
            if self._is_remote() and self.remote_client is not None:
                data = self.remote_client.list_favorite_folders()
            else:
                data = list_favorite_folders(self.conn, user_id=self._local_user_id())
        except (RemoteClientError, Exception):
            return

        self._fav_folders = list(data.get("folders") or [])
        self._fav_total = int(data.get("total_favorites") or 0)
        self._fav_unsorted = int(data.get("unsorted_count") or 0)
        if (
            self._selected_fav_folder_id is not None
            and self._selected_fav_folder_id > 0
            and not any(int(f["id"]) == self._selected_fav_folder_id for f in self._fav_folders)
        ):
            self._selected_fav_folder_id = None

        self.fav_folder_combo.blockSignals(True)
        self.fav_folder_combo.clear()
        self.fav_folder_combo.addItem(f"All Favorites ({self._fav_total:,})", None)
        self.fav_folder_combo.addItem(f"Unsorted ({self._fav_unsorted:,})", 0)
        for f in self._fav_folders:
            self.fav_folder_combo.addItem(
                f"{f['name']} ({int(f.get('item_count') or 0):,})", int(f["id"])
            )
        self.fav_folder_combo.insertSeparator(self.fav_folder_combo.count())
        self.fav_folder_combo.addItem("Manage Folders…", "__manage__")
        idx = self.fav_folder_combo.findData(self._selected_fav_folder_id)
        self.fav_folder_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.fav_folder_combo.blockSignals(False)

    def _on_fav_only_toggled(self, _state: int) -> None:
        checked = self.chk_fav_only.isChecked()
        self.fav_folder_combo.setVisible(checked)
        if checked:
            self._load_favorite_folders()
        self._current_page = 1
        self.refresh_results()

    def _on_fav_folder_changed(self, _idx: int) -> None:
        val = self.fav_folder_combo.currentData()
        if val == "__manage__":
            self.fav_folder_combo.blockSignals(True)
            prev_idx = self.fav_folder_combo.findData(self._selected_fav_folder_id)
            self.fav_folder_combo.setCurrentIndex(prev_idx if prev_idx >= 0 else 0)
            self.fav_folder_combo.blockSignals(False)
            self._open_manage_fav_folders_dialog()
            return
        self._selected_fav_folder_id = int(val) if isinstance(val, int) else None
        self._current_page = 1
        self.refresh_results()

    def _create_fav_folder_prompt(self) -> dict[str, Any] | None:
        name, ok = QtWidgets.QInputDialog.getText(self, "New Favorite Folder", "Folder name:")
        clean = name.strip() if ok else ""
        if not clean:
            return None
        try:
            if self._is_remote() and self.remote_client is not None:
                created = self.remote_client.create_favorite_folder(clean)
            else:
                created = create_favorite_folder(
                    self.conn, user_id=self._local_user_id(), name=clean
                )
        except (RemoteClientError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "Favorite Folder Error", str(exc))
            return None
        self._load_favorite_folders()
        return created

    def _open_manage_fav_folders_dialog(self) -> None:
        self._load_favorite_folders()
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("Manage Favorite Folders")
        dlg.resize(380, 340)
        lay = QtWidgets.QVBoxLayout(dlg)

        lst = QtWidgets.QListWidget()
        lay.addWidget(lst, stretch=1)

        def reload_list() -> None:
            self._load_favorite_folders()
            lst.clear()
            for f in self._fav_folders:
                it = QtWidgets.QListWidgetItem(f"{f['name']}  ({int(f.get('item_count') or 0):,})")
                it.setData(QtCore.Qt.ItemDataRole.UserRole, (int(f["id"]), str(f["name"])))
                lst.addItem(it)

        reload_list()

        btn_row = QtWidgets.QHBoxLayout()
        btn_new = QtWidgets.QPushButton("New…")
        btn_ren = QtWidgets.QPushButton("Rename…")
        btn_del = QtWidgets.QPushButton("Delete")
        btn_close = QtWidgets.QPushButton("Close")
        for b in (btn_new, btn_ren, btn_del):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        def on_new() -> None:
            if self._create_fav_folder_prompt() is not None:
                reload_list()

        def on_rename() -> None:
            cur = lst.currentItem()
            if not cur:
                return
            fid, cur_name = cur.data(QtCore.Qt.ItemDataRole.UserRole)
            new_name, ok = QtWidgets.QInputDialog.getText(
                dlg, "Rename Folder", "New name:", text=cur_name
            )
            clean = new_name.strip() if ok else ""
            if not clean or clean == cur_name:
                return
            try:
                if self._is_remote() and self.remote_client is not None:
                    self.remote_client.rename_favorite_folder(fid, clean)
                else:
                    rename_favorite_folder(
                        self.conn, user_id=self._local_user_id(), folder_id=fid, name=clean
                    )
            except (RemoteClientError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(dlg, "Rename Error", str(exc))
                return
            reload_list()
            self._remote_detail_cache.clear()
            self.refresh_results()

        def on_delete() -> None:
            cur = lst.currentItem()
            if not cur:
                return
            fid, cur_name = cur.data(QtCore.Qt.ItemDataRole.UserRole)
            ans = QtWidgets.QMessageBox.question(
                dlg,
                "Delete Folder",
                f"Delete folder '{cur_name}'?\nFavorited items inside it will move to Unsorted.",
            )
            if ans != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            try:
                if self._is_remote() and self.remote_client is not None:
                    self.remote_client.delete_favorite_folder(fid)
                else:
                    delete_favorite_folder(self.conn, user_id=self._local_user_id(), folder_id=fid)
            except RemoteClientError as exc:
                QtWidgets.QMessageBox.warning(dlg, "Delete Error", str(exc))
                return
            reload_list()
            self._remote_detail_cache.clear()
            self.refresh_results()

        btn_new.clicked.connect(on_new)
        btn_ren.clicked.connect(on_rename)
        btn_del.clicked.connect(on_delete)
        btn_close.clicked.connect(dlg.accept)
        dlg.exec()

    def _populate_fav_folder_menu(self, menu: QtWidgets.QMenu, item: dict[str, Any]) -> None:
        is_fav = bool(item.get("favorite"))
        cur_fid = item.get("favorite_folder_id")
        rel = item["rel_path"]
        hid = int(item.get("hidden") or 0)

        act_unsorted = menu.addAction(f"Unsorted ({self._fav_unsorted:,})")
        act_unsorted.setCheckable(True)
        act_unsorted.setChecked(is_fav and cur_fid is None)
        act_unsorted.triggered.connect(
            lambda _=False, r=rel, h=hid: self._persist_flags(
                r, 1, h, folder_id=0, update_fav=True, update_hidden=False
            )
        )

        for f in self._fav_folders:
            fid = int(f["id"])
            act = menu.addAction(f"{f['name']} ({int(f.get('item_count') or 0):,})")
            act.setCheckable(True)
            act.setChecked(is_fav and cur_fid == fid)
            act.triggered.connect(
                lambda _=False, r=rel, h=hid, target=fid: self._persist_flags(
                    r, 1, h, folder_id=target, update_fav=True, update_hidden=False
                )
            )

        menu.addSeparator()
        act_new = menu.addAction("+ New Folder…")
        act_new.triggered.connect(lambda _=False, r=rel, h=hid: self._new_folder_and_assign(r, h))

        if is_fav:
            act_unfav = menu.addAction("Remove Favorite")
            act_unfav.triggered.connect(
                lambda _=False, r=rel, h=hid: self._persist_flags(
                    r, 0, h, folder_id=None, update_fav=True, update_hidden=False
                )
            )

        menu.addSeparator()
        act_mgr = menu.addAction("Manage Folders…")
        act_mgr.triggered.connect(self._open_manage_fav_folders_dialog)

    def _new_folder_and_assign(self, rel_path: str, cur_hid: int) -> None:
        created = self._create_fav_folder_prompt()
        if created is not None:
            self._persist_flags(
                rel_path,
                1,
                cur_hid,
                folder_id=int(created["id"]),
                update_fav=True,
                update_hidden=False,
            )

    def _show_fav_folder_popup(self, item: dict[str, Any], global_pos: QtCore.QPoint) -> None:
        self._load_favorite_folders()
        menu = QtWidgets.QMenu(self)
        self._populate_fav_folder_menu(menu, item)
        menu.exec(global_pos)

    def _on_info_fav_context_menu(self, _pos) -> None:
        if not self._info_item:
            return
        anchor = self.btn_info_fav.mapToGlobal(QtCore.QPoint(self.btn_info_fav.width(), 0))
        self._show_fav_folder_popup(self._info_item, anchor)

    def _on_viewer_fav_folder_menu(self, rel_path: str, global_pos: QtCore.QPoint) -> None:
        item: dict[str, Any] | None = None
        if rel_path in self._viewer_tabs:
            item = self._viewer_tabs[rel_path].item
        elif rel_path in self._viewer_windows:
            item = self._viewer_windows[rel_path].viewer.item
        else:
            row_idx = self.model.find_row_by_rel(rel_path)
            if row_idx >= 0:
                item = self.model.get_row(row_idx)
        if item:
            self._show_fav_folder_popup(item, global_pos)

    def _sync_info_fav_btn(self, item: dict[str, Any] | None) -> None:
        if not item:
            self.btn_info_fav.setChecked(False)
            self.btn_info_fav.setText("☆ Favorite")
            self.btn_info_fav.setToolTip("Left-click: favorite | Right-click: choose folder")
            return
        fav = bool(item.get("favorite"))
        self.btn_info_fav.setChecked(fav)
        if fav:
            fname = str(item.get("favorite_folder_name") or "")
            short = (fname[:14] + "…") if len(fname) > 15 else fname
            self.btn_info_fav.setText(f"★ {short}" if short else "★ Favorited")
            self.btn_info_fav.setToolTip(
                f"Favorited ({fname or 'Unsorted'})\n"
                "Left-click: unfavorite | Right-click: change folder"
            )
        else:
            self.btn_info_fav.setText("☆ Favorite")
            self.btn_info_fav.setToolTip("Left-click: favorite | Right-click: favorite to folder")

    def _on_filter_toggled(self, _state: int) -> None:
        self._current_page = 1
        self.refresh_results()

    def _on_search_text_changed(self, _text: str) -> None:
        self._current_page = 1
        self._search_timer.start()

    def _update_pager_ui(self) -> None:
        show = self._paging_mode == "paged" and self._total_items > 0
        self.pager_bar.setVisible(show)
        if not show:
            return
        total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
        self._current_page = max(1, min(self._current_page, total_pages))
        self.ed_page_jump.blockSignals(True)
        self.ed_page_jump.setText(str(self._current_page))
        self.ed_page_jump.blockSignals(False)
        self.lbl_page_total.setText(f"of {total_pages:,}")
        self.btn_prev_page.setEnabled(self._current_page > 1)
        self.btn_next_page.setEnabled(self._current_page < total_pages)

    def _go_to_page(self, page: int) -> None:
        total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
        target = max(1, min(page, total_pages))
        self.ed_page_jump.blockSignals(True)
        self.ed_page_jump.setText(str(target))
        self.ed_page_jump.blockSignals(False)
        if target == self._current_page:
            return
        self._current_page = target
        if self._is_remote():
            self._refresh_results_remote(scroll_top=True)
        else:
            self._apply_local_page_slice(scroll_top=True)

    def _on_prev_page(self) -> None:
        if self._current_page > 1:
            self._go_to_page(self._current_page - 1)

    def _on_next_page(self) -> None:
        total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
        if self._current_page < total_pages:
            self._go_to_page(self._current_page + 1)

    def _on_page_jump_submitted(self) -> None:
        raw = self.ed_page_jump.text().strip()
        if not raw.isdigit():
            self.ed_page_jump.blockSignals(True)
            self.ed_page_jump.setText(str(self._current_page))
            self.ed_page_jump.blockSignals(False)
            return
        self._go_to_page(int(raw))

    def _on_paging_mode_changed(self, _idx: int) -> None:
        new_mode = str(self.cmb_paging.currentData() or "infinite")
        if new_mode == self._paging_mode:
            return
        self._paging_mode = new_mode
        self._current_page = 1
        self.config["ui"]["browse_paging"] = new_mode
        self._config_save_timer.start()
        if self._is_remote():
            self._refresh_results_remote(scroll_top=True)
        else:
            self._apply_local_page_slice(scroll_top=True)

    def _on_page_size_changed(self, _idx: int) -> None:
        new_size = int(self.cmb_page_size.currentData() or 48)
        if new_size == self._page_size:
            return
        anchor_idx = (max(1, self._current_page) - 1) * self._page_size
        self._page_size = new_size
        self._current_page = (anchor_idx // new_size) + 1
        self.config["ui"]["page_size"] = new_size
        self._config_save_timer.start()
        if self._paging_mode == "paged":
            if self._is_remote():
                self._refresh_results_remote(scroll_top=True)
            else:
                self._apply_local_page_slice(scroll_top=True)

    def _on_sort_changed(self, _idx: int) -> None:
        self._current_page = 1
        if self.config["ui"].get("remember_sort", True):
            self.config["ui"]["last_sort"] = self.sort_combo.currentText()
            self._config_save_timer.start()
        self.refresh_results()

    def _on_category_changed(self, _idx: int) -> None:
        self._current_page = 1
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
        self._current_page = 1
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
        if self._is_remote() and self._paging_mode == "infinite" and self._remote_has_more:
            QtCore.QTimer.singleShot(60, self._check_remote_infinite_scroll)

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
            source_rows = self._local_all_rows or self.model.get_all_rows()
            items_list = [(r["id"], r["rel_path"]) for r in source_rows]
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

    def _open_connection_settings(self) -> None:
        self._open_settings(initial_tab=4)

    def _open_settings(self, *, initial_tab: int = 0) -> None:
        old_paths = dict(self.config["paths"])
        old_client = dict(self.config.get("client", DEFAULT_CONFIG["client"]))
        self._sc_quit.setEnabled(False)
        try:
            dlg = SettingsDialog(self.config, self.config_path, self, initial_tab=initial_tab)
            accepted = dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted
        finally:
            self._sc_quit.setEnabled(True)

        if accepted:
            self.config = dlg.get_config()
            ui_cfg = self.config["ui"]
            ui_cfg["last_library"] = self._selected_library_slug()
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

            new_paging = (
                "paged"
                if str(ui_cfg.get("browse_paging", "infinite")).strip().lower() == "paged"
                else "infinite"
            )
            raw_ps = int(ui_cfg.get("page_size", 48) or 48)
            new_ps = raw_ps if raw_ps in (24, 48, 72, 96) else 48
            paging_changed = new_paging != self._paging_mode or new_ps != self._page_size
            if paging_changed:
                self._paging_mode = new_paging
                self._page_size = new_ps
                self._current_page = 1
                self.cmb_paging.blockSignals(True)
                self.cmb_paging.setCurrentIndex(1 if new_paging == "paged" else 0)
                self.cmb_paging.blockSignals(False)
                self.cmb_page_size.blockSignals(True)
                ps_idx = self.cmb_page_size.findData(new_ps)
                self.cmb_page_size.setCurrentIndex(ps_idx if ps_idx >= 0 else 1)
                self.cmb_page_size.blockSignals(False)

            new_client = dict(self.config.get("client", DEFAULT_CONFIG["client"]))
            if new_client != old_client:
                target_mode = str(new_client.get("mode") or "local").strip().lower()
                self._apply_client_mode(target_mode, initial=False)
                self.status_bar.showMessage(
                    f"Switched to {'Thin Client' if self._is_remote() else 'Local'} mode.",
                    6000,
                )
            elif self.config["paths"] != old_paths:
                self.status_bar.showMessage(
                    f"Saved to {self.config_path}. Restart pandashelf to apply changed paths.",
                    10000,
                )
            else:
                if paging_changed:
                    if self._is_remote():
                        self._refresh_results_remote(scroll_top=True)
                    else:
                        self._apply_local_page_slice(scroll_top=True)
                self.status_bar.showMessage(f"Settings saved to {self.config_path}.", 5000)

    # ---- Rescanning ----
    def _on_rescan_clicked(self) -> None:
        mods = QtWidgets.QApplication.keyboardModifiers()
        force = bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier)
        if self._is_remote() and self.remote_client is not None:
            try:
                res = self.remote_client.trigger_scan(force=force)
                started = bool(res.get("started"))
                self.status_bar.showMessage(
                    "Remote library scan started."
                    if started
                    else "A scan is already running on the remote server.",
                    8000,
                )
                libs_resp = self.remote_client.list_libraries()
                self._remote_libraries = list(libs_resp.get("libraries") or [])
                self._sync_library_dropdown()
                self.refresh_results()
            except RemoteClientError as exc:
                QtWidgets.QMessageBox.warning(self, "Remote Scan Error", str(exc))
            return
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
        self.thumb_delegate.clear_scaled_cache()
        self._sync_library_dropdown()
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
        self._current_page = 1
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
            clauses.append("ufav.item_id IS NOT NULL")
            fid = self._active_fav_folder_id()
            if fid == 0:
                clauses.append("ufav.folder_id IS NULL")
            elif fid is not None and fid > 0:
                clauses.append("ufav.folder_id = ?")
                params.append(fid)

        lib_id = self._selected_library_id()
        if lib_id is not None:
            clauses.append("i.library_id = ?")
            params.append(lib_id)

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
            low = term.lower()
            like = f"%{low}%"
            if low.startswith("source:"):
                expr = "lower(i.source) LIKE ?"
                tparams: list[Any] = [f"%{low[7:]}%"]
            elif low.startswith("isbn:"):
                expr = "lower(i.isbn) LIKE ?"
                tparams = [f"%{low[5:]}%"]
            elif term.isdigit() and len(term) <= 18:
                expr = (
                    "(i.source_id = ? OR i.gid = ? OR lower(i.title) LIKE ? "
                    "OR lower(i.name) LIKE ? OR lower(i.isbn) LIKE ?)"
                )
                tparams = [term, int(term), like, like, like]
            elif ":" in term:
                expr = "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag LIKE ?)"
                tparams = [like]
            else:
                expr = (
                    "(lower(i.title) LIKE ? OR lower(i.alt_title) LIKE ? "
                    "OR lower(i.series) LIKE ? OR lower(i.name) LIKE ? "
                    "OR lower(i.artists_text) LIKE ? OR lower(i.publisher) LIKE ? "
                    "OR lower(i.isbn) LIKE ? OR EXISTS ("
                    "SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag LIKE ?))"
                )
                tparams = [like, like, like, like, like, like, like, like]
            clauses.append(f"NOT {expr}" if neg else expr)
            params.extend(tparams)

        return ("WHERE " + " AND ".join(clauses)) if clauses else "", params

    @staticmethod
    def _normalize_remote_item(it: dict[str, Any]) -> dict[str, Any]:
        prog_page = int(it.get("progress_page") or 0)
        return {
            "id": int(it["id"]),
            "library_id": int(it.get("library_id") or 1),
            "rel_path": str(it.get("rel_path") or f"remote/{it['id']}"),
            "name": str(it.get("name") or it.get("title") or f"item_{it['id']}"),
            "is_dir": 1 if it.get("is_dir") else 0,
            "media_type": str(it.get("media_type") or "comic"),
            "size_bytes": int(it.get("size_bytes") or 0),
            "fingerprint": "",
            "source": str(it.get("source") or "remote"),
            "source_id": str(it.get("source_id") or ""),
            "gid": None,
            "token": "",
            "title": str(it.get("title") or it.get("name") or ""),
            "alt_title": str(it.get("alt_title") or ""),
            "series": str(it.get("series") or ""),
            "volume": str(it.get("volume") or ""),
            "number": str(it.get("number") or ""),
            "category": str(it.get("category") or ""),
            "summary": str(it.get("summary") or ""),
            "publisher": str(it.get("publisher") or ""),
            "isbn": str(it.get("isbn") or ""),
            "language_iso": str(it.get("language_iso") or ""),
            "rtl": it.get("rtl"),
            "age_rating": str(it.get("age_rating") or ""),
            "posted": int(it.get("posted") or 0),
            "rating": float(it.get("rating") or 0.0),
            "filecount": int(it.get("page_count") or 0),
            "artists_text": str(it.get("artists_text") or ""),
            "urls_json": json.dumps(it.get("urls") or [], ensure_ascii=False),
            "favorite": 1 if it.get("favorite") else 0,
            "favorite_folder_id": (
                int(it["favorite_folder_id"]) if it.get("favorite_folder_id") is not None else None
            ),
            "favorite_folder_name": str(it.get("favorite_folder_name") or ""),
            "hidden": 1 if it.get("hidden") else 0,
            "last_page": max(0, prog_page - 1) if prog_page > 0 else 0,
            "progress_pct": float(it.get("progress_pct") or 0.0),
            "completed": 1 if it.get("completed") else 0,
        }

    def _check_remote_infinite_scroll(self, _value: int = 0) -> None:
        if (
            not self._is_remote()
            or self._paging_mode != "infinite"
            or self.chk_continue.isChecked()
            or not self._remote_has_more
            or self._remote_loading_more
        ):
            return
        sb = self._active_view().verticalScrollBar()
        if sb is None:
            return
        max_val = sb.maximum()
        threshold = max(120, int(sb.pageStep() * 1.5))
        if max_val <= 0 or sb.value() >= max_val - threshold:
            self._load_more_remote()

    def _load_more_remote(self) -> None:
        if self.remote_client is None or self._remote_loading_more or not self._remote_has_more:
            return
        self._remote_loading_more = True
        sort_key = _REMOTE_SORT_MAP.get(self.sort_combo.currentText(), "posted_desc")
        cat = self.cat_combo.currentText()
        try:
            data = self.remote_client.list_items(
                library_id=self._selected_library_id(),
                category="" if cat == "All Categories" else cat,
                q=self.search_input.text().strip(),
                include_tags=sorted(self.include_tags),
                exclude_tags=sorted(self.exclude_tags),
                fav_only=self.chk_fav_only.isChecked(),
                fav_folder_id=self._active_fav_folder_id(),
                include_hidden=self.chk_show_hidden.isChecked(),
                sort=sort_key,
                limit=self._remote_infinite_batch,
                offset=self._remote_offset,
            )
        except RemoteClientError as exc:
            self._remote_loading_more = False
            self.status_bar.showMessage(f"Remote error: {exc}", 8000)
            return

        self._remote_total = int(data.get("total") or 0)
        self._total_items = self._remote_total
        raw_items = data.get("items") or []
        self._remote_offset += len(raw_items)

        new_rows: list[dict[str, Any]] = []
        for raw in raw_items:
            norm = self._normalize_remote_item(raw)
            if norm["id"] not in self._remote_loaded_ids:
                self._remote_loaded_ids.add(norm["id"])
                new_rows.append(norm)

        if new_rows:
            self.model.append_rows(new_rows)

        self._remote_has_more = (
            self._paging_mode == "infinite"
            and self._remote_offset < self._remote_total
            and len(raw_items) > 0
        )
        self._remote_loading_more = False

        loaded_rows = self.model.get_all_rows()
        total_bytes = sum(r["size_bytes"] for r in loaded_rows)
        self.status_bar.showMessage(
            f"[Remote] Showing {len(loaded_rows):,} of {self._remote_total:,} items ({fmt_bytes(total_bytes)})"
        )
        if self._remote_has_more:
            QtCore.QTimer.singleShot(60, self._check_remote_infinite_scroll)

    def _refresh_results_remote(self, *, scroll_top: bool = False) -> None:
        if self.remote_client is None:
            return
        self._remote_loading_more = False
        self._remote_has_more = False
        self._remote_loaded_ids.clear()

        if self.chk_continue.isChecked():
            try:
                cont_items = self.remote_client.list_continue_reading(limit=100)
            except RemoteClientError as exc:
                self.status_bar.showMessage(f"Remote error: {exc}", 8000)
                return
            all_cont = [self._normalize_remote_item(r) for r in cont_items]
            self._remote_total = len(all_cont)
            self._total_items = self._remote_total
            if self._paging_mode == "paged":
                total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
                self._current_page = max(1, min(self._current_page, total_pages))
                start = (self._current_page - 1) * self._page_size
                rows = all_cont[start : start + self._page_size]
                self._update_pager_ui()
            else:
                rows = all_cont
                self.pager_bar.setVisible(False)
            self.model.set_rows(rows)
            if scroll_top:
                self.table.scrollToTop()
                self.thumb_view.scrollToTop()
            total_bytes = sum(r["size_bytes"] for r in rows)
            self.status_bar.showMessage(
                f"[Remote] Showing {len(rows):,} of {self._remote_total:,} items ({fmt_bytes(total_bytes)})"
            )
            if rows and (
                self._info_item is None
                or self.model.find_row_by_rel(self._info_item["rel_path"]) < 0
            ):
                self._populate_info_pane(rows[0])
            elif not rows:
                self._populate_info_pane(None)
            self.refresh_facets_only()
            return

        sort_key = _REMOTE_SORT_MAP.get(self.sort_combo.currentText(), "posted_desc")
        cat = self.cat_combo.currentText()
        if self._paging_mode == "paged":
            limit = self._page_size
            offset = (max(1, self._current_page) - 1) * self._page_size
        else:
            limit = self._remote_infinite_batch
            offset = 0

        try:
            data = self.remote_client.list_items(
                library_id=self._selected_library_id(),
                category="" if cat == "All Categories" else cat,
                q=self.search_input.text().strip(),
                include_tags=sorted(self.include_tags),
                exclude_tags=sorted(self.exclude_tags),
                fav_only=self.chk_fav_only.isChecked(),
                fav_folder_id=self._active_fav_folder_id(),
                include_hidden=self.chk_show_hidden.isChecked(),
                sort=sort_key,
                limit=limit,
                offset=offset,
            )
        except RemoteClientError as exc:
            self.status_bar.showMessage(f"Remote error: {exc}", 8000)
            return

        self._remote_total = int(data.get("total") or 0)
        self._total_items = self._remote_total

        if self._paging_mode == "paged" and self._total_items > 0 and offset >= self._total_items:
            total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
            self._current_page = total_pages
            offset = (self._current_page - 1) * self._page_size
            try:
                data = self.remote_client.list_items(
                    library_id=self._selected_library_id(),
                    category="" if cat == "All Categories" else cat,
                    q=self.search_input.text().strip(),
                    include_tags=sorted(self.include_tags),
                    exclude_tags=sorted(self.exclude_tags),
                    fav_only=self.chk_fav_only.isChecked(),
                    fav_folder_id=self._active_fav_folder_id(),
                    include_hidden=self.chk_show_hidden.isChecked(),
                    sort=sort_key,
                    limit=limit,
                    offset=offset,
                )
            except RemoteClientError as exc:
                self.status_bar.showMessage(f"Remote error: {exc}", 8000)
                return
            self._remote_total = int(data.get("total") or 0)
            self._total_items = self._remote_total

        rows = [self._normalize_remote_item(r) for r in (data.get("items") or [])]
        self._remote_offset = offset + len(rows)
        self._remote_loaded_ids = {r["id"] for r in rows}
        self._remote_has_more = (
            self._paging_mode == "infinite"
            and self._remote_offset < self._remote_total
            and len(rows) > 0
        )
        self.model.set_rows(rows)

        if scroll_top:
            self.table.scrollToTop()
            self.thumb_view.scrollToTop()

        total_bytes = sum(r["size_bytes"] for r in rows)
        if self._paging_mode == "paged":
            self._update_pager_ui()
            total_pages = max(1, (self._total_items + self._page_size - 1) // self._page_size)
            self.status_bar.showMessage(
                f"[Remote] Showing {len(rows):,} of {self._remote_total:,} items "
                f"(Page {self._current_page:,} of {total_pages:,} • {fmt_bytes(total_bytes)})"
            )
        else:
            self.pager_bar.setVisible(False)
            self.status_bar.showMessage(
                f"[Remote] Showing {len(rows):,} of {self._remote_total:,} items ({fmt_bytes(total_bytes)})"
            )
            if self._remote_has_more:
                QtCore.QTimer.singleShot(60, self._check_remote_infinite_scroll)

        if rows and (
            self._info_item is None or self.model.find_row_by_rel(self._info_item["rel_path"]) < 0
        ):
            self._populate_info_pane(rows[0])
        elif not rows:
            self._populate_info_pane(None)

        self.refresh_facets_only()

    def _apply_local_page_slice(self, *, scroll_top: bool = False) -> None:
        total = len(self._local_all_rows)
        self._total_items = total
        if self._paging_mode == "paged":
            total_pages = max(1, (total + self._page_size - 1) // self._page_size)
            self._current_page = max(1, min(self._current_page, total_pages))
            start = (self._current_page - 1) * self._page_size
            rows = self._local_all_rows[start : start + self._page_size]
            self.model.set_rows(rows)
            self._update_pager_ui()
            if total:
                self.status_bar.showMessage(
                    f"Showing {len(rows):,} of {total:,} galleries "
                    f"(Page {self._current_page:,} of {total_pages:,} • {fmt_bytes(self._local_total_bytes)})"
                )
            else:
                self.status_bar.showMessage("Showing 0 galleries")
        else:
            rows = self._local_all_rows
            self.model.set_rows(rows)
            self.pager_bar.setVisible(False)
            self.status_bar.showMessage(
                f"Showing {total:,} galleries ({fmt_bytes(self._local_total_bytes)})"
            )

        if scroll_top:
            self.table.scrollToTop()
            self.thumb_view.scrollToTop()

        if rows and (
            self._info_item is None or self.model.find_row_by_rel(self._info_item["rel_path"]) < 0
        ):
            self._populate_info_pane(rows[0])
        elif not rows:
            self._populate_info_pane(None)

    def refresh_results(self) -> None:
        if self._is_remote():
            self._refresh_results_remote()
            return
        where_sql, params = self._build_where()
        sort_map = {
            "Posted (Newest)": "i.posted DESC, i.id DESC",
            "Posted (Oldest)": "i.posted ASC, i.id ASC",
            "Recently Added": "i.mtime_ns DESC, i.id DESC",
            "Rating (High)": "i.rating DESC, i.posted DESC",
            "Size (Largest)": "i.size_bytes DESC",
            "Size (Smallest)": "i.size_bytes ASC",
            "Title (A-Z)": "lower(COALESCE(NULLIF(i.title, ''), i.name)) ASC",
            "Title (Z-A)": "lower(COALESCE(NULLIF(i.title, ''), i.name)) DESC",
            "Most Pages": "i.filecount DESC, i.id DESC",
            "Random": "RANDOM()",
        }
        if self.chk_continue.isChecked():
            cont_clause = (
                "COALESCE(rp.completed, 0) = 0 AND "
                "(COALESCE(rp.page, 0) > 0 OR COALESCE(rp.progress_pct, 0) > 0 "
                "OR COALESCE(rp.location, '') != '')"
            )
            where_sql = f"{where_sql} AND {cont_clause}" if where_sql else f"WHERE {cont_clause}"
            order_sql = "rp.updated_at DESC, i.id DESC"
        else:
            order_sql = sort_map.get(self.sort_combo.currentText(), "i.posted DESC")

        uid = self._local_user_id()
        sql = f"""
            SELECT i.id, i.library_id, i.rel_path, i.name, i.is_dir, i.size_bytes, i.fingerprint,
                   i.source, i.source_id, i.gid, i.token,
                   i.title, i.alt_title, i.series, i.volume, i.number,
                   i.category, i.summary, i.publisher, i.isbn, i.language_iso, i.rtl, i.age_rating,
                   i.posted, i.rating, i.filecount, i.artists_text, i.urls_json,
                   CASE WHEN ufav.item_id IS NOT NULL THEN 1 ELSE 0 END,
                   COALESCE(uf.hidden, 0),
                   CASE
                       WHEN rp.page IS NOT NULL AND rp.page > 0 THEN rp.page - 1
                       ELSE COALESCE(uf.last_page, 0)
                   END,
                   COALESCE(i.media_type, 'comic'),
                   COALESCE(rp.progress_pct, 0.0), COALESCE(rp.completed, 0),
                   ufav.folder_id, COALESCE(ff.name, '')
            FROM items i
            LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
            LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
            LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
            LEFT JOIN reading_progress rp ON rp.item_id = i.id AND rp.user_id = ?
            {where_sql}
            ORDER BY {order_sql}
        """
        cur = self.conn.cursor()
        raw_rows = cur.execute(sql, [uid, uid, uid, *params]).fetchall()
        cols = (
            "id",
            "library_id",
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
            "publisher",
            "isbn",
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
            "media_type",
            "progress_pct",
            "completed",
            "favorite_folder_id",
            "favorite_folder_name",
        )
        rows = [dict(zip(cols, r, strict=True)) for r in raw_rows]
        self._local_all_rows = rows
        self._local_total_bytes = sum(r["size_bytes"] for r in rows)
        self._sync_category_dropdown()

        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _matched (id INTEGER PRIMARY KEY);")
        cur.execute("DELETE FROM _matched;")
        if rows:
            cur.executemany("INSERT INTO _matched (id) VALUES (?);", [(r["id"],) for r in rows])
        self.conn.commit()

        self._apply_local_page_slice()
        self.refresh_facets_only()

    def _sync_category_dropdown(self) -> None:
        lib_id = self._selected_library_id()
        if self._is_remote() and self.remote_client is not None:
            try:
                cats = self.remote_client.list_categories(library_id=lib_id)
            except RemoteClientError:
                cats = []
        elif lib_id is not None:
            cats = [
                r[0]
                for r in self.conn.execute(
                    "SELECT DISTINCT category FROM items WHERE library_id = ? AND category IS NOT NULL AND category != '' ORDER BY category COLLATE NOCASE;",
                    (lib_id,),
                )
            ]
        else:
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

        if self._is_remote() and self.remote_client is not None:
            cat = self.cat_combo.currentText()
            try:
                remote_tags = self.remote_client.list_tags(
                    library_id=self._selected_library_id(),
                    category="" if cat == "All Categories" else cat,
                    item_q=self.search_input.text().strip(),
                    include_tags=sorted(self.include_tags),
                    exclude_tags=sorted(self.exclude_tags),
                    fav_only=self.chk_fav_only.isChecked(),
                    fav_folder_id=self._active_fav_folder_id(),
                    include_hidden=self.chk_show_hidden.isChecked(),
                    ns="" if ns == "All Tags" else ns,
                    q=q,
                    limit=300,
                )
                facet_rows = [
                    (str(t["full_tag"]), str(t["tag"]), int(t["count"])) for t in remote_tags
                ]
            except RemoteClientError:
                facet_rows = []
        else:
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
        abs_p = "" if self._is_remote() else self._abs_item_path(item["rel_path"])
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
            self.btn_info_edit,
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
            self.btn_info_match.setVisible(False)
            self._sync_info_fav_btn(None)
            self.btn_info_hide.setChecked(False)
            return

        for b in btns:
            b.setEnabled(True)
        if self._is_remote():
            self.btn_info_dir.setEnabled(False)
        ext_provs = self._get_library_external_providers(int(item.get("library_id") or 1))
        self.btn_info_match.setVisible(bool(ext_provs))
        self._sync_info_fav_btn(item)
        self.btn_info_hide.setChecked(bool(item["hidden"]))

        remote_tags: list[tuple[str, str, str]] | None = None
        if self._is_remote() and self.remote_client is not None:
            iid = int(item["id"])
            detail = self._remote_detail_cache.get(iid)
            if detail is None:
                with contextlib.suppress(RemoteClientError):
                    detail = self.remote_client.get_item_detail(iid)
                    self._remote_detail_cache[iid] = detail
                    while len(self._remote_detail_cache) > 64:
                        self._remote_detail_cache.popitem(last=False)
            else:
                self._remote_detail_cache.move_to_end(iid)
            if detail is not None:
                item = dict(item)
                item["summary"] = str(detail.get("summary") or "")
                item["source"] = str(detail.get("source") or item.get("source") or "remote")
                item["source_id"] = str(detail.get("source_id") or "")
                item["urls_json"] = json.dumps(detail.get("urls") or [], ensure_ascii=False)
                remote_tags = [
                    (str(t["ns"]), str(t["tag"]), str(t["full_tag"]))
                    for t in (detail.get("tags") or [])
                ]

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

        if remote_tags is not None:
            tags = remote_tags
        elif self._is_remote():
            tags = []
        else:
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
        mtype = str(item.get("media_type") or "comic").lower()

        # Reflowable EPUBs open externally (local) or in web reader / external app (remote)
        if mtype == "epub":
            if self._is_remote() and self.remote_client is not None:
                box = QtWidgets.QMessageBox(self)
                box.setWindowTitle("Open EPUB")
                box.setText(f"How would you like to read '{item.get('title') or item['name']}'?")
                btn_web = box.addButton(
                    "Open Web Reader", QtWidgets.QMessageBox.ButtonRole.AcceptRole
                )
                btn_dl = box.addButton(
                    "Download && Open Externally", QtWidgets.QMessageBox.ButtonRole.ActionRole
                )
                box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
                box.exec()
                if box.clickedButton() == btn_web:
                    QtGui.QDesktopServices.openUrl(QtCore.QUrl(f"{self.remote_client.server_url}/"))
                elif box.clickedButton() == btn_dl:
                    self.open_externally(item)
                return
            self.open_externally(item)
            return

        item_copy = dict(item)
        source_obj: Any | None = None
        if self._is_remote() and self.remote_client is not None:
            abs_p = f"{self.remote_client.server_url}/api/items/{item['id']}/download"
            if (mode == "tab" and rel not in self._viewer_tabs) or (
                mode != "tab" and rel not in self._viewer_windows
            ):
                source_obj = RemoteGallerySource(
                    self.remote_client,
                    int(item["id"]),
                    item_name=str(item.get("name") or ""),
                    media_type=mtype,
                )
        else:
            abs_p = self._abs_item_path(rel)
            if not os.path.exists(abs_p):
                QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{abs_p}")
                return
            frow = self.conn.execute(
                "SELECT hidden, last_page FROM user_flags WHERE rel_path = ?;", (rel,)
            ).fetchone()
            if frow:
                item_copy["hidden"], item_copy["last_page"] = frow
            uid = self._local_user_id()
            rp_row = self.conn.execute(
                "SELECT page FROM reading_progress WHERE user_id = ? AND item_id = ?;",
                (uid, int(item_copy["id"])),
            ).fetchone()
            if rp_row and int(rp_row[0] or 0) > 0:
                item_copy["last_page"] = int(rp_row[0]) - 1
            fav_row = self.conn.execute(
                """
                SELECT ufav.folder_id, COALESCE(ff.name, '')
                FROM user_favorites ufav
                LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
                WHERE ufav.user_id = ? AND ufav.item_id = ?;
                """,
                (uid, uid, int(item_copy["id"])),
            ).fetchone()
            item_copy["favorite"] = 1 if fav_row else 0
            item_copy["favorite_folder_id"] = (
                int(fav_row[0]) if (fav_row and fav_row[0] is not None) else None
            )
            item_copy["favorite_folder_name"] = str(fav_row[1] or "") if fav_row else ""

        if mode == "tab":
            if rel in self._viewer_tabs:
                idx = self.tabs.indexOf(self._viewer_tabs[rel])
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
                    self._viewer_tabs[rel].setFocus()
                    return
            viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=True, source=source_obj)
            viewer.flags_changed.connect(self._on_viewer_flags_changed)
            viewer.fav_folder_menu_requested.connect(self._on_viewer_fav_folder_menu)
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
        viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=False, source=source_obj)
        viewer.flags_changed.connect(self._on_viewer_flags_changed)
        viewer.fav_folder_menu_requested.connect(self._on_viewer_fav_folder_menu)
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
    def _find_item_meta_by_rel(self, rel_path: str) -> tuple[int | None, int]:
        viewer_pages = 0
        viewer_id: int | None = None
        if rel_path in self._viewer_tabs:
            v = self._viewer_tabs[rel_path]
            viewer_id = int(v.item["id"])
            viewer_pages = v.source.page_count()
        elif rel_path in self._viewer_windows:
            v = self._viewer_windows[rel_path].viewer
            viewer_id = int(v.item["id"])
            viewer_pages = v.source.page_count()

        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            row = self.model.get_row(row_idx)
            if row:
                return int(row["id"]), max(int(row.get("filecount") or 0), viewer_pages)
        if self._info_item and self._info_item["rel_path"] == rel_path:
            return int(self._info_item["id"]), max(
                int(self._info_item.get("filecount") or 0), viewer_pages
            )
        return viewer_id, viewer_pages

    def _persist_flags(
        self,
        rel_path: str,
        fav: int,
        hid: int,
        *,
        folder_id: int | None = None,
        update_fav: bool = True,
        update_hidden: bool = True,
    ) -> None:
        iid, _ = self._find_item_meta_by_rel(rel_path)
        if iid is None and not self._is_remote():
            irow = self.conn.execute(
                "SELECT id FROM items WHERE rel_path = ?;", (rel_path,)
            ).fetchone()
            if irow:
                iid = int(irow[0])
        if iid is None:
            return

        res_fav = bool(fav)
        res_hid = bool(hid)
        res_fid: int | None = None
        res_fname = ""

        if self._is_remote() and self.remote_client is not None:
            try:
                saved = self.remote_client.set_flags(
                    iid,
                    favorite=bool(fav) if update_fav else None,
                    favorite_folder_id=folder_id if (update_fav and fav) else None,
                    hidden=bool(hid) if update_hidden else None,
                )
                self._remote_detail_cache.pop(iid, None)
            except RemoteClientError as exc:
                self.status_bar.showMessage(f"Failed to update remote flags: {exc}", 6000)
                return
            res_fav = bool(saved.get("favorite"))
            res_hid = bool(saved.get("hidden"))
            res_fid = (
                int(saved["favorite_folder_id"])
                if saved.get("favorite_folder_id") is not None
                else None
            )
            res_fname = str(saved.get("favorite_folder_name") or "")
        else:
            try:
                saved = set_user_flag(
                    self.conn,
                    iid,
                    user_id=self._local_user_id(),
                    favorite=bool(fav) if update_fav else None,
                    favorite_folder_id=folder_id if (update_fav and fav) else None,
                    hidden=bool(hid) if update_hidden else None,
                )
            except ValueError as exc:
                self.status_bar.showMessage(f"Favorite error: {exc}", 6000)
                return
            if saved is None:
                return
            res_fav = bool(saved["favorite"])
            res_hid = bool(saved["hidden"])
            res_fid = saved["favorite_folder_id"]
            res_fname = str(saved.get("favorite_folder_name") or "")

        fav_int = 1 if res_fav else 0
        hid_int = 1 if res_hid else 0

        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            row = self.model.get_row(row_idx)
            if row is not None:
                row["favorite_folder_id"] = res_fid
                row["favorite_folder_name"] = res_fname
            self.model.update_row_flags(row_idx, fav_int, hid_int)
        if not self._is_remote():
            for r in self._local_all_rows:
                if r["rel_path"] == rel_path:
                    r["favorite"] = fav_int
                    r["hidden"] = hid_int
                    r["favorite_folder_id"] = res_fid
                    r["favorite_folder_name"] = res_fname
                    break

        if self._info_item and self._info_item["rel_path"] == rel_path:
            self._info_item["favorite"] = fav_int
            self._info_item["hidden"] = hid_int
            self._info_item["favorite_folder_id"] = res_fid
            self._info_item["favorite_folder_name"] = res_fname
            self._sync_info_fav_btn(self._info_item)
            self.btn_info_hide.setChecked(res_hid)

        if rel_path in self._viewer_tabs:
            self._viewer_tabs[rel_path].sync_flags_ui(
                fav_int, hid_int, res_fid, res_fname, update_folder=True
            )
        if rel_path in self._viewer_windows:
            self._viewer_windows[rel_path].viewer.sync_flags_ui(
                fav_int, hid_int, res_fid, res_fname, update_folder=True
            )

        if update_fav:
            self._load_favorite_folders()

        active_fid = self._active_fav_folder_id()
        left_fav_filter = self.chk_fav_only.isChecked() and (
            not res_fav
            or (active_fid == 0 and res_fid is not None)
            or (active_fid is not None and active_fid > 0 and res_fid != active_fid)
        )
        if (hid_int == 1 and not self.chk_show_hidden.isChecked()) or left_fav_filter:
            self.refresh_results()

    def _on_viewer_flags_changed(self, rel_path: str, fav: int, hid: int, changed: str) -> None:
        upd_fav = changed == "favorite"
        upd_hid = changed == "hidden"
        self._persist_flags(
            rel_path,
            fav,
            hid,
            folder_id=None,
            update_fav=upd_fav,
            update_hidden=upd_hid,
        )

    def _on_last_page_changed(self, rel_path: str, page_idx: int) -> None:
        if self._is_remote():
            iid, total = self._find_item_meta_by_rel(rel_path)
            if iid is not None:
                self._pending_remote_pages[iid] = (int(page_idx), max(0, total))
                self._last_page_timer.start()
        else:
            self._pending_last_pages[rel_path] = int(page_idx)
            self._last_page_timer.start()
        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            row = self.model.get_row(row_idx)
            if row:
                row["last_page"] = int(page_idx)
        if not self._is_remote():
            for r in self._local_all_rows:
                if r["rel_path"] == rel_path:
                    r["last_page"] = int(page_idx)
                    break

    def _flush_last_pages(self) -> None:
        if self._pending_remote_pages and self.remote_client is not None:
            rbatch = list(self._pending_remote_pages.items())
            self._pending_remote_pages.clear()
            for iid, (page_idx, total) in rbatch:
                page_num = page_idx + 1
                pct = min(100.0, round((page_num / total) * 100.0, 2)) if total > 0 else 0.0
                with contextlib.suppress(RemoteClientError):
                    self.remote_client.save_progress(
                        iid,
                        page=page_num,
                        total_pages=total,
                        location=f"page:{page_num}",
                        progress_pct=pct,
                        completed=total > 0 and page_num >= total,
                    )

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

        # Mirror Local Qt reads into reading_progress (1-based) so Web/OPDS Continue Reading stays in sync
        uid = self._local_user_id()
        now = int(time.time())
        rp_rows: list[tuple[Any, ...]] = []
        for rel, page_idx in batch:
            irow = self.conn.execute(
                "SELECT id, filecount FROM items WHERE rel_path = ?;", (rel,)
            ).fetchone()
            if not irow:
                continue
            iid = int(irow[0])
            _, known_total = self._find_item_meta_by_rel(rel)
            total = max(int(irow[1] or 0), known_total)
            page_num = max(1, int(page_idx) + 1)
            pct = min(100.0, round((page_num / total) * 100.0, 2)) if total > 0 else 0.0
            done = 1 if (total > 0 and page_num >= total) else 0
            rp_rows.append((uid, iid, rel, page_num, total, f"page:{page_num}", pct, done, now))
        if rp_rows:
            self.conn.executemany(
                """
                INSERT INTO reading_progress (
                    user_id, item_id, rel_path, page, total_pages, location,
                    progress_pct, completed, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, item_id) DO UPDATE SET
                    rel_path = excluded.rel_path,
                    page = excluded.page,
                    total_pages = MAX(reading_progress.total_pages, excluded.total_pages),
                    location = excluded.location,
                    progress_pct = excluded.progress_pct,
                    completed = excluded.completed,
                    updated_at = excluded.updated_at;
                """,
                rp_rows,
            )
        self.conn.commit()

    def _toggle_info_favorite(self) -> None:
        if self._info_item:
            next_fav = 0 if self._info_item["favorite"] else 1
            self._persist_flags(
                self._info_item["rel_path"],
                next_fav,
                int(self._info_item["hidden"]),
                folder_id=None,
                update_fav=True,
                update_hidden=False,
            )

    def _toggle_info_hidden(self) -> None:
        if self._info_item:
            self._persist_flags(
                self._info_item["rel_path"],
                int(self._info_item["favorite"]),
                0 if self._info_item["hidden"] else 1,
                update_fav=False,
                update_hidden=True,
            )

    def toggle_active_favorite(self) -> None:
        idx = self._active_view().currentIndex()
        row = self.model.get_row(idx.row()) if idx.isValid() else self._info_item
        if row:
            next_fav = 0 if row["favorite"] else 1
            self._persist_flags(
                row["rel_path"],
                next_fav,
                int(row["hidden"]),
                folder_id=None,
                update_fav=True,
                update_hidden=False,
            )

    def toggle_active_hidden(self) -> None:
        idx = self._active_view().currentIndex()
        row = self.model.get_row(idx.row()) if idx.isValid() else self._info_item
        if row:
            self._persist_flags(
                row["rel_path"],
                int(row["favorite"]),
                0 if row["hidden"] else 1,
                update_fav=False,
                update_hidden=True,
            )

    # ---- Metadata Editing & Opt-In External Matching ----
    def _get_library_external_providers(self, library_id: int) -> list[str]:
        if self._is_remote():
            for lib in self._remote_libraries:
                if int(lib.get("id") or 0) == library_id:
                    return [str(p) for p in (lib.get("external_providers") or []) if p]
            return []
        return get_local_library_external_providers(self.conn, library_id)

    def _open_edit_metadata(self, item: dict[str, Any]) -> None:
        dlg = EditMetadataDialog(
            item,
            conn=None if self._is_remote() else self.conn,
            remote_client=self.remote_client if self._is_remote() else None,
            parent=self,
        )
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._remote_detail_cache.pop(int(item["id"]), None)
            self.refresh_results()
            if self._info_item and int(self._info_item["id"]) == int(item["id"]):
                row_idx = self.model.find_row_by_rel(item["rel_path"])
                updated = self.model.get_row(row_idx) if row_idx >= 0 else None
                self._populate_info_pane(updated or item)
            self.status_bar.showMessage("Metadata saved.", 4000)

    def _open_match_metadata(self, item: dict[str, Any]) -> None:
        provs = self._get_library_external_providers(int(item.get("library_id") or 1))
        if not provs:
            QtWidgets.QMessageBox.information(
                self,
                "External Metadata Disabled",
                "External metadata lookup is disabled for this library.\n"
                "Add `external_providers = [...]` to its [[libraries]] block in pandashelf.toml to opt in.",
            )
            return
        dlg = MatchMetadataDialog(
            item,
            provs,
            conn=None if self._is_remote() else self.conn,
            remote_client=self.remote_client if self._is_remote() else None,
            ranobedb_path=self.paths.ranobedb_db,
            parent=self,
        )
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._remote_detail_cache.pop(int(item["id"]), None)
            self.refresh_results()
            if self._info_item and int(self._info_item["id"]) == int(item["id"]):
                row_idx = self.model.find_row_by_rel(item["rel_path"])
                updated = self.model.get_row(row_idx) if row_idx >= 0 else None
                self._populate_info_pane(updated or item)
            self.status_bar.showMessage("External metadata applied.", 4000)

    # ---- External Actions & Context Menu ----
    def open_externally(self, item: dict[str, Any]) -> None:
        if self._is_remote() and self.remote_client is not None:
            self.status_bar.showMessage(f"Downloading '{item.get('title') or item['name']}'...")
            QtWidgets.QApplication.processEvents()
            try:
                if not self._remote_tmp_dir or not os.path.isdir(self._remote_tmp_dir):
                    self._remote_tmp_dir = tempfile.mkdtemp(prefix="ps_remote_dl_")
                item_dl_dir = os.path.join(self._remote_tmp_dir, f"item_{int(item['id'])}")
                path = self.remote_client.download_item_to_file(
                    int(item["id"]),
                    item_dl_dir,
                    fallback_name=str(item.get("name") or ""),
                )
            except RemoteClientError as exc:
                self.status_bar.showMessage(f"Download failed: {exc}", 6000)
                QtWidgets.QMessageBox.warning(self, "Download Failed", str(exc))
                return
            self.status_bar.showMessage(f"Opened downloaded file: {os.path.basename(path)}", 5000)
            if not open_with_system(path):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))
            return

        path = self._abs_item_path(item["rel_path"])
        if not os.path.exists(path):
            QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{path}")
            return
        if not open_with_system(path):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def reveal_item(self, item: dict[str, Any]) -> None:
        if self._is_remote():
            return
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

        remote = self._is_remote()
        menu = QtWidgets.QMenu(self)
        act_tab = menu.addAction("Open in Tab")
        act_win = menu.addAction("Open in Separate Window")
        menu.addSeparator()
        act_ext = menu.addAction(
            "Download & Open Externally" if remote else "Open Externally (Default App)"
        )
        act_reveal = menu.addAction("Show in Folder")
        act_reveal.setEnabled(not remote)
        act_copy = menu.addAction("Copy Remote Download URL" if remote else "Copy Full Path")
        menu.addSeparator()
        keys = self._get_keys()
        fav_k = keys.get("toggle_fav") or ""
        hide_k = keys.get("toggle_hide") or ""
        fav_hint = f" ({fav_k})" if fav_k else ""
        hide_hint = f" ({hide_k})" if hide_k else ""
        act_fav = menu.addAction(
            f"Unmark Favorite{fav_hint}" if row["favorite"] else f"Mark Favorite{fav_hint}"
        )
        fav_sub = menu.addMenu("Favorite Folder")
        self._populate_fav_folder_menu(fav_sub, row)
        act_hide = menu.addAction(f"Unhide{hide_hint}" if row["hidden"] else f"Hide{hide_hint}")
        menu.addSeparator()
        act_edit_meta = menu.addAction("Edit Metadata...")
        ext_provs = self._get_library_external_providers(int(row.get("library_id") or 1))
        act_match_meta = menu.addAction("Match External Metadata...") if ext_provs else None

        if remote:
            cached = self._remote_detail_cache.get(int(row["id"])) or {}
            quick_tags = [
                (str(t["full_tag"]),)
                for t in (cached.get("tags") or [])
                if t.get("ns") in ("author", "artist", "character", "parody")
            ]
        else:
            quick_tags = self.conn.execute(
                "SELECT full_tag FROM item_tags WHERE item_id = ? AND ns IN ('author', 'artist', 'character', 'parody') ORDER BY ns, tag;",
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
            if remote and self.remote_client is not None:
                copy_txt = f"{self.remote_client.server_url}/api/items/{row['id']}/download"
            else:
                copy_txt = self._abs_item_path(row["rel_path"])
            QtWidgets.QApplication.clipboard().setText(copy_txt)
        elif chosen == act_fav:
            next_fav = 0 if row["favorite"] else 1
            self._persist_flags(
                row["rel_path"],
                next_fav,
                int(row["hidden"]),
                folder_id=None,
                update_fav=True,
                update_hidden=False,
            )
        elif chosen == act_hide:
            self._persist_flags(
                row["rel_path"],
                int(row["favorite"]),
                0 if row["hidden"] else 1,
                update_fav=False,
                update_hidden=True,
            )
        elif chosen == act_edit_meta:
            self._open_edit_metadata(row)
        elif act_match_meta is not None and chosen == act_match_meta:
            self._open_match_metadata(row)
        elif chosen in quick_map:
            self.toggle_include_tag(quick_map[chosen])

    def closeEvent(self, event) -> None:
        if self.pregen_thread and self.pregen_thread.isRunning():
            self.pregen_thread.cancel()
            self.pregen_thread.wait(2000)
        for timer in (
            self._search_timer,
            self._facet_timer,
            self._hover_timer,
            self._thumb_update_timer,
            self._last_page_timer,
        ):
            timer.stop()
        self._flush_last_pages()
        for w in list(self._viewer_windows.values()):
            w.close()
        for v in list(self._viewer_tabs.values()):
            v.cleanup()
        if self.indexer and self.indexer.isRunning():
            self.indexer.cancel()
            self.indexer.wait(2000)
        self.thumb_mgr.shutdown()
        if self._config_save_timer.isActive():
            self._config_save_timer.stop()
            self._save_current_config()
        if self._remote_tmp_dir and os.path.isdir(self._remote_tmp_dir):
            shutil.rmtree(self._remote_tmp_dir, ignore_errors=True)
        self.conn.close()
        super().closeEvent(event)
