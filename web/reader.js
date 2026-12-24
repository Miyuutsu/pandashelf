const BASE = window.location.pathname.replace(/\/+$/, "");
const PREFS_KEY = "pandashelf_reader_prefs_v1";

const DEFAULT_KEYS = {
  prev_page: "Left",
  prev_page_alt: "Down",
  next_page: "Right",
  next_page_alt: "Up",
  fullscreen: "F11",
  zoom_in: "=",
  zoom_out: "-",
  zoom_reset: "0",
  toggle_fav: "F",
  toggle_hide: "H",
  close_viewer: "Ctrl+W",
};

const QT_KEY_ALIASES = {
  left: "arrowleft",
  right: "arrowright",
  up: "arrowup",
  down: "arrowdown",
  esc: "escape",
  escape: "escape",
  return: "enter",
  enter: "enter",
  space: " ",
  pgup: "pageup",
  pageup: "pageup",
  pgdown: "pagedown",
  pagedown: "pagedown",
  del: "delete",
  delete: "delete",
  ins: "insert",
  home: "home",
  end: "end",
  tab: "tab",
  backspace: "backspace",
  plus: "+",
  minus: "-",
  equal: "=",
};

const DEFAULT_PREFS = {
  comicMode: "single", // "single" | "double" | "webtoon"
  comicFit: "contain", // "contain" | "width" | "height" | "original" | "custom"
  comicCoverSolo: true,
  comicTapNav: "ltr", // "ltr" | "rtl" | "auto" | "off"
  epubTheme: "dark", // "dark" | "sepia" | "light"
  epubFontSize: 18,
  epubFont: "serif", // "serif" | "sans"
  epubWidth: "medium", // "narrow" | "medium" | "wide"
  epubTapNav: "ltr", // "ltr" | "rtl" | "off"
};

const EPUB_THEMES = {
  dark: { bg: "#14171d", fg: "#dfe4ec", link: "#7aaeff" },
  sepia: { bg: "#f4ecd8", fg: "#33291e", link: "#7a4d1d" },
  light: { bg: "#fafafa", fg: "#181a1f", link: "#1a5fd0" },
};

const EPUB_WIDTHS = {
  narrow: "640px",
  medium: "780px",
  wide: "980px",
};

const $ = (id) => document.getElementById(id);

let activeKeys = { ...DEFAULT_KEYS };
let canEditFlags = true;

function withBase(url) {
  const s = String(url || "");
  if (!BASE || !s.startsWith("/")) return s;
  if (s === BASE || s.startsWith(`${BASE}/`)) return s;
  return `${BASE}${s}`;
}

export function setReaderKeys(keys) {
  activeKeys = { ...DEFAULT_KEYS, ...(keys || {}) };
  syncKeybindTooltips();
}

export function setReaderCanEditFlags(allowed) {
  canEditFlags = Boolean(allowed);
  syncFlagButtons();
}

export function matchesKeySequence(e, seq) {
  if (!seq || typeof seq !== "string") return false;
  const raw = seq.trim();
  if (!raw) return false;

  let wantCtrl = false;
  let wantAlt = false;
  let wantShift = false;
  let wantMeta = false;
  let keyToken = raw;

  if (raw.includes("+") && raw !== "+") {
    const parts = [];
    let buf = "";
    for (let i = 0; i < raw.length; i++) {
      if (raw[i] === "+" && buf.length > 0) {
        parts.push(buf);
        buf = "";
      } else {
        buf += raw[i];
      }
    }
    if (buf) parts.push(buf);
    keyToken = parts.pop() || "";
    for (const mod of parts) {
      const m = mod.trim().toLowerCase();
      if (m === "ctrl" || m === "control") wantCtrl = true;
      else if (m === "alt") wantAlt = true;
      else if (m === "shift") wantShift = true;
      else if (m === "meta" || m === "cmd" || m === "super") wantMeta = true;
    }
  }

  const normWant = QT_KEY_ALIASES[keyToken.toLowerCase()] ?? keyToken.toLowerCase();
  const normGot = (e.key || "").toLowerCase();

  if (Boolean(e.ctrlKey) !== wantCtrl) return false;
  if (Boolean(e.altKey) !== wantAlt) return false;
  if (Boolean(e.metaKey) !== wantMeta) return false;

  const isPunct = normWant.length === 1 && !/[a-z0-9 ]/.test(normWant);
  if (!isPunct && Boolean(e.shiftKey) !== wantShift) return false;
  if (isPunct && wantShift && !e.shiftKey) return false;

  if (normGot === normWant) return true;
  if (normWant === "=" && (normGot === "+" || e.code === "NumpadAdd")) return true;
  if (normWant === "-" && (normGot === "_" || e.code === "NumpadSubtract")) return true;
  return false;
}

function syncKeybindTooltips() {
  const favBtn = $("reader-btn-fav");
  const hideBtn = $("reader-btn-hide");
  const fsBtn = $("reader-btn-fullscreen");
  const zoutBtn = $("reader-btn-zout");
  const zinBtn = $("reader-btn-zin");
  const zresetBtn = $("reader-btn-zreset");
  if (favBtn) {
    const folderNote = rstate.item?.favorite
      ? rstate.item.favorite_folder_name
        ? ` [${rstate.item.favorite_folder_name}]`
        : " [Unsorted]"
      : "";
    favBtn.title = `Toggle Favorite${folderNote} (${activeKeys.toggle_fav || "F"} • Right-click: pick folder)`;
  }
  if (hideBtn) hideBtn.title = `Toggle Hide (${activeKeys.toggle_hide || "H"})`;
  if (fsBtn) fsBtn.title = `Toggle Fullscreen (${activeKeys.fullscreen || "F11"} or double-click)`;
  if (zoutBtn) zoutBtn.title = `Zoom out (${activeKeys.zoom_out || "-"})`;
  if (zinBtn) zinBtn.title = `Zoom in (${activeKeys.zoom_in || "="})`;
  if (zresetBtn) zresetBtn.title = `Reset zoom (${activeKeys.zoom_reset || "0"})`;
}

function loadPrefs() {
  try {
    const saved = { ...DEFAULT_PREFS, ...JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") };
    if (saved.comicFit === "custom") saved.comicFit = "contain";
    return saved;
  } catch {
    return { ...DEFAULT_PREFS };
  }
}

function savePrefs(prefs) {
  try {
    const toStore = { ...prefs };
    if (toStore.comicFit === "custom") toStore.comicFit = rstate.baseComicFit || "contain";
    localStorage.setItem(PREFS_KEY, JSON.stringify(toStore));
  } catch {
    // ignore storage quota errors
  }
}

function encodePathSegments(path) {
  return String(path || "")
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function apiJson(path, opts = {}) {
  const res = await fetch(`${BASE}${path}`, {
    credentials: "same-origin",
    headers: {
      ...(opts.body ? { "Content-Type": "application/json" } : {}),
      ...(opts.headers || {}),
    },
    ...opts,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data?.detail) detail = data.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return res.json();
}

const rstate = {
  open: false,
  openSeq: 0,
  renderSeq: 0,
  item: null,
  mediaType: "comic", // "comic" | "pdf" | "epub"
  prefs: loadPrefs(),
  baseComicFit: "contain",
  rtl: false,
  zoomFactor: 1.0,
  effectiveScale: 1.0,
  // Series sibling navigation
  prevItemId: null,
  nextItemId: null,
  // Comic / PDF state
  pages: [],
  pageIdx: 0,
  webtoonObserver: null,
  preloadCache: new Map(),
  // Mouse wheel & drag-to-pan state
  lastEdgeTurn: 0,
  wheelAccum: 0,
  dragging: false,
  didDrag: false,
  dragStartX: 0,
  dragStartY: 0,
  dragScrollLeft: 0,
  dragScrollTop: 0,
  // EPUB state
  epubFileBase: "",
  epubSpine: [],
  epubToc: [],
  epubSpineIdx: 0,
  epubPendingScroll: 0,
  epubPendingFragment: "",
  epubHudKey: "",
  suppressClickUntil: 0,
  // Progress debounce
  saveTimer: null,
  dirtyPayload: null,
};
rstate.baseComicFit = rstate.prefs.comicFit === "custom" ? "contain" : rstate.prefs.comicFit;

let _initialized = false;

function syncSettingsUI() {
  const isEpub = rstate.mediaType === "epub";
  $("reader-comic-settings").classList.toggle("hidden", isEpub);
  $("reader-epub-settings").classList.toggle("hidden", !isEpub);

  $("reader-comic-mode").value = rstate.prefs.comicMode;
  $("reader-comic-fit").value = rstate.prefs.comicFit;
  $("reader-comic-rtl").checked = rstate.rtl;
  $("reader-comic-cover-solo").checked = Boolean(rstate.prefs.comicCoverSolo);
  $("reader-comic-tap").value = rstate.prefs.comicTapNav || "ltr";

  $("reader-epub-theme").value = rstate.prefs.epubTheme;
  $("reader-epub-fontsize").value = String(rstate.prefs.epubFontSize);
  $("reader-epub-fontsize-val").textContent = `${rstate.prefs.epubFontSize}px`;
  $("reader-epub-font").value = rstate.prefs.epubFont;
  $("reader-epub-width").value = rstate.prefs.epubWidth;
  $("reader-epub-tap").value = rstate.prefs.epubTapNav || "ltr";
  updateZoomLabel();
  syncFlagButtons();
}

function syncFlagButtons() {
  const favBtn = $("reader-btn-fav");
  const hideBtn = $("reader-btn-hide");
  if (!favBtn || !hideBtn) return;
  // Favorites are per-user (available to all signed-in users); Hide stays admin-only
  favBtn.classList.remove("hidden");
  hideBtn.classList.toggle("hidden", !canEditFlags);
  const fav = Boolean(rstate.item?.favorite);
  const hid = Boolean(rstate.item?.hidden);
  favBtn.innerHTML = fav ? "&#9733;" : "&#9734;";
  favBtn.classList.toggle("active-fav", fav);
  hideBtn.classList.toggle("active-hide", hid);
  syncKeybindTooltips();
}

function updateZoomLabel() {
  const lbl = $("reader-btn-zreset");
  if (!lbl) return;
  if (rstate.mediaType === "epub") {
    lbl.textContent = `${rstate.prefs.epubFontSize}px`;
    return;
  }
  if (rstate.prefs.comicFit === "custom") {
    lbl.textContent = `${Math.round(rstate.zoomFactor * 100)}%`;
  } else if (rstate.prefs.comicFit === "original") {
    lbl.textContent = "100%";
  } else if (rstate.effectiveScale > 0) {
    lbl.textContent = `${Math.round(rstate.effectiveScale * 100)}%`;
  } else {
    lbl.textContent = "Fit";
  }
}

function setLoading(flag) {
  $("reader-loading").classList.toggle("hidden", !flag);
}

// ------------------------------------------------------------------
// Progress & Flags Persistence
// ------------------------------------------------------------------
function scheduleProgressSave(payload, immediate = false, keepalive = false) {
  if (!rstate.item) return;
  rstate.dirtyPayload = { itemId: rstate.item.id, ...payload };
  clearTimeout(rstate.saveTimer);
  if (immediate) {
    flushProgressSave({ keepalive });
  } else {
    rstate.saveTimer = setTimeout(() => flushProgressSave(), 650);
  }
}

async function flushProgressSave({ keepalive = false } = {}) {
  clearTimeout(rstate.saveTimer);
  const pending = rstate.dirtyPayload;
  if (!pending) return;
  rstate.dirtyPayload = null;
  const { itemId, ...body } = pending;
  try {
    await apiJson(`/api/items/${itemId}/progress`, {
      method: "POST",
      body: JSON.stringify(body),
      keepalive: Boolean(keepalive),
    });
  } catch {
    // non-fatal network failure
  }
}

function flushOnPageLeave() {
  if (!rstate.open || !rstate.item) return;
  if (rstate.mediaType === "epub") {
    saveEpubProgress(true, true);
  } else if (rstate.dirtyPayload) {
    flushProgressSave({ keepalive: true });
  }
}

async function toggleReaderFlag(kind) {
  if (!rstate.item) return;
  if (kind === "hidden" && !canEditFlags) return;
  const payload =
    kind === "favorite"
      ? { favorite: !rstate.item.favorite }
      : { hidden: !rstate.item.hidden };
  try {
    const res = await apiJson(`/api/items/${rstate.item.id}/flags`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (!rstate.item || rstate.item.id !== res.item_id) return;
    rstate.item.favorite = Boolean(res.favorite);
    rstate.item.favorite_folder_id = res.favorite_folder_id ?? null;
    rstate.item.favorite_folder_name = res.favorite_folder_name || "";
    rstate.item.hidden = Boolean(res.hidden);
    syncFlagButtons();
    window.dispatchEvent(
      new CustomEvent("pandashelf:item-flags-changed", {
        detail: {
          itemId: rstate.item.id,
          favorite: rstate.item.favorite,
          favoriteFolderId: rstate.item.favorite_folder_id,
          favoriteFolderName: rstate.item.favorite_folder_name,
          hidden: rstate.item.hidden,
          changed: kind,
        },
      }),
    );
  } catch {
    // ignore
  }
}

// ------------------------------------------------------------------
// Zoom Controls (Comic/PDF + EPUB)
// ------------------------------------------------------------------
function applyComicZoomToImages() {
  const stage = $("reader-comic-stage");
  const imgs = Array.from(stage.querySelectorAll("img.reader-page-img"));
  const mode = rstate.prefs.comicMode;
  const fit = rstate.prefs.comicFit;

  if (fit === "custom") {
    for (const img of imgs) {
      if (img.naturalWidth > 0 && img.naturalHeight > 0) {
        const w = Math.max(40, Math.round(img.naturalWidth * rstate.zoomFactor));
        const h = Math.max(40, Math.round(img.naturalHeight * rstate.zoomFactor));
        img.style.width = `${w}px`;
        img.style.height = `${h}px`;
        img.style.maxWidth = "none";
        img.style.maxHeight = "none";
      }
    }
    rstate.effectiveScale = rstate.zoomFactor;
  } else {
    for (const img of imgs) {
      img.style.width = "";
      img.style.height = "";
      img.style.maxWidth = "";
      img.style.maxHeight = "";
    }
    const first = imgs[0];
    if (first && first.naturalWidth > 0 && first.clientWidth > 0) {
      rstate.effectiveScale = first.clientWidth / first.naturalWidth;
    } else if (fit === "original") {
      rstate.effectiveScale = 1.0;
    }
  }

  const overflowX = stage.scrollWidth > stage.clientWidth + 2;
  const overflowY = stage.scrollHeight > stage.clientHeight + 2;
  if (mode !== "webtoon") {
    stage.classList.toggle("overflow-x", overflowX);
    stage.classList.toggle("overflow-y", overflowY);
    stage.classList.toggle("can-pan", overflowX || overflowY);
  } else {
    stage.classList.toggle("overflow-x", overflowX);
    stage.classList.remove("overflow-y");
    stage.classList.toggle("can-pan", overflowX);
  }
  updateZoomLabel();
}

function adjustZoom(mult) {
  if (rstate.mediaType === "epub") {
    const delta = mult > 1 ? 1 : -1;
    rstate.prefs.epubFontSize = Math.max(12, Math.min(36, rstate.prefs.epubFontSize + delta));
    $("reader-epub-fontsize").value = String(
      Math.max(14, Math.min(28, rstate.prefs.epubFontSize)),
    );
    $("reader-epub-fontsize-val").textContent = `${rstate.prefs.epubFontSize}px`;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
    updateZoomLabel();
    return;
  }

  const base =
    rstate.prefs.comicFit === "custom" ? rstate.zoomFactor : rstate.effectiveScale || 1.0;
  rstate.zoomFactor = Math.max(0.1, Math.min(8.0, base * mult));
  rstate.prefs.comicFit = "custom";
  $("reader-comic-fit").value = "custom";
  const stage = $("reader-comic-stage");
  stage.className = `reader-comic-stage mode-${rstate.prefs.comicMode} fit-custom${rstate.rtl ? " rtl" : ""}`;
  applyComicZoomToImages();
}

function resetZoom() {
  if (rstate.mediaType === "epub") {
    rstate.prefs.epubFontSize = DEFAULT_PREFS.epubFontSize;
    $("reader-epub-fontsize").value = String(rstate.prefs.epubFontSize);
    $("reader-epub-fontsize-val").textContent = `${rstate.prefs.epubFontSize}px`;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
    updateZoomLabel();
    return;
  }

  rstate.prefs.comicFit = rstate.baseComicFit || "contain";
  rstate.zoomFactor = 1.0;
  $("reader-comic-fit").value = rstate.prefs.comicFit;
  const stage = $("reader-comic-stage");
  stage.className = `reader-comic-stage mode-${rstate.prefs.comicMode} fit-${rstate.prefs.comicFit}${rstate.rtl ? " rtl" : ""}`;
  applyComicZoomToImages();
}

// ------------------------------------------------------------------
// Comic / PDF Reader
// ------------------------------------------------------------------
function destroyWebtoonObserver() {
  if (rstate.webtoonObserver) {
    rstate.webtoonObserver.disconnect();
    rstate.webtoonObserver = null;
  }
}

function getSpreadIndices(idx) {
  const total = rstate.pages.length;
  if (!total) return [];
  if (rstate.prefs.comicMode !== "double") return [idx];
  if (rstate.prefs.comicCoverSolo && idx === 0) return [0];

  let start = idx;
  if (rstate.prefs.comicCoverSolo) {
    if (start > 0 && start % 2 === 0) start -= 1;
  } else if (start % 2 === 1) {
    start -= 1;
  }
  const pair = [start];
  if (start + 1 < total) pair.push(start + 1);
  return pair;
}

function formatComicPageLabel(idx) {
  const total = rstate.pages.length;
  if (!total) return "0 / 0";
  const cur = Math.max(0, Math.min(total - 1, idx));
  if (rstate.prefs.comicMode === "double") {
    const spread = getSpreadIndices(cur);
    return spread.length === 2
      ? `${spread[0] + 1}-${spread[1] + 1} / ${total}`
      : `${cur + 1} / ${total}`;
  }
  return `${cur + 1} / ${total}`;
}

function preloadComicNeighbors(centerIdx) {
  const targets = [centerIdx + 1, centerIdx + 2, centerIdx + 3, centerIdx - 1];
  for (const idx of targets) {
    if (idx < 0 || idx >= rstate.pages.length) continue;
    const p = rstate.pages[idx];
    if (!p || p.is_video || rstate.preloadCache.has(p.url)) continue;
    const img = new Image();
    img.src = p.url;
    rstate.preloadCache.set(p.url, img);
    if (rstate.preloadCache.size > 16) {
      const oldest = rstate.preloadCache.keys().next().value;
      rstate.preloadCache.delete(oldest);
    }
  }
}

function updateComicHUD() {
  const total = rstate.pages.length;
  const cur = rstate.pageIdx;
  const slider = $("reader-slider");
  slider.min = "0";
  slider.max = String(Math.max(0, total - 1));
  slider.value = String(cur);

  $("reader-page-label").textContent = formatComicPageLabel(cur);
  $("reader-btn-prev").disabled = cur <= 0;
  $("reader-btn-next").disabled = cur >= total - 1;

  const pageNum = cur + 1;
  const pct = total > 0 ? Math.min(100, Math.round((pageNum / total) * 1000) / 10) : 0;
  scheduleProgressSave({
    page: pageNum,
    total_pages: total,
    location: `page:${pageNum}`,
    progress_pct: pct,
    completed: total > 0 && pageNum >= total,
  });
}

function renderComicStage() {
  destroyWebtoonObserver();
  const renderSeq = ++rstate.renderSeq;
  const stage = $("reader-comic-stage");
  const mode = rstate.prefs.comicMode;
  const fit = rstate.prefs.comicFit;

  stage.className = `reader-comic-stage mode-${mode} fit-${fit}${rstate.rtl ? " rtl" : ""}`;
  stage.innerHTML = "";

  if (!rstate.pages.length) {
    setLoading(false);
    stage.innerHTML = `<div class="muted">No readable pages found in this item.</div>`;
    return;
  }

  if (mode === "webtoon") {
    setLoading(false);
    const frag = document.createDocumentFragment();
    rstate.pages.forEach((p, idx) => {
      if (p.is_video) {
        const vid = document.createElement("video");
        vid.src = p.url;
        vid.controls = true;
        vid.style.maxWidth = "960px";
        vid.dataset.pageIdx = String(idx);
        frag.appendChild(vid);
      } else {
        const img = document.createElement("img");
        img.className = "reader-page-img";
        img.src = p.url;
        img.alt = p.name || `Page ${idx + 1}`;
        img.loading = idx <= rstate.pageIdx + 3 ? "eager" : "lazy";
        img.draggable = false;
        img.dataset.pageIdx = String(idx);
        img.onload = () => {
          if (renderSeq !== rstate.renderSeq || !rstate.open) return;
          if (rstate.prefs.comicFit === "custom") applyComicZoomToImages();
        };
        frag.appendChild(img);
      }
    });
    stage.appendChild(frag);

    rstate.webtoonObserver = new IntersectionObserver(
      (entries) => {
        if (renderSeq !== rstate.renderSeq || !rstate.open) return;
        let bestIdx = null;
        let bestRatio = 0;
        for (const ent of entries) {
          if (ent.isIntersecting && ent.intersectionRatio >= bestRatio) {
            bestRatio = ent.intersectionRatio;
            bestIdx = Number(ent.target.dataset.pageIdx);
          }
        }
        if (bestIdx !== null && bestIdx !== rstate.pageIdx) {
          rstate.pageIdx = bestIdx;
          updateComicHUD();
        }
      },
      { root: stage, threshold: [0.25, 0.5, 0.75] },
    );

    stage.querySelectorAll("[data-page-idx]").forEach((el) => {
      rstate.webtoonObserver.observe(el);
    });

    const target = stage.querySelector(`[data-page-idx="${rstate.pageIdx}"]`);
    if (target) {
      target.scrollIntoView({ behavior: "instant", block: "start" });
    }
    applyComicZoomToImages();
    updateComicHUD();
    return;
  }

  const indices = getSpreadIndices(rstate.pageIdx);
  setLoading(true);
  let remaining = indices.length;

  const doneOne = () => {
    if (renderSeq !== rstate.renderSeq || !rstate.open) return;
    remaining -= 1;
    if (remaining <= 0) {
      setLoading(false);
      applyComicZoomToImages();
      stage.scrollTop = 0;
      stage.scrollLeft = Math.max(0, Math.floor((stage.scrollWidth - stage.clientWidth) / 2));
    }
  };

  for (const idx of indices) {
    const p = rstate.pages[idx];
    if (!p) {
      doneOne();
      continue;
    }
    if (p.is_video) {
      const vid = document.createElement("video");
      vid.src = p.url;
      vid.controls = true;
      vid.style.maxWidth = "100%";
      vid.style.maxHeight = "100%";
      stage.appendChild(vid);
      doneOne();
    } else {
      const img = document.createElement("img");
      img.className = "reader-page-img";
      img.alt = p.name || `Page ${idx + 1}`;
      img.draggable = false;
      img.onload = doneOne;
      img.onerror = doneOne;
      img.src = p.url;
      stage.appendChild(img);
    }
  }
  preloadComicNeighbors(indices[indices.length - 1]);
  updateComicHUD();
}

function goComicPage(newIdx) {
  const total = rstate.pages.length;
  if (!total || !Number.isFinite(newIdx)) return;
  const clamped = Math.max(0, Math.min(total - 1, Math.floor(newIdx)));
  rstate.pageIdx = clamped;
  if (rstate.prefs.comicMode === "webtoon") {
    const target = $("reader-comic-stage").querySelector(`[data-page-idx="${clamped}"]`);
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    updateComicHUD();
  } else {
    renderComicStage();
  }
}

function stepComic(delta) {
  if (rstate.prefs.comicMode === "double") {
    const spread = getSpreadIndices(rstate.pageIdx);
    const nextIdx = delta > 0 ? spread[spread.length - 1] + 1 : spread[0] - 1;
    goComicPage(nextIdx);
  } else {
    goComicPage(rstate.pageIdx + delta);
  }
}

// ------------------------------------------------------------------
// Reflowable EPUB Reader
// ------------------------------------------------------------------
function renderEpubToc() {
  const list = $("reader-toc-list");
  const entries = rstate.epubToc.length
    ? rstate.epubToc
    : rstate.epubSpine.map((s) => ({
        title: s.title,
        spine_index: s.index,
        fragment: "",
        depth: 0,
      }));

  list.innerHTML = "";
  entries.forEach((entry) => {
    const btn = document.createElement("button");
    btn.className = "toc-item";
    if (entry.spine_index === rstate.epubSpineIdx) btn.classList.add("active");
    btn.style.paddingLeft = `${9 + Math.min(4, entry.depth || 0) * 14}px`;
    btn.textContent = entry.title;
    btn.addEventListener("click", () => {
      $("reader-toc-drawer").classList.add("hidden");
      loadEpubChapter(entry.spine_index, 0, entry.fragment || "");
    });
    list.appendChild(btn);
  });
}

function applyEpubStylesToFrame() {
  const frame = $("reader-epub-frame");
  const doc = frame.contentDocument;
  if (!doc || !doc.head) return;

  const theme = EPUB_THEMES[rstate.prefs.epubTheme] || EPUB_THEMES.dark;
  const width = EPUB_WIDTHS[rstate.prefs.epubWidth] || EPUB_WIDTHS.medium;
  const font =
    rstate.prefs.epubFont === "sans"
      ? 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif'
      : 'Georgia, "Liberation Serif", "Times New Roman", serif';
  const size = `${rstate.prefs.epubFontSize}px`;

  frame.style.background = theme.bg;

  let styleEl = doc.getElementById("__ps_reader_style__");
  if (!styleEl) {
    styleEl = doc.createElement("style");
    styleEl.id = "__ps_reader_style__";
    doc.head.appendChild(styleEl);
  }
  styleEl.textContent = `
    html {
      background: ${theme.bg} !important;
      color: ${theme.fg} !important;
      min-height: 100% !important;
      overscroll-behavior: none !important;
      -webkit-text-size-adjust: 100%;
    }
    body {
      background: ${theme.bg} !important;
      color: ${theme.fg} !important;
      font-family: ${font} !important;
      font-size: ${size} !important;
      line-height: 1.65 !important;
      max-width: ${width} !important;
      margin: 0 auto !important;
      padding: 64px 18px 92px !important;
      box-sizing: border-box !important;
      word-wrap: break-word;
      overflow-wrap: break-word;
      overscroll-behavior: none !important;
    }
    p, div, span, li, blockquote, h1, h2, h3, h4, h5, h6 {
      color: inherit !important;
      background-color: transparent !important;
    }
    a {
      color: ${theme.link} !important;
    }
    img, svg {
      max-width: 100% !important;
      max-height: 90vh !important;
      height: auto !important;
      display: block;
      margin: 12px auto;
    }
  `;
}

function getEpubScrollRatio() {
  const doc = $("reader-epub-frame").contentDocument;
  if (!doc) return 0;
  const el = doc.scrollingElement || doc.documentElement || doc.body;
  if (!el) return 0;
  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
  if (maxScroll <= 4) return 1;
  return Math.max(0, Math.min(1, el.scrollTop / maxScroll));
}

function saveEpubProgress(saveImmediate = false, keepalive = false) {
  const total = rstate.epubSpine.length;
  const cur = rstate.epubSpineIdx;
  const ratio = getEpubScrollRatio();
  const pct =
    total > 0 ? Math.min(100, Math.round(((cur + ratio) / total) * 1000) / 10) : 0;
  const done = total > 0 && cur >= total - 1 && ratio >= 0.92;

  scheduleProgressSave(
    {
      page: cur + 1,
      total_pages: total,
      location: `ch:${cur}:${ratio.toFixed(3)}`,
      progress_pct: done ? 100 : pct,
      completed: done,
    },
    saveImmediate,
    keepalive,
  );
}

function updateEpubHUD(saveImmediate = false, keepalive = false) {
  const total = rstate.epubSpine.length;
  const cur = rstate.epubSpineIdx;
  const chTitle = rstate.epubSpine[cur]?.title || `Section ${cur + 1}`;
  const hudKey = `${cur}/${total}:${chTitle}`;

  if (rstate.epubHudKey !== hudKey) {
    rstate.epubHudKey = hudKey;
    const slider = $("reader-slider");
    slider.min = "0";
    slider.max = String(Math.max(0, total - 1));
    slider.value = String(cur);
    $("reader-subtitle").textContent = chTitle;
    $("reader-page-label").textContent = `Ch ${cur + 1} / ${total}`;
    $("reader-btn-prev").disabled = cur <= 0;
    $("reader-btn-next").disabled = cur >= total - 1;
  }

  saveEpubProgress(saveImmediate, keepalive);
}

function getComicTapDir() {
  const mode = rstate.prefs.comicTapNav || "ltr";
  if (mode === "off") return 0;
  if (mode === "rtl") return -1;
  if (mode === "auto") return rstate.rtl ? -1 : 1;
  return 1;
}

function getEpubTapDir() {
  const mode = rstate.prefs.epubTapNav || "ltr";
  if (mode === "off") return 0;
  if (mode === "rtl") return -1;
  return 1;
}

function stepEpubPage(delta) {
  const frame = $("reader-epub-frame");
  const doc = frame.contentDocument;
  if (!doc) return;
  const el = doc.scrollingElement || doc.documentElement || doc.body;
  if (!el) return;

  const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
  const chromeHidden = $("reader-overlay").classList.contains("chrome-hidden");
  const overlap = chromeHidden ? 56 : 132;
  const step = Math.max(100, el.clientHeight - overlap);

  if (delta > 0) {
    const atBottom = maxScroll <= 24 || el.scrollTop >= maxScroll - 8;
    if (atBottom) {
      if (rstate.epubSpineIdx + 1 < rstate.epubSpine.length) {
        loadEpubChapter(rstate.epubSpineIdx + 1, 0);
      }
      return;
    }
    el.scrollTop = Math.min(maxScroll, el.scrollTop + step);
    saveEpubProgress(false);
  } else if (delta < 0) {
    const atTop = maxScroll <= 24 || el.scrollTop <= 8;
    if (atTop) {
      if (rstate.epubSpineIdx > 0) {
        loadEpubChapter(rstate.epubSpineIdx - 1, 1);
      }
      return;
    }
    el.scrollTop = Math.max(0, el.scrollTop - step);
    saveEpubProgress(false);
  }
}

function wireEpubFrameInteractions() {
  const frame = $("reader-epub-frame");
  const win = frame.contentWindow;
  const doc = frame.contentDocument;
  if (!win || !doc) return;

  applyEpubStylesToFrame();

  const el = doc.scrollingElement || doc.documentElement || doc.body;
  if (rstate.epubPendingFragment) {
    const target = doc.getElementById(rstate.epubPendingFragment);
    if (target) target.scrollIntoView({ behavior: "instant", block: "start" });
  } else if (el && rstate.epubPendingScroll > 0) {
    const maxScroll = Math.max(0, el.scrollHeight - el.clientHeight);
    el.scrollTop = Math.round(maxScroll * rstate.epubPendingScroll);
  }
  rstate.epubPendingScroll = 0;
  rstate.epubPendingFragment = "";

  // Restore keyboard scroll focus to the chapter iframe when drawers are closed
  if (
    $("reader-settings-panel").classList.contains("hidden") &&
    $("reader-toc-drawer").classList.contains("hidden")
  ) {
    try {
      win.focus();
    } catch {
      // ignore focus restrictions
    }
  }

  let touchStartX = 0;
  let touchStartY = 0;
  let touchStartAt = 0;
  let touchMoved = false;
  let touchMulti = false;
  let mouseDownX = 0;
  let mouseDownY = 0;
  let mouseDragged = false;
  let lastScrollActivity = 0;
  let epubWheelAccum = 0;

  doc.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches.length !== 1) {
        touchMoved = true;
        touchMulti = true;
        return;
      }
      touchMulti = false;
      touchStartX = e.touches[0].clientX;
      touchStartY = e.touches[0].clientY;
      touchStartAt = performance.now();
      touchMoved = false;
    },
    { passive: true },
  );

  doc.addEventListener(
    "touchmove",
    (e) => {
      if (touchMoved || e.touches.length !== 1) return;
      if (
        Math.abs(e.touches[0].clientX - touchStartX) > 10 ||
        Math.abs(e.touches[0].clientY - touchStartY) > 10
      ) {
        touchMoved = true;
      }
    },
    { passive: true },
  );

  doc.addEventListener(
    "touchend",
    (e) => {
      if (touchMulti || !e.changedTouches.length) return;
      const dx = e.changedTouches[0].clientX - touchStartX;
      const dy = e.changedTouches[0].clientY - touchStartY;
      const dt = performance.now() - touchStartAt;
      if (dt < 500 && Math.abs(dx) >= 48 && Math.abs(dx) > Math.abs(dy) * 1.4) {
        rstate.suppressClickUntil = performance.now() + 350;
        const dir = getEpubTapDir() || 1;
        stepEpubPage(dx < 0 ? dir : -dir);
      }
    },
    { passive: true },
  );

  doc.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    mouseDownX = e.clientX;
    mouseDownY = e.clientY;
    mouseDragged = false;
  });

  doc.addEventListener("mouseup", (e) => {
    if (e.button !== 0) return;
    if (Math.abs(e.clientX - mouseDownX) > 6 || Math.abs(e.clientY - mouseDownY) > 6) {
      mouseDragged = true;
    }
  });

  doc.addEventListener("click", (e) => {
    const link = e.target.closest("a[href]");
    if (link) {
      const rawHref = link.getAttribute("href") || "";
      if (!rawHref) return;
      if (/^https?:\/\//i.test(rawHref) || /^mailto:/i.test(rawHref)) {
        e.preventDefault();
        window.open(rawHref, "_blank", "noopener,noreferrer");
        return;
      }
      if (rawHref.startsWith("#")) return;
      try {
        const resolved = new URL(rawHref, win.location.href);
        const baseMarker = `${rstate.epubFileBase}`;
        const pos = resolved.pathname.indexOf(baseMarker);
        if (pos !== -1) {
          const relMember = decodeURIComponent(resolved.pathname.slice(pos + baseMarker.length));
          const targetIdx = rstate.epubSpine.findIndex(
            (s) => s.href.toLowerCase() === relMember.toLowerCase(),
          );
          if (targetIdx !== -1) {
            e.preventDefault();
            loadEpubChapter(targetIdx, 0, resolved.hash.replace(/^#/, ""));
          }
        }
      } catch {
        // ignore malformed href
      }
      return;
    }

    if (performance.now() < rstate.suppressClickUntil) return;
    if (touchMoved) {
      touchMoved = false;
      return;
    }
    if (mouseDragged) {
      mouseDragged = false;
      return;
    }
    if (e.target.closest("button, input, select, textarea, summary, details")) return;
    const sel = win.getSelection?.();
    if (sel && String(sel).trim().length > 0) return;

    if (!$("reader-settings-panel").classList.contains("hidden")) {
      $("reader-settings-panel").classList.add("hidden");
      return;
    }
    if (!$("reader-toc-drawer").classList.contains("hidden")) {
      $("reader-toc-drawer").classList.add("hidden");
      return;
    }

    const dir = getEpubTapDir();
    if (dir !== 0) {
      const xRatio = e.clientX / Math.max(1, win.innerWidth);
      if (xRatio < 0.3) {
        stepEpubPage(-dir);
        return;
      }
      if (xRatio > 0.7) {
        stepEpubPage(dir);
        return;
      }
    }
    $("reader-overlay").classList.toggle("chrome-hidden");
  });

  // Forward keyboard shortcuts, Ctrl+Wheel font zoom & edge-turn chapter scrolling
  doc.addEventListener("keydown", (e) => handleReaderKeydown(e));
  doc.addEventListener(
    "wheel",
    (e) => {
      if (e.deltaY === 0) return;
      if (e.ctrlKey) {
        e.preventDefault();
        adjustZoom(e.deltaY < 0 ? 1.15 : 1 / 1.15);
        return;
      }

      const scroller = doc.scrollingElement || doc.documentElement || doc.body;
      if (!scroller) return;
      const dy =
        e.deltaMode === 1
          ? e.deltaY * 32
          : e.deltaMode === 2
            ? e.deltaY * scroller.clientHeight
            : e.deltaY;
      const maxScroll = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
      const now = performance.now();

      if (maxScroll <= 24) {
        e.preventDefault();
        if (now - rstate.lastEdgeTurn < 350) return;
        if (Math.abs(dy) >= 40) {
          epubWheelAccum = 0;
          rstate.lastEdgeTurn = now;
          stepEpubPage(dy > 0 ? 1 : -1);
        } else {
          epubWheelAccum += dy;
          if (Math.abs(epubWheelAccum) >= 50) {
            const turn = epubWheelAccum > 0 ? 1 : -1;
            epubWheelAccum = 0;
            rstate.lastEdgeTurn = now;
            stepEpubPage(turn);
          }
        }
        return;
      }

      const atBottom = scroller.scrollTop >= maxScroll - 4;
      const atTop = scroller.scrollTop <= 4;
      if (dy > 0 && atBottom) {
        if (
          now - lastScrollActivity > 350 &&
          now - rstate.lastEdgeTurn > 450 &&
          rstate.epubSpineIdx + 1 < rstate.epubSpine.length
        ) {
          e.preventDefault();
          rstate.lastEdgeTurn = now;
          loadEpubChapter(rstate.epubSpineIdx + 1, 0);
        }
      } else if (dy < 0 && atTop) {
        if (
          now - lastScrollActivity > 350 &&
          now - rstate.lastEdgeTurn > 450 &&
          rstate.epubSpineIdx > 0
        ) {
          e.preventDefault();
          rstate.lastEdgeTurn = now;
          loadEpubChapter(rstate.epubSpineIdx - 1, 1);
        }
      }
    },
    { passive: false },
  );

  let scrollTick = null;
  win.addEventListener(
    "scroll",
    () => {
      lastScrollActivity = performance.now();
      if (scrollTick) return;
      scrollTick = setTimeout(() => {
        scrollTick = null;
        if (rstate.open && rstate.mediaType === "epub") saveEpubProgress(false);
      }, 800);
    },
    { passive: true },
  );

  updateEpubHUD(false);
}

function loadEpubChapter(spineIdx, scrollRatio = 0, fragment = "") {
  const total = rstate.epubSpine.length;
  if (!total || !Number.isFinite(spineIdx)) return;
  const clamped = Math.max(0, Math.min(total - 1, Math.floor(spineIdx)));
  rstate.epubSpineIdx = clamped;
  rstate.epubPendingScroll = Number.isFinite(scrollRatio) ? scrollRatio : 0;
  rstate.epubPendingFragment = fragment;

  const entry = rstate.epubSpine[clamped];
  setLoading(true);
  $("reader-epub-frame").src = `${rstate.epubFileBase}${encodePathSegments(entry.href)}`;
  renderEpubToc();
}

// ------------------------------------------------------------------
// Open / Close & Shared Navigation
// ------------------------------------------------------------------
async function resolveSeriesSiblings(item, openSeq) {
  rstate.prevItemId = null;
  rstate.nextItemId = null;
  $("reader-btn-prev-vol").classList.add("hidden");
  $("reader-btn-next-vol").classList.add("hidden");

  if (!item.series_id) return;
  try {
    const ser = await apiJson(`/api/series/${item.series_id}`);
    if (openSeq !== rstate.openSeq || !rstate.open) return;
    const list = ser.items || [];
    const idx = list.findIndex((x) => x.id === item.id);
    if (idx > 0) {
      rstate.prevItemId = list[idx - 1].id;
      $("reader-btn-prev-vol").classList.remove("hidden");
    }
    if (idx !== -1 && idx + 1 < list.length) {
      rstate.nextItemId = list[idx + 1].id;
      $("reader-btn-next-vol").classList.remove("hidden");
    }
  } catch {
    // ignore sibling lookup errors
  }
}

export async function openReader(itemId) {
  initReaderEvents();
  const openSeq = ++rstate.openSeq;
  rstate.renderSeq += 1;
  await flushProgressSave();
  if (openSeq !== rstate.openSeq) return;

  rstate.open = true;
  rstate.preloadCache.clear();
  rstate.zoomFactor = 1.0;
  rstate.effectiveScale = 1.0;
  rstate.wheelAccum = 0;
  rstate.epubHudKey = "";
  rstate.dragging = false;
  rstate.didDrag = false;
  document.body.classList.add("reader-open");
  $("reader-overlay").classList.remove("hidden", "chrome-hidden", "is-epub");
  $("reader-toc-drawer").classList.add("hidden");
  $("reader-settings-panel").classList.add("hidden");
  $("reader-comic-stage").classList.add("hidden");
  $("reader-epub-stage").classList.add("hidden");
  $("reader-btn-toc").classList.add("hidden");
  $("reader-title").textContent = "Loading...";
  $("reader-subtitle").textContent = "";
  setLoading(true);

  try {
    const item = await apiJson(`/api/items/${itemId}`);
    if (openSeq !== rstate.openSeq || !rstate.open) return;

    rstate.item = item;
    rstate.mediaType = item.media_type || "comic";
    rstate.rtl = Boolean(item.rtl);

    $("reader-title").textContent = item.title || item.name;
    $("reader-subtitle").textContent = [item.series, item.volume ? `Vol. ${item.volume}` : ""]
      .filter(Boolean)
      .join(" • ");

    resolveSeriesSiblings(item, openSeq);
    syncSettingsUI();
    syncKeybindTooltips();

    $("reader-overlay").classList.toggle("is-epub", rstate.mediaType === "epub");
    if (rstate.mediaType === "epub") {
      const manifest = await apiJson(`/api/items/${itemId}/epub/manifest`);
      if (openSeq !== rstate.openSeq || !rstate.open) return;

      rstate.epubFileBase = withBase(manifest.file_base);
      rstate.epubSpine = manifest.spine || [];
      rstate.epubToc = manifest.toc || [];

      $("reader-epub-stage").classList.remove("hidden");
      $("reader-btn-toc").classList.remove("hidden");

      let startCh = 0;
      let startScroll = 0;
      const loc = String(item.progress_location || "");
      const m = /^ch:(\d+):([\d.]+)$/.exec(loc);
      if (m) {
        startCh = Number(m[1]);
        startScroll = Number(m[2]);
        if (!Number.isFinite(startScroll)) startScroll = 0;
      } else if (item.progress_page > 0) {
        startCh = Math.max(0, item.progress_page - 1);
      }
      loadEpubChapter(startCh, startScroll);
    } else {
      const data = await apiJson(`/api/items/${itemId}/pages`);
      if (openSeq !== rstate.openSeq || !rstate.open) return;

      rstate.pages = (data.pages || []).map((p) => ({ ...p, url: withBase(p.url) }));
      rstate.pageIdx = Math.max(
        0,
        Math.min(Math.max(0, rstate.pages.length - 1), (item.progress_page || 1) - 1),
      );
      $("reader-comic-stage").classList.remove("hidden");
      renderComicStage();
    }
  } catch (err) {
    if (openSeq !== rstate.openSeq || !rstate.open) return;
    setLoading(false);
    const stage = $("reader-comic-stage");
    stage.classList.remove("hidden");
    stage.replaceChildren();
    const errDiv = document.createElement("div");
    errDiv.className = "error-msg";
    errDiv.textContent = err?.message || "Failed to open reader";
    stage.appendChild(errDiv);
  }
}

export async function closeReader() {
  if (!rstate.open) return;
  const closedItemId = rstate.item?.id ?? null;
  if (rstate.mediaType === "epub") {
    updateEpubHUD(true);
  }
  rstate.openSeq += 1;
  rstate.renderSeq += 1;
  rstate.open = false;
  rstate.dragging = false;
  rstate.didDrag = false;
  $("reader-comic-stage")?.classList.remove("dragging");

  await flushProgressSave();
  destroyWebtoonObserver();

  rstate.item = null;
  rstate.pages = [];
  rstate.epubSpine = [];
  rstate.preloadCache.clear();
  $("reader-epub-frame").src = "about:blank";
  $("reader-overlay").classList.add("hidden");
  $("reader-overlay").classList.remove("is-epub");
  document.body.classList.remove("reader-open");

  if (document.fullscreenElement) {
    document.exitFullscreen().catch(() => {});
  }
  window.dispatchEvent(
    new CustomEvent("pandashelf:reader-closed", { detail: { itemId: closedItemId } }),
  );
}

function handleReaderKeydown(e) {
  if (!rstate.open) return;
  const tag = e.target?.tagName?.toLowerCase();
  if (tag === "input" || tag === "select" || tag === "textarea") return;

  if (e.key === "Escape") {
    e.preventDefault();
    if (!$("reader-settings-panel").classList.contains("hidden")) {
      $("reader-settings-panel").classList.add("hidden");
    } else if (!$("reader-toc-drawer").classList.contains("hidden")) {
      $("reader-toc-drawer").classList.add("hidden");
    } else if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    } else {
      closeReader();
    }
    return;
  }

  if (matchesKeySequence(e, activeKeys.close_viewer)) {
    e.preventDefault();
    closeReader();
    return;
  }

  if (matchesKeySequence(e, activeKeys.fullscreen)) {
    e.preventDefault();
    toggleFullscreen();
    return;
  }

  if (matchesKeySequence(e, activeKeys.zoom_in)) {
    e.preventDefault();
    adjustZoom(1.15);
    return;
  }

  if (matchesKeySequence(e, activeKeys.zoom_out)) {
    e.preventDefault();
    adjustZoom(1 / 1.15);
    return;
  }

  if (matchesKeySequence(e, activeKeys.zoom_reset)) {
    e.preventDefault();
    resetZoom();
    return;
  }

  if (matchesKeySequence(e, activeKeys.toggle_fav)) {
    e.preventDefault();
    toggleReaderFlag("favorite");
    return;
  }

  if (canEditFlags && matchesKeySequence(e, activeKeys.toggle_hide)) {
    e.preventDefault();
    toggleReaderFlag("hidden");
    return;
  }

  if (rstate.mediaType === "epub") {
    // Only bind horizontal/non-vertical chapter keys so Up/Down keep scrolling chapter prose
    if (matchesKeySequence(e, activeKeys.next_page)) {
      e.preventDefault();
      if (rstate.epubSpineIdx + 1 < rstate.epubSpine.length) {
        loadEpubChapter(rstate.epubSpineIdx + 1, 0);
      }
    } else if (matchesKeySequence(e, activeKeys.prev_page)) {
      e.preventDefault();
      if (rstate.epubSpineIdx > 0) {
        loadEpubChapter(rstate.epubSpineIdx - 1, 0);
      }
    } else if (e.key === "Home") {
      e.preventDefault();
      loadEpubChapter(0, 0);
    } else if (e.key === "End") {
      e.preventDefault();
      loadEpubChapter(rstate.epubSpine.length - 1, 0);
    }
    return;
  }

  if (e.key === "Home") {
    e.preventDefault();
    goComicPage(0);
    return;
  }
  if (e.key === "End") {
    e.preventDefault();
    goComicPage(rstate.pages.length - 1);
    return;
  }

  // In webtoon mode, keep Up/Down/Space for natural vertical scrolling
  const isWebtoon = rstate.prefs.comicMode === "webtoon";
  const isVerticalArrow = e.key === "ArrowUp" || e.key === "ArrowDown";

  const hitPrev =
    matchesKeySequence(e, activeKeys.prev_page) ||
    (!isWebtoon && matchesKeySequence(e, activeKeys.prev_page_alt)) ||
    (!isWebtoon && (e.key === "PageUp" || (e.key === " " && e.shiftKey)));
  const hitNext =
    matchesKeySequence(e, activeKeys.next_page) ||
    (!isWebtoon && matchesKeySequence(e, activeKeys.next_page_alt)) ||
    (!isWebtoon && (e.key === "PageDown" || (e.key === " " && !e.shiftKey)));

  if (hitPrev && !(isWebtoon && isVerticalArrow)) {
    e.preventDefault();
    stepComic(-1);
  } else if (hitNext && !(isWebtoon && isVerticalArrow)) {
    e.preventDefault();
    stepComic(1);
  }
}

function toggleFullscreen() {
  const el = $("reader-overlay");
  if (!document.fullscreenElement) {
    el.requestFullscreen?.().catch(() => {});
  } else {
    document.exitFullscreen?.().catch(() => {});
  }
}

function handleComicWheel(e) {
  if (!rstate.open || rstate.mediaType === "epub") return;
  if (e.deltaY === 0) return;

  if (e.ctrlKey) {
    e.preventDefault();
    adjustZoom(e.deltaY < 0 ? 1.15 : 1 / 1.15);
    return;
  }

  if (rstate.prefs.comicMode === "webtoon") return;

  e.preventDefault();
  const stage = $("reader-comic-stage");
  const dy = e.deltaMode === 1 ? e.deltaY * 32 : e.deltaMode === 2 ? e.deltaY * stage.clientHeight : e.deltaY;
  const canScrollY = stage.scrollHeight > stage.clientHeight + 2;

  if (canScrollY) {
    const atBottom = stage.scrollTop + stage.clientHeight >= stage.scrollHeight - 2;
    const atTop = stage.scrollTop <= 2;
    if (dy > 0) {
      if (!atBottom) {
        stage.scrollTop = Math.min(stage.scrollHeight, stage.scrollTop + Math.max(60, Math.abs(dy)));
        return;
      }
      const now = performance.now();
      if (now - rstate.lastEdgeTurn > 220) {
        rstate.lastEdgeTurn = now;
        stepComic(1);
      }
      return;
    }
    if (!atTop) {
      stage.scrollTop = Math.max(0, stage.scrollTop - Math.max(60, Math.abs(dy)));
      return;
    }
    const now = performance.now();
    if (now - rstate.lastEdgeTurn > 220) {
      rstate.lastEdgeTurn = now;
      stepComic(-1);
    }
    return;
  }

  // Fits vertically: turn immediately on mouse wheel notches, accumulate small trackpad deltas
  if (Math.abs(dy) >= 40) {
    rstate.wheelAccum = 0;
    stepComic(dy > 0 ? 1 : -1);
  } else {
    rstate.wheelAccum += dy;
    if (Math.abs(rstate.wheelAccum) >= 50) {
      const dir = rstate.wheelAccum > 0 ? 1 : -1;
      rstate.wheelAccum = 0;
      stepComic(dir);
    }
  }
}

function initReaderEvents() {
  if (_initialized) return;
  _initialized = true;

  $("reader-btn-close").addEventListener("click", closeReader);
  $("reader-btn-fullscreen").addEventListener("click", toggleFullscreen);
  $("reader-btn-zout").addEventListener("click", () => adjustZoom(1 / 1.15));
  $("reader-btn-zin").addEventListener("click", () => adjustZoom(1.15));
  $("reader-btn-zreset").addEventListener("click", resetZoom);
  $("reader-btn-fav").addEventListener("click", () => toggleReaderFlag("favorite"));
  $("reader-btn-fav").addEventListener("contextmenu", (e) => {
    if (!rstate.item) return;
    e.preventDefault();
    window.dispatchEvent(
      new CustomEvent("pandashelf:open-fav-menu", {
        detail: {
          itemId: rstate.item.id,
          favorite: Boolean(rstate.item.favorite),
          favoriteFolderId: rstate.item.favorite_folder_id ?? null,
          anchorEl: $("reader-btn-fav"),
          onUpdated: (res) => {
            if (!rstate.item || rstate.item.id !== res.item_id) return;
            rstate.item.favorite = Boolean(res.favorite);
            rstate.item.favorite_folder_id = res.favorite_folder_id ?? null;
            rstate.item.favorite_folder_name = res.favorite_folder_name || "";
            syncFlagButtons();
          },
        },
      }),
    );
  });
  $("reader-btn-fav-folder")?.addEventListener("click", (e) => {
    e.stopPropagation();
    if (!rstate.item) return;
    window.dispatchEvent(
      new CustomEvent("pandashelf:open-fav-menu", {
        detail: {
          itemId: rstate.item.id,
          favorite: Boolean(rstate.item.favorite),
          favoriteFolderId: rstate.item.favorite_folder_id ?? null,
          anchorEl: $("reader-btn-fav-folder"),
          toggle: true,
          onUpdated: (res) => {
            if (!rstate.item || rstate.item.id !== res.item_id) return;
            rstate.item.favorite = Boolean(res.favorite);
            rstate.item.favorite_folder_id = res.favorite_folder_id ?? null;
            rstate.item.favorite_folder_name = res.favorite_folder_name || "";
            syncFlagButtons();
          },
        },
      }),
    );
  });
  $("reader-btn-hide").addEventListener("click", () => toggleReaderFlag("hidden"));

  $("reader-btn-toc").addEventListener("click", () => {
    $("reader-settings-panel").classList.add("hidden");
    $("reader-toc-drawer").classList.toggle("hidden");
  });
  $("reader-toc-close").addEventListener("click", () => {
    $("reader-toc-drawer").classList.add("hidden");
  });

  $("reader-btn-settings").addEventListener("click", () => {
    $("reader-toc-drawer").classList.add("hidden");
    $("reader-settings-panel").classList.toggle("hidden");
  });

  $("reader-btn-prev").addEventListener("click", () => {
    if (rstate.mediaType === "epub") {
      if (rstate.epubSpineIdx > 0) loadEpubChapter(rstate.epubSpineIdx - 1, 0);
    } else {
      stepComic(-1);
    }
  });

  $("reader-btn-next").addEventListener("click", () => {
    if (rstate.mediaType === "epub") {
      if (rstate.epubSpineIdx + 1 < rstate.epubSpine.length) {
        loadEpubChapter(rstate.epubSpineIdx + 1, 0);
      }
    } else {
      stepComic(1);
    }
  });

  $("reader-btn-prev-vol").addEventListener("click", () => {
    if (rstate.prevItemId) openReader(rstate.prevItemId);
  });
  $("reader-btn-next-vol").addEventListener("click", () => {
    if (rstate.nextItemId) openReader(rstate.nextItemId);
  });

  $("reader-slider").addEventListener("input", (e) => {
    const val = Number(e.target.value);
    if (!Number.isFinite(val)) return;
    if (rstate.mediaType === "epub") {
      const total = rstate.epubSpine.length;
      if (total > 0) {
        const clamped = Math.max(0, Math.min(total - 1, Math.floor(val)));
        $("reader-page-label").textContent = `Ch ${clamped + 1} / ${total}`;
        $("reader-subtitle").textContent =
          rstate.epubSpine[clamped]?.title || `Section ${clamped + 1}`;
      }
    } else {
      $("reader-page-label").textContent = formatComicPageLabel(val);
    }
  });

  $("reader-slider").addEventListener("change", (e) => {
    const val = Number(e.target.value);
    if (!Number.isFinite(val)) return;
    if (rstate.mediaType === "epub") {
      loadEpubChapter(val, 0);
    } else {
      goComicPage(val);
    }
  });

  const stage = $("reader-comic-stage");
  stage.addEventListener("wheel", handleComicWheel, { passive: false });

  // Drag-to-pan when zoomed or overflowing
  stage.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || e.target.tagName.toLowerCase() === "video") return;
    if (stage.scrollWidth <= stage.clientWidth + 2 && stage.scrollHeight <= stage.clientHeight + 2) {
      return;
    }
    rstate.dragging = true;
    rstate.didDrag = false;
    rstate.dragStartX = e.clientX;
    rstate.dragStartY = e.clientY;
    rstate.dragScrollLeft = stage.scrollLeft;
    rstate.dragScrollTop = stage.scrollTop;
    stage.classList.add("dragging");
  });

  window.addEventListener("mousemove", (e) => {
    if (!rstate.dragging) return;
    const dx = e.clientX - rstate.dragStartX;
    const dy = e.clientY - rstate.dragStartY;
    if (Math.abs(dx) > 4 || Math.abs(dy) > 4) rstate.didDrag = true;
    stage.scrollLeft = rstate.dragScrollLeft - dx;
    stage.scrollTop = rstate.dragScrollTop - dy;
  });

  window.addEventListener("mouseup", () => {
    if (!rstate.dragging) return;
    rstate.dragging = false;
    stage.classList.remove("dragging");
  });

  // Touch swipe-to-turn pages in single/double comic mode (when not zoomed horizontally)
  let comicTouchX = 0;
  let comicTouchY = 0;
  let comicTouchAt = 0;
  let comicTouchMulti = false;

  stage.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches.length !== 1) {
        comicTouchMulti = true;
        return;
      }
      comicTouchMulti = false;
      comicTouchX = e.touches[0].clientX;
      comicTouchY = e.touches[0].clientY;
      comicTouchAt = performance.now();
    },
    { passive: true },
  );

  stage.addEventListener(
    "touchend",
    (e) => {
      if (comicTouchMulti || rstate.prefs.comicMode === "webtoon" || !e.changedTouches.length) {
        return;
      }
      if (stage.scrollWidth > stage.clientWidth + 6) return;
      const dx = e.changedTouches[0].clientX - comicTouchX;
      const dy = e.changedTouches[0].clientY - comicTouchY;
      const dt = performance.now() - comicTouchAt;
      if (dt < 500 && Math.abs(dx) >= 48 && Math.abs(dx) > Math.abs(dy) * 1.4) {
        rstate.suppressClickUntil = performance.now() + 350;
        const dir = getComicTapDir() || (rstate.rtl ? -1 : 1);
        stepComic(dx < 0 ? dir : -dir);
      }
    },
    { passive: true },
  );

  // Double-click toggles fullscreen on desktop pointers (avoid fighting rapid mobile taps)
  stage.addEventListener("dblclick", (e) => {
    if (window.matchMedia?.("(pointer: coarse)")?.matches) return;
    if (e.target.tagName.toLowerCase() === "video") return;
    toggleFullscreen();
  });

  // Click zones for comic paging (left 30%, right 30%, center toggles HUD chrome)
  stage.addEventListener("click", (e) => {
    if (performance.now() < rstate.suppressClickUntil) return;
    if (rstate.didDrag) {
      rstate.didDrag = false;
      return;
    }
    if (e.target.tagName.toLowerCase() === "video") return;
    if (!$("reader-settings-panel").classList.contains("hidden")) {
      $("reader-settings-panel").classList.add("hidden");
      return;
    }
    const rect = stage.getBoundingClientRect();
    const xRatio = (e.clientX - rect.left) / Math.max(1, rect.width);

    if (rstate.prefs.comicMode === "webtoon") {
      $("reader-overlay").classList.toggle("chrome-hidden");
      return;
    }
    const dir = getComicTapDir();
    if (dir !== 0) {
      if (xRatio < 0.3) {
        stepComic(-dir);
        return;
      }
      if (xRatio > 0.7) {
        stepComic(dir);
        return;
      }
    }
    $("reader-overlay").classList.toggle("chrome-hidden");
  });

  // EPUB iframe load hook
  $("reader-epub-frame").addEventListener("load", () => {
    if (!rstate.open || rstate.mediaType !== "epub") return;
    setLoading(false);
    wireEpubFrameInteractions();
  });

  // Comic settings bindings
  $("reader-comic-mode").addEventListener("change", (e) => {
    rstate.prefs.comicMode = e.target.value;
    savePrefs(rstate.prefs);
    renderComicStage();
  });
  $("reader-comic-fit").addEventListener("change", (e) => {
    const val = e.target.value;
    rstate.prefs.comicFit = val;
    if (val !== "custom") {
      rstate.baseComicFit = val;
    } else {
      rstate.zoomFactor = rstate.effectiveScale || 1.0;
    }
    savePrefs(rstate.prefs);
    renderComicStage();
  });
  $("reader-comic-rtl").addEventListener("change", (e) => {
    rstate.rtl = e.target.checked;
    renderComicStage();
  });
  $("reader-comic-cover-solo").addEventListener("change", (e) => {
    rstate.prefs.comicCoverSolo = e.target.checked;
    savePrefs(rstate.prefs);
    renderComicStage();
  });
  $("reader-comic-tap").addEventListener("change", (e) => {
    rstate.prefs.comicTapNav = e.target.value;
    savePrefs(rstate.prefs);
  });

  // EPUB settings bindings
  $("reader-epub-theme").addEventListener("change", (e) => {
    rstate.prefs.epubTheme = e.target.value;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
  });
  $("reader-epub-fontsize").addEventListener("input", (e) => {
    rstate.prefs.epubFontSize = Number(e.target.value);
    $("reader-epub-fontsize-val").textContent = `${rstate.prefs.epubFontSize}px`;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
    updateZoomLabel();
  });
  $("reader-epub-font").addEventListener("change", (e) => {
    rstate.prefs.epubFont = e.target.value;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
  });
  $("reader-epub-width").addEventListener("change", (e) => {
    rstate.prefs.epubWidth = e.target.value;
    savePrefs(rstate.prefs);
    applyEpubStylesToFrame();
  });
  $("reader-epub-tap").addEventListener("change", (e) => {
    rstate.prefs.epubTapNav = e.target.value;
    savePrefs(rstate.prefs);
  });

  window.addEventListener("resize", () => {
    if (rstate.open && rstate.mediaType !== "epub") {
      applyComicZoomToImages();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      flushOnPageLeave();
    }
  });

  window.addEventListener("pagehide", flushOnPageLeave);
  document.addEventListener("keydown", handleReaderKeydown);
}

window.openPandaReader = openReader;
