"""Pure-stdlib OPDS 1.2 (Atom XML + OpenSearch) feed generator."""

import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

ATOM_NS = "http://www.w3.org/2005/Atom"
DC_NS = "http://purl.org/dc/terms/"
OPDS_NS = "http://opds-spec.org/2010/catalog"
OS_NS = "http://a9.com/-/spec/opensearch/1.1/"

NAV_MIME = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ_MIME = "application/atom+xml;profile=opds-catalog;kind=acquisition"
OPENSEARCH_MIME = "application/opensearchdescription+xml"

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

ET.register_namespace("", ATOM_NS)
ET.register_namespace("dc", DC_NS)
ET.register_namespace("opds", OPDS_NS)
ET.register_namespace("opensearch", OS_NS)


def _xml_text(val: Any) -> str:
    return _XML_ILLEGAL_RE.sub("", str(val or ""))


def _atom(tag: str) -> str:
    return f"{{{ATOM_NS}}}{tag}"


def _dc(tag: str) -> str:
    return f"{{{DC_NS}}}{tag}"


def _os(tag: str) -> str:
    return f"{{{OS_NS}}}{tag}"


def _iso_utc(ts: int | float | None = None) -> str:
    if ts and ts > 0:
        try:
            return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def guess_acquisition_mime(name: str, is_dir: bool, media_type: str = "") -> str:
    if is_dir:
        return "application/vnd.comicbook+zip"
    ext = os.path.splitext(name)[1].lower()
    if ext == ".epub" or media_type == "epub":
        return "application/epub+zip"
    if ext == ".pdf" or media_type == "pdf":
        return "application/pdf"
    if ext == ".cbz":
        return "application/vnd.comicbook+zip"
    if ext == ".zip":
        return "application/zip"
    if ext in (".cbr", ".rar"):
        return "application/vnd.comicbook-rar"
    if ext in (".cb7", ".7z"):
        return "application/x-7z-compressed"
    return "application/octet-stream"


def _new_feed(
    *,
    feed_id: str,
    title: str,
    self_href: str,
    self_type: str,
    opds_prefix: str,
    updated_ts: int | None = None,
) -> ET.Element:
    feed = ET.Element(_atom("feed"))
    ET.SubElement(feed, _atom("id")).text = _xml_text(feed_id)
    ET.SubElement(feed, _atom("title")).text = _xml_text(title)
    ET.SubElement(feed, _atom("updated")).text = _iso_utc(updated_ts)
    author = ET.SubElement(feed, _atom("author"))
    ET.SubElement(author, _atom("name")).text = "PandaShelf"

    ET.SubElement(feed, _atom("link"), {"rel": "self", "href": self_href, "type": self_type})
    ET.SubElement(feed, _atom("link"), {"rel": "start", "href": f"{opds_prefix}", "type": NAV_MIME})
    ET.SubElement(
        feed,
        _atom("link"),
        {
            "rel": "search",
            "href": f"{opds_prefix}/search.xml",
            "type": OPENSEARCH_MIME,
            "title": "Search PandaShelf",
        },
    )
    return feed


def _append_pagination(
    feed: ET.Element,
    *,
    base_href: str,
    total: int,
    limit: int,
    offset: int,
    link_type: str,
    extra_query: dict[str, str] | None = None,
) -> None:
    ET.SubElement(feed, _os("totalResults")).text = str(total)
    ET.SubElement(feed, _os("startIndex")).text = str(offset + 1)
    ET.SubElement(feed, _os("itemsPerPage")).text = str(limit)

    def _page_url(new_offset: int) -> str:
        params = dict(extra_query or {})
        params["limit"] = str(limit)
        params["offset"] = str(new_offset)
        return f"{base_href}?{urllib.parse.urlencode(params)}"

    if offset > 0:
        prev_off = max(0, offset - limit)
        ET.SubElement(
            feed,
            _atom("link"),
            {"rel": "previous", "href": _page_url(prev_off), "type": link_type},
        )
    if offset + limit < total:
        ET.SubElement(
            feed,
            _atom("link"),
            {"rel": "next", "href": _page_url(offset + limit), "type": link_type},
        )


def _serialize_xml(root: ET.Element) -> bytes:
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")


def build_opensearch_xml(opds_prefix: str) -> bytes:
    root = ET.Element("OpenSearchDescription", {"xmlns": OS_NS})
    ET.SubElement(root, "ShortName").text = "PandaShelf"
    ET.SubElement(root, "Description").text = "Search PandaShelf books and comics"
    ET.SubElement(root, "InputEncoding").text = "UTF-8"
    ET.SubElement(root, "OutputEncoding").text = "UTF-8"
    ET.SubElement(
        root,
        "Url",
        {
            "type": ACQ_MIME,
            "template": f"{opds_prefix}/search?q={{searchTerms}}",
        },
    )
    return _serialize_xml(root)


def _add_nav_entry(
    feed: ET.Element,
    *,
    entry_id: str,
    title: str,
    href: str,
    link_type: str,
    summary: str = "",
    updated_ts: int | None = None,
    cover_href: str = "",
) -> None:
    entry = ET.SubElement(feed, _atom("entry"))
    ET.SubElement(entry, _atom("id")).text = _xml_text(entry_id)
    ET.SubElement(entry, _atom("title")).text = _xml_text(title)
    ET.SubElement(entry, _atom("updated")).text = _iso_utc(updated_ts)
    clean_sum = _xml_text(summary)
    if clean_sum:
        ET.SubElement(entry, _atom("content"), {"type": "text"}).text = clean_sum
    ET.SubElement(
        entry,
        _atom("link"),
        {"rel": "subsection", "href": href, "type": link_type},
    )
    if cover_href:
        ET.SubElement(
            entry,
            _atom("link"),
            {"rel": "http://opds-spec.org/image", "href": cover_href, "type": "image/jpeg"},
        )
        ET.SubElement(
            entry,
            _atom("link"),
            {
                "rel": "http://opds-spec.org/image/thumbnail",
                "href": cover_href,
                "type": "image/jpeg",
            },
        )


def build_root_feed(opds_prefix: str, libraries: list[dict[str, Any]]) -> bytes:
    feed = _new_feed(
        feed_id="urn:pandashelf:opds:root",
        title="PandaShelf",
        self_href=opds_prefix,
        self_type=NAV_MIME,
        opds_prefix=opds_prefix,
    )

    _add_nav_entry(
        feed,
        entry_id="urn:pandashelf:opds:recent",
        title="Recently Added",
        href=f"{opds_prefix}/recent",
        link_type=ACQ_MIME,
        summary="Newest books and comics across all libraries",
    )
    _add_nav_entry(
        feed,
        entry_id="urn:pandashelf:opds:continue",
        title="Continue Reading",
        href=f"{opds_prefix}/continue",
        link_type=ACQ_MIME,
        summary="Items currently in progress",
    )
    _add_nav_entry(
        feed,
        entry_id="urn:pandashelf:opds:favorites",
        title="Favorites",
        href=f"{opds_prefix}/favorites",
        link_type=ACQ_MIME,
        summary="Starred books and galleries",
    )

    for lib in libraries:
        lib_id = lib["id"]
        has_series = lib.get("series_count", 0) > 0
        summary = f"{lib['item_count']:,} items"
        if has_series:
            summary += f" in {lib['series_count']:,} series"
        href = f"{opds_prefix}/libraries/{lib_id}"
        link_type = NAV_MIME if has_series else ACQ_MIME
        _add_nav_entry(
            feed,
            entry_id=f"urn:pandashelf:opds:library:{lib_id}",
            title=lib["name"],
            href=href,
            link_type=link_type,
            summary=summary,
            updated_ts=lib.get("last_scanned") or None,
        )

    return _serialize_xml(feed)


def build_library_nav_feed(opds_prefix: str, lib: dict[str, Any]) -> bytes:
    lib_id = lib["id"]
    feed = _new_feed(
        feed_id=f"urn:pandashelf:opds:library:{lib_id}",
        title=lib["name"],
        self_href=f"{opds_prefix}/libraries/{lib_id}",
        self_type=NAV_MIME,
        opds_prefix=opds_prefix,
        updated_ts=lib.get("last_scanned") or None,
    )
    _add_nav_entry(
        feed,
        entry_id=f"urn:pandashelf:opds:library:{lib_id}:series",
        title="Browse by Series",
        href=f"{opds_prefix}/libraries/{lib_id}/series",
        link_type=NAV_MIME,
        summary=f"{lib.get('series_count', 0):,} series",
    )
    _add_nav_entry(
        feed,
        entry_id=f"urn:pandashelf:opds:library:{lib_id}:items",
        title="All Items (Recent)",
        href=f"{opds_prefix}/libraries/{lib_id}/items",
        link_type=ACQ_MIME,
        summary=f"{lib.get('item_count', 0):,} items",
    )
    return _serialize_xml(feed)


def build_series_nav_feed(
    *,
    opds_prefix: str,
    asset_prefix: str,
    title: str,
    feed_id: str,
    base_href: str,
    series_rows: list[dict[str, Any]],
    total: int,
    limit: int,
    offset: int,
) -> bytes:
    self_href = f"{base_href}?limit={limit}&offset={offset}" if offset else base_href
    feed = _new_feed(
        feed_id=feed_id,
        title=title,
        self_href=self_href,
        self_type=NAV_MIME,
        opds_prefix=opds_prefix,
    )
    _append_pagination(
        feed,
        base_href=base_href,
        total=total,
        limit=limit,
        offset=offset,
        link_type=NAV_MIME,
    )

    for ser in series_rows:
        sid = ser["id"]
        parts = [f"{ser.get('item_count', 0):,} volume(s)"]
        if ser.get("publisher"):
            parts.append(ser["publisher"])
        if ser.get("summary"):
            parts.append(ser["summary"][:280])
        cover_id = ser.get("cover_item_id")
        cover_href = f"{asset_prefix}/{cover_id}/cover" if cover_id else ""
        _add_nav_entry(
            feed,
            entry_id=f"urn:pandashelf:opds:series:{sid}",
            title=ser["title"],
            href=f"{opds_prefix}/series/{sid}",
            link_type=ACQ_MIME,
            summary=" • ".join(parts),
            updated_ts=ser.get("updated_at") or None,
            cover_href=cover_href,
        )

    return _serialize_xml(feed)


def build_acquisition_feed(
    *,
    opds_prefix: str,
    asset_prefix: str,
    title: str,
    feed_id: str,
    base_href: str,
    items: list[dict[str, Any]],
    total: int,
    limit: int,
    offset: int,
    extra_query: dict[str, str] | None = None,
) -> bytes:
    params = dict(extra_query or {})
    if offset:
        params["limit"] = str(limit)
        params["offset"] = str(offset)
    self_href = f"{base_href}?{urllib.parse.urlencode(params)}" if params else base_href

    feed = _new_feed(
        feed_id=feed_id,
        title=title,
        self_href=self_href,
        self_type=ACQ_MIME,
        opds_prefix=opds_prefix,
    )
    _append_pagination(
        feed,
        base_href=base_href,
        total=total,
        limit=limit,
        offset=offset,
        link_type=ACQ_MIME,
        extra_query=extra_query,
    )

    for it in items:
        iid = it["id"]
        entry = ET.SubElement(feed, _atom("entry"))
        ET.SubElement(entry, _atom("id")).text = f"urn:pandashelf:item:{iid}"
        ET.SubElement(entry, _atom("title")).text = _xml_text(it["title"] or it["name"])
        ET.SubElement(entry, _atom("updated")).text = _iso_utc(it.get("posted") or None)

        if it.get("artists_text"):
            for raw_creator in it["artists_text"].split(","):
                creator = _xml_text(raw_creator.strip().removesuffix("...").strip())
                if creator:
                    a_el = ET.SubElement(entry, _atom("author"))
                    ET.SubElement(a_el, _atom("name")).text = creator

        if it.get("publisher"):
            ET.SubElement(entry, _dc("publisher")).text = _xml_text(it["publisher"])
        if it.get("language_iso"):
            ET.SubElement(entry, _dc("language")).text = _xml_text(it["language_iso"])
        if it.get("isbn"):
            ET.SubElement(entry, _dc("identifier")).text = f"urn:isbn:{_xml_text(it['isbn'])}"

        meta_bits: list[str] = []
        if it.get("series"):
            s_lbl = it["series"]
            if it.get("volume"):
                s_lbl += f" Vol. {it['volume']}"
            elif it.get("number"):
                s_lbl += f" #{it['number']}"
            meta_bits.append(s_lbl)
        if it.get("category"):
            meta_bits.append(it["category"])
        if it.get("page_count"):
            meta_bits.append(f"{it['page_count']} pages")
        if it.get("size_bytes"):
            meta_bits.append(f"{it['size_bytes'] / (1024 * 1024):.1f} MB")
        if meta_bits:
            ET.SubElement(entry, _atom("summary"), {"type": "text"}).text = _xml_text(
                " • ".join(meta_bits)
            )

        cover_href = f"{asset_prefix}/{iid}/cover"
        ET.SubElement(
            entry,
            _atom("link"),
            {"rel": "http://opds-spec.org/image", "href": cover_href, "type": "image/jpeg"},
        )
        ET.SubElement(
            entry,
            _atom("link"),
            {
                "rel": "http://opds-spec.org/image/thumbnail",
                "href": cover_href,
                "type": "image/jpeg",
            },
        )

        mime = guess_acquisition_mime(it["name"], it["is_dir"], it.get("media_type", ""))
        ET.SubElement(
            entry,
            _atom("link"),
            {
                "rel": "http://opds-spec.org/acquisition",
                "href": f"{asset_prefix}/{iid}/download",
                "type": mime,
            },
        )

    return _serialize_xml(feed)
