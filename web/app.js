import { matchesKeySequence, openReader, setReaderKeys } from "./reader.js";

const BASE = window.location.pathname.replace(/\/+$/, "");

const ITEM_SORTS = [
  ["added_desc", "Recently Added"],
  ["posted_desc", "Date Posted (Newest)"],
  ["title_asc", "Title (A-Z)"],
  ["title_desc", "Title (Z-A)"],
  ["rating_desc", "Highest Rated"],
  ["pages_desc", "Most Pages"],
];

const SERIES_SORTS = [
  ["title_asc", "Title (A-Z)"],
  ["title_desc", "Title (Z-A)"],
  ["updated_desc", "Recently Updated"],
  ["count_desc", "Most Volumes"],
];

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
  sort: "added_desc",
  keys: {},
  includeTags: [],
  excludeTags: [],
  limit: 48,
  offset: 0,
  total: 0,
  tags: [],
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
    setReaderKeys(state.keys);
    $("btn-logout").classList.toggle("hidden", !state.authEnabled);

    if (state.authEnabled && !status.authenticated) {
      showAuthOverlay(Boolean(status.needs_setup));
      return;
    }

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
      loadLibraries();
      loadCategories();
      loadTags();
      loadView();
    } else if (msg.type === "scan_error") {
      updateScanBadge({ running: false });
      showToast(`Scan error: ${msg.error}`, 4500);
    } else if (msg.type === "progress_updated") {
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
  const params = new URLSearchParams({ limit: "120" });
  if (state.nav === "library" && state.libraryId) {
    params.set("library_id", String(state.libraryId));
  }
  if (state.tagFilterText.trim()) {
    params.set("q", state.tagFilterText.trim());
  }
  const data = await apiFetch(`/api/tags?${params}`);
  state.tags = data.tags || [];
  renderTags();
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

    renderItemCards(data.items || []);
    renderPagination();
  } catch (err) {
    grid.innerHTML = "";
    showToast(err.message, 3500);
  }
}

function renderSeriesCards(seriesList) {
  const grid = $("grid-container");
  const empty = $("empty-state");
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
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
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

      return `
        <article class="card" data-item-id="${it.id}">
          <div class="card-cover">
            <img src="${BASE}/api/items/${it.id}/cover" alt="" loading="lazy" onerror="this.outerHTML='<div class=\\'cover-placeholder\\'>No Cover</div>'">
            <span class="badge ${badgeCls}">${esc(mtype)}</span>
            ${it.favorite ? `<span class="fav-pill" title="Favorite">&#9733;</span>` : ""}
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
    const it = await apiFetch(`/api/items/${itemId}`);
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
            <button class="btn" id="detail-fav-btn" data-fav-id="${it.id}" data-fav-val="${it.favorite ? "1" : "0"}">
              ${it.favorite ? "&#9733; Favorited" : "&#9734; Favorite"}
            </button>
            <button class="btn" id="detail-hide-btn" data-hide-id="${it.id}" data-hide-val="${it.hidden ? "1" : "0"}">
              ${it.hidden ? "Unhide" : "Hide"}
            </button>
            ${isAdminUser() ? `<button class="btn" data-edit-item="${it.id}">Edit Metadata</button>` : ""}
            ${
              isAdminUser() && getLibraryExternalProviders(it.library_id).length > 0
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
                  .map(
                    (t) =>
                      `<button class="detail-tag" data-detail-tag="${esc(t.full_tag)}">${esc(t.full_tag)}</button>`,
                  )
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
    if (!state.includeTags.includes(tag)) {
      toggleIncludeTag(tag);
    }
  }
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
  loadView();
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

$("grid-container").addEventListener("click", (e) => {
  const card = e.target.closest(".card");
  if (!card) return;
  if (card.dataset.seriesId) {
    state.seriesId = Number(card.dataset.seriesId);
    loadView();
  } else if (card.dataset.itemId) {
    openItemDetail(Number(card.dataset.itemId));
  }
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

window.addEventListener("pandashelf:reader-closed", () => {
  loadView();
});

window.addEventListener("pandashelf:item-flags-changed", (e) => {
  const d = e.detail || {};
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
