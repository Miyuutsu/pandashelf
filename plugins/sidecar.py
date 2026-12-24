"""Sidecar metadata provider for gallery-dl info.json and H@H galleryinfo.txt."""

import contextlib
import json
import os
import re
import zipfile
from datetime import UTC, datetime
from typing import Any

from modules.config import BOOK_EXTS, ZIP_EXTS
from modules.providers import DiskItem, MetadataProvider, MetadataRecord, normalize_tag_list

EH_UPLOAD_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?")
EH_URL_RE = re.compile(
    r"https?://(?:e-hentai|exhentai)\.org/g/(\d+)/([0-9a-fA-F]+)/?",
    re.IGNORECASE,
)


def _parse_galleryinfo_txt(text: str) -> MetadataRecord | None:
    fields: dict[str, str] = {}
    summary_lines: list[str] = []
    in_comments = False

    for line in text.splitlines():
        if in_comments:
            summary_lines.append(line)
            continue
        if line.strip().lower().startswith("uploader's comments:"):
            in_comments = True
            rest = line.split(":", 1)[1].strip()
            if rest:
                summary_lines.append(rest)
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k_low = k.strip().lower()
            if k_low in ("title", "upload time", "uploaded by", "tags", "category", "source"):
                fields[k_low] = v.strip()

    if not fields:
        return None

    tags: set[tuple[str, str]] = set()
    if "tags" in fields:
        raw_parts = [p.strip() for p in fields["tags"].split(",") if p.strip()]
        tags.update(normalize_tag_list(raw_parts, default_ns="other"))

    posted = 0
    if "upload time" in fields:
        m = EH_UPLOAD_RE.search(fields["upload time"])
        if m:
            dt_str = f"{m.group(1)} {m.group(2) or '00:00'}"
            with contextlib.suppress(ValueError):
                posted = int(
                    datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=UTC).timestamp()
                )

    extra: dict[str, Any] = {"uploader": fields["uploaded by"]} if fields.get("uploaded by") else {}
    urls: list[str] = []
    source = "galleryinfo"
    source_id = ""
    raw_src = fields.get("source", "")
    if raw_src.startswith(("http://", "https://")):
        urls.append(raw_src)
        eh_m = EH_URL_RE.search(raw_src)
        if eh_m:
            source = "ehentai"
            source_id = eh_m.group(1)
            extra["gid"] = int(eh_m.group(1))
            extra["token"] = eh_m.group(2).lower()

    rec = MetadataRecord(
        source=source,
        source_id=source_id,
        title=fields.get("title", ""),
        category=fields.get("category", ""),
        summary="\n".join(summary_lines).strip(),
        posted=posted,
        urls=urls,
        tags=tags,
        extra=extra,
    )
    return rec if rec.has_data() else None


def _parse_gallery_dl_json(data: dict[str, Any]) -> MetadataRecord | None:
    raw_source = str(data.get("category") or data.get("extractor") or "sidecar").lower()
    is_eh = raw_source in ("exhentai", "ehentai", "e-hentai")
    source = "ehentai" if is_eh else raw_source

    title = str(data.get("title") or data.get("title_en") or data.get("filename") or "")
    alt_title = str(data.get("title_jpn") or data.get("title_ja") or "")
    if alt_title == title:
        alt_title = ""

    source_id = str(
        data.get("gallery_id") or data.get("gid") or data.get("id") or data.get("post_id") or ""
    )

    extra: dict[str, Any] = {}
    urls: list[str] = []
    for k in ("url", "gallery_url", "post_url", "source"):
        val = data.get(k)
        if isinstance(val, str) and val.startswith(("http://", "https://")) and val not in urls:
            urls.append(val)
    if is_eh and source_id:
        if source_id.isdigit():
            extra["gid"] = int(source_id)
        tok = str(data.get("gallery_token") or data.get("token") or "").strip().lower()
        if tok:
            extra["token"] = tok
            urls = [
                f"https://e-hentai.org/g/{source_id}/{tok}/",
                f"https://exhentai.org/g/{source_id}/{tok}/",
            ]

    tags: set[tuple[str, str]] = set()
    raw_tags = data.get("tags")
    if isinstance(raw_tags, dict):
        for ns, vals in raw_tags.items():
            tags.update(normalize_tag_list(vals, default_ns=str(ns).lower()))
    elif raw_tags:
        tags.update(normalize_tag_list(raw_tags, default_ns="other"))

    for key, ns in (
        ("artist", "artist"),
        ("author", "artist"),
        ("user", "artist"),
        ("group", "group"),
    ):
        v = data.get(key)
        if isinstance(v, dict):
            v = v.get("name") or v.get("account")
        if v:
            tags.update(normalize_tag_list(v, default_ns=ns))

    posted = 0
    for k in ("posted", "date", "created_at"):
        val = data.get(k)
        if isinstance(val, (int, float)) and val > 0:
            posted = int(val)
            break
        if isinstance(val, str) and val:
            with contextlib.suppress(ValueError):
                dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                posted = int(dt.timestamp())
                break

    cat = str(data.get("gallery_category") or data.get("subcategory") or "")
    if not cat and raw_source not in ("sidecar",):
        cat = raw_source.capitalize()

    raw_rating = data.get("rating")
    rating = 0.0
    age_rating = ""
    if isinstance(raw_rating, (int, float)):
        rating = float(raw_rating)
    elif isinstance(raw_rating, str) and raw_rating.strip():
        try:
            rating = float(raw_rating.strip())
        except ValueError:
            age_rating = {"e": "X18+", "explicit": "X18+", "q": "M", "questionable": "M"}.get(
                raw_rating.strip().lower(), ""
            )

    page_count = 0
    for pk in ("count", "filecount"):
        pv = data.get(pk)
        if pv is not None:
            with contextlib.suppress(TypeError, ValueError):
                page_count = max(0, int(pv))
                break

    rec = MetadataRecord(
        source=source,
        source_id=source_id,
        title=title,
        alt_title=alt_title,
        category=cat,
        summary=str(data.get("description") or data.get("caption") or ""),
        language_iso=str(data.get("lang") or data.get("language") or ""),
        posted=posted,
        rating=rating,
        page_count=page_count,
        age_rating=age_rating,
        urls=urls,
        tags=tags,
        extra=extra,
    )
    return rec if rec.has_data() else None


class Provider(MetadataProvider):
    name = "sidecar"

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        # 1. Check sibling <file>.json or <stem>.json
        stem = os.path.splitext(item.abs_path)[0]
        for cand in (item.abs_path + ".json", stem + ".json"):
            if os.path.isfile(cand):
                with contextlib.suppress(Exception), open(cand, encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        rec = _parse_gallery_dl_json(data)
                        if rec:
                            return rec

        # 2. Check inside folder
        if item.is_dir:
            for fname in ("info.json", "galleryinfo.txt"):
                fpath = os.path.join(item.abs_path, fname)
                if not os.path.isfile(fpath):
                    continue
                with (
                    contextlib.suppress(Exception),
                    open(fpath, encoding="utf-8", errors="replace") as f,
                ):
                    if fname == "info.json":
                        data = json.load(f)
                        if isinstance(data, dict):
                            rec = _parse_gallery_dl_json(data)
                            if rec:
                                return rec
                    else:
                        rec = _parse_galleryinfo_txt(f.read())
                        if rec:
                            return rec
            return None

        # 3. Check inside .zip/.cbz (skip books so EPUBs aren't opened unnecessarily)
        ext = os.path.splitext(item.abs_path)[1].lower()
        if ext in BOOK_EXTS:
            return None
        if ext in ZIP_EXTS or zipfile.is_zipfile(item.abs_path):
            with contextlib.suppress(Exception), zipfile.ZipFile(item.abs_path, "r") as zf:
                names = zf.namelist()
                for target in ("info.json", "galleryinfo.txt"):
                    hits = [
                        nm
                        for nm in names
                        if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == target
                    ]
                    if not hits:
                        continue
                    hits.sort(key=lambda s: s.replace("\\", "/").count("/"))
                    raw = zf.read(hits[0]).decode("utf-8", errors="replace")
                    if target == "info.json":
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            rec = _parse_gallery_dl_json(data)
                            if rec:
                                return rec
                    else:
                        rec = _parse_galleryinfo_txt(raw)
                        if rec:
                            return rec
        return None
