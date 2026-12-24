"""Metadata provider base classes, lightweight fingerprinting, and dynamic plugin loader."""

import contextlib
import hashlib
import importlib.util
import inspect
import os
import sys
from dataclasses import dataclass, field
from typing import Any

from modules.config import AppPaths

FP_CHUNK = 65536


@dataclass(frozen=True)
class DiskItem:
    rel_path: str
    abs_path: str
    name: str
    is_dir: bool
    mtime_ns: int
    size_bytes: int
    fingerprint: str = ""
    collision_gid: int | None = None
    library_slug: str = "completed"
    series_mode: str = "auto"


@dataclass
class MetadataRecord:
    source: str = ""
    source_id: str = ""
    title: str = ""
    alt_title: str = ""
    series: str = ""
    volume: str = ""
    number: str = ""
    category: str = ""
    summary: str = ""
    language_iso: str = ""
    rtl: bool | None = None
    posted: int = 0
    rating: float = 0.0
    page_count: int = 0
    age_rating: str = ""
    publisher: str = ""
    isbn: str = ""
    sort_order: float = 0.0
    urls: list[str] = field(default_factory=list)
    tags: set[tuple[str, str]] = field(default_factory=set)
    extra: dict[str, Any] = field(default_factory=dict)

    def has_data(self) -> bool:
        return bool(
            self.title
            or self.alt_title
            or self.series
            or self.source_id
            or self.category
            or self.summary
            or self.urls
            or self.tags
        )


def merge_records(primary: MetadataRecord, secondary: MetadataRecord) -> MetadataRecord:
    """Fills empty fields on primary using secondary, unioning URLs and tags."""
    if not primary.source:
        primary.source = secondary.source
    if not primary.source_id:
        primary.source_id = secondary.source_id
    if not primary.title:
        primary.title = secondary.title
    if not primary.alt_title:
        primary.alt_title = secondary.alt_title
    if not primary.series:
        primary.series = secondary.series
    if not primary.volume:
        primary.volume = secondary.volume
    if not primary.number:
        primary.number = secondary.number
    if not primary.category:
        primary.category = secondary.category
    if not primary.summary:
        primary.summary = secondary.summary
    if not primary.language_iso:
        primary.language_iso = secondary.language_iso
    if primary.rtl is None:
        primary.rtl = secondary.rtl
    if not primary.posted:
        primary.posted = secondary.posted
    if not primary.rating:
        primary.rating = secondary.rating
    if not primary.page_count:
        primary.page_count = secondary.page_count
    if not primary.age_rating:
        primary.age_rating = secondary.age_rating
    if not primary.publisher:
        primary.publisher = secondary.publisher
    if not primary.isbn:
        primary.isbn = secondary.isbn
    if not primary.sort_order and secondary.sort_order:
        primary.sort_order = secondary.sort_order

    for url in secondary.urls:
        if url and url not in primary.urls:
            primary.urls.append(url)
    primary.tags.update(secondary.tags)
    for k, v in secondary.extra.items():
        primary.extra.setdefault(k, v)
    return primary


def compute_fingerprint(abs_path: str, is_dir: bool) -> tuple[str, int]:
    """
    Fast read-only structural fingerprint that survives renames and folder moves:
      - File:   fp1:<size>:<sha1(size + first 64KB + last 64KB)[:16]>
      - Folder: fp1d:<total_size>:<sha1(sorted rel_path:size lines)[:16]>
    """
    h = hashlib.sha1()
    if not is_dir:
        try:
            size = os.path.getsize(abs_path)
            h.update(f"file:{size}:".encode())
            with open(abs_path, "rb") as f:
                h.update(f.read(FP_CHUNK))
                if size > FP_CHUNK:
                    f.seek(max(0, size - FP_CHUNK))
                    h.update(f.read(FP_CHUNK))
            return f"fp1:{size}:{h.hexdigest()[:16]}", size
        except OSError:
            return "", 0

    entries: list[tuple[str, int]] = []
    total_size = 0
    for root, _, files in os.walk(abs_path):
        for fn in files:
            if fn.startswith(".") or fn.endswith(".aria2"):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, abs_path).replace("\\", "/")
            try:
                sz = os.path.getsize(full)
            except OSError:
                sz = 0
            total_size += sz
            entries.append((rel, sz))

    entries.sort()
    h.update(f"dir:{len(entries)}:{total_size}:".encode())
    for rel, sz in entries:
        h.update(f"{rel}\t{sz}\n".encode("utf-8", errors="replace"))
    return f"fp1d:{total_size}:{h.hexdigest()[:16]}", total_size


def normalize_tag_list(raw_tags: Any, default_ns: str = "other") -> set[tuple[str, str]]:
    """Normalizes string or list/set of tags into lowercase (namespace, value) pairs."""
    out: set[tuple[str, str]] = set()
    if not raw_tags:
        return out
    items = [raw_tags] if isinstance(raw_tags, str) else list(raw_tags)
    for raw in items:
        s = str(raw).strip().lower()
        if not s:
            continue
        if ":" in s:
            ns, val = s.split(":", 1)
            ns, val = ns.strip(), val.strip()
            if ns and val:
                out.add((ns, val))
        else:
            out.add((default_ns, s))
    return out


class MetadataProvider:
    """Base interface implemented by plugins under ./plugins/."""

    name: str = ""
    is_enricher: bool = False

    def __init__(self, paths: AppPaths, config: dict[str, Any]):
        self.paths = paths
        self.config = config

    def is_available(self) -> bool:
        return True

    def prepare(self, items: list[DiskItem]) -> None:
        """Optional batch pre-query hook executed once before resolve() calls."""

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        return None

    def enrich(self, item: DiskItem, existing: MetadataRecord | None) -> MetadataRecord | None:
        """Optional post-resolve enrichment hook for plugins with is_enricher = True."""
        return None

    def close(self) -> None:
        """Optional cleanup hook executed after the batch finishes."""


def _load_plugin_class(plugin_file: str, module_key: str) -> type[MetadataProvider] | None:
    spec = importlib.util.spec_from_file_location(module_key, plugin_file)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_key] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(module_key, None)
        raise

    explicit = getattr(mod, "Provider", None)
    if inspect.isclass(explicit) and issubclass(explicit, MetadataProvider):
        return explicit

    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if obj is not MetadataProvider and issubclass(obj, MetadataProvider):
            return obj
    return None


def discover_plugin_names(plugins_dir: str) -> list[str]:
    if not os.path.isdir(plugins_dir):
        return []
    names: list[str] = []
    with contextlib.suppress(OSError), os.scandir(plugins_dir) as it:
        for entry in it:
            if entry.is_file() and entry.name.endswith(".py") and not entry.name.startswith("_"):
                names.append(entry.name[:-3])
    return sorted(names)


def load_providers(paths: AppPaths, config: dict[str, Any]) -> list[MetadataProvider]:
    """Loads enabled metadata plugins from paths.plugins_dir in priority order."""
    plugins_dir = paths.plugins_dir
    if not os.path.isdir(plugins_dir):
        return []

    pcfg = config.get("providers", {})
    enabled = pcfg.get("enabled")
    if not isinstance(enabled, list):
        enabled = discover_plugin_names(plugins_dir)

    loaded: list[MetadataProvider] = []
    for name in enabled:
        plugin_file = os.path.join(plugins_dir, f"{name}.py")
        if not os.path.isfile(plugin_file):
            continue
        try:
            cls = _load_plugin_class(plugin_file, f"pandashelf_plugin_{name}")
            if cls is None:
                continue
            inst = cls(paths, config)
            if not inst.name:
                inst.name = name
            if inst.is_available():
                loaded.append(inst)
        except Exception as exc:
            print(f"[WARN] Failed to load plugin '{name}': {exc}")
    return loaded
