"""Offline local RanobeDB SQLite enricher plugin (runs after epub/pdf during scan)."""

import os
from datetime import UTC, datetime

from modules.config import BOOK_EXTS, resolve_paths
from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list
from modules.ranobedb import RanobeDBReader, norm_title, strip_volume_suffix


def _year_to_epoch(year: int) -> int:
    if year < 1970 or year > 2100:
        return 0
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp())


class Provider(MetadataProvider):
    name = "ranobedb_sqlite"
    is_enricher = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._reader: RanobeDBReader | None = None
        self._series_cache: dict[str, int | None] = {}

    def _resolve_db_path(self) -> str:
        paths = getattr(self, "paths", None)
        if paths is not None and getattr(paths, "ranobedb_db", ""):
            return str(paths.ranobedb_db)
        cfg = getattr(self, "config", None)
        if isinstance(cfg, dict):
            return resolve_paths(cfg).ranobedb_db
        return ""

    def is_available(self) -> bool:
        db_path = self._resolve_db_path()
        return bool(db_path) and os.path.isfile(db_path)

    def prepare(self, items: list[DiskItem]) -> None:
        self.close()
        db_path = self._resolve_db_path()
        if db_path and os.path.isfile(db_path):
            self._reader = RanobeDBReader(db_path)

    def close(self) -> None:
        self._series_cache.clear()
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        # Enricher-only: never runs standalone before epub/pdf
        return None

    def _lookup_series_id(self, series_name: str, isbn: str, authors: list[str]) -> int | None:
        if self._reader is None:
            return None
        key = norm_title(series_name)
        if key and key in self._series_cache:
            cached = self._series_cache[key]
            # Allow a later volume carrying an ISBN to retry a prior title-only miss
            if cached is not None or not isbn:
                return cached
        if not series_name and not isbn:
            return None
        hits = self._reader.search(
            series_name,
            isbns=[isbn] if isbn else None,
            authors=authors or None,
            target="series",
            limit=1,
        )
        sid = (
            int(hits[0]["external_id"])
            if hits
            and float(hits[0].get("score") or 0.0) >= 0.85
            and str(hits[0]["external_id"]).isdigit()
            else None
        )
        if key:
            self._series_cache[key] = sid
        return sid

    def enrich(self, item: DiskItem, existing: MetadataRecord | None) -> MetadataRecord | None:
        if self._reader is None or item.is_dir:
            return None
        ext = os.path.splitext(item.abs_path)[1].lower()
        if ext not in BOOK_EXTS:
            return None

        isbn = existing.isbn if existing else ""
        stem = os.path.splitext(item.name)[0]
        title = (existing.title if existing else "") or stem
        series = (existing.series if existing else "") or strip_volume_suffix(title)
        authors = (
            sorted({val for ns, val in existing.tags if ns in ("author", "artist")})
            if existing
            else []
        )

        alt_queries: list[str] = []
        if series and norm_title(series) not in norm_title(title):
            alt_queries.append(f"{series} {title}")
        if stem and norm_title(stem) != norm_title(title):
            alt_queries.append(stem)

        rdb_sid = self._lookup_series_id(series, isbn, authors)
        hits = self._reader.search(
            title,
            isbns=[isbn] if isbn else None,
            authors=authors or None,
            alt_queries=alt_queries or None,
            target="item",
            ranobedb_series_id=rdb_sid,
            limit=2,
        )
        if not hits or float(hits[0].get("score") or 0.0) < 0.85:
            return None

        best = hits[0]
        tags: set[tuple[str, str]] = set()
        tags.update(normalize_tag_list(best.get("authors") or [], default_ns="author"))
        tags.update(normalize_tag_list(best.get("artists") or [], default_ns="artist"))
        tags.update(normalize_tag_list(best.get("genres") or [], default_ns="genre"))
        tags.update(normalize_tag_list(best.get("tags") or [], default_ns="other"))
        if best.get("publisher"):
            tags.update(normalize_tag_list(str(best["publisher"]), default_ns="publisher"))
        if best.get("language_iso"):
            tags.add(("language", str(best["language_iso"]).lower()))

        url = str(best.get("url") or "").strip()
        ext_id = str(best.get("external_id") or "").strip()
        extra = {"external_ids": {"ranobedb": {"id": ext_id, "url": url}}} if ext_id else {}

        return MetadataRecord(
            source="ranobedb",
            source_id=ext_id,
            title="" if (existing and existing.title) else str(best.get("title") or ""),
            alt_title=str(best.get("alt_title") or ""),
            summary=str(best.get("summary") or ""),
            publisher=str(best.get("publisher") or ""),
            isbn=str(best.get("isbn") or ""),
            language_iso=str(best.get("language_iso") or ""),
            rating=float(best.get("rating") or 0.0),
            posted=_year_to_epoch(int(best.get("year") or 0)),
            urls=[url] if url else [],
            tags=tags,
            extra=extra,
        )
