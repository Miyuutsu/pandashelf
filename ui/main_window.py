"""Main application window coordinating the Library browser, Info Pane, and Viewer tabs/windows."""

import contextlib
import os
from typing import Any

from core.config import (
    DEFAULT_CONFIG,
    NS_COLORS,
    NS_ORDER,
    resolve_libraries,
    resolve_library_path,
    resolve_paths,
    save_config,
)
from core.database import (
    get_default_user_id,
    init_local_db,
    list_favorite_folders,
    set_user_flag,
    sync_libraries_table,
)
from core.qt_compat import QtCore, QtGui, QtWidgets
from core.utils import fmt_bytes, open_with_system, reveal_in_folder
from ui.fav_folders import (
    open_manage_favorite_folders_dialog,
    populate_favorite_folder_menu,
    prompt_create_favorite_folder,
)
from ui.indexer import IndexerThread
from ui.info_pane import InfoPaneWidget
from ui.library_queries import (
    SORT_SQL_MAP,
    count_indexed_items,
    existing_tags_in_db,
    find_item_id_by_rel,
    get_item_open_state,
    get_item_tags_ordered,
    get_quick_filter_tags,
    list_all_item_paths,
    list_distinct_categories,
    list_enabled_libraries,
    query_facets,
    query_library_items,
    save_last_pages_batch,
)
from ui.metadata_dialogs import (
    EditMetadataDialog,
    MatchMetadataDialog,
    get_local_library_external_providers,
)
from ui.settings_dialog import SettingsDialog
from ui.thumbnails import ThumbnailManager, ThumbPregenThread
from ui.viewer import ViewerWidget, ViewerWindow
from ui.widgets import (
    FacetTreeWidget,
    FlowLayout,
    LibraryTableView,
    LibraryThumbView,
    ResultsTableModel,
    TagPillButton,
    ThumbItemDelegate,
    build_tag_pill_stylesheet,
)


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
        self._fav_folders: list[dict[str, Any]] = []
        self._fav_total: int = 0
        self._fav_unsorted: int = 0
        self._selected_fav_folder_id: int | None = None
        self._library_slug_by_id: dict[int, str] = {}
        self._viewer_tabs: dict[str, ViewerWidget] = {}
        self._viewer_windows: dict[str, ViewerWindow] = {}
        self._tab_fullscreen_active = False
        self._pre_fs_size = None
        self._pre_fs_maximized = False
        self._state_restored = False

        ui_cfg = self.config["ui"]
        saved_paging = str(ui_cfg.get("browse_paging", "infinite")).strip().lower()
        self._paging_mode: str = "paged" if saved_paging == "paged" else "infinite"
        saved_ps = int(ui_cfg.get("page_size", 48) or 48)
        self._page_size: int = saved_ps if saved_ps in (24, 48, 72, 96) else 48
        self._current_page: int = 1
        self._total_items: int = 0
        self._local_all_rows: list[dict[str, Any]] = []
        self._local_total_bytes: int = 0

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
        self._sync_library_dropdown()
        self._sync_category_dropdown()
        self._load_favorite_folders()

        if count_indexed_items(self.conn) == 0:
            self.start_rescan(force_full=False)
        else:
            self._restore_browse_state()
            self.refresh_results()

    @property
    def _info_item(self) -> dict[str, Any] | None:
        return self.info_pane.current_item

    def _abs_item_path(self, rel_path: str) -> str:
        return resolve_library_path(self.paths, rel_path, self.libraries)

    def _get_keys(self) -> dict[str, Any]:
        return self.config.get("keys", DEFAULT_CONFIG["keys"])

    def _local_user_id(self) -> int:
        return get_default_user_id(self.conn)

    # ---- UI Construction ----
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

        root_layout.addLayout(self._build_top_bar(ui_cfg))

        # Active Tag Chips Bar
        self.chips_container = QtWidgets.QWidget()
        self.chips_container.setStyleSheet(build_tag_pill_stylesheet(NS_COLORS))
        self.chips_layout = FlowLayout(self.chips_container, margin=2, h_spacing=4, v_spacing=4)
        self.chips_container.setVisible(False)
        root_layout.addWidget(self.chips_container)

        # 3-Column Horizontal Splitter
        self.main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        root_layout.addWidget(self.main_split, stretch=1)

        self.main_split.addWidget(self._build_facet_sidebar())
        self.main_split.addWidget(self._build_results_views(ui_cfg))

        self.info_pane = InfoPaneWidget(
            self.thumb_mgr,
            self._abs_item_path,
            show_hover_thumb=bool(ui_cfg.get("show_hover_thumb", True)),
        )
        self.info_pane.open_requested.connect(self.open_gallery_item)
        self.info_pane.open_external_requested.connect(self.open_externally)
        self.info_pane.reveal_requested.connect(self.reveal_item)
        self.info_pane.toggle_favorite_requested.connect(self._toggle_info_favorite)
        self.info_pane.fav_folder_menu_requested.connect(self._show_fav_folder_popup)
        self.info_pane.toggle_hidden_requested.connect(self._toggle_info_hidden)
        self.info_pane.edit_metadata_requested.connect(self._open_edit_metadata)
        self.info_pane.match_metadata_requested.connect(self._open_match_metadata)
        self.info_pane.tag_include_toggled.connect(self.toggle_include_tag)
        self.info_pane.tag_exclude_toggled.connect(self.toggle_exclude_tag)
        self.info_pane.setVisible(bool(ui_cfg.get("show_info_pane", True)))
        self.main_split.addWidget(self.info_pane)
        self.main_split.setSizes([290, 910, 330])

        root_layout.addWidget(self._build_pager_bar())

        self.tabs.addTab(lib_page, "Library")
        tb = self.tabs.tabBar()
        tb.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.RightSide, None)
        tb.setTabButton(0, QtWidgets.QTabBar.ButtonPosition.LeftSide, None)

        self.status_bar = self.statusBar()

    def _build_top_bar(self, ui_cfg: dict[str, Any]) -> QtWidgets.QHBoxLayout:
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
        self.cat_combo.addItem("All Categories")
        self.cat_combo.currentIndexChanged.connect(self._on_category_changed)
        top_bar.addWidget(self.cat_combo)

        self.sort_combo = QtWidgets.QComboBox()
        self.sort_combo.addItems(list(SORT_SQL_MAP.keys()))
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

        self.btn_settings = QtWidgets.QPushButton("Settings")
        self.btn_settings.clicked.connect(self._open_settings)
        top_bar.addWidget(self.btn_settings)

        self.btn_rescan = QtWidgets.QPushButton("Rescan")
        self.btn_rescan.setToolTip(
            "Incremental scan of configured libraries (Shift-click for full rebuild)"
        )
        self.btn_rescan.clicked.connect(self._on_rescan_clicked)
        top_bar.addWidget(self.btn_rescan)
        return top_bar

    def _build_facet_sidebar(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        ns_row = QtWidgets.QHBoxLayout()
        ns_row.addWidget(QtWidgets.QLabel("Namespace:"))
        self.ns_combo = QtWidgets.QComboBox()
        self.ns_combo.addItems(["All Tags", *NS_ORDER])
        self.ns_combo.currentIndexChanged.connect(self.refresh_facets_only)
        ns_row.addWidget(self.ns_combo, stretch=1)
        layout.addLayout(ns_row)

        self.tag_filter_input = QtWidgets.QLineEdit()
        self.tag_filter_input.setPlaceholderText("Filter tags / artists / characters...")
        self.tag_filter_input.setClearButtonEnabled(True)
        self.tag_filter_input.textChanged.connect(self._facet_timer.start)
        layout.addWidget(self.tag_filter_input)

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
        layout.addWidget(self.facet_tree, stretch=1)

        hint = QtWidgets.QLabel("Left-click: +include  |  Right-click: -exclude")
        hint.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(hint)
        return panel

    def _build_results_views(self, ui_cfg: dict[str, Any]) -> QtWidgets.QStackedWidget:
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
        return self.view_stack

    def _build_pager_bar(self) -> QtWidgets.QWidget:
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
        return self.pager_bar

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
            valid = existing_tags_in_db(self.conn, raw_inc | raw_exc)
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
        valid = existing_tags_in_db(self.conn, self.include_tags | self.exclude_tags)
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

    # ---- Libraries & Favorite Folders ----
    def _selected_library_id(self) -> int | None:
        val = self.lib_combo.currentData()
        return int(val) if isinstance(val, int) else None

    def _selected_library_slug(self) -> str:
        lid = self._selected_library_id()
        return self._library_slug_by_id.get(lid, "") if lid is not None else ""

    def _sync_library_dropdown(self) -> None:
        cur_slug = self._selected_library_slug()
        cur_val = self.lib_combo.currentData()
        entries: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            entries = list_enabled_libraries(self.conn)

        self._library_slug_by_id = {e["id"]: e["slug"] for e in entries}

        self.lib_combo.blockSignals(True)
        self.lib_combo.clear()
        self.lib_combo.addItem("All Libraries", None)
        for e in entries:
            self.lib_combo.addItem(e["name"], e["id"])
        target_lid = (
            next((lid for lid, slug in self._library_slug_by_id.items() if slug == cur_slug), None)
            if cur_slug
            else cur_val
        )
        idx = self.lib_combo.findData(target_lid)
        self.lib_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.lib_combo.blockSignals(False)
        self.lib_combo.setVisible(len(entries) > 1)

    def _on_library_changed(self, _idx: int) -> None:
        self._current_page = 1
        self.config["ui"]["last_library"] = self._selected_library_slug()
        self._config_save_timer.start()
        self._sync_category_dropdown()
        self.refresh_results()

    def _active_fav_folder_id(self) -> int | None:
        return self._selected_fav_folder_id if self.chk_fav_only.isChecked() else None

    def _load_favorite_folders(self) -> None:
        try:
            data = list_favorite_folders(self.conn, user_id=self._local_user_id())
        except Exception:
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

    def _open_manage_fav_folders_dialog(self) -> None:
        open_manage_favorite_folders_dialog(
            self,
            self.conn,
            user_id=self._local_user_id(),
            on_folders_changed=self._load_favorite_folders,
            on_results_changed=self.refresh_results,
        )

    def _populate_fav_folder_menu(self, menu: QtWidgets.QMenu, item: dict[str, Any]) -> None:
        populate_favorite_folder_menu(
            menu,
            item=item,
            folders=self._fav_folders,
            unsorted_count=self._fav_unsorted,
            on_assign=lambda r, h, fid: self._persist_flags(
                r, 1, h, folder_id=fid, update_fav=True, update_hidden=False
            ),
            on_create_and_assign=self._new_folder_and_assign,
            on_remove=lambda r, h: self._persist_flags(
                r, 0, h, folder_id=None, update_fav=True, update_hidden=False
            ),
            on_manage=self._open_manage_fav_folders_dialog,
        )

    def _new_folder_and_assign(self, rel_path: str, cur_hid: int) -> None:
        created = prompt_create_favorite_folder(self, self.conn, user_id=self._local_user_id())
        if created is not None:
            self._load_favorite_folders()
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

    # ---- Filter, Paging & Search Controls ----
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
        self._search_history_model.setStringList(
            cleaned if ui_cfg.get("remember_search_history", False) else []
        )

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

    def _on_thumb_size_changed(self, val: int) -> None:
        self.config["ui"]["thumb_size"] = val
        self._config_save_timer.start()
        self.thumb_delegate.set_card_width(val)
        self.thumb_view.doItemsLayout()

    def _on_info_pane_toggled(self, checked: bool) -> None:
        self.config["ui"]["show_info_pane"] = checked
        self._save_current_config()
        self.info_pane.setVisible(checked)
        if checked and self._info_item:
            self._populate_info_pane(self._info_item)

    def _on_hover_thumb_toggled(self, checked: bool) -> None:
        self.config["ui"]["show_hover_thumb"] = checked
        self._save_current_config()
        self.info_pane.set_hover_thumb_enabled(checked)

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
            items_list = list_all_item_paths(self.conn)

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

        if not accepted:
            return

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
            v.apply_settings(self.config)
        for w in list(self._viewer_windows.values()):
            w.viewer.apply_settings(self.config)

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

        if self.config["paths"] != old_paths:
            self.status_bar.showMessage(
                f"Saved to {self.config_path}. Restart pandashelf to apply changed paths.",
                10000,
            )
        else:
            if paging_changed:
                self._apply_local_page_slice(scroll_top=True)
            self.status_bar.showMessage(f"Settings saved to {self.config_path}.", 5000)

    # ---- Rescanning ----
    def _on_rescan_clicked(self) -> None:
        mods = QtWidgets.QApplication.keyboardModifiers()
        self.start_rescan(force_full=bool(mods & QtCore.Qt.KeyboardModifier.ShiftModifier))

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
        if self._info_item and self.info_pane.isVisible():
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

    def _rebuild_active_chips(self) -> None:
        while self.chips_layout.count():
            item = self.chips_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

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
        rows = query_library_items(
            self.conn,
            user_id=self._local_user_id(),
            show_hidden=self.chk_show_hidden.isChecked(),
            fav_only=self.chk_fav_only.isChecked(),
            fav_folder_id=self._active_fav_folder_id(),
            continue_only=self.chk_continue.isChecked(),
            library_id=self._selected_library_id(),
            category=self.cat_combo.currentText(),
            include_tags=self.include_tags,
            exclude_tags=self.exclude_tags,
            search_text=self.search_input.text(),
            sort_label=self.sort_combo.currentText(),
        )
        self._local_all_rows = rows
        self._local_total_bytes = sum(int(r["size_bytes"] or 0) for r in rows)
        self._sync_category_dropdown()
        self._apply_local_page_slice()
        self.refresh_facets_only()

    def _sync_category_dropdown(self) -> None:
        cats = list_distinct_categories(self.conn, self._selected_library_id())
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
        facet_rows = query_facets(
            self.conn,
            namespace=ns,
            tag_filter=self.tag_filter_input.text(),
            limit=500,
        )

        self.facet_tree.setUpdatesEnabled(False)
        self.facet_tree.clear()
        show_short = ns != "All Tags"
        for f in facet_rows:
            full_tag = f["full_tag"]
            display = f["tag"] if show_short else full_tag
            prefix, color = "", None
            if full_tag in self.include_tags:
                prefix, color = "+ ", QtGui.QColor(70, 195, 115)
            elif full_tag in self.exclude_tags:
                prefix, color = "- ", QtGui.QColor(230, 90, 90)
            it = QtWidgets.QTreeWidgetItem([prefix + display, f"{f['count']:,}"])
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
        if not index.isValid() or not self.info_pane.isVisible():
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
        if current.isValid() and self.info_pane.isVisible():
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
        for rel in batch:
            self.model.notify_thumb_updated(rel)
            self.info_pane.refresh_thumbnail_if_matching(rel)

    def _populate_info_pane(self, item: dict[str, Any] | None) -> None:
        if not item:
            self.info_pane.populate(None)
            return
        tags = get_item_tags_ordered(self.conn, int(item["id"]))
        ext_provs = get_local_library_external_providers(
            self.conn, int(item.get("library_id") or 1)
        )
        self.info_pane.populate(
            item,
            tags=tags,
            include_tags=self.include_tags,
            exclude_tags=self.exclude_tags,
            has_external_providers=bool(ext_provs),
        )

    # ---- Opening Viewers ----
    def open_gallery_item(self, item: dict[str, Any], mode_override: str | None = None) -> None:
        if self.search_input.text().strip():
            self._record_search_history(self.search_input.text())
        mode = mode_override or self.config["ui"].get("open_mode", "tab")
        rel = item["rel_path"]
        mtype = str(item.get("media_type") or "comic").lower()

        if mtype == "epub":
            self.open_externally(item)
            return

        abs_p = self._abs_item_path(rel)
        if not os.path.exists(abs_p):
            QtWidgets.QMessageBox.warning(self, "Missing File", f"Path not found:\n{abs_p}")
            return

        item_copy = dict(item)
        item_copy.update(
            get_item_open_state(self.conn, int(item_copy["id"]), rel, user_id=self._local_user_id())
        )

        if mode == "tab":
            if rel in self._viewer_tabs:
                idx = self.tabs.indexOf(self._viewer_tabs[rel])
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
                    self._viewer_tabs[rel].setFocus()
                    return
            viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=True)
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
        viewer = ViewerWidget(item_copy, abs_p, self.config, is_tab=False)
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
            if self._pre_fs_maximized:
                self.setWindowState(
                    (self.windowState() & ~QtCore.Qt.WindowState.WindowFullScreen)
                    | QtCore.Qt.WindowState.WindowMaximized
                )
            else:
                self.showNormal()
        else:
            self._pre_fs_maximized = self.isMaximized()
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
        if iid is None:
            iid = find_item_id_by_rel(self.conn, rel_path)
        if iid is None:
            return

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
            self.info_pane.sync_flags(self._info_item)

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
        self._persist_flags(
            rel_path,
            fav,
            hid,
            folder_id=None,
            update_fav=changed == "favorite",
            update_hidden=changed == "hidden",
        )

    def _on_last_page_changed(self, rel_path: str, page_idx: int) -> None:
        self._pending_last_pages[rel_path] = int(page_idx)
        self._last_page_timer.start()
        row_idx = self.model.find_row_by_rel(rel_path)
        if row_idx >= 0:
            row = self.model.get_row(row_idx)
            if row:
                row["last_page"] = int(page_idx)
        for r in self._local_all_rows:
            if r["rel_path"] == rel_path:
                r["last_page"] = int(page_idx)
                break

    def _flush_last_pages(self) -> None:
        if not self._pending_last_pages:
            return
        batch = list(self._pending_last_pages.items())
        self._pending_last_pages.clear()
        known_totals = {rel: self._find_item_meta_by_rel(rel)[1] for rel, _ in batch}
        save_last_pages_batch(
            self.conn,
            batch,
            user_id=self._local_user_id(),
            known_totals=known_totals,
        )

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
    def _open_edit_metadata(self, item: dict[str, Any]) -> None:
        dlg = EditMetadataDialog(item, self.conn, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.refresh_results()
            if self._info_item and int(self._info_item["id"]) == int(item["id"]):
                row_idx = self.model.find_row_by_rel(item["rel_path"])
                updated = self.model.get_row(row_idx) if row_idx >= 0 else None
                self._populate_info_pane(updated or item)
            self.status_bar.showMessage("Metadata saved.", 4000)

    def _open_match_metadata(self, item: dict[str, Any]) -> None:
        provs = get_local_library_external_providers(self.conn, int(item.get("library_id") or 1))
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
            self.conn,
            ranobedb_path=self.paths.ranobedb_db,
            parent=self,
        )
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.refresh_results()
            if self._info_item and int(self._info_item["id"]) == int(item["id"]):
                row_idx = self.model.find_row_by_rel(item["rel_path"])
                updated = self.model.get_row(row_idx) if row_idx >= 0 else None
                self._populate_info_pane(updated or item)
            self.status_bar.showMessage("External metadata applied.", 4000)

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
        fav_hint = f" ({keys['toggle_fav']})" if keys.get("toggle_fav") else ""
        hide_hint = f" ({keys['toggle_hide']})" if keys.get("toggle_hide") else ""
        act_fav = menu.addAction(
            f"Unmark Favorite{fav_hint}" if row["favorite"] else f"Mark Favorite{fav_hint}"
        )
        fav_sub = menu.addMenu("Favorite Folder")
        self._populate_fav_folder_menu(fav_sub, row)
        act_hide = menu.addAction(f"Unhide{hide_hint}" if row["hidden"] else f"Hide{hide_hint}")
        menu.addSeparator()
        act_edit_meta = menu.addAction("Edit Metadata...")
        ext_provs = get_local_library_external_providers(self.conn, int(row.get("library_id") or 1))
        act_match_meta = menu.addAction("Match External Metadata...") if ext_provs else None

        quick_tags = get_quick_filter_tags(self.conn, int(row["id"]), limit=25)
        quick_map: dict[QtGui.QAction, str] = {}
        if quick_tags:
            menu.addSeparator()
            sub = menu.addMenu("Filter by Tag...")
            for ft in quick_tags:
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
        self.conn.close()
        super().closeEvent(event)
