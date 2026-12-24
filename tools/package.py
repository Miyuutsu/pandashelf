"""Per-file atomic Kavita ComicInfo.xml + .cbz packager (symlink-safe, ledger-tracked)."""

import contextlib
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from modules.archives import _FastZipHandle, inspect_media_payload
from modules.config import (
    ARCHIVE_EXTS,
    BOOK_EXTS,
    IMAGE_EXTS,
    VIDEO_EXTS,
    ZIP_EXTS,
    AppPaths,
    LibraryConfig,
    make_library_rel_path,
    resolve_libraries,
)
from modules.library_indexer import quarantine_invalid_payload
from modules.providers import (
    DiskItem,
    MetadataRecord,
    compute_fingerprint,
    load_providers,
    merge_records,
)
from modules.state_db import (
    disk_order_key,
    init_ledger_db,
    init_pipeline_db,
    upsert_ledger_record,
)
from modules.utils import COLLISION_GID_RE, fmt_bytes, get_path_size, natural_path_key

ALL_ARCHIVE_EXTS = ZIP_EXTS | ARCHIVE_EXTS


def _find_completed_library(paths: AppPaths, config: dict[str, Any]) -> LibraryConfig | None:
    comp_real = os.path.realpath(paths.completed_dir)
    for lib in resolve_libraries(config, paths):
        if os.path.realpath(lib.root_dir) == comp_real:
            return lib
    return None


def _open_local_db_rw(local_db: str) -> sqlite3.Connection | None:
    if not local_db or not os.path.isfile(local_db):
        return None
    with contextlib.suppress(sqlite3.Error):
        conn = sqlite3.connect(local_db, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn
    return None


def _delete_local_item_cascade(local_conn: sqlite3.Connection, rel_path: str) -> None:
    row = local_conn.execute("SELECT id FROM items WHERE rel_path = ?;", (rel_path,)).fetchone()
    if not row:
        return
    iid = int(row[0])
    local_conn.execute("DELETE FROM item_tags WHERE item_id = ?;", (iid,))
    local_conn.execute("DELETE FROM reading_progress WHERE item_id = ?;", (iid,))
    local_conn.execute("DELETE FROM user_favorites WHERE item_id = ?;", (iid,))
    local_conn.execute(
        "DELETE FROM metadata_locks WHERE entity_type = 'item' AND entity_id = ?;",
        (iid,),
    )
    local_conn.execute("DELETE FROM items WHERE id = ?;", (iid,))


def _sync_local_db_packaged_file(
    local_conn: sqlite3.Connection | None,
    old_rel: str,
    new_rel: str,
    new_logical: str,
    new_fp: str,
    new_sz: int,
) -> None:
    """Updates rel_path/fingerprint in local_library.sqlite in place, preserving item ID and flags."""
    if local_conn is None:
        return
    with contextlib.suppress(sqlite3.Error):
        row = local_conn.execute("SELECT id FROM items WHERE rel_path = ?;", (old_rel,)).fetchone()
        if row:
            item_id = int(row[0])
            if new_rel != old_rel:
                _delete_local_item_cascade(local_conn, new_rel)
            # Set mtime_ns = 0 so the next incremental scan refreshes ComicInfo.xml on this same ID
            local_conn.execute(
                """
                UPDATE items
                SET rel_path = ?, name = ?, is_dir = 0, mtime_ns = 0,
                    size_bytes = ?, fingerprint = ?
                WHERE id = ?;
                """,
                (new_rel, os.path.basename(new_logical), new_sz, new_fp, item_id),
            )
            with contextlib.suppress(sqlite3.Error):
                local_conn.execute(
                    "UPDATE reading_progress SET rel_path = ? WHERE item_id = ?;",
                    (new_rel, item_id),
                )
                local_conn.execute(
                    "UPDATE user_favorites SET rel_path = ?, fingerprint = ? WHERE item_id = ?;",
                    (new_rel, new_fp, item_id),
                )

        frow = local_conn.execute(
            "SELECT favorite, hidden, last_page FROM user_flags WHERE rel_path = ?;",
            (old_rel,),
        ).fetchone()
        if frow:
            local_conn.execute(
                """
                INSERT OR REPLACE INTO user_flags
                    (rel_path, favorite, hidden, last_page, fingerprint)
                VALUES (?, ?, ?, ?, ?);
                """,
                (new_rel, frow[0], frow[1], frow[2], new_fp),
            )
            if new_rel != old_rel:
                local_conn.execute("DELETE FROM user_flags WHERE rel_path = ?;", (old_rel,))
        local_conn.commit()


def _sync_local_db_packaged_dir(
    local_conn: sqlite3.Connection | None,
    rel: str,
    new_fp: str,
) -> None:
    if local_conn is None:
        return
    with contextlib.suppress(sqlite3.Error):
        local_conn.execute(
            "UPDATE items SET fingerprint = ?, mtime_ns = 0 WHERE rel_path = ?;",
            (new_fp, rel),
        )
        local_conn.execute(
            "UPDATE user_flags SET fingerprint = ? WHERE rel_path = ?;",
            (new_fp, rel),
        )
        local_conn.execute(
            "UPDATE user_favorites SET fingerprint = ? WHERE rel_path = ?;",
            (new_fp, rel),
        )
        local_conn.commit()


def _find_ledger_row_id(
    lconn: sqlite3.Connection,
    rel: str,
    *,
    source: str,
    source_id: str,
    info_hash: str,
) -> int | None:
    row = lconn.execute("SELECT id FROM acquired WHERE final_path = ?;", (rel,)).fetchone()
    if row:
        return int(row[0])
    if info_hash:
        row = lconn.execute(
            "SELECT id FROM acquired WHERE source = ? AND source_id = ? AND info_hash = ?;",
            (source, source_id, info_hash.lower()),
        ).fetchone()
        if row:
            return int(row[0])
    return None


def _mark_ledger_packaged(
    lconn: sqlite3.Connection,
    *,
    row_id: int | None,
    old_rel: str,
    new_rel: str,
    new_fp: str,
    package_format: str,
) -> None:
    now = int(time.time())
    if row_id is not None:
        lconn.execute(
            "DELETE FROM acquired WHERE final_path = ? AND id != ?;",
            (new_rel, row_id),
        )
        lconn.execute(
            """
            UPDATE acquired
            SET final_path = ?, fingerprint = ?, packaged = 1,
                package_format = ?, packaged_at = ?
            WHERE id = ?;
            """,
            (new_rel, new_fp, package_format, now, row_id),
        )
    else:
        if new_rel != old_rel:
            lconn.execute("DELETE FROM acquired WHERE final_path = ?;", (new_rel,))
        lconn.execute(
            """
            UPDATE acquired
            SET final_path = ?, fingerprint = ?, packaged = 1,
                package_format = ?, packaged_at = ?
            WHERE final_path = ?;
            """,
            (new_rel, new_fp, package_format, now, old_rel),
        )
    lconn.commit()


def build_comicinfo_xml(
    rec: MetadataRecord,
    *,
    fallback_title: str,
    volume: str = "",
    number: str = "",
    count: int = 0,
    page_count_override: int | None = None,
) -> bytes:
    """Builds a Kavita / Anansi v2.1 compatible ComicInfo.xml document."""
    root = ET.Element(
        "ComicInfo",
        {
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xmlns:xsd": "http://www.w3.org/2001/XMLSchema",
        },
    )

    def add(tag: str, val: Any) -> None:
        s = str(val or "").strip()
        if s:
            el = ET.SubElement(root, tag)
            el.text = s

    title = rec.title or fallback_title
    series = rec.series or title
    add("Title", title)
    add("Series", series)
    if rec.alt_title and rec.alt_title != series:
        add("LocalizedSeries", rec.alt_title)
    add("Volume", volume or rec.volume)
    add("Number", number or rec.number)
    if count > 0:
        add("Count", count)
    add("Summary", rec.summary)

    if rec.posted and rec.posted > 0:
        with contextlib.suppress(OSError, OverflowError, ValueError):
            dt = datetime.fromtimestamp(int(rec.posted), tz=UTC)
            add("Year", dt.year)
            add("Month", dt.month)
            add("Day", dt.day)

    artists = sorted({val for ns, val in rec.tags if ns == "artist"})
    groups = sorted({val for ns, val in rec.tags if ns == "group"})
    translators = sorted({val for ns, val in rec.tags if ns == "translator"})
    characters = sorted({val for ns, val in rec.tags if ns == "character"})
    parodies = sorted({val for ns, val in rec.tags if ns == "parody"})

    if artists:
        a_str = ", ".join(artists)
        add("Writer", a_str)
        add("Penciller", a_str)
    if groups:
        add("Publisher", ", ".join(groups))
    if translators:
        add("Translator", ", ".join(translators))
    if characters:
        add("Characters", ", ".join(characters))
    if parodies:
        add("StoryArc", ", ".join(parodies))
    if rec.category:
        add("Genre", rec.category)

    # Include all remaining namespaced tags in <Tags>
    mapped_ns = {"artist", "group", "translator", "character", "parody"}
    other_tags = sorted({f"{ns}:{val}" for ns, val in rec.tags if ns not in mapped_ns})
    if other_tags:
        add("Tags", ", ".join(other_tags))

    if rec.urls:
        add("Web", " ".join(rec.urls))

    pages = rec.page_count if page_count_override is None else page_count_override
    if pages > 0:
        add("PageCount", pages)

    add("LanguageISO", rec.language_iso)
    add("AgeRating", rec.age_rating)
    if rec.rating and rec.rating > 0:
        add("CommunityRating", f"{rec.rating:.2f}")

    if rec.rtl is True or (rec.rtl is None and rec.category in ("Manga", "Doujinshi")):
        add("Manga", "YesAndRightToLeft")
    elif rec.rtl is False:
        add("Manga", "No")

    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8") + b"\n"


def _has_comicinfo(zip_path: str) -> bool:
    with contextlib.suppress(Exception), zipfile.ZipFile(zip_path, "r") as zf:
        for nm in zf.namelist():
            if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                return True
    return False


def _count_zip_media(zip_path: str) -> int:
    count = 0
    with contextlib.suppress(Exception), zipfile.ZipFile(zip_path, "r") as zf:
        for zi in zf.infolist():
            if zi.is_dir() or "__MACOSX" in zi.filename:
                continue
            bn = zi.filename.replace("\\", "/").rsplit("/", 1)[-1]
            if not bn or bn.startswith("."):
                continue
            if os.path.splitext(bn)[1].lower() in (IMAGE_EXTS | VIDEO_EXTS):
                count += 1
    return count


def _count_dir_media(src_dir: str) -> int:
    count = 0
    for _, _, files in os.walk(src_dir):
        for fn in files:
            if fn.startswith(".") or fn.lower() == "comicinfo.xml":
                continue
            if os.path.splitext(fn)[1].lower() in (IMAGE_EXTS | VIDEO_EXTS):
                count += 1
    return count


def _safe_zip_dt(dt: tuple[int, int, int, int, int, int]) -> tuple[int, int, int, int, int, int]:
    return dt if dt and dt[0] >= 1980 else (1980, 1, 1, 0, 0, 0)


def _has_legacy_non_ascii_names(zip_path: str) -> bool:
    """True if any ZIP entry has non-ASCII characters without the UTF-8 flag (0x800)."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        return any(
            (zi.flag_bits & 0x800) == 0 and not zi.filename.isascii() for zi in zf.infolist()
        )


def _repack_zip(
    src_real: str,
    tmp_cbz: str,
    xml_bytes: bytes,
    *,
    compression: int = zipfile.ZIP_STORED,
) -> int:
    """Rebuilds src_real into tmp_cbz using target compression in natural page order."""
    media_count = 0
    fast_handle: _FastZipHandle | None = None
    try:
        with zipfile.ZipFile(src_real, "r") as zin:
            infos = zin.infolist()
            members = [
                zi
                for zi in infos
                if not zi.is_dir()
                and "__MACOSX" not in zi.filename
                and zi.filename.replace("\\", "/").rsplit("/", 1)[-1].lower() != "comicinfo.xml"
            ]
            members.sort(key=lambda zi: natural_path_key(zi.filename))
            with zipfile.ZipFile(tmp_cbz, "w", compression=compression, allowZip64=True) as zout:
                for zi in members:
                    try:
                        data = zin.read(zi.filename)
                    except zipfile.BadZipFile:
                        if fast_handle is None:
                            fast_handle = _FastZipHandle(src_real, infos=infos)
                        data = fast_handle.read(zi.filename)
                        if not data and zi.file_size > 0:
                            raise
                    clean_zi = zipfile.ZipInfo(
                        filename=zi.filename, date_time=_safe_zip_dt(zi.date_time)
                    )
                    clean_zi.compress_type = compression
                    clean_zi.external_attr = zi.external_attr
                    clean_zi.comment = zi.comment
                    zout.writestr(clean_zi, data)
                    bn = zi.filename.replace("\\", "/").rsplit("/", 1)[-1]
                    if os.path.splitext(bn)[1].lower() in (IMAGE_EXTS | VIDEO_EXTS):
                        media_count += 1
                zout.writestr("ComicInfo.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)
    finally:
        if fast_handle is not None:
            fast_handle.close()
    return media_count


def _verify_cbz(cbz_path: str, *, check_crc: bool = True) -> tuple[bool, str]:
    """Verifies ZIP structure, optional CRCs, and valid ComicInfo.xml parse."""
    try:
        with zipfile.ZipFile(cbz_path, "r") as zf:
            if check_crc:
                bad = zf.testzip()
                if bad is not None:
                    return False, f"CRC check failed on member: {bad}"
            xml_names = [
                nm
                for nm in zf.namelist()
                if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml"
            ]
            if not xml_names:
                return False, "ComicInfo.xml missing after write"
            ET.fromstring(zf.read(xml_names[0]))
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def _is_rar_magic(path: str) -> bool:
    with contextlib.suppress(OSError), open(path, "rb") as f:
        return f.read(4) == b"Rar!"
    return False


def _extract_archive_to_dir(archive_path: str, dest_dir: str) -> tuple[bool, str]:
    ext = os.path.splitext(archive_path)[1].lower()
    if zipfile.is_zipfile(archive_path):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(dest_dir)
            return True, ""
        except Exception as exc:
            return False, str(exc)

    order = (
        ("unrar", "7z", "7zz", "bsdtar")
        if (ext in (".rar", ".cbr") or _is_rar_magic(archive_path))
        else ("7z", "7zz", "bsdtar", "unrar")
    )
    tools = [t for t in order if shutil.which(t)]
    if not tools:
        return False, f"No extractor found for {ext}"

    errors: list[str] = []
    for tool in tools:
        # Clean dest_dir between fallback attempts
        for entry in list(os.scandir(dest_dir)):
            if entry.is_dir():
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    os.remove(entry.path)
        if tool in ("7z", "7zz"):
            cmd = [tool, "x", "-y", "-bd", "-p-", f"-o{dest_dir}", archive_path]
        elif tool == "unrar":
            cmd = ["unrar", "x", "-y", "-idq", "-p-", archive_path, dest_dir + os.sep]
        else:
            cmd = ["bsdtar", "-xf", archive_path, "-C", dest_dir]

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"{tool}: timed out after 600s")
            continue
        if proc.returncode == 0:
            return True, ""
        err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        errors.append(f"{tool}: {err[-1] if err else f'exit {proc.returncode}'}")

    return False, "; ".join(errors)


def _pack_dir_to_cbz(
    src_dir: str,
    tmp_cbz: str,
    xml_bytes: bytes,
    *,
    compression: int = zipfile.ZIP_STORED,
) -> int:
    """Packs all files in src_dir verbatim into tmp_cbz with ComicInfo.xml at root. Returns media count."""
    file_entries: list[tuple[str, str]] = []
    media_count = 0
    for root, _, files in os.walk(src_dir):
        for fn in files:
            if fn.lower() == "comicinfo.xml":
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, src_dir).replace("\\", "/")
            file_entries.append((full, rel))
            if os.path.splitext(fn)[1].lower() in (IMAGE_EXTS | VIDEO_EXTS):
                media_count += 1

    file_entries.sort(key=lambda pair: natural_path_key(pair[1]))
    with zipfile.ZipFile(tmp_cbz, "w", compression=compression, allowZip64=True) as zf:
        for full, rel in file_entries:
            zf.write(full, arcname=rel)
        zf.writestr("ComicInfo.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)
    return media_count


def _stage_zip_replace_xml(src_real: str, tmp_cbz: str, xml_bytes: bytes) -> None:
    """Rewrites src_real to tmp_cbz replacing any existing ComicInfo.xml."""
    with (
        zipfile.ZipFile(src_real, "r") as zin,
        zipfile.ZipFile(tmp_cbz, "w", allowZip64=True) as zout,
    ):
        for zi in zin.infolist():
            if zi.filename.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                continue
            clean_zi = zipfile.ZipInfo(filename=zi.filename, date_time=_safe_zip_dt(zi.date_time))
            clean_zi.compress_type = zi.compress_type
            clean_zi.external_attr = zi.external_attr
            clean_zi.comment = zi.comment
            zout.writestr(clean_zi, zin.read(zi.filename))
        zout.writestr("ComicInfo.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)


def _append_comicinfo_inplace(src_real: str, xml_bytes: bytes) -> None:
    """Appends ComicInfo.xml directly to the ZIP tail with central-directory rollback on error."""
    orig_size = os.path.getsize(src_real)
    with zipfile.ZipFile(src_real, "r") as zf:
        start_dir = getattr(zf, "start_dir", None)
    if not isinstance(start_dir, int) or not (0 <= start_dir <= orig_size):
        raise RuntimeError("Could not determine ZIP central-directory offset")

    with open(src_real, "rb") as f:
        f.seek(start_dir)
        saved_tail = f.read()

    try:
        with zipfile.ZipFile(src_real, "a", allowZip64=True) as zf:
            zf.writestr("ComicInfo.xml", xml_bytes, compress_type=zipfile.ZIP_DEFLATED)
        ok_v, err_v = _verify_cbz(src_real, check_crc=False)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
    except Exception:
        with contextlib.suppress(OSError), open(src_real, "r+b") as f:
            f.seek(start_dir)
            f.write(saved_tail)
            f.truncate(orig_size)
        raise


def _discover_completed(
    paths: AppPaths, comp_lib: LibraryConfig | None = None
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    with os.scandir(paths.completed_dir) as top:
        for entry in top:
            if entry.name.startswith(".") or entry.name.endswith((".aria2", ".tmp")):
                continue
            if entry.name == "_collisions" and entry.is_dir():
                with os.scandir(entry.path) as cit:
                    for sub in cit:
                        if not sub.is_dir():
                            continue
                        m = COLLISION_GID_RE.match(sub.name)
                        egid = int(m.group(1)) if m else None
                        with os.scandir(sub.path) as pit:
                            for p in pit:
                                if p.name.startswith(".") or p.name.endswith((".aria2", ".tmp")):
                                    continue
                                try:
                                    st = p.stat()
                                    is_d = p.is_dir()
                                except OSError:
                                    continue
                                rel = make_library_rel_path(p.path, paths, comp_lib)
                                items.append(
                                    {
                                        "rel_path": rel,
                                        "abs_path": p.path,
                                        "name": p.name,
                                        "is_dir": is_d,
                                        "mtime_ns": st.st_mtime_ns,
                                        "size_bytes": 0 if is_d else st.st_size,
                                        "collision_gid": egid,
                                    }
                                )
                continue
            try:
                st = entry.stat()
                is_d = entry.is_dir()
            except OSError:
                continue
            rel = make_library_rel_path(entry.path, paths, comp_lib)
            items.append(
                {
                    "rel_path": rel,
                    "abs_path": entry.path,
                    "name": entry.name,
                    "is_dir": is_d,
                    "mtime_ns": st.st_mtime_ns,
                    "size_bytes": 0 if is_d else st.st_size,
                    "collision_gid": None,
                }
            )
    items.sort(key=lambda x: disk_order_key(x["abs_path"]))
    return items


def _classify_item(abs_path: str, is_dir: bool) -> tuple[str, list[str]]:
    """
    Returns (kind, sub_archives):
      - 'zip'          : single .zip / .cbz
      - 'archive'      : single .7z / .cb7 / .rar / .cbr
      - 'dir_flat'     : loose folder without sub-archives
      - 'dir_multi'    : folder containing 1+ sub-archives (split into multi-volume .cbz series)
      - 'unsupported'  : single non-archive file
    """
    if not is_dir:
        ext = os.path.splitext(abs_path)[1].lower()
        if ext in ZIP_EXTS or ext in ARCHIVE_EXTS:
            return ("zip", []) if zipfile.is_zipfile(abs_path) else ("archive", [])
        return "unsupported", []

    sub_archives: list[str] = []
    for root, _, files in os.walk(abs_path):
        for fn in files:
            if fn.startswith(".") or fn.endswith((".aria2", ".tmp")):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in ALL_ARCHIVE_EXTS:
                sub_archives.append(os.path.join(root, fn))
    sub_archives.sort(key=natural_path_key)
    if sub_archives:
        return "dir_multi", sub_archives
    return "dir_flat", []


def _resolve_metadata_batch(
    providers: list[Any], config: dict[str, Any], disk_items: list[DiskItem]
) -> dict[str, MetadataRecord]:
    records: dict[str, MetadataRecord] = {}
    stop_on_first = bool(config.get("providers", {}).get("stop_on_first_match", True))
    unmatched = list(disk_items)

    for prov in providers:
        targets = unmatched if stop_on_first else disk_items
        if not targets:
            break
        print(f"    -> {prov.name} ({len(targets):,} items)...", end="\r", flush=True)
        matched_here = 0
        try:
            prov.prepare(targets)
            still: list[DiskItem] = []
            for idx, it in enumerate(targets, 1):
                rec = prov.resolve(it)
                if rec and rec.has_data():
                    matched_here += 1
                    if it.rel_path in records:
                        merge_records(records[it.rel_path], rec)
                    else:
                        records[it.rel_path] = rec
                elif stop_on_first:
                    still.append(it)
                if idx % 250 == 0 or idx == len(targets):
                    print(
                        f"    -> {prov.name}: {idx:,}/{len(targets):,} (matched {matched_here:,})   ",
                        end="\r",
                        flush=True,
                    )
            if stop_on_first:
                unmatched = still
        finally:
            prov.close()
        rem = len(unmatched) if stop_on_first else 0
        print(
            f"    -> {prov.name}: matched {matched_here:,}/{len(targets):,}"
            + (f" ({rem:,} remaining)" if stop_on_first else "")
            + "          "
        )
    return records


def _check_replace_target(orig_path: str, real_src: str, real_dst: str) -> tuple[bool, str]:
    """Validates that replacing/renaming to real_dst will not overwrite an unrelated file or symlink."""
    same_target = os.path.abspath(real_src) == os.path.abspath(real_dst)
    if not same_target and os.path.lexists(real_dst):
        raise FileExistsError(f"Refusing to overwrite existing destination: {real_dst}")

    new_link = ""
    if os.path.islink(orig_path):
        new_link = os.path.join(os.path.dirname(orig_path), os.path.basename(real_dst))
        if new_link != orig_path and os.path.lexists(new_link):
            raise FileExistsError(f"Refusing to overwrite existing symlink: {new_link}")
    return same_target, new_link


def _finalize_inplace_rename(orig_path: str, real_src: str, real_dst: str) -> str:
    """Renames real_src -> real_dst in place and updates symlink if orig_path was a symlink."""
    same_target, new_link = _check_replace_target(orig_path, real_src, real_dst)
    if not same_target:
        os.rename(real_src, real_dst)

    if os.path.islink(orig_path):
        if new_link != orig_path:
            os.symlink(real_dst, new_link)
            os.remove(orig_path)
            return new_link
        return orig_path

    return os.path.join(os.path.dirname(orig_path), os.path.basename(real_dst))


def _finalize_atomic_replace(
    orig_path: str, real_src: str, tmp_cbz: str, real_dst: str, *, is_orig_dir: bool
) -> str:
    """
    Atomically moves tmp_cbz -> real_dst, removes original if path changed,
    and updates individual file symlink if orig_path itself was a symlink.
    Returns the new logical path.
    """
    same_target, new_link = _check_replace_target(orig_path, real_src, real_dst)
    os.replace(tmp_cbz, real_dst)
    if not same_target:
        if is_orig_dir:
            shutil.rmtree(real_src)
        else:
            with contextlib.suppress(OSError):
                os.remove(real_src)

    if os.path.islink(orig_path):
        if new_link != orig_path:
            os.symlink(real_dst, new_link)
            os.remove(orig_path)
            return new_link
        return orig_path

    return os.path.join(os.path.dirname(orig_path), os.path.basename(real_dst))


def _package_zip_file(
    orig_path: str,
    real_src: str,
    real_dst: str,
    tmp_cbz: str,
    xml_bytes: bytes,
    *,
    zip_mode: str,
    repack_comp: int,
    verify_crc: bool,
    force: bool,
) -> str:
    """Packages a .zip/.cbz via fast in-place tail append (default) or full repack."""
    _check_replace_target(orig_path, real_src, real_dst)

    if zip_mode == "repack" or _has_legacy_non_ascii_names(real_src):
        _repack_zip(real_src, tmp_cbz, xml_bytes, compression=repack_comp)
        ok_v, err_v = _verify_cbz(tmp_cbz, check_crc=verify_crc)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
        return _finalize_atomic_replace(orig_path, real_src, tmp_cbz, real_dst, is_orig_dir=False)

    has_xml = _has_comicinfo(real_src)
    if not has_xml:
        _append_comicinfo_inplace(real_src, xml_bytes)
        return _finalize_inplace_rename(orig_path, real_src, real_dst)
    if not force:
        ok_v, err_v = _verify_cbz(real_src, check_crc=False)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
        return _finalize_inplace_rename(orig_path, real_src, real_dst)

    # Force-replace existing ComicInfo.xml via staged rewrite
    _stage_zip_replace_xml(real_src, tmp_cbz, xml_bytes)
    ok_v, err_v = _verify_cbz(tmp_cbz, check_crc=verify_crc)
    if not ok_v:
        raise RuntimeError(f"verify failed: {err_v}")
    return _finalize_atomic_replace(orig_path, real_src, tmp_cbz, real_dst, is_orig_dir=False)


def run_package(paths: AppPaths, config: dict[str, Any], args: Any) -> None:
    if not os.path.isdir(paths.completed_dir):
        print(f"[ERROR] Completed directory not found: {paths.completed_dir}")
        return

    comp_lib = _find_completed_library(paths, config)
    pkg_cfg = config.get("package", {})
    invalid_action = (
        str(config.get("validation", {}).get("invalid_action", "quarantine")).strip().lower()
    )
    verify_crc = False if args.no_verify_crc else bool(pkg_cfg.get("verify_crc", True))
    zip_mode = str(pkg_cfg.get("zip_mode", "append")).lower()
    comp_mode = str(pkg_cfg.get("repack_compression", "store")).lower()
    repack_comp = zipfile.ZIP_DEFLATED if comp_mode == "deflate" else zipfile.ZIP_STORED
    allowed_types = (
        {t.strip().lower() for t in args.only_types.split(",") if t.strip()}
        if args.only_types
        else {"zip", "archive", "dir_flat", "dir_multi"}
    )

    lconn = init_ledger_db(paths.ledger_db)
    pconn = init_pipeline_db(paths.pipeline_db)
    local_conn: sqlite3.Connection | None = None

    try:
        already_packaged = {
            str(r[0]).replace("\\", "/")
            for r in lconn.execute("SELECT final_path FROM acquired WHERE packaged = 1;")
        }

        print(f"[*] Scanning {paths.completed_dir}...")
        raw_items = _discover_completed(paths, comp_lib)

        worklist: list[tuple[dict[str, Any], str, list[str]]] = []
        unsupported_invalid: list[tuple[dict[str, Any], str]] = []
        skipped_pkg = 0
        for it in raw_items:
            if not args.force and it["rel_path"] in already_packaged:
                skipped_pkg += 1
                continue
            kind, sub_arcs = _classify_item(it["abs_path"], it["is_dir"])
            if kind == "unsupported":
                ext = os.path.splitext(it["abs_path"])[1].lower()
                if ext not in BOOK_EXTS and invalid_action == "quarantine":
                    unsupported_invalid.append((it, f"Unsupported file type: {ext or '(none)'}"))
                continue
            if kind not in allowed_types:
                continue
            if (
                not args.force
                and kind == "zip"
                and it["name"].lower().endswith(".cbz")
                and _has_comicinfo(it["abs_path"])
            ):
                skipped_pkg += 1
                continue
            worklist.append((it, kind, sub_arcs))

        if args.limit > 0:
            worklist = worklist[: args.limit]

        kind_counts = Counter(k for _, k, _ in worklist)
        inv_note = (
            f" | Invalid/unsupported to quarantine: {len(unsupported_invalid):,}"
            if unsupported_invalid
            else ""
        )
        print(
            f"[*] Candidates to package: {len(worklist):,} "
            f"(skipped {skipped_pkg:,} already packaged) | Breakdown: {dict(kind_counts)}{inv_note}"
        )
        if not worklist and not unsupported_invalid:
            return

        # Load primary providers (skip book/enricher-only plugins during comic packaging)
        providers = [
            p
            for p in load_providers(paths, config)
            if not getattr(p, "is_enricher", False) and p.name not in ("epub", "pdf")
        ]
        stop_on_first = bool(config.get("providers", {}).get("stop_on_first_match", True))
        if stop_on_first:
            fast_providers = {"files_sqlite", "files_jsonl", "eh_sqlite"}
            providers.sort(key=lambda p: 0 if p.name in fast_providers else 1)

        need_fp = bool(config.get("providers", {}).get("compute_fingerprints", True)) and any(
            p.name in ("files_sqlite", "files_jsonl") for p in providers
        )
        disk_objs = []
        for idx, (it, _, _) in enumerate(worklist, 1):
            if need_fp:
                fp, sz = compute_fingerprint(it["abs_path"], it["is_dir"])
                if sz > 0:
                    it["size_bytes"] = sz
                if idx % 250 == 0 or idx == len(worklist):
                    print(f"    Fingerprinting {idx:,}/{len(worklist):,}...", end="\r", flush=True)
            else:
                fp = ""
                if it["is_dir"]:
                    it["size_bytes"] = get_path_size(it["abs_path"])
            disk_objs.append(
                DiskItem(
                    rel_path=it["rel_path"],
                    abs_path=it["abs_path"],
                    name=it["name"],
                    is_dir=it["is_dir"],
                    mtime_ns=it["mtime_ns"],
                    size_bytes=it["size_bytes"],
                    fingerprint=fp,
                    collision_gid=it["collision_gid"],
                    library_slug=comp_lib.slug if comp_lib else "completed",
                )
            )
        if need_fp:
            print()
        print("[*] Resolving metadata via configured providers...")
        meta_map = _resolve_metadata_batch(providers, config, disk_objs)

        if args.dry_run:
            matched_meta = sum(1 for it, _, _ in worklist if it["rel_path"] in meta_map)
            print(
                f"\n=== PACKAGE DRY-RUN ({len(worklist):,} items, {matched_meta:,} with metadata) ==="
            )
            for it, kind, sub_arcs in worklist[:25]:
                extra = f" ({len(sub_arcs)} sub-archives)" if sub_arcs else ""
                has_m = "meta" if it["rel_path"] in meta_map else "bare"
                print(f"  [{kind:<9} | {has_m}] {it['rel_path']}{extra}")
            if len(worklist) > 25:
                print(f"  ... and {len(worklist) - 25:,} more")
            for it, reason in unsupported_invalid[:25]:
                print(f"  [quarantine] {it['rel_path']} ({reason})")
            return

        local_conn = _open_local_db_rw(paths.local_db)
        stop_requested = False

        def _on_sig(_s: int, _f: Any) -> None:
            nonlocal stop_requested
            if not stop_requested:
                stop_requested = True
                print("\n[!] Interrupt received — finishing current file cleanly and exiting...")

        prev_int = signal.signal(signal.SIGINT, _on_sig)
        prev_term = signal.signal(signal.SIGTERM, _on_sig)

        scratch_root = (
            paths.scratch_dir if (paths.scratch_dir and os.path.isdir(paths.scratch_dir)) else None
        )
        stats: Counter[str] = Counter()

        try:
            for it, reason in unsupported_invalid:
                if stop_requested:
                    break
                try:
                    dst = quarantine_invalid_payload(
                        paths,
                        it["abs_path"],
                        it["rel_path"],
                        reason,
                        ledger_conn=lconn,
                        local_conn=local_conn,
                    )
                    pconn.execute("DELETE FROM package_jobs WHERE rel_path = ?;", (it["rel_path"],))
                    pconn.commit()
                    stats["quarantined"] += 1
                    print(f"  [QUARANTINED] {it['rel_path']} -> {dst} ({reason})")
                except OSError as exc:
                    stats["failed"] += 1
                    print(f"  [ERROR] Could not quarantine {it['rel_path']}: {exc}")

            for idx, (it, kind, sub_arcs) in enumerate(worklist, 1):
                if stop_requested:
                    break

                rel = it["rel_path"]
                abs_p = it["abs_path"]
                real_src = os.path.realpath(abs_p)
                rec = meta_map.get(rel, MetadataRecord(source="local"))
                stem = (
                    os.path.splitext(os.path.basename(real_src))[0]
                    if not it["is_dir"]
                    else os.path.basename(real_src)
                )
                print(f"[{idx:,}/{len(worklist):,}] ({kind}) {it['name'][:72]}")

                if invalid_action != "keep":
                    is_valid, inv_reason, _, _ = inspect_media_payload(abs_p)
                    if not is_valid:
                        if invalid_action == "quarantine":
                            dst = quarantine_invalid_payload(
                                paths,
                                abs_p,
                                rel,
                                inv_reason,
                                ledger_conn=lconn,
                                local_conn=local_conn,
                            )
                            pconn.execute("DELETE FROM package_jobs WHERE rel_path = ?;", (rel,))
                            pconn.commit()
                            stats["quarantined"] += 1
                            print(f"  [QUARANTINED] {rel} -> {dst} ({inv_reason})")
                        else:
                            stats["ignored"] += 1
                            print(f"  [IGNORED] {rel} ({inv_reason})")
                        continue

                # Ensure original identity is in ledger before any mutation
                rec_source = rec.source or "local"
                rec_hash = str(rec.extra.get("info_hash") or "").lower()
                upsert_ledger_record(
                    lconn,
                    {
                        "source": rec_source,
                        "source_id": rec.source_id,
                        "info_hash": rec_hash,
                        "orig_filename": it["name"],
                        "orig_size": it["size_bytes"],
                        "final_path": rel,
                        "packaged": 0,
                    },
                )
                lconn.commit()
                ledger_row_id = _find_ledger_row_id(
                    lconn,
                    rel,
                    source=rec_source,
                    source_id=rec.source_id,
                    info_hash=rec_hash,
                )

                try:
                    if kind == "dir_multi":
                        # Convert each sub-archive into a volume .cbz inside the same series folder
                        vol_count = len(sub_arcs)
                        for v_idx, sub_p in enumerate(sub_arcs, 1):
                            sub_real = os.path.realpath(sub_p)
                            sub_stem = os.path.splitext(os.path.basename(sub_real))[0]
                            sub_dst = os.path.join(os.path.dirname(sub_real), f"{sub_stem}.cbz")
                            if (
                                not args.force
                                and sub_real.lower().endswith(".cbz")
                                and _has_comicinfo(sub_real)
                            ):
                                continue
                            tmp_cbz = f"{sub_dst}.pandashelf.{os.getpid()}.tmp"
                            try:
                                if zipfile.is_zipfile(sub_real):
                                    vol_pages = _count_zip_media(sub_real)
                                    xml_b = build_comicinfo_xml(
                                        rec,
                                        fallback_title=stem,
                                        volume=str(v_idx),
                                        number=str(v_idx),
                                        count=vol_count,
                                        page_count_override=vol_pages,
                                    )
                                    _package_zip_file(
                                        sub_p,
                                        sub_real,
                                        sub_dst,
                                        tmp_cbz,
                                        xml_b,
                                        zip_mode=zip_mode,
                                        repack_comp=repack_comp,
                                        verify_crc=verify_crc,
                                        force=args.force,
                                    )
                                else:
                                    with tempfile.TemporaryDirectory(
                                        prefix="ps_pkg_", dir=scratch_root
                                    ) as td:
                                        ok_ex, err_ex = _extract_archive_to_dir(sub_real, td)
                                        if not ok_ex:
                                            raise RuntimeError(f"extract failed: {err_ex}")
                                        vol_pages = _count_dir_media(td)
                                        xml_b = build_comicinfo_xml(
                                            rec,
                                            fallback_title=stem,
                                            volume=str(v_idx),
                                            number=str(v_idx),
                                            count=vol_count,
                                            page_count_override=vol_pages,
                                        )
                                        _pack_dir_to_cbz(
                                            td, tmp_cbz, xml_b, compression=repack_comp
                                        )
                                    ok_v, err_v = _verify_cbz(tmp_cbz, check_crc=verify_crc)
                                    if not ok_v:
                                        raise RuntimeError(f"verify failed: {err_v}")
                                    _finalize_atomic_replace(
                                        sub_p, sub_real, tmp_cbz, sub_dst, is_orig_dir=False
                                    )
                            finally:
                                with contextlib.suppress(OSError):
                                    os.remove(tmp_cbz)

                        new_fp, _ = compute_fingerprint(abs_p, True)
                        _mark_ledger_packaged(
                            lconn,
                            row_id=ledger_row_id,
                            old_rel=rel,
                            new_rel=rel,
                            new_fp=new_fp,
                            package_format="cbz_series",
                        )
                        _sync_local_db_packaged_dir(local_conn, rel, new_fp)
                        pconn.execute("DELETE FROM package_jobs WHERE rel_path = ?;", (rel,))
                        pconn.commit()
                        stats["dir_multi"] += 1
                        continue

                    # Single-archive or flat-folder -> single .cbz
                    real_dst = os.path.join(os.path.dirname(real_src), f"{stem}.cbz")
                    tmp_cbz = f"{real_dst}.pandashelf.{os.getpid()}.tmp"

                    try:
                        if kind == "zip":
                            pg = _count_zip_media(real_src) or rec.page_count
                            xml_b = build_comicinfo_xml(
                                rec, fallback_title=stem, page_count_override=pg
                            )
                            new_logical = _package_zip_file(
                                abs_p,
                                real_src,
                                real_dst,
                                tmp_cbz,
                                xml_b,
                                zip_mode=zip_mode,
                                repack_comp=repack_comp,
                                verify_crc=verify_crc,
                                force=args.force,
                            )
                        else:
                            if kind == "archive":
                                with tempfile.TemporaryDirectory(
                                    prefix="ps_pkg_", dir=scratch_root
                                ) as td:
                                    ok_ex, err_ex = _extract_archive_to_dir(real_src, td)
                                    if not ok_ex:
                                        raise RuntimeError(f"extract failed: {err_ex}")
                                    pg = _count_dir_media(td) or rec.page_count
                                    xml_b = build_comicinfo_xml(
                                        rec, fallback_title=stem, page_count_override=pg
                                    )
                                    _pack_dir_to_cbz(td, tmp_cbz, xml_b, compression=repack_comp)
                            elif kind == "dir_flat":
                                pg = _count_dir_media(real_src) or rec.page_count
                                xml_b = build_comicinfo_xml(
                                    rec, fallback_title=stem, page_count_override=pg
                                )
                                _pack_dir_to_cbz(real_src, tmp_cbz, xml_b, compression=repack_comp)

                            ok_v, err_v = _verify_cbz(tmp_cbz, check_crc=verify_crc)
                            if not ok_v:
                                raise RuntimeError(f"verify failed: {err_v}")

                            new_logical = _finalize_atomic_replace(
                                abs_p, real_src, tmp_cbz, real_dst, is_orig_dir=it["is_dir"]
                            )
                        new_rel = make_library_rel_path(new_logical, paths, comp_lib)
                        new_fp, new_sz = compute_fingerprint(new_logical, False)
                        _mark_ledger_packaged(
                            lconn,
                            row_id=ledger_row_id,
                            old_rel=rel,
                            new_rel=new_rel,
                            new_fp=new_fp,
                            package_format="cbz",
                        )
                        _sync_local_db_packaged_file(
                            local_conn, rel, new_rel, new_logical, new_fp, new_sz
                        )
                        pconn.execute("DELETE FROM package_jobs WHERE rel_path = ?;", (rel,))
                        pconn.commit()
                        stats[kind] += 1
                        if args.verbose:
                            print(f"    -> {new_rel} ({fmt_bytes(new_sz)})")
                    finally:
                        with contextlib.suppress(OSError):
                            os.remove(tmp_cbz)

                except Exception as exc:
                    stats["failed"] += 1
                    print(f"  [ERROR] {rel}: {exc}")
                    pconn.execute(
                        """
                        INSERT OR REPLACE INTO package_jobs (rel_path, real_path, stage, tmp_path, error, updated_at)
                        VALUES (?, ?, 'failed', '', ?, ?);
                        """,
                        (rel, real_src, str(exc), int(time.time())),
                    )
                    pconn.commit()
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)

        print("\n=== PACKAGE SUMMARY ===")
        for k, v in stats.most_common():
            print(f"  {k:<14}: {v:,}")
    finally:
        if local_conn is not None:
            local_conn.close()
        lconn.close()
        pconn.close()
