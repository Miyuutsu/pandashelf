"""
Free, unpaywalled metadata lookup engine (RanobeDB, AniList, MangaDex, OpenLibrary, Google Books).

Strictly opt-in per library: no outbound requests are issued for libraries whose
`external_providers` list is empty.
"""

import contextlib
import hashlib
import html
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from modules.config import EXTERNAL_METADATA_PROVIDERS
from modules.library_indexer import sync_library_series
from modules.providers import normalize_tag_list
from modules.ranobedb import score_title_and_authors, search_ranobedb_local

_USER_AGENT = "PandaShelf/0.1 (self-hosted library manager)"
_CACHE_TTL_SECONDS = 7 * 86400
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ISBN_CLEAN_RE = re.compile(r"[^0-9Xx]")
_YEAR_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")

_RATE_LOCK = threading.Lock()
_LAST_REQ_AT: dict[str, float] = {}
_MIN_INTERVALS: dict[str, float] = {
    "ranobedb": 1.05,
    "anilist": 1.15,
    "mangadex": 0.75,
    "openlibrary": 0.60,
    "google_books": 1.50,
}

_ANILIST_QUERY = """
query ($search: String, $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(search: $search, type: MANGA, sort: SEARCH_MATCH) {
      id
      format
      status
      title {
        romaji
        english
        native
      }
      synonyms
      description(asHtml: false)
      startDate {
        year
      }
      genres
      tags {
        name
        rank
        isMediaSpoiler
        isGeneralSpoiler
      }
      averageScore
      siteUrl
      coverImage {
        large
      }
      staff(perPage: 10) {
        edges {
          role
          node {
            name {
              full
            }
          }
        }
      }
    }
  }
}
"""


@dataclass
class ExternalMatch:
    provider: str
    external_id: str
    title: str
    alt_title: str = ""
    summary: str = ""
    publisher: str = ""
    status: str = ""
    year: int = 0
    rating: float = 0.0
    language_iso: str = ""
    isbn: str = ""
    media_format: str = ""
    authors: list[str] = field(default_factory=list)
    artists: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    cover_url: str = ""
    url: str = ""
    score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _safe_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or raw == "":
        return default
    with contextlib.suppress(TypeError, ValueError):
        return float(raw)
    return default


def _safe_int(raw: Any, default: int = 0) -> int:
    if raw is None or raw == "":
        return default
    with contextlib.suppress(TypeError, ValueError):
        return int(raw)
    with contextlib.suppress(TypeError, ValueError):
        return int(float(raw))
    return default


def _title_similarity(
    query: str,
    title: str,
    alt_title: str = "",
    *,
    extra_titles: list[str] | None = None,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    cand_authors: list[str] | None = None,
    target: str = "series",
) -> float:
    queries = [query, *(alt_queries or [])]
    cands = [title, alt_title, *(extra_titles or [])]
    return score_title_and_authors(
        queries,
        cands,
        local_authors=local_authors,
        cand_authors=cand_authors,
        target=target,
    )


def _throttle(provider: str) -> None:
    interval = _MIN_INTERVALS.get(provider, 0.75)
    with _RATE_LOCK:
        now = time.monotonic()
        last = _LAST_REQ_AT.get(provider, 0.0)
        target = max(now, last + interval)
        _LAST_REQ_AT[provider] = target
        wait = target - now
    if wait > 0:
        time.sleep(wait)


def _http_json(
    provider: str,
    url: str,
    *,
    post_payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    if not url.startswith("https://"):
        raise ValueError("Refusing non-HTTPS external metadata request")
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    }
    data: bytes | None = None
    if post_payload is not None:
        data = json.dumps(post_payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    for attempt in range(3):
        _throttle(provider)
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                wait_s = 4.0 * (attempt + 1)
                if ra and ra.strip().isdigit():
                    wait_s = min(30.0, max(1.0, float(ra.strip())))
                time.sleep(wait_s)
                continue
            raise
    raise urllib.error.URLError("Request failed after retries")


def _infer_ranobedb_path(conn: sqlite3.Connection | None, explicit_path: str = "") -> str:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    if conn is not None:
        with contextlib.suppress(sqlite3.Error):
            for _seq, name, db_file in conn.execute("PRAGMA database_list;"):
                if name == "main" and db_file:
                    cand = os.path.join(
                        os.path.dirname(os.path.abspath(db_file)), "ranobedb.sqlite"
                    )
                    if os.path.isfile(cand):
                        return cand
    return ""


def _cache_get(
    conn: sqlite3.Connection | None, provider: str, cache_key: str, *, ttl: int = _CACHE_TTL_SECONDS
) -> list[dict[str, Any]] | None:
    if conn is None:
        return None
    row = conn.execute(
        "SELECT payload_json, fetched_at FROM metadata_cache WHERE provider = ? AND cache_key = ?;",
        (provider, cache_key),
    ).fetchone()
    if not row:
        return None
    if int(time.time()) - int(row[1]) > ttl:
        return None
    with contextlib.suppress(ValueError, TypeError):
        parsed = json.loads(row[0])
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
# Per-Library Guardrails
# ------------------------------------------------------------------
def get_library_external_providers(conn: sqlite3.Connection, library_id: int) -> list[str]:
    """Returns the opted-in external metadata providers for a library (empty = disabled)."""
    row = conn.execute(
        "SELECT external_providers_json FROM libraries WHERE id = ?;", (library_id,)
    ).fetchone()
    if not row or not row[0]:
        return []
    with contextlib.suppress(ValueError, TypeError):
        raw = json.loads(row[0])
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


# ------------------------------------------------------------------
# Individual Free Providers
# ------------------------------------------------------------------
def _search_ranobedb_api(
    query: str,
    *,
    limit: int = 8,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    params = urllib.parse.urlencode({"q": query, "limit": str(min(24, limit)), "rl": "en"})
    data = _http_json("ranobedb", f"https://ranobedb.org/api/v0/series?{params}")
    rows = data.get("series") or []
    out: list[ExternalMatch] = []
    for s in rows:
        sid = str(s.get("id") or "")
        title = str(s.get("title") or "").strip()
        romaji = str(s.get("romaji") or "").strip()
        alt = romaji if romaji and romaji != title else ""
        book = s.get("book") or {}
        img = book.get("image") or {}
        fname = str(img.get("filename") or "").strip()
        out.append(
            ExternalMatch(
                provider="ranobedb",
                external_id=sid,
                title=title,
                alt_title=alt,
                media_format="Light Novel",
                cover_url=f"https://images.ranobedb.org/{fname}" if fname else "",
                url=f"https://ranobedb.org/series/{sid}" if sid else "",
                score=_title_similarity(
                    query,
                    title,
                    alt,
                    alt_queries=alt_queries,
                    local_authors=local_authors,
                    target=target,
                ),
            )
        )
    return out


def _search_anilist(
    query: str,
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
    prefer_novel: bool = False,
) -> list[ExternalMatch]:
    data = _http_json(
        "anilist",
        "https://graphql.anilist.co",
        post_payload={
            "query": _ANILIST_QUERY,
            "variables": {"search": query, "perPage": max(8, limit)},
        },
    )
    media_list = (data.get("data") or {}).get("Page", {}).get("media") or []
    out: list[ExternalMatch] = []
    for m in media_list:
        titles = m.get("title") or {}
        t_eng = str(titles.get("english") or "").strip()
        t_rom = str(titles.get("romaji") or "").strip()
        t_nat = str(titles.get("native") or "").strip()
        synonyms = [str(s).strip() for s in (m.get("synonyms") or []) if str(s).strip()]
        title = t_eng or t_rom or t_nat
        alt = t_nat or t_rom
        if alt == title:
            alt = t_rom if t_rom != title else ""

        authors: list[str] = []
        artists: list[str] = []
        for edge in (m.get("staff") or {}).get("edges") or []:
            role = str(edge.get("role") or "").lower()
            full_name = str(((edge.get("node") or {}).get("name") or {}).get("full") or "").strip()
            if not full_name:
                continue
            if ("story" in role or "author" in role or "original" in role) and (
                full_name not in authors
            ):
                authors.append(full_name)
            if ("art" in role or "illust" in role) and full_name not in artists:
                artists.append(full_name)

        genres = [str(g).strip() for g in (m.get("genres") or []) if str(g).strip()]
        tags = [
            str(t.get("name") or "").strip()
            for t in (m.get("tags") or [])
            if str(t.get("name") or "").strip()
            and not t.get("isMediaSpoiler")
            and not t.get("isGeneralSpoiler")
            and _safe_int(t.get("rank")) >= 60
        ]

        avg = m.get("averageScore")
        rating = round(float(avg) / 20.0, 2) if isinstance(avg, (int, float)) and avg > 0 else 0.0
        fmt_map = {"NOVEL": "Light Novel", "MANGA": "Manga", "ONE_SHOT": "One-Shot"}
        raw_fmt = str(m.get("format") or "").upper()
        year = _safe_int((m.get("startDate") or {}).get("year"))

        sim = _title_similarity(
            query,
            title,
            alt,
            extra_titles=[t_rom, t_nat, *synonyms],
            alt_queries=alt_queries,
            local_authors=local_authors,
            cand_authors=[*authors, *artists],
            target=target,
        )
        if prefer_novel:
            if raw_fmt == "NOVEL":
                sim = min(1.0, round(sim + 0.03, 3))
            elif raw_fmt == "MANGA":
                sim = max(0.0, round(sim - 0.06, 3))

        out.append(
            ExternalMatch(
                provider="anilist",
                external_id=str(m.get("id") or ""),
                title=title,
                alt_title=alt,
                summary=_clean_text(m.get("description")),
                status=str(m.get("status") or "").replace("_", " ").title(),
                year=year,
                rating=rating,
                media_format=fmt_map.get(raw_fmt, raw_fmt.title()),
                authors=authors,
                artists=artists,
                genres=genres,
                tags=tags[:12],
                cover_url=str((m.get("coverImage") or {}).get("large") or ""),
                url=str(m.get("siteUrl") or ""),
                score=sim,
            )
        )
    out.sort(
        key=lambda x: (x.score, 1 if x.media_format == "Light Novel" else 0, x.rating), reverse=True
    )
    return out[:limit]


def _pick_lang_text(mapping: dict[str, Any] | None) -> str:
    if not isinstance(mapping, dict) or not mapping:
        return ""
    for k in ("en", "ja-ro", "ja"):
        val = mapping.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for val in mapping.values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _search_mangadex(
    query: str,
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    params = urllib.parse.urlencode(
        [
            ("title", query),
            ("limit", str(limit)),
            ("includes[]", "author"),
            ("includes[]", "artist"),
            ("includes[]", "cover_art"),
            ("order[relevance]", "desc"),
        ]
    )
    data = _http_json("mangadex", f"https://api.mangadex.org/manga?{params}")
    rows = data.get("data") or []
    out: list[ExternalMatch] = []
    for item in rows:
        mid = str(item.get("id") or "")
        attrs = item.get("attributes") or {}
        title = _pick_lang_text(attrs.get("title"))
        alt = ""
        extra_titles: list[str] = []
        for alt_map in attrs.get("altTitles") or []:
            if isinstance(alt_map, dict):
                for val in alt_map.values():
                    if isinstance(val, str) and val.strip() and val.strip() != title:
                        extra_titles.append(val.strip())
                if not alt:
                    cand = alt_map.get("ja") or alt_map.get("en") or ""
                    if isinstance(cand, str) and cand.strip() and cand.strip() != title:
                        alt = cand.strip()

        authors: list[str] = []
        artists: list[str] = []
        cover_file = ""
        for rel in item.get("relationships") or []:
            rtype = str(rel.get("type") or "")
            rattrs = rel.get("attributes") or {}
            if rtype == "author" and rattrs.get("name"):
                name = str(rattrs["name"]).strip()
                if name and name not in authors:
                    authors.append(name)
            elif rtype == "artist" and rattrs.get("name"):
                name = str(rattrs["name"]).strip()
                if name and name not in artists:
                    artists.append(name)
            elif rtype == "cover_art" and rattrs.get("fileName") and not cover_file:
                cover_file = str(rattrs["fileName"]).strip()

        genres: list[str] = []
        tags: list[str] = []
        for t in attrs.get("tags") or []:
            tattrs = t.get("attributes") or {}
            tname = _pick_lang_text(tattrs.get("name"))
            tgroup = str(tattrs.get("group") or "").lower()
            if not tname:
                continue
            if tgroup == "genre":
                genres.append(tname)
            else:
                tags.append(tname)

        cover_url = (
            f"https://uploads.mangadex.org/covers/{mid}/{cover_file}.256.jpg"
            if (mid and cover_file)
            else ""
        )
        out.append(
            ExternalMatch(
                provider="mangadex",
                external_id=mid,
                title=title,
                alt_title=alt,
                summary=_clean_text(_pick_lang_text(attrs.get("description"))),
                status=str(attrs.get("status") or "").title(),
                year=_safe_int(attrs.get("year")),
                language_iso=str(attrs.get("originalLanguage") or "").lower(),
                media_format="Manga",
                authors=authors,
                artists=artists,
                genres=genres,
                tags=tags[:12],
                cover_url=cover_url,
                url=f"https://mangadex.org/title/{mid}" if mid else "",
                score=_title_similarity(
                    query,
                    title,
                    alt,
                    extra_titles=extra_titles,
                    alt_queries=alt_queries,
                    local_authors=local_authors,
                    cand_authors=[*authors, *artists],
                    target=target,
                ),
            )
        )
    return out


def _search_openlibrary(
    query: str,
    isbn: str = "",
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    clean_isbn = _ISBN_CLEAN_RE.sub("", isbn)
    params_dict: dict[str, str] = {
        "limit": str(limit),
        "fields": "key,title,subtitle,author_name,publisher,first_publish_year,isbn,subject,language,cover_i",
    }
    if clean_isbn:
        params_dict["isbn"] = clean_isbn
    else:
        params_dict["q"] = query
    url = f"https://openlibrary.org/search.json?{urllib.parse.urlencode(params_dict)}"
    data = _http_json("openlibrary", url)
    docs = data.get("docs") or []

    out: list[ExternalMatch] = []
    for doc in docs:
        key = str(doc.get("key") or "").strip()
        title = str(doc.get("title") or "").strip()
        alt = str(doc.get("subtitle") or "").strip()
        authors = [str(a).strip() for a in (doc.get("author_name") or [])[:5] if str(a).strip()]
        pubs = [str(p).strip() for p in (doc.get("publisher") or []) if str(p).strip()]
        isbns = [str(x).strip() for x in (doc.get("isbn") or []) if str(x).strip()]
        chosen_isbn = next((x for x in isbns if len(_ISBN_CLEAN_RE.sub("", x)) == 13), "")
        if not chosen_isbn and isbns:
            chosen_isbn = isbns[0]

        subjects = [str(s).strip() for s in (doc.get("subject") or [])[:10] if str(s).strip()]
        langs = [str(lg).strip().lower() for lg in (doc.get("language") or []) if str(lg).strip()]
        lang_iso = langs[0][:2] if langs else ""
        cover_i = doc.get("cover_i")
        cover_url = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if cover_i else ""

        score = (
            0.99
            if clean_isbn
            else _title_similarity(
                query,
                title,
                alt,
                extra_titles=[f"{title}: {alt}"] if (title and alt) else None,
                alt_queries=alt_queries,
                local_authors=local_authors,
                cand_authors=authors,
                target=target,
            )
        )
        out.append(
            ExternalMatch(
                provider="openlibrary",
                external_id=key,
                title=title,
                alt_title=alt,
                publisher=pubs[0] if pubs else "",
                year=_safe_int(doc.get("first_publish_year")),
                language_iso=lang_iso,
                isbn=chosen_isbn,
                media_format="Book",
                authors=authors,
                genres=subjects[:8],
                cover_url=cover_url,
                url=f"https://openlibrary.org{key}" if key.startswith("/") else "",
                score=score,
            )
        )
    return out


def _search_google_books(
    query: str,
    isbn: str = "",
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    clean_isbn = _ISBN_CLEAN_RE.sub("", isbn)
    q_expr = f"isbn:{clean_isbn}" if clean_isbn else query
    params = urllib.parse.urlencode({"q": q_expr, "maxResults": str(min(20, limit))})
    data = _http_json("google_books", f"https://www.googleapis.com/books/v1/volumes?{params}")
    items = data.get("items") or []

    out: list[ExternalMatch] = []
    for item in items:
        vid = str(item.get("id") or "")
        info = item.get("volumeInfo") or {}
        title = str(info.get("title") or "").strip()
        alt = str(info.get("subtitle") or "").strip()
        authors = [str(a).strip() for a in (info.get("authors") or []) if str(a).strip()]
        genres = [str(c).strip() for c in (info.get("categories") or []) if str(c).strip()]

        found_isbn = ""
        for ident in info.get("industryIdentifiers") or []:
            itype = str(ident.get("type") or "")
            ival = str(ident.get("identifier") or "").strip()
            if itype == "ISBN_13" and ival:
                found_isbn = ival
                break
            if itype == "ISBN_10" and ival and not found_isbn:
                found_isbn = ival

        year = 0
        pub_date = str(info.get("publishedDate") or "")
        m_yr = _YEAR_RE.search(pub_date)
        if m_yr:
            year = int(m_yr.group(1))

        rating = _safe_float(info.get("averageRating"))
        img_links = info.get("imageLinks") or {}
        cover_url = str(img_links.get("thumbnail") or img_links.get("smallThumbnail") or "")
        if cover_url.startswith("http://"):
            cover_url = "https://" + cover_url[7:]

        score = (
            0.99
            if clean_isbn
            else _title_similarity(
                query,
                title,
                alt,
                extra_titles=[f"{title}: {alt}"] if (title and alt) else None,
                alt_queries=alt_queries,
                local_authors=local_authors,
                cand_authors=authors,
                target=target,
            )
        )
        out.append(
            ExternalMatch(
                provider="google_books",
                external_id=vid,
                title=title,
                alt_title=alt,
                summary=_clean_text(info.get("description")),
                publisher=str(info.get("publisher") or "").strip(),
                year=year,
                rating=round(rating, 2) if rating > 0 else 0.0,
                language_iso=str(info.get("language") or "").split("-", 1)[0].lower(),
                isbn=found_isbn,
                media_format="Book",
                authors=authors,
                genres=genres,
                cover_url=cover_url,
                url=str(info.get("infoLink") or ""),
                score=score,
            )
        )
    return out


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
        dict.fromkeys(
            _ISBN_CLEAN_RE.sub("", x)
            for x in [isbn, *(isbns or [])]
            if x and _ISBN_CLEAN_RE.sub("", x)
        )
    )
    clean_isbn = all_isbns[0] if all_isbns else ""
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
        f"q={clean_q.lower()}|isbn={clean_isbn}|lim={limit}|"
        f"tgt={target}|nov={int(prefer_novel)}|ctx={ctx_sig}"
    )
    if not refresh:
        cached = _cache_get(cache_conn, provider, cache_key)
        if cached is not None:
            return [ExternalMatch(**row) for row in cached]

    if provider == "ranobedb":
        matches = _search_ranobedb_api(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "anilist":
        matches = _search_anilist(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
            prefer_novel=prefer_novel,
        )
    elif provider == "mangadex":
        matches = _search_mangadex(
            clean_q,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "openlibrary":
        matches = _search_openlibrary(
            clean_q,
            isbn=clean_isbn,
            limit=limit,
            alt_queries=alt_queries,
            local_authors=authors,
            target=target,
        )
    elif provider == "google_books":
        matches = _search_google_books(
            clean_q,
            isbn=clean_isbn,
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
            _safe_float(r.get("score")),
            1 if r.get("provider") == "ranobedb" else 0,
            _safe_float(r.get("rating")),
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
# Metadata Locking & Application Helpers
# ------------------------------------------------------------------
def get_locked_fields(conn: sqlite3.Connection, entity_type: str, entity_id: int) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute(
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
    row = conn.execute(
        """
        SELECT id, library_id, title, alt_title, summary, publisher, status, external_ids_json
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

    new_title = _pick("title", str(row[2] or ""), str(match.get("title") or ""))
    new_alt = _pick("alt_title", str(row[3] or ""), str(match.get("alt_title") or ""))
    new_sum = _pick("summary", str(row[4] or ""), str(match.get("summary") or ""))
    new_pub = _pick("publisher", str(row[5] or ""), str(match.get("publisher") or ""))
    new_status = _pick("status", str(row[6] or ""), str(match.get("status") or ""))

    ext_ids: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        ext_ids = json.loads(row[7] or "{}")
    if not isinstance(ext_ids, dict):
        ext_ids = {}
    prov = str(match.get("provider") or "").strip()
    ext_id = str(match.get("external_id") or "").strip()
    if prov and ext_id:
        ext_ids[prov] = {"id": ext_id, "url": str(match.get("url") or "")}

    now = int(time.time())
    new_sort_title = (
        _make_sort_title(new_title)
        if ("title" in updated_fields and "sort_title" not in locks)
        else None
    )
    if new_sort_title is not None:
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
                now,
                series_id,
            ),
        )
    else:
        conn.execute(
            """
            UPDATE series
            SET title = ?, alt_title = ?, summary = ?, publisher = ?, status = ?,
                external_ids_json = ?, updated_at = ?
            WHERE id = ?;
            """,
            (
                new_title,
                new_alt,
                new_sum,
                new_pub,
                new_status,
                json.dumps(ext_ids, ensure_ascii=False),
                now,
                series_id,
            ),
        )

    if lock_fields and updated_fields:
        set_field_locks(conn, "series", series_id, updated_fields, locked=True, commit=False)

    # Optionally propagate authors/artists/genres/publisher tags to series items
    if propagate_tags:
        tag_pairs = _match_to_tag_pairs(match)
        creators = sorted({val for ns, val in tag_pairs if ns in ("author", "artist")})
        creators_text = ", ".join(creators[:6]) + ("..." if len(creators) > 6 else "")
        item_rows = conn.execute(
            "SELECT id, artists_text, publisher FROM items WHERE series_id = ?;", (series_id,)
        ).fetchall()
        for iid, cur_art, cur_pub in item_rows:
            ilocks = get_locked_fields(conn, "item", int(iid))
            if "tags" not in ilocks and tag_pairs:
                conn.executemany(
                    "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
                    [(int(iid), ns, val, f"{ns}:{val}") for ns, val in tag_pairs],
                )
            if creators_text and not cur_art:
                conn.execute(
                    "UPDATE items SET artists_text = ? WHERE id = ?;", (creators_text, iid)
                )
            if new_pub and not cur_pub and "publisher" not in ilocks:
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
    row = conn.execute(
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

    new_title = _pick_str("title", str(row[1] or ""), str(match.get("title") or ""))
    new_alt = _pick_str("alt_title", str(row[2] or ""), str(match.get("alt_title") or ""))
    new_sum = _pick_str("summary", str(row[3] or ""), str(match.get("summary") or ""))
    new_pub = _pick_str("publisher", str(row[4] or ""), str(match.get("publisher") or ""))
    new_isbn = _pick_str("isbn", str(row[5] or ""), str(match.get("isbn") or ""))
    new_lang = _pick_str("language_iso", str(row[6] or ""), str(match.get("language_iso") or ""))

    new_rating = _safe_float(row[7])
    cand_rating = _safe_float(match.get("rating"))
    if cand_rating > 0 and "rating" not in locks:
        new_rating = max(0.0, min(5.0, cand_rating))
        updated_fields.append("rating")

    new_posted = _safe_int(row[8])
    cand_year = _safe_int(match.get("year"))
    if cand_year and not new_posted and "posted" not in locks:
        ep = _year_to_epoch(cand_year)
        if ep:
            new_posted = ep
            updated_fields.append("posted")

    urls: list[str] = []
    with contextlib.suppress(ValueError, TypeError):
        urls = json.loads(row[10] or "[]")
    if not isinstance(urls, list):
        urls = []
    cand_url = str(match.get("url") or "").strip()
    if cand_url and cand_url not in urls:
        urls.append(cand_url)

    extra: dict[str, Any] = {}
    with contextlib.suppress(ValueError, TypeError):
        extra = json.loads(row[11] or "{}")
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
    artists_text = str(row[9] or "")
    if tag_pairs and "tags" not in locks:
        conn.executemany(
            "INSERT OR IGNORE INTO item_tags (item_id, ns, tag, full_tag) VALUES (?, ?, ?, ?);",
            [(item_id, ns, val, f"{ns}:{val}") for ns, val in tag_pairs],
        )
        creators = sorted(
            {
                str(r[0])
                for r in conn.execute(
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


def update_series_metadata(
    conn: sqlite3.Connection,
    series_id: int,
    fields: dict[str, Any],
    *,
    locked_fields: list[str] | None = None,
    auto_lock_edited: bool = True,
) -> dict[str, Any]:
    """Manually edits series metadata and updates field locks."""
    row = conn.execute(
        "SELECT title, sort_title, alt_title, summary, publisher, status FROM series WHERE id = ?;",
        (series_id,),
    ).fetchone()
    if not row:
        raise KeyError(f"Series #{series_id} not found")

    cur = {
        "title": str(row[0] or ""),
        "sort_title": str(row[1] or ""),
        "alt_title": str(row[2] or ""),
        "summary": str(row[3] or ""),
        "publisher": str(row[4] or ""),
        "status": str(row[5] or ""),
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
    row = conn.execute(f"SELECT {', '.join(cols)} FROM items WHERE id = ?;", (item_id,)).fetchone()
    if not row:
        raise KeyError(f"Item #{item_id} not found")

    cur = dict(zip(cols, row, strict=True))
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
        lib_row = conn.execute(
            "SELECT lib_type, series_mode FROM libraries WHERE id = ?;", (lib_id,)
        ).fetchone()
        if lib_row:
            sync_library_series(conn, lib_id, str(lib_row[0]), str(lib_row[1]))

    valid_locks = set(_EDITABLE_ITEM_STR_FIELDS) | {"rating", "rtl", "posted", "tags"}
    if locked_fields is not None:
        _replace_entity_locks(conn, "item", item_id, valid_locks, locked_fields)
        conn.commit()
    elif auto_lock_edited and updated:
        set_field_locks(conn, "item", item_id, updated, locked=True)
    else:
        conn.commit()

    sid_row = conn.execute("SELECT series_id FROM items WHERE id = ?;", (item_id,)).fetchone()
    return {
        "item_id": item_id,
        "series_id": int(sid_row[0]) if sid_row and sid_row[0] is not None else None,
        "updated_fields": updated,
        "locked_fields": sorted(get_locked_fields(conn, "item", item_id)),
    }
