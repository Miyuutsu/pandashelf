"""Optional E-Hentai eh_database.sqlite metadata provider."""

import contextlib
import csv
import json
import os
from collections import defaultdict
from typing import Any

from modules.config import TAG_COLS
from modules.database import open_master_ro
from modules.providers import DiskItem, MetadataProvider, MetadataRecord
from modules.utils import parse_tag_col

LANG_ISO_MAP = {
    "english": "en",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "russian": "ru",
    "italian": "it",
    "portuguese": "pt",
    "thai": "th",
    "vietnamese": "vi",
    "indonesian": "id",
    "polish": "pl",
    "dutch": "nl",
    "speechless": "zxx",
}


class Provider(MetadataProvider):
    name = "eh_sqlite"

    def __init__(self, paths, config):
        super().__init__(paths, config)
        self._resolved: dict[str, MetadataRecord] = {}

    def is_available(self) -> bool:
        return bool(self.paths.eh_db) and os.path.isfile(self.paths.eh_db)

    def prepare(self, items: list[DiskItem]) -> None:
        self._resolved.clear()
        if not items or not self.is_available():
            return

        csv_lookup: dict[str, tuple[int, str]] = {}
        csv_path = self.paths.downloads_audit_csv
        if csv_path and os.path.isfile(csv_path):
            with contextlib.suppress(Exception), open(csv_path, encoding="utf-8", newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("gid"):
                        with contextlib.suppress(ValueError):
                            csv_lookup[r["download_name"]] = (
                                int(r["gid"]),
                                (r.get("info_hash") or "").lower(),
                            )

        cache_by_name: dict[str, list[tuple[str, int]]] = defaultdict(list)
        if os.path.isfile(self.paths.pipeline_db):
            with contextlib.suppress(Exception):
                pconn = open_master_ro(self.paths.pipeline_db)
                try:
                    for nm, ih, sz in pconn.execute(
                        "SELECT name, info_hash, payload_size FROM torrent_files WHERE valid = 1;"
                    ):
                        if nm and ih:
                            cache_by_name[nm].append((ih.lower(), int(sz or 0)))
                finally:
                    pconn.close()

        cache_path = self.paths.torrent_cache
        if not cache_by_name and cache_path and os.path.isfile(cache_path):
            with contextlib.suppress(Exception), open(cache_path, encoding="utf-8") as f:
                raw_cache = json.load(f)
                for rec in raw_cache.values():
                    if rec and rec.get("valid"):
                        cache_by_name[rec["name"]].append(
                            (rec["info_hash"].lower(), int(rec.get("size") or 0))
                        )

        item_gid: dict[str, int | None] = {}
        item_hash: dict[str, str] = {}
        needed_hashes: set[str] = set()
        fallback_names: set[str] = set()

        for it in items:
            gid = it.collision_gid
            ih = ""
            csv_hit = csv_lookup.get(it.name) if gid is None else None
            if gid is None and csv_hit:
                gid, ih = csv_hit
            elif gid is None:
                cands = cache_by_name.get(it.name, [])
                if cands:
                    exact = [c for c in cands if c[1] == it.size_bytes]
                    ih = (exact[0] if exact else cands[0])[0]
                    needed_hashes.add(ih)
                else:
                    fallback_names.add(it.name)
            item_gid[it.rel_path] = gid
            item_hash[it.rel_path] = ih

        gal_map: dict[int, dict[str, Any]] = {}
        rel_tags: dict[int, set[tuple[str, str]]] = defaultdict(set)

        mconn = open_master_ro(self.paths.eh_db)
        try:
            mcur = mconn.cursor()
            tables = {
                str(r[0])
                for r in mcur.execute("SELECT name FROM sqlite_master WHERE type = 'table';")
            }
            if "gallery" not in tables:
                return

            has_torrent = "torrent" in tables
            hash_to_gid: dict[str, int] = {}
            if has_torrent and needed_hashes:
                hlist = list(needed_hashes)
                for i in range(0, len(hlist), 900):
                    chunk = hlist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for gid_v, h_v in mcur.execute(
                        f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                    ):
                        if h_v:
                            hash_to_gid[str(h_v).lower()] = int(gid_v)
                miss_h = [h.upper() for h in hlist if h not in hash_to_gid]
                for i in range(0, len(miss_h), 900):
                    chunk = miss_h[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for gid_v, h_v in mcur.execute(
                        f"SELECT gid, hash FROM torrent WHERE hash IN ({qm});", chunk
                    ):
                        if h_v:
                            hash_to_gid[str(h_v).lower()] = int(gid_v)

            name_to_cands: dict[str, list[tuple[int, int]]] = defaultdict(list)
            if has_torrent and fallback_names:
                t_cols = {r[1] for r in mcur.execute("PRAGMA table_info(torrent);")}
                size_expr = "fsize" if "fsize" in t_cols else "0"
                nlist = list(fallback_names)
                for i in range(0, len(nlist), 900):
                    chunk = nlist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for gid_v, nm_v, sz_v in mcur.execute(
                        f"SELECT gid, name, {size_expr} FROM torrent WHERE name IN ({qm});",
                        chunk,
                    ):
                        if nm_v:
                            name_to_cands[str(nm_v)].append((int(gid_v), int(sz_v or 0)))

            all_gids: set[int] = set()
            for it in items:
                gid = item_gid[it.rel_path]
                if gid is None and item_hash[it.rel_path]:
                    gid = hash_to_gid.get(item_hash[it.rel_path])
                if gid is None:
                    ncands = name_to_cands.get(it.name, [])
                    if ncands:
                        exact = [c for c in ncands if c[1] > 0 and c[1] == it.size_bytes]
                        gid = (exact[0] if exact else ncands[0])[0]
                item_gid[it.rel_path] = gid
                if gid is not None:
                    all_gids.add(gid)

            if not all_gids:
                return

            avail_cols = {r[1] for r in mcur.execute("PRAGMA table_info(gallery);")}
            wanted = [
                "gid",
                "token",
                "title",
                "title_jpn",
                "category",
                "uploader",
                "posted",
                "rating",
                "filecount",
                *TAG_COLS,
            ]
            cols = [c for c in wanted if c in avail_cols]
            col_sql = ", ".join(f"`{c}`" for c in cols)

            glist = list(all_gids)
            for i in range(0, len(glist), 900):
                chunk = glist[i : i + 900]
                qm = ",".join("?" for _ in chunk)
                for row in mcur.execute(
                    f"SELECT {col_sql} FROM gallery WHERE gid IN ({qm});", chunk
                ):
                    d = dict(zip(cols, row, strict=True))
                    gal_map[d["gid"]] = d

            if {"gid_tid", "tag"}.issubset(tables):
                for i in range(0, len(glist), 900):
                    chunk = glist[i : i + 900]
                    qm = ",".join("?" for _ in chunk)
                    for gid_v, tname in mcur.execute(
                        f"SELECT gt.gid, t.name FROM gid_tid gt JOIN tag t ON t.id = gt.tid WHERE gt.gid IN ({qm});",
                        chunk,
                    ):
                        if tname:
                            s = str(tname).strip().lower()
                            if ":" in s:
                                ns, val = s.split(":", 1)
                                ns, val = ns.strip(), val.strip()
                                if ns and val:
                                    rel_tags[gid_v].add((ns, val))
                            elif s:
                                rel_tags[gid_v].add(("other", s))
        finally:
            mconn.close()

        for it in items:
            gid = item_gid[it.rel_path]
            if gid is None or gid not in gal_map:
                continue
            g = gal_map[gid]
            tag_pairs = set(rel_tags.get(gid, set()))
            for col in TAG_COLS:
                if col in g and g[col]:
                    tag_pairs.update(parse_tag_col(col, g[col]))

            title = g.get("title") or ""
            jpn = g.get("title_jpn") or ""
            cat = g.get("category") or ""
            tok = g.get("token") or ""
            urls = (
                [
                    f"https://e-hentai.org/g/{gid}/{tok}/",
                    f"https://exhentai.org/g/{gid}/{tok}/",
                ]
                if tok
                else []
            )

            langs = [val for ns, val in tag_pairs if ns == "language"]
            lang_iso = ""
            for lg in langs:
                if lg in LANG_ISO_MAP and lg != "speechless":
                    lang_iso = LANG_ISO_MAP[lg]
                    break
            if not lang_iso and "speechless" in langs:
                lang_iso = "zxx"

            extra: dict[str, Any] = {}
            if g.get("uploader"):
                extra["uploader"] = g["uploader"]
            if item_hash[it.rel_path]:
                extra["info_hash"] = item_hash[it.rel_path]
            if tok:
                extra["token"] = tok

            self._resolved[it.rel_path] = MetadataRecord(
                source="ehentai",
                source_id=str(gid),
                title=title,
                alt_title=jpn if jpn != title else "",
                category=cat,
                language_iso=lang_iso,
                posted=int(g.get("posted") or 0),
                rating=float(g.get("rating") or 0.0),
                page_count=int(g.get("filecount") or 0),
                age_rating="X18+" if (cat and cat != "Non-H") else "",
                urls=urls,
                tags=tag_pairs,
                extra=extra,
            )

    def resolve(self, item: DiskItem) -> MetadataRecord | None:
        return self._resolved.get(item.rel_path)

    def close(self) -> None:
        self._resolved.clear()
