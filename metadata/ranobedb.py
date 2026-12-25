"""Offline RanobeDB SQLite query engine and title/author similarity scoring."""

import atexit
import contextlib
import difflib
import os
import re
import sqlite3
import threading
import unicodedata
from collections import Counter
from typing import Any

_NORM_RE = re.compile(r"[\W_]+")
_ISBN_RE = re.compile(r"[^0-9Xx]")
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|an?)\s+", re.IGNORECASE)
_VOL_SUFFIX_RE = re.compile(
    r"(?:[\s,:\-–—]+(?:vol(?:ume)?\.?|v\.?|book|part|pt\.?)\s*\d+(?:\.\d+)?)\b.*$",
    re.IGNORECASE,
)
_VOL_NUM_RE = re.compile(r"\b(?:vol(?:ume)?\.?|v\.?|book)\s*0*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_PART_NUM_RE = re.compile(r"\b(?:part|pt\.?)\s*0*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_SUBTITLE_SEP_RE = re.compile(r"^[\s]*[:\-–—―~|/]")
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "your",
    "about",
    "after",
    "before",
    "vol",
    "volume",
    "novel",
    "light",
    "edition",
    "series",
}


def norm_title(raw: str) -> str:
    return _NORM_RE.sub(" ", unicodedata.normalize("NFKC", raw or "").lower()).strip()


def strip_leading_article(norm: str) -> str:
    return _LEADING_ARTICLE_RE.sub("", norm).strip()


def strip_volume_suffix(title: str) -> str:
    cleaned = _VOL_SUFFIX_RE.sub("", (title or "").strip()).strip(" -–—:,")
    return cleaned or (title or "").strip()


def clean_isbn(raw: str) -> str:
    return _ISBN_RE.sub("", raw or "").upper()


def _parse_pg_array_elements(inner: str) -> list[str]:
    """Parses the body of a PostgreSQL TEXT[] literal (e.g. a,"b, c","d\\"e")."""
    items: list[str] = []
    buf: list[str] = []
    in_quote = False
    was_quoted = False
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quote = False
            else:
                buf.append(ch)
        elif ch == '"':
            in_quote = True
            was_quoted = True
        elif ch == ",":
            val = "".join(buf)
            if was_quoted or val.upper() != "NULL":
                items.append(val)
            buf = []
            was_quoted = False
        else:
            buf.append(ch)
        i += 1
    if buf or was_quoted:
        val = "".join(buf)
        if was_quoted or val.upper() != "NULL":
            items.append(val)
    return items


def split_aliases(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if not text:
        return []
    raw_items = (
        _parse_pg_array_elements(text[1:-1])
        if (text.startswith("{") and text.endswith("}"))
        else [text]
    )
    out: list[str] = []
    seen: set[str] = set()
    for chunk in raw_items:
        for line in re.split(r"[\r\n]+", chunk):
            cleaned = line.strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                out.append(cleaned)
    return out


def _extract_vol_signature(raw: str) -> tuple[str, str]:
    """Returns (part_num, vol_num) extracted from a book title, or ('', '')."""
    pm = _PART_NUM_RE.search(raw or "")
    vm = _VOL_NUM_RE.search(raw or "")
    return (pm.group(1) if pm else "", vm.group(1) if vm else "")


def _prefix_bounds(prefix: str) -> tuple[str, str]:
    """Returns inclusive/exclusive bounds for B-tree indexed prefix queries in SQLite."""
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _fts_match_expr(tokens: list[str]) -> str:
    cleaned = [t.replace('"', "").strip() for t in tokens if t and t.strip()]
    return " AND ".join(f'"{t}"*' for t in cleaned)


def _author_token_sets(authors: list[str] | None) -> list[set[str]]:
    out: list[set[str]] = []
    for raw in authors or []:
        for part in re.split(r"[,;/&]+", str(raw or "")):
            toks = {t for t in norm_title(part).split() if len(t) >= 2}
            if toks:
                out.append(toks)
    return out


def authors_overlap(local_authors: list[str] | None, cand_authors: list[str] | None) -> bool | None:
    """
    Returns True if any author matches (order-insensitive for Western vs JP name order),
    False if both sides have authors and none overlap, or None if either side is empty.
    """
    loc = _author_token_sets(local_authors)
    cand = _author_token_sets(cand_authors)
    if not loc or not cand:
        return None
    for lt in loc:
        for ct in cand:
            if lt == ct:
                return True
            if len(lt) >= 2 and len(ct) >= 2 and (lt.issubset(ct) or ct.issubset(lt)):
                return True
            shared = lt & ct
            if len(shared) >= 2:
                return True
            if len(shared) == 1 and len(next(iter(shared))) >= 5 and (len(lt) == 1 or len(ct) == 1):
                return True
    return False


def score_title_and_authors(
    queries: list[str],
    cand_titles: list[str],
    *,
    local_authors: list[str] | None = None,
    cand_authors: list[str] | None = None,
    target: str = "series",
) -> float:
    """
    Start-anchored title + subtitle-prefix similarity with author cross-checking.
    Fixes short LN folder names (e.g. '7th Time Loop') while preventing suffix false positives
    (e.g. '!Side Stories' matching 'Durarara!! Side Stories?!').
    """
    clean_queries = [q.strip() for q in queries if q and q.strip()]
    clean_cands = [c.strip() for c in cand_titles if c and c.strip()]
    if not clean_queries or not clean_cands:
        return 0.0

    best = 0.0
    exact_hit = False
    best_aligned = False
    author_match = authors_overlap(local_authors, cand_authors)

    for raw_q in clean_queries:
        nq = norm_title(raw_q)
        if not nq:
            continue
        nq_no_art = strip_leading_article(nq)
        q_is_digits = nq.isdigit()
        q_has_vol = bool(_VOL_SUFFIX_RE.search(raw_q))
        q_part, q_vol = _extract_vol_signature(raw_q) if target == "item" else ("", "")
        q_lead = (nq_no_art or nq).split()[0]

        for raw_c in clean_cands:
            nc = norm_title(raw_c)
            if not nc:
                continue
            nc_no_art = strip_leading_article(nc)
            c_lead = (nc_no_art or nc).split()[0]
            aligned = q_lead == c_lead

            if nq == nc or (nq_no_art and nq_no_art == nc_no_art):
                score = 1.0
                exact_hit = True
                aligned = True
            else:
                ratio = max(
                    difflib.SequenceMatcher(None, nq, nc).ratio(),
                    difflib.SequenceMatcher(None, nq_no_art, nc_no_art).ratio()
                    if (nq_no_art and nc_no_art)
                    else 0.0,
                )
                score = ratio

                # Start-anchored prefix matching (short folder title -> full LN title with subtitle)
                for qv, cv in ((nq, nc), (nq_no_art, nc_no_art)):
                    if not qv or not cv:
                        continue
                    q_words = qv.split()
                    if cv.startswith(qv + " ") and (len(qv) >= 8 or len(q_words) >= 2):
                        aligned = True
                        pos = raw_c.lower().find(raw_q.lower())
                        tail = raw_c[pos + len(raw_q) :] if pos >= 0 else ""
                        if pos == 0 and _SUBTITLE_SEP_RE.match(tail):
                            score = max(score, 0.93)
                        else:
                            score = max(score, 0.87)
                    elif cv.startswith(qv) and len(qv) >= 18:
                        aligned = True
                        score = max(score, 0.88)
                    elif qv.startswith(cv + " ") and (len(cv) >= 8 or len(cv.split()) >= 2):
                        aligned = True
                        score = max(score, 0.86)
                    elif q_is_digits and cv.startswith(qv + " ") and len(qv) >= 2:
                        aligned = True
                        if author_match is True:
                            score = max(score, 0.95)
                        elif raw_c.lower().startswith(raw_q.lower()) and _SUBTITLE_SEP_RE.match(
                            raw_c[len(raw_q) :]
                        ):
                            score = max(score, 0.85)

            # Guard volume/part numbers on item matches so Vol. 2 never matches Vol. 12
            if target == "item" and (q_vol or q_part):
                c_part, c_vol = _extract_vol_signature(raw_c)
                if (q_vol and c_vol and q_vol != c_vol) or (q_part and c_part and q_part != c_part):
                    score = min(score, 0.45)
                elif (
                    q_vol
                    and c_vol == q_vol
                    and (not q_part or not c_part or q_part == c_part)
                    and score >= 0.65
                ):
                    score = min(0.99, score + 0.05)

            # Penalize single-volume hits when enriching a series (unless query specifies a volume)
            if target == "series" and not q_has_vol and _VOL_SUFFIX_RE.search(raw_c):
                score = max(0.0, score - 0.16)

            # Penalize very short generic or single-digit queries unless author confirms them
            if (len(nq) <= 2 or q_is_digits) and author_match is not True and not exact_hit:
                score = min(score, 0.50)

            if score > best or (score == best and aligned and not best_aligned):
                best = score
                best_aligned = aligned

    if author_match is True and best >= 0.42:
        if exact_hit or best_aligned:
            best = min(1.0 if exact_hit else 0.99, best + 0.15)
        else:
            # Same author but different leading title word (e.g. sequel/spinoff): keep below auto-apply
            best = min(0.82, best + 0.06)
    elif author_match is False and not exact_hit and best < 0.94:
        best = max(0.0, best - 0.22)

    return round(best, 3)


def _parse_year(val: Any) -> int:
    if val is None:
        return 0
    if isinstance(val, int):
        if 10000000 <= val <= 99999999:
            return val // 10000
        if 1900 <= val <= 2100:
            return val
        return 0
    s = str(val).strip()
    if not s:
        return 0
    if s.isdigit():
        return _parse_year(int(s))
    m = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    return int(m.group(1)) if m else 0


# ------------------------------------------------------------------
# Offline Local SQLite Query Engine
# ------------------------------------------------------------------
def _open_ro(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA cache_size = -32000;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    with contextlib.suppress(sqlite3.Error):
        conn.execute("PRAGMA mmap_size = 268435456;")
    return conn


def _normalize_rating(raw: float | None, max_scale: float) -> float:
    if raw is None or raw <= 0:
        return 0.0
    if max_scale > 12.0:
        return round(min(5.0, raw / 20.0), 2)
    if max_scale > 5.5:
        return round(min(5.0, raw / 2.0), 2)
    return round(min(5.0, raw), 2)


def _distinctive_tokens(query: str) -> list[str]:
    toks = [t for t in norm_title(query).split() if len(t) >= 3]
    non_stop = [t for t in toks if t not in _STOPWORDS]
    pool = non_stop if non_stop else toks
    pool.sort(key=len, reverse=True)
    return pool[:2]


def _hydrate_series(
    conn: sqlite3.Connection,
    series_id: int,
    *,
    max_rating_scale: float,
    queries: list[str],
    local_authors: list[str] | None,
    forced_score: float | None = None,
) -> dict[str, Any] | None:
    srow = conn.execute(
        """
        SELECT id, olang, publication_status, aliases, description,
               start_date, c_start_date, c_average, mal_id, anilist_id, hidden
        FROM series
        WHERE id = ? AND hidden = 0;
        """,
        (series_id,),
    ).fetchone()
    if not srow:
        return None

    trows = conn.execute(
        "SELECT lang, official, title, romaji FROM series_title WHERE series_id = ?;",
        (series_id,),
    ).fetchall()

    en_off = [
        str(r["title"]).strip() for r in trows if r["lang"] == "en" and r["official"] and r["title"]
    ]
    en_any = [str(r["title"]).strip() for r in trows if r["lang"] == "en" and r["title"]]
    romajis = [str(r["romaji"]).strip() for r in trows if r["romaji"]]
    natives = [str(r["title"]).strip() for r in trows if r["lang"] != "en" and r["title"]]
    all_titles = [
        t
        for t in (*en_off, *en_any, *romajis, *natives, *split_aliases(str(srow["aliases"] or "")))
        if t
    ]

    title = (en_off or en_any or romajis or natives or [f"RanobeDB #{series_id}"])[0]
    alt_title = next((cand for cand in (*natives, *romajis) if cand and cand != title), "")

    # Staff (authors & illustrators) via series_book -> book_staff_alias -> staff_alias
    staff_rows = conn.execute(
        """
        SELECT DISTINCT bsa.role_type, COALESCE(NULLIF(sa.romaji, ''), sa.name) AS staff_name
        FROM series_book sb
        JOIN book_staff_alias bsa ON bsa.book_id = sb.book_id
        JOIN staff_alias sa ON sa.id = bsa.staff_alias_id
        WHERE sb.series_id = ?;
        """,
        (series_id,),
    ).fetchall()
    authors: list[str] = []
    artists: list[str] = []
    for r in staff_rows:
        clean_nm = str(r["staff_name"] or "").strip()
        if not clean_nm:
            continue
        rt = str(r["role_type"] or "").lower()
        if "artist" in rt or "illust" in rt or "art" in rt:
            if clean_nm not in artists:
                artists.append(clean_nm)
        elif clean_nm not in authors:
            authors.append(clean_nm)

    # Prefer English publisher via releases, fallback to any publisher
    pub_row = conn.execute(
        """
        SELECT COALESCE(NULLIF(p.name, ''), p.romaji) AS pub_name, COUNT(*) AS cnt
        FROM series_book sb
        JOIN release_book rb ON rb.book_id = sb.book_id
        JOIN release r ON r.id = rb.release_id AND r.hidden = 0
        JOIN release_publisher rp ON rp.release_id = r.id
        JOIN publisher p ON p.id = rp.publisher_id
        WHERE sb.series_id = ?
        GROUP BY p.id
        ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC, cnt DESC
        LIMIT 1;
        """,
        (series_id,),
    ).fetchone()
    publisher = str(pub_row["pub_name"]).strip() if pub_row and pub_row["pub_name"] else ""

    # Tags & genres
    tag_rows = conn.execute(
        """
        SELECT t.name, LOWER(COALESCE(t.ttype, '')) AS ttype
        FROM series_tag st
        JOIN tag t ON t.id = st.tag_id
        WHERE st.series_id = ?
        ORDER BY t.name ASC;
        """,
        (series_id,),
    ).fetchall()
    genres = [str(r["name"]).strip() for r in tag_rows if r["name"] and r["ttype"] == "genre"]
    tags = [str(r["name"]).strip() for r in tag_rows if r["name"] and r["ttype"] != "genre"]

    # Summary fallback: first volume English release description if series description empty
    summary = str(srow["description"] or "").strip()
    if not summary:
        drow = conn.execute(
            """
            SELECT r.description
            FROM series_book sb
            JOIN release_book rb ON rb.book_id = sb.book_id
            JOIN release r ON r.id = rb.release_id AND r.hidden = 0
            WHERE sb.series_id = ? AND r.description != ''
            ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC, sb.sort_order ASC
            LIMIT 1;
            """,
            (series_id,),
        ).fetchone()
        if drow and drow["description"]:
            summary = str(drow["description"]).strip()

    # Cover image from first book
    cov_row = conn.execute(
        """
        SELECT img.filename
        FROM series_book sb
        JOIN book b ON b.id = sb.book_id AND b.hidden = 0
        JOIN image img ON img.id = COALESCE(b.c_image_id, b.image_id)
        WHERE sb.series_id = ? AND img.filename != ''
        ORDER BY sb.sort_order ASC, sb.book_id ASC
        LIMIT 1;
        """,
        (series_id,),
    ).fetchone()
    cover_url = (
        f"https://images.ranobedb.org/{cov_row['filename']}"
        if cov_row and cov_row["filename"]
        else ""
    )

    raw_status = str(srow["publication_status"] or "").strip().lower()
    status = "" if raw_status in ("", "unknown") else raw_status.replace("_", " ").title()
    year = _parse_year(srow["c_start_date"]) or _parse_year(srow["start_date"])
    rating = _normalize_rating(srow["c_average"], max_rating_scale)

    score = (
        forced_score
        if forced_score is not None
        else score_title_and_authors(
            queries,
            all_titles,
            local_authors=local_authors,
            cand_authors=[*authors, *artists],
            target="series",
        )
    )

    return {
        "provider": "ranobedb",
        "external_id": str(series_id),
        "title": title,
        "alt_title": alt_title,
        "summary": summary,
        "publisher": publisher,
        "status": status,
        "year": year,
        "rating": rating,
        "language_iso": "en" if (en_off or en_any) else str(srow["olang"] or ""),
        "isbn": "",
        "media_format": "Light Novel",
        "authors": authors[:6],
        "artists": artists[:4],
        "genres": genres[:12],
        "tags": tags[:15],
        "cover_url": cover_url,
        "url": f"https://ranobedb.org/series/{series_id}",
        "score": score,
    }


def _hydrate_book_release(
    conn: sqlite3.Connection,
    book_id: int,
    release_id: int | None,
    *,
    max_rating_scale: float,
    queries: list[str],
    local_authors: list[str] | None,
    forced_score: float | None = None,
) -> dict[str, Any] | None:
    brow = conn.execute(
        """
        SELECT id, olang, release_date, c_release_date, description, image_id, c_image_id
        FROM book
        WHERE id = ? AND hidden = 0;
        """,
        (book_id,),
    ).fetchone()
    if not brow:
        return None

    rrow = None
    if release_id is not None:
        rrow = conn.execute(
            """
            SELECT id, release_date, lang, description, title, romaji, isbn13, image_id
            FROM release
            WHERE id = ? AND hidden = 0;
            """,
            (release_id,),
        ).fetchone()
    if rrow is None:
        rrow = conn.execute(
            """
            SELECT r.id, r.release_date, r.lang, r.description, r.title, r.romaji, r.isbn13, r.image_id
            FROM release_book rb
            JOIN release r ON r.id = rb.release_id AND r.hidden = 0
            WHERE rb.book_id = ?
            ORDER BY CASE WHEN r.lang = 'en' THEN 0 ELSE 1 END ASC,
                     CASE
                         WHEN (SELECT COUNT(*) FROM release_book rb2 WHERE rb2.release_id = r.id) = 1
                         THEN 0 ELSE 1
                     END ASC,
                     CASE WHEN r.description != '' THEN 0 ELSE 1 END ASC,
                     r.id ASC
            LIMIT 1;
            """,
            (book_id,),
        ).fetchone()

    btrows = conn.execute(
        "SELECT lang, official, title, romaji FROM book_title WHERE book_id = ?;", (book_id,)
    ).fetchall()
    en_bt = [str(r["title"]).strip() for r in btrows if r["lang"] == "en" and r["title"]]
    rom_bt = [str(r["romaji"]).strip() for r in btrows if r["romaji"]]
    nat_bt = [str(r["title"]).strip() for r in btrows if r["lang"] != "en" and r["title"]]

    rel_title = str(rrow["title"] or "").strip() if rrow else ""
    rel_rom = str(rrow["romaji"] or "").strip() if rrow else ""
    title = rel_title or (en_bt or rom_bt or nat_bt or [f"RanobeDB Book #{book_id}"])[0]
    alt_title = next((t for t in (*nat_bt, rel_rom, *rom_bt) if t and t != title), "")
    all_titles = [t for t in (rel_title, rel_rom, *en_bt, *rom_bt, *nat_bt) if t]

    staff_rows = conn.execute(
        """
        SELECT DISTINCT bsa.role_type, COALESCE(NULLIF(sa.romaji, ''), sa.name) AS staff_name
        FROM book_staff_alias bsa
        JOIN staff_alias sa ON sa.id = bsa.staff_alias_id
        WHERE bsa.book_id = ?;
        """,
        (book_id,),
    ).fetchall()
    authors: list[str] = []
    artists: list[str] = []
    for r in staff_rows:
        clean_nm = str(r["staff_name"] or "").strip()
        if not clean_nm:
            continue
        rt = str(r["role_type"] or "").lower()
        if "artist" in rt or "illust" in rt or "art" in rt:
            if clean_nm not in artists:
                artists.append(clean_nm)
        elif clean_nm not in authors:
            authors.append(clean_nm)

    publisher = ""
    if rrow is not None:
        prow = conn.execute(
            """
            SELECT COALESCE(NULLIF(p.name, ''), p.romaji) AS pub_name
            FROM release_publisher rp
            JOIN publisher p ON p.id = rp.publisher_id
            WHERE rp.release_id = ?
            LIMIT 1;
            """,
            (int(rrow["id"]),),
        ).fetchone()
        if prow and prow["pub_name"]:
            publisher = str(prow["pub_name"]).strip()

    s_row = conn.execute(
        """
        SELECT s.id, s.c_average, s.description
        FROM series_book sb
        JOIN series s ON s.id = sb.series_id
        WHERE sb.book_id = ?
        LIMIT 1;
        """,
        (book_id,),
    ).fetchone()
    series_id = int(s_row["id"]) if s_row else None
    rating = _normalize_rating(s_row["c_average"], max_rating_scale) if s_row else 0.0

    genres: list[str] = []
    tags: list[str] = []
    if series_id is not None:
        for trow in conn.execute(
            """
            SELECT t.name, LOWER(COALESCE(t.ttype, '')) AS ttype
            FROM series_tag st
            JOIN tag t ON t.id = st.tag_id
            WHERE st.series_id = ?
            ORDER BY t.name ASC;
            """,
            (series_id,),
        ):
            if trow["name"]:
                (genres if trow["ttype"] == "genre" else tags).append(str(trow["name"]).strip())

    summary = (
        (str(rrow["description"] or "").strip() if rrow else "")
        or str(brow["description"] or "").strip()
        or (str(s_row["description"] or "").strip() if s_row else "")
    )

    img_id = (
        (rrow["image_id"] if rrow and rrow["image_id"] else None)
        or brow["c_image_id"]
        or brow["image_id"]
    )
    cover_url = ""
    if img_id:
        irow = conn.execute("SELECT filename FROM image WHERE id = ?;", (img_id,)).fetchone()
        if irow and irow["filename"]:
            cover_url = f"https://images.ranobedb.org/{irow['filename']}"

    year = (
        _parse_year(rrow["release_date"] if rrow else None)
        or _parse_year(brow["c_release_date"])
        or _parse_year(brow["release_date"])
    )
    score = (
        forced_score
        if forced_score is not None
        else score_title_and_authors(
            queries,
            all_titles,
            local_authors=local_authors,
            cand_authors=[*authors, *artists],
            target="item",
        )
    )

    return {
        "provider": "ranobedb",
        "external_id": f"book:{book_id}",
        "title": title,
        "alt_title": alt_title,
        "summary": summary,
        "publisher": publisher,
        "status": "",
        "year": year,
        "rating": rating,
        "language_iso": str(rrow["lang"] or "") if rrow else str(brow["olang"] or ""),
        "isbn": str(rrow["isbn13"] or "") if rrow else "",
        "media_format": "Light Novel",
        "authors": authors[:6],
        "artists": artists[:4],
        "genres": genres[:12],
        "tags": tags[:15],
        "cover_url": cover_url,
        "url": f"https://ranobedb.org/book/{book_id}",
        "score": score,
    }


_READERS_LOCK = threading.Lock()
_OPEN_READERS: set["RanobeDBReader"] = set()


class RanobeDBReader:
    """Reusable, mmap-backed read-only handle for fast offline RanobeDB lookups."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self.conn = _open_ro(self.db_path)
        with _READERS_LOCK:
            _OPEN_READERS.add(self)
        m_row = self.conn.execute("SELECT value FROM meta WHERE key = 'max_c_average';").fetchone()
        self.max_scale = float(m_row["value"]) if m_row and m_row["value"] else 10.0
        tables = {
            str(r["name"])
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
            )
        }
        self._has_series_fts = "series_title_fts" in tables
        self._has_book_fts = "book_title_fts" in tables
        self._has_staff_fts = "staff_alias_fts" in tables

    def close(self) -> None:
        with _READERS_LOCK:
            _OPEN_READERS.discard(self)
        with contextlib.suppress(sqlite3.Error):
            self.conn.close()

    def search(
        self,
        query: str,
        *,
        isbns: list[str] | None = None,
        authors: list[str] | None = None,
        alt_queries: list[str] | None = None,
        target: str = "series",
        ranobedb_series_id: int | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        all_queries = [q.strip() for q in [query, *(alt_queries or [])] if q and q.strip()]
        norm_queries = list(dict.fromkeys(norm_title(q) for q in all_queries if norm_title(q)))
        clean_isbns = list(dict.fromkeys(clean_isbn(x) for x in (isbns or []) if clean_isbn(x)))
        if target == "item":
            return self._search_items(
                all_queries,
                norm_queries,
                clean_isbns,
                authors=authors,
                ranobedb_series_id=ranobedb_series_id,
                limit=limit,
            )
        return self._search_series(
            all_queries, norm_queries, clean_isbns, authors=authors, limit=limit
        )

    def _search_items(
        self,
        all_queries: list[str],
        norm_queries: list[str],
        clean_isbns: list[str],
        *,
        authors: list[str] | None,
        ranobedb_series_id: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        conn = self.conn
        results: list[dict[str, Any]] = []
        seen_books: set[int] = set()

        if clean_isbns:
            qm = ",".join("?" for _ in clean_isbns)
            for row in conn.execute(
                f"""
                SELECT r.id AS release_id, rb.book_id
                FROM release r
                JOIN release_book rb ON rb.release_id = r.id
                WHERE r.isbn13 IN ({qm}) AND r.hidden = 0;
                """,
                clean_isbns,
            ):
                bid_i = int(row["book_id"])
                if bid_i in seen_books:
                    continue
                seen_books.add(bid_i)
                hit = _hydrate_book_release(
                    conn,
                    bid_i,
                    int(row["release_id"]),
                    max_rating_scale=self.max_scale,
                    queries=all_queries,
                    local_authors=authors,
                    forced_score=1.0,
                )
                if hit:
                    results.append(hit)
            if results:
                return results[:limit]

        # Fast path: when parent series is already matched to RanobeDB, only score its books
        if ranobedb_series_id is not None:
            scoped_results: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT book_id FROM series_book WHERE series_id = ? ORDER BY sort_order ASC;",
                (int(ranobedb_series_id),),
            ):
                bid_i = int(row["book_id"])
                if bid_i in seen_books:
                    continue
                seen_books.add(bid_i)
                hit = _hydrate_book_release(
                    conn,
                    bid_i,
                    None,
                    max_rating_scale=self.max_scale,
                    queries=all_queries,
                    local_authors=authors,
                )
                if hit:
                    scoped_results.append(hit)
            if scoped_results:
                scoped_results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
                if scoped_results[0]["score"] >= 0.78:
                    return scoped_results[:limit]
                results.extend(scoped_results)

        cand_books: list[int] = []

        def _add_bid(bid_val: int) -> None:
            if bid_val not in seen_books:
                seen_books.add(bid_val)
                cand_books.append(bid_val)

        for nq in norm_queries[:3]:
            for row in conn.execute(
                """
                SELECT book_id FROM book_title WHERE title_norm = ?
                UNION
                SELECT book_id FROM book_title WHERE romaji_norm = ?
                UNION
                SELECT rb.book_id
                FROM release r
                JOIN release_book rb ON rb.release_id = r.id
                WHERE r.hidden = 0 AND r.title_norm = ?
                LIMIT 20;
                """,
                (nq, nq, nq),
            ):
                _add_bid(int(row["book_id"]))
            if len(nq) >= 5 and len(cand_books) < 25:
                lo, hi = _prefix_bounds(nq)
                for row in conn.execute(
                    """
                    SELECT book_id FROM book_title WHERE title_norm >= ? AND title_norm < ?
                    UNION
                    SELECT book_id FROM book_title WHERE romaji_norm >= ? AND romaji_norm < ?
                    UNION
                    SELECT rb.book_id
                    FROM release r
                    JOIN release_book rb ON rb.release_id = r.id
                    WHERE r.hidden = 0 AND r.title_norm >= ? AND r.title_norm < ?
                    LIMIT 25;
                    """,
                    (lo, hi, lo, hi, lo, hi),
                ):
                    _add_bid(int(row["book_id"]))
            if len(cand_books) < 25:
                toks = _distinctive_tokens(nq)
                if toks:
                    if self._has_book_fts:
                        expr = _fts_match_expr(toks)
                        if expr:
                            with contextlib.suppress(sqlite3.OperationalError):
                                for row in conn.execute(
                                    """
                                    SELECT DISTINCT book_id FROM book_title_fts
                                    WHERE book_title_fts MATCH ?
                                    LIMIT 30;
                                    """,
                                    (expr,),
                                ):
                                    _add_bid(int(row["book_id"]))
                    else:
                        where = " AND ".join("title_norm LIKE ?" for _ in toks)
                        params = [f"%{t}%" for t in toks]
                        for row in conn.execute(
                            f"SELECT DISTINCT book_id FROM book_title WHERE {where} LIMIT 30;",
                            params,
                        ):
                            _add_bid(int(row["book_id"]))

        for bid in cand_books[:35]:
            hit = _hydrate_book_release(
                conn,
                bid,
                None,
                max_rating_scale=self.max_scale,
                queries=all_queries,
                local_authors=authors,
            )
            if hit:
                results.append(hit)
        results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
        return results[:limit]

    def _search_series(
        self,
        all_queries: list[str],
        norm_queries: list[str],
        clean_isbns: list[str],
        *,
        authors: list[str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        conn = self.conn
        isbn_series_hits: Counter[int] = Counter()
        if clean_isbns:
            for i in range(0, len(clean_isbns), 500):
                chunk = clean_isbns[i : i + 500]
                qm = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"""
                    SELECT DISTINCT sb.series_id, r.isbn13
                    FROM release r
                    JOIN release_book rb ON rb.release_id = r.id
                    JOIN series_book sb ON sb.book_id = rb.book_id
                    WHERE r.isbn13 IN ({qm}) AND r.hidden = 0;
                    """,
                    chunk,
                ):
                    isbn_series_hits[int(row["series_id"])] += 1

        results: list[dict[str, Any]] = []
        seen_sids: set[int] = set()
        if isbn_series_hits:
            for sid, _cnt in isbn_series_hits.most_common(limit):
                seen_sids.add(sid)
                hit = _hydrate_series(
                    conn,
                    sid,
                    max_rating_scale=self.max_scale,
                    queries=all_queries,
                    local_authors=authors,
                    forced_score=1.0,
                )
                if hit:
                    results.append(hit)
            if results:
                return results[:limit]

        cand_sids: list[int] = []

        def _add_sid(sid_val: int) -> None:
            if sid_val not in seen_sids:
                seen_sids.add(sid_val)
                cand_sids.append(sid_val)

        # 1. Exact title & alias matches (B-tree indexed)
        for nq in norm_queries[:3]:
            for variant in dict.fromkeys((nq, strip_leading_article(nq))):
                if not variant:
                    continue
                for row in conn.execute(
                    """
                    SELECT series_id FROM series_title WHERE title_norm = ?
                    UNION
                    SELECT series_id FROM series_title WHERE romaji_norm = ?
                    UNION
                    SELECT series_id FROM series_alias WHERE alias_norm = ?
                    LIMIT 20;
                    """,
                    (variant, variant, variant),
                ):
                    _add_sid(int(row["series_id"]))

        # 2. Start-anchored prefix matches (B-tree range indexed)
        for nq in norm_queries[:3]:
            if len(nq) < 4:
                continue
            for variant in dict.fromkeys((nq, strip_leading_article(nq))):
                if len(variant) < 4:
                    continue
                lo, hi = _prefix_bounds(variant)
                for row in conn.execute(
                    """
                    SELECT series_id FROM series_title WHERE title_norm >= ? AND title_norm < ?
                    UNION
                    SELECT series_id FROM series_title WHERE romaji_norm >= ? AND romaji_norm < ?
                    UNION
                    SELECT series_id FROM series_alias WHERE alias_norm >= ? AND alias_norm < ?
                    LIMIT 25;
                    """,
                    (lo, hi, lo, hi, lo, hi),
                ):
                    _add_sid(int(row["series_id"]))

        # 3. Distinctive-token fallback (FTS5 when available, else LIKE)
        if len(cand_sids) < 15:
            for nq in norm_queries[:2]:
                toks = _distinctive_tokens(nq)
                if not toks:
                    continue
                if self._has_series_fts:
                    expr = _fts_match_expr(toks)
                    if expr:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for row in conn.execute(
                                """
                                SELECT DISTINCT series_id FROM series_title_fts
                                WHERE series_title_fts MATCH ?
                                LIMIT 30;
                                """,
                                (expr,),
                            ):
                                _add_sid(int(row["series_id"]))
                else:
                    w_title = " AND ".join("title_norm LIKE ?" for _ in toks)
                    w_rom = " AND ".join("romaji_norm LIKE ?" for _ in toks)
                    params = [f"%{t}%" for t in toks]
                    for row in conn.execute(
                        f"""
                        SELECT DISTINCT series_id FROM series_title
                        WHERE ({w_title}) OR ({w_rom})
                        LIMIT 30;
                        """,
                        [*params, *params],
                    ):
                        _add_sid(int(row["series_id"]))

        # 4. Author-assisted discovery (FTS5 when available, else LIKE)
        if authors and len(cand_sids) < 25:
            for tset in _author_token_sets(authors)[:2]:
                longest = sorted(tset, key=len, reverse=True)[:2]
                if not longest or len(longest[0]) < 4:
                    continue
                if self._has_staff_fts:
                    expr = _fts_match_expr(longest)
                    if expr:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for row in conn.execute(
                                """
                                SELECT DISTINCT sb.series_id
                                FROM staff_alias_fts fts
                                JOIN book_staff_alias bsa ON bsa.staff_alias_id = fts.staff_alias_id
                                JOIN series_book sb ON sb.book_id = bsa.book_id
                                WHERE staff_alias_fts MATCH ?
                                LIMIT 30;
                                """,
                                (expr,),
                            ):
                                _add_sid(int(row["series_id"]))
                else:
                    w = " AND ".join("romaji_norm LIKE ?" for _ in longest)
                    p = [f"%{t}%" for t in longest]
                    for row in conn.execute(
                        f"""
                        SELECT DISTINCT sb.series_id
                        FROM staff_alias sa
                        JOIN book_staff_alias bsa ON bsa.staff_alias_id = sa.id
                        JOIN series_book sb ON sb.book_id = bsa.book_id
                        WHERE {w}
                        LIMIT 30;
                        """,
                        p,
                    ):
                        _add_sid(int(row["series_id"]))

        for sid in cand_sids[:40]:
            hit = _hydrate_series(
                conn,
                sid,
                max_rating_scale=self.max_scale,
                queries=all_queries,
                local_authors=authors,
            )
            if hit:
                results.append(hit)

        results.sort(key=lambda r: (r["score"], r["rating"]), reverse=True)
        return results[:limit]


def _close_all_readers() -> None:
    with _READERS_LOCK:
        readers = list(_OPEN_READERS)
        _OPEN_READERS.clear()
    for reader in readers:
        with contextlib.suppress(sqlite3.Error):
            reader.conn.close()


atexit.register(_close_all_readers)

_THREAD_READERS = threading.local()


def _get_cached_reader(db_path: str) -> RanobeDBReader | None:
    if not db_path or not os.path.isfile(db_path):
        return None
    abs_p = os.path.abspath(db_path)
    try:
        st = os.stat(abs_p)
        sig = (st.st_mtime_ns, st.st_ino)
    except OSError:
        return None
    cache: dict[str, tuple[tuple[int, int], RanobeDBReader]] | None = getattr(
        _THREAD_READERS, "cache", None
    )
    if cache is None:
        cache = {}
        _THREAD_READERS.cache = cache
    cached = cache.get(abs_p)
    if cached is not None:
        old_sig, reader = cached
        if old_sig == sig:
            return reader
        reader.close()
    reader = RanobeDBReader(abs_p)
    cache[abs_p] = (sig, reader)
    return reader


def search_ranobedb_local(
    db_path: str,
    query: str,
    *,
    isbns: list[str] | None = None,
    authors: list[str] | None = None,
    alt_queries: list[str] | None = None,
    target: str = "series",
    ranobedb_series_id: int | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Instant offline RanobeDB search backed by a thread-local mmap connection."""
    reader = _get_cached_reader(db_path)
    if reader is None:
        return []
    return reader.search(
        query,
        isbns=isbns,
        authors=authors,
        alt_queries=alt_queries,
        target=target,
        ranobedb_series_id=ranobedb_series_id,
        limit=limit,
    )


if __name__ == "__main__":
    from metadata.ranobedb_import import main

    main()
