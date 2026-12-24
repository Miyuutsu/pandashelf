import {
  matchesKeySequence,
  openReader,
  setReaderCanEditFlags,
  setReaderKeys,
} from "./reader.js";

const BASE = window.location.pathname.replace(/\/+$/, "");

const UI_PREFS_KEY = "pandashelf_web_ui_prefs_v1";
const VALID_PAGE_SIZES = [24, 48, 72, 96];
const INFINITE_BATCH_SIZE = 48;
const COVER_MAX_CONCURRENT = 18;

const ITEM_SORTS = [
  ["posted_desc", "Posted (Newest)"],
  ["posted_asc", "Posted (Oldest)"],
  ["added_desc", "Recently Added"],
  ["rating_desc", "Rating (High)"],
  ["size_desc", "Size (Largest)"],
  ["size_asc", "Size (Smallest)"],
  ["title_asc", "Title (A-Z)"],
  ["title_desc", "Title (Z-A)"],
  ["pages_desc", "Most Pages"],
  ["random", "Random"],
];

const SERIES_SORTS = [
  ["title_asc", "Title (A-Z)"],
  ["title_desc", "Title (Z-A)"],
  ["updated_desc", "Recently Updated"],
  ["count_desc", "Most Volumes"],
];

function loadUiPrefs() {
  try {
    return JSON.parse(localStorage.getItem(UI_PREFS_KEY) || "{}");
  } catch {
    return {};
  }
}

function saveUiPrefs() {
  try {
    localStorage.setItem(
      UI_PREFS_KEY,
      JSON.stringify({
        viewLayout: state.viewLayout,
        thumbSize: state.thumbSize,
        showInfoPane: state.showInfoPane,
        itemSort: state.itemSort,
        seriesSort: state.seriesSort,
        pagingMode: state.pagingMode,
        pageSize: state.pageSize,
        nav: state.nav,
        libraryId: state.libraryId,
        libraryMode: state.libraryMode,
        favFolderId: state.favFolderId,
      }),
    );
  } catch {
    // ignore storage quota errors
  }
}

const _savedPrefs = loadUiPrefs();
const _initItemSort = ITEM_SORTS.some(([v]) => v === _savedPrefs.itemSort)
  ? _savedPrefs.itemSort
  : ITEM_SORTS.some(([v]) => v === _savedPrefs.sort)
    ? _savedPrefs.sort
    : "posted_desc";
const _initSeriesSort = SERIES_SORTS.some(([v]) => v === _savedPrefs.seriesSort)
  ? _savedPrefs.seriesSort
  : SERIES_SORTS.some(([v]) => v === _savedPrefs.sort)
    ? _savedPrefs.sort
    : "title_asc";

const state = {
  authEnabled: true,
  user: null,
  libraries: [],
  nav: "recent", // "recent" | "continue" | "favorites" | "library"
  libraryId: null,
  libraryMode: "series", // "series" | "items"
  seriesId: null,
  seriesDetail: null,
  q: "",
  category: "",
  categories: [],
  mediaType: "",
  includeHidden: false,
  itemSort: _initItemSort,
  seriesSort: _initSeriesSort,
  viewLayout: _savedPrefs.viewLayout === "list" ? "list" : "grid",
  thumbSize: Number(_savedPrefs.thumbSize) || 175,
  showInfoPane: Boolean(_savedPrefs.showInfoPane),
  infoItemId: null,
  detailCache: new Map(),
  keys: {},
  nsOrder: [],
  nsColors: {},
  includeTags: [],
  excludeTags: [],
  pagingMode: _savedPrefs.pagingMode === "infinite" ? "infinite" : "paged",
  pageSize: VALID_PAGE_SIZES.includes(Number(_savedPrefs.pageSize))
    ? Number(_savedPrefs.pageSize)
    : 48,
  offset: 0,
  total: 0,
  loadedItems: [],
  loadedIds: new Set(),
  loadedKind: "items",
  infiniteStartOffset: 0,
  infiniteResumePage: 1,
  isLoadingMore: false,
  hasMore: false,
  viewRequestSeq: 0,
  tagsRequestSeq: 0,
  categoriesRequestSeq: 0,
  detailRequestSeq: 0,
  infoRequestSeq: 0,
  matchRequestSeq: 0,
  lastScrollTop: 0,
  suppressAutoPrevUntil: 0,
  autoPrevCooldownUntil: 0,
  favFolders: [],
  favTotal: 0,
  favUnsorted: 0,
  favFolderId: null, // null = All Favorites, 0 = Unsorted, >0 = specific folder
  tags: [],
  tagNs: "",
  tagFilterText: "",
  ws: null,
  wsRetryMs: 2000,
};

const $ = (id) => document.getElementById(id);

function getActiveLimit() {
  return state.pagingMode === "infinite" ? INFINITE_BATCH_SIZE : state.pageSize;
}

function getActiveSort() {
  return isSeriesModeActive() ? state.seriesSort : state.itemSort;
}

function setActiveSort(val) {
  if (isSeriesModeActive()) {
    state.seriesSort = SERIES_SORTS.some(([v]) => v === val) ? val : SERIES_SORTS[0][0];
  } else {
    state.itemSort = ITEM_SORTS.some(([v]) => v === val) ? val : ITEM_SORTS[0][0];
  }
}

function isInfoPaneVisible() {
  return Boolean(state.showInfoPane && !window.matchMedia?.("(max-width: 1080px)")?.matches);
}

function scrollMainToTop() {
  const scroller = $("main-scroll");
  if (scroller) {
    scroller.scrollTop = 0;
    state.lastScrollTop = 0;
  }
}

function getFirstVisibleGlobalIndex() {
  const scroller = $("main-scroll");
  const grid = $("grid-container");
  const fallback = state.pagingMode === "infinite" ? state.infiniteStartOffset : state.offset;
  if (!scroller || !grid) return fallback;
  const topEdge = scroller.getBoundingClientRect().top + 8;
  const els = grid.querySelectorAll("[data-global-idx]");
  for (const el of els) {
    const rect = el.getBoundingClientRect();
    if (rect.bottom > topEdge) {
      const idx = Number.parseInt(el.dataset.globalIdx, 10);
      if (Number.isFinite(idx) && idx >= 0) return idx;
    }
  }
  return fallback;
}

function esc(val) {
  return String(val ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function fmtSize(bytes) {
  if (!bytes) return "";
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

function fmtDate(ts) {
  if (!ts) return "";
  return new Date(ts * 1000).toLocaleDateString();
}

let toastTimer = null;
function showToast(msg, ms = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), ms);
}

async function copyInputValue(inp) {
  const text = inp?.value || "";
  if (!text) return;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      showToast("Copied to clipboard.");
      return;
    }
  } catch {
    // Fall back to execCommand for plain-HTTP LAN origins
  }
  try {
    inp.focus();
    inp.select();
    inp.setSelectionRange?.(0, text.length);
    const ok = document.execCommand("copy");
    showToast(ok ? "Copied to clipboard." : "Select and copy manually.", 2600);
  } catch {
    showToast("Copy unavailable; please copy manually.", 3000);
  }
}

async function apiFetch(path, opts = {}) {
  const res = await fetch(`${BASE}${path}`, {
    credentials: "same-origin",
    headers: {
      ...(opts.body ? { "Content-Type": "application/json" } : {}),
      ...(opts.headers || {}),
    },
    ...opts,
  });
  if (res.status === 401) {
    showAuthOverlay(false);
    throw new Error("Authentication required");
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data?.detail) detail = data.detail;
    } catch {
      // ignore non-JSON error body
    }
    throw new Error(detail);
  }
  return res.json();
}

function isAdminUser() {
  return !state.authEnabled || state.user?.role === "admin";
}

function getLibraryExternalProviders(libraryId) {
  const lib = state.libraries.find((l) => l.id === libraryId);
  return Array.isArray(lib?.external_providers) ? lib.external_providers : [];
}

function invalidateDetailCache(itemId = null) {
  if (itemId === null) {
    state.detailCache.clear();
    if (isInfoPaneVisible() && state.infoItemId) {
      populateInfoPane(state.infoItemId, true);
    }
    return;
  }
  state.detailCache.delete(itemId);
  if (isInfoPaneVisible() && state.infoItemId === itemId) {
    populateInfoPane(itemId, true);
  }
}

function syncInfoPaneSelection(items) {
  if (!isInfoPaneVisible()) return;
  if (items.length && !items.some((x) => x.id === state.infoItemId)) {
    populateInfoPane(items[0].id);
  } else if (!items.length) {
    state.infoItemId = null;
    $("info-pane-body").innerHTML = `<div class="muted">No item selected.</div>`;
  }
}

// ------------------------------------------------------------------
// Auth & Boot
// ------------------------------------------------------------------
function showAuthOverlay(needsSetup) {
  if (state.ws) {
    const oldWs = state.ws;
    state.ws = null;
    oldWs.close();
  }
  closeFavFolderPopover();
  $("app-shell").classList.add("hidden");
  $("auth-overlay").classList.remove("hidden");
  $("setup-hint").classList.toggle("hidden", !needsSetup);
  $("login-error").classList.add("hidden");
  $("login-user").focus();
}

async function boot() {
  try {
    const status = await fetch(`${BASE}/api/auth/status`, {
      credentials: "same-origin",
    }).then((r) => r.json());

    state.authEnabled = Boolean(status.auth_enabled);
    state.user = status.user;
    state.keys = status.keys || {};
    state.nsOrder = Array.isArray(status.ns_order) ? status.ns_order : [];
    state.nsColors = status.ns_colors || {};
    setReaderKeys(state.keys);
    setReaderCanEditFlags(isAdminUser());
    $("btn-logout").classList.toggle("hidden", !state.authEnabled);
    $("btn-scan").classList.toggle("hidden", !isAdminUser());

    if (state.authEnabled && !status.authenticated) {
      showAuthOverlay(Boolean(status.needs_setup));
      return;
    }

    const nsSel = $("tag-ns-select");
    nsSel.innerHTML = [
      `<option value="">All Tags</option>`,
      ...state.nsOrder.map((ns) => `<option value="${esc(ns)}">${esc(ns)}</option>`),
    ].join("");
    nsSel.value = state.tagNs;

    $("thumb-size-slider").value = String(state.thumbSize);
    document.documentElement.style.setProperty("--thumb-min", `${state.thumbSize}px`);
    $("chk-info-pane").checked = state.showInfoPane;
    $("info-pane").classList.toggle("hidden", !state.showInfoPane);
    $("chk-show-hidden").checked = state.includeHidden;
    $("page-size-select").value = String(state.pageSize);

    $("auth-overlay").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    if (isMobileViewport()) {
      $("sidebar").classList.add("collapsed");
      syncSidebarBackdrop();
    }
    setupInfiniteObserver();
    setupCoverObserver();
    setupScrollControls();
    await loadLibraries();
    await loadFavoriteFolders();
    const savedPrefs = loadUiPrefs();
    if (
      savedPrefs.nav === "library" &&
      state.libraries.some((l) => l.id === Number(savedPrefs.libraryId))
    ) {
      state.nav = "library";
      state.libraryId = Number(savedPrefs.libraryId);
      const lib = state.libraries.find((l) => l.id === state.libraryId);
      if (savedPrefs.libraryMode === "items" || savedPrefs.libraryMode === "series") {
        state.libraryMode =
          savedPrefs.libraryMode === "series" && (lib?.series_count || 0) === 0
            ? "items"
            : savedPrefs.libraryMode;
      } else {
        state.libraryMode = (lib?.series_count || 0) > 0 ? "series" : "items";
      }
    } else if (["recent", "continue", "favorites"].includes(savedPrefs.nav)) {
      state.nav = savedPrefs.nav;
      if (state.nav === "favorites") {
        const savedFid = savedPrefs.favFolderId;
        if (savedFid === 0) {
          state.favFolderId = 0;
        } else if (
          savedFid !== null &&
          savedFid !== undefined &&
          state.favFolders.some((f) => f.id === Number(savedFid))
        ) {
          state.favFolderId = Number(savedFid);
        }
      }
    }
    updateNavActiveClasses();
    await loadCategories();
    await loadView();
    connectWebSocket();
  } catch (err) {
    showToast(`Failed to connect: ${err.message}`, 4000);
  }
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = $("login-error");
  errEl.classList.add("hidden");
  try {
    const res = await fetch(`${BASE}/api/auth/login`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("login-user").value.trim(),
        password: $("login-pass").value,
      }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || "Login failed");
    }
    $("login-pass").value = "";
    await boot();
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
});

$("btn-logout").addEventListener("click", async () => {
  try {
    await apiFetch("/api/auth/logout", { method: "POST" });
  } catch {
    // ignore
  }
  state.detailCache.clear();
  state.favFolders = [];
  state.favTotal = 0;
  state.favUnsorted = 0;
  state.favFolderId = null;
  showAuthOverlay(false);
});

// ------------------------------------------------------------------
// WebSocket Live Events
// ------------------------------------------------------------------
function updateScanBadge(scan) {
  const badge = $("scan-badge");
  const btn = $("btn-scan");
  if (scan?.running) {
    badge.textContent = scan.last_message || "Scanning...";
    badge.classList.remove("hidden");
    btn.disabled = true;
  } else {
    badge.classList.add("hidden");
    btn.disabled = false;
  }
}

function connectWebSocket() {
  if (state.ws) {
    const prev = state.ws;
    state.ws = null;
    prev.close();
  }
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${window.location.host}${BASE}/ws`);
  state.ws = ws;

  ws.onopen = () => {
    state.wsRetryMs = 2000;
  };

  ws.onmessage = (ev) => {
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }
    if (msg.type === "hello") {
      updateScanBadge(msg.scan);
    } else if (msg.type === "scan_progress") {
      updateScanBadge({ running: true, last_message: msg.message });
    } else if (msg.type === "scan_complete") {
      updateScanBadge({ running: false });
      showToast(msg.summary || "Library scan complete.", 3500);
      invalidateDetailCache(null);
      loadLibraries();
      loadFavoriteFolders();
      loadCategories();
      loadView();
    } else if (msg.type === "scan_error") {
      updateScanBadge({ running: false });
      showToast(`Scan error: ${msg.error}`, 4500);
    } else if (msg.type === "progress_updated") {
      if (msg.item_id) {
        invalidateDetailCache(Number(msg.item_id));
      }
      if (
        $("reader-overlay").classList.contains("hidden") &&
        (state.pagingMode !== "infinite" || state.nav === "continue")
      ) {
        loadView();
      }
    }
  };

  ws.onclose = () => {
    if (state.ws === ws) {
      state.ws = null;
      setTimeout(() => {
        if (!$("app-shell").classList.contains("hidden")) {
          connectWebSocket();
        }
      }, state.wsRetryMs);
      state.wsRetryMs = Math.min(15000, state.wsRetryMs * 1.5);
    }
  };
}

// ------------------------------------------------------------------
// Sidebar: Favorite Folders, Libraries & Tags
// ------------------------------------------------------------------
async function loadLibraries() {
  const data = await apiFetch("/api/libraries");
  state.libraries = data.libraries || [];
  updateScanBadge(data.scan);
  renderLibraryNav();
}

function renderLibraryNav() {
  const nav = $("library-nav");
  if (!state.libraries.length) {
    nav.innerHTML = `<div class="muted" style="padding:6px 9px;font-size:12px;">No libraries configured</div>`;
    return;
  }
  nav.innerHTML = state.libraries
    .map((lib) => {
      const active = state.nav === "library" && state.libraryId === lib.id;
      const count = lib.series_count > 0 ? `${lib.series_count}s` : `${lib.item_count}`;
      return `
        <button class="nav-item ${active ? "active" : ""}" data-lib-id="${lib.id}">
          <span>${esc(lib.name)}</span>
          <span class="nav-count">${esc(count)}</span>
        </button>
      `;
    })
    .join("");
}

async function loadFavoriteFolders() {
  try {
    const data = await apiFetch("/api/favorites/folders");
    state.favFolders = Array.isArray(data.folders) ? data.folders : [];
    state.favTotal = Number(data.total_favorites || 0);
    state.favUnsorted = Number(data.unsorted_count || 0);
    if (
      state.favFolderId !== null &&
      state.favFolderId > 0 &&
      !state.favFolders.some((f) => f.id === state.favFolderId)
    ) {
      state.favFolderId = null;
    }
    renderFavoriteFolders();
  } catch {
    // ignore transient load errors
  }
}

function renderFavoriteFolders() {
  const nav = $("fav-folder-nav");
  if (!nav) return;
  const unsortedActive = state.nav === "favorites" && state.favFolderId === 0;
  const rows = [
    `
      <div class="fav-folder-row">
        <button class="nav-item ${unsortedActive ? "active" : ""}" data-fav-folder="0">
          <span>Unsorted</span>
          <span class="nav-count">${state.favUnsorted.toLocaleString()}</span>
        </button>
      </div>
    `,
    ...state.favFolders.map((f) => {
      const active = state.nav === "favorites" && state.favFolderId === f.id;
      return `
        <div class="fav-folder-row">
          <button class="nav-item ${active ? "active" : ""}" data-fav-folder="${f.id}" title="${esc(f.name)}">
            <span>${esc(f.name)}</span>
            <span class="nav-count">${Number(f.item_count || 0).toLocaleString()}</span>
          </button>
          <span class="fav-folder-actions">
            <button class="fav-act-btn" data-rename-folder="${f.id}" title="Rename folder">&#9998;</button>
            <button class="fav-act-btn danger" data-delete-folder="${f.id}" title="Delete folder (items move to Unsorted)">&times;</button>
          </span>
        </div>
      `;
    }),
  ];
  nav.innerHTML = rows.join("");
}

function updateNavActiveClasses() {
  document.querySelectorAll("#quick-nav .nav-item").forEach((el) => {
    const isFavAll =
      state.nav === "favorites" && el.dataset.nav === "favorites" && state.favFolderId === null;
    const isOther = el.dataset.nav !== "favorites" && state.nav === el.dataset.nav;
    el.classList.toggle("active", isFavAll || isOther);
  });
  renderFavoriteFolders();
  renderLibraryNav();
}

async function loadCategories() {
  const reqSeq = ++state.categoriesRequestSeq;
  const params = new URLSearchParams();
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  const qs = params.toString();
  const data = await apiFetch(`/api/categories${qs ? `?${qs}` : ""}`);
  if (reqSeq !== state.categoriesRequestSeq) return;
  state.categories = data.categories || [];
  if (state.category && !state.categories.includes(state.category)) {
    state.category = "";
  }
  const sel = $("category-filter");
  sel.innerHTML = [
    `<option value="">All Categories</option>`,
    ...state.categories.map(
      (c) => `<option value="${esc(c)}" ${c === state.category ? "selected" : ""}>${esc(c)}</option>`,
    ),
  ].join("");
}

async function loadTags() {
  const reqSeq = ++state.tagsRequestSeq;
  const params = new URLSearchParams({ limit: "200" });
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  if (state.seriesId !== null) {
    params.set("series_id", String(state.seriesId));
  }
  if (state.nav === "favorites") {
    params.set("fav_only", "true");
    if (state.favFolderId !== null) {
      params.set("fav_folder_id", String(state.favFolderId));
    }
  }
  if (state.includeHidden) {
    params.set("include_hidden", "true");
  }
  if (state.category) params.set("category", state.category);
  if (state.mediaType) params.set("media_type", state.mediaType);
  if (state.q) params.set("item_q", state.q);
  for (const t of state.includeTags) params.append("include_tag", t);
  for (const t of state.excludeTags) params.append("exclude_tag", t);
  if (state.tagNs) params.set("ns", state.tagNs);
  if (state.tagFilterText.trim()) {
    params.set("q", state.tagFilterText.trim());
  }
  const data = await apiFetch(`/api/tags?${params}`);
  if (reqSeq !== state.tagsRequestSeq) return;
  state.tags = data.tags || [];
  renderTags();
}

function tagPillHtml(t, attrName) {
  const bg = state.nsColors[t.ns] || "rgba(140, 140, 150, 0.20)";
  const isInc = state.includeTags.includes(t.full_tag);
  const isExc = state.excludeTags.includes(t.full_tag);
  const cls = isInc ? "tag-inc" : isExc ? "tag-exc" : "";
  const prefix = isInc ? "+ " : isExc ? "- " : "";
  return `<button class="detail-tag ${cls}" style="background:${esc(bg)};" ${attrName}="${esc(t.full_tag)}" title="Left-click: include | Right-click: exclude">${esc(prefix + t.full_tag)}</button>`;
}

function renderTags() {
  const list = $("tag-list");
  if (!state.tags.length) {
    list.innerHTML = `<div class="muted" style="font-size:12px;padding:4px;">No tags</div>`;
    return;
  }
  list.innerHTML = state.tags
    .map((t) => {
      const inc = state.includeTags.includes(t.full_tag);
      const exc = state.excludeTags.includes(t.full_tag);
      const cls = inc ? "included" : exc ? "excluded" : "";
      return `
        <div class="tag-row">
          <button class="tag-btn ${cls}" data-tag-inc="${esc(t.full_tag)}" title="${esc(t.full_tag)}">
            <span>${esc(t.full_tag)}</span>
            <span class="muted">${t.count}</span>
          </button>
          <button class="tag-excl-btn" data-tag-exc="${esc(t.full_tag)}" title="Exclude ${esc(t.full_tag)}">&minus;</button>
        </div>
      `;
    })
    .join("");
}

function toggleIncludeTag(tag) {
  state.excludeTags = state.excludeTags.filter((t) => t !== tag);
  if (state.includeTags.includes(tag)) {
    state.includeTags = state.includeTags.filter((t) => t !== tag);
  } else {
    state.includeTags.push(tag);
  }
  if (state.nav === "library" && state.libraryMode === "series" && state.includeTags.length > 1) {
    state.libraryMode = "items";
  }
  state.offset = 0;
  renderTags();
  loadView();
  if (isInfoPaneVisible() && state.infoItemId) {
    populateInfoPane(state.infoItemId);
  }
}

function toggleExcludeTag(tag) {
  state.includeTags = state.includeTags.filter((t) => t !== tag);
  if (state.excludeTags.includes(tag)) {
    state.excludeTags = state.excludeTags.filter((t) => t !== tag);
  } else {
    state.excludeTags.push(tag);
  }
  if (state.nav === "library" && state.libraryMode === "series") {
    state.libraryMode = "items";
  }
  state.offset = 0;
  renderTags();
  loadView();
  if (isInfoPaneVisible() && state.infoItemId) {
    populateInfoPane(state.infoItemId);
  }
}

// ------------------------------------------------------------------
// Main View Loading & Rendering
// ------------------------------------------------------------------
function isSeriesModeActive() {
  return (
    state.nav === "library" &&
    state.seriesId === null &&
    state.libraryMode === "series" &&
    !state.mediaType &&
    !state.category &&
    state.excludeTags.length === 0 &&
    state.includeTags.length <= 1
  );
}

function syncToolbarControls() {
  const lib = state.libraries.find((l) => l.id === state.libraryId);
  const showSwitch = state.nav === "library" && state.seriesId === null && (lib?.series_count || 0) > 0;
  $("view-switch").classList.toggle("hidden", !showSwitch);
  document.querySelectorAll("#view-switch .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mode === state.libraryMode);
  });

  $("btn-back").classList.toggle("hidden", state.seriesId === null);

  const seriesMode = isSeriesModeActive();
  const options = seriesMode ? SERIES_SORTS : ITEM_SORTS;
  const activeSort = getActiveSort();
  const sortSel = $("sort-select");
  sortSel.innerHTML = options
    .map(([v, label]) => `<option value="${v}" ${v === activeSort ? "selected" : ""}>${label}</option>`)
    .join("");

  const hideItemFilters = seriesMode || state.nav === "continue" || state.seriesId !== null;
  $("category-filter").classList.toggle("hidden", hideItemFilters || !state.categories.length);
  $("media-filter").classList.toggle("hidden", hideItemFilters);
  sortSel.classList.toggle("hidden", state.nav === "continue" || state.seriesId !== null);

  $("layout-switch").classList.toggle("hidden", seriesMode);
  document.querySelectorAll("#layout-switch .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.layout === state.viewLayout);
  });
  $("thumb-size-slider").classList.toggle("hidden", !seriesMode && state.viewLayout === "list");

  const inSingleSeries = state.seriesId !== null;
  $("paging-switch").classList.toggle("hidden", inSingleSeries);
  document.querySelectorAll("#paging-switch .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.paging === state.pagingMode);
  });
  $("page-size-select").classList.toggle("hidden", inSingleSeries || state.pagingMode !== "paged");
  $("page-size-select").value = String(state.pageSize);
  renderActiveFilters();
}

function renderActiveFilters() {
  const wrap = $("active-filters");
  const chips = [];
  if (state.q) {
    chips.push(`<span class="chip">Search: "${esc(state.q)}" <button data-clear-q="1">&times;</button></span>`);
  }
  for (const t of state.includeTags) {
    chips.push(`<span class="chip inc">+${esc(t)} <button data-rm-inc="${esc(t)}">&times;</button></span>`);
  }
  for (const t of state.excludeTags) {
    chips.push(`<span class="chip exc">-${esc(t)} <button data-rm-exc="${esc(t)}">&times;</button></span>`);
  }
  wrap.innerHTML = chips.join("");
  wrap.classList.toggle("hidden", chips.length === 0);
}

let infiniteObserver = null;
let coverObserver = null;
const coverVisible = new Set();
let coverInFlight = 0;
let coverGeneration = 0;
let coverPumpTimer = null;
let coverPumpDue = 0;
let scrollControlsBound = false;

function setupInfiniteObserver() {
  if (infiniteObserver) infiniteObserver.disconnect();
  const rootEl = $("main-scroll");
  const sentinel = $("infinite-status");
  if (!rootEl || !sentinel || typeof IntersectionObserver === "undefined") return;
  infiniteObserver = new IntersectionObserver(
    (entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        loadMore();
      }
    },
    { root: rootEl, rootMargin: "400px 0px" },
  );
  infiniteObserver.observe(sentinel);
}

function setupCoverObserver() {
  if (coverObserver) coverObserver.disconnect();
  const rootEl = $("main-scroll");
  if (!rootEl || typeof IntersectionObserver === "undefined") return;
  coverObserver = new IntersectionObserver(
    (entries) => {
      let added = false;
      for (const entry of entries) {
        const img = entry.target;
        if (entry.isIntersecting) {
          if (!img.dataset.coverState) {
            coverVisible.add(img);
            added = true;
          }
        } else {
          coverVisible.delete(img);
        }
      }
      if (added) scheduleCoverPump(25);
    },
    { root: rootEl, rootMargin: "250px 0px" },
  );
}

function resetCoverQueue() {
  coverGeneration += 1;
  coverInFlight = 0;
  coverVisible.clear();
  clearTimeout(coverPumpTimer);
  coverPumpTimer = null;
  coverPumpDue = 0;
  setupCoverObserver();
}

function observePendingCovers() {
  const grid = $("grid-container");
  if (!grid) return;
  const imgs = grid.querySelectorAll("img[data-cover-src]:not([data-cover-observed])");
  if (!coverObserver) {
    for (const img of imgs) {
      img.dataset.coverObserved = "1";
      img.src = img.dataset.coverSrc;
    }
    return;
  }
  for (const img of imgs) {
    img.dataset.coverObserved = "1";
    coverObserver.observe(img);
  }
}

function scheduleCoverPump(delayMs = 0) {
  const wait = Math.max(0, delayMs);
  const due = Date.now() + wait;
  if (coverPumpTimer !== null && coverPumpDue <= due) {
    return;
  }
  if (coverPumpTimer !== null) {
    clearTimeout(coverPumpTimer);
  }
  coverPumpDue = due;
  coverPumpTimer = setTimeout(() => {
    coverPumpTimer = null;
    coverPumpDue = 0;
    pumpCoverQueue();
  }, wait);
}

function pumpCoverQueue() {
  while (coverInFlight < COVER_MAX_CONCURRENT && coverVisible.size > 0) {
    const nextImg = coverVisible.values().next().value;
    coverVisible.delete(nextImg);
    if (!nextImg || !nextImg.isConnected || nextImg.dataset.coverState) {
      continue;
    }
    startCoverLoad(nextImg);
  }
}

function startCoverLoad(img) {
  const url = img.dataset.coverSrc;
  if (!url) return;
  const gen = coverGeneration;
  img.dataset.coverState = "loading";
  coverInFlight += 1;

  const finish = () => {
    if (gen !== coverGeneration) return;
    coverInFlight = Math.max(0, coverInFlight - 1);
    img.onload = null;
    img.onerror = null;
    pumpCoverQueue();
  };

  img.onload = () => {
    if (gen !== coverGeneration) return;
    img.dataset.coverState = "loaded";
    if (coverObserver) coverObserver.unobserve(img);
    finish();
  };

  img.onerror = () => {
    if (gen !== coverGeneration) return;
    img.dataset.coverState = "error";
    if (coverObserver) coverObserver.unobserve(img);
    if (img.isConnected) {
      if (img.dataset.coverKind === "series") {
        img.remove();
      } else {
        img.outerHTML = '<div class="cover-placeholder">No Cover</div>';
      }
    }
    finish();
  };

  img.src = url;
}

function updateScrollTopButton() {
  const btn = $("btn-scroll-top");
  const scroller = $("main-scroll");
  if (!btn || !scroller) return;
  const inInfinite = state.pagingMode === "infinite" && state.seriesId === null;
  const scrolledDown = scroller.scrollTop > 350;
  const resumed = state.infiniteStartOffset > 0;
  if (!inInfinite || (!scrolledDown && !resumed)) {
    btn.classList.add("hidden");
    return;
  }
  if (scroller.scrollTop <= 120 && resumed) {
    btn.innerHTML = "&uarr; #1";
    btn.title = "Jump to item #1";
  } else {
    btn.innerHTML = "&uarr; Top";
    btn.title = "Jump to top";
  }
  btn.classList.remove("hidden");
}

function setupScrollControls() {
  if (scrollControlsBound) return;
  const scroller = $("main-scroll");
  if (!scroller) return;
  scrollControlsBound = true;

  scroller.addEventListener(
    "scroll",
    () => {
      const curTop = scroller.scrollTop;
      const scrollingUp = curTop < state.lastScrollTop;
      state.lastScrollTop = curTop;
      updateScrollTopButton();

      const now = Date.now();
      if (
        scrollingUp &&
        curTop <= 260 &&
        state.pagingMode === "infinite" &&
        state.seriesId === null &&
        state.infiniteStartOffset > 0 &&
        !state.isLoadingMore &&
        now >= state.suppressAutoPrevUntil &&
        now >= state.autoPrevCooldownUntil
      ) {
        loadPrevious();
      }
    },
    { passive: true },
  );

  scroller.addEventListener(
    "wheel",
    (e) => {
      const now = Date.now();
      if (
        e.deltaY < 0 &&
        scroller.scrollTop <= 2 &&
        state.pagingMode === "infinite" &&
        state.seriesId === null &&
        state.infiniteStartOffset > 0 &&
        !state.isLoadingMore &&
        now >= state.suppressAutoPrevUntil &&
        now >= state.autoPrevCooldownUntil
      ) {
        loadPrevious();
      }
    },
    { passive: true },
  );
}

function updateInfiniteResumeBar() {
  const bar = $("infinite-resume-bar");
  if (
    !bar ||
    state.pagingMode !== "infinite" ||
    state.seriesId !== null ||
    state.infiniteStartOffset <= 0
  ) {
    bar?.classList.add("hidden");
    return;
  }
  const firstItem = state.infiniteStartOffset + 1;
  bar.innerHTML = `
    <span class="muted">Resumed from page ${state.infiniteResumePage.toLocaleString()} (item #${firstItem.toLocaleString()}) &mdash; scroll up to load earlier</span>
    <span class="infinite-resume-actions">
      <button class="btn" data-inf-prev="1" ${state.isLoadingMore ? "disabled" : ""}>&laquo; Load earlier</button>
      <button class="btn" data-inf-top="1" ${state.isLoadingMore ? "disabled" : ""}>Start from #1</button>
    </span>
  `;
  bar.classList.remove("hidden");
}

function updateInfiniteStatus() {
  const el = $("infinite-status");
  if (state.pagingMode !== "infinite" || state.seriesId !== null || state.total === 0) {
    el.classList.add("hidden");
    return;
  }
  const rangeStart = state.infiniteStartOffset + 1;
  const rangeEnd = Math.min(state.total, state.infiniteStartOffset + state.loadedItems.length);
  if (state.isLoadingMore) {
    el.textContent = "Loading more...";
    el.classList.remove("hidden");
  } else if (state.hasMore) {
    el.textContent =
      state.infiniteStartOffset > 0
        ? `Showing ${rangeStart.toLocaleString()}–${rangeEnd.toLocaleString()} of ${state.total.toLocaleString()} — scroll for more`
        : `Loaded ${state.loadedItems.length.toLocaleString()} of ${state.total.toLocaleString()} — scroll for more`;
    el.classList.remove("hidden");
  } else if (state.infiniteStartOffset > 0) {
    el.textContent = `Reached end (${rangeStart.toLocaleString()}–${rangeEnd.toLocaleString()} of ${state.total.toLocaleString()})`;
    el.classList.remove("hidden");
  } else if (state.total > INFINITE_BATCH_SIZE) {
    el.textContent = `Showing all ${state.loadedItems.length.toLocaleString()} results`;
    el.classList.remove("hidden");
  } else {
    el.classList.add("hidden");
  }
}

function scheduleInfiniteCheck() {
  requestAnimationFrame(() => {
    if (
      state.pagingMode !== "infinite" ||
      state.seriesId !== null ||
      !state.hasMore ||
      state.isLoadingMore
    ) {
      return;
    }
    const rootEl = $("main-scroll");
    const sentinel = $("infinite-status");
    if (!rootEl || !sentinel || sentinel.classList.contains("hidden")) return;
    const rootRect = rootEl.getBoundingClientRect();
    const sentRect = sentinel.getBoundingClientRect();
    if (sentRect.top <= rootRect.bottom + 400) {
      loadMore();
    }
  });
}

async function fetchViewBatch(limit, offset) {
  if (state.nav === "continue") {
    const params = new URLSearchParams({
      limit: String(limit),
      offset: String(offset),
    });
    const data = await apiFetch(`/api/items/continue?${params}`);
    const total = data.total ?? (data.items || []).length;
    return {
      kind: "items",
      title: "Continue Reading",
      countText: `${total.toLocaleString()} item(s)`,
      total,
      rows: data.items || [],
    };
  }

  if (isSeriesModeActive()) {
    const lib = state.libraries.find((l) => l.id === state.libraryId);
    const params = new URLSearchParams({
      library_id: String(state.libraryId),
      sort: state.seriesSort,
      limit: String(limit),
      offset: String(offset),
    });
    if (state.q) params.set("q", state.q);
    if (state.includeTags.length === 1) params.set("tag", state.includeTags[0]);
    const data = await apiFetch(`/api/series?${params}`);
    const total = data.total || 0;
    return {
      kind: "series",
      title: lib ? `${lib.name}` : "Series",
      countText: `${total.toLocaleString()} series`,
      total,
      rows: data.series || [],
    };
  }

  const params = new URLSearchParams({
    sort: state.itemSort,
    limit: String(limit),
    offset: String(offset),
  });
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  if (state.nav === "favorites") {
    params.set("fav_only", "true");
    if (state.favFolderId !== null) {
      params.set("fav_folder_id", String(state.favFolderId));
    }
  }
  if (state.includeHidden) {
    params.set("include_hidden", "true");
  }
  if (state.q) params.set("q", state.q);
  if (state.category) params.set("category", state.category);
  if (state.mediaType) params.set("media_type", state.mediaType);
  for (const t of state.includeTags) params.append("include_tag", t);
  for (const t of state.excludeTags) params.append("exclude_tag", t);

  const data = await apiFetch(`/api/items?${params}`);
  const total = data.total || 0;
  let title = "Recently Added";
  if (state.nav === "favorites") {
    if (state.favFolderId === 0) {
      title = "Favorites — Unsorted";
    } else if (state.favFolderId !== null && state.favFolderId > 0) {
      const folder = state.favFolders.find((f) => f.id === state.favFolderId);
      title = folder ? `★ ${folder.name}` : "Favorites";
    } else {
      title = "Favorites";
    }
  } else if (state.nav === "library") {
    const lib = state.libraries.find((l) => l.id === state.libraryId);
    title = lib ? lib.name : "Library";
  }
  return {
    kind: "items",
    title,
    countText: `${total.toLocaleString()} items`,
    total,
    rows: data.items || [],
  };
}

async function loadView() {
  const reqSeq = ++state.viewRequestSeq;
  state.isLoadingMore = false;
  state.hasMore = false;
  state.infiniteStartOffset = 0;
  syncToolbarControls();

  const grid = $("grid-container");
  const banner = $("series-banner");
  const empty = $("empty-state");
  const pager = $("pagination");
  const infEl = $("infinite-status");

  banner.classList.add("hidden");
  empty.classList.add("hidden");
  infEl.classList.add("hidden");
  $("infinite-resume-bar")?.classList.add("hidden");
  grid.innerHTML = `<div class="muted">Loading...</div>`;

  try {
    if (state.seriesId !== null) {
      const detail = await apiFetch(`/api/series/${state.seriesId}`);
      if (reqSeq !== state.viewRequestSeq) return;
      state.seriesDetail = detail;
      state.total = detail.items.length;
      state.loadedItems = [...detail.items];
      state.loadedIds = new Set(detail.items.map((x) => x.id));
      state.loadedKind = "items";
      $("view-title").textContent = detail.title;
      $("view-count").textContent = `${detail.items.length.toLocaleString()} volume(s)`;

      const coverHtml = detail.cover_item_id
        ? `<img src="${BASE}/api/items/${detail.cover_item_id}/cover" alt="" loading="lazy">`
        : "";
      const extProvs = getLibraryExternalProviders(detail.library_id);
      const bannerBtns = [];
      if (isAdminUser()) {
        bannerBtns.push(
          `<button class="btn" data-edit-series="${detail.id}">Edit Metadata</button>`,
        );
        if (extProvs.length > 0) {
          bannerBtns.push(
            `<button class="btn primary" data-match-series="${detail.id}">Match Metadata</button>`,
          );
        }
      }

      banner.innerHTML = `
        ${coverHtml}
        <div>
          <h3>${esc(detail.title)}</h3>
          <div class="muted">${esc([detail.publisher, detail.status].filter(Boolean).join(" • "))}</div>
          ${detail.summary ? `<p>${esc(detail.summary)}</p>` : ""}
          ${bannerBtns.length ? `<div class="series-banner-actions">${bannerBtns.join("")}</div>` : ""}
        </div>
      `;
      banner.classList.remove("hidden");
      renderItemCards(detail.items, "replace", 0);
      pager.classList.add("hidden");
      loadTags();
      syncInfoPaneSelection(detail.items);
      return;
    }

    const limit = getActiveLimit();
    if (state.pagingMode === "infinite") {
      state.offset = 0;
    }

    let batch = await fetchViewBatch(limit, state.offset);
    if (reqSeq !== state.viewRequestSeq) return;

    if (state.pagingMode === "paged" && batch.total > 0 && state.offset >= batch.total) {
      state.offset = Math.floor((batch.total - 1) / limit) * limit;
      batch = await fetchViewBatch(limit, state.offset);
      if (reqSeq !== state.viewRequestSeq) return;
    }

    state.total = batch.total;
    state.loadedKind = batch.kind;
    state.loadedItems = [...batch.rows];
    state.loadedIds = new Set(batch.rows.map((r) => r.id));

    $("view-title").textContent = batch.title;
    $("view-count").textContent = batch.countText;

    const startIdx = state.pagingMode === "paged" ? state.offset : state.infiniteStartOffset;
    if (batch.kind === "series") {
      renderSeriesCards(batch.rows, "replace", startIdx);
    } else {
      renderItemCards(batch.rows, "replace", startIdx);
    }

    if (state.pagingMode === "infinite") {
      state.offset = state.infiniteStartOffset + batch.rows.length;
      state.hasMore = state.offset < state.total && batch.rows.length > 0;
      pager.classList.add("hidden");
      updateInfiniteResumeBar();
      updateInfiniteStatus();
      updateScrollTopButton();
      if (state.hasMore) scheduleInfiniteCheck();
    } else {
      infEl.classList.add("hidden");
      updateInfiniteResumeBar();
      updateScrollTopButton();
      renderPagination();
    }

    loadTags();
    if (batch.kind === "items") {
      syncInfoPaneSelection(batch.rows);
    }
  } catch (err) {
    if (reqSeq !== state.viewRequestSeq) return;
    grid.innerHTML = "";
    showToast(err.message, 3500);
  }
}

async function loadMore() {
  if (
    state.pagingMode !== "infinite" ||
    state.seriesId !== null ||
    state.isLoadingMore ||
    !state.hasMore
  ) {
    return;
  }
  const reqSeq = state.viewRequestSeq;
  state.isLoadingMore = true;
  updateInfiniteStatus();

  try {
    const limit = getActiveLimit();
    const batch = await fetchViewBatch(limit, state.offset);
    if (reqSeq !== state.viewRequestSeq) return;

    state.total = batch.total;
    state.offset += batch.rows.length;

    const baseIdx = state.infiniteStartOffset + state.loadedItems.length;
    const fresh = [];
    for (const row of batch.rows) {
      if (!state.loadedIds.has(row.id)) {
        state.loadedIds.add(row.id);
        state.loadedItems.push(row);
        fresh.push(row);
      }
    }

    if (fresh.length) {
      if (batch.kind === "series") {
        renderSeriesCards(fresh, "append", baseIdx);
      } else {
        renderItemCards(fresh, "append", baseIdx);
      }
    }

    state.hasMore = state.offset < state.total && batch.rows.length > 0;
  } catch (err) {
    if (reqSeq === state.viewRequestSeq) {
      showToast(err.message, 3500);
    }
  } finally {
    if (reqSeq === state.viewRequestSeq) {
      state.isLoadingMore = false;
      updateInfiniteResumeBar();
      updateInfiniteStatus();
      if (state.hasMore) scheduleInfiniteCheck();
    }
  }
}

async function loadPrevious() {
  if (
    state.pagingMode !== "infinite" ||
    state.seriesId !== null ||
    state.isLoadingMore ||
    state.infiniteStartOffset <= 0
  ) {
    return;
  }
  const reqSeq = state.viewRequestSeq;
  state.isLoadingMore = true;
  updateInfiniteResumeBar();

  try {
    const batchLimit = Math.min(INFINITE_BATCH_SIZE, state.infiniteStartOffset);
    const prevStart = state.infiniteStartOffset - batchLimit;
    const batch = await fetchViewBatch(batchLimit, prevStart);
    if (reqSeq !== state.viewRequestSeq) return;

    const fresh = [];
    for (const row of batch.rows) {
      if (!state.loadedIds.has(row.id)) {
        state.loadedIds.add(row.id);
        fresh.push(row);
      }
    }

    const scroller = $("main-scroll");
    const prevScrollHeight = scroller ? scroller.scrollHeight : 0;
    const prevScrollTop = scroller ? scroller.scrollTop : 0;

    state.infiniteStartOffset = prevStart;
    if (fresh.length) {
      state.loadedItems = [...fresh, ...state.loadedItems];
      if (batch.kind === "series") {
        renderSeriesCards(fresh, "prepend", prevStart);
      } else {
        renderItemCards(fresh, "prepend", prevStart);
      }
    }
    updateInfiniteResumeBar();
    if (scroller) {
      const nextTop = Math.max(0, prevScrollTop + (scroller.scrollHeight - prevScrollHeight));
      scroller.scrollTop = nextTop;
      state.lastScrollTop = nextTop;
    }
    state.autoPrevCooldownUntil = Date.now() + 300;
    updateScrollTopButton();
  } catch (err) {
    if (reqSeq === state.viewRequestSeq) {
      showToast(err.message, 3500);
    }
  } finally {
    if (reqSeq === state.viewRequestSeq) {
      state.isLoadingMore = false;
      updateInfiniteResumeBar();
      updateInfiniteStatus();
    }
  }
}

function buildSeriesCardsHtml(seriesList, startIdx = 0) {
  return seriesList
    .map((ser, idx) => {
      const cover = ser.cover_item_id
        ? `<img data-cover-src="${BASE}/api/items/${ser.cover_item_id}/cover" data-cover-kind="series" alt="" decoding="async">`
        : `<div class="cover-placeholder">${esc(ser.title)}</div>`;
      const meta = [`${ser.item_count} vol`, ser.publisher].filter(Boolean).join(" • ");
      return `
        <article class="card" data-series-id="${ser.id}" data-global-idx="${startIdx + idx}">
          <div class="card-cover">
            ${cover}
            <span class="badge series">Series</span>
          </div>
          <div class="card-body">
            <div class="card-title" title="${esc(ser.title)}">${esc(ser.title)}</div>
            <div class="card-meta">${esc(meta)}</div>
          </div>
        </article>
      `;
    })
    .join("");
}

function renderSeriesCards(seriesList, mode = "replace", startIdx = 0) {
  const grid = $("grid-container");
  const empty = $("empty-state");
  grid.classList.remove("list-mode");
  if (mode === "replace") {
    resetCoverQueue();
  }
  if (mode === "replace" && !seriesList.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  const html = buildSeriesCardsHtml(seriesList, startIdx);
  if (mode === "append") {
    grid.insertAdjacentHTML("beforeend", html);
  } else if (mode === "prepend") {
    grid.insertAdjacentHTML("afterbegin", html);
  } else {
    grid.innerHTML = html;
  }
  observePendingCovers();
}

function buildItemListRowsHtml(items, startIdx = 0) {
  return items
    .map((it, idx) => {
      const flags = (it.favorite ? "★" : "") + (it.hidden ? "⊘" : "");
      const rowCls = [
        it.hidden ? "hidden-row" : "",
        it.id === state.infoItemId ? "selected-row" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
        <tr class="${rowCls}" data-item-id="${it.id}" data-global-idx="${startIdx + idx}">
          <td class="flags-cell">${flags}</td>
          <td class="title-cell">${esc(it.title || it.name)}</td>
          <td>${esc(it.category || (it.media_type || "").toUpperCase())}</td>
          <td>${esc(it.artists_text || it.publisher || "")}</td>
          <td class="num-cell">${it.rating ? it.rating.toFixed(2) : ""}</td>
          <td class="num-cell">${it.page_count || ""}</td>
          <td class="num-cell">${esc(fmtSize(it.size_bytes))}</td>
          <td class="num-cell">${esc(fmtDate(it.posted))}</td>
        </tr>
      `;
    })
    .join("");
}

function buildItemGridCardsHtml(items, startIdx = 0) {
  return items
    .map((it, idx) => {
      const mtype = it.media_type || "comic";
      const badgeCls = mtype === "epub" ? "epub" : mtype === "pdf" ? "pdf" : "";
      const pct = it.completed ? 100 : Math.min(100, Math.max(0, Number(it.progress_pct || 0)));
      const subParts = [];
      if (it.volume) subParts.push(`Vol. ${it.volume}`);
      else if (it.number) subParts.push(`#${it.number}`);
      if (it.artists_text) subParts.push(it.artists_text);
      else if (it.publisher) subParts.push(it.publisher);
      else if (it.page_count) subParts.push(`${it.page_count}p`);
      const cardCls = [
        "card",
        it.hidden ? "hidden-item" : "",
        it.id === state.infoItemId ? "selected-card" : "",
      ]
        .filter(Boolean)
        .join(" ");
      const pillTitle = it.favorite
        ? it.favorite_folder_name
          ? `Favorited in: ${it.favorite_folder_name} (Right-click: change folder)`
          : "Favorited (Right-click: choose folder)"
        : "Hidden";

      return `
        <article class="${cardCls}" data-item-id="${it.id}" data-global-idx="${startIdx + idx}">
          <div class="card-cover">
            <img data-cover-src="${BASE}/api/items/${it.id}/cover" data-cover-kind="item" alt="" decoding="async">
            <span class="badge ${badgeCls}">${esc(mtype)}</span>
            ${
              it.favorite || it.hidden
                ? `<span class="fav-pill" data-card-fav="${it.id}" data-val="${it.favorite ? "1" : "0"}" data-folder-id="${it.favorite_folder_id ?? ""}" title="${esc(pillTitle)}">${it.favorite ? "&#9733;" : ""}${it.hidden ? "&#8856;" : ""}</span>`
                : ""
            }
            ${
              pct > 0
                ? `<div class="progress-track"><div class="progress-fill ${it.completed ? "done" : ""}" style="width:${pct}%"></div></div>`
                : ""
            }
          </div>
          <div class="card-body">
            <div class="card-title" title="${esc(it.title)}">${esc(it.title)}</div>
            <div class="card-meta" title="${esc(subParts.join(" • "))}">${esc(subParts.join(" • ") || fmtSize(it.size_bytes))}</div>
          </div>
        </article>
      `;
    })
    .join("");
}

function renderItemCards(items, mode = "replace", startIdx = 0) {
  const grid = $("grid-container");
  const empty = $("empty-state");
  if (mode === "replace") {
    resetCoverQueue();
  }
  if (mode === "replace" && !items.length) {
    grid.classList.remove("list-mode");
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  if (state.viewLayout === "list") {
    grid.classList.add("list-mode");
    const rowsHtml = buildItemListRowsHtml(items, startIdx);
    if (mode === "append" || mode === "prepend") {
      const tbody = grid.querySelector(".list-table tbody");
      if (tbody) {
        tbody.insertAdjacentHTML(mode === "append" ? "beforeend" : "afterbegin", rowsHtml);
        return;
      }
    }
    grid.innerHTML = `
      <table class="list-table">
        <thead>
          <tr>
            <th>Flags</th>
            <th>Title</th>
            <th>Category</th>
            <th>Artist / Author</th>
            <th style="text-align:right">Rating</th>
            <th style="text-align:right">Pages</th>
            <th style="text-align:right">Size</th>
            <th style="text-align:right">Posted</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    `;
    return;
  }

  grid.classList.remove("list-mode");
  const cardsHtml = buildItemGridCardsHtml(items, startIdx);
  if (mode === "append") {
    grid.insertAdjacentHTML("beforeend", cardsHtml);
  } else if (mode === "prepend") {
    grid.insertAdjacentHTML("afterbegin", cardsHtml);
  } else {
    grid.innerHTML = cardsHtml;
  }
  observePendingCovers();
}

async function fetchItemDetailCached(itemId, force = false) {
  if (!force && state.detailCache.has(itemId)) {
    const cached = state.detailCache.get(itemId);
    state.detailCache.delete(itemId);
    state.detailCache.set(itemId, cached);
    return cached;
  }
  const detail = await apiFetch(`/api/items/${itemId}`);
  state.detailCache.set(itemId, detail);
  if (state.detailCache.size > 64) {
    const oldest = state.detailCache.keys().next().value;
    state.detailCache.delete(oldest);
  }
  return detail;
}

async function populateInfoPane(itemId, force = false) {
  if (!isInfoPaneVisible()) return;
  const reqSeq = ++state.infoRequestSeq;
  state.infoItemId = itemId;
  const body = $("info-pane-body");
  try {
    const it = await fetchItemDetailCached(itemId, force);
    if (reqSeq !== state.infoRequestSeq || state.infoItemId !== itemId) return;
    const metaBits = [
      it.category ? `<strong>Category:</strong> ${esc(it.category)}` : "",
      `<strong>Format:</strong> ${esc((it.media_type || "comic").toUpperCase())}`,
      it.size_bytes ? `<strong>Size:</strong> ${esc(fmtSize(it.size_bytes))}` : "",
      it.page_count ? `<strong>Pages:</strong> ${it.page_count}` : "",
      it.rating ? `<strong>Rating:</strong> ${it.rating.toFixed(2)}` : "",
      it.posted ? `<strong>Date:</strong> ${esc(fmtDate(it.posted))}` : "",
      it.progress_page ? `<strong>Last Page:</strong> ${it.progress_page}` : "",
    ].filter(Boolean);

    const admin = isAdminUser();
    const favLabel = it.favorite
      ? it.favorite_folder_name
        ? `★ ${it.favorite_folder_name}`
        : "★ Fav"
      : "☆ Fav";
    const favTip = it.favorite
      ? `Favorited (${it.favorite_folder_name || "Unsorted"}) • Left-click: remove | Right-click: change folder`
      : "Left-click: favorite | Right-click: favorite to folder";

    body.innerHTML = `
      <img class="info-pane-cover" src="${BASE}/api/items/${it.id}/cover" alt="" onerror="this.style.display='none'">
      <h3 class="info-pane-title">${esc(it.title || it.name)}</h3>
      ${it.alt_title && it.alt_title !== it.title ? `<div class="muted" style="font-size:11px;margin-bottom:6px;">${esc(it.alt_title)}</div>` : ""}
      <div class="info-pane-meta">${metaBits.join(" &middot; ")}</div>
      <div class="info-pane-actions">
        <button class="btn primary" data-info-read="${it.id}">Read</button>
        <a class="btn" href="${BASE}/api/items/${it.id}/download">Download</a>
        <button class="btn ${it.favorite ? "active-fav" : ""}" data-info-fav="${it.id}" data-val="${it.favorite ? "1" : "0"}" data-folder-id="${it.favorite_folder_id ?? ""}" title="${esc(favTip)}">${esc(favLabel)}</button>
        ${admin ? `<button class="btn" data-info-hide="${it.id}" data-val="${it.hidden ? "1" : "0"}">${it.hidden ? "Unhide" : "Hide"}</button>` : ""}
        ${admin ? `<button class="btn" data-info-edit="${it.id}">Edit</button>` : ""}
        ${
          admin && getLibraryExternalProviders(it.library_id).length > 0
            ? `<button class="btn" data-info-match="${it.id}">Match</button>`
            : ""
        }
      </div>
      ${it.summary ? `<div class="detail-summary" style="font-size:12px;">${esc(it.summary)}</div>` : ""}
      ${
        it.tags?.length
          ? `<div class="detail-tags">${it.tags.map((t) => tagPillHtml(t, "data-info-tag")).join("")}</div>`
          : ""
      }
    `;
  } catch {
    // ignore transient hover fetch errors
  }
}

function getTotalPages() {
  return Math.max(1, Math.ceil(state.total / getActiveLimit()));
}

function getCurrentPage() {
  return Math.min(getTotalPages(), Math.floor(state.offset / getActiveLimit()) + 1);
}

function renderPagination() {
  const pager = $("pagination");
  if (state.pagingMode !== "paged" || state.seriesId !== null || state.total <= 0) {
    pager.classList.add("hidden");
    return;
  }
  const totalPages = getTotalPages();
  const currentPage = getCurrentPage();
  if (totalPages <= 1 && state.offset === 0) {
    pager.classList.add("hidden");
    return;
  }
  pager.classList.remove("hidden");
  const jumpInput = $("page-jump-input");
  jumpInput.max = String(totalPages);
  jumpInput.value = String(currentPage);
  $("page-total").textContent = totalPages.toLocaleString();
  $("btn-prev-page").disabled = currentPage <= 1;
  $("btn-next-page").disabled = currentPage >= totalPages;
}

function goToPage(pageNum) {
  const totalPages = getTotalPages();
  const target = Math.max(1, Math.min(totalPages, Math.floor(pageNum)));
  const limit = getActiveLimit();
  const nextOffset = (target - 1) * limit;
  const jumpInput = $("page-jump-input");
  if (jumpInput) jumpInput.value = String(target);
  if (nextOffset === state.offset) return;
  state.offset = nextOffset;
  scrollMainToTop();
  loadView();
}

function handlePageJumpSubmit() {
  const jumpInput = $("page-jump-input");
  const parsed = Number.parseInt(jumpInput.value.trim(), 10);
  if (!Number.isFinite(parsed) || parsed < 1) {
    jumpInput.value = String(getCurrentPage());
    return;
  }
  goToPage(parsed);
}

// ------------------------------------------------------------------
// Item Detail Modal
// ------------------------------------------------------------------
async function openItemDetail(itemId) {
  const reqSeq = ++state.detailRequestSeq;
  const modal = $("detail-modal");
  const body = $("detail-body");
  body.innerHTML = `<div class="muted">Loading details...</div>`;
  modal.classList.remove("hidden");

  try {
    const it = await fetchItemDetailCached(itemId, true);
    if (reqSeq !== state.detailRequestSeq || modal.classList.contains("hidden")) return;
    const metaRows = [
      ["Format", (it.media_type || "comic").toUpperCase()],
      ["Series", it.series ? `${it.series}${it.volume ? ` (Vol. ${it.volume})` : ""}` : ""],
      ["Author / Artist", it.artists_text],
      ["Publisher", it.publisher],
      ["Category", it.category],
      ["ISBN", it.isbn],
      ["Language", it.language_iso],
      ["Pages", it.page_count ? String(it.page_count) : ""],
      ["Size", fmtSize(it.size_bytes)],
      ["Date", fmtDate(it.posted)],
      ["Source", it.source],
    ].filter(([, v]) => v);

    const safeLinks = (it.urls || []).filter((u) => /^https?:\/\//i.test(u));
    const admin = isAdminUser();
    const detailFavTip = it.favorite
      ? `Favorited (${it.favorite_folder_name || "Unsorted"}) • Left-click: remove | Right-click: change folder`
      : "Left-click: favorite | Right-click: favorite to folder";

    body.innerHTML = `
      <div class="detail-layout">
        <div class="detail-cover">
          <img src="${BASE}/api/items/${it.id}/cover" alt="" onerror="this.style.display='none'">
        </div>
        <div class="detail-info">
          <h2>${esc(it.title)}</h2>
          ${it.alt_title ? `<div class="muted">${esc(it.alt_title)}</div>` : ""}

          <div class="detail-actions">
            <button class="btn primary" id="detail-read-btn" data-read-id="${it.id}">Read</button>
            <a class="btn" href="${BASE}/api/items/${it.id}/download">Download</a>
            <div class="fav-btn-group">
              <button
                class="btn ${it.favorite ? "active-fav" : ""}"
                id="detail-fav-btn"
                data-fav-id="${it.id}"
                data-fav-val="${it.favorite ? "1" : "0"}"
                data-folder-id="${it.favorite_folder_id ?? ""}"
                title="${esc(detailFavTip)}"
              >
                ${it.favorite ? `&#9733; ${esc(it.favorite_folder_name || "Favorited")}` : "&#9734; Favorite"}
              </button>
              <button
                class="btn fav-folder-caret"
                data-fav-folder-btn="${it.id}"
                title="Choose favorite folder"
                aria-label="Choose favorite folder"
              >&#9662;</button>
            </div>
            ${
              admin
                ? `<button class="btn" id="detail-hide-btn" data-hide-id="${it.id}" data-hide-val="${it.hidden ? "1" : "0"}">
              ${it.hidden ? "Unhide" : "Hide"}
            </button>`
                : ""
            }
            ${admin ? `<button class="btn" data-edit-item="${it.id}">Edit Metadata</button>` : ""}
            ${
              admin && getLibraryExternalProviders(it.library_id).length > 0
                ? `<button class="btn" data-match-item="${it.id}">Match Metadata</button>`
                : ""
            }
          </div>

          <dl class="meta-table">
            ${metaRows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}
          </dl>

          ${it.summary ? `<div class="detail-summary">${esc(it.summary)}</div>` : ""}

          ${
            it.tags?.length
              ? `<div class="detail-tags">${it.tags
                  .map((t) => tagPillHtml(t, "data-detail-tag"))
                  .join("")}</div>`
              : ""
          }

          ${
            safeLinks.length
              ? `<div style="margin-top:12px;font-size:12px;">${safeLinks
                  .map(
                    (u) =>
                      `<div><a href="${esc(u)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);">${esc(u)}</a></div>`,
                  )
                  .join("")}</div>`
              : ""
          }
        </div>
      </div>
    `;
  } catch (err) {
    if (reqSeq !== state.detailRequestSeq) return;
    body.innerHTML = `<div class="error-msg">${esc(err.message)}</div>`;
  }
}

$("detail-body").addEventListener("click", async (e) => {
  const readBtn = e.target.closest("[data-read-id]");
  if (readBtn) {
    $("detail-modal").classList.add("hidden");
    openReader(Number(readBtn.dataset.readId));
    return;
  }

  const favFolderBtn = e.target.closest("[data-fav-folder-btn]");
  if (favFolderBtn) {
    e.stopPropagation();
    const mainFavBtn = $("detail-fav-btn");
    const id = Number(favFolderBtn.dataset.favFolderBtn);
    const curFid = mainFavBtn?.dataset.folderId ? Number(mainFavBtn.dataset.folderId) : null;
    openFavFolderPopover({
      itemId: id,
      favorite: mainFavBtn?.dataset.favVal === "1",
      favoriteFolderId: curFid,
      anchorEl: favFolderBtn,
      toggle: true,
      onUpdated: (res) => syncDetailFavButton(mainFavBtn, res),
    });
    return;
  }

  const favBtn = e.target.closest("[data-fav-id]");
  if (favBtn) {
    const id = Number(favBtn.dataset.favId);
    const nextVal = favBtn.dataset.favVal !== "1";
    await applyItemFavorite(id, nextVal, null, (res) => {
      syncDetailFavButton(favBtn, res);
    });
    return;
  }

  const hideBtn = e.target.closest("[data-hide-id]");
  if (hideBtn) {
    const id = Number(hideBtn.dataset.hideId);
    const nextVal = hideBtn.dataset.hideVal !== "1";
    try {
      await apiFetch(`/api/items/${id}/flags`, {
        method: "POST",
        body: JSON.stringify({ hidden: nextVal }),
      });
      $("detail-modal").classList.add("hidden");
      showToast(nextVal ? "Item hidden" : "Item restored");
      invalidateDetailCache(id);
      loadView();
    } catch (err) {
      showToast(err.message);
    }
    return;
  }

  const editItemBtn = e.target.closest("[data-edit-item]");
  if (editItemBtn) {
    openEditMetadataModal("item", Number(editItemBtn.dataset.editItem));
    return;
  }

  const matchItemBtn = e.target.closest("[data-match-item]");
  if (matchItemBtn) {
    openMatchModal("item", Number(matchItemBtn.dataset.matchItem));
    return;
  }

  const tagBtn = e.target.closest("[data-detail-tag]");
  if (tagBtn) {
    const tag = tagBtn.dataset.detailTag;
    $("detail-modal").classList.add("hidden");
    state.seriesId = null;
    toggleIncludeTag(tag);
  }
});

$("detail-body").addEventListener("contextmenu", (e) => {
  const favBtn = e.target.closest("[data-fav-id]");
  if (favBtn) {
    e.preventDefault();
    const id = Number(favBtn.dataset.favId);
    const curFid = favBtn.dataset.folderId ? Number(favBtn.dataset.folderId) : null;
    openFavFolderPopover({
      itemId: id,
      favorite: favBtn.dataset.favVal === "1",
      favoriteFolderId: curFid,
      anchorEl: favBtn,
      onUpdated: (res) => syncDetailFavButton(favBtn, res),
    });
    return;
  }
  const tagBtn = e.target.closest("[data-detail-tag]");
  if (!tagBtn) return;
  e.preventDefault();
  const tag = tagBtn.dataset.detailTag;
  $("detail-modal").classList.add("hidden");
  state.seriesId = null;
  toggleExcludeTag(tag);
});

// ------------------------------------------------------------------
// External Metadata Search & Match + Manual Edit/Lock Modals
// ------------------------------------------------------------------
const matchState = {
  targetType: "series", // "series" | "item"
  targetId: 0,
  libraryId: 0,
  providers: [],
  results: [],
};

const editState = {
  targetType: "series", // "series" | "item"
  targetId: 0,
};

const SERIES_EDIT_SCHEMA = [
  ["title", "Title", "text"],
  ["alt_title", "Alternate Title", "text"],
  ["publisher", "Publisher", "text"],
  ["status", "Status", "text"],
  ["summary", "Summary", "textarea"],
];

const ITEM_EDIT_SCHEMA = [
  ["title", "Title", "text"],
  ["alt_title", "Alternate Title", "text"],
  ["series", "Series", "text"],
  ["volume", "Volume", "text"],
  ["number", "Number", "text"],
  ["category", "Category", "text"],
  ["publisher", "Publisher", "text"],
  ["isbn", "ISBN", "text"],
  ["language_iso", "Language (ISO)", "text"],
  ["summary", "Summary", "textarea"],
];

async function openMatchModal(targetType, targetId) {
  try {
    const detail =
      targetType === "series"
        ? await apiFetch(`/api/series/${targetId}`)
        : await apiFetch(`/api/items/${targetId}`);
    const providers = getLibraryExternalProviders(detail.library_id);
    if (!providers.length) {
      showToast("External metadata lookup is disabled for this library.", 3500);
      return;
    }

    matchState.targetType = targetType;
    matchState.targetId = targetId;
    matchState.libraryId = detail.library_id;
    matchState.providers = providers;
    matchState.results = [];

    $("match-modal-title").textContent =
      targetType === "series" ? `Match Series: ${detail.title}` : `Match Item: ${detail.title}`;
    $("match-modal-sub").textContent = `Enabled providers for this library: ${providers.join(", ")}`;
    $("match-query-input").value = detail.title || "";
    $("match-isbn-input").value = detail.isbn || "";
    $("match-isbn-input").classList.toggle("hidden", targetType !== "item");
    $("match-refresh-cb").checked = false;
    $("match-lock-cb").checked = true;
    $("match-force-cb").checked = false;
    $("match-errors").classList.add("hidden");
    $("match-results").innerHTML = "";

    $("match-providers-list").innerHTML = providers
      .map(
        (p) =>
          `<label class="inline-check"><input type="checkbox" name="match_prov" value="${esc(p)}" checked><span>${esc(p)}</span></label>`,
      )
      .join("");

    $("match-modal").classList.remove("hidden");
    await runMatchSearch();
  } catch (err) {
    showToast(err.message, 3500);
  }
}

async function runMatchSearch() {
  const query = $("match-query-input").value.trim();
  const isbn = $("match-isbn-input").classList.contains("hidden")
    ? ""
    : $("match-isbn-input").value.trim();
  const checkedProvs = Array.from(
    document.querySelectorAll('#match-providers-list input[name="match_prov"]:checked'),
  ).map((el) => el.value);

  if (!query && !isbn) {
    showToast("Enter a title or ISBN to search.");
    return;
  }
  if (!checkedProvs.length) {
    showToast("Select at least one provider.");
    return;
  }

  const reqSeq = ++state.matchRequestSeq;
  const btn = $("match-search-btn");
  const errBox = $("match-errors");
  const resBox = $("match-results");
  btn.disabled = true;
  errBox.classList.add("hidden");
  resBox.innerHTML = `<div class="muted">Searching external providers...</div>`;

  try {
    const data = await apiFetch("/api/external/search", {
      method: "POST",
      body: JSON.stringify({
        library_id: matchState.libraryId,
        query,
        isbn,
        target: matchState.targetType,
        providers: checkedProvs,
        limit_per_provider: 6,
        refresh: $("match-refresh-cb").checked,
      }),
    });
    if (reqSeq !== state.matchRequestSeq) return;

    const errEntries = Object.entries(data.errors || {});
    if (errEntries.length) {
      errBox.textContent = errEntries.map(([p, msg]) => `${p}: ${msg}`).join(" | ");
      errBox.classList.remove("hidden");
    }

    matchState.results = data.results || [];
    if (!matchState.results.length) {
      resBox.innerHTML = `<div class="muted">No matches found. Try shortening or adjusting the title.</div>`;
      return;
    }

    resBox.innerHTML = matchState.results
      .map((m, idx) => {
        const meta = [
          m.year ? String(m.year) : "",
          m.media_format || "",
          m.publisher || "",
          m.authors?.length ? m.authors.slice(0, 3).join(", ") : "",
        ]
          .filter(Boolean)
          .join(" • ");
        const safeUrl = /^https?:\/\//i.test(m.url || "") ? m.url : "";
        const safeCover = /^https?:\/\//i.test(m.cover_url || "") ? m.cover_url : "";
        const scorePct = Math.round(Number(m.score || 0) * 100);
        return `
          <div class="match-row">
            ${safeCover ? `<img src="${esc(safeCover)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : ""}
            <div class="match-row-body">
              <div class="match-row-head">
                <span class="prov-pill">${esc(m.provider)}</span>
                <span class="match-row-title">${esc(m.title)}</span>
                <span class="score-pill">${scorePct}% match</span>
              </div>
              ${m.alt_title ? `<div class="muted" style="font-size:12px;">${esc(m.alt_title)}</div>` : ""}
              ${meta ? `<div class="muted" style="font-size:12px;margin-top:2px;">${esc(meta)}</div>` : ""}
              ${m.summary ? `<p class="match-row-summary">${esc(m.summary)}</p>` : ""}
            </div>
            <div class="match-row-actions">
              <button class="btn primary" data-apply-match="${idx}">Apply</button>
              ${safeUrl ? `<a class="btn" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">Source</a>` : ""}
            </div>
          </div>
        `;
      })
      .join("");
  } catch (err) {
    if (reqSeq !== state.matchRequestSeq) return;
    resBox.innerHTML = "";
    errBox.textContent = err.message;
    errBox.classList.remove("hidden");
  } finally {
    if (reqSeq === state.matchRequestSeq) {
      btn.disabled = false;
    }
  }
}

$("match-search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  runMatchSearch();
});

$("match-results").addEventListener("click", async (e) => {
  const applyBtn = e.target.closest("[data-apply-match]");
  if (!applyBtn) return;
  const idx = Number(applyBtn.dataset.applyMatch);
  const match = matchState.results[idx];
  if (!match) return;

  applyBtn.disabled = true;
  try {
    const endpoint =
      matchState.targetType === "series"
        ? `/api/series/${matchState.targetId}/external-apply`
        : `/api/items/${matchState.targetId}/external-apply`;
    const res = await apiFetch(endpoint, {
      method: "POST",
      body: JSON.stringify({
        match,
        lock_fields: $("match-lock-cb").checked,
        force_locked: $("match-force-cb").checked,
        propagate_tags: true,
      }),
    });
    $("match-modal").classList.add("hidden");
    const count = (res.updated_fields || []).length;
    showToast(count ? `Updated ${count} field(s) from ${match.provider}.` : "No unlocked fields changed.", 3200);
    invalidateDetailCache(matchState.targetType === "item" ? matchState.targetId : null);
    await loadView();
    if (matchState.targetType === "item" && !$("detail-modal").classList.contains("hidden")) {
      await openItemDetail(matchState.targetId);
    }
  } catch (err) {
    showToast(err.message, 4000);
    applyBtn.disabled = false;
  }
});

async function openEditMetadataModal(targetType, targetId) {
  try {
    const detail =
      targetType === "series"
        ? await apiFetch(`/api/series/${targetId}`)
        : await apiFetch(`/api/items/${targetId}`);

    editState.targetType = targetType;
    editState.targetId = targetId;

    $("edit-meta-title").textContent =
      targetType === "series" ? `Edit Series: ${detail.title}` : `Edit Item: ${detail.title}`;

    const lockedSet = new Set(detail.locked_fields || []);
    const schema = targetType === "series" ? SERIES_EDIT_SCHEMA : ITEM_EDIT_SCHEMA;

    const rows = schema.map(([key, label, kind]) => {
      const val = detail[key] ?? "";
      const isLocked = lockedSet.has(key);
      const ctrl =
        kind === "textarea"
          ? `<textarea data-edit-field="${esc(key)}">${esc(val)}</textarea>`
          : `<input type="text" data-edit-field="${esc(key)}" value="${esc(val)}">`;
      return `
        <div class="edit-field">
          <div class="edit-field-head">
            <span>${esc(label)}</span>
            <label class="lock-toggle">
              <input type="checkbox" data-lock-field="${esc(key)}" ${isLocked ? "checked" : ""}>
              <span>Lock</span>
            </label>
          </div>
          ${ctrl}
        </div>
      `;
    });

    if (targetType === "item") {
      const tagStr = (detail.tags || []).map((t) => t.full_tag).join(", ");
      const tagsLocked = lockedSet.has("tags");
      rows.push(`
        <div class="edit-field">
          <div class="edit-field-head">
            <span>Tags (comma-separated, e.g. author:Name, genre:Fantasy)</span>
            <label class="lock-toggle">
              <input type="checkbox" data-lock-field="tags" ${tagsLocked ? "checked" : ""}>
              <span>Lock</span>
            </label>
          </div>
          <input type="text" id="edit-meta-tags-input" value="${esc(tagStr)}">
        </div>
      `);
    }

    $("edit-meta-fields").innerHTML = rows.join("");
    $("edit-meta-modal").classList.remove("hidden");
  } catch (err) {
    showToast(err.message, 3500);
  }
}

$("edit-meta-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fields = {};
  document.querySelectorAll("#edit-meta-fields [data-edit-field]").forEach((el) => {
    fields[el.dataset.editField] = el.value;
  });
  const lockedFields = Array.from(
    document.querySelectorAll("#edit-meta-fields [data-lock-field]:checked"),
  ).map((el) => el.dataset.lockField);

  const payload = { fields, locked_fields: lockedFields, auto_lock_edited: false };
  if (editState.targetType === "item") {
    const rawTags = $("edit-meta-tags-input")?.value || "";
    payload.tags = rawTags
      .split(",")
      .map((t) => t.trim())
      .filter(Boolean);
  }

  try {
    const endpoint =
      editState.targetType === "series"
        ? `/api/series/${editState.targetId}/metadata`
        : `/api/items/${editState.targetId}/metadata`;
    await apiFetch(endpoint, { method: "PATCH", body: JSON.stringify(payload) });
    $("edit-meta-modal").classList.add("hidden");
    showToast("Metadata saved.");
    invalidateDetailCache(editState.targetType === "item" ? editState.targetId : null);
    await loadCategories();
    await loadView();
    if (editState.targetType === "item" && !$("detail-modal").classList.contains("hidden")) {
      await openItemDetail(editState.targetId);
    }
  } catch (err) {
    showToast(err.message, 4000);
  }
});

$("series-banner").addEventListener("click", (e) => {
  const editBtn = e.target.closest("[data-edit-series]");
  if (editBtn) {
    openEditMetadataModal("series", Number(editBtn.dataset.editSeries));
    return;
  }
  const matchBtn = e.target.closest("[data-match-series]");
  if (matchBtn) {
    openMatchModal("series", Number(matchBtn.dataset.matchSeries));
  }
});

// ------------------------------------------------------------------
// Favorite Folders & Outward Right-Click / Touch Popover
// ------------------------------------------------------------------
let favPopoverAnchor = null;

function syncDetailFavButton(btn, res) {
  if (!btn) return;
  const fav = Boolean(res.favorite);
  btn.dataset.favVal = fav ? "1" : "0";
  btn.dataset.folderId = res.favorite_folder_id ?? "";
  btn.classList.toggle("active-fav", fav);
  btn.innerHTML = fav
    ? `&#9733; ${esc(res.favorite_folder_name || "Favorited")}`
    : "&#9734; Favorite";
  btn.title = fav
    ? `Favorited (${res.favorite_folder_name || "Unsorted"}) • Left-click: remove | Right-click: change folder`
    : "Left-click: favorite | Right-click: favorite to folder";
}

function closeFavFolderPopover() {
  favPopoverAnchor = null;
  const pop = $("fav-folder-popover");
  if (pop) {
    pop.classList.add("hidden");
    pop.innerHTML = "";
  }
}

async function applyItemFavorite(itemId, favorite, favoriteFolderId = null, onUpdated = null) {
  const payload = { favorite: Boolean(favorite) };
  if (favorite && favoriteFolderId !== null) {
    payload.favorite_folder_id = Number(favoriteFolderId);
  }
  try {
    const res = await apiFetch(`/api/items/${itemId}/flags`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (typeof onUpdated === "function") {
      onUpdated(res);
    }
    invalidateDetailCache(itemId);
    await loadFavoriteFolders();
    if (res.favorite) {
      showToast(
        res.favorite_folder_name
          ? `Favorited in "${res.favorite_folder_name}".`
          : "Added to Favorites (Unsorted).",
        1800,
      );
    } else {
      showToast("Removed from Favorites.", 1800);
    }
    if (state.pagingMode !== "infinite" || state.nav === "favorites") {
      loadView();
    } else {
      const idx = state.loadedItems.findIndex((x) => x.id === itemId);
      if (idx >= 0) {
        state.loadedItems[idx].favorite = Boolean(res.favorite);
        state.loadedItems[idx].favorite_folder_id = res.favorite_folder_id ?? null;
        state.loadedItems[idx].favorite_folder_name = res.favorite_folder_name || "";
      }
      const el = document.querySelector(`#grid-container [data-item-id="${itemId}"]`);
      if (el && state.viewLayout === "list") {
        const flagsCell = el.querySelector(".flags-cell");
        const isHidden = el.classList.contains("hidden-row");
        if (flagsCell) {
          flagsCell.textContent = (res.favorite ? "★" : "") + (isHidden ? "⊘" : "");
        }
      } else if (el && state.viewLayout === "grid") {
        const cover = el.querySelector(".card-cover");
        let pill = cover?.querySelector(".fav-pill");
        const isHidden = el.classList.contains("hidden-item");
        if (res.favorite || isHidden) {
          if (!pill && cover) {
            pill = document.createElement("span");
            pill.className = "fav-pill";
            cover.appendChild(pill);
          }
          if (pill) {
            pill.dataset.cardFav = String(itemId);
            pill.dataset.val = res.favorite ? "1" : "0";
            pill.dataset.folderId = res.favorite_folder_id ?? "";
            pill.innerHTML = `${res.favorite ? "&#9733;" : ""}${isHidden ? "&#8856;" : ""}`;
            pill.title = res.favorite
              ? `Favorited in: ${res.favorite_folder_name || "Unsorted"} (Right-click: change folder)`
              : "Hidden";
          }
        } else if (pill) {
          pill.remove();
        }
      }
    }
    return res;
  } catch (err) {
    showToast(err.message, 3200);
    return null;
  }
}

function openFavFolderPopover({
  itemId,
  favorite,
  favoriteFolderId,
  anchorEl,
  toggle = false,
  onUpdated = null,
}) {
  const pop = $("fav-folder-popover");
  if (!pop || !anchorEl) return;

  if (toggle && !pop.classList.contains("hidden") && favPopoverAnchor === anchorEl) {
    closeFavFolderPopover();
    return;
  }
  favPopoverAnchor = anchorEl;

  const isUnsorted = Boolean(favorite) && (favoriteFolderId === null || favoriteFolderId === 0);
  const itemsHtml = [
    `
      <button class="fav-pop-item ${isUnsorted ? "active" : ""}" data-pop-folder="0">
        <span class="fav-pop-name">${isUnsorted ? "&#10003; " : ""}Unsorted</span>
        <span class="nav-count">${state.favUnsorted.toLocaleString()}</span>
      </button>
    `,
    ...state.favFolders.map((f) => {
      const isCur = Boolean(favorite) && favoriteFolderId === f.id;
      return `
        <button class="fav-pop-item ${isCur ? "active" : ""}" data-pop-folder="${f.id}">
          <span class="fav-pop-name">${isCur ? "&#10003; " : ""}${esc(f.name)}</span>
          <span class="nav-count">${Number(f.item_count || 0).toLocaleString()}</span>
        </button>
      `;
    }),
  ].join("");

  pop.innerHTML = `
    <div class="fav-pop-title">Favorite Folder</div>
    <div class="fav-pop-list">${itemsHtml}</div>
    <div class="fav-pop-sep"></div>
    <form class="fav-pop-new-form" id="fav-pop-new-form">
      <input type="text" id="fav-pop-new-input" placeholder="New folder..." maxlength="80">
      <button type="submit" class="btn primary">+</button>
    </form>
    ${
      favorite
        ? `<div class="fav-pop-sep"></div>
           <button class="fav-pop-item fav-pop-danger" data-pop-unfav="1">Remove Favorite</button>`
        : ""
    }
  `;

  pop.classList.remove("hidden");
  if (window.matchMedia?.("(max-width: 640px)")?.matches) {
    pop.style.left = "";
    pop.style.top = "";
  } else {
    pop.style.left = "0px";
    pop.style.top = "0px";
    const rect = anchorEl.getBoundingClientRect();
    const pr = pop.getBoundingClientRect();
    const gap = 6;
    let left = rect.right + gap;
    if (left + pr.width > window.innerWidth - 10) {
      left = Math.max(10, rect.left - pr.width - gap);
    }
    let top = rect.top;
    if (top + pr.height > window.innerHeight - 10) {
      top = Math.max(10, window.innerHeight - pr.height - 10);
    }
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(top)}px`;
  }

  pop.onclick = async (ev) => {
    const fBtn = ev.target.closest("[data-pop-folder]");
    if (fBtn) {
      const fid = Number(fBtn.dataset.popFolder);
      closeFavFolderPopover();
      await applyItemFavorite(itemId, true, fid, onUpdated);
      return;
    }
    if (ev.target.closest("[data-pop-unfav]")) {
      closeFavFolderPopover();
      await applyItemFavorite(itemId, false, null, onUpdated);
    }
  };

  const form = $("fav-pop-new-form");
  if (form) {
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const name = $("fav-pop-new-input")?.value.trim() || "";
      if (!name) return;
      try {
        const created = await apiFetch("/api/favorites/folders", {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        await loadFavoriteFolders();
        closeFavFolderPopover();
        await applyItemFavorite(itemId, true, created.id, onUpdated);
      } catch (err) {
        showToast(err.message, 3200);
      }
    };
  }
}

// ------------------------------------------------------------------
// Event Wiring
// ------------------------------------------------------------------
function isMobileViewport() {
  return Boolean(window.matchMedia?.("(max-width: 780px)")?.matches);
}

function syncSidebarBackdrop() {
  const backdrop = $("sidebar-backdrop");
  if (!backdrop) return;
  const openOnMobile = isMobileViewport() && !$("sidebar").classList.contains("collapsed");
  backdrop.classList.toggle("hidden", !openOnMobile);
}

function closeMobileSidebar() {
  if (!isMobileViewport()) return;
  $("sidebar").classList.add("collapsed");
  syncSidebarBackdrop();
}

$("btn-menu").addEventListener("click", () => {
  $("sidebar").classList.toggle("collapsed");
  syncSidebarBackdrop();
});

$("sidebar-backdrop")?.addEventListener("click", closeMobileSidebar);

$("sidebar").addEventListener("click", (e) => {
  if (!isMobileViewport()) return;
  if (
    e.target.closest(
      "[data-nav], [data-lib-id], [data-fav-folder], [data-tag-inc], [data-tag-exc]",
    )
  ) {
    closeMobileSidebar();
  }
});

$("btn-toolbar-filters")?.addEventListener("click", () => {
  const tb = $("toolbar");
  if (!tb) return;
  const isOpen = tb.classList.toggle("filters-open");
  $("btn-toolbar-filters").setAttribute("aria-expanded", isOpen ? "true" : "false");
});

window.addEventListener("resize", () => {
  syncSidebarBackdrop();
  if (isInfoPaneVisible() && state.loadedKind === "items" && state.loadedItems.length) {
    syncInfoPaneSelection(state.loadedItems);
  }
});

$("btn-new-fav-folder").addEventListener("click", async () => {
  const name = window.prompt("New favorite folder name:");
  if (!name || !name.trim()) return;
  try {
    await apiFetch("/api/favorites/folders", {
      method: "POST",
      body: JSON.stringify({ name: name.trim() }),
    });
    await loadFavoriteFolders();
    showToast(`Created folder "${name.trim()}".`, 2000);
  } catch (err) {
    showToast(err.message, 3200);
  }
});

$("fav-folder-nav").addEventListener("click", async (e) => {
  const renBtn = e.target.closest("[data-rename-folder]");
  if (renBtn) {
    e.stopPropagation();
    const fid = Number(renBtn.dataset.renameFolder);
    const cur = state.favFolders.find((f) => f.id === fid);
    const nextName = window.prompt("Rename favorite folder:", cur?.name || "");
    if (!nextName || !nextName.trim() || nextName.trim() === cur?.name) return;
    try {
      await apiFetch(`/api/favorites/folders/${fid}`, {
        method: "PATCH",
        body: JSON.stringify({ name: nextName.trim() }),
      });
      await loadFavoriteFolders();
      if (state.nav === "favorites" && state.favFolderId === fid) {
        loadView();
      }
    } catch (err) {
      showToast(err.message, 3200);
    }
    return;
  }

  const delBtn = e.target.closest("[data-delete-folder]");
  if (delBtn) {
    e.stopPropagation();
    const fid = Number(delBtn.dataset.deleteFolder);
    const cur = state.favFolders.find((f) => f.id === fid);
    if (!window.confirm(`Delete folder "${cur?.name || ""}"? Items will remain favorited in Unsorted.`)) {
      return;
    }
    try {
      await apiFetch(`/api/favorites/folders/${fid}`, { method: "DELETE" });
      if (state.nav === "favorites" && state.favFolderId === fid) {
        state.favFolderId = null;
      }
      await loadFavoriteFolders();
      invalidateDetailCache(null);
      if (state.nav === "favorites") {
        state.offset = 0;
        loadView();
      }
    } catch (err) {
      showToast(err.message, 3200);
    }
    return;
  }

  const fBtn = e.target.closest("[data-fav-folder]");
  if (!fBtn) return;
  state.nav = "favorites";
  state.favFolderId = Number(fBtn.dataset.favFolder);
  state.libraryId = null;
  state.seriesId = null;
  state.offset = 0;
  saveUiPrefs();
  updateNavActiveClasses();
  loadCategories();
  loadView();
});

$("brand-home").addEventListener("click", (e) => {
  e.preventDefault();
  closeMobileSidebar();
  state.nav = "recent";
  state.favFolderId = null;
  state.libraryId = null;
  state.seriesId = null;
  state.q = "";
  state.category = "";
  state.includeTags = [];
  state.excludeTags = [];
  state.offset = 0;
  $("search-input").value = "";
  saveUiPrefs();
  updateNavActiveClasses();
  loadCategories();
  loadView();
});

$("quick-nav").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-nav]");
  if (!btn) return;
  state.nav = btn.dataset.nav;
  state.favFolderId = null;
  state.libraryId = null;
  state.seriesId = null;
  state.offset = 0;
  saveUiPrefs();
  updateNavActiveClasses();
  loadCategories();
  loadView();
});

$("library-nav").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-lib-id]");
  if (!btn) return;
  const id = Number(btn.dataset.libId);
  const lib = state.libraries.find((l) => l.id === id);
  state.nav = "library";
  state.favFolderId = null;
  state.libraryId = id;
  state.seriesId = null;
  state.libraryMode = (lib?.series_count || 0) > 0 ? "series" : "items";
  state.offset = 0;
  saveUiPrefs();
  updateNavActiveClasses();
  loadCategories();
  loadView();
});

$("view-switch").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-mode]");
  if (!btn) return;
  state.libraryMode = btn.dataset.mode;
  state.offset = 0;
  saveUiPrefs();
  loadView();
});

$("btn-back").addEventListener("click", () => {
  state.seriesId = null;
  state.seriesDetail = null;
  loadView();
});

$("search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  state.q = $("search-input").value.trim();
  state.seriesId = null;
  state.offset = 0;
  loadView();
});

$("category-filter").addEventListener("change", (e) => {
  state.category = e.target.value;
  state.offset = 0;
  loadView();
});

$("media-filter").addEventListener("change", (e) => {
  state.mediaType = e.target.value;
  state.offset = 0;
  loadView();
});

$("sort-select").addEventListener("change", (e) => {
  setActiveSort(e.target.value);
  state.offset = 0;
  saveUiPrefs();
  loadView();
});

$("chk-show-hidden").addEventListener("change", (e) => {
  state.includeHidden = e.target.checked;
  state.offset = 0;
  loadView();
});

$("layout-switch").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-layout]");
  if (!btn || btn.dataset.layout === state.viewLayout) return;
  state.viewLayout = btn.dataset.layout;
  saveUiPrefs();
  syncToolbarControls();
  if (state.loadedKind === "items" && state.loadedItems.length) {
    const startIdx = state.pagingMode === "paged" ? state.offset : state.infiniteStartOffset;
    renderItemCards(state.loadedItems, "replace", startIdx);
    if (state.pagingMode === "infinite" && state.hasMore) scheduleInfiniteCheck();
  } else {
    loadView();
  }
});

$("paging-switch").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-paging]");
  if (!btn || btn.dataset.paging === state.pagingMode) return;
  const nextMode = btn.dataset.paging === "infinite" ? "infinite" : "paged";

  if (nextMode === "infinite") {
    // Resume in-place from the current page instead of restarting at #1
    const resumeOffset = state.offset;
    const resumedPage = Math.floor(resumeOffset / state.pageSize) + 1;
    state.pagingMode = "infinite";
    state.infiniteStartOffset = resumeOffset;
    state.infiniteResumePage = resumedPage;
    state.offset = resumeOffset + state.loadedItems.length;
    state.hasMore = state.offset < state.total && state.loadedItems.length > 0;
    state.isLoadingMore = false;
    saveUiPrefs();
    syncToolbarControls();
    $("pagination").classList.add("hidden");

    const scroller = $("main-scroll");
    const hadScroll = scroller && scroller.scrollTop > 0;
    const prevHeight = scroller ? scroller.scrollHeight : 0;
    const prevTop = scroller ? scroller.scrollTop : 0;
    updateInfiniteResumeBar();
    if (hadScroll && scroller) {
      const nextTop = prevTop + (scroller.scrollHeight - prevHeight);
      scroller.scrollTop = nextTop;
      state.lastScrollTop = nextTop;
    }
    updateInfiniteStatus();
    updateScrollTopButton();
    if (state.hasMore) scheduleInfiniteCheck();
    return;
  }

  // Switching Infinite -> Pages: land on the page containing the currently visible top item
  const anchorIdx = getFirstVisibleGlobalIndex();
  state.pagingMode = "paged";
  state.infiniteStartOffset = 0;
  state.offset = Math.floor(anchorIdx / state.pageSize) * state.pageSize;
  saveUiPrefs();
  scrollMainToTop();
  loadView();
});

$("infinite-resume-bar").addEventListener("click", (e) => {
  if (e.target.closest("[data-inf-prev]")) {
    loadPrevious();
    return;
  }
  if (e.target.closest("[data-inf-top]")) {
    state.offset = 0;
    state.infiniteStartOffset = 0;
    scrollMainToTop();
    loadView();
  }
});

$("btn-scroll-top").addEventListener("click", () => {
  const scroller = $("main-scroll");
  if (!scroller) return;
  if (scroller.scrollTop <= 120 && state.infiniteStartOffset > 0) {
    state.offset = 0;
    state.infiniteStartOffset = 0;
    scrollMainToTop();
    loadView();
    return;
  }
  state.suppressAutoPrevUntil = Date.now() + 1000;
  scroller.scrollTo({ top: 0, behavior: "smooth" });
});

$("page-size-select").addEventListener("change", (e) => {
  const nextSize = Number(e.target.value);
  if (!VALID_PAGE_SIZES.includes(nextSize) || nextSize === state.pageSize) return;
  const anchorIdx = state.pagingMode === "paged" ? getFirstVisibleGlobalIndex() : state.offset;
  state.pageSize = nextSize;
  state.offset = Math.floor(anchorIdx / nextSize) * nextSize;
  saveUiPrefs();
  if (state.pagingMode === "paged") {
    scrollMainToTop();
    loadView();
  }
});

$("thumb-size-slider").addEventListener("input", (e) => {
  state.thumbSize = Number(e.target.value);
  document.documentElement.style.setProperty("--thumb-min", `${state.thumbSize}px`);
  saveUiPrefs();
});

$("chk-info-pane").addEventListener("change", (e) => {
  state.showInfoPane = e.target.checked;
  $("info-pane").classList.toggle("hidden", !state.showInfoPane);
  saveUiPrefs();
  if (isInfoPaneVisible()) {
    if (state.infoItemId) {
      populateInfoPane(state.infoItemId);
    } else if (state.loadedKind === "items" && state.loadedItems.length) {
      syncInfoPaneSelection(state.loadedItems);
    }
  }
});

$("tag-ns-select").addEventListener("change", (e) => {
  state.tagNs = e.target.value;
  loadTags();
});

let tagSearchTimer = null;
$("tag-search").addEventListener("input", (e) => {
  state.tagFilterText = e.target.value;
  clearTimeout(tagSearchTimer);
  tagSearchTimer = setTimeout(loadTags, 200);
});

$("tag-list").addEventListener("click", (e) => {
  const incBtn = e.target.closest("[data-tag-inc]");
  if (incBtn) {
    toggleIncludeTag(incBtn.dataset.tagInc);
    return;
  }
  const excBtn = e.target.closest("[data-tag-exc]");
  if (excBtn) {
    toggleExcludeTag(excBtn.dataset.tagExc);
  }
});

$("active-filters").addEventListener("click", (e) => {
  if (e.target.closest("[data-clear-q]")) {
    state.q = "";
    $("search-input").value = "";
    state.offset = 0;
    loadView();
    return;
  }
  const rmInc = e.target.closest("[data-rm-inc]");
  if (rmInc) {
    toggleIncludeTag(rmInc.dataset.rmInc);
    return;
  }
  const rmExc = e.target.closest("[data-rm-exc]");
  if (rmExc) {
    toggleExcludeTag(rmExc.dataset.rmExc);
  }
});

let hoverInfoTimer = null;
$("grid-container").addEventListener("mouseover", (e) => {
  if (!isInfoPaneVisible()) return;
  const el = e.target.closest("[data-item-id]");
  if (!el) return;
  const id = Number(el.dataset.itemId);
  if (!id || id === state.infoItemId) return;
  clearTimeout(hoverInfoTimer);
  hoverInfoTimer = setTimeout(() => populateInfoPane(id), 100);
});

$("grid-container").addEventListener("contextmenu", (e) => {
  const pill = e.target.closest("[data-card-fav]");
  if (!pill) return;
  e.preventDefault();
  const id = Number(pill.dataset.cardFav);
  const curFid = pill.dataset.folderId ? Number(pill.dataset.folderId) : null;
  openFavFolderPopover({
    itemId: id,
    favorite: pill.dataset.val === "1",
    favoriteFolderId: curFid,
    anchorEl: pill,
  });
});

$("grid-container").addEventListener("click", (e) => {
  const el = e.target.closest("[data-series-id], [data-item-id]");
  if (!el) return;
  if (el.dataset.seriesId) {
    state.seriesId = Number(el.dataset.seriesId);
    loadView();
  } else if (el.dataset.itemId) {
    const id = Number(el.dataset.itemId);
    if (isInfoPaneVisible()) {
      populateInfoPane(id);
    }
    openItemDetail(id);
  }
});

$("info-pane-body").addEventListener("click", async (e) => {
  const readBtn = e.target.closest("[data-info-read]");
  if (readBtn) {
    openReader(Number(readBtn.dataset.infoRead));
    return;
  }
  const favBtn = e.target.closest("[data-info-fav]");
  if (favBtn) {
    const id = Number(favBtn.dataset.infoFav);
    const nextVal = favBtn.dataset.val !== "1";
    await applyItemFavorite(id, nextVal, null);
    return;
  }
  const hideBtn = e.target.closest("[data-info-hide]");
  if (hideBtn) {
    const id = Number(hideBtn.dataset.infoHide);
    const nextVal = hideBtn.dataset.val !== "1";
    try {
      await apiFetch(`/api/items/${id}/flags`, {
        method: "POST",
        body: JSON.stringify({ hidden: nextVal }),
      });
      invalidateDetailCache(id);
      loadView();
    } catch (err) {
      showToast(err.message);
    }
    return;
  }
  const editBtn = e.target.closest("[data-info-edit]");
  if (editBtn) {
    openEditMetadataModal("item", Number(editBtn.dataset.infoEdit));
    return;
  }
  const matchBtn = e.target.closest("[data-info-match]");
  if (matchBtn) {
    openMatchModal("item", Number(matchBtn.dataset.infoMatch));
    return;
  }
  const tagBtn = e.target.closest("[data-info-tag]");
  if (tagBtn) {
    toggleIncludeTag(tagBtn.dataset.infoTag);
  }
});

$("info-pane-body").addEventListener("contextmenu", (e) => {
  const favBtn = e.target.closest("[data-info-fav]");
  if (favBtn) {
    e.preventDefault();
    const id = Number(favBtn.dataset.infoFav);
    const curFid = favBtn.dataset.folderId ? Number(favBtn.dataset.folderId) : null;
    openFavFolderPopover({
      itemId: id,
      favorite: favBtn.dataset.val === "1",
      favoriteFolderId: curFid,
      anchorEl: favBtn,
    });
    return;
  }
  const tagBtn = e.target.closest("[data-info-tag]");
  if (!tagBtn) return;
  e.preventDefault();
  toggleExcludeTag(tagBtn.dataset.infoTag);
});

$("btn-prev-page").addEventListener("click", () => {
  if (getCurrentPage() > 1) {
    goToPage(getCurrentPage() - 1);
  }
});

$("btn-next-page").addEventListener("click", () => {
  if (getCurrentPage() < getTotalPages()) {
    goToPage(getCurrentPage() + 1);
  }
});

$("page-jump-input").addEventListener("focus", (e) => {
  e.target.select();
});

$("page-jump-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    handlePageJumpSubmit();
    e.target.blur();
  }
});

$("page-jump-input").addEventListener("change", () => {
  handlePageJumpSubmit();
});

$("btn-scan").addEventListener("click", async () => {
  try {
    const res = await apiFetch("/api/libraries/scan", {
      method: "POST",
      body: JSON.stringify({ force: false, libraries: [] }),
    });
    updateScanBadge(res.scan);
    showToast(res.started ? "Library scan started." : "A scan is already running.");
  } catch (err) {
    showToast(err.message, 3500);
  }
});

$("btn-devices").addEventListener("click", async () => {
  try {
    const me = await apiFetch("/api/auth/me");
    const origin = window.location.origin;
    $("opds-url-input").value = `${origin}${me.opds_url}`;
    $("kindle-url-input").value = `${origin}${me.kindle_url}`;
    $("api-key-input").value = me.opds_token || "(auth disabled)";
    $("devices-modal").classList.remove("hidden");
  } catch (err) {
    showToast(err.message, 3500);
  }
});

document.addEventListener("click", (e) => {
  const pop = $("fav-folder-popover");
  if (pop && !pop.classList.contains("hidden") && !pop.contains(e.target)) {
    closeFavFolderPopover();
  }
  const closeBtn = e.target.closest("[data-close]");
  if (closeBtn) {
    $(closeBtn.dataset.close)?.classList.add("hidden");
    return;
  }
  const copyBtn = e.target.closest("[data-copy]");
  if (copyBtn) {
    const inp = $(copyBtn.dataset.copy);
    if (inp) {
      copyInputValue(inp);
    }
    return;
  }
  if (e.target.classList.contains("overlay") && e.target.id !== "auth-overlay") {
    e.target.classList.add("hidden");
  }
});

window.addEventListener("pandashelf:reader-closed", (e) => {
  const closedId = e.detail?.itemId ? Number(e.detail.itemId) : null;
  invalidateDetailCache(closedId);
  if (state.pagingMode !== "infinite" || state.nav === "continue") {
    loadView();
  }
});

window.addEventListener("pandashelf:open-fav-menu", (e) => {
  const d = e.detail;
  if (!d || !d.itemId || !d.anchorEl) return;
  openFavFolderPopover(d);
});

window.addEventListener("pandashelf:item-flags-changed", (e) => {
  const d = e.detail || {};
  if (d.itemId) {
    invalidateDetailCache(Number(d.itemId));
  }
  if (d.changed === "favorite") {
    loadFavoriteFolders();
    showToast(d.favorite ? "Marked as favorite." : "Removed from favorites.", 1800);
  } else if (d.changed === "hidden") {
    showToast(d.hidden ? "Item hidden." : "Item restored.", 1800);
  }
  if (state.pagingMode !== "infinite" || state.nav === "favorites" || d.changed === "hidden") {
    loadView();
  }
});

document.addEventListener("keydown", (e) => {
  if (!$("reader-overlay").classList.contains("hidden")) return;
  if (!$("auth-overlay").classList.contains("hidden")) return;

  if (e.key === "Escape") {
    const pop = $("fav-folder-popover");
    if (pop && !pop.classList.contains("hidden")) {
      closeFavFolderPopover();
      return;
    }
    for (const modalId of ["match-modal", "edit-meta-modal", "devices-modal", "detail-modal"]) {
      const m = $(modalId);
      if (m && !m.classList.contains("hidden")) {
        m.classList.add("hidden");
        return;
      }
    }
    if (isMobileViewport() && !$("sidebar").classList.contains("collapsed")) {
      closeMobileSidebar();
    }
    return;
  }

  const tag = e.target?.tagName?.toLowerCase();
  const inInput = tag === "input" || tag === "select" || tag === "textarea";

  // Ctrl+F (or '/') focuses library search when no modal is open
  const noModalOpen =
    $("detail-modal").classList.contains("hidden") &&
    $("match-modal").classList.contains("hidden") &&
    $("edit-meta-modal").classList.contains("hidden") &&
    $("devices-modal").classList.contains("hidden");

  if (noModalOpen && ((e.ctrlKey && e.key.toLowerCase() === "f") || (!inInput && e.key === "/"))) {
    e.preventDefault();
    const inp = $("search-input");
    inp.focus();
    inp.select();
    return;
  }

  // Favorite / Hide shortcuts when Item Detail modal is open
  if (
    !inInput &&
    !$("detail-modal").classList.contains("hidden") &&
    $("match-modal").classList.contains("hidden") &&
    $("edit-meta-modal").classList.contains("hidden")
  ) {
    if (matchesKeySequence(e, state.keys.toggle_fav || "F")) {
      e.preventDefault();
      $("detail-fav-btn")?.click();
    } else if (matchesKeySequence(e, state.keys.toggle_hide || "H")) {
      e.preventDefault();
      $("detail-hide-btn")?.click();
    }
  }
});

boot();
