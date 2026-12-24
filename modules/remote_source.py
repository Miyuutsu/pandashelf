"""GallerySource-compatible adapter for streaming remote pages via RemoteClient."""

import contextlib
import os
import shutil
import tempfile
import threading
from typing import Any

from modules.archives import _decode_image_bytes
from modules.remote_client import RemoteClient, RemoteClientError


class RemoteGallerySource:
    """Thread-safe adapter streaming pages from a remote pandashelf.py server for ViewerWidget."""

    def __init__(
        self,
        client: RemoteClient,
        item_id: int,
        item_name: str = "",
        media_type: str = "comic",
    ) -> None:
        self.client = client
        self.item_id = int(item_id)
        self.item_name = item_name or f"item_{item_id}"
        self.media_type = (media_type or "comic").lower()
        self.entries: list[dict[str, Any]] = []
        self.error: str | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._tmp_dir: str | None = None
        self._downloaded_item: str | None = None
        self._materialized_pages: dict[int, str] = {}
        self._load_manifest()

    def _load_manifest(self) -> None:
        try:
            data = self.client.get_pages(self.item_id)
        except RemoteClientError as exc:
            self.error = f"Failed to load remote pages: {exc}"
            return

        self.media_type = str(data.get("media_type") or self.media_type).lower()
        raw_pages = data.get("pages") or []
        for idx, p in enumerate(raw_pages):
            name = str(p.get("name") or f"Page {idx + 1}")
            is_vid = bool(p.get("is_video"))
            ext = (
                ".jpg"
                if self.media_type == "pdf"
                else (os.path.splitext(name)[1].lower() or ".png")
            )
            self.entries.append(
                {
                    "index": int(p.get("index", idx)),
                    "display": name,
                    "is_video": is_vid,
                    "ext": ext,
                    "src": "remote",
                }
            )

    def _ensure_tmp_dir_locked(self) -> str:
        if not self._tmp_dir or not os.path.isdir(self._tmp_dir):
            self._tmp_dir = tempfile.mkdtemp(prefix=f"ps_remote_{self.item_id}_")
        return self._tmp_dir

    def page_count(self) -> int:
        return len(self.entries)

    def read_raw_bytes(self, index: int) -> bytes:
        with self._lock:
            if self._closed or not (0 <= index < len(self.entries)):
                return b""
            remote_idx = int(self.entries[index]["index"])
        try:
            return self.client.fetch_page_bytes(self.item_id, remote_idx)
        except RemoteClientError:
            return b""

    def load_page(self, index: int, max_size: tuple[int, int] | None = None) -> dict[str, Any]:
        from modules.qt_compat import QtGui

        with self._lock:
            if self._closed or not (0 <= index < len(self.entries)):
                return {"image": QtGui.QImage(), "kind": "image", "display": "", "index": index}
            ent = self.entries[index]
        if ent["is_video"]:
            return {
                "image": QtGui.QImage(),
                "kind": "video",
                "display": ent["display"],
                "index": index,
            }
        data = self.read_raw_bytes(index)
        img, is_anim = _decode_image_bytes(data, ent["ext"], max_size=max_size)
        return {
            "image": img,
            "kind": "animated" if is_anim else "image",
            "display": ent["display"],
            "index": index,
        }

    def materialize_for_external(self, index: int) -> str:
        with self._lock:
            if self._closed or not (0 <= index < len(self.entries)):
                return ""
            cached = self._materialized_pages.get(index)
            if cached and os.path.isfile(cached):
                return cached
            ent = self.entries[index]
            tmp_dir = self._ensure_tmp_dir_locked()

        raw = self.read_raw_bytes(index)
        if not raw:
            return ""
        ext = ent["ext"] or ".bin"
        dest = os.path.join(tmp_dir, f"page_{index:05d}{ext}")
        tmp_file = f"{dest}.tmp.{threading.get_ident()}"
        try:
            with open(tmp_file, "wb") as f:
                f.write(raw)
            os.replace(tmp_file, dest)
        except OSError:
            with contextlib.suppress(OSError):
                os.remove(tmp_file)
            return ""

        with self._lock:
            if self._closed:
                with contextlib.suppress(OSError):
                    os.remove(dest)
                return ""
            self._materialized_pages[index] = dest
            return dest

    def download_item(self) -> str:
        with self._lock:
            if self._closed:
                return ""
            if self._downloaded_item and os.path.isfile(self._downloaded_item):
                return self._downloaded_item
            tmp_dir = self._ensure_tmp_dir_locked()

        path = self.client.download_item_to_file(
            self.item_id,
            tmp_dir,
            fallback_name=self.item_name,
        )
        with self._lock:
            if self._closed:
                with contextlib.suppress(OSError):
                    os.remove(path)
                return ""
            self._downloaded_item = path
            return path

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._materialized_pages.clear()
            self._downloaded_item = None
            tmp_dir = self._tmp_dir
            self._tmp_dir = None
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
