"""Pure-stdlib HTTP client for PandaShelf Thin Client mode (zero Qt/FastAPI deps)."""

import contextlib
import hashlib
import json
import os
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_USER_AGENT = "PandaShelf-Client/0.1"
_CD_FILENAME_STAR_RE = re.compile(
    r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;\r\n]+)", re.IGNORECASE
)
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";\r\n]+)"?', re.IGNORECASE)


class RemoteClientError(RuntimeError):
    """Raised when a remote PandaShelf server request fails."""

    def __init__(self, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


def _extract_error_detail(raw_body: bytes, fallback: str) -> str:
    if not raw_body:
        return fallback
    with contextlib.suppress(UnicodeDecodeError, ValueError, TypeError):
        parsed = json.loads(raw_body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict) and parsed.get("detail"):
            return str(parsed["detail"])
    text = raw_body.decode("utf-8", errors="replace").strip()
    return text[:240] if text else fallback


def _parse_cd_filename(header_val: str) -> str:
    if not header_val:
        return ""
    m_star = _CD_FILENAME_STAR_RE.search(header_val)
    if m_star:
        raw = m_star.group(1).strip().strip('"')
        return urllib.parse.unquote(raw).strip()
    m_plain = _CD_FILENAME_RE.search(header_val)
    if m_plain:
        return urllib.parse.unquote(m_plain.group(1).strip()).strip()
    return ""


class RemoteClient:
    """Thread-safe thin client for a remote pandashelf.py backend server."""

    def __init__(
        self,
        server_url: str,
        api_key: str = "",
        *,
        verify_tls: bool = True,
        timeout: float = 20.0,
    ) -> None:
        clean_url = server_url.strip().rstrip("/")
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("Server URL must start with http:// or https://")
        self.server_url = clean_url
        self.api_key = api_key.strip()
        self.verify_tls = bool(verify_tls)
        self.timeout = float(timeout)
        self._ssl_ctx: ssl.SSLContext | None = None
        if clean_url.startswith("https://") and not self.verify_tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._ssl_ctx = ctx

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "RemoteClient":
        ccfg = config.get("client", {})
        return cls(
            server_url=str(ccfg.get("server_url") or "http://127.0.0.1:8080"),
            api_key=str(ccfg.get("api_key") or ""),
            verify_tls=bool(ccfg.get("verify_tls", True)),
        )

    def _build_url(
        self,
        path: str,
        params: list[tuple[str, str]] | dict[str, Any] | None = None,
    ) -> str:
        rel = path if path.startswith("/") else f"/{path}"
        url = f"{self.server_url}{rel}"
        if not params:
            return url
        if isinstance(params, dict):
            pairs = [(str(k), str(v)) for k, v in params.items() if v is not None and v != ""]
        else:
            pairs = [(str(k), str(v)) for k, v in params if v is not None and v != ""]
        if not pairs:
            return url
        return f"{url}?{urllib.parse.urlencode(pairs)}"

    def _build_headers(self, *, has_json_body: bool = False) -> dict[str, str]:
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, */*;q=0.8",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if has_json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        url = self._build_url(path, params)
        data = (
            json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            if json_body is not None
            else None
        )
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._build_headers(has_json_body=data is not None),
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(  # noqa: S310
                req,
                timeout=timeout or self.timeout,
                context=self._ssl_ctx,
            ) as resp:
                body = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return body, resp_headers
        except urllib.error.HTTPError as exc:
            err_body = b""
            with contextlib.suppress(Exception):
                err_body = exc.read()
            detail = _extract_error_detail(err_body, f"HTTP {exc.code}: {exc.reason}")
            raise RemoteClientError(detail, status_code=exc.code) from exc
        except urllib.error.URLError as exc:
            raise RemoteClientError(f"Connection failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise RemoteClientError("Request timed out") from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        raw, _ = self._request_bytes(
            method, path, params=params, json_body=json_body, timeout=timeout
        )
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise RemoteClientError("Server returned invalid JSON") from exc

    # ------------------------------------------------------------------
    # Health, Auth & Libraries
    # ------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        return dict(self._request_json("GET", "/api/health", timeout=8.0))

    def me(self) -> dict[str, Any]:
        return dict(self._request_json("GET", "/api/auth/me", timeout=8.0))

    def test_connection(self) -> dict[str, Any]:
        """Verifies server reachability and API key validity in one call."""
        h = self.health()
        user = self.me()
        libs = self.list_libraries().get("libraries", [])
        return {
            "version": str(h.get("version") or ""),
            "auth_enabled": bool(h.get("auth_enabled", True)),
            "username": str(user.get("username") or ""),
            "role": str(user.get("role") or ""),
            "library_count": len(libs),
        }

    def list_libraries(self) -> dict[str, Any]:
        return dict(self._request_json("GET", "/api/libraries"))

    def trigger_scan(
        self, *, force: bool = False, libraries: list[str] | None = None
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "POST",
                "/api/libraries/scan",
                json_body={"force": bool(force), "libraries": list(libraries or [])},
            )
        )

    # ------------------------------------------------------------------
    # Browsing, Search & Metadata
    # ------------------------------------------------------------------
    def list_series(
        self,
        *,
        library_id: int | None = None,
        q: str = "",
        tag: str = "",
        sort: str = "title_asc",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "library_id": library_id,
            "q": q.strip(),
            "tag": tag.strip(),
            "sort": sort,
            "limit": limit,
            "offset": offset,
        }
        return dict(self._request_json("GET", "/api/series", params=params))

    def get_series_detail(self, series_id: int) -> dict[str, Any]:
        return dict(self._request_json("GET", f"/api/series/{series_id}"))

    def list_items(
        self,
        *,
        library_id: int | None = None,
        series_id: int | None = None,
        media_type: str = "",
        category: str = "",
        q: str = "",
        include_tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        fav_only: bool = False,
        fav_folder_id: int | None = None,
        include_hidden: bool = False,
        sort: str = "posted_desc",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        pairs: list[tuple[str, str]] = [
            ("sort", sort),
            ("limit", str(limit)),
            ("offset", str(offset)),
        ]
        if library_id is not None:
            pairs.append(("library_id", str(library_id)))
        if series_id is not None:
            pairs.append(("series_id", str(series_id)))
        if media_type.strip():
            pairs.append(("media_type", media_type.strip()))
        if category.strip():
            pairs.append(("category", category.strip()))
        if q.strip():
            pairs.append(("q", q.strip()))
        if fav_only:
            pairs.append(("fav_only", "true"))
        if fav_folder_id is not None:
            pairs.append(("fav_folder_id", str(int(fav_folder_id))))
        if include_hidden:
            pairs.append(("include_hidden", "true"))
        for t in include_tags or []:
            if t.strip():
                pairs.append(("include_tag", t.strip()))
        for t in exclude_tags or []:
            if t.strip():
                pairs.append(("exclude_tag", t.strip()))
        return dict(self._request_json("GET", "/api/items", params=pairs))

    def list_continue_reading(self, *, limit: int = 20) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/items/continue", params={"limit": limit})
        return list(data.get("items") or [])

    def get_item_detail(self, item_id: int) -> dict[str, Any]:
        return dict(self._request_json("GET", f"/api/items/{item_id}"))

    def list_categories(self, *, library_id: int | None = None) -> list[str]:
        params: dict[str, Any] = {"library_id": library_id}
        data = self._request_json("GET", "/api/categories", params=params)
        return [str(c) for c in (data.get("categories") or []) if c]

    def list_tags(
        self,
        *,
        library_id: int | None = None,
        series_id: int | None = None,
        media_type: str = "",
        category: str = "",
        item_q: str = "",
        include_tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        fav_only: bool = False,
        fav_folder_id: int | None = None,
        include_hidden: bool = False,
        ns: str = "",
        q: str = "",
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        pairs: list[tuple[str, str]] = [("limit", str(limit))]
        if library_id is not None:
            pairs.append(("library_id", str(library_id)))
        if series_id is not None:
            pairs.append(("series_id", str(series_id)))
        if media_type.strip():
            pairs.append(("media_type", media_type.strip()))
        if category.strip():
            pairs.append(("category", category.strip()))
        if item_q.strip():
            pairs.append(("item_q", item_q.strip()))
        if fav_only:
            pairs.append(("fav_only", "true"))
        if fav_folder_id is not None:
            pairs.append(("fav_folder_id", str(int(fav_folder_id))))
        if include_hidden:
            pairs.append(("include_hidden", "true"))
        if ns.strip():
            pairs.append(("ns", ns.strip()))
        if q.strip():
            pairs.append(("q", q.strip()))
        for t in include_tags or []:
            if t.strip():
                pairs.append(("include_tag", t.strip()))
        for t in exclude_tags or []:
            if t.strip():
                pairs.append(("exclude_tag", t.strip()))
        data = self._request_json("GET", "/api/tags", params=pairs)
        return list(data.get("tags") or [])

    # ------------------------------------------------------------------
    # Covers, Pages, Downloads, Flags & Reading Progress
    # ------------------------------------------------------------------
    def get_pages(self, item_id: int) -> dict[str, Any]:
        return dict(self._request_json("GET", f"/api/items/{item_id}/pages"))

    def fetch_page_bytes(self, item_id: int, page_index: int) -> bytes:
        raw, _ = self._request_bytes("GET", f"/api/items/{item_id}/page/{page_index}", timeout=30.0)
        return raw

    def fetch_cover_bytes(self, item_id: int) -> bytes:
        raw, _ = self._request_bytes("GET", f"/api/items/{item_id}/cover", timeout=15.0)
        return raw

    def get_remote_thumb_cache_path(self, thumb_cache_dir: str, item_id: int) -> str:
        """Uses an isolated cache key per (server_url, item_id) so remote covers never clash with local ones."""
        key = f"remote::{self.server_url}::item::{item_id}"
        h = hashlib.sha1(key.encode("utf-8", errors="replace")).hexdigest()
        return os.path.join(thumb_cache_dir, "remote", h[:2], f"{h}.jpg")

    def ensure_remote_thumb(
        self, item_id: int, thumb_cache_dir: str, *, force: bool = False
    ) -> str | None:
        cpath = self.get_remote_thumb_cache_path(thumb_cache_dir, item_id)
        if not force and os.path.isfile(cpath):
            return cpath
        try:
            raw = self.fetch_cover_bytes(item_id)
        except RemoteClientError:
            return None
        if not raw:
            return None
        os.makedirs(os.path.dirname(cpath), exist_ok=True)
        tmp = f"{cpath}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, cpath)
            return cpath
        except OSError:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            return None

    def download_item_to_file(
        self,
        item_id: int,
        dest_dir: str,
        *,
        fallback_name: str = "",
        timeout: float = 120.0,
    ) -> str:
        """Streams an item download directly to disk without buffering large files in RAM."""
        os.makedirs(dest_dir, exist_ok=True)
        url = self._build_url(f"/api/items/{item_id}/download")
        req = urllib.request.Request(url, headers=self._build_headers(), method="GET")
        try:
            with urllib.request.urlopen(  # noqa: S310
                req, timeout=timeout, context=self._ssl_ctx
            ) as resp:
                cd = str(resp.headers.get("Content-Disposition") or "")
                fname = _parse_cd_filename(cd)
                fname = os.path.basename(fname or fallback_name or f"item_{item_id}.bin")
                if not fname or fname in (".", ".."):
                    fname = f"item_{item_id}.bin"
                dest = os.path.join(dest_dir, fname)
                tmp = f"{dest}.tmp.{os.getpid()}.{threading.get_ident()}"
                try:
                    with open(tmp, "wb") as out:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            out.write(chunk)
                    os.replace(tmp, dest)
                    return dest
                except Exception:
                    with contextlib.suppress(OSError):
                        os.remove(tmp)
                    raise
        except urllib.error.HTTPError as exc:
            err_body = b""
            with contextlib.suppress(Exception):
                err_body = exc.read()
            detail = _extract_error_detail(err_body, f"HTTP {exc.code}: {exc.reason}")
            raise RemoteClientError(detail, status_code=exc.code) from exc
        except urllib.error.URLError as exc:
            raise RemoteClientError(f"Download failed: {exc.reason}") from exc
        except TimeoutError as exc:
            raise RemoteClientError("Download timed out") from exc

    def list_favorite_folders(self) -> dict[str, Any]:
        return dict(self._request_json("GET", "/api/favorites/folders"))

    def create_favorite_folder(self, name: str) -> dict[str, Any]:
        return dict(self._request_json("POST", "/api/favorites/folders", json_body={"name": name}))

    def rename_favorite_folder(self, folder_id: int, name: str) -> dict[str, Any]:
        return dict(
            self._request_json(
                "PATCH", f"/api/favorites/folders/{int(folder_id)}", json_body={"name": name}
            )
        )

    def delete_favorite_folder(self, folder_id: int) -> dict[str, Any]:
        return dict(self._request_json("DELETE", f"/api/favorites/folders/{int(folder_id)}"))

    def set_flags(
        self,
        item_id: int,
        *,
        favorite: bool | None = None,
        favorite_folder_id: int | None = None,
        hidden: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if favorite is not None:
            body["favorite"] = bool(favorite)
        if favorite_folder_id is not None:
            body["favorite_folder_id"] = int(favorite_folder_id)
        if hidden is not None:
            body["hidden"] = bool(hidden)
        return dict(
            self._request_json(
                "POST",
                f"/api/items/{item_id}/flags",
                json_body=body,
            )
        )

    def save_progress(
        self,
        item_id: int,
        *,
        page: int = 0,
        total_pages: int = 0,
        location: str = "",
        progress_pct: float = 0.0,
        completed: bool = False,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "POST",
                f"/api/items/{item_id}/progress",
                json_body={
                    "page": page,
                    "total_pages": total_pages,
                    "location": location,
                    "progress_pct": progress_pct,
                    "completed": completed,
                },
            )
        )

    # ------------------------------------------------------------------
    # External Metadata Lookup & Manual Metadata Editing
    # ------------------------------------------------------------------
    def external_search(
        self,
        library_id: int,
        query: str,
        *,
        isbn: str = "",
        target: str = "series",
        providers: list[str] | None = None,
        limit_per_provider: int = 6,
        refresh: bool = False,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "POST",
                "/api/external/search",
                json_body={
                    "library_id": int(library_id),
                    "query": query,
                    "isbn": isbn,
                    "target": target,
                    "providers": list(providers or []),
                    "limit_per_provider": int(limit_per_provider),
                    "refresh": bool(refresh),
                },
                timeout=30.0,
            )
        )

    def apply_external_to_series(
        self,
        series_id: int,
        match: dict[str, Any],
        *,
        lock_fields: bool = True,
        force_locked: bool = False,
        propagate_tags: bool = True,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "POST",
                f"/api/series/{series_id}/external-apply",
                json_body={
                    "match": match,
                    "lock_fields": lock_fields,
                    "force_locked": force_locked,
                    "propagate_tags": propagate_tags,
                },
            )
        )

    def apply_external_to_item(
        self,
        item_id: int,
        match: dict[str, Any],
        *,
        lock_fields: bool = True,
        force_locked: bool = False,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "POST",
                f"/api/items/{item_id}/external-apply",
                json_body={
                    "match": match,
                    "lock_fields": lock_fields,
                    "force_locked": force_locked,
                },
            )
        )

    def patch_series_metadata(
        self,
        series_id: int,
        fields: dict[str, Any],
        *,
        locked_fields: list[str] | None = None,
        auto_lock_edited: bool = False,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "PATCH",
                f"/api/series/{series_id}/metadata",
                json_body={
                    "fields": fields,
                    "locked_fields": locked_fields,
                    "auto_lock_edited": auto_lock_edited,
                },
            )
        )

    def patch_item_metadata(
        self,
        item_id: int,
        fields: dict[str, Any],
        *,
        tags: list[str] | None = None,
        locked_fields: list[str] | None = None,
        auto_lock_edited: bool = False,
    ) -> dict[str, Any]:
        return dict(
            self._request_json(
                "PATCH",
                f"/api/items/{item_id}/metadata",
                json_body={
                    "fields": fields,
                    "tags": tags,
                    "locked_fields": locked_fields,
                    "auto_lock_edited": auto_lock_edited,
                },
            )
        )
