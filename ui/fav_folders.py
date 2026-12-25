"""Qt dialogs and context-menu builders for local favorite folders."""

import sqlite3
from collections.abc import Callable
from typing import Any

from core.database import (
    create_favorite_folder,
    delete_favorite_folder,
    list_favorite_folders,
    rename_favorite_folder,
)
from core.qt_compat import QtCore, QtWidgets


def prompt_create_favorite_folder(
    parent: QtWidgets.QWidget, conn: sqlite3.Connection, *, user_id: int
) -> dict[str, Any] | None:
    """Prompts for a new favorite folder name and persists it to local SQLite."""
    name, ok = QtWidgets.QInputDialog.getText(parent, "New Favorite Folder", "Folder name:")
    clean = name.strip() if ok else ""
    if not clean:
        return None
    try:
        return create_favorite_folder(conn, user_id=user_id, name=clean)
    except ValueError as exc:
        QtWidgets.QMessageBox.warning(parent, "Favorite Folder Error", str(exc))
        return None


def open_manage_favorite_folders_dialog(
    parent: QtWidgets.QWidget,
    conn: sqlite3.Connection,
    *,
    user_id: int,
    on_folders_changed: Callable[[], None],
    on_results_changed: Callable[[], None],
) -> None:
    """Opens the modal Favorite Folders CRUD dialog."""
    dlg = QtWidgets.QDialog(parent)
    dlg.setWindowTitle("Manage Favorite Folders")
    dlg.resize(380, 340)
    lay = QtWidgets.QVBoxLayout(dlg)

    lst = QtWidgets.QListWidget()
    lay.addWidget(lst, stretch=1)

    def reload_list() -> None:
        on_folders_changed()
        data = list_favorite_folders(conn, user_id=user_id)
        lst.clear()
        for f in data.get("folders") or []:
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
        if prompt_create_favorite_folder(dlg, conn, user_id=user_id) is not None:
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
            rename_favorite_folder(conn, user_id=user_id, folder_id=fid, name=clean)
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(dlg, "Rename Error", str(exc))
            return
        reload_list()
        on_results_changed()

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
        delete_favorite_folder(conn, user_id=user_id, folder_id=fid)
        reload_list()
        on_results_changed()

    btn_new.clicked.connect(on_new)
    btn_ren.clicked.connect(on_rename)
    btn_del.clicked.connect(on_delete)
    btn_close.clicked.connect(dlg.accept)
    dlg.exec()


def populate_favorite_folder_menu(
    menu: QtWidgets.QMenu,
    *,
    item: dict[str, Any],
    folders: list[dict[str, Any]],
    unsorted_count: int,
    on_assign: Callable[[str, int, int], None],
    on_create_and_assign: Callable[[str, int], None],
    on_remove: Callable[[str, int], None],
    on_manage: Callable[[], None],
) -> None:
    """Populates a QMenu with Unsorted, user folders, '+ New Folder…', Remove, and Manage."""
    is_fav = bool(item.get("favorite"))
    cur_fid = item.get("favorite_folder_id")
    rel = str(item["rel_path"])
    hid = int(item.get("hidden") or 0)

    act_unsorted = menu.addAction(f"Unsorted ({unsorted_count:,})")
    act_unsorted.setCheckable(True)
    act_unsorted.setChecked(is_fav and cur_fid is None)
    act_unsorted.triggered.connect(lambda _=False, r=rel, h=hid: on_assign(r, h, 0))

    for f in folders:
        fid = int(f["id"])
        act = menu.addAction(f"{f['name']} ({int(f.get('item_count') or 0):,})")
        act.setCheckable(True)
        act.setChecked(is_fav and cur_fid == fid)
        act.triggered.connect(lambda _=False, r=rel, h=hid, target=fid: on_assign(r, h, target))

    menu.addSeparator()
    act_new = menu.addAction("+ New Folder…")
    act_new.triggered.connect(lambda _=False, r=rel, h=hid: on_create_and_assign(r, h))

    if is_fav:
        act_unfav = menu.addAction("Remove Favorite")
        act_unfav.triggered.connect(lambda _=False, r=rel, h=hid: on_remove(r, h))

    menu.addSeparator()
    act_mgr = menu.addAction("Manage Folders…")
    act_mgr.triggered.connect(on_manage)
