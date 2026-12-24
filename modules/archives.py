"""Read-only random-access reader for folders, ZIP/CBZ, RAR/CBR, 7Z/CB7, PDF, and nested archives."""

import contextlib
import importlib.util
import io
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import zipfile
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from modules.config import ARCHIVE_EXTS, EPUB_EXTS, IMAGE_EXTS, PDF_EXTS, VIDEO_EXTS, ZIP_EXTS
from modules.ebooks import read_pdf_metadata, render_pdf_page_bytes
from modules.utils import clean_archive_basename, natural_path_key

BSDTAR_GLOB_RE = re.compile(r"([\\\[\]\*\?])")
_LOCAL_HDR_SIG = b"PK\x03\x04"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_CRITICAL_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND"}
_PNG_KEEP_CHUNKS = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND", b"acTL", b"fcTL", b"fdAT"}


@dataclass(frozen=True)
class _ZipEntryMeta:
    header_offset: int
    compress_type: int
    compress_size: int
    flag_bits: int


class _FastZipHandle:
    """Caches ZIP central-directory offsets once and serves concurrent os.pread() reads safely."""

    def __init__(self, path: str, infos: list[zipfile.ZipInfo] | None = None):
        self.path = os.path.abspath(path)
        self._entries: dict[str, _ZipEntryMeta] = {}
        self._fd: int | None = None
        self._state_lock = threading.Lock()
        self._active_reads = 0
        self._fallback_lock = threading.Lock()
        self._fallback_zf: zipfile.ZipFile | None = None
        self._closed = False
        self._load_index(infos)

    def _load_index(self, infos: list[zipfile.ZipInfo] | None = None) -> None:
        if infos is None:
            with zipfile.ZipFile(self.path, "r") as zf:
                infos = zf.infolist()
        for zi in infos:
            if zi.is_dir():
                continue
            self._entries[zi.filename] = _ZipEntryMeta(
                header_offset=zi.header_offset,
                compress_type=zi.compress_type,
                compress_size=zi.compress_size,
                flag_bits=zi.flag_bits,
            )
        if hasattr(os, "pread"):
            self._fd = os.open(self.path, os.O_RDONLY)

    def read(self, member: str) -> bytes:
        meta = self._entries.get(member)
        with self._state_lock:
            if self._closed:
                return b""
            fd = self._fd
            if (
                meta is None
                or fd is None
                or (meta.flag_bits & 0x1)
                or meta.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                fd = None
            else:
                self._active_reads += 1

        if fd is None:
            return self._read_fallback(member)

        try:
            hdr = os.pread(fd, 30, meta.header_offset)
            if len(hdr) < 30 or hdr[0:4] != _LOCAL_HDR_SIG:
                return self._read_fallback(member)
            fname_len, extra_len = struct.unpack_from("<2H", hdr, 26)
            data_offset = meta.header_offset + 30 + fname_len + extra_len
            raw = os.pread(fd, meta.compress_size, data_offset)
            if len(raw) != meta.compress_size:
                return self._read_fallback(member)
            if meta.compress_type == zipfile.ZIP_STORED:
                return raw
            return zlib.decompress(raw, -15)
        except Exception:
            return self._read_fallback(member)
        finally:
            fd_to_close: int | None = None
            with self._state_lock:
                self._active_reads -= 1
                if self._closed and self._active_reads == 0 and self._fd is not None:
                    fd_to_close = self._fd
                    self._fd = None
            if fd_to_close is not None:
                with contextlib.suppress(OSError):
                    os.close(fd_to_close)

    def _read_fallback(self, member: str) -> bytes:
        with self._fallback_lock:
            if self._closed:
                return b""
            if self._fallback_zf is None:
                self._fallback_zf = zipfile.ZipFile(self.path, "r")
            try:
                return self._fallback_zf.read(member)
            except Exception:
                return b""

    def close(self) -> None:
        fd_to_close: int | None = None
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            if self._active_reads == 0 and self._fd is not None:
                fd_to_close = self._fd
                self._fd = None
        with self._fallback_lock:
            if self._fallback_zf is not None:
                with contextlib.suppress(Exception):
                    self._fallback_zf.close()
                self._fallback_zf = None
        if fd_to_close is not None:
            with contextlib.suppress(OSError):
                os.close(fd_to_close)


def _candidate_archive_tools(ext: str) -> list[str]:
    order = (
        ("unrar", "bsdtar", "7z", "7zz")
        if ext in (".rar", ".cbr")
        else ("7z", "7zz", "bsdtar", "unrar")
    )
    return [t for t in order if shutil.which(t)]


def _list_cli_archive_with_fallback(path: str, ext: str) -> tuple[str | None, list[str], str]:
    """Tries installed archive tools in order. Returns (tool_name, entry_names, error_msg)."""
    abs_path = os.path.abspath(path)
    tools = _candidate_archive_tools(ext)
    if not tools:
        return (
            None,
            [],
            f"No archive tool found for {ext} (install 7zip, unrar, or libarchive/bsdtar).",
        )

    errors: list[str] = []
    for tool in tools:
        try:
            names: list[str] = []
            if tool in ("7z", "7zz"):
                proc = subprocess.run(
                    [tool, "l", "-slt", "-ba", abs_path],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
                    errors.append(f"{tool}: {err[-1] if err else f'exit {proc.returncode}'}")
                    continue
                cur_path: str | None = None
                is_folder = False
                for raw_line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    if raw_line.startswith("Path = "):
                        cur_path = raw_line[7:]
                        is_folder = False
                    elif raw_line.startswith("Folder = "):
                        is_folder = raw_line[9:].strip() == "+"
                    elif raw_line.startswith("Attributes = ") and raw_line[13:].strip().startswith(
                        "D"
                    ):
                        is_folder = True
                    elif raw_line.strip() == "":
                        if cur_path and not is_folder:
                            names.append(cur_path)
                        cur_path = None
                if cur_path and not is_folder:
                    names.append(cur_path)

            elif tool == "unrar":
                proc = subprocess.run(
                    ["unrar", "vb", "-idq", abs_path],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
                    errors.append(f"unrar: {err[-1] if err else f'exit {proc.returncode}'}")
                    continue
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    if line and not line.endswith(("/", "\\")):
                        names.append(line)

            elif tool == "bsdtar":
                proc = subprocess.run(
                    ["bsdtar", "-tf", abs_path],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
                    errors.append(f"bsdtar: {err[-1] if err else f'exit {proc.returncode}'}")
                    continue
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    if line and not line.endswith(("/", "\\")):
                        names.append(line)

            if names:
                return tool, names, ""
            errors.append(f"{tool}: empty listing")
        except Exception as exc:
            errors.append(f"{tool}: {exc}")

    return None, [], "Failed to list archive:\n" + "\n".join(errors)


def _read_cli_archive_entry(path: str, entry: str, tool: str) -> bytes:
    abs_path = os.path.abspath(path)
    if tool in ("7z", "7zz"):
        cmd = [tool, "e", "-so", "-bd", "-y", abs_path, "--", entry]
    elif tool == "unrar":
        cmd = ["unrar", "p", "-inul", "-idq", "--", abs_path, entry]
    elif tool == "bsdtar":
        escaped = BSDTAR_GLOB_RE.sub(r"\\\1", entry)
        cmd = ["bsdtar", "-xOf", abs_path, "--", escaped]
    else:
        return b""
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=False
    )
    return proc.stdout if proc.returncode == 0 else b""


def _read_qimage_buffer(
    data: bytes, ext: str = "", max_size: tuple[int, int] | None = None
) -> tuple[Any, bool]:
    from modules.qt_compat import QtCore, QtGui

    ba = QtCore.QByteArray(data)
    buf = QtCore.QBuffer(ba)
    buf.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
    reader = QtGui.QImageReader(buf)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    fmt = bytes(reader.format()).lower()
    is_anim = (fmt == b"gif" or (not fmt and ext == ".gif")) or (
        reader.supportsAnimation() and reader.imageCount() != 1
    )
    if max_size is not None:
        sz = reader.size()
        if sz.isValid() and sz.width() > 0 and sz.height() > 0:
            limit = max(max_size[0], max_size[1])
            if sz.width() > limit or sz.height() > limit:
                reader.setScaledSize(
                    sz.scaled(limit, limit, QtCore.Qt.AspectRatioMode.KeepAspectRatio)
                )
    img = reader.read()
    buf.close()
    return img, is_anim


def _sanitize_png_chunks(data: bytes) -> bytes | None:
    """Strips non-essential / non-standard PNG chunks (e.g. invalid 'tinf') in memory."""
    if not data.startswith(_PNG_SIG):
        return None
    out = bytearray(_PNG_SIG)
    pos = 8
    n = len(data)
    dropped = False
    while pos + 8 <= n:
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        end = pos + 12 + length
        if end > n:
            return None
        if ctype in _PNG_KEEP_CHUNKS:
            out.extend(data[pos:end])
            if ctype == b"IEND":
                break
        else:
            dropped = True
        pos = end
    return bytes(out) if (dropped or len(out) != n) else None


def _decode_image_via_ffmpeg(data: bytes, max_size: tuple[int, int] | None = None) -> Any:
    from modules.qt_compat import QtGui

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not data:
        return QtGui.QImage()
    with contextlib.suppress(Exception):
        proc = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "pipe:1",
            ],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            img, _ = _read_qimage_buffer(proc.stdout, max_size=max_size)
            return img
    return QtGui.QImage()


def _is_valid_png_chunk_type(ctype: bytes) -> bool:
    if len(ctype) != 4 or not (65 <= ctype[2] <= 90):
        return False
    if not all((65 <= b <= 90) or (97 <= b <= 122) for b in ctype):
        return False
    return ctype[0] > 90 or ctype in _PNG_CRITICAL_CHUNKS


def _strip_invalid_png_chunks(data: bytes) -> bytes | None:
    """Pre-strips spec-invalid PNG chunk types (e.g. 'tinf') before libpng sees them."""
    if not data.startswith(_PNG_SIG):
        return None
    pos = 8
    n = len(data)
    out: bytearray | None = None
    while pos + 8 <= n:
        length, ctype = struct.unpack_from(">I4s", data, pos)
        end = pos + 12 + length
        if end > n:
            return None
        if _is_valid_png_chunk_type(ctype):
            if out is not None:
                out.extend(data[pos:end])
            if ctype == b"IEND":
                break
        elif out is None:
            out = bytearray(data[:pos])
        pos = end
    return bytes(out) if out is not None else None


def transcode_psd_to_jpeg_bytes(
    data: bytes, max_size: tuple[int, int] | None = (3200, 3200)
) -> bytes:
    """Converts a PSD composite image to browser- and Qt-friendly JPEG bytes via Pillow/ffmpeg."""
    if not data:
        return b""
    with contextlib.suppress(Exception):
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as im:
            transposed = ImageOps.exif_transpose(im)
            if transposed.mode in ("RGBA", "LA") or (
                transposed.mode == "P" and "transparency" in transposed.info
            ):
                rgba = transposed.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                rgb = bg
            elif transposed.mode != "RGB":
                rgb = transposed.convert("RGB")
            else:
                rgb = transposed.copy()
            if max_size is not None and (rgb.width > max_size[0] or rgb.height > max_size[1]):
                rgb.thumbnail(max_size, Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=90)
            return out.getvalue()

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        with contextlib.suppress(Exception):
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "3",
                    "pipe:1",
                ],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
    return b""


def _decode_image_bytes(
    data: bytes, ext: str, max_size: tuple[int, int] | None = None
) -> tuple[Any, bool]:
    """Returns (QImage, is_animated). Optionally downscales during decode."""
    from modules.qt_compat import QtGui

    if not data:
        return QtGui.QImage(), False

    src_data = data
    if data.startswith(_PNG_SIG):
        precleaned = _strip_invalid_png_chunks(data)
        if precleaned is not None:
            src_data = precleaned

    img, is_anim = _read_qimage_buffer(src_data, ext=ext, max_size=max_size)
    if not img.isNull():
        return img, is_anim

    if ext == ".psd" or data.startswith(b"8BPS"):
        jpg = transcode_psd_to_jpeg_bytes(data, max_size=max_size)
        if jpg:
            img, _ = _read_qimage_buffer(jpg, ext=".jpg", max_size=max_size)
            if not img.isNull():
                return img, False

    if src_data.startswith(_PNG_SIG):
        cleaned = _sanitize_png_chunks(src_data)
        if cleaned:
            img, is_anim = _read_qimage_buffer(cleaned, ext=ext, max_size=max_size)
            if not img.isNull():
                return img, is_anim

    fb_img = _decode_image_via_ffmpeg(data, max_size=max_size)
    return fb_img, is_anim


def extract_video_frame_bytes(video_path: str) -> bytes:
    """Extracts a single PNG preview frame from a video file via ffmpeg (headless)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not os.path.isfile(video_path):
        return b""
    for seek in ("1", "0"):
        try:
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    seek,
                    "-i",
                    video_path,
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except Exception:
            break
    return b""


def _extract_video_preview_frame(video_path: str) -> Any:
    from modules.qt_compat import QtGui

    raw = extract_video_frame_bytes(video_path)
    if raw:
        img = QtGui.QImage()
        if img.loadFromData(raw):
            return img
    return QtGui.QImage()


class GallerySource:
    """
    Read-only random-access reader for:
      - Folders (recursing subdirectories and nested archives)
      - .zip/.cbz (cached central directory + lock-free os.pread reads)
      - .rar/.cbr/.7z/.cb7 (multi-tool fallback: unrar / bsdtar / 7z)
      - .pdf (rendered per page via pypdfium2 when installed)
      - Single image/video files
    """

    def __init__(self, abs_path: str):
        self.abs_path = os.path.abspath(abs_path)
        self.entries: list[dict[str, Any]] = []
        self.error = ""
        self._lock = threading.Lock()
        self._closed = False
        self._fast_zip: _FastZipHandle | None = None
        self._sub_zips: OrderedDict[str, _FastZipHandle] = OrderedDict()
        self._max_sub_zips = 8
        self._last_nested_zip: tuple[str, zipfile.ZipFile] | None = None
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._extracted_map: dict[int, str] = {}

        self._open()

    def _get_sub_zip(self, arch: str) -> _FastZipHandle | None:
        with self._lock:
            if self._closed:
                return None
            handle = self._sub_zips.get(arch)
            if handle is not None:
                self._sub_zips.move_to_end(arch)
                return handle
            handle = _FastZipHandle(arch)
            self._sub_zips[arch] = handle
            while len(self._sub_zips) > self._max_sub_zips:
                _, evicted = self._sub_zips.popitem(last=False)
                evicted.close()
            return handle

    def _open(self) -> None:
        if not os.path.exists(self.abs_path):
            self.error = f"Path does not exist:\n{self.abs_path}"
            return

        if os.path.isdir(self.abs_path):
            self._open_dir()
            return

        ext = os.path.splitext(self.abs_path)[1].lower()
        if ext in PDF_EXTS:
            self._open_pdf()
            return

        if ext in ZIP_EXTS or zipfile.is_zipfile(self.abs_path):
            if zipfile.is_zipfile(self.abs_path):
                self._open_zip()
                return
            self._open_cli_archive(ext)
            return

        if ext in ARCHIVE_EXTS:
            self._open_cli_archive(ext)
            return

        if ext in IMAGE_EXTS or ext in VIDEO_EXTS:
            self.entries.append(
                {
                    "src": "file",
                    "path": self.abs_path,
                    "display": os.path.basename(self.abs_path),
                    "ext": ext,
                    "is_video": ext in VIDEO_EXTS,
                }
            )
            return

        self.error = f"Unsupported file type: {ext or '(none)'}"

    def _open_pdf(self) -> None:
        if importlib.util.find_spec("pypdfium2") is None:
            self.error = (
                "PDF viewing requires pypdfium2.\n"
                "Install it with: uv sync --extra server  (or: uv sync --all-extras)"
            )
            return
        meta = read_pdf_metadata(self.abs_path)
        page_count = int(meta.get("page_count") or 0)
        if page_count <= 0:
            self.error = f"Failed to read PDF or PDF has no pages:\n{self.abs_path}"
            return
        self.entries = [
            {
                "src": "pdf",
                "page_index": idx,
                "display": f"Page {idx + 1}",
                "ext": ".jpg",
                "is_video": False,
            }
            for idx in range(page_count)
        ]

    def _open_dir(self) -> None:
        raw: list[dict[str, Any]] = []
        visited_dirs: set[tuple[int, int]] = set()
        for root, dirs, files in os.walk(self.abs_path, followlinks=True):
            try:
                st = os.stat(root)
                dir_id = (st.st_dev, st.st_ino)
                if dir_id in visited_dirs:
                    dirs[:] = []
                    continue
                visited_dirs.add(dir_id)
            except OSError:
                dirs[:] = []
                continue
            for fn in files:
                if fn.startswith(".") or fn.endswith(".aria2"):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, self.abs_path)
                ext = os.path.splitext(fn)[1].lower()

                if ext in IMAGE_EXTS or ext in VIDEO_EXTS:
                    raw.append(
                        {
                            "src": "file",
                            "path": full,
                            "display": rel,
                            "ext": ext,
                            "is_video": ext in VIDEO_EXTS,
                        }
                    )
                elif ext in ZIP_EXTS or (ext in ARCHIVE_EXTS and zipfile.is_zipfile(full)):
                    with contextlib.suppress(Exception), zipfile.ZipFile(full, "r") as zf:
                        for zi in zf.infolist():
                            if zi.is_dir() or "__MACOSX" in zi.filename:
                                continue
                            bn = clean_archive_basename(zi.filename)
                            if not bn or bn.startswith("."):
                                continue
                            fext = os.path.splitext(bn)[1].lower()
                            if fext in IMAGE_EXTS or fext in VIDEO_EXTS:
                                raw.append(
                                    {
                                        "src": "sub_zip",
                                        "archive": full,
                                        "member": zi.filename,
                                        "size": zi.file_size,
                                        "display": f"{rel}/{zi.filename}",
                                        "ext": fext,
                                        "is_video": fext in VIDEO_EXTS,
                                    }
                                )
                elif ext in ARCHIVE_EXTS:
                    tool, names, _ = _list_cli_archive_with_fallback(full, ext)
                    if tool and names:
                        for nm in names:
                            if "__MACOSX" in nm:
                                continue
                            bn = clean_archive_basename(nm)
                            if not bn or bn.startswith("."):
                                continue
                            fext = os.path.splitext(bn)[1].lower()
                            if fext in IMAGE_EXTS or fext in VIDEO_EXTS:
                                raw.append(
                                    {
                                        "src": "sub_cli",
                                        "archive": full,
                                        "tool": tool,
                                        "member": nm,
                                        "display": f"{rel}/{nm}",
                                        "ext": fext,
                                        "is_video": fext in VIDEO_EXTS,
                                    }
                                )

        raw.sort(key=lambda e: natural_path_key(e["display"]))
        self.entries = raw

    def _open_zip(self) -> None:
        raw: list[dict[str, Any]] = []
        nested_zips: list[zipfile.ZipInfo] = []
        try:
            with zipfile.ZipFile(self.abs_path, "r") as zf:
                infos = zf.infolist()
                for zi in infos:
                    if zi.is_dir() or "__MACOSX" in zi.filename:
                        continue
                    bn = clean_archive_basename(zi.filename)
                    if not bn or bn.startswith("."):
                        continue
                    fext = os.path.splitext(bn)[1].lower()
                    if fext in IMAGE_EXTS or fext in VIDEO_EXTS:
                        raw.append(
                            {
                                "src": "zip",
                                "member": zi.filename,
                                "size": zi.file_size,
                                "display": zi.filename,
                                "ext": fext,
                                "is_video": fext in VIDEO_EXTS,
                            }
                        )
                    elif fext in ZIP_EXTS and zi.file_size <= 512 * 1024 * 1024:
                        nested_zips.append(zi)

                for nzi in nested_zips:
                    with contextlib.suppress(Exception):
                        data = zf.read(nzi)
                        with zipfile.ZipFile(io.BytesIO(data), "r") as nzf:
                            for inner in nzf.infolist():
                                if inner.is_dir() or "__MACOSX" in inner.filename:
                                    continue
                                ibn = clean_archive_basename(inner.filename)
                                if not ibn or ibn.startswith("."):
                                    continue
                                ifext = os.path.splitext(ibn)[1].lower()
                                if ifext in IMAGE_EXTS or ifext in VIDEO_EXTS:
                                    raw.append(
                                        {
                                            "src": "nested_zip",
                                            "outer_member": nzi.filename,
                                            "inner_member": inner.filename,
                                            "size": inner.file_size,
                                            "display": f"{nzi.filename}/{inner.filename}",
                                            "ext": ifext,
                                            "is_video": ifext in VIDEO_EXTS,
                                        }
                                    )
            self._fast_zip = _FastZipHandle(self.abs_path, infos=infos)
        except Exception as exc:
            self.error = f"Failed to open ZIP archive:\n{exc}"
            return

        raw.sort(key=lambda e: natural_path_key(e["display"]))
        self.entries = raw

    def _open_cli_archive(self, ext: str) -> None:
        tool, all_names, err = _list_cli_archive_with_fallback(self.abs_path, ext)
        if not tool:
            self.error = err
            return

        raw: list[dict[str, Any]] = []
        for nm in all_names:
            if "__MACOSX" in nm:
                continue
            bn = clean_archive_basename(nm)
            if not bn or bn.startswith("."):
                continue
            fext = os.path.splitext(bn)[1].lower()
            if fext in IMAGE_EXTS or fext in VIDEO_EXTS:
                raw.append(
                    {
                        "src": "cli",
                        "archive": self.abs_path,
                        "tool": tool,
                        "member": nm,
                        "display": nm,
                        "ext": fext,
                        "is_video": fext in VIDEO_EXTS,
                    }
                )

        raw.sort(key=lambda e: natural_path_key(e["display"]))
        self.entries = raw

    def page_count(self) -> int:
        return len(self.entries)

    def read_raw_bytes(self, index: int) -> bytes:
        if self._closed or not (0 <= index < len(self.entries)):
            return b""
        ent = self.entries[index]
        src = ent["src"]

        if src == "pdf":
            return render_pdf_page_bytes(
                self.abs_path,
                page_index=int(ent["page_index"]),
                max_size=(2000, 2800),
                fmt="JPEG",
            )

        if src == "file":
            try:
                with open(ent["path"], "rb") as f:
                    return f.read()
            except OSError:
                return b""

        if src == "zip":
            try:
                return self._fast_zip.read(ent["member"]) if self._fast_zip is not None else b""
            except Exception:
                return b""

        if src in ("cli", "sub_cli"):
            try:
                return _read_cli_archive_entry(ent["archive"], ent["member"], ent["tool"])
            except Exception:
                return b""

        if src == "sub_zip":
            try:
                handle = self._get_sub_zip(ent["archive"])
                return handle.read(ent["member"]) if handle is not None else b""
            except Exception:
                return b""

        with self._lock:
            if self._closed:
                return b""
            if src == "nested_zip":
                okey = ent["outer_member"]
                try:
                    if self._last_nested_zip and self._last_nested_zip[0] == okey:
                        nzf = self._last_nested_zip[1]
                    else:
                        if self._last_nested_zip:
                            with contextlib.suppress(Exception):
                                self._last_nested_zip[1].close()
                        raw_inner = self._fast_zip.read(okey) if self._fast_zip is not None else b""
                        if not raw_inner:
                            with zipfile.ZipFile(self.abs_path, "r") as outer_zf:
                                raw_inner = outer_zf.read(okey)
                        nzf = zipfile.ZipFile(io.BytesIO(raw_inner), "r")
                        self._last_nested_zip = (okey, nzf)
                    return nzf.read(ent["inner_member"])
                except Exception:
                    return b""

        return b""

    def materialize_for_external(self, index: int) -> str:
        if not (0 <= index < len(self.entries)):
            return ""
        ent = self.entries[index]
        if ent["src"] == "file":
            return ent["path"]
        with self._lock:
            if self._closed:
                return ""
            if index in self._extracted_map and os.path.isfile(self._extracted_map[index]):
                return self._extracted_map[index]
            if self._temp_dir is None:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="pandashelf_")
            bn = clean_archive_basename(ent["display"])
            safe_bn = re.sub(r"[^A-Za-z0-9._-]", "_", bn) or f"page_{index}{ent['ext']}"
            if not os.path.splitext(safe_bn)[1]:
                safe_bn += ent["ext"]
            out_path = os.path.join(self._temp_dir.name, f"{index:05d}_{safe_bn}")
        data = self.read_raw_bytes(index)
        if not data:
            return ""
        tmp_path = f"{out_path}.tmp.{threading.get_ident()}"
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            os.replace(tmp_path, out_path)
            with self._lock:
                self._extracted_map[index] = out_path
            return out_path
        except OSError:
            with contextlib.suppress(OSError):
                os.remove(tmp_path)
            return ""

    def load_page(self, index: int, max_size: tuple[int, int] | None = None) -> dict[str, Any]:
        from modules.qt_compat import QtGui

        if not (0 <= index < len(self.entries)):
            return {"image": QtGui.QImage(), "kind": "image", "display": "", "index": index}
        ent = self.entries[index]
        if ent["src"] == "pdf":
            data = render_pdf_page_bytes(
                self.abs_path,
                page_index=int(ent["page_index"]),
                max_size=max_size or (2000, 2800),
                fmt="JPEG",
            )
            img, _ = _decode_image_bytes(data, ".jpg", max_size=max_size)
            return {
                "image": img,
                "kind": "image",
                "display": ent["display"],
                "index": index,
            }
        if ent["is_video"]:
            preview = QtGui.QImage()
            if ent["src"] == "file":
                preview = _extract_video_preview_frame(ent["path"])
            else:
                size_ok = ent.get("size", 0) <= 250 * 1024 * 1024
                if size_ok and shutil.which("ffmpeg"):
                    tmp_p = self.materialize_for_external(index)
                    if tmp_p:
                        preview = _extract_video_preview_frame(tmp_p)
            return {"image": preview, "kind": "video", "display": ent["display"], "index": index}

        data = self.read_raw_bytes(index)
        img, is_anim = _decode_image_bytes(data, ent["ext"], max_size=max_size)
        return {
            "image": img,
            "kind": "animated" if is_anim else "image",
            "display": ent["display"],
            "index": index,
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._fast_zip is not None:
                self._fast_zip.close()
                self._fast_zip = None
            for handle in self._sub_zips.values():
                handle.close()
            self._sub_zips.clear()
            if self._last_nested_zip:
                with contextlib.suppress(Exception):
                    self._last_nested_zip[1].close()
                self._last_nested_zip = None
            if self._temp_dir is not None:
                with contextlib.suppress(Exception):
                    self._temp_dir.cleanup()
                self._temp_dir = None


def inspect_media_payload(abs_path: str) -> tuple[bool, str, int, bool]:
    """
    Lightweight payload validation and format inspection.
    Returns (is_valid, reason, page_count, has_psd).
    Never flags missing/unreadable mount paths or unavailable optional tools as invalid.
    """
    if not os.path.exists(abs_path):
        return True, "", 0, False

    if not os.path.isdir(abs_path):
        try:
            if os.path.getsize(abs_path) == 0:
                return False, "zero-byte file", 0, False
        except OSError:
            return True, "", 0, False

        ext = os.path.splitext(abs_path)[1].lower()
        if ext in EPUB_EXTS:
            return (
                (True, "", 0, False)
                if zipfile.is_zipfile(abs_path)
                else (False, "invalid epub archive", 0, False)
            )
        if ext in PDF_EXTS:
            try:
                with open(abs_path, "rb") as f:
                    head = f.read(1024)
            except OSError:
                return True, "", 0, False
            return (
                (True, "", 0, False)
                if b"%PDF-" in head
                else (False, "invalid pdf header", 0, False)
            )

    src = GallerySource(abs_path)
    try:
        if src.error:
            if src.error.startswith(
                (
                    "Path does not exist:",
                    "No archive tool found",
                    "PDF viewing requires pypdfium2.",
                )
            ):
                return True, "", 0, False
            return False, src.error.splitlines()[0], 0, False
        pcount = src.page_count()
        if pcount <= 0:
            return False, "no viewable image or video entries", 0, False
        has_psd = any(e.get("ext") == ".psd" for e in src.entries)
        return True, "", pcount, has_psd
    finally:
        src.close()
