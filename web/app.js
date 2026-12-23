import {
  matchesKeySequence,
  openReader,
  setReaderCanEditFlags,
  setReaderKeys,
} from "./reader.js";

const BASE = window.location.pathname.replace(/\/+$/, "");

const UI_PREFS_KEY = "pandashelf_web_ui_prefs_v1";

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
        sort: state.sort,
      }),
    );
  } catch {
    // ignore storage quota errors
  }
}

const _savedPrefs = loadUiPrefs();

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
  sort: _savedPrefs.sort || "posted_desc",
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
  limit: 48,
  offset: 0,
  total: 0,
  tags: [],
  tagNs: "",
  tagFilterText: "",
  ws: null,
  wsRetryMs: 2000,
};

const $ = (id) => document.getElementById(id);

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
    if (state.showInfoPane && state.infoItemId) {
      populateInfoPane(state.infoItemId, true);
    }
    return;
  }
  state.detailCache.delete(itemId);
  if (state.showInfoPane && state.infoItemId === itemId) {
    populateInfoPane(itemId, true);
  }
}

function syncInfoPaneSelection(items) {
  if (!state.showInfoPane) return;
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

    $("auth-overlay").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    await loadLibraries();
    await loadCategories();
    await loadTags();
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
  if (state.ws) {
    state.ws.close();
    state.ws = null;
  }
  state.detailCache.clear();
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
  if (state.ws) state.ws.close();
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
      loadCategories();
      loadTags();
      loadView();
    } else if (msg.type === "scan_error") {
      updateScanBadge({ running: false });
      showToast(`Scan error: ${msg.error}`, 4500);
    } else if (msg.type === "progress_updated") {
      if (msg.item_id) {
        invalidateDetailCache(Number(msg.item_id));
      }
      if ($("reader-overlay").classList.contains("hidden")) {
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
// Sidebar: Libraries & Tags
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

function updateNavActiveClasses() {
  document.querySelectorAll("#quick-nav .nav-item").forEach((el) => {
    el.classList.toggle("active", state.nav === el.dataset.nav);
  });
  renderLibraryNav();
}

async function loadCategories() {
  const params = new URLSearchParams();
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  const qs = params.toString();
  const data = await apiFetch(`/api/categories${qs ? `?${qs}` : ""}`);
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
  const params = new URLSearchParams({ limit: "200" });
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  if (state.seriesId !== null) {
    params.set("series_id", String(state.seriesId));
  }
  if (state.nav === "favorites") {
    params.set("fav_only", "true");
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
  if (state.showInfoPane && state.infoItemId) {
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
  if (state.showInfoPane && state.infoItemId) {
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
  const sortSel = $("sort-select");
  if (!options.some(([v]) => v === state.sort)) {
    state.sort = options[0][0];
  }
  sortSel.innerHTML = options
    .map(([v, label]) => `<option value="${v}" ${v === state.sort ? "selected" : ""}>${label}</option>`)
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

async function loadView() {
  syncToolbarControls();
  const grid = $("grid-container");
  const banner = $("series-banner");
  const empty = $("empty-state");
  const pager = $("pagination");

  banner.classList.add("hidden");
  empty.classList.add("hidden");
  grid.innerHTML = `<div class="muted">Loading...</div>`;

  try {
    if (state.seriesId !== null) {
      const detail = await apiFetch(`/api/series/${state.seriesId}`);
      state.seriesDetail = detail;
      state.total = detail.items.length;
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
      renderItemCards(detail.items);
      pager.classList.add("hidden");
      loadTags();
      syncInfoPaneSelection(detail.items);
      return;
    }

    if (state.nav === "continue") {
      const data = await apiFetch("/api/items/continue?limit=48");
      const items = data.items || [];
      state.total = items.length;
      $("view-title").textContent = "Continue Reading";
      $("view-count").textContent = `${items.length.toLocaleString()} item(s)`;
      renderItemCards(items);
      pager.classList.add("hidden");
      loadTags();
      syncInfoPaneSelection(items);
      return;
    }

    if (isSeriesModeActive()) {
      const lib = state.libraries.find((l) => l.id === state.libraryId);
      const params = new URLSearchParams({
        library_id: String(state.libraryId),
        sort: state.sort,
        limit: String(state.limit),
        offset: String(state.offset),
      });
      if (state.q) params.set("q", state.q);
      if (state.includeTags.length === 1) params.set("tag", state.includeTags[0]);

      const data = await apiFetch(`/api/series?${params}`);
      state.total = data.total || 0;
      $("view-title").textContent = lib ? `${lib.name}` : "Series";
      $("view-count").textContent = `${state.total.toLocaleString()} series`;
      renderSeriesCards(data.series || []);
      renderPagination();
      loadTags();
      return;
    }

    // Items query (Recent, Favorites, or Library in Items mode)
    const params = new URLSearchParams({
      sort: state.sort,
      limit: String(state.limit),
      offset: String(state.offset),
    });
    if (state.nav === "library" && state.libraryId) {
      params.set("library_id", String(state.libraryId));
    }
    if (state.nav === "favorites") {
      params.set("fav_only", "true");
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
    state.total = data.total || 0;

    if (state.nav === "favorites") {
      $("view-title").textContent = "Favorites";
    } else if (state.nav === "library") {
      const lib = state.libraries.find((l) => l.id === state.libraryId);
      $("view-title").textContent = lib ? lib.name : "Library";
    } else {
      $("view-title").textContent = "Recently Added";
    }
    $("view-count").textContent = `${state.total.toLocaleString()} items`;

    const items = data.items || [];
    renderItemCards(items);
    renderPagination();
    loadTags();
    syncInfoPaneSelection(items);
  } catch (err) {
    grid.innerHTML = "";
    showToast(err.message, 3500);
  }
}

function renderSeriesCards(seriesList) {
  const grid = $("grid-container");
  const empty = $("empty-state");
  grid.classList.remove("list-mode");
  if (!seriesList.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  grid.innerHTML = seriesList
    .map((ser) => {
      const cover = ser.cover_item_id
        ? `<img src="${BASE}/api/items/${ser.cover_item_id}/cover" alt="" loading="lazy" onerror="this.remove()">`
        : `<div class="cover-placeholder">${esc(ser.title)}</div>`;
      const meta = [`${ser.item_count} vol`, ser.publisher].filter(Boolean).join(" • ");
      return `
        <article class="card" data-series-id="${ser.id}">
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

function renderItemCards(items) {
  const grid = $("grid-container");
  const empty = $("empty-state");
  if (!items.length) {
    grid.classList.remove("list-mode");
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  if (state.viewLayout === "list") {
    grid.classList.add("list-mode");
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
        <tbody>
          ${items
            .map((it) => {
              const flags = (it.favorite ? "★" : "") + (it.hidden ? "⊘" : "");
              const rowCls = [
                it.hidden ? "hidden-row" : "",
                it.id === state.infoItemId ? "selected-row" : "",
              ]
                .filter(Boolean)
                .join(" ");
              return `
                <tr class="${rowCls}" data-item-id="${it.id}">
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
            .join("")}
        </tbody>
      </table>
    `;
    return;
  }

  grid.classList.remove("list-mode");
  grid.innerHTML = items
    .map((it) => {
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

      return `
        <article class="${cardCls}" data-item-id="${it.id}">
          <div class="card-cover">
            <img src="${BASE}/api/items/${it.id}/cover" alt="" loading="lazy" onerror="this.outerHTML='<div class=\\'cover-placeholder\\'>No Cover</div>'">
            <span class="badge ${badgeCls}">${esc(mtype)}</span>
            ${
              it.favorite || it.hidden
                ? `<span class="fav-pill" title="Flags">${it.favorite ? "&#9733;" : ""}${it.hidden ? "&#8856;" : ""}</span>`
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
  if (!state.showInfoPane) return;
  state.infoItemId = itemId;
  const body = $("info-pane-body");
  try {
    const it = await fetchItemDetailCached(itemId, force);
    if (state.infoItemId !== itemId) return;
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
    body.innerHTML = `
      <img class="info-pane-cover" src="${BASE}/api/items/${it.id}/cover" alt="" onerror="this.style.display='none'">
      <h3 class="info-pane-title">${esc(it.title || it.name)}</h3>
      ${it.alt_title && it.alt_title !== it.title ? `<div class="muted" style="font-size:11px;margin-bottom:6px;">${esc(it.alt_title)}</div>` : ""}
      <div class="info-pane-meta">${metaBits.join(" &middot; ")}</div>
      <div class="info-pane-actions">
        <button class="btn primary" data-info-read="${it.id}">Read</button>
        <a class="btn" href="${BASE}/api/items/${it.id}/download">Download</a>
        ${admin ? `<button class="btn" data-info-fav="${it.id}" data-val="${it.favorite ? "1" : "0"}">${it.favorite ? "★ Fav" : "☆ Fav"}</button>` : ""}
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

function renderPagination() {
  const pager = $("pagination");
  if (state.total <= state.limit && state.offset === 0) {
    pager.classList.add("hidden");
    return;
  }
  pager.classList.remove("hidden");
  const start = state.offset + 1;
  const end = Math.min(state.total, state.offset + state.limit);
  $("page-info").textContent = `${start.toLocaleString()}-${end.toLocaleString()} of ${state.total.toLocaleString()}`;
  $("btn-prev-page").disabled = state.offset <= 0;
  $("btn-next-page").disabled = state.offset + state.limit >= state.total;
}

// ------------------------------------------------------------------
// Item Detail Modal
// ------------------------------------------------------------------
async function openItemDetail(itemId) {
  const modal = $("detail-modal");
  const body = $("detail-body");
  body.innerHTML = `<div class="muted">Loading details...</div>`;
  modal.classList.remove("hidden");

  try {
    const it = await fetchItemDetailCached(itemId, true);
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
            ${
              admin
                ? `<button class="btn" id="detail-fav-btn" data-fav-id="${it.id}" data-fav-val="${it.favorite ? "1" : "0"}">
              ${it.favorite ? "&#9733; Favorited" : "&#9734; Favorite"}
            </button>`
                : ""
            }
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

  const favBtn = e.target.closest("[data-fav-id]");
  if (favBtn) {
    const id = Number(favBtn.dataset.favId);
    const nextVal = favBtn.dataset.favVal !== "1";
    try {
      await apiFetch(`/api/items/${id}/flags`, {
        method: "POST",
        body: JSON.stringify({ favorite: nextVal }),
      });
      favBtn.dataset.favVal = nextVal ? "1" : "0";
      favBtn.innerHTML = nextVal ? "&#9733; Favorited" : "&#9734; Favorite";
      invalidateDetailCache(id);
      loadView();
    } catch (err) {
      showToast(err.message);
    }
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

  if (!query && !isbn) return;
  if (!checkedProvs.length) {
    showToast("Select at least one provider.");
    return;
  }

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
        providers: checkedProvs,
        limit_per_provider: 6,
        refresh: $("match-refresh-cb").checked,
      }),
    });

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
    resBox.innerHTML = "";
    errBox.textContent = err.message;
    errBox.classList.remove("hidden");
  } finally {
    btn.disabled = false;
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
    await loadTags();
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
    await loadTags();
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
// Event Wiring
// ------------------------------------------------------------------
$("btn-menu").addEventListener("click", () => {
  $("sidebar").classList.toggle("collapsed");
});

$("brand-home").addEventListener("click", (e) => {
  e.preventDefault();
  state.nav = "recent";
  state.libraryId = null;
  state.seriesId = null;
  state.q = "";
  state.category = "";
  state.includeTags = [];
  state.excludeTags = [];
  state.offset = 0;
  $("search-input").value = "";
  updateNavActiveClasses();
  loadCategories();
  loadTags();
  loadView();
});

$("quick-nav").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-nav]");
  if (!btn) return;
  state.nav = btn.dataset.nav;
  state.libraryId = null;
  state.seriesId = null;
  state.offset = 0;
  updateNavActiveClasses();
  loadCategories();
  loadTags();
  loadView();
});

$("library-nav").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-lib-id]");
  if (!btn) return;
  const id = Number(btn.dataset.libId);
  const lib = state.libraries.find((l) => l.id === id);
  state.nav = "library";
  state.libraryId = id;
  state.seriesId = null;
  state.libraryMode = (lib?.series_count || 0) > 0 ? "series" : "items";
  state.offset = 0;
  updateNavActiveClasses();
  loadCategories();
  loadTags();
  loadView();
});

$("view-switch").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-mode]");
  if (!btn) return;
  state.libraryMode = btn.dataset.mode;
  state.offset = 0;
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
  state.sort = e.target.value;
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
  if (!btn) return;
  state.viewLayout = btn.dataset.layout;
  saveUiPrefs();
  loadView();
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
  if (state.showInfoPane && state.infoItemId) {
    populateInfoPane(state.infoItemId);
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
  if (!state.showInfoPane) return;
  const el = e.target.closest("[data-item-id]");
  if (!el) return;
  const id = Number(el.dataset.itemId);
  if (!id || id === state.infoItemId) return;
  clearTimeout(hoverInfoTimer);
  hoverInfoTimer = setTimeout(() => populateInfoPane(id), 100);
});

$("grid-container").addEventListener("click", (e) => {
  const el = e.target.closest("[data-series-id], [data-item-id]");
  if (!el) return;
  if (el.dataset.seriesId) {
    state.seriesId = Number(el.dataset.seriesId);
    loadView();
  } else if (el.dataset.itemId) {
    const id = Number(el.dataset.itemId);
    if (state.showInfoPane) {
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
    try {
      await apiFetch(`/api/items/${id}/flags`, {
        method: "POST",
        body: JSON.stringify({ favorite: nextVal }),
      });
      invalidateDetailCache(id);
      loadView();
    } catch (err) {
      showToast(err.message);
    }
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
  const tagBtn = e.target.closest("[data-info-tag]");
  if (!tagBtn) return;
  e.preventDefault();
  toggleExcludeTag(tagBtn.dataset.infoTag);
});

$("btn-prev-page").addEventListener("click", () => {
  state.offset = Math.max(0, state.offset - state.limit);
  loadView();
});

$("btn-next-page").addEventListener("click", () => {
  if (state.offset + state.limit < state.total) {
    state.offset += state.limit;
    loadView();
  }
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
  const closeBtn = e.target.closest("[data-close]");
  if (closeBtn) {
    $(closeBtn.dataset.close)?.classList.add("hidden");
    return;
  }
  const copyBtn = e.target.closest("[data-copy]");
  if (copyBtn) {
    const inp = $(copyBtn.dataset.copy);
    if (inp) {
      navigator.clipboard.writeText(inp.value).then(() => showToast("Copied to clipboard."));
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
  loadView();
});

window.addEventListener("pandashelf:item-flags-changed", (e) => {
  const d = e.detail || {};
  if (d.itemId) {
    invalidateDetailCache(Number(d.itemId));
  }
  if (d.changed === "favorite") {
    showToast(d.favorite ? "Marked as favorite." : "Removed from favorites.", 1800);
  } else if (d.changed === "hidden") {
    showToast(d.hidden ? "Item hidden." : "Item restored.", 1800);
  }
  loadView();
});

document.addEventListener("keydown", (e) => {
  if (!$("reader-overlay").classList.contains("hidden")) return;
  if (!$("auth-overlay").classList.contains("hidden")) return;

  if (e.key === "Escape") {
    $("match-modal").classList.add("hidden");
    $("edit-meta-modal").classList.add("hidden");
    $("detail-modal").classList.add("hidden");
    $("devices-modal").classList.add("hidden");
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