"""Qt dialogs for manual metadata editing (with field locks) and opt-in external matching."""

import contextlib
import json
import sqlite3
from typing import Any

from modules.external_metadata import (
    apply_match_to_item,
    get_locked_fields,
    search_external_for_library,
    update_item_metadata,
)
from modules.qt_compat import QtCore, QtWidgets
from modules.remote_client import RemoteClient, RemoteClientError

_ITEM_EDIT_SCHEMA: list[tuple[str, str, str]] = [
    ("title", "Title", "text"),
    ("alt_title", "Alternate Title", "text"),
    ("series", "Series", "text"),
    ("volume", "Volume", "text"),
    ("number", "Number", "text"),
    ("category", "Category", "text"),
    ("publisher", "Publisher", "text"),
    ("isbn", "ISBN", "text"),
    ("language_iso", "Language (ISO)", "text"),
    ("summary", "Summary", "textarea"),
]


class EditMetadataDialog(QtWidgets.QDialog):
    """Manual metadata editor with per-field lock checkboxes (Local & Remote)."""

    def __init__(
        self,
        item: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
        remote_client: RemoteClient | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.item_id = int(item["id"])
        self.conn = conn
        self.remote_client = remote_client
        self.setWindowTitle(f"Edit Metadata — {item.get('title') or item.get('name')}")
        self.resize(620, 620)

        detail = self._load_detail(item)
        locked_set = set(detail.get("locked_fields") or [])

        root = QtWidgets.QVBoxLayout(self)
        note = QtWidgets.QLabel(
            "Locked fields are preserved across future library rescans and external matches."
        )
        note.setStyleSheet("color: gray; font-size: 11px;")
        root.addWidget(note)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        form_host = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(form_host)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self._field_widgets: dict[str, QtWidgets.QWidget] = {}
        self._lock_checks: dict[str, QtWidgets.QCheckBox] = {}

        for key, label, kind in _ITEM_EDIT_SCHEMA:
            val = str(detail.get(key) or "")
            row_w = QtWidgets.QWidget()
            rl = QtWidgets.QHBoxLayout(row_w)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(6)

            if kind == "textarea":
                ctrl: QtWidgets.QWidget = QtWidgets.QPlainTextEdit(val)
                ctrl.setMaximumHeight(90)
            else:
                ctrl = QtWidgets.QLineEdit(val)
            self._field_widgets[key] = ctrl
            rl.addWidget(ctrl, stretch=1)

            chk = QtWidgets.QCheckBox("Lock")
            chk.setChecked(key in locked_set)
            self._lock_checks[key] = chk
            rl.addWidget(chk, alignment=QtCore.Qt.AlignmentFlag.AlignTop)

            form.addRow(f"{label}:", row_w)

        # Tags row
        tags_list = detail.get("tags") or []
        tag_str = ", ".join(
            str(t["full_tag"]) if isinstance(t, dict) else str(t) for t in tags_list
        )
        tag_row = QtWidgets.QWidget()
        tl = QtWidgets.QHBoxLayout(tag_row)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(6)
        self.ed_tags = QtWidgets.QLineEdit(tag_str)
        self.ed_tags.setPlaceholderText("Comma-separated, e.g. author:Name, genre:Fantasy")
        tl.addWidget(self.ed_tags, stretch=1)
        chk_tags = QtWidgets.QCheckBox("Lock")
        chk_tags.setChecked("tags" in locked_set)
        self._lock_checks["tags"] = chk_tags
        tl.addWidget(chk_tags)
        form.addRow("Tags:", tag_row)

        scroll.setWidget(form_host)
        root.addWidget(scroll, stretch=1)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Save
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self._on_save)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _load_detail(self, item: dict[str, Any]) -> dict[str, Any]:
        if self.remote_client is not None:
            with contextlib.suppress(RemoteClientError):
                return self.remote_client.get_item_detail(self.item_id)
            return dict(item)

        out = dict(item)
        if self.conn is not None:
            row = self.conn.execute(
                """
                SELECT title, alt_title, series, volume, number, category, summary,
                       publisher, isbn, language_iso
                FROM items WHERE id = ?;
                """,
                (self.item_id,),
            ).fetchone()
            if row:
                keys = (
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
                )
                for k, v in zip(keys, row, strict=True):
                    out[k] = str(v or "")
            out["tags"] = [
                str(r[0])
                for r in self.conn.execute(
                    "SELECT full_tag FROM item_tags WHERE item_id = ? ORDER BY ns, tag;",
                    (self.item_id,),
                )
            ]
            out["locked_fields"] = sorted(get_locked_fields(self.conn, "item", self.item_id))
        return out

    def _on_save(self) -> None:
        fields: dict[str, Any] = {}
        for key, ctrl in self._field_widgets.items():
            if isinstance(ctrl, QtWidgets.QPlainTextEdit):
                fields[key] = ctrl.toPlainText().strip()
            elif isinstance(ctrl, QtWidgets.QLineEdit):
                fields[key] = ctrl.text().strip()

        tags = [t.strip() for t in self.ed_tags.text().split(",") if t.strip()]
        locked_fields = [k for k, chk in self._lock_checks.items() if chk.isChecked()]

        try:
            if self.remote_client is not None:
                self.remote_client.patch_item_metadata(
                    self.item_id,
                    fields,
                    tags=tags,
                    locked_fields=locked_fields,
                    auto_lock_edited=False,
                )
            elif self.conn is not None:
                update_item_metadata(
                    self.conn,
                    self.item_id,
                    fields,
                    tags=tags,
                    locked_fields=locked_fields,
                    auto_lock_edited=False,
                )
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Save Failed", str(exc))
            return
        self.accept()


class MatchMetadataDialog(QtWidgets.QDialog):
    """Opt-in external metadata Search & Match dialog (Local & Remote)."""

    def __init__(
        self,
        item: dict[str, Any],
        providers: list[str],
        *,
        conn: sqlite3.Connection | None = None,
        remote_client: RemoteClient | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.item = dict(item)
        self.item_id = int(item["id"])
        self.library_id = int(item.get("library_id") or 1)
        self.providers = list(providers)
        self.conn = conn
        self.remote_client = remote_client
        self._results: list[dict[str, Any]] = []

        self.setWindowTitle(f"Match External Metadata — {item.get('title') or item.get('name')}")
        self.resize(740, 540)

        root = QtWidgets.QVBoxLayout(self)

        # Search Row
        search_row = QtWidgets.QHBoxLayout()
        self.ed_query = QtWidgets.QLineEdit(str(item.get("title") or item.get("name") or ""))
        self.ed_query.setPlaceholderText("Search title...")
        self.ed_query.returnPressed.connect(self._run_search)
        search_row.addWidget(self.ed_query, stretch=3)

        self.ed_isbn = QtWidgets.QLineEdit(str(item.get("isbn") or ""))
        self.ed_isbn.setPlaceholderText("Optional ISBN")
        self.ed_isbn.returnPressed.connect(self._run_search)
        search_row.addWidget(self.ed_isbn, stretch=1)

        self.btn_search = QtWidgets.QPushButton("Search")
        self.btn_search.clicked.connect(self._run_search)
        search_row.addWidget(self.btn_search)
        root.addLayout(search_row)

        # Options Row
        opt_row = QtWidgets.QHBoxLayout()
        self._prov_checks: dict[str, QtWidgets.QCheckBox] = {}
        for p in self.providers:
            chk = QtWidgets.QCheckBox(p)
            chk.setChecked(True)
            self._prov_checks[p] = chk
            opt_row.addWidget(chk)

        opt_row.addStretch(1)
        self.chk_refresh = QtWidgets.QCheckBox("Bypass cache")
        opt_row.addWidget(self.chk_refresh)
        self.chk_lock = QtWidgets.QCheckBox("Lock applied")
        self.chk_lock.setChecked(True)
        opt_row.addWidget(self.chk_lock)
        self.chk_force = QtWidgets.QCheckBox("Overwrite locked")
        opt_row.addWidget(self.chk_force)
        root.addLayout(opt_row)

        self.lbl_status = QtWidgets.QLabel("")
        self.lbl_status.setStyleSheet("color: gray; font-size: 11px;")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        # Results List
        self.list_results = QtWidgets.QListWidget()
        self.list_results.setAlternatingRowColors(True)
        self.list_results.itemDoubleClicked.connect(lambda _it: self._apply_selected())
        root.addWidget(self.list_results, stretch=1)

        # Footer Buttons
        foot = QtWidgets.QHBoxLayout()
        foot.addStretch(1)
        self.btn_apply = QtWidgets.QPushButton("Apply Selected Match")
        self.btn_apply.setEnabled(False)
        self.btn_apply.clicked.connect(self._apply_selected)
        foot.addWidget(self.btn_apply)
        btn_close = QtWidgets.QPushButton("Cancel")
        btn_close.clicked.connect(self.reject)
        foot.addWidget(btn_close)
        root.addLayout(foot)

        self.list_results.currentRowChanged.connect(
            lambda r: self.btn_apply.setEnabled(0 <= r < len(self._results))
        )

        QtCore.QTimer.singleShot(0, self._run_search)

    def _run_search(self) -> None:
        query = self.ed_query.text().strip()
        isbn = self.ed_isbn.text().strip()
        chosen_provs = [p for p, chk in self._prov_checks.items() if chk.isChecked()]
        if not query and not isbn:
            return
        if not chosen_provs:
            self.lbl_status.setText("Select at least one provider.")
            return

        self.btn_search.setEnabled(False)
        self.btn_apply.setEnabled(False)
        self.list_results.clear()
        self._results = []
        self.lbl_status.setText("Searching external providers...")
        QtWidgets.QApplication.processEvents()

        try:
            if self.remote_client is not None:
                data = self.remote_client.external_search(
                    self.library_id,
                    query,
                    isbn=isbn,
                    providers=chosen_provs,
                    limit_per_provider=6,
                    refresh=self.chk_refresh.isChecked(),
                )
            elif self.conn is not None:
                data = search_external_for_library(
                    self.conn,
                    self.library_id,
                    query,
                    isbn=isbn,
                    providers=chosen_provs,
                    limit_per_provider=6,
                    refresh=self.chk_refresh.isChecked(),
                )
            else:
                return
        except Exception as exc:
            self.lbl_status.setText(f"Search failed: {exc}")
            self.btn_search.setEnabled(True)
            return

        self.btn_search.setEnabled(True)
        errs = data.get("errors") or {}
        err_txt = " | ".join(f"{k}: {v}" for k, v in errs.items())
        self._results = list(data.get("results") or [])

        if not self._results:
            self.lbl_status.setText(err_txt or "No matches found.")
            return

        self.lbl_status.setText(
            f"Found {len(self._results)} match(es)." + (f" Warnings: {err_txt}" if err_txt else "")
        )
        for m in self._results:
            score_pct = int(round(float(m.get("score") or 0.0) * 100))
            yr = f" ({m['year']})" if m.get("year") else ""
            meta = " • ".join(
                x
                for x in (
                    str(m.get("media_format") or ""),
                    str(m.get("publisher") or ""),
                    ", ".join((m.get("authors") or [])[:3]),
                )
                if x
            )
            summary = str(m.get("summary") or "").replace("\n", " ")
            if len(summary) > 160:
                summary = summary[:160] + "…"
            lines = [f"[{m['provider']}] {m['title']}{yr}  ({score_pct}% match)"]
            if meta:
                lines.append(f"    {meta}")
            if summary:
                lines.append(f"    {summary}")
            self.list_results.addItem("\n".join(lines))
        self.list_results.setCurrentRow(0)

    def _apply_selected(self) -> None:
        row = self.list_results.currentRow()
        if not (0 <= row < len(self._results)):
            return
        match = self._results[row]
        try:
            if self.remote_client is not None:
                self.remote_client.apply_external_to_item(
                    self.item_id,
                    match,
                    lock_fields=self.chk_lock.isChecked(),
                    force_locked=self.chk_force.isChecked(),
                )
            elif self.conn is not None:
                apply_match_to_item(
                    self.conn,
                    self.item_id,
                    match,
                    lock_fields=self.chk_lock.isChecked(),
                    force_locked=self.chk_force.isChecked(),
                )
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Apply Failed", str(exc))
            return
        self.accept()


def get_local_library_external_providers(conn: sqlite3.Connection, library_id: int) -> list[str]:
    """Reads a library's opted-in external_providers list from local SQLite."""
    row = conn.execute(
        "SELECT external_providers_json FROM libraries WHERE id = ?;", (library_id,)
    ).fetchone()
    if not row or not row[0]:
        return []
    with contextlib.suppress(ValueError, TypeError):
        raw = json.loads(row[0])
        if isinstance(raw, list):
            return [str(p).strip().lower() for p in raw if str(p).strip()]
    return []
