"""E-Hentai / ExHentai query compilation, URL/cookie building, and HTML search parsing."""

import hashlib
import html
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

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

MAX_EH_SEARCH_LEN = 190


class DiscoverAbortError(RuntimeError):
    """Raised when the remote site signals a ban, Sad Panda, or auth failure."""


def compute_f_cats(config: dict[str, Any], dcfg: dict[str, Any], args: Any) -> int:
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


def build_cookie_header(dcfg: dict[str, Any]) -> str:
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


def build_queries_from_rule(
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


def compile_filter_jobs(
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
    if not (raw_inc or cat_overrides or any(global_rule)):
        return []

    # Explicit --f-cats / --all-categories overrides category splitting
    if args.f_cats is not None or args.all_categories:
        forced_fcats = compute_f_cats(config, dcfg, args)
        return [
            ("filters", q, forced_fcats, omitted)
            for q, omitted in build_queries_from_rule(*global_rule)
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
        label = (
            "filters:all"
            if cats_in_group >= set(EH_CATEGORY_BITS)
            else "filters:" + ",".join(sorted(cats_in_group))
        )
        for q, omitted in build_queries_from_rule(*rule):
            jobs.append((label, q, g_fcats, omitted))
    return jobs


def make_query_key(site: str, query_text: str, f_cats: int, only_torrents: bool) -> str:
    raw = f"{site}|{query_text.strip()}|{f_cats}|{int(only_torrents)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def build_search_url(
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


def fetch_search_page(url: str, cookie_header: str, site: str) -> str:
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


def parse_search_html(page_html: str) -> tuple[list[tuple[int, str]], str]:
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
