"""
Opt-in external metadata orchestration, SQLite caching, field locking, and local DB updates.

Strictly opt-in per library: no outbound requests are issued for libraries whose
`external_providers` list is empty.
"""

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
from datetime import UTC, datetime
from typing import Any

from core.config import EXTERNAL_METADATA_PROVIDERS
from core.providers import normalize_tag_list
from metadata.external_clients import (
    ExternalMatch,
    safe_float,
    safe_int,
    search_anilist,
    search_google_books,
    search_mangadex,
    search_openlibrary,
    search_ranobedb_api,
)
from metadata.library_indexer import sync_library_series
from metadata.ranobedb import clean_isbn, search_ranobedb_local

__all__ = [
    "ExternalMatch",
    "apply_match_to_item",
    "apply_match_to_series",
    "get_library_external_providers",
    "get_locked_fields",
    "resolve_allowed_providers",
    "search_external_for_library",
    "search_provider",
    "set_field_locks",
    "update_item_metadata",
    "update_series_metadata",
]

_CACHE_TTL_SECONDS = 7 * 86400
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|an?)\s+", re.IGNORECASE)
_EDITABLE_SERIES_FIELDS = ("title", "alt_title", "summary", "publisher", "status")
_EDITABLE_ITEM_STR_FIELDS = (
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
    "age_rating",
)


def _row_cursor(conn: sqlite3.Connection) -> sqlite3.Cursor:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur


def _infer_ranobedb_path(conn: sqlite3.Connection | None, explicit_path: str = "") -> str:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    if conn is not None:
        with contextlib.suppress(sqlite3.Error):
            for row in _row_cursor(conn).execute("PRAGMA database_list;"):
                if row["name"] == "main" and row["file"]:
                    cand = os.path.join(
                        os.path.dirname(os.path.abspath(str(row["file"]))), "ranobedb.sqlite"
                    )
                    if os.path.isfile(cand):
                        return cand
    return ""


def _cache_get(
    conn: sqlite3.Connection | None, provider: str, cache_key: str, *, ttl: int = _CACHE_TTL_SECONDS
) -> list[dict[str, Any]] | None:
    if conn is None:
        return None
    row = (
        _row_cursor(conn)
        .execute(
            "SELECT payload_json, fetched_at FROM metadata_cache WHERE provider = ? AND cache_key = ?;",
            (provider, cache_key),
        )
        .fetchone()
    )
    if not row or int(time.time()) - int(row["fetched_at"]) > ttl:
        return None
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(row["payload_json"])
        if isinstance(parsed, list):
            return parsed
    return None


def _cache_set(
    conn: sqlite3.Connection | None, provider: str, cache_key: str, matches: list[ExternalMatch]
) -> None:
    if conn is None:
        return
    payload = json.dumps([m.to_dict() for m in matches], ensure_ascii=False)
    with contextlib.suppress(sqlite3.Error):
        conn.execute(
            """
            INSERT INTO metadata_cache (provider, cache_key, payload_json, fetched_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider, cache_key) DO UPDATE SET
                payload_json = excluded.payload_json,
                fetched_at = excluded.fetched_at;
            """,
            (provider, cache_key, payload, int(time.time())),
        )
        conn.commit()


# ------------------------------------------------------------------
# Per-Library Guardrails & Search Dispatch
# ------------------------------------------------------------------
def get_library_external_providers(conn: sqlite3.Connection, library_id: int) -> list[str]:
    """Returns the opted-in external metadata providers for a library (empty = disabled)."""
    row = (
        _row_cursor(conn)
        .execute("SELECT external_providers_json FROM libraries WHERE id = ?;", (library_id,))
        .fetchone()
    )
    if not row or not row["external_providers_json"]:
        return []
    with contextlib.suppress(ValueError, TypeError):
        raw = json.loads(row["external_providers_json"])
        if isinstance(raw, list):
            return [
                str(p).strip().lower()
                for p in raw
                if str(p).strip().lower() in EXTERNAL_METADATA_PROVIDERS
            ]
    return []


def resolve_allowed_providers(
    conn: sqlite3.Connection,
    library_id: int,
    requested: list[str] | None = None,
) -> list[str]:
    """
    Validates requested providers against a library's opt-in configuration.
    Raises PermissionError if the library has external metadata disabled.
    """
    enabled = get_library_external_providers(conn, library_id)
    if not enabled:
        raise PermissionError(
            "External metadata lookup is disabled for this library. "
            "Add `external_providers = [...]` to its [[libraries]] block in pandashelf.toml to opt in."
        )
    if not requested:
        return enabled
    filtered = [p.strip().lower() for p in requested if p.strip().lower() in enabled]
    if not filtered:
        raise PermissionError(
            f"Requested provider(s) are not enabled for this library (allowed: {', '.join(enabled)})."
        )
    return filtered


def _context_cache_digest(authors: list[str] | None, alt_queries: list[str] | None) -> str:
    norm_a = sorted({a.strip().lower() for a in (authors or []) if a and a.strip()})
    norm_q = [q.strip().lower() for q in (alt_queries or []) if q and q.strip()]
    if not norm_a and not norm_q:
        return ""
    raw = json.dumps({"a": norm_a, "q": norm_q}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def search_provider(
    provider: str,
    query: str,
    *,
    isbn: str = "",
    isbns: list[str] | None = None,
    authors: list[str] | None = None,
    alt_queries: list[str] | None = None,
    target: str = "series",
    prefer_novel: bool = False,
    ranobedb_path: str = "",
    ranobedb_series_id: int | None = None,
    limit: int = 8,
    cache_conn: sqlite3.Connection | None = None,
    refresh: bool = False,
) -> list[ExternalMatch]:
    """Queries a single free external (or local RanobeDB) metadata provider with SQLite caching."""
    clean_q = query.strip()
    all_isbns = list(
        dict.fromkeys(clean_isbn(x) for x in [isbn, *(isbns or [])] if x and clean_isbn(x))
    )
    first_isbn = all_isbns[0] if all_isbns else ""
    if not clean_q and not all_isbns:
        return []

    if provider == "ranobedb":
        local_rdb = _infer_ranobedb_path(cache_conn, ranobedb_path)
        if local_rdb:
            rows = search_ranobedb_local(
                local_rdb,
                clean_q,
                isbns=all_isbns,
                authors=authors,
                alt_queries=alt_queries,
                target=target,
                ranobedb_series_id=ranobedb_series_id,
                limit=limit,
            )
            return [ExternalMatch(**row) for row in rows]

    ctx_sig = _context_cache_digest(authors, alt_queries)
    cache_key = (
        f"q={clean_q.lower()}|isbn={first_isbn}|lim={limit}|"
        f"tgt={target}|nov={int(prefer_novel)}|ctx={ctx_sig}"
    )
    if not refresh:
        cached = _cache_get(cache_conn, provider, cache_key)
        if cached is not None:
            return [ExternalMatch(**row) for row in cached]

    if provider == "ranobedb":
        matches = search_ranobedb_api(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "anilist":
        matches = search_anilist(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
            prefer_novel=prefer_novel,
        )
    elif provider == "mangadex":
        matches = search_mangadex(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "openlibrary":
        matches = search_openlibrary(
            clean_q,
            isbn=first_isbn,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "google_books":
        matches = search_google_books(
            clean_q,
            isbn=first_isbn,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    else:
        raise ValueError(f"Unknown external metadata provider: {provider}")

    _cache_set(cache_conn, provider, cache_key, matches)
    return matches


def search_external_for_library(
    conn: sqlite3.Connection,
    library_id: int,
    query: str,
    *,
    isbn: str = "",
    isbns: list[str] | None = None,
    authors: list[str] | None = None,
    alt_queries: list[str] | None = None,
    target: str = "series",
    prefer_novel: bool = False,
    ranobedb_path: str = "",
    ranobedb_series_id: int | None = None,
    providers: list[str] | None = None,
    limit_per_provider: int = 6,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Searches allowed external providers for an opted-in library.
    Raises PermissionError if the library has external metadata disabled.
    """
    allowed = resolve_allowed_providers(conn, library_id, requested=providers)
    results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}

    for prov in allowed:
        try:
            hits = search_provider(
                prov,
                query,
                isbn=isbn,
                isbns=isbns,
                authors=authors,
                alt_queries=alt_queries,
                target=target,
                prefer_novel=prefer_novel,
                ranobedb_path=ranobedb_path,
                ranobedb_series_id=ranobedb_series_id,
                limit=limit_per_provider,
                cache_conn=conn,
                refresh=refresh,
            )
            results.extend(h.to_dict() for h in hits)
        except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            errors[prov] = str(exc)

    results.sort(
        key=lambda r: (
            safe_float(r.get("score")),
            1 if r.get("provider") == "ranobedb" else 0,
            safe_float(r.get("rating")),
        ),
        reverse=True,
    )
    return {
        "providers": allowed,
        "query": query,
        "isbn": isbn,
        "results": results,
        "errors": errors,
    }


# ------------------------------------------------------------------
# Metadata Locking & Local DB Application Helpers
# ------------------------------------------------------------------
def get_locked_fields(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> set[str]:
    return {
        str(r["field_name"])
        for r in _row_cursor(conn).execute(
            "SELECT field_name FROM metadata_locks WHERE entity_type = ? AND entity_id = ?;",
            (entity_type, entity_id),
        )
    }


def set_field_locks(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    fields: list[str],
    *,
    locked: bool = True,
    commit: bool = True,
) -> list[str]:
    now = int(time.time())
    for fld in fields:
        clean = fld.strip()
        if not clean:
            continue
        if locked:
            conn.execute(
                """
                INSERT INTO metadata_locks (entity_type, entity_id, field_name, locked_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(entity_type, entity_id, field_name) DO UPDATE SET
                    locked_at = excluded.locked_at;
                """,
                (entity_type, entity_id, clean, now),
            )
        else:
            conn.execute(
                "DELETE FROM metadata_locks WHERE entity_type = ? AND entity_id = ? AND field_name = ?;",
                (entity_type, entity_id, clean),
            )
    if commit:
        conn.commit()
    return sorted(get_locked_fields(conn, entity_type, entity_id))


def _year_to_epoch(year: int) -> int:
    if year < 1970 or year > 2100:
        return 0
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp())


def _match_to_tag_pairs(match: dict[str, Any]) -> set[tuple[str, str]]:
    tags: set[tuple[str, str]] = set()
    tags.update(normalize_tag_list(match.get("authors") or [], default_ns="author"))
    tags.update(normalize_tag_list(match.get("artists") or [], default_ns="artist"))
    tags.update(normalize_tag_list(match.get("genres") or [], default_ns="genre"))
    tags.update(normalize_tag_list(match.get("tags") or [], default_ns="other"))
    if match.get("publisher"):
        tags.update(normalize_tag_list(str(match["publisher"]), default_ns="publisher"))
    if match.get("language_iso"):
        tags.add(("language", str(match["language_iso"]).lower()))
    return tags


def _make_sort_title(title: str) -> str:
    stripped = _LEADING_ARTICLE_RE.sub("", title.strip())
    return (stripped or title.strip()).lower()


def _replace_entity_locks(
    conn: sqlite3.Connection,
    entity_type: str,
    entity_id: int,
    allowed_fields: set[str],
    locked_fields: list[str],
) -> None:
    clean = [f.strip() for f in locked_fields if f.strip() in allowed_fields]
    conn.execute(
        "DELETE FROM metadata_locks WHERE entity_type = ? AND entity_id = ?;",
        (entity_type, entity_id),
    )
    now = int(time.time())
    if clean:
        conn.executemany(
            """
            INSERT OR REPLACE INTO metadata_locks (entity_type, entity_id, field_name, locked_at)
            VALUES (?, ?, ?, ?);
            """,
            [(entity_type, entity_id, f, now) for f in clean],
        )


def apply_match_to_series(
    conn: sqlite3.Connection,
    series_id: int,
    match: dict[str, Any],
    *,
    lock_fields: bool = True,
    force_locked: bool = False,
    propagate_tags: bool = True,
    commit: bool = True,
) -> dict[str, Any]:
    rcur = _row_cursor(conn)
    row = rcur.execute(
        """
        SELECT id, library_id, title, sort_title, alt_title, summary, publisher, status, external_ids_json
        FROM series
        WHERE id = ?;
        """,
        (series_id,),
    ).fetchone()
    if not row:
        raise KeyError(f"Series #{series_id} not found")

    locks = set() if force_locked else get_locked_fields(conn, "series", series_id)
    updated_fields: list[str] = []

    def _pick(col: str, cur_val: str, new_val: str) -> str:
        clean = (new_val or "").strip()
        if clean and col not in locks:
            updated_fields.append(col)
            return clean
        return cur_val

    new_title = _pick("title", str(row["title"] or ""), str(match.get("title") or ""))
    new_alt = _pick("alt_title", str(row["alt_title"] or ""), str(match.get("alt_title") or ""))
    new_sum = _pick("summary", str(row["summary"] or ""), str(match.get("summary") or ""))
    new_pub = _pick("publisher", str(row["publisher"] or ""), str(match.get("publisher") or ""))
    new_status = _pick("status", str(row["status"] or ""), str(match.get("status") or ""))
    new_sort_title = (
        _make_sort_title(new_title)
        if ("title" in updated_fields and "sort_title" not in locks)
        else str(row["sort_title"] or "")
    )

    ext_ids: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        ext_ids = json.loads(row["external_ids_json"] or "{}")
    if not isinstance(ext_ids, dict):
        ext_ids = {}
    prov = str(match.get("provider") or "").strip()
    ext_id = str(match.get("external_id") or "").strip()
    if prov and ext_id:
        ext_ids[prov] = {"id": ext_id, "url": str(match.get("url") or "")}

    conn.execute(
        """
        UPDATE series
        SET title = ?, sort_title = ?, alt_title = ?, summary = ?, publisher = ?, status = ?,
            external_ids_json = ?, updated_at = ?
        WHERE id = ?;
        """,
        (
            new_title,
            new_sort_title,
            new_alt,
            new_sum,
            new_pub,
            new_status,
            json.dumps(ext_ids, ensure_ascii=False),
            int(time.time()),
            series_id,
        ),
    )

    if lock_fields and updated_fields:
        set_field_locks(conn, "series", series_id, updated_fields, locked=True, commit=False)

    if propagate_tags:
        tag_pairs = _match_to_tag_pairs(match)
        creators = sorted({val for ns, val in tag_pairs if ns in ("author", "artist")})
        creators_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
        for irow in rcur.execute(
            "SELECT id, artists_text, publisher FROM items WHERE series_id = ?;", (series_id,)
        ).fetchall():
            iid = int(irow["id"])
            ilocks = get_locked_fields(conn, "item", iid)
            if "tags" not in ilocks and tag_pairs:
                conn.executemany(
                    "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                    [(iid, ns, val, f"{ns}:{val}") for ns, val in tag_pairs],
                )
            if creators_text and not irow["artists_text"]:
                conn.execute(
                    "UPDATE items SET artists_text = ? WHERE id = ?;", (creators_text, iid)
                )
            if new_pub and not irow["publisher"] and "publisher" not in ilocks:
                conn.execute("UPDATE items SET publisher = ? WHERE id = ?;", (new_pub, iid))

    if commit:
        conn.commit()
    return {
        "series_id": series_id,
        "updated_fields": updated_fields,
        "external_ids": ext_ids,
        "locked_fields": sorted(get_locked_fields(conn, "series", series_id)),
    }


def apply_match_to_item(
    conn: sqlite3.Connection,
    item_id: int,
    match: dict[str, Any],
    *,
    lock_fields: bool = True,
    force_locked: bool = False,
    commit: bool = True,
) -> dict[str, Any]:
    rcur = _row_cursor(conn)
    row = rcur.execute(
        """
        SELECT
            id, title, alt_title, summary, publisher, isbn, language_iso,
            rating, posted, artists_text, urls_json, extra_json
        FROM items
        WHERE id = ?;
        """,
        (item_id,),
    ).fetchone()
    if not row:
        raise KeyError(f"Item #{item_id} not found")

    locks = set() if force_locked else get_locked_fields(conn, "item", item_id)
    updated_fields: list[str] = []

    def _pick_str(col: str, cur_val: str, new_val: str) -> str:
        clean = (new_val or "").strip()
        if clean and col not in locks:
            updated_fields.append(col)
            return clean
        return cur_val

    new_title = _pick_str("title", str(row["title"] or ""), str(match.get("title") or ""))
    new_alt = _pick_str("alt_title", str(row["alt_title"] or ""), str(match.get("alt_title") or ""))
    new_sum = _pick_str("summary", str(row["summary"] or ""), str(match.get("summary") or ""))
    new_pub = _pick_str("publisher", str(row["publisher"] or ""), str(match.get("publisher") or ""))
    new_isbn = _pick_str("isbn", str(row["isbn"] or ""), str(match.get("isbn") or ""))
    new_lang = _pick_str(
        "language_iso", str(row["language_iso"] or ""), str(match.get("language_iso") or "")
    )

    new_rating = safe_float(row["rating"])
    cand_rating = safe_float(match.get("rating"))
    if cand_rating > 0 and "rating" not in locks:
        new_rating = max(0.0, min(5.0, cand_rating))
        updated_fields.append("rating")

    new_posted = safe_int(row["posted"])
    cand_year = safe_int(match.get("year"))
    if cand_year and not new_posted and "posted" not in locks:
        ep = _year_to_epoch(cand_year)
        if ep:
            new_posted = ep
            updated_fields.append("posted")

    urls: list[str] = []
    with contextlib.suppress(ValueError, TypeError):
        urls = json.loads(row["urls_json"] or "[]")
    if not isinstance(urls, list):
        urls = []
    cand_url = str(match.get("url") or "").strip()
    if cand_url and cand_url not in urls:
        urls.append(cand_url)

    extra: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        extra = json.loads(row["extra_json"] or "{}")
    if not isinstance(extra, dict):
        extra = {}
    prov = str(match.get("provider") or "").strip()
    ext_id = str(match.get("external_id") or "").strip()
    if prov and ext_id:
        ext_map = extra.get("external_ids")
        if not isinstance(ext_map, dict):
            ext_map = {}
        ext_map[prov] = {"id": ext_id, "url": cand_url}
        extra["external_ids"] = ext_map

    tag_pairs = _match_to_tag_pairs(match)
    artists_text = str(row["artists_text"] or "")
    if tag_pairs and "tags" not in locks:
        conn.executemany(
            "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
            [(item_id, ns, val, f"{ns}:{val}") for ns, val in tag_pairs],
        )
        creators = sorted(
            {
                str(r["tag"])
                for r in rcur.execute(
                    "SELECT tag FROM item_tags WHERE item_id = ? AND ns IN ('artist', 'author');",
                    (item_id,),
                )
            }
        )
        if creators:
            artists_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
        updated_fields.append("tags")

    conn.execute(
        """
        UPDATE items
        SET title = ?, alt_title = ?, title_jpn = ?, summary = ?, publisher = ?,
            isbn = ?, language_iso = ?, rating = ?, posted = ?, artists_text = ?,
            urls_json = ?, extra_json = ?
        WHERE id = ?;
        """,
        (
            new_title,
            new_alt,
            new_alt,
            new_sum,
            new_pub,
            new_isbn,
            new_lang,
            new_rating,
            new_posted,
            artists_text,
            json.dumps(urls, ensure_ascii=False),
            json.dumps(extra, ensure_ascii=False),
            item_id,
        ),
    )

    if lock_fields and updated_fields:
        set_field_locks(conn, "item", item_id, updated_fields, locked=True, commit=commit)
    elif commit:
        conn.commit()

    return {
        "item_id": item_id,
        "updated_fields": updated_fields,
        "locked_fields": sorted(get_locked_fields(conn, "item", item_id)),
    }


def update_series_metadata(
    conn: sqlite3.Connection,
    series_id: int,
    fields: dict[str, Any],
    *,
    locked_fields: list[str] | None = None,
    auto_lock_edited: bool = True,
) -> dict[str, Any]:
    """Manually edits series metadata and updates field locks."""
    row = (
        _row_cursor(conn)
        .execute(
            "SELECT title, sort_title, alt_title, summary, publisher, status FROM series WHERE id = ?;",
            (series_id,),
        )
        .fetchone()
    )
    if not row:
        raise KeyError(f"Series #{series_id} not found")

    cur = {
        k: str(row[k] or "")
        for k in ("title", "sort_title", "alt_title", "summary", "publisher", "status")
    }
    updated: list[str] = []
    for key in _EDITABLE_SERIES_FIELDS:
        if key in fields and fields[key] is not None:
            new_val = str(fields[key]).strip()
            if new_val != cur[key]:
                cur[key] = new_val
                updated.append(key)

    if "title" in updated and cur["title"]:
        cur["sort_title"] = _make_sort_title(cur["title"])

    conn.execute(
        """
        UPDATE series
        SET title = ?, sort_title = ?, alt_title = ?, summary = ?,
            publisher = ?, status = ?, updated_at = ?
        WHERE id = ?;
        """,
        (
            cur["title"],
            cur["sort_title"],
            cur["alt_title"],
            cur["summary"],
            cur["publisher"],
            cur["status"],
            int(time.time()),
            series_id,
        ),
    )

    valid_locks = set(_EDITABLE_SERIES_FIELDS) | {"sort_title", "cover_item_id"}
    if locked_fields is not None:
        _replace_entity_locks(conn, "series", series_id, valid_locks, locked_fields)
        conn.commit()
    elif auto_lock_edited and updated:
        set_field_locks(conn, "series", series_id, updated, locked=True)
    else:
        conn.commit()

    return {
        "series_id": series_id,
        "updated_fields": updated,
        "locked_fields": sorted(get_locked_fields(conn, "series", series_id)),
    }


def update_item_metadata(
    conn: sqlite3.Connection,
    item_id: int,
    fields: dict[str, Any],
    *,
    tags: list[str] | None = None,
    locked_fields: list[str] | None = None,
    auto_lock_edited: bool = True,
) -> dict[str, Any]:
    """Manually edits item metadata/tags, re-syncs series grouping if needed, and updates locks."""
    cols = [*_EDITABLE_ITEM_STR_FIELDS, "rating", "rtl", "artists_text", "library_id"]
    rcur = _row_cursor(conn)
    row = rcur.execute(f"SELECT {', '.join(cols)} FROM items WHERE id = ?;", (item_id,)).fetchone()
    if not row:
        raise KeyError(f"Item #{item_id} not found")

    cur = dict(row)
    updated: list[str] = []

    for key in _EDITABLE_ITEM_STR_FIELDS:
        if key in fields and fields[key] is not None:
            new_val = str(fields[key]).strip()
            if new_val != str(cur[key] or ""):
                cur[key] = new_val
                updated.append(key)

    if "rating" in fields and fields["rating"] is not None:
        try:
            new_rating = max(0.0, min(5.0, float(fields["rating"])))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid rating value") from exc
        if new_rating != float(cur["rating"] or 0.0):
            cur["rating"] = new_rating
            updated.append("rating")

    if "rtl" in fields:
        raw_rtl = fields["rtl"]
        new_rtl = None if raw_rtl is None else (1 if raw_rtl else 0)
        if new_rtl != cur["rtl"]:
            cur["rtl"] = new_rtl
            updated.append("rtl")

    artists_text = str(cur["artists_text"] or "")
    if tags is not None:
        tag_pairs = normalize_tag_list(tags, default_ns="other")
        conn.execute("DELETE FROM item_tags WHERE item_id = ?;", (item_id,))
        if tag_pairs:
            conn.executemany(
                "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                [(item_id, ns, val, f"{ns}:{val}") for ns, val in tag_pairs],
            )
        creators = sorted({val for ns, val in tag_pairs if ns in ("artist", "author")})
        artists_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
        updated.append("tags")

    conn.execute(
        """
        UPDATE items
        SET title = ?, alt_title = ?, title_jpn = ?, series = ?, volume = ?, number = ?,
            category = ?, summary = ?, publisher = ?, isbn = ?, language_iso = ?,
            age_rating = ?, rating = ?, rtl = ?, artists_text = ?
        WHERE id = ?;
        """,
        (
            str(cur["title"] or ""),
            str(cur["alt_title"] or ""),
            str(cur["alt_title"] or ""),
            str(cur["series"] or ""),
            str(cur["volume"] or ""),
            str(cur["number"] or ""),
            str(cur["category"] or ""),
            str(cur["summary"] or ""),
            str(cur["publisher"] or ""),
            str(cur["isbn"] or ""),
            str(cur["language_iso"] or ""),
            str(cur["age_rating"] or ""),
            float(cur["rating"] or 0.0),
            cur["rtl"],
            artists_text,
            item_id,
        ),
    )

    if "series" in updated:
        lib_id = int(cur["library_id"] or 1)
        lib_row = rcur.execute(
            "SELECT lib_type, series_mode FROM libraries WHERE id = ?;", (lib_id,)
        ).fetchone()
        if lib_row:
            sync_library_series(conn, lib_id, str(lib_row["lib_type"]), str(lib_row["series_mode"]))

    valid_locks = set(_EDITABLE_ITEM_STR_FIELDS) | {"rating", "rtl", "posted", "tags"}
    if locked_fields is not None:
        _replace_entity_locks(conn, "item", item_id, valid_locks, locked_fields)
        conn.commit()
    elif auto_lock_edited and updated:
        set_field_locks(conn, "item", item_id, updated, locked=True)
    else:
        conn.commit()

    sid_row = rcur.execute("SELECT series_id FROM items WHERE id = ?;", (item_id,)).fetchone()
    return {
        "item_id": item_id,
        "series_id": int(sid_row["series_id"])
        if sid_row and sid_row["series_id"] is not None
        else None,
        "updated_fields": updated,
        "locked_fields": sorted(get_locked_fields(conn, "item", item_id)),
    }
