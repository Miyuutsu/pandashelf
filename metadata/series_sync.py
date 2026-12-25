"""Series grouping, cover assignment, and orphan cleanup for local_library.sqlite."""

import re
import sqlite3
import time
from collections import defaultdict
from typing import Any

from core.utils import natural_path_key

_SERIES_SLUG_RE = re.compile(r"[^a-z0-9]+")
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|an?)\s+", re.IGNORECASE)


def slugify_series(title: str) -> str:
    slug = _SERIES_SLUG_RE.sub("-", title.strip().lower()).strip("-")
    return slug or "untitled"


def make_sort_title(title: str) -> str:
    stripped = _LEADING_ARTICLE_RE.sub("", title.strip())
    return (stripped or title.strip()).lower()


def sync_library_series(
    conn: sqlite3.Connection, lib_id: int, lib_type: str, series_mode: str = "auto"
) -> None:
    """Rebuilds series membership for one library while honoring series metadata_locks."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row

    rows = cur.execute(
        """
        SELECT id, name, title, alt_title, series, summary, publisher, sort_order
        FROM items
        WHERE library_id = ?;
        """,
        (lib_id,),
    ).fetchall()

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ungrouped_ids: list[int] = []

    for row in rows:
        iid = int(row["id"])
        s_title = str(row["series"] or "").strip()
        if series_mode == "flat":
            s_title = ""
        elif not s_title and lib_type == "book" and series_mode != "metadata_only":
            s_title = str(row["title"] or row["name"] or "").strip()
        if not s_title:
            ungrouped_ids.append(iid)
            continue
        grouped[slugify_series(s_title)].append(
            {
                "id": iid,
                "name": str(row["name"] or ""),
                "alt_title": str(row["alt_title"] or ""),
                "s_title": s_title,
                "summary": str(row["summary"] or ""),
                "publisher": str(row["publisher"] or ""),
                "sort_order": float(row["sort_order"] or 0.0),
            }
        )

    series_locks: dict[int, set[str]] = defaultdict(set)
    for row in cur.execute(
        "SELECT entity_id, field_name FROM metadata_locks WHERE entity_type = 'series';"
    ):
        series_locks[int(row["entity_id"])].add(str(row["field_name"]))

    now = int(time.time())
    active_series_ids: set[int] = set()

    for slug, members in grouped.items():
        members.sort(
            key=lambda m: (
                0 if m["sort_order"] > 0 else 1,
                m["sort_order"],
                natural_path_key(m["name"]),
            )
        )
        cover_item_id = members[0]["id"]
        s_title = members[0]["s_title"]
        sort_title = make_sort_title(s_title)
        alt_title = next((m["alt_title"] for m in members if m["alt_title"]), "")
        summary = next((m["summary"] for m in members if m["summary"]), "")
        publisher = next((m["publisher"] for m in members if m["publisher"]), "")

        existing = cur.execute(
            """
            SELECT id, title, sort_title, alt_title, summary, publisher, cover_item_id
            FROM series
            WHERE library_id = ? AND slug = ?;
            """,
            (lib_id, slug),
        ).fetchone()

        if existing:
            sid = int(existing["id"])
            locks = series_locks.get(sid, set())
            member_ids = {m["id"] for m in members}
            new_title = str(existing["title"]) if "title" in locks else s_title
            new_sort = (
                str(existing["sort_title"]) if "sort_title" in locks else make_sort_title(new_title)
            )
            new_alt = (
                existing["alt_title"] if ("alt_title" in locks or not alt_title) else alt_title
            )
            new_sum = existing["summary"] if ("summary" in locks or not summary) else summary
            new_pub = (
                existing["publisher"] if ("publisher" in locks or not publisher) else publisher
            )
            old_cover = existing["cover_item_id"]
            new_cover = (
                old_cover
                if ("cover_item_id" in locks and old_cover in member_ids)
                or (old_cover in member_ids and old_cover is not None)
                else cover_item_id
            )
            cur.execute(
                """
                UPDATE series
                SET title = ?, sort_title = ?, alt_title = ?, summary = ?,
                    publisher = ?, cover_item_id = ?, updated_at = ?
                WHERE id = ?;
                """,
                (new_title, new_sort, new_alt, new_sum, new_pub, new_cover, now, sid),
            )
        else:
            cur.execute(
                """
                INSERT INTO series (
                    library_id, slug, title, sort_title, alt_title,
                    summary, publisher, cover_item_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    lib_id,
                    slug,
                    s_title,
                    sort_title,
                    alt_title,
                    summary,
                    publisher,
                    cover_item_id,
                    now,
                ),
            )
            sid = int(cur.lastrowid or 0)

        active_series_ids.add(sid)
        cur.executemany(
            "UPDATE items SET series_id = ? WHERE id = ? AND (series_id IS NULL OR series_id != ?);",
            [(sid, m["id"], sid) for m in members],
        )

    if ungrouped_ids:
        for i in range(0, len(ungrouped_ids), 900):
            chunk = ungrouped_ids[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            cur.execute(
                f"UPDATE items SET series_id = NULL WHERE id IN ({qm}) AND series_id IS NOT NULL;",
                chunk,
            )

    existing_sids = {
        int(r["id"]) for r in cur.execute("SELECT id FROM series WHERE library_id = ?;", (lib_id,))
    }
    orphan_sids = list(existing_sids - active_series_ids)
    if orphan_sids:
        for i in range(0, len(orphan_sids), 900):
            chunk = orphan_sids[i : i + 900]
            qm = ",".join("?" for _ in chunk)
            cur.execute(
                f"DELETE FROM metadata_locks WHERE entity_type = 'series' AND entity_id IN ({qm});",
                chunk,
            )
            cur.execute(f"DELETE FROM series WHERE id IN ({qm});", chunk)
