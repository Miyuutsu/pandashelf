"""Headless Pillow-backed cover thumbnail generator for galleries, EPUBs, and PDFs."""

import concurrent.futures
import contextlib
import hashlib
import io
import multiprocessing
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator

from PIL import Image, ImageOps

from modules.archives import (
    _PNG_SIG,
    GallerySource,
    _sanitize_png_chunks,
    _strip_invalid_png_chunks,
    extract_video_frame_bytes,
)
from modules.config import EPUB_EXTS, PDF_EXTS, AppPaths, LibraryConfig, resolve_library_path
from modules.database import init_local_db
from modules.ebooks import extract_epub_cover_bytes, render_pdf_page_bytes

THUMB_MAX_SIZE = (360, 480)

_INFLIGHT_GUARD = threading.Lock()
_INFLIGHT_LOCKS: dict[str, tuple[threading.Lock, int]] = {}


@contextlib.contextmanager
def _thumb_path_lock(cache_path: str) -> Iterator[None]:
    with _INFLIGHT_GUARD:
        lock, refs = _INFLIGHT_LOCKS.get(cache_path, (threading.Lock(), 0))
        _INFLIGHT_LOCKS[cache_path] = (lock, refs + 1)
    try:
        with lock:
            yield
    finally:
        with _INFLIGHT_GUARD:
            cur = _INFLIGHT_LOCKS.get(cache_path)
            if cur is not None:
                lk, rc = cur
                if rc <= 1:
                    _INFLIGHT_LOCKS.pop(cache_path, None)
                else:
                    _INFLIGHT_LOCKS[cache_path] = (lk, rc - 1)


def get_thumb_cache_path(thumb_cache_dir: str, rel_path: str) -> str:
    h = hashlib.sha1(rel_path.encode("utf-8", errors="replace")).hexdigest()
    return os.path.join(thumb_cache_dir, h[:2], f"{h}.jpg")


def _open_pil_bytes(data: bytes) -> Image.Image | None:
    if not data:
        return None
    with contextlib.suppress(Exception), Image.open(io.BytesIO(data)) as im:
        transposed = ImageOps.exif_transpose(im)
        transposed.load()
        if transposed is im:
            return im.copy()
        return transposed
    return None


def _decode_pil_with_fallbacks(data: bytes) -> Image.Image | None:
    if not data:
        return None

    src_data = data
    if data.startswith(_PNG_SIG):
        precleaned = _strip_invalid_png_chunks(data)
        if precleaned is not None:
            src_data = precleaned

    img = _open_pil_bytes(src_data)
    if img is not None:
        return img

    if src_data.startswith(_PNG_SIG):
        cleaned = _sanitize_png_chunks(src_data)
        if cleaned:
            img = _open_pil_bytes(cleaned)
            if img is not None:
                return img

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
                return _open_pil_bytes(proc.stdout)
    return None


def _save_jpeg_thumb(img: Image.Image, cache_path: str) -> bool:
    rgba: Image.Image | None = None
    rgb: Image.Image | None = None
    try:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, (255, 255, 255))
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img

        if rgb.width > THUMB_MAX_SIZE[0] or rgb.height > THUMB_MAX_SIZE[1]:
            rgb.thumbnail(THUMB_MAX_SIZE, Image.Resampling.LANCZOS)

        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            rgb.save(tmp, format="JPEG", quality=82, optimize=True)
            os.replace(tmp, cache_path)
            return True
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            return False
    finally:
        if rgb is not None and rgb is not img:
            with contextlib.suppress(Exception):
                rgb.close()
        if rgba is not None and rgba is not img:
            with contextlib.suppress(Exception):
                rgba.close()
        with contextlib.suppress(Exception):
            img.close()


def _extract_and_decode_cover(abs_path: str) -> Image.Image | None:
    if not os.path.exists(abs_path):
        return None

    if not os.path.isdir(abs_path):
        ext = os.path.splitext(abs_path)[1].lower()
        if ext in EPUB_EXTS:
            return _decode_pil_with_fallbacks(extract_epub_cover_bytes(abs_path))
        if ext in PDF_EXTS:
            raw = render_pdf_page_bytes(abs_path, page_index=0, max_size=THUMB_MAX_SIZE, fmt="PNG")
            return _decode_pil_with_fallbacks(raw)

    src = GallerySource(abs_path)
    try:
        if src.error or src.page_count() == 0:
            return None
        img_indices = [i for i, e in enumerate(src.entries) if not e["is_video"]][:5]
        for idx in img_indices:
            raw = src.read_raw_bytes(idx)
            if not raw:
                continue
            img = _decode_pil_with_fallbacks(raw)
            if img is not None:
                return img
        vid_indices = [i for i, e in enumerate(src.entries) if e["is_video"]][:1]
        for idx in vid_indices:
            ent = src.entries[idx]
            raw = b""
            if ent["src"] == "file":
                raw = extract_video_frame_bytes(ent["path"])
            elif ent.get("size", 0) <= 250 * 1024 * 1024 and shutil.which("ffmpeg"):
                tmp_p = src.materialize_for_external(idx)
                if tmp_p:
                    raw = extract_video_frame_bytes(tmp_p)
            if raw:
                img = _decode_pil_with_fallbacks(raw)
                if img is not None:
                    return img
    finally:
        src.close()
    return None


def generate_cover_thumbnail(abs_path: str, cache_path: str, force: bool = False) -> bool:
    if not force and os.path.isfile(cache_path):
        return True
    with _thumb_path_lock(cache_path):
        if not force and os.path.isfile(cache_path):
            return True
        img = _extract_and_decode_cover(abs_path)
        if img is None:
            return False
        return _save_jpeg_thumb(img, cache_path)


def _pregen_process_worker(task: tuple[str, str, bool]) -> str:
    abs_path, cache_path, force = task
    if not force and os.path.isfile(cache_path):
        return "skipped"
    return "ok" if generate_cover_thumbnail(abs_path, cache_path, force=force) else "failed"


def run_cli_pregen(
    paths: AppPaths,
    workers: int,
    force: bool,
    libraries: tuple[LibraryConfig, ...] = (),
) -> None:
    if not os.path.isfile(paths.local_db):
        print(
            f"[ERROR] {paths.local_db} not found. Index the library first before pre-generating thumbnails."
        )
        sys.exit(1)

    workers = max(1, int(workers))
    conn = init_local_db(paths.local_db)
    rows = conn.execute("SELECT rel_path FROM items ORDER BY id;").fetchall()
    conn.close()

    tasks: list[tuple[str, str, bool]] = []
    already = 0
    for (rel,) in rows:
        cpath = get_thumb_cache_path(paths.thumb_cache_dir, rel)
        if not force and os.path.isfile(cpath):
            already += 1
            continue
        abs_p = resolve_library_path(paths, rel, libraries)
        tasks.append((abs_p, cpath, force))

    total = len(rows)
    print(f"Library items: {total:,} | Already cached: {already:,} | To generate: {len(tasks):,}")
    if not tasks:
        print("All thumbnails are already cached.")
        return

    t0 = time.monotonic()
    ok = failed = done = 0
    ctx = multiprocessing.get_context("spawn")
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
        for res in ex.map(_pregen_process_worker, tasks, chunksize=8):
            done += 1
            if res == "ok":
                ok += 1
            elif res != "skipped":
                failed += 1
            if done % 25 == 0 or done == len(tasks):
                dt = max(0.01, time.monotonic() - t0)
                rate = done / dt
                eta = (len(tasks) - done) / max(0.01, rate)
                print(
                    f"  Progress: {done:,}/{len(tasks):,} | ok={ok:,} | fail={failed:,} | "
                    f"{rate:.1f}/s | ETA {int(eta)}s   ",
                    end="\r",
                )
    print(
        f"\nDone in {time.monotonic() - t0:.1f}s! "
        f"Generated {ok:,}, failed {failed:,}, already cached {already:,}."
    )
