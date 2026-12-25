"""Kavita / Anansi v2.1 ComicInfo.xml embedded metadata provider."""

import calendar
import contextlib
import math
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from typing import Any

from core.archives import _list_cli_archive_with_fallback, _read_cli_archive_entry
from core.config import ARCHIVE_EXTS, BOOK_EXTS, ZIP_EXTS
from core.ebooks import _extract_isbn
from core.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list

EH_URL_RE = re.compile(
    r"https?://(?:e-hentai|exhentai)\.org/g/(\d+)/([0-9a-fA-F]+)/?",
    re.IGNORECASE,
)

CREATOR_ROLE_MAP = {
    "Writer": "artist",
    "Penciller": "artist",
    "Inker": "artist",
    "Colorist": "artist",
    "Letterer": "artist",
    "CoverArtist": "artist",
    "Publisher": "group",
    "Imprint": "group",
    "Translator": "translator",
    "Editor": "editor",
}


def _split_csv(text: str | None) -> list[str]:
    if not text:
        return []
    return [part.strip() for part in text.split(",") if part.strip()]


def _read_comicinfo_bytes(item: DiskItem) -> bytes:
    if item.is_dir:
        with contextlib.suppress(OSError), os.scandir(item.abs_path) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower() == "comicinfo.xml":
                    with open(entry.path, "rb") as f:
                        return f.read()
        return b""

    ext = os.path.splitext(item.abs_path)[1].lower()
    if ext in BOOK_EXTS:
        return b""

    if ext in ZIP_EXTS or zipfile.is_zipfile(item.abs_path):
        with contextlib.suppress(Exception), zipfile.ZipFile(item.abs_path, "r") as zf:
            cands = [
                nm
                for nm in zf.namelist()
                if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml"
            ]
            if cands:
                # Prefer root-level ComicInfo.xml
                cands.sort(key=lambda s: s.replace("\\", "/").count("/"))
                return zf.read(cands[0])
        return b""

    if ext in ARCHIVE_EXTS:
        tool, names, _ = _list_cli_archive_with_fallback(item.abs_path, ext)
        if tool and names:
            cands = [
                nm
                for nm in names
                if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml"
            ]
            if cands:
                cands.sort(key=lambda s: s.replace("\\", "/").count("/"))
                return _read_cli_archive_entry(item.abs_path, cands[0], tool)
    return b""


def parse_comicinfo_xml(raw_xml: bytes) -> MetadataRecord | None:
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return None

    # Strip any XML namespace prefixes for clean tag lookups
    fields: dict[str, str] = {}
    for child in root:
        tag = child.tag.rsplit("}", 1)[-1]
        text = (child.text or "").strip()
        if text:
            fields[tag] = text

    if not fields:
        return None

    series = fields.get("Series", "")
    raw_title = fields.get("Title", "")
    volume = fields.get("Volume", "")
    number = fields.get("Number", "")

    if raw_title:
        title = raw_title
    elif series and volume:
        title = f"{series} Vol. {volume}"
    elif series and number:
        title = f"{series} #{number}"
    else:
        title = series

    keep_series = bool(series and (series != title or volume or number))
    alt_title = fields.get("LocalizedSeries", "")
    if alt_title == title:
        alt_title = ""

    tags: set[tuple[str, str]] = set()
    for xml_tag, ns in CREATOR_ROLE_MAP.items():
        if xml_tag in fields:
            tags.update(normalize_tag_list(_split_csv(fields[xml_tag]), default_ns=ns))

    for xml_tag, ns in (
        ("Characters", "character"),
        ("Genre", "genre"),
        ("StoryArc", "parody"),
        ("SeriesGroup", "series"),
        ("Teams", "group"),
    ):
        if xml_tag in fields:
            tags.update(normalize_tag_list(_split_csv(fields[xml_tag]), default_ns=ns))

    if "Tags" in fields:
        tags.update(normalize_tag_list(_split_csv(fields["Tags"]), default_ns="other"))

    lang_iso = fields.get("LanguageISO", "")
    if lang_iso:
        tags.add(("language", lang_iso.lower()))

    genres = _split_csv(fields.get("Genre"))
    manga_flag = fields.get("Manga", "").lower()
    rtl: bool | None = None
    if manga_flag == "yesandrighttoleft":
        rtl = True
    elif manga_flag == "no":
        rtl = False

    category = genres[0] if genres else ("Manga" if manga_flag.startswith("yes") else "")

    posted = 0
    if "Year" in fields:
        with contextlib.suppress(ValueError):
            yr = int(fields["Year"])
            mo = max(1, min(12, int(fields.get("Month", "1"))))
            max_day = calendar.monthrange(yr, mo)[1]
            dy = max(1, min(max_day, int(fields.get("Day", "1"))))
            posted = int(datetime(yr, mo, dy, tzinfo=UTC).timestamp())

    rating = 0.0
    if "CommunityRating" in fields:
        with contextlib.suppress(ValueError):
            val = float(fields["CommunityRating"])
            if math.isfinite(val):
                rating = max(0.0, min(5.0, val))

    page_count = 0
    if "PageCount" in fields:
        with contextlib.suppress(ValueError):
            page_count = max(0, int(fields["PageCount"]))

    publisher = fields.get("Publisher", "") or fields.get("Imprint", "")
    isbn = _extract_isbn(fields.get("GTIN", ""))

    urls = [u for u in fields.get("Web", "").split() if u.startswith(("http://", "https://"))]
    source = "comicinfo"
    source_id = ""
    extra: dict[str, Any] = {}
    for u in urls:
        m = EH_URL_RE.search(u)
        if m:
            source = "ehentai"
            source_id = m.group(1)
            extra["gid"] = int(m.group(1))
            extra["token"] = m.group(2).lower()
            break
    for k in ("SeriesSort", "GTIN", "Format", "ScanInformation"):
        if k in fields:
            extra[k] = fields[k]

    rec = MetadataRecord(
        source=source,
        source_id=source_id,
        title=title,
        alt_title=alt_title,
        series=series if keep_series else "",
        volume=volume,
        number=number,
        category=category,
        summary=fields.get("Summary", ""),
        language_iso=lang_iso,
        rtl=rtl,
        posted=posted,
        rating=rating,
        page_count=page_count,
        age_rating=fields.get("AgeRating", ""),
        publisher=publisher,
        isbn=isbn,
        urls=urls,
        tags=tags,
        extra=extra,
    )
    return rec if rec.has_data() else None


class Provider(MetadataProvider):
    name = "comicinfo"

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        raw = _read_comicinfo_bytes(item)
        if not raw:
            return None
        return parse_comicinfo_xml(raw)
