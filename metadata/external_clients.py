"""HTTP clients for free, unpaywalled metadata providers (no local SQLite dependencies)."""

import contextlib
import html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any

from metadata.ranobedb import clean_isbn, score_title_and_authors

_USER_AGENT = "PandaShelf/0.1 (self-hosted library manager)"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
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


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [_WS_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def safe_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or raw == "":
        return default
    with contextlib.suppress(TypeError, ValueError):
        return float(raw)
    return default


def safe_int(raw: Any, default: int = 0) -> int:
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


def search_ranobedb_api(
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


def search_anilist(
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
            and safe_int(t.get("rank")) >= 60
        ]

        avg = m.get("averageScore")
        rating = round(float(avg) / 20.0, 2) if isinstance(avg, (int, float)) and avg > 0 else 0.0
        fmt_map = {"NOVEL": "Light Novel", "MANGA": "Manga", "ONE_SHOT": "One-Shot"}
        raw_fmt = str(m.get("format") or "").upper()
        year = safe_int((m.get("startDate") or {}).get("year"))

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
                summary=clean_text(m.get("description")),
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


def search_mangadex(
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
                summary=clean_text(_pick_lang_text(attrs.get("description"))),
                status=str(attrs.get("status") or "").title(),
                year=safe_int(attrs.get("year")),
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


def search_openlibrary(
    query: str,
    isbn: str = "",
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    cleaned_isbn = clean_isbn(isbn)
    params_dict: dict[str, str] = {
        "limit": str(limit),
        "fields": "key,title,subtitle,author_name,publisher,first_publish_year,isbn,subject,language,cover_i",
    }
    if cleaned_isbn:
        params_dict["isbn"] = cleaned_isbn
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
        chosen_isbn = next((x for x in isbns if len(clean_isbn(x)) == 13), "")
        if not chosen_isbn and isbns:
            chosen_isbn = isbns[0]

        subjects = [str(s).strip() for s in (doc.get("subject") or [])[:10] if str(s).strip()]
        langs = [str(lg).strip().lower() for lg in (doc.get("language") or []) if str(lg).strip()]
        lang_iso = langs[0][:2] if langs else ""
        cover_i = doc.get("cover_i")
        cover_url = f"https://covers.openlibrary.org/b/id/{cover_i}-M.jpg" if cover_i else ""

        score = (
            0.99
            if cleaned_isbn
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
                year=safe_int(doc.get("first_publish_year")),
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


def search_google_books(
    query: str,
    isbn: str = "",
    limit: int = 8,
    *,
    alt_queries: list[str] | None = None,
    local_authors: list[str] | None = None,
    target: str = "series",
) -> list[ExternalMatch]:
    cleaned_isbn = clean_isbn(isbn)
    q_expr = f"isbn:{cleaned_isbn}" if cleaned_isbn else query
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
        m_yr = _YEAR_RE.search(str(info.get("publishedDate") or ""))
        if m_yr:
            year = int(m_yr.group(1))

        rating = safe_float(info.get("averageRating"))
        img_links = info.get("imageLinks") or {}
        cover_url = str(img_links.get("thumbnail") or img_links.get("smallThumbnail") or "")
        if cover_url.startswith("http://"):
            cover_url = "https://" + cover_url[7:]

        score = (
            0.99
            if cleaned_isbn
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
                summary=clean_text(info.get("description")),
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
