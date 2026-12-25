"""Settings dialog for paths, metadata providers, viewer defaults, and configurable keybindings."""

import contextlib
import json
from typing import Any

from core.config import DEFAULT_CONFIG
from core.qt_compat import QtGui, QtWidgets


class SettingsDialog(QtWidgets.QDialog):
    PATH_FIELDS = [
        ("base_dir", "Base Directory", True),
        ("completed_dir", "Library / Completed Dir", True),
        ("local_db", "Local Library SQLite DB", False),
        ("thumb_cache_dir", "Thumbnail Cache Dir", True),
        ("plugins_dir", "Plugins Directory", True),
        ("files_db", "Portable Manifest (files.sqlite)", False),
        ("files_jsonl", "JSONL Manifest (files.jsonl / .gz)", False),
        ("eh_db", "EH Reference DB (eh_database.sqlite)", False),
        ("ranobedb_db", "RanobeDB SQLite DB (ranobedb.sqlite)", False),
        ("torrent_cache", "Torrent Index Cache (optional)", False),
        ("downloads_audit_csv", "Downloads Audit CSV (optional)", False),
    ]

    KEY_FIELDS = [
        ("prev_page", "Previous Page"),
        ("prev_page_alt", "Previous Page (Alt)"),
        ("next_page", "Next Page"),
        ("next_page_alt", "Next Page (Alt)"),
        ("fullscreen", "Fullscreen"),
        ("zoom_in", "Zoom In"),
        ("zoom_out", "Zoom Out"),
        ("zoom_reset", "Reset Zoom"),
        ("toggle_fav", "Toggle Favorite"),
        ("toggle_hide", "Toggle Hide"),
        ("close_viewer", "Close Viewer"),
        ("quit_app", "Quit Application"),
    ]

    def __init__(
        self,
        config: dict[str, Any],
        config_path: str,
        parent=None,
        *,
        initial_tab: int = 0,
    ):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(600, 560)
        self._orig: dict[str, Any] = json.loads(json.dumps(config))

        ui_cfg = config["ui"]
        view_cfg = config["viewer"]
        path_cfg = config["paths"]
        prov_cfg = config.get("providers", DEFAULT_CONFIG["providers"])
        key_cfg = config["keys"]

        layout = QtWidgets.QVBoxLayout(self)

        lbl_cfg = QtWidgets.QLabel(f"Config file: {config_path}")
        lbl_cfg.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(lbl_cfg)

        tabs = QtWidgets.QTabWidget()
        layout.addWidget(tabs, stretch=1)

        # ---- Tab 1: General & Viewer ----
        tab_gen = QtWidgets.QWidget()
        form_b = QtWidgets.QFormLayout(tab_gen)

        self.cmb_open = QtWidgets.QComboBox()
        self.cmb_open.addItems(["Tabs (inside main window)", "Separate Window"])
        self.cmb_open.setCurrentIndex(0 if ui_cfg["open_mode"] == "tab" else 1)
        form_b.addRow("Open galleries in:", self.cmb_open)

        self.chk_single = QtWidgets.QCheckBox(
            "Single-click opens gallery (hover updates Info Pane)"
        )
        self.chk_single.setChecked(bool(ui_cfg["single_click_open"]))
        form_b.addRow(self.chk_single)

        self.cmb_browse_paging = QtWidgets.QComboBox()
        self.cmb_browse_paging.addItem("Infinite Scroll", "infinite")
        self.cmb_browse_paging.addItem("Paginated", "paged")
        cur_paging = str(ui_cfg.get("browse_paging", "infinite")).strip().lower()
        self.cmb_browse_paging.setCurrentIndex(1 if cur_paging == "paged" else 0)
        form_b.addRow("Browse pagination:", self.cmb_browse_paging)

        self.cmb_page_size = QtWidgets.QComboBox()
        for ps in (24, 48, 72, 96):
            self.cmb_page_size.addItem(f"{ps} items per page", ps)
        cur_ps = int(ui_cfg.get("page_size", 48) or 48)
        ps_idx = self.cmb_page_size.findData(cur_ps)
        self.cmb_page_size.setCurrentIndex(ps_idx if ps_idx >= 0 else 1)
        form_b.addRow("Items per page:", self.cmb_page_size)

        self.cmb_layout = QtWidgets.QComboBox()
        self.cmb_layout.addItems(["Single Page", "Double Page", "Vertical Scroll"])
        self.cmb_layout.setCurrentIndex(
            {"single": 0, "double": 1, "vertical": 2}.get(view_cfg["default_layout"], 0)
        )
        form_b.addRow("Default viewer layout:", self.cmb_layout)

        self.cmb_fit = QtWidgets.QComboBox()
        self.cmb_fit.addItems(["Fit Window", "Fit Width", "Fit Height", "100%"])
        self.cmb_fit.setCurrentIndex(
            {"fit_window": 0, "fit_width": 1, "fit_height": 2, "original": 3}.get(
                view_cfg["default_fit"], 0
            )
        )
        form_b.addRow("Default zoom / fit:", self.cmb_fit)

        self.chk_rtl = QtWidgets.QCheckBox("Right-to-Left (RTL) by default in Double Page mode")
        self.chk_rtl.setChecked(bool(view_cfg["default_rtl"]))
        form_b.addRow(self.chk_rtl)

        self.chk_cover = QtWidgets.QCheckBox("Show Cover Page solo in Double Page mode")
        self.chk_cover.setChecked(bool(view_cfg["default_solo_cover"]))
        form_b.addRow(self.chk_cover)

        self.chk_remember = QtWidgets.QCheckBox("Remember last-read page per gallery")
        self.chk_remember.setChecked(bool(view_cfg["remember_last_page"]))
        form_b.addRow(self.chk_remember)

        self.chk_gallery_pane = QtWidgets.QCheckBox("Show bottom Gallery Pane (page thumbnails)")
        self.chk_gallery_pane.setChecked(bool(view_cfg.get("show_gallery_pane", True)))
        form_b.addRow(self.chk_gallery_pane)

        self.chk_remember_sort = QtWidgets.QCheckBox("Remember last sort order")
        self.chk_remember_sort.setChecked(bool(ui_cfg.get("remember_sort", True)))
        form_b.addRow(self.chk_remember_sort)

        self.chk_remember_filters = QtWidgets.QCheckBox(
            "Remember last selected category and tag filters"
        )
        self.chk_remember_filters.setChecked(bool(ui_cfg.get("remember_filters", True)))
        form_b.addRow(self.chk_remember_filters)

        self._clear_search_history = False
        hist_row = QtWidgets.QWidget()
        hl = QtWidgets.QHBoxLayout(hist_row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        self.chk_search_history = QtWidgets.QCheckBox("Save search box history (autocomplete)")
        self.chk_search_history.setChecked(bool(ui_cfg.get("remember_search_history", False)))
        hl.addWidget(self.chk_search_history, stretch=1)
        self.btn_clear_history = QtWidgets.QPushButton("Clear History")
        self.btn_clear_history.setEnabled(bool(ui_cfg.get("search_history")))
        self.btn_clear_history.clicked.connect(self._mark_clear_history)
        hl.addWidget(self.btn_clear_history)
        form_b.addRow(hist_row)

        tabs.addTab(tab_gen, "General & Viewer")

        # ---- Tab 2: Providers ----
        tab_prov = QtWidgets.QWidget()
        form_pr = QtWidgets.QFormLayout(tab_prov)

        self.ed_providers = QtWidgets.QLineEdit(", ".join(prov_cfg.get("enabled", [])))
        self.ed_providers.setPlaceholderText(
            "files_sqlite, files_jsonl, epub, pdf, ranobedb_sqlite, comicinfo, sidecar, eh_sqlite"
        )
        form_pr.addRow("Provider priority order:", self.ed_providers)

        self.chk_stop_first = QtWidgets.QCheckBox(
            "Stop on first matching provider (faster; uncheck to merge metadata across providers)"
        )
        self.chk_stop_first.setChecked(bool(prov_cfg.get("stop_on_first_match", True)))
        form_pr.addRow(self.chk_stop_first)

        self.chk_fp = QtWidgets.QCheckBox(
            "Compute lightweight file fingerprints (preserves flags & matches across renames)"
        )
        self.chk_fp.setChecked(bool(prov_cfg.get("compute_fingerprints", True)))
        form_pr.addRow(self.chk_fp)

        prov_note = QtWidgets.QLabel(
            "Plugins live in the configured Plugins Directory (./plugins/). "
            "Missing backing files (e.g. files.sqlite or eh_database.sqlite) are skipped automatically."
        )
        prov_note.setWordWrap(True)
        prov_note.setStyleSheet("color: gray; font-size: 11px;")
        form_pr.addRow(prov_note)
        tabs.addTab(tab_prov, "Providers")

        # ---- Tab 3: Paths ----
        tab_paths = QtWidgets.QWidget()
        form_p = QtWidgets.QFormLayout(tab_paths)
        self.path_edits: dict[str, QtWidgets.QLineEdit] = {}
        for k, label, is_dir in self.PATH_FIELDS:
            row_w = QtWidgets.QWidget()
            rl = QtWidgets.QHBoxLayout(row_w)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(4)
            ed = QtWidgets.QLineEdit(str(path_cfg.get(k, "")))
            btn = QtWidgets.QPushButton("Browse...")
            if is_dir:
                btn.clicked.connect(lambda _=False, target=ed: self._browse_dir(target))
            else:
                btn.clicked.connect(lambda _=False, target=ed: self._browse_file(target))
            rl.addWidget(ed, stretch=1)
            rl.addWidget(btn)
            self.path_edits[k] = ed
            form_p.addRow(label + ":", row_w)

        note = QtWidgets.QLabel(
            "Relative paths resolve against Base Directory (except Plugins Directory, which resolves against the app folder). "
            "Restart after changing paths."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 11px;")
        form_p.addRow(note)
        tabs.addTab(tab_paths, "Paths")

        # ---- Tab 4: Keybindings ----
        tab_keys = QtWidgets.QWidget()
        form_k = QtWidgets.QFormLayout(tab_keys)
        self.key_edits: dict[str, QtWidgets.QKeySequenceEdit] = {}
        for k, label in self.KEY_FIELDS:
            ed = QtWidgets.QKeySequenceEdit(QtGui.QKeySequence(key_cfg.get(k, "")))
            with contextlib.suppress(AttributeError):
                ed.setMaximumSequenceLength(1)
            self.key_edits[k] = ed
            form_k.addRow(label + ":", ed)
        tabs.addTab(tab_keys, "Keybindings")

        if 0 <= initial_tab < tabs.count():
            tabs.setCurrentIndex(initial_tab)

        # ---- Footer Buttons ----
        btns = QtWidgets.QHBoxLayout()
        btn_reset = QtWidgets.QPushButton("Reset Key Defaults")
        btn_reset.clicked.connect(self._reset_key_defaults)
        btns.addWidget(btn_reset)
        btns.addStretch(1)
        box = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        btns.addWidget(box)
        layout.addLayout(btns)

    def _browse_dir(self, target: QtWidgets.QLineEdit) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "Select Directory", target.text())
        if chosen:
            target.setText(chosen)

    def _browse_file(self, target: QtWidgets.QLineEdit) -> None:
        chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select File", target.text())
        if chosen:
            target.setText(chosen)

    def _mark_clear_history(self) -> None:
        self._clear_search_history = True
        self.btn_clear_history.setEnabled(False)
        self.btn_clear_history.setText("History Cleared")

    def _reset_key_defaults(self) -> None:
        for k, _ in self.KEY_FIELDS:
            self.key_edits[k].setKeySequence(QtGui.QKeySequence(DEFAULT_CONFIG["keys"][k]))

    def get_config(self) -> dict[str, Any]:
        out: dict[str, Any] = json.loads(json.dumps(self._orig))
        out["ui"]["open_mode"] = "tab" if self.cmb_open.currentIndex() == 0 else "window"
        out["ui"]["single_click_open"] = self.chk_single.isChecked()
        out["ui"]["browse_paging"] = str(self.cmb_browse_paging.currentData() or "infinite")
        out["ui"]["page_size"] = int(self.cmb_page_size.currentData() or 48)
        out["ui"]["remember_sort"] = self.chk_remember_sort.isChecked()
        out["ui"]["remember_filters"] = self.chk_remember_filters.isChecked()
        out["ui"]["remember_search_history"] = self.chk_search_history.isChecked()
        if self._clear_search_history:
            out["ui"]["search_history"] = []
        out["viewer"]["default_layout"] = ("single", "double", "vertical")[
            self.cmb_layout.currentIndex()
        ]
        out["viewer"]["default_fit"] = ("fit_window", "fit_width", "fit_height", "original")[
            self.cmb_fit.currentIndex()
        ]
        out["viewer"]["default_rtl"] = self.chk_rtl.isChecked()
        out["viewer"]["default_solo_cover"] = self.chk_cover.isChecked()
        out["viewer"]["remember_last_page"] = self.chk_remember.isChecked()
        out["viewer"]["show_gallery_pane"] = self.chk_gallery_pane.isChecked()

        out.setdefault("providers", {})
        out["providers"]["enabled"] = [
            p.strip() for p in self.ed_providers.text().split(",") if p.strip()
        ]
        out["providers"]["stop_on_first_match"] = self.chk_stop_first.isChecked()
        out["providers"]["compute_fingerprints"] = self.chk_fp.isChecked()

        for k, ed in self.path_edits.items():
            out["paths"][k] = ed.text().strip()
        for k, ed in self.key_edits.items():
            out["keys"][k] = ed.keySequence().toString()
        return out
