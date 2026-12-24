"""Resumable, rate-limited E-Hentai / ExHentai search discovery into a standalone SQLite DB."""

import contextlib
import hashlib
import html
import json
import os
import random
import re
import signal
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Any

from modules.config import TAG_COLS, AppPaths
from modules.database import open_master_ro
from modules.state_db import open_wal_db

API_URL = "https://api.e-hentai.org/api.php"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"

# E-Hentai f_cats bitmask excludes categories whose bit is set
EH_CATEGORY_BITS: dict[str, int] = {
    "misc": 1,
    "doujinshi": 2,
    "manga": 4,
    "artist cg": 8,
    "game cg": 16,
    "image set": 32,
    "cosplay": 64,
    "asian porn": 128,
    "non-h": 256,
    "western": 512,
}
ALL_CATS_MASK = sum(EH_CATEGORY_BITS.values())  # 1023

GALLERY_LINK_RE = re.compile(
    r"https?://(?:e-hentai|exhentai)\.org/g/(\d+)/([0-9a-fA-F]{10})/?",
    re.IGNORECASE,
)
NEXT_LINK_RE_1 = re.compile(
    r"""<a\b[^>]*\bid=["'](?:u|d)next["'][^>]*\bhref=["']([^"']+)["']""",
    re.IGNORECASE,
)
NEXT_LINK_RE_2 = re.compile(
    r"""<a\b[^>]*\bhref=["']([^"']+)["'][^>]*\bid=["'](?:u|d)next["']""",
    re.IGNORECASE,
)

BAN_MARKERS = (
    "your ip address has been temporarily banned",
    "ip address has been temporarily banned",
    "excessive pageloads",
    "you are opening pages too fast",
    "ban expires in",
    "this ip address has been banned",
)

TAG_COL_SET = set(TAG_COLS)
MAX_EH_SEARCH_LEN = 190


class DiscoverAbortError(RuntimeError):
    """Raised when the remote site signals a ban, Sad Panda, or auth failure."""


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_int_or_none(val: Any) -> int | None:
    try:
        v = int(val)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _init_discover_db(db_path: str) -> sqlite3.Connection:
    """Initializes a db-merge-compatible discovery DB with resumable query cursors."""
    conn = open_wal_db(db_path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gallery (
            gid INTEGER PRIMARY KEY NOT NULL, token TEXT, archiver_key TEXT, title TEXT,
            title_jpn TEXT, posted INTEGER, uploader TEXT, category TEXT, rating FLOAT,
            thumb TEXT, thumbnail_id INTEGER, filesize INTEGER, filecount INTEGER,
            torrentcount INTEGER, torrents TEXT, artist TEXT, `group` TEXT, parody TEXT,
            `character` TEXT, female TEXT, male TEXT, language TEXT, mixed TEXT, other TEXT,
            cosplayer TEXT, rest TEXT, root_gid INTEGER, parent_gid INTEGER, parent_key TEXT,
            first_gid INTEGER, first_key TEXT, current_gid INTEGER, current_key TEXT,
            expunged INTEGER, disowned INTEGER, removed INTEGER, replaced INTEGER,
            bytorrent INTEGER, dumped INTEGER
        );
        CREATE TABLE IF NOT EXISTS tag (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS gid_tid (
            gid INTEGER NOT NULL,
            tid INTEGER NOT NULL,
            UNIQUE(gid, tid)
        );
        CREATE TABLE IF NOT EXISTS torrent (
            id INTEGER, gid INTEGER, name TEXT, hash TEXT, added INTEGER,
            tsize INTEGER, fsize INTEGER, addedstr TEXT, fsizestr TEXT,
            uploader TEXT, expunged INTEGER,
            UNIQUE(gid, hash)
        );
        CREATE TABLE IF NOT EXISTS thumbnail (
            id INTEGER PRIMARY KEY, thumb TEXT, ph0 INTEGER, ph1 INTEGER,
            ph2 INTEGER, ph3 INTEGER, bitcount INTEGER
        );

        CREATE TABLE IF NOT EXISTS discover_queries (
            query_key TEXT PRIMARY KEY,
            site TEXT NOT NULL,
            query_text TEXT NOT NULL,
            f_cats INTEGER NOT NULL DEFAULT 0,
            only_torrents INTEGER NOT NULL DEFAULT 0,
            next_cursor TEXT NOT NULL DEFAULT '',
            high_water_gid INTEGER NOT NULL DEFAULT 0,
            lowest_gid INTEGER NOT NULL DEFAULT 0,
            backfill_done INTEGER NOT NULL DEFAULT 0,
            pages_fetched INTEGER NOT NULL DEFAULT 0,
            gids_found INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS discover_candidates (
            gid INTEGER PRIMARY KEY,
            token TEXT NOT NULL,
            query_key TEXT NOT NULL DEFAULT '',
            fetched INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            discovered_at INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS gallery_posted ON gallery(posted DESC);
        CREATE INDEX IF NOT EXISTS gallery_category ON gallery(category);
        CREATE INDEX IF NOT EXISTS tag_name ON tag(name);
        CREATE INDEX IF NOT EXISTS gid_tid_tid_gid ON gid_tid(tid, gid);
        CREATE INDEX IF NOT EXISTS torrent_gid ON torrent(gid);
        CREATE INDEX IF NOT EXISTS torrent_hash ON torrent(hash);
        CREATE INDEX IF NOT EXISTS idx_cand_fetched ON discover_candidates(fetched, gid DESC);
    """)
    conn.commit()
    return conn


def _compute_f_cats(config: dict[str, Any], dcfg: dict[str, Any], args: Any) -> int:
    if args.all_categories:
        return 0
    if args.f_cats is not None:
        return max(0, min(ALL_CATS_MASK, int(args.f_cats)))
    cfg_fcats = dcfg.get("f_cats")
    if isinstance(cfg_fcats, int) and cfg_fcats > 0:
        return min(ALL_CATS_MASK, cfg_fcats)
    if not bool(dcfg.get("use_filter_categories", True)):
        return 0

    inc = config.get("filters", {}).get("include_categories") or []
    if not inc:
        return 0
    keep_mask = 0
    for cat in inc:
        bit = EH_CATEGORY_BITS.get(str(cat).strip().lower())
        if bit:
            keep_mask |= bit
    if keep_mask == 0:
        return 0
    return ALL_CATS_MASK ^ keep_mask


def _build_cookie_header(dcfg: dict[str, Any]) -> str:
    env_raw = (
        os.environ.get("PANDASHELF_EH_COOKIE")
        or os.environ.get("EXH_COOKIE")
        or os.environ.get("EH_COOKIE")
        or ""
    ).strip()
    if env_raw:
        return env_raw

    cfg_raw = str(dcfg.get("cookie") or "").strip()
    if cfg_raw:
        return cfg_raw

    parts: list[str] = []
    for key, env_key in (
        ("ipb_member_id", "EH_IPB_MEMBER_ID"),
        ("ipb_pass_hash", "EH_IPB_PASS_HASH"),
        ("igneous", "EH_IGNEOUS"),
        ("sk", "EH_SK"),
    ):
        val = (os.environ.get(env_key) or str(dcfg.get(key) or "")).strip()
        if val:
            parts.append(f"{key}={val}")
    return "; ".join(parts)


def _norm_ordered_list(raw: Any) -> list[str]:
    if not raw:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        s = str(x).strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _norm_ordered_langs(raw: Any) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tok in _norm_ordered_list(raw):
        full = tok if tok.startswith("language:") else f"language:{tok}"
        if full not in seen:
            seen.add(full)
            out.append(full)
    return out


def _format_eh_tag(token: str, prefix: str = "") -> str:
    s = token.strip().lower()
    if ":" in s:
        ns, val = s.split(":", 1)
        ns = ns.strip()
        val = val.strip().replace('"', "")
        if any(ch.isspace() for ch in val):
            return f'{prefix}{ns}:"{val}$"'
        return f"{prefix}{ns}:{val}$"
    val = s.replace('"', "")
    if any(ch.isspace() for ch in val):
        return f'{prefix}"{val}$"'
    return f"{prefix}{val}$"


def _cats_to_fcats(keep_cats: set[str]) -> int:
    if not keep_cats or keep_cats >= set(EH_CATEGORY_BITS):
        return 0
    keep_mask = 0
    for cat in keep_cats:
        keep_mask |= EH_CATEGORY_BITS.get(cat, 0)
    return ALL_CATS_MASK ^ keep_mask if keep_mask else 0


def _build_queries_from_rule(
    req_all: list[str],
    req_any: list[str],
    req_lang: list[str],
    exc_any: list[str],
    max_len: int = MAX_EH_SEARCH_LEN,
) -> list[tuple[str, int]]:
    """Compiles one filter rule into (f_search_string, omitted_exclude_count) tuples."""
    base_req = [_format_eh_tag(t) for t in sorted(req_all)]
    variants: list[list[str]] = []

    if len(req_any) > 1 and len(req_lang) > 1:
        # E-Hentai supports only one '~' OR-group per query; expand the smaller list
        if len(req_lang) <= len(req_any):
            or_terms = [_format_eh_tag(t, "~") for t in sorted(req_any)]
            for lg in sorted(req_lang):
                variants.append([*base_req, _format_eh_tag(lg), *or_terms])
        else:
            or_terms = [_format_eh_tag(lg, "~") for lg in sorted(req_lang)]
            for t in sorted(req_any):
                variants.append([*base_req, _format_eh_tag(t), *or_terms])
    else:
        terms = list(base_req)
        if len(req_lang) == 1:
            terms.append(_format_eh_tag(req_lang[0]))
        elif len(req_lang) > 1:
            terms.extend(_format_eh_tag(lg, "~") for lg in sorted(req_lang))

        if len(req_any) == 1:
            terms.append(_format_eh_tag(req_any[0]))
        elif len(req_any) > 1:
            terms.extend(_format_eh_tag(t, "~") for t in sorted(req_any))
        variants.append(terms)

    compiled: list[tuple[str, int]] = []
    for raw_terms in variants:
        dedup_terms: list[str] = []
        seen_t: set[str] = set()
        for t in raw_terms:
            if t not in seen_t:
                seen_t.add(t)
                dedup_terms.append(t)

        q = " ".join(dedup_terms)
        omitted = 0
        for exc in exc_any:
            if ":" not in exc and len(exc) < 3:
                omitted += 1
                continue
            neg_tok = _format_eh_tag(exc, "-")
            cand = f"{q} {neg_tok}" if q else neg_tok
            if len(cand) <= max_len:
                q = cand
            else:
                omitted += 1
        compiled.append((q, omitted))

    return compiled


def _compile_filter_jobs(
    config: dict[str, Any], dcfg: dict[str, Any], args: Any
) -> list[tuple[str, str, int, int]]:
    """
    Compiles [filters] + [filters.categories.*] into deterministic
    (label, query_text, f_cats, omitted_excludes) jobs.
    """
    fcfg = config.get("filters") or {}
    if not isinstance(fcfg, dict):
        return []

    raw_inc = _norm_ordered_list(fcfg.get("include_categories"))
    raw_cats_cfg = fcfg.get("categories") if isinstance(fcfg.get("categories"), dict) else {}
    cat_overrides = {
        str(k).strip().lower(): v for k, v in raw_cats_cfg.items() if isinstance(v, dict)
    }

    def _extract_rule(raw: dict[str, Any]) -> tuple[list[str], list[str], list[str], list[str]]:
        return (
            _norm_ordered_list(raw.get("required_all_tags")),
            _norm_ordered_list(raw.get("required_any_tags")),
            _norm_ordered_langs(raw.get("require_any_language")),
            _norm_ordered_list(raw.get("exclude_any_tags", raw.get("exclude_tags"))),
        )

    global_rule = _extract_rule(fcfg)
    has_any_rule = bool(raw_inc or cat_overrides or any(global_rule))
    if not has_any_rule:
        return []

    # Explicit --f-cats / --all-categories overrides category splitting
    if args.f_cats is not None or args.all_categories:
        forced_fcats = _compute_f_cats(config, dcfg, args)
        return [
            ("filters", q, forced_fcats, omitted)
            for q, omitted in _build_queries_from_rule(*global_rule)
        ]

    target_cats = (
        {c for c in raw_inc if c in EH_CATEGORY_BITS} if raw_inc else set(EH_CATEGORY_BITS)
    )
    if not target_cats:
        target_cats = set(EH_CATEGORY_BITS)

    grouped: dict[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]],
        tuple[set[str], tuple[list[str], list[str], list[str], list[str]]],
    ] = {}

    for cat in sorted(target_cats):
        merged = dict(fcfg)
        ov = cat_overrides.get(cat)
        if ov:
            for k, v in ov.items():
                if k == "exclude_tags" and "exclude_any_tags" not in ov:
                    merged["exclude_any_tags"] = v
                else:
                    merged[k] = v
        rule = _extract_rule(merged)
        sig = (
            tuple(sorted(rule[0])),
            tuple(sorted(rule[1])),
            tuple(sorted(rule[2])),
            tuple(rule[3]),
        )
        if sig not in grouped:
            grouped[sig] = (set(), rule)
        grouped[sig][0].add(cat)

    jobs: list[tuple[str, str, int, int]] = []
    for cats_in_group, rule in grouped.values():
        g_fcats = _cats_to_fcats(cats_in_group)
        if cats_in_group >= set(EH_CATEGORY_BITS):
            label = "filters:all"
        else:
            label = "filters:" + ",".join(sorted(cats_in_group))
        for q, omitted in _build_queries_from_rule(*rule):
            jobs.append((label, q, g_fcats, omitted))
    return jobs


def _make_query_key(site: str, query_text: str, f_cats: int, only_torrents: bool) -> str:
    raw = f"{site}|{query_text.strip()}|{f_cats}|{int(only_torrents)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _build_search_url(
    site: str,
    query_text: str,
    *,
    f_cats: int,
    only_torrents: bool,
    next_cursor: str = "",
) -> str:
    host = "exhentai.org" if site == "exhentai" else "e-hentai.org"
    params: list[tuple[str, str]] = []
    if next_cursor:
        params.append(("next", next_cursor))
    if f_cats > 0:
        params.append(("f_cats", str(f_cats)))
    if query_text.strip():
        params.append(("f_search", query_text.strip()))
    if only_torrents:
        params.append(("advsearch", "1"))
        params.append(("f_sto", "on"))
    qs = urllib.parse.urlencode(params)
    return f"https://{host}/?{qs}" if qs else f"https://{host}/"


def _fetch_search_page(url: str, cookie_header: str, site: str) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.8",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429, 503, 509):
            raise DiscoverAbortError(
                f"Site returned HTTP {exc.code} ({exc.reason}) — aborting to protect IP."
            ) from exc
        raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from exc

    if not raw or (ctype and "html" not in ctype and "text" not in ctype):
        if site == "exhentai":
            raise DiscoverAbortError(
                "ExHentai returned Sad Panda or non-HTML content — verify ipb_member_id, "
                "ipb_pass_hash, and igneous cookies."
            )
        raise DiscoverAbortError(
            f"Unexpected non-HTML response (Content-Type: {ctype or 'empty'})."
        )

    text = raw.decode("utf-8", errors="replace")
    low = text.lower()
    for marker in BAN_MARKERS:
        if marker in low:
            raise DiscoverAbortError(
                f"Detected rate-limit/ban notice ('{marker}') — aborting cleanly."
            )
    if site == "exhentai" and len(text) < 500 and "<html" not in low:
        raise DiscoverAbortError(
            "ExHentai returned empty/minimal page — check authentication cookies."
        )
    return text


def _parse_search_html(page_html: str) -> tuple[list[tuple[int, str]], str]:
    """Returns (ordered unique [(gid, token), ...], next_cursor_or_empty)."""
    found: list[tuple[int, str]] = []
    seen: set[int] = set()
    for m in GALLERY_LINK_RE.finditer(page_html):
        gid = int(m.group(1))
        tok = m.group(2).lower()
        if gid not in seen:
            seen.add(gid)
            found.append((gid, tok))

    next_cursor = ""
    m_next = NEXT_LINK_RE_1.search(page_html) or NEXT_LINK_RE_2.search(page_html)
    if m_next:
        href = html.unescape(m_next.group(1))
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
        vals = qs.get("next") or []
        if vals:
            next_cursor = vals[0].strip()

    return found, next_cursor


def _existing_gids(conn: sqlite3.Connection | None, gids: list[int]) -> set[int]:
    if conn is None or not gids:
        return set()
    out: set[int] = set()
    for i in range(0, len(gids), 900):
        chunk = gids[i : i + 900]
        qm = ",".join("?" for _ in chunk)
        for (g,) in conn.execute(f"SELECT gid FROM gallery WHERE gid IN ({qm});", chunk):
            out.add(int(g))
    return out


def _upsert_gdata_gallery(cur: sqlite3.Cursor, g: dict[str, Any]) -> int:
    """Upserts one gdata object into gallery, tag, gid_tid, and torrent. Returns torrent count."""
    gid = int(g["gid"])
    token = str(g.get("token") or "")
    archiver_key = str(g.get("archiver_key") or "")
    title = html.unescape(str(g.get("title") or ""))
    title_jpn = html.unescape(str(g.get("title_jpn") or ""))
    posted = _safe_int(g.get("posted"))
    uploader = str(g.get("uploader") or "")
    category = str(g.get("category") or "")
    rating = _safe_float(g.get("rating"))
    thumb = str(g.get("thumb") or "")
    filesize = _safe_int(g.get("filesize"))
    filecount = _safe_int(g.get("filecount"))
    torrentcount = _safe_int(g.get("torrentcount"))
    expunged = 1 if g.get("expunged") else 0

    parent_gid = _safe_int_or_none(g.get("parent_gid"))
    parent_key = str(g.get("parent_key") or "") or None
    first_gid = _safe_int_or_none(g.get("first_gid"))
    first_key = str(g.get("first_key") or "") or None
    current_gid = _safe_int_or_none(g.get("current_gid"))
    current_key = str(g.get("current_key") or "") or None
    root_gid = first_gid or parent_gid or gid
    replaced = 1 if (current_gid is not None and current_gid != gid) else 0

    # Bucket tags into legacy gallery columns + relational tag/gid_tid tables
    col_buckets: dict[str, list[str]] = defaultdict(list)
    norm_tags: set[str] = set()
    for raw_t in g.get("tags") or []:
        t = str(raw_t).strip().lower()
        if not t:
            continue
        norm_tags.add(t)
        if ":" in t:
            ns, val = t.split(":", 1)
            ns, val = ns.strip(), val.strip()
            if ns in TAG_COL_SET and val:
                col_buckets[ns].append(val)
            else:
                col_buckets["rest"].append(t)
        else:
            col_buckets["rest"].append(t)

    tag_col_vals = [
        repr(sorted(set(col_buckets[c]))) if col_buckets.get(c) else None for c in TAG_COLS
    ]

    raw_tors = [t for t in (g.get("torrents") or []) if isinstance(t, dict) and t.get("hash")]
    torrents_text = repr(raw_tors) if raw_tors else None
    now = int(time.time())

    cur.execute(
        """
        INSERT INTO gallery (
            gid, token, archiver_key, title, title_jpn, posted, uploader,
            category, rating, thumb, filesize, filecount, torrentcount, torrents,
            artist, `group`, parody, `character`, female, male, language,
            mixed, other, cosplayer, rest,
            root_gid, parent_gid, parent_key, first_gid, first_key,
            current_gid, current_key, expunged, disowned, removed, replaced,
            bytorrent, dumped
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, 0, 0, ?,
            0, ?
        )
        ON CONFLICT(gid) DO UPDATE SET
            token = COALESCE(NULLIF(excluded.token, ''), gallery.token),
            archiver_key = COALESCE(NULLIF(excluded.archiver_key, ''), gallery.archiver_key),
            title = COALESCE(NULLIF(excluded.title, ''), gallery.title),
            title_jpn = COALESCE(NULLIF(excluded.title_jpn, ''), gallery.title_jpn),
            posted = COALESCE(excluded.posted, gallery.posted),
            uploader = COALESCE(NULLIF(excluded.uploader, ''), gallery.uploader),
            category = COALESCE(NULLIF(excluded.category, ''), gallery.category),
            rating = excluded.rating,
            thumb = COALESCE(NULLIF(excluded.thumb, ''), gallery.thumb),
            filesize = excluded.filesize,
            filecount = excluded.filecount,
            torrentcount = excluded.torrentcount,
            torrents = COALESCE(excluded.torrents, gallery.torrents),
            artist = COALESCE(excluded.artist, gallery.artist),
            `group` = COALESCE(excluded.`group`, gallery.`group`),
            parody = COALESCE(excluded.parody, gallery.parody),
            `character` = COALESCE(excluded.`character`, gallery.`character`),
            female = COALESCE(excluded.female, gallery.female),
            male = COALESCE(excluded.male, gallery.male),
            language = COALESCE(excluded.language, gallery.language),
            mixed = COALESCE(excluded.mixed, gallery.mixed),
            other = COALESCE(excluded.other, gallery.other),
            cosplayer = COALESCE(excluded.cosplayer, gallery.cosplayer),
            rest = COALESCE(excluded.rest, gallery.rest),
            root_gid = COALESCE(excluded.root_gid, gallery.root_gid),
            parent_gid = COALESCE(excluded.parent_gid, gallery.parent_gid),
            parent_key = COALESCE(excluded.parent_key, gallery.parent_key),
            first_gid = COALESCE(excluded.first_gid, gallery.first_gid),
            first_key = COALESCE(excluded.first_key, gallery.first_key),
            current_gid = COALESCE(excluded.current_gid, gallery.current_gid),
            current_key = COALESCE(excluded.current_key, gallery.current_key),
            expunged = excluded.expunged,
            replaced = excluded.replaced,
            dumped = excluded.dumped;
        """,
        (
            gid,
            token,
            archiver_key,
            title,
            title_jpn,
            posted,
            uploader,
            category,
            rating,
            thumb,
            filesize,
            filecount,
            torrentcount,
            torrents_text,
            *tag_col_vals,
            root_gid,
            parent_gid,
            parent_key,
            first_gid,
            first_key,
            current_gid,
            current_key,
            expunged,
            replaced,
            now,
        ),
    )

    for tname in norm_tags:
        cur.execute("INSERT OR IGNORE INTO tag (name) VALUES (?);", (tname,))
        trow = cur.execute("SELECT id FROM tag WHERE name = ?;", (tname,)).fetchone()
        if trow:
            cur.execute(
                "INSERT OR IGNORE INTO gid_tid (gid, tid) VALUES (?, ?);",
                (gid, int(trow[0])),
            )

    tor_added = 0
    for t in raw_tors:
        thash = str(t["hash"]).strip().lower()
        if not thash:
            continue
        cur.execute(
            """
            INSERT INTO torrent (gid, name, hash, added, tsize, fsize, expunged)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(gid, hash) DO UPDATE SET
                name = COALESCE(NULLIF(torrent.name, ''), excluded.name),
                added = COALESCE(torrent.added, excluded.added),
                tsize = COALESCE(torrent.tsize, excluded.tsize),
                fsize = COALESCE(torrent.fsize, excluded.fsize),
                expunged = 0;
            """,
            (
                gid,
                html.unescape(str(t.get("name") or "")),
                thash,
                _safe_int_or_none(t.get("added")),
                _safe_int_or_none(t.get("tsize")),
                _safe_int_or_none(t.get("fsize")),
            ),
        )
        tor_added += 1
    return tor_added


def _enrich_pending_candidates(
    dconn: sqlite3.Connection,
    *,
    api_delay: float,
    stop_check: Any,
    limit: int = 0,
) -> tuple[int, int, int]:
    """Fetches gdata in 25-gallery batches for pending discover_candidates. Returns (ok, tors, errs)."""
    sql = "SELECT gid, token FROM discover_candidates WHERE fetched = 0 ORDER BY gid DESC"
    params: list[Any] = []
    if limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    rows = dconn.execute(sql + ";", params).fetchall()
    if not rows:
        return 0, 0, 0

    cur = dconn.cursor()
    ok_cnt = tor_cnt = err_cnt = 0

    for i in range(0, len(rows), 25):
        if stop_check():
            break
        chunk = [(int(r[0]), str(r[1])) for r in rows[i : i + 25]]
        payload = json.dumps(
            {"method": "gdata", "gidlist": [[g, t] for g, t in chunk], "namespace": 1}
        ).encode("utf-8")
        req = urllib.request.Request(
            API_URL,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429, 503, 509):
                raise DiscoverAbortError(
                    f"gdata API returned HTTP {exc.code} — stopping cleanly."
                ) from exc
            print(f"\n[WARN] gdata batch failed (HTTP {exc.code}); sleeping 10s...")
            time.sleep(10)
            continue
        except Exception as exc:
            print(f"\n[WARN] gdata batch failed ({exc}); sleeping 10s...")
            time.sleep(10)
            continue

        if (
            not isinstance(data, dict)
            or data.get("error")
            or not isinstance(data.get("gmetadata"), list)
        ):
            err_msg = data.get("error") if isinstance(data, dict) else "unexpected response"
            raise DiscoverAbortError(f"gdata API error: {err_msg}")

        meta_map = {
            int(g["gid"]): g for g in data["gmetadata"] if isinstance(g, dict) and "gid" in g
        }
        for gid, _ in chunk:
            g = meta_map.get(gid)
            if not g or g.get("error"):
                err_cnt += 1
                msg = str(g.get("error")) if isinstance(g, dict) and g.get("error") else "missing"
                cur.execute(
                    "UPDATE discover_candidates SET fetched = -1, error = ? WHERE gid = ?;",
                    (msg, gid),
                )
                continue
            tor_cnt += _upsert_gdata_gallery(cur, g)
            cur.execute(
                "UPDATE discover_candidates SET fetched = 1, error = '' WHERE gid = ?;",
                (gid,),
            )
            ok_cnt += 1

        dconn.commit()
        print(
            f"    [gdata] Enriched {ok_cnt:,}/{len(rows):,} | torrents={tor_cnt:,} | errors={err_cnt:,}   ",
            end="\r",
            flush=True,
        )
        if i + 25 < len(rows) and not stop_check():
            time.sleep(max(0.5, api_delay) + random.uniform(0.1, 0.5))

    if rows:
        print()
    return ok_cnt, tor_cnt, err_cnt


def _print_discover_status(db_path: str) -> None:
    if not os.path.isfile(db_path):
        print(f"Discover DB not created yet: {db_path}")
        return
    conn = open_master_ro(db_path)
    try:
        g_cnt = int(conn.execute("SELECT COUNT(*) FROM gallery;").fetchone()[0])
        t_cnt = int(conn.execute("SELECT COUNT(*) FROM torrent;").fetchone()[0])
        pend = int(
            conn.execute("SELECT COUNT(*) FROM discover_candidates WHERE fetched = 0;").fetchone()[
                0
            ]
        )
        errs = int(
            conn.execute("SELECT COUNT(*) FROM discover_candidates WHERE fetched < 0;").fetchone()[
                0
            ]
        )
        q_rows = conn.execute(
            """
            SELECT site, query_text, f_cats, only_torrents, backfill_done,
                   next_cursor, high_water_gid, lowest_gid, pages_fetched, gids_found
            FROM discover_queries
            ORDER BY updated_at DESC;
            """
        ).fetchall()
    finally:
        conn.close()

    print("=" * 72)
    print(f"Discover DB: {db_path}")
    print("=" * 72)
    print(
        f"Galleries: {g_cnt:,} | Torrents: {t_cnt:,} | Pending gdata: {pend:,} | Errors: {errs:,}"
    )
    if not q_rows:
        print("No saved query cursors yet.")
        return
    print("\nSaved query states:")
    for site, qtxt, fcats, only_t, bdone, ncur, hw, low, pages, gfound in q_rows:
        state = "caught-up" if bdone else (f"backfill next={ncur}" if ncur else "not-started")
        extra = []
        if fcats:
            extra.append(f"f_cats={fcats}")
        if only_t:
            extra.append("torrents-only")
        tag = f" ({', '.join(extra)})" if extra else ""
        print(f"  [{site}] {qtxt or '(all)'}{tag}")
        print(f"      state={state} | pages={pages:,} | gids={gfound:,} | high={hw} | low={low}")


def _read_query_state(
    conn: sqlite3.Connection | None, qkey: str
) -> tuple[str, int, int, bool, int, int]:
    if conn is None:
        return "", 0, 0, False, 0, 0
    with contextlib.suppress(sqlite3.Error):
        qrow = conn.execute(
            """
            SELECT next_cursor, high_water_gid, lowest_gid, backfill_done, pages_fetched, gids_found
            FROM discover_queries
            WHERE query_key = ?;
            """,
            (qkey,),
        ).fetchone()
        if qrow:
            return (
                str(qrow[0]),
                int(qrow[1]),
                int(qrow[2]),
                bool(qrow[3]),
                int(qrow[4]),
                int(qrow[5]),
            )
    return "", 0, 0, False, 0, 0


def run_discover(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    dcfg = config.get("discover", {})
    out_db = os.path.abspath(
        args.out or paths.discover_db or os.path.join(paths.base_dir, "eh_discover.sqlite")
    )

    if args.status:
        _print_discover_status(out_db)
        return

    site = str(args.site or dcfg.get("site") or "e-hentai").strip().lower()
    if site not in ("e-hentai", "exhentai"):
        print(f"[ERROR] Invalid site '{site}'. Must be 'e-hentai' or 'exhentai'.")
        return

    f_cats = _compute_f_cats(config, dcfg, args)
    query_jobs: list[tuple[str, str, int, int]] = []  # (label, query_text, f_cats, omitted_exc)

    if args.from_filters:
        query_jobs = _compile_filter_jobs(config, dcfg, args)
    elif args.query:
        query_jobs = [("cli", q.strip(), f_cats, 0) for q in args.query]
    else:
        raw_cfg_q = dcfg.get("queries") or []
        if isinstance(raw_cfg_q, str):
            raw_cfg_q = [raw_cfg_q]
        cfg_queries = [str(q).strip() for q in raw_cfg_q if str(q).strip()]
        if cfg_queries:
            query_jobs = [("config", q, f_cats, 0) for q in cfg_queries]
        elif not args.gdata_only:
            query_jobs = _compile_filter_jobs(config, dcfg, args)

    if not query_jobs and not args.gdata_only:
        print(
            "[ERROR] No queries supplied and [filters] has no active rules. "
            'Pass --query "...", set [discover].queries, or configure [filters] in pandashelf.toml.'
        )
        return

    cookie_header = _build_cookie_header(dcfg)
    if site == "exhentai" and not cookie_header and not args.gdata_only and not args.dry_run:
        print(
            "[ERROR] ExHentai requires cookies (ipb_member_id, ipb_pass_hash, igneous) "
            "in [discover] or env vars (EH_IPB_MEMBER_ID / EH_IPB_PASS_HASH / EH_IGNEOUS)."
        )
        return
    only_torrents = bool(args.only_torrents or dcfg.get("only_with_torrents", False))
    max_pages = (
        int(args.max_pages) if args.max_pages is not None else int(dcfg.get("max_pages", 25))
    )
    page_delay = float(args.delay) if args.delay is not None else float(dcfg.get("page_delay", 5.0))
    api_delay = (
        float(args.api_delay) if args.api_delay is not None else float(dcfg.get("api_delay", 2.0))
    )
    stop_after_known = (
        int(args.stop_after_known)
        if args.stop_after_known is not None
        else int(dcfg.get("stop_after_known", 25))
    )
    until_gid = int(args.until_gid) if args.until_gid is not None else int(dcfg.get("until_gid", 0))

    # Dry-run never creates or writes eh_discover.sqlite
    if args.dry_run:
        ro_disc = open_master_ro(out_db) if os.path.isfile(out_db) else None
        try:
            for q_label, q_text, q_fcats, omitted_exc in query_jobs:
                qkey = _make_query_key(site, q_text, q_fcats, only_torrents)
                saved_cursor, _hw, _low, backfill_done, _pf, _gf = (
                    ("", 0, 0, False, 0, 0)
                    if args.reset_cursor
                    else _read_query_state(ro_disc, qkey)
                )
                if args.from_top:
                    mode, cursor = "top_refresh", ""
                elif backfill_done:
                    mode, cursor = "incremental", ""
                else:
                    mode, cursor = "backfill", saved_cursor
                first_url = _build_search_url(
                    site, q_text, f_cats=q_fcats, only_torrents=only_torrents, next_cursor=cursor
                )
                omit_note = (
                    f" | {omitted_exc} exclude(s) deferred to local [filters]"
                    if omitted_exc
                    else ""
                )
                print(
                    f"\n[*] Query [{site}] ({mode}, {q_label}): {q_text!r} "
                    f"| f_cats={q_fcats} | only_torrents={only_torrents}{omit_note}"
                )
                print(f"    [DRY-RUN] Would fetch: {first_url}")
        finally:
            if ro_disc is not None:
                ro_disc.close()
        return

    dconn = _init_discover_db(out_db)
    eh_conn = open_master_ro(paths.eh_db) if (paths.eh_db and os.path.isfile(paths.eh_db)) else None

    stop_requested = False

    def _on_sig(_s: int, _f: Any) -> None:
        nonlocal stop_requested
        if not stop_requested:
            stop_requested = True
            print("\n[!] Signal received — finishing current step and saving cursor cleanly...")

    prev_int = signal.signal(signal.SIGINT, _on_sig)
    prev_term = signal.signal(signal.SIGTERM, _on_sig)

    total_pages = 0
    total_new_cands = 0
    total_enriched = 0
    total_tors = 0

    try:
        if args.gdata_only:
            print(f"[*] Enriching pending candidates in {out_db}...")
            ok_c, tor_c, err_c = _enrich_pending_candidates(
                dconn,
                api_delay=api_delay,
                stop_check=lambda: stop_requested,
            )
            print(
                f"[✓] gdata enrichment done: enriched={ok_c:,}, torrents={tor_c:,}, errors={err_c:,}"
            )
            return

        # Finish any leftover candidates from an interrupted earlier run before paging new HTML
        if not args.no_gdata:
            leftover = int(
                dconn.execute(
                    "SELECT COUNT(*) FROM discover_candidates WHERE fetched = 0;"
                ).fetchone()[0]
            )
            if leftover > 0:
                print(f"[*] Resuming {leftover:,} pending gdata candidates from previous run...")
                ok_c, tor_c, _ = _enrich_pending_candidates(
                    dconn,
                    api_delay=api_delay,
                    stop_check=lambda: stop_requested,
                )
                total_enriched += ok_c
                total_tors += tor_c

        for q_label, q_text, q_fcats, omitted_exc in query_jobs:
            if stop_requested:
                break

            qkey = _make_query_key(site, q_text, q_fcats, only_torrents)
            if args.reset_cursor:
                dconn.execute("DELETE FROM discover_queries WHERE query_key = ?;", (qkey,))
                dconn.commit()

            saved_cursor, high_water, lowest_gid, backfill_done, pages_fetched, gids_found = (
                _read_query_state(dconn, qkey)
            )

            # Decide starting cursor & mode
            if args.from_top:
                mode = "top_refresh"
                cursor = ""
            elif backfill_done:
                mode = "incremental"
                cursor = ""
            else:
                mode = "backfill"
                cursor = saved_cursor

            omit_note = (
                f" | {omitted_exc} exclude(s) deferred to local [filters]" if omitted_exc else ""
            )
            print(
                f"\n[*] Query [{site}] ({mode}, {q_label}): {q_text!r} "
                f"| f_cats={q_fcats} | only_torrents={only_torrents}{omit_note}"
            )

            consec_known = 0
            pages_this_q = 0
            session_top_gid = high_water
            hit_boundary = False

            while not stop_requested:
                if max_pages > 0 and pages_this_q >= max_pages:
                    print(
                        f"    [*] Reached --max-pages={max_pages} for this run "
                        f"(saved cursor next={cursor or '(none)'})."
                    )
                    break

                url = _build_search_url(
                    site,
                    q_text,
                    f_cats=q_fcats,
                    only_torrents=only_torrents,
                    next_cursor=cursor,
                )
                page_html = _fetch_search_page(url, cookie_header, site)
                entries, next_cursor = _parse_search_html(page_html)
                pages_this_q += 1
                total_pages += 1
                pages_fetched += 1

                if not entries:
                    print("    [*] Page returned 0 galleries — end of results.")
                    hit_boundary = True
                    if mode == "backfill":
                        backfill_done = True
                        saved_cursor = ""
                    break

                page_gids = [g for g, _ in entries]
                if pages_this_q == 1 and cursor == "":
                    session_top_gid = max(session_top_gid, page_gids[0])
                if lowest_gid == 0 or page_gids[-1] < lowest_gid:
                    lowest_gid = page_gids[-1]

                in_eh = _existing_gids(eh_conn, page_gids)
                in_disc = _existing_gids(dconn, page_gids)
                existing_cand = {
                    int(r[0])
                    for r in dconn.execute(
                        f"SELECT gid FROM discover_candidates WHERE gid IN ({','.join('?' for _ in page_gids)});",
                        page_gids,
                    )
                }

                now = int(time.time())
                new_on_page: list[tuple[int, str, str, int]] = []
                for gid, tok in entries:
                    if until_gid > 0 and gid <= until_gid:
                        hit_boundary = True
                        if mode == "backfill":
                            backfill_done = True
                            saved_cursor = ""
                        break

                    if (
                        mode in ("incremental", "top_refresh")
                        and high_water > 0
                        and gid <= high_water
                    ):
                        hit_boundary = True
                        break

                    if mode == "backfill":
                        is_known = gid in in_eh
                    else:
                        is_known = (gid in in_eh) or (gid in in_disc)

                    if is_known and not args.ignore_known:
                        consec_known += 1
                        if stop_after_known > 0 and consec_known >= stop_after_known:
                            hit_boundary = True
                            if mode == "backfill":
                                backfill_done = True
                                saved_cursor = ""
                            break
                    else:
                        consec_known = 0

                    if gid not in in_eh and gid not in in_disc and gid not in existing_cand:
                        new_on_page.append((gid, tok, qkey, now))

                if new_on_page:
                    dconn.executemany(
                        """
                        INSERT OR IGNORE INTO discover_candidates
                            (gid, token, query_key, fetched, discovered_at)
                        VALUES (?, ?, ?, 0, ?);
                        """,
                        new_on_page,
                    )
                    total_new_cands += len(new_on_page)
                    gids_found += len(new_on_page)

                if mode == "backfill" and not hit_boundary:
                    if next_cursor:
                        saved_cursor = next_cursor
                    else:
                        backfill_done = True
                        saved_cursor = ""

                # In incremental/top_refresh, only advance high_water_gid once we connect to
                # the previous boundary (or reach the final page) so partial runs never skip gaps.
                can_advance_hw = mode == "backfill" or hit_boundary or not next_cursor
                persisted_hw = session_top_gid if can_advance_hw else high_water

                dconn.execute(
                    """
                    INSERT INTO discover_queries (
                        query_key, site, query_text, f_cats, only_torrents,
                        next_cursor, high_water_gid, lowest_gid, backfill_done,
                        pages_fetched, gids_found, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(query_key) DO UPDATE SET
                        next_cursor = excluded.next_cursor,
                        high_water_gid = MAX(discover_queries.high_water_gid, excluded.high_water_gid),
                        lowest_gid = CASE
                            WHEN discover_queries.lowest_gid = 0 THEN excluded.lowest_gid
                            WHEN excluded.lowest_gid = 0 THEN discover_queries.lowest_gid
                            ELSE MIN(discover_queries.lowest_gid, excluded.lowest_gid)
                        END,
                        backfill_done = excluded.backfill_done,
                        pages_fetched = excluded.pages_fetched,
                        gids_found = excluded.gids_found,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        qkey,
                        site,
                        q_text,
                        q_fcats,
                        1 if only_torrents else 0,
                        saved_cursor,
                        persisted_hw,
                        lowest_gid,
                        1 if backfill_done else 0,
                        pages_fetched,
                        gids_found,
                        now,
                    ),
                )
                dconn.commit()

                print(
                    f"    Page {pages_this_q:>3} | gids={page_gids[0]}..{page_gids[-1]} | "
                    f"new={len(new_on_page):>2}/{len(entries)} | in_eh={len(in_eh):>2} | "
                    f"next={next_cursor or 'END'}"
                )

                # Enrich via gdata once we have a full 25-item batch queued
                if not args.no_gdata and not stop_requested:
                    pend_now = int(
                        dconn.execute(
                            "SELECT COUNT(*) FROM discover_candidates WHERE fetched = 0;"
                        ).fetchone()[0]
                    )
                    if pend_now >= 25:
                        ok_c, tor_c, _ = _enrich_pending_candidates(
                            dconn,
                            api_delay=api_delay,
                            stop_check=lambda: stop_requested,
                        )
                        total_enriched += ok_c
                        total_tors += tor_c

                if hit_boundary:
                    print(
                        f"    [✓] Reached known DB boundary for {q_text!r} "
                        f"(backfill_done={backfill_done})."
                    )
                    break
                if not next_cursor:
                    print(f"    [✓] Reached final page for {q_text!r}.")
                    break

                cursor = next_cursor
                if not stop_requested:
                    sleep_s = max(1.0, page_delay) + random.uniform(0.5, 2.0)
                    time.sleep(sleep_s)

        # Flush any remaining <25 pending candidates at end of session
        if not args.no_gdata and not stop_requested:
            ok_c, tor_c, _ = _enrich_pending_candidates(
                dconn,
                api_delay=api_delay,
                stop_check=lambda: stop_requested,
            )
            total_enriched += ok_c
            total_tors += tor_c

    except DiscoverAbortError as exc:
        print(f"\n[ABORT] {exc}")
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if eh_conn is not None:
            eh_conn.close()
        dconn.close()

    print(
        f"\n[✓] Discover session ended -> {out_db}\n"
        f"    pages={total_pages:,} | new_candidates={total_new_cands:,} | "
        f"enriched={total_enriched:,} | torrents={total_tors:,}\n"
        f"    Merge into eh_database.sqlite when ready:\n"
        f'      uv run pandashelf_cli.py db-merge --sqlite "{out_db}"'
    )
