#!/usr/bin/env python3
"""
PandaShelf Optional Backend Server (FastAPI + WebSockets + OPDS 1.2 + Kindle Catalog).

Run with:
    uv run python pandashelf.py --host 127.0.0.1 --port 8080

Requires the optional 'server' dependencies (`uv sync --extra server` or `uv sync --all-extras`).
Desktop (`pandashelf_ui.py`) and CLI (`pandashelf_cli.py`) do not require this module.
"""

import argparse
import asyncio
import base64
import contextlib
import html
import importlib.util
import mimetypes
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from modules.archives import (
    _PNG_SIG,
    GallerySource,
    _strip_invalid_png_chunks,
    transcode_psd_to_jpeg_bytes,
)
from modules.auth import (
    AuthUser,
    authenticate_api_token,
    authenticate_credentials,
    count_users,
    create_session,
    get_default_user,
    revoke_session,
    verify_session,
)
from modules.config import (
    DEFAULT_CONFIG,
    NS_COLORS,
    NS_ORDER,
    AppPaths,
    LibraryConfig,
    find_config_path,
    load_config,
    resolve_libraries,
    resolve_paths,
)
from modules.database import init_local_db, open_master_ro, sync_libraries_table
from modules.ebooks import (
    read_epub_book_manifest,
    read_epub_member,
    read_pdf_metadata,
    render_pdf_page_bytes,
)
from modules.external_metadata import (
    apply_match_to_item,
    apply_match_to_series,
    resolve_allowed_providers,
    search_external_for_library,
    update_item_metadata,
    update_series_metadata,
)
from modules.kindle import (
    render_kindle_home,
    render_kindle_items_list,
    render_kindle_series_list,
)
from modules.library_indexer import index_libraries
from modules.opds import (
    ACQ_MIME,
    NAV_MIME,
    OPENSEARCH_MIME,
    build_acquisition_feed,
    build_library_nav_feed,
    build_opensearch_xml,
    build_root_feed,
    build_series_nav_feed,
    guess_acquisition_mime,
)
from modules.server_store import (
    count_continue_reading,
    create_favorite_folder,
    delete_favorite_folder,
    ensure_item_thumb,
    get_item_detail,
    get_library,
    get_series_detail,
    list_categories,
    list_continue_reading,
    list_favorite_folders,
    list_items,
    list_libraries,
    list_series,
    list_tags,
    rename_favorite_folder,
    resolve_item_abs_path,
    set_user_flag,
    upsert_reading_progress,
)
from modules.thumb_core import get_thumb_cache_path

SESSION_COOKIE = "ps_session"


def _require_server_deps() -> None:
    missing = [pkg for pkg in ("fastapi", "uvicorn") if importlib.util.find_spec(pkg) is None]
    if missing:
        print(
            f"[ERROR] Missing optional server dependencies: {', '.join(missing)}.\n"
            "        Install them with: uv sync --extra server  (or: uv sync --all-extras)",
            file=sys.stderr,
        )
        sys.exit(1)


def _resolve_base_prefix(config: dict[str, Any]) -> str:
    raw = str(config.get("server", {}).get("base_url") or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    path = parsed.path if parsed.scheme else raw
    return "/" + path.strip("/") if path.strip("/") else ""


def _sniff_image_mime(data: bytes, fallback_name: str = "") -> str:
    if data.startswith(_PNG_SIG):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and b"avif" in data[8:16]:
        return "image/avif"
    guessed, _ = mimetypes.guess_type(fallback_name)
    return guessed or "application/octet-stream"


def _safe_unlink(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _resolve_scratch_dir(paths: AppPaths) -> str | None:
    if paths.scratch_dir and os.path.isdir(paths.scratch_dir):
        return paths.scratch_dir
    return None


def _pack_dir_to_temp_cbz(dir_path: str, scratch_dir: str | None = None) -> str:
    fd, tmp_path = tempfile.mkstemp(prefix="ps_dl_", suffix=".cbz", dir=scratch_dir)
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for root, dirs, files in os.walk(dir_path):
                dirs.sort()
                for fn in sorted(files):
                    if fn.startswith("."):
                        continue
                    full = os.path.join(root, fn)
                    arc = os.path.relpath(full, dir_path).replace("\\", "/")
                    zf.write(full, arcname=arc)
        return tmp_path
    except Exception:
        _safe_unlink(tmp_path)
        raise


class _CachedSource:
    def __init__(self, source: GallerySource, mtime_ns: int) -> None:
        self.source = source
        self.mtime_ns = mtime_ns
        self.refcount = 0
        self.evicted = False


class _GallerySourceCache:
    """Thread-safe, ref-counted LRU cache of open GallerySource instances."""

    def __init__(self, max_entries: int = 16) -> None:
        self._max = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _CachedSource] = OrderedDict()

    @contextmanager
    def acquire(self, abs_path: str) -> Iterator[GallerySource]:
        try:
            mtime_ns = os.stat(abs_path).st_mtime_ns
        except OSError:
            mtime_ns = 0

        to_close: list[GallerySource] = []
        entry: _CachedSource | None = None
        with self._lock:
            existing = self._entries.get(abs_path)
            if existing is not None and existing.mtime_ns == mtime_ns:
                self._entries.move_to_end(abs_path)
                existing.refcount += 1
                entry = existing
            elif existing is not None:
                self._entries.pop(abs_path, None)
                existing.evicted = True
                if existing.refcount == 0:
                    to_close.append(existing.source)

        for old in to_close:
            old.close()
        to_close.clear()

        if entry is None:
            fresh = GallerySource(abs_path)
            if fresh.error:
                try:
                    yield fresh
                finally:
                    fresh.close()
                return
            with self._lock:
                race = self._entries.get(abs_path)
                if race is not None and race.mtime_ns == mtime_ns:
                    self._entries.move_to_end(abs_path)
                    race.refcount += 1
                    entry = race
                    to_close.append(fresh)
                else:
                    if race is not None:
                        self._entries.pop(abs_path, None)
                        race.evicted = True
                        if race.refcount == 0:
                            to_close.append(race.source)
                    entry = _CachedSource(fresh, mtime_ns)
                    entry.refcount = 1
                    self._entries[abs_path] = entry
                    while len(self._entries) > self._max:
                        _, oldest = self._entries.popitem(last=False)
                        oldest.evicted = True
                        if oldest.refcount == 0:
                            to_close.append(oldest.source)
            for old in to_close:
                old.close()

        try:
            yield entry.source
        finally:
            close_now = False
            with self._lock:
                entry.refcount -= 1
                if entry.evicted and entry.refcount == 0:
                    close_now = True
            if close_now:
                entry.source.close()

    def close_all(self) -> None:
        with self._lock:
            items = list(self._entries.values())
            self._entries.clear()
            to_close: list[GallerySource] = []
            for ent in items:
                ent.evicted = True
                if ent.refcount == 0:
                    to_close.append(ent.source)
        for src in to_close:
            src.close()


class _LoginRateLimiter:
    """Bounded in-memory sliding-window rate limiter for failed authentication attempts."""

    def __init__(
        self, max_failures: int = 10, window_seconds: float = 300.0, max_keys: int = 4096
    ) -> None:
        self._max = max_failures
        self._window = window_seconds
        self._max_keys = max(64, max_keys)
        self._lock = threading.Lock()
        self._failures: OrderedDict[str, list[float]] = OrderedDict()

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self._window
        recent = [t for t in self._failures.get(key, ()) if t > cutoff]
        if recent:
            self._failures[key] = recent
            self._failures.move_to_end(key)
        else:
            self._failures.pop(key, None)
        return recent

    def _sweep(self, now: float) -> None:
        if len(self._failures) < self._max_keys:
            return
        cutoff = now - self._window
        stale = [k for k, ts in self._failures.items() if not ts or ts[-1] <= cutoff]
        for k in stale:
            self._failures.pop(k, None)
        while len(self._failures) >= self._max_keys:
            self._failures.popitem(last=False)

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._prune(key, now)) >= self._max

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._sweep(now)
            recent = self._prune(key, now)
            recent.append(now)
            self._failures[key] = recent
            self._failures.move_to_end(key)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class _WSManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[tuple[Any, int]] = []
        self.loop: asyncio.AbstractEventLoop | None = None

    async def connect(self, ws: Any, user_id: int) -> None:
        await ws.accept()
        with self._lock:
            self._clients.append((ws, user_id))

    def disconnect(self, ws: Any) -> None:
        with self._lock:
            self._clients = [(c, uid) for c, uid in self._clients if c is not ws]

    async def broadcast(self, payload: dict[str, Any], *, user_id: int | None = None) -> None:
        with self._lock:
            targets = [c for c, uid in self._clients if user_id is None or uid == user_id]
        stale: list[Any] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)

    def broadcast_threadsafe(self, payload: dict[str, Any], *, user_id: int | None = None) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self.broadcast(payload, user_id=user_id), loop)


class _ScanManager:
    def __init__(
        self,
        paths: AppPaths,
        config: dict[str, Any],
        ws_mgr: _WSManager,
        on_complete: Any = None,
    ) -> None:
        self.paths = paths
        self.config = config
        self.ws_mgr = ws_mgr
        self._on_complete = on_complete
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self.status: dict[str, Any] = {
            "running": False,
            "started_at": 0,
            "last_message": "",
            "last_result": "",
            "last_error": "",
        }

    def start(self, *, force_full: bool = False, library_slugs: set[str] | None = None) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._cancel = threading.Event()
            self.status.update(
                {
                    "running": True,
                    "started_at": int(time.time()),
                    "last_message": "Starting library scan...",
                    "last_error": "",
                }
            )
            self._thread = threading.Thread(
                target=self._run,
                kwargs={"force_full": force_full, "library_slugs": library_slugs},
                daemon=True,
                name="ps-server-scan",
            )
            self._thread.start()
            return True

    def _run(self, *, force_full: bool, library_slugs: set[str] | None) -> None:
        def _on_progress(msg: str) -> None:
            self.status["last_message"] = msg
            self.ws_mgr.broadcast_threadsafe({"type": "scan_progress", "message": msg})

        try:
            res = index_libraries(
                self.paths,
                self.config,
                force_full=force_full,
                library_slugs=library_slugs,
                progress_cb=_on_progress,
                cancel_event=self._cancel,
            )
            if self._on_complete is not None:
                self._on_complete()
            summary = res.summary_line()
            self.status["last_result"] = summary
            self.status["last_message"] = summary
            self.ws_mgr.broadcast_threadsafe(
                {
                    "type": "scan_complete",
                    "summary": summary,
                    "indexed": res.indexed_items,
                    "total_items": res.total_items,
                    "total_series": res.total_series,
                }
            )
        except Exception as exc:
            self.status["last_error"] = str(exc)
            self.ws_mgr.broadcast_threadsafe({"type": "scan_error", "error": str(exc)})
        finally:
            self.status["running"] = False

    def stop(self) -> None:
        self._cancel.set()


class _ServerContext:
    def __init__(self, paths: AppPaths, config: dict[str, Any]) -> None:
        self.paths = paths
        self.config = config
        self.libraries: tuple[LibraryConfig, ...] = resolve_libraries(config, paths)
        self.base_prefix = _resolve_base_prefix(config)
        scfg = config.get("server", {})
        self.auth_enabled = bool(scfg.get("auth_enabled", True))
        self.session_ttl_days = int(scfg.get("session_ttl_days", 30))
        self.ws_mgr = _WSManager()
        self._cache_lock = threading.Lock()
        self._auth_cache: dict[tuple[str, str], tuple[AuthUser, float]] = {}
        self._cover_cache: OrderedDict[int, tuple[str | None, float]] = OrderedDict()
        self.scan_mgr = _ScanManager(paths, config, self.ws_mgr, on_complete=self.clear_cover_cache)
        self.source_cache = _GallerySourceCache(max_entries=16)
        self.login_limiter = _LoginRateLimiter()

    def get_cached_auth(self, kind: str, raw_token: str) -> AuthUser | None:
        if not raw_token:
            return None
        key = (kind, raw_token)
        now = time.monotonic()
        with self._cache_lock:
            hit = self._auth_cache.get(key)
            if hit is None:
                return None
            if hit[1] <= now:
                self._auth_cache.pop(key, None)
                return None
            return hit[0]

    def put_cached_auth(self, kind: str, raw_token: str, user: AuthUser, ttl: float = 30.0) -> None:
        if not raw_token:
            return
        now = time.monotonic()
        with self._cache_lock:
            if len(self._auth_cache) > 128:
                self._auth_cache = {k: v for k, v in self._auth_cache.items() if v[1] > now}
            self._auth_cache[(kind, raw_token)] = (user, now + ttl)

    def evict_cached_auth(self, kind: str, raw_token: str) -> None:
        if not raw_token:
            return
        with self._cache_lock:
            self._auth_cache.pop((kind, raw_token), None)

    def get_cached_cover(self, item_id: int) -> tuple[bool, str | None]:
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cover_cache.get(item_id)
            if hit is None:
                return False, None
            cpath, exp = hit
            if exp <= now:
                self._cover_cache.pop(item_id, None)
                return False, None
            self._cover_cache.move_to_end(item_id)
            return True, cpath

    def put_cached_cover(self, item_id: int, cpath: str | None) -> None:
        ttl = 3600.0 if cpath else 300.0
        exp = time.monotonic() + ttl
        with self._cache_lock:
            self._cover_cache[item_id] = (cpath, exp)
            self._cover_cache.move_to_end(item_id)
            while len(self._cover_cache) > 8192:
                self._cover_cache.popitem(last=False)

    def prime_covers(self, items: list[dict[str, Any]]) -> None:
        tdir = self.paths.thumb_cache_dir
        hits: list[tuple[int, str]] = []
        for it in items:
            iid = it.get("id")
            rel = it.get("rel_path")
            if not iid or not rel:
                continue
            cpath = get_thumb_cache_path(tdir, str(rel))
            if os.path.isfile(cpath):
                hits.append((int(iid), cpath))
        if not hits:
            return
        exp = time.monotonic() + 3600.0
        with self._cache_lock:
            for iid, cpath in hits:
                self._cover_cache[iid] = (cpath, exp)
                self._cover_cache.move_to_end(iid)
            while len(self._cover_cache) > 8192:
                self._cover_cache.popitem(last=False)

    def clear_cover_cache(self) -> None:
        with self._cache_lock:
            self._cover_cache.clear()

    def init_storage(self) -> None:
        local_parent = os.path.dirname(self.paths.local_db)
        if local_parent:
            os.makedirs(local_parent, exist_ok=True)
        conn = init_local_db(self.paths.local_db)
        try:
            sync_libraries_table(conn, self.libraries)
            if self.auth_enabled and count_users(conn) == 0:
                print(
                    "[WARN] Authentication is enabled but no users exist yet.\n"
                    "       Create an admin user with: uv run python pandashelf_cli.py user create <username>",
                    file=sys.stderr,
                )
        finally:
            conn.close()

    @contextmanager
    def db_ro(self) -> Iterator[sqlite3.Connection]:
        conn = open_master_ro(self.paths.local_db)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def db_rw(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.paths.local_db, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        try:
            yield conn
        finally:
            conn.close()


def _parse_basic_auth(header_val: str) -> tuple[str, str] | None:
    if not header_val.lower().startswith("basic "):
        return None
    raw = header_val[6:].strip()
    with contextlib.suppress(Exception):
        decoded = base64.b64decode(raw).decode("utf-8")
        if ":" in decoded:
            user, secret = decoded.split(":", 1)
            return user, secret
    return None


def _extract_bearer_or_key(headers: Any) -> str:
    auth = str(headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return str(headers.get("x-api-key") or "").strip()


def _is_https_request(request: Any) -> bool:
    xfp = str(request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if xfp:
        return xfp == "https"
    return str(request.url.scheme).lower() == "https"


def _client_ip(request: Any) -> str:
    return str(request.client.host) if request.client else "unknown"


def create_app(paths: AppPaths, config: dict[str, Any]) -> Any:
    _require_server_deps()
    from fastapi import (
        FastAPI,
        HTTPException,
        Query,
        Request,
        Response,
        WebSocket,
        WebSocketDisconnect,
    )
    from fastapi.responses import FileResponse, HTMLResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, Field
    from starlette.background import BackgroundTask

    ctx = _ServerContext(paths, config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        ctx.ws_mgr.loop = asyncio.get_running_loop()
        ctx.init_storage()
        yield
        ctx.scan_mgr.stop()
        ctx.source_cache.close_all()

    app = FastAPI(title="PandaShelf", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if request.url.path.startswith(("/opds/t/", "/kindle/t/")):
            resp.headers["Referrer-Policy"] = "no-referrer"
        else:
            resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    def _authenticate_request(
        request: Request,
        conn: sqlite3.Connection,
        *,
        allow_basic: bool = True,
        path_token: str | None = None,
    ) -> AuthUser | None:
        if not ctx.auth_enabled:
            return get_default_user(conn)

        if path_token:
            u = authenticate_api_token(conn, path_token)
            if u:
                return u

        tok = _extract_bearer_or_key(request.headers)
        if tok:
            u = authenticate_api_token(conn, tok)
            if u:
                return u

        cookie_tok = request.cookies.get(SESSION_COOKIE, "")
        if cookie_tok:
            u = verify_session(conn, cookie_tok)
            if u:
                return u

        if allow_basic:
            basic = _parse_basic_auth(str(request.headers.get("authorization") or ""))
            if basic:
                ip = _client_ip(request)
                if ctx.login_limiter.is_blocked(ip):
                    return None
                u = authenticate_credentials(conn, basic[0], basic[1], allow_opds_token=True)
                if u:
                    ctx.login_limiter.clear(ip)
                    return u
                ctx.login_limiter.record_failure(ip)
        return None

    def _require_user(
        request: Request,
        conn: sqlite3.Connection,
        *,
        admin: bool = False,
        basic_challenge: bool = False,
        path_token: str | None = None,
    ) -> AuthUser:
        user = _authenticate_request(request, conn, allow_basic=True, path_token=path_token)
        if user is None:
            headers = {"WWW-Authenticate": 'Basic realm="PandaShelf"'} if basic_challenge else None
            raise HTTPException(status_code=401, detail="Authentication required", headers=headers)
        if admin and user.role != "admin":
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return user

    class LoginPayload(BaseModel):
        username: str
        password: str

    class ProgressPayload(BaseModel):
        page: int = 0
        total_pages: int = 0
        location: str = ""
        progress_pct: float = 0.0
        completed: bool = False

    class FlagsPayload(BaseModel):
        favorite: bool | None = None
        favorite_folder_id: int | None = None
        hidden: bool | None = None

    class FavFolderPayload(BaseModel):
        name: str

    class ScanPayload(BaseModel):
        force: bool = False
        libraries: list[str] = Field(default_factory=list)

    class ExternalSearchPayload(BaseModel):
        library_id: int
        query: str = ""
        isbn: str = ""
        target: str = "series"
        providers: list[str] = Field(default_factory=list)
        limit_per_provider: int = 6
        refresh: bool = False

    class ExternalApplyPayload(BaseModel):
        match: dict[str, Any]
        lock_fields: bool = True
        force_locked: bool = False
        propagate_tags: bool = True

    class SeriesMetadataPatchPayload(BaseModel):
        fields: dict[str, Any] = Field(default_factory=dict)
        locked_fields: list[str] | None = None
        auto_lock_edited: bool = True

    class ItemMetadataPatchPayload(BaseModel):
        fields: dict[str, Any] = Field(default_factory=dict)
        tags: list[str] | None = None
        locked_fields: list[str] | None = None
        auto_lock_edited: bool = True

    def _serve_cover_fast(
        request: Request, item_id: int, *, path_token: str | None = None
    ) -> FileResponse:
        authed = not ctx.auth_enabled
        tok_kind = ""
        tok_val = ""
        if not authed:
            if path_token:
                tok_kind, tok_val = "token", path_token
            else:
                hdr_tok = _extract_bearer_or_key(request.headers)
                if hdr_tok:
                    tok_kind, tok_val = "token", hdr_tok
                else:
                    cookie_tok = request.cookies.get(SESSION_COOKIE, "")
                    if cookie_tok:
                        tok_kind, tok_val = "cookie", cookie_tok
            if tok_val and ctx.get_cached_auth(tok_kind, tok_val) is not None:
                authed = True

        cache_hit, cached_path = ctx.get_cached_cover(item_id)
        if cache_hit and cached_path and not os.path.isfile(cached_path):
            cache_hit = False
            cached_path = None

        if not authed or not cache_hit:
            with ctx.db_ro() as conn:
                if not authed:
                    user = _require_user(request, conn, path_token=path_token)
                    if tok_val:
                        ctx.put_cached_auth(tok_kind, tok_val, user)
                if not cache_hit:
                    cached_path = ensure_item_thumb(conn, ctx.paths, ctx.libraries, item_id)
                    ctx.put_cached_cover(item_id, cached_path)

        if not cached_path:
            raise HTTPException(status_code=404, detail="Cover unavailable")
        return FileResponse(
            cached_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    def _serve_download(info: dict[str, Any] | None, abs_path: str) -> FileResponse:
        if not info or not abs_path or not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail="Item file not found")
        mime = guess_acquisition_mime(info["name"], info["is_dir"], info["media_type"])
        if info["is_dir"]:
            tmp_cbz = _pack_dir_to_temp_cbz(abs_path, scratch_dir=_resolve_scratch_dir(ctx.paths))
            dl_name = f"{info['name']}.cbz"
            return FileResponse(
                tmp_cbz,
                media_type=mime,
                filename=dl_name,
                background=BackgroundTask(_safe_unlink, tmp_cbz),
            )
        return FileResponse(abs_path, media_type=mime, filename=info["name"])

    # ------------------------------------------------------------------
    # Health & Authentication API
    # ------------------------------------------------------------------
    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {"status": "ok", "version": "0.1.0", "auth_enabled": ctx.auth_enabled}

    @app.get("/api/auth/status")
    def api_auth_status(request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            has_users = count_users(conn) > 0
            user = _authenticate_request(request, conn, allow_basic=True)
        return {
            "auth_enabled": ctx.auth_enabled,
            "needs_setup": ctx.auth_enabled and not has_users,
            "authenticated": user is not None,
            "user": (
                {"id": user.id, "username": user.username, "role": user.role}
                if user is not None
                else None
            ),
            "keys": (
                {**DEFAULT_CONFIG["keys"], **(ctx.config.get("keys") or {})}
                if user is not None
                else None
            ),
            "ns_order": list(NS_ORDER) if user is not None else [],
            "ns_colors": dict(NS_COLORS) if user is not None else {},
        }

    @app.post("/api/auth/login")
    def api_auth_login(
        payload: LoginPayload, request: Request, response: Response
    ) -> dict[str, Any]:
        ip = _client_ip(request)
        if ctx.login_limiter.is_blocked(ip):
            raise HTTPException(
                status_code=429, detail="Too many failed login attempts; please wait a few minutes"
            )
        with ctx.db_rw() as conn:
            user = authenticate_credentials(conn, payload.username, payload.password)
            if user is None:
                ctx.login_limiter.record_failure(ip)
                raise HTTPException(status_code=401, detail="Invalid username or password")
            ctx.login_limiter.clear(ip)
            raw_tok, expires_at = create_session(
                conn,
                user.id,
                ttl_days=ctx.session_ttl_days,
                user_agent=str(request.headers.get("user-agent") or ""),
            )
        response.set_cookie(
            key=SESSION_COOKIE,
            value=raw_tok,
            max_age=ctx.session_ttl_days * 86400,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path=ctx.base_prefix or "/",
        )
        return {
            "user": {
                "id": user.id,
                "username": user.username,
                "role": user.role,
                "opds_token": user.opds_token,
            },
            "expires_at": expires_at,
        }

    @app.post("/api/auth/logout")
    def api_auth_logout(request: Request, response: Response) -> dict[str, Any]:
        cookie_tok = request.cookies.get(SESSION_COOKIE, "")
        if cookie_tok:
            ctx.evict_cached_auth("cookie", cookie_tok)
            with ctx.db_rw() as conn:
                revoke_session(conn, cookie_tok)
        response.delete_cookie(key=SESSION_COOKIE, path=ctx.base_prefix or "/")
        return {"ok": True}

    @app.get("/api/auth/me")
    def api_auth_me(request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
        return {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "opds_token": user.opds_token,
            "opds_url": f"{ctx.base_prefix}/opds/t/{user.opds_token}"
            if user.opds_token
            else f"{ctx.base_prefix}/opds",
            "kindle_url": f"{ctx.base_prefix}/kindle/t/{user.opds_token}"
            if user.opds_token
            else f"{ctx.base_prefix}/kindle",
        }

    # ------------------------------------------------------------------
    # Libraries, Series, Items, Tags & Reader API
    # ------------------------------------------------------------------
    @app.get("/api/libraries")
    def api_libraries(request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            libs = list_libraries(conn)
        return {"libraries": libs, "scan": ctx.scan_mgr.status}

    @app.post("/api/libraries/scan")
    def api_libraries_scan(payload: ScanPayload, request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn, admin=True)
        slugs = {s.strip().lower() for s in payload.libraries if s.strip()} or None
        started = ctx.scan_mgr.start(force_full=payload.force, library_slugs=slugs)
        return {"started": started, "scan": ctx.scan_mgr.status}

    @app.get("/api/series")
    def api_series(
        request: Request,
        library_id: int | None = None,
        q: str = "",
        tag: str = "",
        sort: str = "title_asc",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            total, rows = list_series(
                conn,
                library_id=library_id,
                q=q,
                tag=tag,
                sort=sort,
                limit=limit,
                offset=offset,
            )
        return {"total": total, "limit": limit, "offset": offset, "series": rows}

    @app.get("/api/series/{series_id}")
    def api_series_detail(series_id: int, request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            detail = get_series_detail(conn, series_id, user_id=user.id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Series not found")
        return detail

    @app.get("/api/items/continue")
    def api_items_continue(request: Request, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            total = count_continue_reading(conn, user_id=user.id)
            rows = list_continue_reading(conn, user_id=user.id, limit=limit, offset=offset)
        ctx.prime_covers(rows)
        return {"total": total, "limit": limit, "offset": offset, "items": rows}

    @app.get("/api/items")
    def api_items(
        request: Request,
        library_id: int | None = None,
        series_id: int | None = None,
        media_type: str = "",
        category: str = "",
        q: str = "",
        include_tag: list[str] = Query(default=[]),  # noqa: B008
        exclude_tag: list[str] = Query(default=[]),  # noqa: B008
        fav_only: bool = False,
        fav_folder_id: int | None = None,
        include_hidden: bool = False,
        sort: str = "posted_desc",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            total, rows = list_items(
                conn,
                library_id=library_id,
                series_id=series_id,
                media_type=media_type,
                category=category,
                q=q,
                include_tags=include_tag,
                exclude_tags=exclude_tag,
                fav_only=fav_only,
                fav_folder_id=fav_folder_id,
                include_hidden=include_hidden,
                sort=sort,
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        ctx.prime_covers(rows)
        return {"total": total, "limit": limit, "offset": offset, "items": rows}

    @app.get("/api/items/{item_id}")
    def api_item_detail(item_id: int, request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            detail = get_item_detail(conn, item_id, user_id=user.id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Item not found")
        return detail

    @app.get("/api/items/{item_id}/cover")
    def api_item_cover(item_id: int, request: Request) -> FileResponse:
        return _serve_cover_fast(request, item_id)

    @app.get("/api/items/{item_id}/download")
    def api_item_download(item_id: int, request: Request) -> FileResponse:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        return _serve_download(info, abs_path)

    @app.get("/api/items/{item_id}/pages")
    def api_item_pages(item_id: int, request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        if not info or not abs_path or not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail="Item not found")

        mtype = info["media_type"]
        if mtype == "epub":
            return {
                "item_id": item_id,
                "media_type": "epub",
                "page_count": 0,
                "download_url": f"{ctx.base_prefix}/api/items/{item_id}/download",
                "pages": [],
            }
        if mtype == "pdf":
            meta = read_pdf_metadata(abs_path)
            pcount = int(meta.get("page_count") or 0)
            return {
                "item_id": item_id,
                "media_type": "pdf",
                "page_count": pcount,
                "download_url": f"{ctx.base_prefix}/api/items/{item_id}/download",
                "pages": [
                    {
                        "index": idx,
                        "name": f"Page {idx + 1}",
                        "is_video": False,
                        "url": f"{ctx.base_prefix}/api/items/{item_id}/page/{idx}",
                    }
                    for idx in range(pcount)
                ],
            }

        with ctx.source_cache.acquire(abs_path) as src:
            if src.error:
                raise HTTPException(status_code=500, detail=src.error)
            pages = [
                {
                    "index": idx,
                    "name": str(ent.get("display") or ent.get("name") or f"Page {idx + 1}"),
                    "is_video": bool(ent.get("is_video")),
                    "url": f"{ctx.base_prefix}/api/items/{item_id}/page/{idx}",
                }
                for idx, ent in enumerate(src.entries)
            ]
            return {
                "item_id": item_id,
                "media_type": "comic",
                "page_count": len(pages),
                "pages": pages,
            }

    @app.get("/api/items/{item_id}/page/{page_index}")
    def api_item_page(item_id: int, page_index: int, request: Request) -> Response:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        if not info or not abs_path or not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail="Item not found")

        if info["media_type"] == "pdf":
            raw = render_pdf_page_bytes(abs_path, page_index=page_index, max_size=(2000, 2800))
            if not raw:
                raise HTTPException(status_code=404, detail="PDF page unavailable")
            return Response(
                content=raw,
                media_type="image/jpeg",
                headers={"Cache-Control": "private, max-age=3600"},
            )

        with ctx.source_cache.acquire(abs_path) as src:
            if src.error or not (0 <= page_index < src.page_count()):
                raise HTTPException(status_code=404, detail="Page not found")
            ent = src.entries[page_index]
            fallback_name = str(ent.get("display") or ent.get("path") or "")

            # Serve video entries via FileResponse for native HTTP Range seeking
            if ent.get("is_video"):
                mime = mimetypes.guess_type(fallback_name)[0] or "application/octet-stream"
                if ent.get("src") == "file" and os.path.isfile(ent["path"]):
                    return FileResponse(
                        ent["path"],
                        media_type=mime,
                        headers={"Cache-Control": "private, max-age=3600"},
                    )
                raw_vid = src.read_raw_bytes(page_index)
                if not raw_vid:
                    raise HTTPException(status_code=404, detail="Unable to read video bytes")
                ext = str(ent.get("ext") or ".mp4")
                fd, tmp_vid = tempfile.mkstemp(
                    prefix="ps_vid_", suffix=ext, dir=_resolve_scratch_dir(ctx.paths)
                )
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(raw_vid)
                except Exception:
                    _safe_unlink(tmp_vid)
                    raise
                return FileResponse(
                    tmp_vid,
                    media_type=mime,
                    headers={"Cache-Control": "private, max-age=3600"},
                    background=BackgroundTask(_safe_unlink, tmp_vid),
                )

            raw = src.read_raw_bytes(page_index)
            if not raw:
                raise HTTPException(status_code=404, detail="Unable to read page bytes")
            if raw.startswith(b"8BPS") or fallback_name.lower().endswith(".psd"):
                converted = transcode_psd_to_jpeg_bytes(raw)
                if not converted:
                    raise HTTPException(status_code=415, detail="Unable to render PSD page")
                raw = converted
                mime = "image/jpeg"
            else:
                if raw.startswith(_PNG_SIG):
                    cleaned = _strip_invalid_png_chunks(raw)
                    if cleaned is not None:
                        raw = cleaned
                mime = _sniff_image_mime(raw, fallback_name=fallback_name)
            return Response(
                content=raw,
                media_type=mime,
                headers={"Cache-Control": "private, max-age=3600"},
            )

    @app.get("/api/items/{item_id}/epub/manifest")
    def api_item_epub_manifest(item_id: int, request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        if not info or not abs_path or not os.path.isfile(abs_path):
            raise HTTPException(status_code=404, detail="Item not found")
        if info["media_type"] != "epub":
            raise HTTPException(status_code=400, detail="Item is not an EPUB")
        manifest = read_epub_book_manifest(abs_path)
        if not manifest or not manifest.get("spine"):
            raise HTTPException(status_code=500, detail="Could not parse EPUB spine")
        return {
            "item_id": item_id,
            "file_base": f"{ctx.base_prefix}/api/items/{item_id}/epub/file/",
            **manifest,
        }

    @app.get("/api/items/{item_id}/epub/file/{member_path:path}")
    def api_item_epub_file(item_id: int, member_path: str, request: Request) -> Response:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        if not info or not abs_path or not os.path.isfile(abs_path):
            raise HTTPException(status_code=404, detail="Item not found")
        if info["media_type"] != "epub":
            raise HTTPException(status_code=400, detail="Item is not an EPUB")
        result = read_epub_member(abs_path, member_path)
        if result is None:
            raise HTTPException(status_code=404, detail="EPUB resource not found")
        raw, mime = result
        if raw.startswith(_PNG_SIG):
            cleaned = _strip_invalid_png_chunks(raw)
            if cleaned is not None:
                raw = cleaned
        return Response(
            content=raw,
            media_type=mime,
            headers={
                "Cache-Control": "private, max-age=3600",
                "Content-Security-Policy": (
                    "default-src 'self' data: blob:; "
                    "script-src 'none'; "
                    "object-src 'none'; "
                    "style-src 'self' 'unsafe-inline' data:; "
                    "img-src 'self' data: blob:; "
                    "font-src 'self' data: blob:;"
                ),
            },
        )

    @app.post("/api/items/{item_id}/progress")
    async def api_item_progress(
        item_id: int, payload: ProgressPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            user = _require_user(request, conn)
            saved = upsert_reading_progress(
                conn,
                user_id=user.id,
                item_id=item_id,
                page=payload.page,
                total_pages=payload.total_pages,
                location=payload.location,
                progress_pct=payload.progress_pct,
                completed=payload.completed,
            )
        if saved is None:
            raise HTTPException(status_code=404, detail="Item not found")
        await ctx.ws_mgr.broadcast(
            {"type": "progress_updated", **saved},
            user_id=user.id,
        )
        return saved

    @app.get("/api/favorites/folders")
    def api_list_fav_folders(request: Request) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            return list_favorite_folders(conn, user_id=user.id)

    @app.post("/api/favorites/folders")
    def api_create_fav_folder(payload: FavFolderPayload, request: Request) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            user = _require_user(request, conn)
            try:
                return create_favorite_folder(conn, user_id=user.id, name=payload.name)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/favorites/folders/{folder_id}")
    def api_rename_fav_folder(
        folder_id: int, payload: FavFolderPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            user = _require_user(request, conn)
            try:
                updated = rename_favorite_folder(
                    conn, user_id=user.id, folder_id=folder_id, name=payload.name
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Favorite folder not found")
        return updated

    @app.delete("/api/favorites/folders/{folder_id}")
    def api_delete_fav_folder(folder_id: int, request: Request) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            user = _require_user(request, conn)
            ok = delete_favorite_folder(conn, user_id=user.id, folder_id=folder_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Favorite folder not found")
        return {"ok": True, "id": folder_id}

    @app.post("/api/items/{item_id}/flags")
    def api_item_flags(item_id: int, payload: FlagsPayload, request: Request) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            user = _require_user(request, conn)
            # hidden is instance-wide; favorites & favorite folders are per-user
            if payload.hidden is not None and user.role != "admin":
                raise HTTPException(
                    status_code=403, detail="Admin privileges required to hide items"
                )
            try:
                saved = set_user_flag(
                    conn,
                    item_id,
                    user_id=user.id,
                    favorite=payload.favorite,
                    favorite_folder_id=payload.favorite_folder_id,
                    hidden=payload.hidden,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if saved is None:
            raise HTTPException(status_code=404, detail="Item not found")
        return saved

    @app.get("/api/categories")
    def api_categories(
        request: Request,
        library_id: int | None = None,
    ) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            _require_user(request, conn)
            cats = list_categories(conn, library_id=library_id)
        return {"categories": cats}

    @app.get("/api/tags")
    def api_tags(
        request: Request,
        library_id: int | None = None,
        series_id: int | None = None,
        media_type: str = "",
        category: str = "",
        item_q: str = "",
        include_tag: list[str] = Query(default=[]),  # noqa: B008
        exclude_tag: list[str] = Query(default=[]),  # noqa: B008
        fav_only: bool = False,
        fav_folder_id: int | None = None,
        include_hidden: bool = False,
        ns: str = "",
        q: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn)
            tags = list_tags(
                conn,
                library_id=library_id,
                series_id=series_id,
                media_type=media_type,
                category=category,
                item_q=item_q,
                include_tags=include_tag,
                exclude_tags=exclude_tag,
                fav_only=fav_only,
                fav_folder_id=fav_folder_id,
                include_hidden=include_hidden,
                ns=ns,
                q=q,
                limit=limit,
                user_id=user.id,
            )
        return {"tags": tags}

    # ------------------------------------------------------------------
    # External Metadata Lookup (Opt-In Per Library) & Manual Metadata Editing
    # ------------------------------------------------------------------
    @app.post("/api/external/search")
    def api_external_search(payload: ExternalSearchPayload, request: Request) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            _require_user(request, conn, admin=True)
            lib_row = conn.execute(
                "SELECT lib_type FROM libraries WHERE id = ?;", (payload.library_id,)
            ).fetchone()
            prefer_novel = bool(lib_row and str(lib_row[0]).lower() == "book")
            target = "item" if str(payload.target or "").strip().lower() == "item" else "series"
            try:
                return search_external_for_library(
                    conn,
                    payload.library_id,
                    payload.query,
                    isbn=payload.isbn,
                    target=target,
                    prefer_novel=prefer_novel,
                    ranobedb_path=ctx.paths.ranobedb_db,
                    providers=payload.providers or None,
                    limit_per_provider=max(1, min(15, payload.limit_per_provider)),
                    refresh=payload.refresh,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/series/{series_id}/external-apply")
    def api_series_external_apply(
        series_id: int, payload: ExternalApplyPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            _require_user(request, conn, admin=True)
            row = conn.execute(
                "SELECT library_id FROM series WHERE id = ?;", (series_id,)
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Series not found")
            prov = str(payload.match.get("provider") or "").strip().lower()
            try:
                resolve_allowed_providers(conn, int(row[0]), requested=[prov] if prov else None)
                return apply_match_to_series(
                    conn,
                    series_id,
                    payload.match,
                    lock_fields=payload.lock_fields,
                    force_locked=payload.force_locked,
                    propagate_tags=payload.propagate_tags,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/items/{item_id}/external-apply")
    def api_item_external_apply(
        item_id: int, payload: ExternalApplyPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            _require_user(request, conn, admin=True)
            row = conn.execute("SELECT library_id FROM items WHERE id = ?;", (item_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Item not found")
            prov = str(payload.match.get("provider") or "").strip().lower()
            try:
                resolve_allowed_providers(conn, int(row[0]), requested=[prov] if prov else None)
                return apply_match_to_item(
                    conn,
                    item_id,
                    payload.match,
                    lock_fields=payload.lock_fields,
                    force_locked=payload.force_locked,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/series/{series_id}/metadata")
    def api_series_patch_metadata(
        series_id: int, payload: SeriesMetadataPatchPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            _require_user(request, conn, admin=True)
            try:
                return update_series_metadata(
                    conn,
                    series_id,
                    payload.fields,
                    locked_fields=payload.locked_fields,
                    auto_lock_edited=payload.auto_lock_edited,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/items/{item_id}/metadata")
    def api_item_patch_metadata(
        item_id: int, payload: ItemMetadataPatchPayload, request: Request
    ) -> dict[str, Any]:
        with ctx.db_rw() as conn:
            _require_user(request, conn, admin=True)
            try:
                return update_item_metadata(
                    conn,
                    item_id,
                    payload.fields,
                    tags=payload.tags,
                    locked_fields=payload.locked_fields,
                    auto_lock_edited=payload.auto_lock_edited,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # WebSocket Event Stream (Scan Progress + Cross-Device Reading Sync)
    # ------------------------------------------------------------------
    @app.websocket("/ws")
    async def ws_events(websocket: WebSocket) -> None:
        with ctx.db_ro() as conn:
            if not ctx.auth_enabled:
                user = get_default_user(conn)
            else:
                tok = websocket.query_params.get("token", "").strip() or _extract_bearer_or_key(
                    websocket.headers
                )
                user = authenticate_api_token(conn, tok) if tok else None
                if user is None:
                    cookie_tok = websocket.cookies.get(SESSION_COOKIE, "")
                    user = verify_session(conn, cookie_tok) if cookie_tok else None

        if user is None:
            await websocket.close(code=1008)
            return

        await ctx.ws_mgr.connect(websocket, user.id)
        try:
            await websocket.send_json(
                {"type": "hello", "user": user.username, "scan": ctx.scan_mgr.status}
            )
            while True:
                msg = await websocket.receive_text()
                if msg.strip().lower() == "ping":
                    await websocket.send_json({"type": "pong", "ts": int(time.time())})
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            ctx.ws_mgr.disconnect(websocket)

    # ------------------------------------------------------------------
    # OPDS 1.2 Feed (Basic Auth at /opds/... AND Tokenized at /opds/t/{token}/...)
    # ------------------------------------------------------------------
    def _opds_prefixes(token: str | None) -> tuple[str, str]:
        if token:
            op = f"{ctx.base_prefix}/opds/t/{token}"
            return op, f"{op}/items"
        return f"{ctx.base_prefix}/opds", f"{ctx.base_prefix}/api/items"

    def _opds_root_handler(request: Request, token: str | None = None) -> Response:
        with ctx.db_ro() as conn:
            _require_user(request, conn, basic_challenge=token is None, path_token=token)
            libs = list_libraries(conn)
        op, _ = _opds_prefixes(token)
        return Response(content=build_root_feed(op, libs), media_type=NAV_MIME)

    def _opds_search_xml_handler(request: Request, token: str | None = None) -> Response:
        with ctx.db_ro() as conn:
            _require_user(request, conn, basic_challenge=token is None, path_token=token)
        op, _ = _opds_prefixes(token)
        return Response(content=build_opensearch_xml(op), media_type=OPENSEARCH_MIME)

    def _opds_library_handler(
        library_id: int,
        request: Request,
        limit: int = 50,
        offset: int = 0,
        token: str | None = None,
    ) -> Response:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            lib = get_library(conn, library_id)
            if not lib:
                raise HTTPException(status_code=404, detail="Library not found")
            op, ap = _opds_prefixes(token)
            if lib.get("series_count", 0) > 0:
                return Response(content=build_library_nav_feed(op, lib), media_type=NAV_MIME)
            total, items = list_items(
                conn,
                library_id=library_id,
                sort="added_desc",
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        xml_bytes = build_acquisition_feed(
            opds_prefix=op,
            asset_prefix=ap,
            title=lib["name"],
            feed_id=f"urn:pandashelf:opds:library:{library_id}",
            base_href=f"{op}/libraries/{library_id}",
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )
        return Response(content=xml_bytes, media_type=ACQ_MIME)

    def _opds_library_series_handler(
        library_id: int,
        request: Request,
        limit: int = 50,
        offset: int = 0,
        token: str | None = None,
    ) -> Response:
        with ctx.db_ro() as conn:
            _require_user(request, conn, basic_challenge=token is None, path_token=token)
            lib = get_library(conn, library_id)
            if not lib:
                raise HTTPException(status_code=404, detail="Library not found")
            total, rows = list_series(conn, library_id=library_id, limit=limit, offset=offset)
        op, ap = _opds_prefixes(token)
        xml_bytes = build_series_nav_feed(
            opds_prefix=op,
            asset_prefix=ap,
            title=f"{lib['name']} - Series",
            feed_id=f"urn:pandashelf:opds:library:{library_id}:series",
            base_href=f"{op}/libraries/{library_id}/series",
            series_rows=rows,
            total=total,
            limit=limit,
            offset=offset,
        )
        return Response(content=xml_bytes, media_type=NAV_MIME)

    def _opds_library_items_handler(
        library_id: int,
        request: Request,
        limit: int = 50,
        offset: int = 0,
        token: str | None = None,
    ) -> Response:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            lib = get_library(conn, library_id)
            if not lib:
                raise HTTPException(status_code=404, detail="Library not found")
            total, items = list_items(
                conn,
                library_id=library_id,
                sort="added_desc",
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        op, ap = _opds_prefixes(token)
        xml_bytes = build_acquisition_feed(
            opds_prefix=op,
            asset_prefix=ap,
            title=f"{lib['name']} - All Items",
            feed_id=f"urn:pandashelf:opds:library:{library_id}:items",
            base_href=f"{op}/libraries/{library_id}/items",
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )
        return Response(content=xml_bytes, media_type=ACQ_MIME)

    def _opds_series_handler(
        series_id: int,
        request: Request,
        limit: int = 100,
        offset: int = 0,
        token: str | None = None,
    ) -> Response:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            detail = get_series_detail(conn, series_id, user_id=user.id)
            if detail is None:
                raise HTTPException(status_code=404, detail="Series not found")
            total, items = list_items(
                conn,
                series_id=series_id,
                sort="order_asc",
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        op, ap = _opds_prefixes(token)
        xml_bytes = build_acquisition_feed(
            opds_prefix=op,
            asset_prefix=ap,
            title=detail["title"],
            feed_id=f"urn:pandashelf:opds:series:{series_id}",
            base_href=f"{op}/series/{series_id}",
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )
        return Response(content=xml_bytes, media_type=ACQ_MIME)

    def _opds_collection_handler(
        kind: str,
        request: Request,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
        token: str | None = None,
    ) -> Response:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            if kind == "continue":
                total = count_continue_reading(conn, user_id=user.id)
                items = list_continue_reading(conn, user_id=user.id, limit=limit, offset=offset)
                title = "Continue Reading"
                extra: dict[str, str] = {}
            elif kind == "favorites":
                total, items = list_items(
                    conn,
                    fav_only=True,
                    sort="added_desc",
                    limit=limit,
                    offset=offset,
                    user_id=user.id,
                )
                title = "Favorites"
                extra = {}
            elif kind == "search":
                total, items = list_items(
                    conn, q=q, sort="title_asc", limit=limit, offset=offset, user_id=user.id
                )
                title = f"Search: {q}" if q else "Search"
                extra = {"q": q} if q else {}
            else:
                total, items = list_items(
                    conn, sort="added_desc", limit=limit, offset=offset, user_id=user.id
                )
                title = "Recently Added"
                extra = {}
        op, ap = _opds_prefixes(token)
        xml_bytes = build_acquisition_feed(
            opds_prefix=op,
            asset_prefix=ap,
            title=title,
            feed_id=f"urn:pandashelf:opds:{kind}",
            base_href=f"{op}/{kind}",
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            extra_query=extra,
        )
        return Response(content=xml_bytes, media_type=ACQ_MIME)

    # Standard OPDS routes (HTTP Basic Auth / Session)
    app.add_api_route("/opds", _opds_root_handler, methods=["GET"])
    app.add_api_route("/opds/search.xml", _opds_search_xml_handler, methods=["GET"])
    app.add_api_route("/opds/libraries/{library_id}", _opds_library_handler, methods=["GET"])
    app.add_api_route(
        "/opds/libraries/{library_id}/series", _opds_library_series_handler, methods=["GET"]
    )
    app.add_api_route(
        "/opds/libraries/{library_id}/items", _opds_library_items_handler, methods=["GET"]
    )
    app.add_api_route("/opds/series/{series_id}", _opds_series_handler, methods=["GET"])

    @app.get("/opds/{kind}")
    def opds_collection(kind: str, request: Request, q: str = "", limit: int = 50, offset: int = 0):
        if kind not in ("recent", "continue", "favorites", "search"):
            raise HTTPException(status_code=404, detail="Unknown OPDS feed")
        return _opds_collection_handler(kind, request, q=q, limit=limit, offset=offset)

    # Tokenized OPDS routes (/opds/t/{token}/...)
    app.add_api_route("/opds/t/{token}", _opds_root_handler, methods=["GET"])
    app.add_api_route("/opds/t/{token}/search.xml", _opds_search_xml_handler, methods=["GET"])
    app.add_api_route(
        "/opds/t/{token}/libraries/{library_id}", _opds_library_handler, methods=["GET"]
    )
    app.add_api_route(
        "/opds/t/{token}/libraries/{library_id}/series",
        _opds_library_series_handler,
        methods=["GET"],
    )
    app.add_api_route(
        "/opds/t/{token}/libraries/{library_id}/items",
        _opds_library_items_handler,
        methods=["GET"],
    )
    app.add_api_route("/opds/t/{token}/series/{series_id}", _opds_series_handler, methods=["GET"])

    @app.get("/opds/t/{token}/items/{item_id}/cover")
    def opds_tok_cover(token: str, item_id: int, request: Request) -> FileResponse:
        return _serve_cover_fast(request, item_id, path_token=token)

    @app.get("/opds/t/{token}/items/{item_id}/download")
    def opds_tok_download(token: str, item_id: int, request: Request) -> FileResponse:
        with ctx.db_ro() as conn:
            _require_user(request, conn, path_token=token)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        return _serve_download(info, abs_path)

    @app.get("/opds/t/{token}/{kind}")
    def opds_tok_collection(
        token: str, kind: str, request: Request, q: str = "", limit: int = 50, offset: int = 0
    ):
        if kind not in ("recent", "continue", "favorites", "search"):
            raise HTTPException(status_code=404, detail="Unknown OPDS feed")
        return _opds_collection_handler(kind, request, q=q, limit=limit, offset=offset, token=token)

    # ------------------------------------------------------------------
    # Minimal Zero-JS Kindle Paperwhite HTML Catalog (/kindle & /kindle/t/{token})
    # ------------------------------------------------------------------
    def _kindle_prefixes(token: str | None) -> tuple[str, str]:
        if token:
            kp = f"{ctx.base_prefix}/kindle/t/{token}"
            return kp, f"{kp}/items"
        return f"{ctx.base_prefix}/kindle", f"{ctx.base_prefix}/api/items"

    def _kindle_home_handler(request: Request, token: str | None = None) -> HTMLResponse:
        with ctx.db_ro() as conn:
            _require_user(request, conn, basic_challenge=token is None, path_token=token)
            libs = list_libraries(conn)
        kp, _ = _kindle_prefixes(token)
        return HTMLResponse(render_kindle_home(kp, libs))

    def _kindle_library_handler(
        library_id: int,
        request: Request,
        view: str = "",
        limit: int = 30,
        offset: int = 0,
        token: str | None = None,
    ) -> HTMLResponse:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            lib = get_library(conn, library_id)
            if not lib:
                raise HTTPException(status_code=404, detail="Library not found")
            kp, dp = _kindle_prefixes(token)
            if lib.get("series_count", 0) > 0 and view != "items":
                total, rows = list_series(conn, library_id=library_id, limit=limit, offset=offset)
                return HTMLResponse(
                    render_kindle_series_list(
                        kindle_prefix=kp,
                        lib=lib,
                        series_rows=rows,
                        total=total,
                        limit=limit,
                        offset=offset,
                    )
                )
            total, items = list_items(
                conn,
                library_id=library_id,
                sort="added_desc",
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        switch_link = (
            (f"{kp}/libraries/{library_id}", f"Switch to Series ({lib['series_count']:,})")
            if lib.get("series_count", 0) > 0
            else None
        )
        return HTMLResponse(
            render_kindle_items_list(
                kindle_prefix=kp,
                download_prefix=dp,
                title=lib["name"],
                base_href=f"{kp}/libraries/{library_id}",
                items=items,
                total=total,
                limit=limit,
                offset=offset,
                switch_link=switch_link,
                extra_query={"view": "items"} if view == "items" else None,
            )
        )

    def _kindle_series_handler(
        series_id: int, request: Request, limit: int = 50, offset: int = 0, token: str | None = None
    ) -> HTMLResponse:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            detail = get_series_detail(conn, series_id, user_id=user.id)
            if detail is None:
                raise HTTPException(status_code=404, detail="Series not found")
            total, items = list_items(
                conn,
                series_id=series_id,
                sort="order_asc",
                limit=limit,
                offset=offset,
                user_id=user.id,
            )
        kp, dp = _kindle_prefixes(token)
        return HTMLResponse(
            render_kindle_items_list(
                kindle_prefix=kp,
                download_prefix=dp,
                title=detail["title"],
                subtitle=detail.get("summary") or detail.get("publisher") or "",
                base_href=f"{kp}/series/{series_id}",
                items=items,
                total=total,
                limit=limit,
                offset=offset,
            )
        )

    def _kindle_collection_handler(
        kind: str,
        request: Request,
        q: str = "",
        limit: int = 30,
        offset: int = 0,
        token: str | None = None,
    ) -> HTMLResponse:
        with ctx.db_ro() as conn:
            user = _require_user(request, conn, basic_challenge=token is None, path_token=token)
            if kind == "continue":
                total = count_continue_reading(conn, user_id=user.id)
                items = list_continue_reading(conn, user_id=user.id, limit=limit, offset=offset)
                title = "Continue Reading"
                extra: dict[str, str] = {}
            elif kind == "favorites":
                total, items = list_items(
                    conn,
                    fav_only=True,
                    sort="added_desc",
                    limit=limit,
                    offset=offset,
                    user_id=user.id,
                )
                title = "Favorites"
                extra = {}
            elif kind == "search":
                total, items = list_items(
                    conn, q=q, sort="title_asc", limit=limit, offset=offset, user_id=user.id
                )
                title = f"Search: {q}" if q else "Search"
                extra = {"q": q} if q else {}
            else:
                total, items = list_items(
                    conn, sort="added_desc", limit=limit, offset=offset, user_id=user.id
                )
                title = "Recently Added"
                extra = {}
        kp, dp = _kindle_prefixes(token)
        return HTMLResponse(
            render_kindle_items_list(
                kindle_prefix=kp,
                download_prefix=dp,
                title=title,
                base_href=f"{kp}/{kind}",
                items=items,
                total=total,
                limit=limit,
                offset=offset,
                query=q,
                extra_query=extra,
            )
        )

    app.add_api_route("/kindle", _kindle_home_handler, methods=["GET"])
    app.add_api_route("/kindle/libraries/{library_id}", _kindle_library_handler, methods=["GET"])
    app.add_api_route("/kindle/series/{series_id}", _kindle_series_handler, methods=["GET"])

    @app.get("/kindle/{kind}")
    def kindle_collection(
        kind: str, request: Request, q: str = "", limit: int = 30, offset: int = 0
    ):
        if kind not in ("recent", "continue", "favorites", "search"):
            raise HTTPException(status_code=404, detail="Unknown page")
        return _kindle_collection_handler(kind, request, q=q, limit=limit, offset=offset)

    app.add_api_route("/kindle/t/{token}", _kindle_home_handler, methods=["GET"])
    app.add_api_route(
        "/kindle/t/{token}/libraries/{library_id}", _kindle_library_handler, methods=["GET"]
    )
    app.add_api_route(
        "/kindle/t/{token}/series/{series_id}", _kindle_series_handler, methods=["GET"]
    )

    @app.get("/kindle/t/{token}/items/{item_id}/download")
    def kindle_tok_download(token: str, item_id: int, request: Request) -> FileResponse:
        with ctx.db_ro() as conn:
            _require_user(request, conn, path_token=token)
            info, abs_path = resolve_item_abs_path(conn, ctx.paths, ctx.libraries, item_id)
        return _serve_download(info, abs_path)

    @app.get("/kindle/t/{token}/{kind}")
    def kindle_tok_collection(
        token: str, kind: str, request: Request, q: str = "", limit: int = 30, offset: int = 0
    ):
        if kind not in ("recent", "continue", "favorites", "search"):
            raise HTTPException(status_code=404, detail="Unknown page")
        return _kindle_collection_handler(
            kind, request, q=q, limit=limit, offset=offset, token=token
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    # ------------------------------------------------------------------
    # Web Frontend Mount
    # ------------------------------------------------------------------
    web_dir = Path(__file__).resolve().parent / "web"
    if (web_dir / "index.html").is_file():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

        @app.get("/")
        def web_index() -> Response:
            if ctx.base_prefix:
                html_text = (web_dir / "index.html").read_text(encoding="utf-8")
                html_text = html_text.replace('href="./static/', f'href="{ctx.base_prefix}/static/')
                html_text = html_text.replace('src="./static/', f'src="{ctx.base_prefix}/static/')
                return HTMLResponse(html_text)
            return FileResponse(str(web_dir / "index.html"))
    else:

        @app.get("/")
        def landing() -> HTMLResponse:
            p = html.escape(ctx.base_prefix, quote=True)
            return HTMLResponse(
                f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>PandaShelf Server</title></head>
<body style="font-family:system-ui,sans-serif;max-width:640px;margin:48px auto;padding:0 16px;">
  <h1>PandaShelf Backend</h1>
  <p>Server is running. Available endpoints:</p>
  <ul>
    <li><a href="{p}/kindle">Kindle / Zero-JS Catalog</a></li>
    <li><a href="{p}/opds">OPDS 1.2 Feed</a></li>
    <li><a href="{p}/docs">Interactive REST API Docs</a></li>
  </ul>
</body></html>"""
            )

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="PandaShelf Optional Backend Server")
    parser.add_argument("--config", default=None, help="Path to pandashelf.toml")
    parser.add_argument("--base", default=None, help="Override base data directory")
    parser.add_argument("--host", default=None, help="Bind host (overrides [server].host)")
    parser.add_argument(
        "--port", type=int, default=None, help="Bind port (overrides [server].port)"
    )
    args = parser.parse_args()

    _require_server_deps()
    import uvicorn

    cfg_path = find_config_path(args.config)
    config = load_config(cfg_path)
    paths = resolve_paths(config, base_override=args.base)

    scfg = config.get("server", {})
    host = args.host or str(scfg.get("host") or "127.0.0.1")
    port = args.port or int(scfg.get("port") or 8080)

    forwarded_ips = os.environ.get("PANDASHELF_FORWARDED_ALLOW_IPS", "127.0.0.1,::1")
    app = create_app(paths, config)
    uvicorn.run(app, host=host, port=port, proxy_headers=True, forwarded_allow_ips=forwarded_ips)


if __name__ == "__main__":
    main()
