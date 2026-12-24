"""EPUB OPF + filename/folder hierarchy metadata provider."""

import os

from modules.config import EPUB_EXTS
from modules.ebooks import infer_book_hierarchy, read_epub_metadata
from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list

_PLACEHOLDER_TITLES = {"unknown", "untitled", "no title", "none", "document"}


def _clean_embedded_title(raw: object) -> str:
    val = str(raw or "").strip()
    return "" if val.lower() in _PLACEHOLDER_TITLES else val


class Provider(MetadataProvider):
    name = "epub"

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        if item.is_dir:
            return None
        ext = os.path.splitext(item.abs_path)[1].lower()
        if ext not in EPUB_EXTS:
            return None

        opf = read_epub_metadata(item.abs_path)
        hint = infer_book_hierarchy(item.abs_path, item.rel_path, series_mode=item.series_mode)

        title = _clean_embedded_title(opf.get("title")) or hint["title"]
        opf_series = str(opf.get("series") or "").strip()
        hint_series = str(hint.get("series") or "").strip()
        if item.series_mode in ("folder", "top_folder") and hint_series:
            series = hint_series
        elif opf_series and (not opf_series.isdigit() or not hint_series or hint_series.isdigit()):
            series = opf_series
        else:
            series = hint_series or opf_series
        volume = opf.get("volume") or hint["volume"]
        number = opf.get("number") or hint["number"]
        sort_order = float(opf.get("sort_order") or hint["sort_order"] or 0.0)
        publisher = opf.get("publisher") or hint["publisher"]

        tags: set[tuple[str, str]] = set()
        tags.update(normalize_tag_list(opf.get("authors"), default_ns="author"))
        tags.update(normalize_tag_list(opf.get("translators"), default_ns="translator"))
        tags.update(normalize_tag_list(opf.get("subjects"), default_ns="genre"))
        if publisher:
            tags.update(normalize_tag_list(publisher, default_ns="publisher"))
        for grp in hint.get("series_groups", []):
            tags.update(normalize_tag_list(grp, default_ns="series"))
        lang_iso = str(opf.get("language_iso") or "")
        if lang_iso:
            tags.add(("language", lang_iso.lower()))

        rec = MetadataRecord(
            source="epub",
            source_id=str(opf.get("isbn") or ""),
            title=title,
            alt_title=str(opf.get("alt_title") or ""),
            series=series,
            volume=volume,
            number=number,
            category="Book",
            summary=str(opf.get("summary") or ""),
            language_iso=lang_iso,
            rtl=opf.get("rtl"),
            posted=int(opf.get("posted") or 0),
            page_count=int(opf.get("page_count") or 0),
            publisher=publisher,
            isbn=str(opf.get("isbn") or ""),
            sort_order=sort_order,
            tags=tags,
        )
        return rec if rec.has_data() else None
