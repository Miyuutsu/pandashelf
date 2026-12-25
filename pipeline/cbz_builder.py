"""ComicInfo.xml builder, archive extraction, CBZ repacking/verification, and atomic file replacement."""

import contextlib
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from typing import Any

from core.archives import _FastZipHandle
from core.config import ARCHIVE_EXTS, IMAGE_EXTS, VIDEO_EXTS, ZIP_EXTS
from core.providers import MetadataRecord
from core.utils import natural_path_key

ALL_ARCHIVE_EXTS = ZIP_EXTS | ARCHIVE_EXTS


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


def has_comicinfo(zip_path: str) -> bool:
    with contextlib.suppress(Exception), zipfile.ZipFile(zip_path, "r") as zf:
        for nm in zf.namelist():
            if nm.replace("\\", "/").rsplit("/", 1)[-1].lower() == "comicinfo.xml":
                return True
    return False


def count_zip_media(zip_path: str) -> int:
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


def count_dir_media(src_dir: str) -> int:
    count = 0
    for _, _, files in os.walk(src_dir):
        for fn in files:
            if fn.startswith(".") or fn.lower() == "comicinfo.xml":
                continue
            if os.path.splitext(fn)[1].lower() in (IMAGE_EXTS | VIDEO_EXTS):
                count += 1
    return count


def classify_item(abs_path: str, is_dir: bool) -> tuple[str, list[str]]:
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
            if os.path.splitext(fn)[1].lower() in ALL_ARCHIVE_EXTS:
                sub_archives.append(os.path.join(root, fn))
    sub_archives.sort(key=natural_path_key)
    if sub_archives:
        return "dir_multi", sub_archives
    return "dir_flat", []


def _safe_zip_dt(dt: tuple[int, int, int, int, int, int]) -> tuple[int, int, int, int, int, int]:
    return dt if dt and dt[0] >= 1980 else (1980, 1, 1, 0, 0, 0)


def _has_legacy_non_ascii_names(zip_path: str) -> bool:
    """True if any ZIP entry has non-ASCII characters without the UTF-8 flag (0x800)."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        return any(
            (zi.flag_bits & 0x800) == 0 and not zi.filename.isascii() for zi in zf.infolist()
        )


def repack_zip(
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


def verify_cbz(cbz_path: str, *, check_crc: bool = True) -> tuple[bool, str]:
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


def extract_archive_to_dir(archive_path: str, dest_dir: str) -> tuple[bool, str]:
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
        with os.scandir(dest_dir) as it:
            existing = list(it)
        for entry in existing:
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


def pack_dir_to_cbz(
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
        ok_v, err_v = verify_cbz(src_real, check_crc=False)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
    except Exception:
        with contextlib.suppress(OSError), open(src_real, "r+b") as f:
            f.seek(start_dir)
            f.write(saved_tail)
            f.truncate(orig_size)
        raise


def check_replace_target(orig_path: str, real_src: str, real_dst: str) -> tuple[bool, str]:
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


def finalize_inplace_rename(orig_path: str, real_src: str, real_dst: str) -> str:
    """Renames real_src -> real_dst in place and updates symlink if orig_path was a symlink."""
    same_target, new_link = check_replace_target(orig_path, real_src, real_dst)
    if not same_target:
        os.rename(real_src, real_dst)

    if os.path.islink(orig_path):
        if new_link != orig_path:
            os.symlink(real_dst, new_link)
            os.remove(orig_path)
            return new_link
        return orig_path

    return os.path.join(os.path.dirname(orig_path), os.path.basename(real_dst))


def finalize_atomic_replace(
    orig_path: str, real_src: str, tmp_cbz: str, real_dst: str, *, is_orig_dir: bool
) -> str:
    """
    Atomically moves tmp_cbz -> real_dst, removes original if path changed,
    and updates individual file symlink if orig_path itself was a symlink.
    Returns the new logical path.
    """
    same_target, new_link = check_replace_target(orig_path, real_src, real_dst)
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


def package_zip_file(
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
    check_replace_target(orig_path, real_src, real_dst)

    if zip_mode == "repack" or _has_legacy_non_ascii_names(real_src):
        repack_zip(real_src, tmp_cbz, xml_bytes, compression=repack_comp)
        ok_v, err_v = verify_cbz(tmp_cbz, check_crc=verify_crc)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
        return finalize_atomic_replace(orig_path, real_src, tmp_cbz, real_dst, is_orig_dir=False)

    if not has_comicinfo(real_src):
        _append_comicinfo_inplace(real_src, xml_bytes)
        return finalize_inplace_rename(orig_path, real_src, real_dst)
    if not force:
        ok_v, err_v = verify_cbz(real_src, check_crc=False)
        if not ok_v:
            raise RuntimeError(f"verify failed: {err_v}")
        return finalize_inplace_rename(orig_path, real_src, real_dst)

    # Force-replace existing ComicInfo.xml via staged rewrite
    _stage_zip_replace_xml(real_src, tmp_cbz, xml_bytes)
    ok_v, err_v = verify_cbz(tmp_cbz, check_crc=verify_crc)
    if not ok_v:
        raise RuntimeError(f"verify failed: {err_v}")
    return finalize_atomic_replace(orig_path, real_src, tmp_cbz, real_dst, is_orig_dir=False)
