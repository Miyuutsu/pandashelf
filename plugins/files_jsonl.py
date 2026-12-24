"""Streaming JSONL / gzipped JSONL / JSON manifest metadata provider."""

import contextlib
import gzip
import json
import math
import os
from datetime import UTC, datetime
from typing import Any

from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "" or isinstance(val, bool):
        return default
    with contextlib.suppress(TypeError, ValueError):
        return int(val)
    with contextlib.suppress(TypeError, ValueError):
        f = float(val)
        return int(f) if math.isfinite(f) else default
    return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return default
    with contextlib.suppress(TypeError, ValueError):
        f = float(val)
        return f if math.isfinite(f) else default
    return default


def _parse_release_date(raw: str) -> int:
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


def _dict_to_record(d: dict[str, Any]) -> MetadataRecord:
    title = str(d.get("title") or "")
    alt_title = str(d.get("alt_title") or d.get("localized_series") or d.get("title_jpn") or "")
    series = str(d.get("series") or "")
    volume = str(d.get("volume") or "")
    number = str(d.get("number") or "")
    if series == title and not volume and not number:
        series = ""

    urls_raw = d.get("urls") or d.get("url") or []
    if isinstance(urls_raw, str):
        urls = [u for u in urls_raw.split() if u]
    elif isinstance(urls_raw, list):
        urls = [str(u) for u in urls_raw if u]
    else:
        urls = []

    tags = normalize_tag_list(d.get("tags"))
    creators = d.get("creators")
    if isinstance(creators, dict):
        for role, vals in creators.items():
            tags.update(normalize_tag_list(vals, default_ns=str(role).lower()))
    tags.update(normalize_tag_list(d.get("characters"), default_ns="character"))
    tags.update(normalize_tag_list(d.get("parodies"), default_ns="parody"))

    raw_posted = d.get("posted")
    posted = _safe_int(raw_posted)
    if not posted and isinstance(raw_posted, str):
        posted = _parse_release_date(raw_posted)
    if not posted and d.get("release_date"):
        posted = _parse_release_date(str(d["release_date"]))

    sort_order = _safe_float(d.get("sort_order"))
    rtl_raw = d.get("rtl")
    rtl = None if rtl_raw is None else bool(rtl_raw)
    extra = dict(d.get("extra")) if isinstance(d.get("extra"), dict) else {}
    if d.get("media_type"):
        extra.setdefault("media_type", str(d["media_type"]))

    return MetadataRecord(
        source=str(d.get("source") or ""),
        source_id=str(d.get("source_id") or ""),
        title=title,
        alt_title=alt_title,
        series=series,
        volume=volume,
        number=number,
        category=str(d.get("category") or ""),
        summary=str(d.get("summary") or ""),
        language_iso=str(d.get("language_iso") or ""),
        rtl=rtl,
        posted=posted,
        rating=_safe_float(d.get("rating")),
        page_count=max(0, _safe_int(d.get("page_count") or d.get("filecount"))),
        age_rating=str(d.get("age_rating") or ""),
        publisher=str(d.get("publisher") or ""),
        isbn=str(d.get("isbn") or ""),
        sort_order=sort_order,
        urls=urls,
        tags=tags,
        extra=extra,
    )


class Provider(MetadataProvider):
    name = "files_jsonl"

    def __init__(self, paths, config):
        super().__init__(paths, config)
        self._manifest_path = self._find_manifest()
        self._by_path: dict[str, MetadataRecord] = {}
        self._by_fp: dict[str, MetadataRecord] = {}
        self._by_name: dict[str, MetadataRecord] = {}

    def _find_manifest(self) -> str:
        cfg_path = self.paths.files_jsonl
        if cfg_path and os.path.isfile(cfg_path):
            return cfg_path
        if cfg_path:
            base_dir = os.path.dirname(cfg_path)
            for alt in ("files.jsonl", "files.jsonl.gz", "files.json"):
                cand = os.path.join(base_dir, alt)
                if os.path.isfile(cand):
                    return cand
        return ""

    def is_available(self) -> bool:
        self._manifest_path = self._find_manifest()
        return bool(self._manifest_path)

    def _iter_entries(self, path: str):
        low = path.lower()
        if low.endswith(".json"):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        yield item
            elif isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(v, dict):
                        entry = dict(v)
                        entry.setdefault("path", k)
                        yield entry
            return

        opener = gzip.open if low.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        yield obj

    def prepare(self, items: list[DiskItem]) -> None:
        self._by_path.clear()
        self._by_fp.clear()
        self._by_name.clear()
        if not items or not self.is_available():
            return

        wanted_paths = {it.rel_path.replace("\\", "/") for it in items}
        wanted_fps = {it.fingerprint for it in items if it.fingerprint}
        wanted_names = {it.name for it in items}

        with contextlib.suppress(Exception):
            for d in self._iter_entries(self._manifest_path):
                with contextlib.suppress(Exception):
                    p = str(d.get("path") or "").replace("\\", "/").strip()
                    fp = str(d.get("fingerprint") or "").strip()
                    fn = str(d.get("filename") or (os.path.basename(p) if p else "")).strip()

                    if p not in wanted_paths and fp not in wanted_fps and fn not in wanted_names:
                        continue

                    rec = _dict_to_record(d)
                    if p and p in wanted_paths:
                        self._by_path[p] = rec
                    if fp and fp in wanted_fps:
                        self._by_fp[fp] = rec
                    if fn and fn in wanted_names:
                        self._by_name.setdefault(fn, rec)

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        rel_norm = item.rel_path.replace("\\", "/")
        if rel_norm in self._by_path:
            return self._by_path[rel_norm]
        if item.fingerprint and item.fingerprint in self._by_fp:
            return self._by_fp[item.fingerprint]
        return self._by_name.get(item.name)

    def close(self) -> None:
        self._by_path.clear()
        self._by_fp.clear()
        self._by_name.clear()
