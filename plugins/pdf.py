"""PDF metadata + filename/folder hierarchy provider."""

import os

from modules.config import PDF_EXTS
from modules.ebooks import infer_book_hierarchy, read_pdf_metadata
from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list

_PLACEHOLDER_TITLES = {"unknown", "untitled", "no title", "none", "document"}


def _clean_embedded_title(raw: object) -> str:
    val = str(raw or "").strip()
    return "" if val.lower() in _PLACEHOLDER_TITLES else val


class Provider(MetadataProvider):
    name = "pdf"

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        if item.is_dir:
            return None
        ext = os.path.splitext(item.abs_path)[1].lower()
        if ext not in PDF_EXTS:
            return None

        meta = read_pdf_metadata(item.abs_path)
        hint = infer_book_hierarchy(item.abs_path, item.rel_path, series_mode=item.series_mode)

        title = _clean_embedded_title(meta.get("title")) or hint["title"]
        series = hint["series"]
        publisher = hint["publisher"]

        tags: set[tuple[str, str]] = set()
        tags.update(normalize_tag_list(meta.get("authors"), default_ns="author"))
        tags.update(normalize_tag_list(meta.get("subjects"), default_ns="genre"))
        if publisher:
            tags.update(normalize_tag_list(publisher, default_ns="publisher"))
        for grp in hint.get("series_groups", []):
            tags.update(normalize_tag_list(grp, default_ns="series"))

        rec = MetadataRecord(
            source="pdf",
            title=title,
            series=series,
            volume=hint["volume"],
            number=hint["number"],
            category="PDF",
            summary=str(meta.get("summary") or ""),
            posted=int(meta.get("posted") or 0),
            page_count=int(meta.get("page_count") or 0),
            publisher=publisher,
            sort_order=float(hint["sort_order"] or 0.0),
            tags=tags,
        )
        return rec if rec.has_data() else None
