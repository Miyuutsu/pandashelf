"""Tests for local SQLite schema, favorites, progress, search, and facets."""

import sqlite3
from pathlib import Path

from core.config import LibraryConfig
from core.database import (
    create_favorite_folder,
    delete_favorite_folder,
    init_local_db,
    list_favorite_folders,
    rename_favorite_folder,
    set_user_flag,
    sync_libraries_table,
)
from ui.library_queries import (
    get_item_open_state,
    query_facets,
    query_library_items,
    save_last_pages_batch,
)


def _seed_sample_db(tmp_path: Path) -> tuple[sqlite3.Connection, dict[str, int]]:
    conn = init_local_db(str(tmp_path / "local_library.sqlite"))
    libs = (
        LibraryConfig(slug="completed", name="Doujinshi", root_dir=str(tmp_path / "Completed")),
        LibraryConfig(
            slug="books", name="Light Novels", root_dir=str(tmp_path / "Books"), lib_type="book"
        ),
    )
    lib_ids = sync_libraries_table(conn, libs)

    items = [
        (
            lib_ids["completed"],
            "Completed/alpha.cbz",
            "alpha.cbz",
            "ehentai",
            "101",
            "Alpha Adventure",
            "Doujinshi",
            "Artist One",
            "",
            "",
            20,
            1000,
        ),
        (
            lib_ids["books"],
            "books/ngnl_01.epub",
            "ngnl_01.epub",
            "epub",
            "",
            "No Game No Life Vol. 1",
            "Light Novel",
            "Yuu Kamiya",
            "Yen Press",
            "9780316383110",
            250,
            2000,
        ),
    ]
    item_ids: dict[str, int] = {}
    for row in items:
        cur = conn.execute(
            """
            INSERT INTO items (
                library_id, rel_path, name, source, source_id, title,
                category, artists_text, publisher, isbn, filecount, posted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            row,
        )
        item_ids[row[1]] = int(cur.lastrowid or 0)

    conn.executemany(
        "INSERT INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
        [
            (item_ids["Completed/alpha.cbz"], "artist", "artist one", "artist:artist one"),
            (item_ids["Completed/alpha.cbz"], "language", "english", "language:english"),
            (item_ids["books/ngnl_01.epub"], "author", "yuu kamiya", "author:yuu kamiya"),
            (item_ids["books/ngnl_01.epub"], "genre", "fantasy", "genre:fantasy"),
        ],
    )
    conn.commit()
    return conn, item_ids


def test_library_sync_disables_removed_slugs(tmp_path: Path) -> None:
    conn, _ = _seed_sample_db(tmp_path)
    try:
        only_one = (LibraryConfig(slug="completed", name="Doujinshi", root_dir=str(tmp_path)),)
        sync_libraries_table(conn, only_one)
        rows = {
            r["slug"]: r["enabled"] for r in conn.execute("SELECT slug, enabled FROM libraries;")
        }
        assert rows == {"completed": 1, "books": 0}
    finally:
        conn.close()


def test_favorites_folders_and_flags(tmp_path: Path) -> None:
    conn, item_ids = _seed_sample_db(tmp_path)
    try:
        iid = item_ids["Completed/alpha.cbz"]
        folder = create_favorite_folder(conn, user_id=1, name="Top Picks")
        renamed = rename_favorite_folder(
            conn, user_id=1, folder_id=folder["id"], name="Hall of Fame"
        )
        assert renamed is not None and renamed["name"] == "Hall of Fame"

        res = set_user_flag(conn, iid, user_id=1, favorite=True, favorite_folder_id=folder["id"])
        assert res is not None
        assert res["favorite"] is True
        assert res["favorite_folder_id"] == folder["id"]
        assert res["favorite_folder_name"] == "Hall of Fame"

        # Toggling hidden alone preserves existing favorite folder assignment
        res_hid = set_user_flag(conn, iid, user_id=1, hidden=True)
        assert res_hid is not None
        assert res_hid["hidden"] is True
        assert res_hid["favorite_folder_id"] == folder["id"]

        # Deleting a folder moves its items to Unsorted instead of unfavoriting them
        assert delete_favorite_folder(conn, user_id=1, folder_id=folder["id"]) is True
        summary = list_favorite_folders(conn, user_id=1)
        assert summary["total_favorites"] == 1
        assert summary["unsorted_count"] == 1
    finally:
        conn.close()


def test_search_facets_and_continue_reading(tmp_path: Path) -> None:
    conn, item_ids = _seed_sample_db(tmp_path)
    try:
        # ISBN, publisher, and negation search tokens
        by_isbn = query_library_items(conn, user_id=1, search_text="isbn:9780316383110")
        assert [r["rel_path"] for r in by_isbn] == ["books/ngnl_01.epub"]

        by_pub = query_library_items(conn, user_id=1, search_text='"Yen Press"')
        assert [r["rel_path"] for r in by_pub] == ["books/ngnl_01.epub"]

        negated = query_library_items(conn, user_id=1, search_text="-genre:fantasy")
        assert [r["rel_path"] for r in negated] == ["Completed/alpha.cbz"]

        # Facets reflect the active _matched table from the last query
        facets = query_facets(conn, namespace="All Tags")
        assert {f["full_tag"] for f in facets} == {"artist:artist one", "language:english"}

        # Progress persistence syncs 0-based last_page and Continue Reading filter
        save_last_pages_batch(
            conn,
            [("Completed/alpha.cbz", 9)],  # 0-based page 9 => 1-based page 10 of 20 (50%)
            user_id=1,
            known_totals={"Completed/alpha.cbz": 20},
        )
        cont = query_library_items(conn, user_id=1, continue_only=True)
        assert [r["rel_path"] for r in cont] == ["Completed/alpha.cbz"]
        assert cont[0]["last_page"] == 9
        assert cont[0]["progress_pct"] == 50.0

        open_state = get_item_open_state(
            conn, item_ids["Completed/alpha.cbz"], "Completed/alpha.cbz", user_id=1
        )
        assert open_state["last_page"] == 9
    finally:
        conn.close()
