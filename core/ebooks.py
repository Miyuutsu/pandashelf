"""Headless EPUB/PDF metadata parsing, cover extraction, and flexible series hierarchy inference."""

import contextlib
import html
import html.entities
import io
import mimetypes
import os
import posixpath
import re
import threading
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from typing import Any

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ISBN_CLEAN_RE = re.compile(r"[^0-9Xx]")
_ISBN_MATCH_RE = re.compile(r"(?:97[89]\d{10}|\d{9}[\dXx])")
_UUID_RE = re.compile(
    r"^(?:urn:uuid:|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$)",
    re.IGNORECASE,
)
_BRACKET_RE = re.compile(r"\s*\[([^\]]+)\]\s*")
_LEADING_NUM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*[-–—._:]\s*(.+)$")
_PART_VOL_RE = re.compile(
    r"^(.*?)\s*(?:[-–—:,]\s*)?"
    r"(?:part|pt\.?)\s*#?\s*(\d+(?:\.\d+)?)\s*(?:[-–—:,]\s*)?"
    r"(?:(?:volume|vol\.?|book|bk\.?)\s*#?\s*|(?<=[\s_-])v|#)"
    r"(\d+(?:\.\d+)?)\b(.*)$",
    re.IGNORECASE,
)
_VOL_EXPLICIT_RE = re.compile(
    r"^(.*?)\s*(?:[-–—:,]\s*)?"
    r"(?:volume|vol\.?|book|bk\.?)\s*#?\s*"
    r"(\d+(?:\.\d+)?)\b(.*)$",
    re.IGNORECASE,
)
_VOL_SUFFIX_RE = re.compile(
    r"^(.*?)\s*(?:[-–—:,]\s*)?"
    r"(?:(?:volume|vol\.?|book|bk\.?|part|pt\.?)\s*#?\s*|(?<=[\s_-])v|#)"
    r"(\d+(?:\.\d+)?)\b(.*)$",
    re.IGNORECASE,
)
_COMPLETE_RE = re.compile(r"\s*[-–—]\s*(?:complete|omnibus|all\s+volumes?)\s*$", re.IGNORECASE)
_PDF_DATE_RE = re.compile(r"^(?:D:)?(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?")
_COVER_IMG_SRC_RE = re.compile(
    r"""(?:src|xlink:href|href)\s*=\s*["']([^"']+\.(?:jpe?g|png|webp|gif|avif))["']""",
    re.IGNORECASE,
)
_NAMED_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]+);")
_XML_BUILTIN_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_PDFIUM_LOCK = threading.Lock()

# Retailer / edition tags stripped from filenames and ignored as publisher hints
_NOISE_BRACKETS = {
    "kobo",
    "kindle",
    "premium",
    "retail",
    "digital",
    "epub",
    "pdf",
    "azw3",
    "mobi",
    "hq",
    "lq",
    "fixed",
    "v2",
    "v3",
    "calibre",
    "complete",
    "omnibus",
    "ln",
    "wn",
    "manga",
    "novel",
    "light novel",
    "eng",
    "english",
    "jpn",
    "japanese",
    "raw",
    "dlsite",
    "bookwalker",
    "amazon",
    "google",
    "apple",
    "barnes & noble",
    "nook",
}


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    text = _HTML_TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _normalize_xhtml_entities(data: bytes) -> bytes | None:
    """Replaces HTML named entities (e.g. &nbsp;, &mdash;) with numeric XML refs if valid XML."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _XML_BUILTIN_ENTITIES:
            return match.group(0)
        cp = html.entities.name2codepoint.get(name)
        return f"&#{cp};" if cp is not None else match.group(0)

    fixed = _NAMED_ENTITY_RE.sub(_sub, text)
    if fixed == text:
        return None
    fixed_bytes = fixed.encode("utf-8")
    try:
        ET.fromstring(fixed_bytes)
    except ET.ParseError:
        return None
    return fixed_bytes


def _parse_iso_date(raw: str) -> int:
    s = raw.strip()
    if not s:
        return 0
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp())
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        with contextlib.suppress(ValueError):
            dt = datetime.strptime(s[:10], fmt).replace(tzinfo=UTC)
            return int(dt.timestamp())
    return 0


def _parse_pdf_date(raw: str) -> int:
    m = _PDF_DATE_RE.match(raw.strip())
    if not m:
        return 0
    try:
        yr = int(m.group(1))
        mo = max(1, min(12, int(m.group(2) or 1)))
        dy = max(1, min(31, int(m.group(3) or 1)))
        hr = max(0, min(23, int(m.group(4) or 0)))
        mn = max(0, min(59, int(m.group(5) or 0)))
        sc = max(0, min(59, int(m.group(6) or 0)))
        return int(datetime(yr, mo, dy, hr, mn, sc, tzinfo=UTC).timestamp())
    except ValueError:
        return 0


def _is_valid_isbn13(code: str) -> bool:
    if len(code) != 13 or not code.isdigit() or not code.startswith(("978", "979")):
        return False
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(code[:12]))
    return (10 - (total % 10)) % 10 == int(code[12])


def _is_valid_isbn10(code: str) -> bool:
    if len(code) != 10 or not code[:9].isdigit():
        return False
    last = code[9].upper()
    if not (last.isdigit() or last == "X"):
        return False
    total = sum(int(ch) * (10 - i) for i, ch in enumerate(code[:9]))
    total += 10 if last == "X" else int(last)
    return total % 11 == 0


def _extract_isbn(raw: str) -> str:
    s = (raw or "").strip()
    if not s or _UUID_RE.match(s):
        return ""
    cleaned = _ISBN_CLEAN_RE.sub("", s).upper()
    for m in _ISBN_MATCH_RE.finditer(cleaned):
        cand = m.group(0)
        if (len(cand) == 13 and _is_valid_isbn13(cand)) or (
            len(cand) == 10 and _is_valid_isbn10(cand)
        ):
            return cand
    return ""


def _parse_float(val: str) -> float:
    try:
        return float(val.strip())
    except ValueError:
        return 0.0


def _format_num_str(val: str) -> str:
    s = val.strip()
    if not s:
        return ""
    with contextlib.suppress(ValueError):
        f = float(s)
        if f.is_integer():
            return str(int(f))
        return f"{f:g}"
    return s


def _resolve_zip_member(zf: zipfile.ZipFile, target: str) -> str | None:
    norm = posixpath.normpath(target.replace("\\", "/")).lstrip("/")
    names = zf.namelist()
    if norm in names:
        return norm
    unquoted = urllib.parse.unquote(norm)
    if unquoted in names:
        return unquoted
    low_map = {n.replace("\\", "/").lstrip("/").lower(): n for n in names}
    return low_map.get(norm.lower()) or low_map.get(unquoted.lower())


def _find_opf_path(zf: zipfile.ZipFile) -> str | None:
    container = _resolve_zip_member(zf, "META-INF/container.xml")
    if container:
        with contextlib.suppress(Exception):
            root = ET.fromstring(zf.read(container))
            for elem in root.iter():
                if _strip_ns(elem.tag) == "rootfile":
                    fp = elem.attrib.get("full-path", "").strip()
                    if fp:
                        hit = _resolve_zip_member(zf, fp)
                        if hit:
                            return hit
    for name in zf.namelist():
        if name.lower().endswith(".opf"):
            return name
    return None


def _parse_opf_document(opf_bytes: bytes, opf_dir: str) -> dict[str, Any]:
    root = ET.fromstring(opf_bytes)
    meta_el = next((c for c in root if _strip_ns(c.tag) == "metadata"), None)
    manifest_el = next((c for c in root if _strip_ns(c.tag) == "manifest"), None)
    guide_el = next((c for c in root if _strip_ns(c.tag) == "guide"), None)
    spine_el = next((c for c in root if _strip_ns(c.tag) == "spine"), None)

    out: dict[str, Any] = {
        "title": "",
        "alt_title": "",
        "series": "",
        "volume": "",
        "number": "",
        "sort_order": 0.0,
        "authors": [],
        "translators": [],
        "publisher": "",
        "summary": "",
        "language_iso": "",
        "posted": 0,
        "isbn": "",
        "subjects": [],
        "rtl": None,
        "page_count": 0,
        "cover_member": "",
        "cover_xhtml": "",
    }

    if spine_el is not None:
        ppd = spine_el.attrib.get("page-progression-direction", "").strip().lower()
        if ppd == "rtl":
            out["rtl"] = True
        elif ppd == "ltr":
            out["rtl"] = False
        out["page_count"] = sum(1 for c in spine_el if _strip_ns(c.tag) == "itemref")

    # Pass 1: collect EPUB 3 refines metadata indexed by target element id
    refines: dict[str, dict[str, str]] = {}
    cover_meta_id = ""
    calibre_series = ""
    calibre_index = ""
    collections: list[tuple[str, str]] = []  # (id, text)

    if meta_el is not None:
        for child in meta_el:
            if _strip_ns(child.tag) != "meta":
                continue
            ref = child.attrib.get("refines", "").strip()
            prop = child.attrib.get("property", "").strip().lower()
            name_attr = child.attrib.get("name", "").strip().lower()
            content_attr = child.attrib.get("content", "").strip()
            text = (child.text or "").strip()

            if ref.startswith("#") and prop:
                refines.setdefault(ref[1:], {})[prop] = text
            elif prop == "belongs-to-collection" and text:
                collections.append((child.attrib.get("id", "").strip(), text))

            if name_attr == "cover" and content_attr:
                cover_meta_id = content_attr
            elif name_attr == "calibre:series" and content_attr:
                calibre_series = content_attr
            elif name_attr == "calibre:series_index" and content_attr:
                calibre_index = content_attr

        # Pass 2: read Dublin Core elements
        titles: list[tuple[str, str]] = []
        for child in meta_el:
            tag = _strip_ns(child.tag)
            text = (child.text or "").strip()
            if not text:
                continue
            el_id = child.attrib.get("id", "").strip()
            el_ref = refines.get(el_id, {})

            if tag == "title":
                ttype = el_ref.get("title-type", "").lower()
                titles.append((ttype, text))
            elif tag == "creator":
                role = (
                    el_ref.get("role", "")
                    or next(
                        (v for k, v in child.attrib.items() if _strip_ns(k) == "role"),
                        "",
                    )
                ).lower()
                if role in ("trl", "translator"):
                    out["translators"].append(text)
                else:
                    out["authors"].append(text)
            elif tag == "publisher" and not out["publisher"]:
                out["publisher"] = text
            elif tag == "description" and not out["summary"]:
                out["summary"] = _clean_html_text(text)
            elif tag == "language" and not out["language_iso"]:
                out["language_iso"] = text.split("-", 1)[0].lower()
            elif tag == "date" and not out["posted"]:
                out["posted"] = _parse_iso_date(text)
            elif tag == "subject":
                for part in re.split(r"[,;/]", text):
                    p = part.strip()
                    if p:
                        out["subjects"].append(p)
            elif tag == "identifier" and not out["isbn"]:
                scheme = next(
                    (v for k, v in child.attrib.items() if _strip_ns(k) == "scheme"),
                    "",
                ).lower()
                if not _UUID_RE.match(text) and (
                    "isbn" in scheme
                    or "isbn" in text.lower()
                    or len(_ISBN_CLEAN_RE.sub("", text)) in (10, 13)
                ):
                    found_isbn = _extract_isbn(text)
                    if found_isbn:
                        out["isbn"] = found_isbn

        if titles:
            main_t = next((t for tt, t in titles if tt == "main"), titles[0][1])
            out["title"] = main_t
            sub_t = next((t for tt, t in titles if tt == "subtitle" and t != main_t), "")
            if sub_t:
                out["alt_title"] = sub_t

    # Series resolution: EPUB 3 belongs-to-collection -> Calibre meta
    if collections:
        chosen_id, chosen_series = collections[0]
        for cid, ctext in collections:
            ctype = refines.get(cid, {}).get("collection-type", "").lower()
            if ctype == "series":
                chosen_id, chosen_series = cid, ctext
                break
        out["series"] = chosen_series
        pos = refines.get(chosen_id, {}).get("group-position", "")
        if pos:
            out["volume"] = _format_num_str(pos)
            out["number"] = out["volume"]
            out["sort_order"] = _parse_float(pos)
    elif calibre_series:
        out["series"] = calibre_series
        if calibre_index:
            out["volume"] = _format_num_str(calibre_index)
            out["number"] = out["volume"]
            out["sort_order"] = _parse_float(calibre_index)

    # Manifest cover resolution
    if manifest_el is not None:
        items_by_id: dict[str, tuple[str, str, str]] = {}
        fallback_img = ""
        first_img = ""
        for item in manifest_el:
            if _strip_ns(item.tag) != "item":
                continue
            iid = item.attrib.get("id", "").strip()
            href = item.attrib.get("href", "").strip()
            mtype = item.attrib.get("media-type", "").strip().lower()
            props = item.attrib.get("properties", "").strip().lower().split()
            if not href:
                continue
            full_href = posixpath.normpath(posixpath.join(opf_dir, href))
            items_by_id[iid] = (full_href, mtype, " ".join(props))
            if "cover-image" in props and mtype.startswith("image/"):
                out["cover_member"] = full_href
            elif mtype.startswith("image/"):
                if not first_img:
                    first_img = full_href
                if not fallback_img and ("cover" in iid.lower() or "cover" in href.lower()):
                    fallback_img = full_href

        if not out["cover_member"] and cover_meta_id and cover_meta_id in items_by_id:
            chref, cmtype, _ = items_by_id[cover_meta_id]
            if cmtype.startswith("image/"):
                out["cover_member"] = chref
            elif "html" in cmtype or "xml" in cmtype:
                out["cover_xhtml"] = chref

        if not out["cover_member"] and guide_el is not None:
            for ref_el in guide_el:
                if (
                    _strip_ns(ref_el.tag) == "reference"
                    and ref_el.attrib.get("type", "").lower() == "cover"
                ):
                    ghref = ref_el.attrib.get("href", "").split("#", 1)[0].strip()
                    if ghref:
                        out["cover_xhtml"] = posixpath.normpath(posixpath.join(opf_dir, ghref))
                        break

        if not out["cover_member"]:
            out["cover_member"] = fallback_img or first_img

    return out


def read_epub_metadata(abs_path: str) -> dict[str, Any]:
    """Reads OPF metadata and cover member path from an .epub file."""
    with contextlib.suppress(Exception), zipfile.ZipFile(abs_path, "r") as zf:
        opf_path = _find_opf_path(zf)
        if not opf_path:
            return {}
        opf_dir = posixpath.dirname(opf_path)
        return _parse_opf_document(zf.read(opf_path), opf_dir)
    return {}


def extract_epub_cover_bytes(abs_path: str) -> bytes:
    """Extracts the raw cover image bytes from an .epub archive."""
    with contextlib.suppress(Exception), zipfile.ZipFile(abs_path, "r") as zf:
        opf_path = _find_opf_path(zf)
        if not opf_path:
            return b""
        opf_dir = posixpath.dirname(opf_path)
        meta = _parse_opf_document(zf.read(opf_path), opf_dir)

        # If guide/meta pointed to a cover XHTML wrapper, inspect its first <img>/<image>
        if meta.get("cover_xhtml"):
            xhtml_member = _resolve_zip_member(zf, meta["cover_xhtml"])
            if xhtml_member:
                raw_html = zf.read(xhtml_member).decode("utf-8", errors="replace")
                m = _COVER_IMG_SRC_RE.search(raw_html)
                if m:
                    img_rel = posixpath.normpath(
                        posixpath.join(posixpath.dirname(xhtml_member), m.group(1))
                    )
                    resolved = _resolve_zip_member(zf, img_rel)
                    if resolved:
                        return zf.read(resolved)

        if meta.get("cover_member"):
            resolved = _resolve_zip_member(zf, meta["cover_member"])
            if resolved:
                return zf.read(resolved)
    return b""


_EPUB_EXTRA_MIMES: dict[str, str] = {
    ".xhtml": "application/xhtml+xml; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".xml": "application/xml; charset=utf-8",
    ".ncx": "application/x-dtbncx+xml",
    ".opf": "application/oebps-package+xml",
}


def _resolve_epub_href(base_dir: str, raw_href: str) -> tuple[str, str]:
    href_part, _, frag = raw_href.partition("#")
    decoded = urllib.parse.unquote(href_part.strip())
    if not decoded:
        return "", frag
    joined = posixpath.normpath(posixpath.join(base_dir, decoded)).lstrip("/")
    if joined == "." or joined.startswith(".."):
        return "", frag
    return joined, frag


def _parse_epub_nav_toc(
    nav_bytes: bytes, nav_dir: str, spine_lookup: dict[str, int]
) -> list[dict[str, Any]]:
    toc: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        root = ET.fromstring(nav_bytes)
        toc_nav = None
        for elem in root.iter():
            if _strip_ns(elem.tag) != "nav":
                continue
            nav_type = " ".join(
                v.lower() for k, v in elem.attrib.items() if _strip_ns(k) in ("type", "role")
            )
            if "toc" in nav_type:
                toc_nav = elem
                break
        if toc_nav is None:
            toc_nav = next((e for e in root.iter() if _strip_ns(e.tag) == "nav"), None)
        if toc_nav is None:
            return []

        def _walk_ol(container: ET.Element, depth: int) -> None:
            for child in container:
                tag = _strip_ns(child.tag)
                if tag == "ol":
                    _walk_ol(child, depth)
                elif tag == "li":
                    link = next((c for c in child if _strip_ns(c.tag) == "a"), None)
                    if link is not None:
                        label = _WS_RE.sub(" ", "".join(link.itertext())).strip()
                        raw_href = link.attrib.get("href", "").strip()
                        path, frag = _resolve_epub_href(nav_dir, raw_href)
                        s_idx = spine_lookup.get(path.lower())
                        if label and s_idx is not None:
                            toc.append(
                                {
                                    "title": label,
                                    "href": path,
                                    "fragment": frag,
                                    "spine_index": s_idx,
                                    "depth": depth,
                                }
                            )
                    for sub in child:
                        if _strip_ns(sub.tag) == "ol":
                            _walk_ol(sub, depth + 1)

        _walk_ol(toc_nav, 0)
    return toc


def _parse_epub_ncx_toc(
    ncx_bytes: bytes, ncx_dir: str, spine_lookup: dict[str, int]
) -> list[dict[str, Any]]:
    toc: list[dict[str, Any]] = []
    with contextlib.suppress(Exception):
        root = ET.fromstring(ncx_bytes)
        nav_map = next((e for e in root.iter() if _strip_ns(e.tag) == "navmap"), None)
        if nav_map is None:
            return []

        def _walk_points(parent: ET.Element, depth: int) -> None:
            for child in parent:
                if _strip_ns(child.tag) != "navpoint":
                    continue
                label = ""
                raw_href = ""
                for sub in child:
                    stag = _strip_ns(sub.tag)
                    if stag == "navlabel":
                        text_el = next((t for t in sub if _strip_ns(t.tag) == "text"), None)
                        if text_el is not None:
                            label = _WS_RE.sub(" ", "".join(text_el.itertext())).strip()
                    elif stag == "content":
                        raw_href = sub.attrib.get("src", "").strip()
                path, frag = _resolve_epub_href(ncx_dir, raw_href)
                s_idx = spine_lookup.get(path.lower())
                if label and s_idx is not None:
                    toc.append(
                        {
                            "title": label,
                            "href": path,
                            "fragment": frag,
                            "spine_index": s_idx,
                            "depth": depth,
                        }
                    )
                _walk_points(child, depth + 1)

        _walk_points(nav_map, 0)
    return toc


def read_epub_book_manifest(abs_path: str) -> dict[str, Any]:
    """Reads an EPUB's spine order, reading direction, and Table of Contents."""
    with contextlib.suppress(Exception), zipfile.ZipFile(abs_path, "r") as zf:
        opf_path = _find_opf_path(zf)
        if not opf_path:
            return {}
        opf_dir = posixpath.dirname(opf_path)
        opf_bytes = zf.read(opf_path)
        meta = _parse_opf_document(opf_bytes, opf_dir)
        root = ET.fromstring(opf_bytes)

        manifest_el = next((c for c in root if _strip_ns(c.tag) == "manifest"), None)
        spine_el = next((c for c in root if _strip_ns(c.tag) == "spine"), None)
        if manifest_el is None or spine_el is None:
            return {}

        manifest_by_id: dict[str, tuple[str, str, str]] = {}
        nav_href = ""
        ncx_href = ""
        for item in manifest_el:
            if _strip_ns(item.tag) != "item":
                continue
            iid = item.attrib.get("id", "").strip()
            raw_href = item.attrib.get("href", "").strip()
            mtype = item.attrib.get("media-type", "").strip().lower()
            props = item.attrib.get("properties", "").strip().lower()
            if not iid or not raw_href:
                continue
            full_href, _ = _resolve_epub_href(opf_dir, raw_href)
            if not full_href:
                continue
            manifest_by_id[iid] = (full_href, mtype, props)
            if not nav_href and "nav" in props.split():
                nav_href = full_href
            if not ncx_href and mtype == "application/x-dtbncx+xml":
                ncx_href = full_href

        toc_id = spine_el.attrib.get("toc", "").strip()
        if toc_id and toc_id in manifest_by_id:
            ncx_href = manifest_by_id[toc_id][0]

        spine: list[dict[str, Any]] = []
        spine_lookup: dict[str, int] = {}
        for itemref in spine_el:
            if _strip_ns(itemref.tag) != "itemref":
                continue
            idref = itemref.attrib.get("idref", "").strip()
            entry = manifest_by_id.get(idref)
            if not entry:
                continue
            resolved = _resolve_zip_member(zf, entry[0])
            if not resolved:
                continue
            idx = len(spine)
            norm = resolved.replace("\\", "/").lstrip("/")
            spine.append({"index": idx, "href": norm, "title": f"Section {idx + 1}"})
            spine_lookup[norm.lower()] = idx
            spine_lookup[entry[0].lower()] = idx

        toc: list[dict[str, Any]] = []
        if nav_href:
            nav_member = _resolve_zip_member(zf, nav_href)
            if nav_member:
                toc = _parse_epub_nav_toc(
                    zf.read(nav_member), posixpath.dirname(nav_member), spine_lookup
                )
        if not toc and ncx_href:
            ncx_member = _resolve_zip_member(zf, ncx_href)
            if ncx_member:
                toc = _parse_epub_ncx_toc(
                    zf.read(ncx_member), posixpath.dirname(ncx_member), spine_lookup
                )

        # Label spine items using the first matching TOC title for nicer UI display
        labeled: set[int] = set()
        for entry in toc:
            s_idx = int(entry["spine_index"])
            if 0 <= s_idx < len(spine) and s_idx not in labeled:
                spine[s_idx]["title"] = entry["title"]
                labeled.add(s_idx)

        return {
            "title": meta.get("title") or os.path.splitext(os.path.basename(abs_path))[0],
            "rtl": meta.get("rtl"),
            "spine": spine,
            "toc": toc,
        }
    return {}


def read_epub_member(abs_path: str, member_path: str) -> tuple[bytes, str] | None:
    """Safely reads a single internal resource from an EPUB archive and returns (bytes, mime)."""
    clean = posixpath.normpath(member_path.replace("\\", "/")).lstrip("/")
    if not clean or clean == "." or clean.startswith(".."):
        return None
    with contextlib.suppress(Exception), zipfile.ZipFile(abs_path, "r") as zf:
        resolved = _resolve_zip_member(zf, clean)
        if not resolved:
            return None
        data = zf.read(resolved)
        ext = os.path.splitext(resolved)[1].lower()
        mime = _EPUB_EXTRA_MIMES.get(ext)
        if mime is None:
            guessed, _ = mimetypes.guess_type(resolved)
            mime = guessed or "application/octet-stream"
        # Preserve application/xhtml+xml for EPUB 2 files with HTML named entities; only fall back on broken XML
        if ext == ".xhtml":
            try:
                ET.fromstring(data)
            except ET.ParseError:
                normalized = _normalize_xhtml_entities(data)
                if normalized is not None:
                    data = normalized
                else:
                    mime = "text/html; charset=utf-8"
        return data, mime
    return None


def read_pdf_metadata(abs_path: str) -> dict[str, Any]:
    """Reads PDF metadata and page count using pypdfium2 if available."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return {}

    with _PDFIUM_LOCK:
        pdf = None
        try:
            pdf = pdfium.PdfDocument(abs_path)
            raw_meta = pdf.get_metadata_dict(skip_empty=True)
            out: dict[str, Any] = {
                "title": str(raw_meta.get("Title") or "").strip(),
                "authors": [
                    a.strip()
                    for a in re.split(r"[;,]", str(raw_meta.get("Author") or ""))
                    if a.strip()
                ],
                "summary": str(raw_meta.get("Subject") or "").strip(),
                "subjects": [
                    k.strip()
                    for k in re.split(r"[;,]", str(raw_meta.get("Keywords") or ""))
                    if k.strip()
                ],
                "posted": _parse_pdf_date(str(raw_meta.get("CreationDate") or "")),
                "page_count": len(pdf),
            }
            return out
        except Exception:
            return {}
        finally:
            if pdf is not None:
                with contextlib.suppress(Exception):
                    pdf.close()


def render_pdf_page_bytes(
    abs_path: str,
    page_index: int = 0,
    max_size: tuple[int, int] | None = (360, 480),
    fmt: str = "JPEG",
) -> bytes:
    """Renders a single PDF page to encoded image bytes via pypdfium2 + Pillow."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return b""

    with _PDFIUM_LOCK:
        pdf = None
        page = None
        bitmap = None
        try:
            pdf = pdfium.PdfDocument(abs_path)
            if not (0 <= page_index < len(pdf)):
                return b""
            page = pdf[page_index]
            pw, ph = page.get_size()
            scale = 1.5
            if max_size is not None and pw > 0 and ph > 0:
                scale = max(0.25, min(3.0, max_size[0] / pw, max_size[1] / ph))
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil()
        except Exception:
            return b""
        finally:
            for obj in (bitmap, page, pdf):
                if obj is not None:
                    with contextlib.suppress(Exception):
                        obj.close()

    try:
        if fmt.upper() == "JPEG" and pil_img.mode != "RGB":
            pil_img = pil_img.convert("RGB")
        buf = io.BytesIO()
        if fmt.upper() == "JPEG":
            pil_img.save(buf, format="JPEG", quality=85)
        else:
            pil_img.save(buf, format=fmt.upper())
        return buf.getvalue()
    except Exception:
        return b""


def _clean_folder_name(name: str) -> str:
    m = _LEADING_NUM_RE.match(name.strip())
    return m.group(2).strip() if m else name.strip()


def infer_book_hierarchy(abs_path: str, rel_path: str, series_mode: str = "auto") -> dict[str, Any]:
    """
    Infers fallback title, series, series_groups, volume/number, sort_order, and publisher
    from filenames and directory structure without locking into a single rigid layout.
    """
    stem = os.path.splitext(os.path.basename(abs_path))[0].strip()

    # Extract bracketed tokens like [Yen Press][Kobo]
    brackets = [b.strip() for b in _BRACKET_RE.findall(stem) if b.strip()]
    clean_stem = _BRACKET_RE.sub(" ", stem).strip()
    clean_stem = _WS_RE.sub(" ", clean_stem)

    publisher = ""
    for b in brackets:
        if b.lower() not in _NOISE_BRACKETS and not b.isdigit():
            publisher = b
            break

    is_complete = bool(_COMPLETE_RE.search(clean_stem))
    clean_stem = _COMPLETE_RE.sub("", clean_stem).strip()

    title = clean_stem
    file_series = ""
    volume = ""
    number = ""
    sort_order = 0.0

    m_pv = _PART_VOL_RE.match(clean_stem)
    m_lead = _LEADING_NUM_RE.match(clean_stem)
    m_vol = (
        None if m_pv else (_VOL_EXPLICIT_RE.match(clean_stem) or _VOL_SUFFIX_RE.match(clean_stem))
    )

    if m_pv:
        prefix = m_pv.group(1).strip(" -–—:_")
        part_num = _format_num_str(m_pv.group(2))
        vol_num = _format_num_str(m_pv.group(3))
        suffix = m_pv.group(4).strip(" -–—:_")
        file_series = prefix
        volume = f"{part_num}.{vol_num}"
        number = vol_num
        sort_order = _parse_float(part_num) * 100.0 + _parse_float(vol_num)
        if suffix:
            title = (
                f"{prefix} Part {part_num} Vol. {vol_num}: {suffix}"
                if prefix
                else f"Part {part_num} Vol. {vol_num}: {suffix}"
            )
        elif prefix:
            title = f"{prefix} Part {part_num} Vol. {vol_num}"
        else:
            title = f"Part {part_num} Vol. {vol_num}"
    elif m_vol:
        prefix = m_vol.group(1).strip(" -–—:_")
        vol_num = _format_num_str(m_vol.group(2))
        suffix = m_vol.group(3).strip(" -–—:_")
        file_series = prefix
        volume = vol_num
        number = vol_num
        sort_order = _parse_float(vol_num)
        if suffix:
            title = f"{prefix} Vol. {vol_num}: {suffix}" if prefix else suffix
        elif prefix:
            title = f"{prefix} Vol. {vol_num}"
    elif m_lead:
        num = _format_num_str(m_lead.group(1))
        rest = m_lead.group(2).strip()
        number = num
        sort_order = _parse_float(num)
        title = rest

    # Extract relative folder segments inside the library root (drop leading library prefix)
    norm_rel = rel_path.replace("\\", "/").strip("/")
    segments = [s for s in norm_rel.split("/") if s]
    dir_parts = segments[1:-1] if len(segments) >= 3 else []

    series = ""
    series_groups: list[str] = []

    if series_mode in ("flat", "metadata_only"):
        series = ""
    elif series_mode == "top_folder" and dir_parts:
        series = _clean_folder_name(dir_parts[0])
    elif series_mode == "folder" and dir_parts:
        series = _clean_folder_name(dir_parts[-1])
        series_groups = [_clean_folder_name(p) for p in dir_parts[:-1]]
    else:
        # "auto": immediate parent folder is the series; higher parent folders become series groups
        if dir_parts:
            series = _clean_folder_name(dir_parts[-1])
            series_groups = [_clean_folder_name(p) for p in dir_parts[:-1]]
        elif file_series:
            series = file_series
        elif is_complete:
            series = title

    return {
        "title": title or stem,
        "series": series,
        "series_groups": [g for g in series_groups if g and g != series],
        "volume": volume,
        "number": number,
        "sort_order": sort_order,
        "publisher": publisher,
    }
