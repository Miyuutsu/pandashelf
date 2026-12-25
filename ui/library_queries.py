"""Pure-Python SQLite queries for browsing, filtering, facets, and reading progress (no Qt deps)."""

import shlex
import sqlite3
import time
from collections.abc import Iterable
from typing import Any

from core.config import NS_ORDER

SORT_SQL_MAP: dict[str, str] = {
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


def parse_search_tokens(text: str) -> list[str]:
    clean = text.strip()
    if not clean:
        return []
    try:
        return shlex.split(clean)
    except ValueError:
        return clean.split()


def count_indexed_items(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM items;").fetchone()
    return int(row["cnt"]) if row else 0


def list_all_item_paths(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    rows = conn.execute("SELECT id, rel_path FROM items ORDER BY id;").fetchall()
    return [(int(r["id"]), str(r["rel_path"])) for r in rows]


def find_item_id_by_rel(conn: sqlite3.Connection, rel_path: str) -> int | None:
    row = conn.execute("SELECT id FROM items WHERE rel_path = ?;", (rel_path,)).fetchone()
    return int(row["id"]) if row else None


def list_enabled_libraries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, slug, name FROM libraries WHERE enabled = 1 ORDER BY id ASC;"
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "slug": str(r["slug"] or r["name"] or r["id"]),
            "name": str(r["name"]),
        }
        for r in rows
    ]


def list_distinct_categories(conn: sqlite3.Connection, library_id: int | None = None) -> list[str]:
    if library_id is not None:
        rows = conn.execute(
            """
            SELECT DISTINCT category
            FROM items
            WHERE library_id = ? AND category IS NOT NULL AND category != ''
            ORDER BY category COLLATE NOCASE;
            """,
            (library_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT DISTINCT category
            FROM items
            WHERE category IS NOT NULL AND category != ''
            ORDER BY category COLLATE NOCASE;
            """
        ).fetchall()
    return [str(r["category"]) for r in rows]


def existing_tags_in_db(conn: sqlite3.Connection, tags: set[str]) -> set[str]:
    if not tags:
        return set()
    valid: set[str] = set()
    tlist = list(tags)
    for i in range(0, len(tlist), 900):
        chunk = tlist[i : i + 900]
        qm = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT DISTINCT full_tag FROM item_tags WHERE full_tag IN ({qm});",
            chunk,
        ).fetchall()
        valid.update(str(r["full_tag"]) for r in rows)
    return valid


def _build_where_clause(
    *,
    show_hidden: bool,
    fav_only: bool,
    fav_folder_id: int | None,
    library_id: int | None,
    category: str,
    include_tags: Iterable[str],
    exclude_tags: Iterable[str],
    search_text: str,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if not show_hidden:
        clauses.append("COALESCE(uf.hidden, 0) = 0")
    if fav_only:
        clauses.append("ufav.item_id IS NOT NULL")
        if fav_folder_id == 0:
            clauses.append("ufav.folder_id IS NULL")
        elif fav_folder_id is not None and fav_folder_id > 0:
            clauses.append("ufav.folder_id = ?")
            params.append(fav_folder_id)

    if library_id is not None:
        clauses.append("i.library_id = ?")
        params.append(library_id)

    if category and category != "All Categories":
        clauses.append("i.category = ?")
        params.append(category)

    for tag in sorted(include_tags):
        clauses.append(
            "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag = ?)"
        )
        params.append(tag)
    for tag in sorted(exclude_tags):
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag = ?)"
        )
        params.append(tag)

    for tok in parse_search_tokens(search_text):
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
            expr = (
                "EXISTS (SELECT 1 FROM item_tags it WHERE it.item_id = i.id AND it.full_tag LIKE ?)"
            )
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


def query_library_items(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    show_hidden: bool = False,
    fav_only: bool = False,
    fav_folder_id: int | None = None,
    continue_only: bool = False,
    library_id: int | None = None,
    category: str = "All Categories",
    include_tags: Iterable[str] = (),
    exclude_tags: Iterable[str] = (),
    search_text: str = "",
    sort_label: str = "Posted (Newest)",
    sync_matched_table: bool = True,
) -> list[dict[str, Any]]:
    """Queries matching library rows as plain dicts and optionally refreshes TEMP _matched IDs."""
    where_sql, params = _build_where_clause(
        show_hidden=show_hidden,
        fav_only=fav_only,
        fav_folder_id=fav_folder_id,
        library_id=library_id,
        category=category,
        include_tags=include_tags,
        exclude_tags=exclude_tags,
        search_text=search_text,
    )
    if continue_only:
        cont_clause = (
            "COALESCE(rp.completed, 0) = 0 AND "
            "(COALESCE(rp.page, 0) > 0 OR COALESCE(rp.progress_pct, 0) > 0 "
            "OR COALESCE(rp.location, '') != '')"
        )
        where_sql = f"{where_sql} AND {cont_clause}" if where_sql else f"WHERE {cont_clause}"
        order_sql = "rp.updated_at DESC, i.id DESC"
    else:
        order_sql = SORT_SQL_MAP.get(sort_label, "i.posted DESC, i.id DESC")

    sql = f"""
        SELECT
            i.id, i.library_id, i.rel_path, i.name, i.is_dir, i.size_bytes, i.fingerprint,
            i.source, i.source_id, i.gid, i.token,
            i.title, i.alt_title, i.series, i.volume, i.number,
            i.category, i.summary, i.publisher, i.isbn, i.language_iso, i.rtl, i.age_rating,
            i.posted, i.rating, i.filecount, i.artists_text, i.urls_json,
            CASE WHEN ufav.item_id IS NOT NULL THEN 1 ELSE 0 END AS favorite,
            COALESCE(uf.hidden, 0) AS hidden,
            CASE
                WHEN rp.page IS NOT NULL AND rp.page > 0 THEN rp.page - 1
                ELSE COALESCE(uf.last_page, 0)
            END AS last_page,
            COALESCE(i.media_type, 'comic') AS media_type,
            COALESCE(rp.progress_pct, 0.0) AS progress_pct,
            COALESCE(rp.completed, 0) AS completed,
            ufav.folder_id AS favorite_folder_id,
            COALESCE(ff.name, '') AS favorite_folder_name
        FROM items i
        LEFT JOIN user_flags uf ON uf.rel_path = i.rel_path
        LEFT JOIN user_favorites ufav ON ufav.item_id = i.id AND ufav.user_id = ?
        LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
        LEFT JOIN reading_progress rp ON rp.item_id = i.id AND rp.user_id = ?
        {where_sql}
        ORDER BY {order_sql};
    """
    cur = conn.cursor()
    rows = [dict(r) for r in cur.execute(sql, [user_id, user_id, user_id, *params]).fetchall()]

    if sync_matched_table:
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _matched (id INTEGER PRIMARY KEY);")
        cur.execute("DELETE FROM _matched;")
        if rows:
            cur.executemany("INSERT INTO _matched (id) VALUES (?);", [(r["id"],) for r in rows])
        conn.commit()
    return rows


def query_facets(
    conn: sqlite3.Connection,
    *,
    namespace: str = "All Tags",
    tag_filter: str = "",
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Aggregates tag counts over the current TEMP _matched item set."""
    clauses: list[str] = []
    params: list[Any] = []
    if namespace and namespace != "All Tags":
        clauses.append("it.ns = ?")
        params.append(namespace)
    clean_q = tag_filter.strip().lower()
    if clean_q:
        clauses.append("it.full_tag LIKE ?")
        params.append(f"%{clean_q}%")
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    cur = conn.cursor()
    cur.execute("CREATE TEMP TABLE IF NOT EXISTS _matched (id INTEGER PRIMARY KEY);")
    rows = cur.execute(
        f"""
        SELECT it.full_tag, it.tag, COUNT(*) AS cnt
        FROM item_tags it
        JOIN _matched m ON m.id = it.item_id
        {where_sql}
        GROUP BY it.full_tag
        ORDER BY cnt DESC, it.full_tag ASC
        LIMIT ?;
        """,
        [*params, int(limit)],
    ).fetchall()
    return [
        {"full_tag": str(r["full_tag"]), "tag": str(r["tag"]), "count": int(r["cnt"])} for r in rows
    ]


def get_item_tags_ordered(conn: sqlite3.Connection, item_id: int) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT ns, tag, full_tag FROM item_tags WHERE item_id = ?;", (item_id,)
    ).fetchall()
    ns_rank = {ns: idx for idx, ns in enumerate(NS_ORDER)}
    tags = [(str(r["ns"]), str(r["tag"]), str(r["full_tag"])) for r in rows]
    tags.sort(key=lambda t: (ns_rank.get(t[0], 99), t[2]))
    return tags


def get_quick_filter_tags(conn: sqlite3.Connection, item_id: int, limit: int = 25) -> list[str]:
    rows = conn.execute(
        """
        SELECT full_tag
        FROM item_tags
        WHERE item_id = ? AND ns IN ('author', 'artist', 'character', 'parody')
        ORDER BY ns, tag
        LIMIT ?;
        """,
        (item_id, int(limit)),
    ).fetchall()
    return [str(r["full_tag"]) for r in rows]


def get_item_open_state(
    conn: sqlite3.Connection, item_id: int, rel_path: str, *, user_id: int
) -> dict[str, Any]:
    """Reads live hidden, last_page (0-based), favorite, and folder state before opening a viewer."""
    state: dict[str, Any] = {
        "favorite": 0,
        "favorite_folder_id": None,
        "favorite_folder_name": "",
    }
    frow = conn.execute(
        "SELECT hidden, last_page FROM user_flags WHERE rel_path = ?;", (rel_path,)
    ).fetchone()
    if frow:
        state["hidden"] = int(frow["hidden"] or 0)
        state["last_page"] = int(frow["last_page"] or 0)

    rp_row = conn.execute(
        "SELECT page FROM reading_progress WHERE user_id = ? AND item_id = ?;",
        (user_id, item_id),
    ).fetchone()
    if rp_row and int(rp_row["page"] or 0) > 0:
        state["last_page"] = int(rp_row["page"]) - 1

    fav_row = conn.execute(
        """
        SELECT ufav.folder_id, COALESCE(ff.name, '') AS folder_name
        FROM user_favorites ufav
        LEFT JOIN favorite_folders ff ON ff.id = ufav.folder_id AND ff.user_id = ?
        WHERE ufav.user_id = ? AND ufav.item_id = ?;
        """,
        (user_id, user_id, item_id),
    ).fetchone()
    if fav_row:
        state["favorite"] = 1
        state["favorite_folder_id"] = (
            int(fav_row["folder_id"]) if fav_row["folder_id"] is not None else None
        )
        state["favorite_folder_name"] = str(fav_row["folder_name"] or "")
    return state


def save_last_pages_batch(
    conn: sqlite3.Connection,
    batch: list[tuple[str, int]],
    *,
    user_id: int,
    known_totals: dict[str, int] | None = None,
) -> None:
    """Persists 0-based last_page into user_flags and 1-based progress into reading_progress."""
    if not batch:
        return
    conn.executemany(
        """
        INSERT INTO user_flags (rel_path, last_page, fingerprint)
        VALUES (?, ?, COALESCE((SELECT fingerprint FROM items WHERE rel_path = ?), ''))
        ON CONFLICT(rel_path) DO UPDATE SET
            last_page = excluded.last_page,
            fingerprint = COALESCE(NULLIF(excluded.fingerprint, ''), user_flags.fingerprint);
        """,
        [(rel, page, rel) for rel, page in batch],
    )

    totals_map = known_totals or {}
    now = int(time.time())
    rp_rows: list[tuple[Any, ...]] = []
    for rel, page_idx in batch:
        irow = conn.execute(
            "SELECT id, filecount FROM items WHERE rel_path = ?;", (rel,)
        ).fetchone()
        if not irow:
            continue
        iid = int(irow["id"])
        total = max(int(irow["filecount"] or 0), int(totals_map.get(rel, 0)))
        page_num = max(1, int(page_idx) + 1)
        pct = min(100.0, round((page_num / total) * 100.0, 2)) if total > 0 else 0.0
        done = 1 if (total > 0 and page_num >= total) else 0
        rp_rows.append((user_id, iid, rel, page_num, total, f"page:{page_num}", pct, done, now))

    if rp_rows:
        conn.executemany(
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
    conn.commit()
