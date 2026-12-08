"use strict";

/*
 * Storage Lens frontend (TOS 7 WebUI, read-only).
 *
 * Talks to the app backend through the TOS proxy on the same origin.
 * All server-provided strings are rendered with textContent only, so
 * folder and file names can never inject markup.
 */

const API_BASE = "/v2/proxy/storage-lens-fe2131art";
const POLL_INTERVAL_MS = 2000;
const TREEMAP_MAX_ITEMS = 60;
const FOLDER_TABLE_MAX = 50;
const LARGEST_TABLE_MAX = 50;
const EXTENSIONS_MAX = 15;
const GROWTH_MAX = 20;
const HISTORY_CHART_MAX = 30;
const ACTIVE_STATUSES = new Set(["running", "queued", "pending", "in_progress", "started"]);

/* Okabe-Ito palette: distinguishable under common forms of color blindness. */
const PALETTE = [
  "#0072b2", // blue
  "#e69f00", // orange
  "#009e73", // bluish green
  "#cc79a7", // reddish purple
  "#56b4e9", // sky blue
  "#d55e00", // vermilion
  "#b8a600", // darkened yellow (readable on light backgrounds)
  "#7f7f7f", // grey
];

const state = {
  roots: [],
  rootByKey: new Map(),
  selectedRootKeys: new Set(),
  rootsLoadedOnce: false,
  activeScan: null,
  latestScanId: null,
  viewingScanId: "latest",
  summary: null,
  treemapRects: [],
  treemapItems: [],
  selectedFolderPath: null,
  pollTimer: null,
  elapsedTimer: null,
  authBlocked: false,
  refreshing: false,
};

/* ------------------------------------------------------------------ */
/* Small DOM helpers (textContent only — no innerHTML anywhere).       */
/* ------------------------------------------------------------------ */

function $(id) {
  return document.getElementById(id);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clearChildren(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function announce(message) {
  const region = $("live-region");
  region.textContent = "";
  window.setTimeout(() => {
    region.textContent = message;
  }, 30);
}

function showBanner(message) {
  $("banner-text").textContent = message;
  $("banner").hidden = false;
  announce(message);
}

function hideBanner() {
  $("banner").hidden = true;
  $("banner-text").textContent = "";
}

/* ------------------------------------------------------------------ */
/* Formatting                                                          */
/* ------------------------------------------------------------------ */

function toNumber(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

function formatBytes(value) {
  const bytes = toNumber(value);
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB", "TB", "PB"];
  let size = bytes;
  let unit = "B";
  for (const next of units) {
    if (size < 1024) break;
    size /= 1024;
    unit = next;
  }
  const digits = size >= 100 ? 0 : size >= 10 ? 1 : 2;
  return `${size.toFixed(digits)} ${unit}`;
}

function formatCount(value) {
  return new Intl.NumberFormat("en-US").format(toNumber(value));
}

function formatPercent(part, total) {
  if (!total) return "—";
  const pct = (toNumber(part) / toNumber(total)) * 100;
  if (pct > 0 && pct < 0.1) return "<0.1%";
  return `${pct.toFixed(pct >= 10 ? 0 : 1)}%`;
}

function formatDelta(value) {
  const delta = toNumber(value);
  if (delta === 0) return "No change";
  const sign = delta > 0 ? "+" : "−";
  return `${sign}${formatBytes(Math.abs(delta))}`;
}

function parseDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatDateTime(value) {
  const date = parseDate(value);
  if (!date) return value ? String(value) : "—";
  return new Intl.DateTimeFormat("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatShortDate(value) {
  const date = parseDate(value);
  if (!date) return "—";
  return new Intl.DateTimeFormat("en-US", { month: "numeric", day: "numeric" }).format(date);
}

function formatElapsed(startedAt, finishedAt) {
  const start = parseDate(startedAt);
  if (!start) return "";
  const end = parseDate(finishedAt) || new Date();
  const seconds = Math.max(0, Math.floor((end.getTime() - start.getTime()) / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

function splitPath(path) {
  const raw = String(path || "");
  const trimmed = raw.replace(/[\\/]+$/, "");
  const idx = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  if (idx < 0) return { name: trimmed || raw, parent: "" };
  return {
    name: trimmed.slice(idx + 1) || trimmed,
    parent: trimmed.slice(0, idx + 1),
  };
}

function rootLabel(rootId) {
  const root = state.rootByKey.get(String(rootId));
  if (root) return root.label || root.path || String(rootId);
  if (state.summary && Array.isArray(state.summary.roots)) {
    const found = state.summary.roots.find((r) => String(r.id) === String(rootId));
    if (found) return found.label || found.path || String(rootId);
  }
  return rootId === undefined || rootId === null ? "" : String(rootId);
}

/* ------------------------------------------------------------------ */
/* API client                                                          */
/* ------------------------------------------------------------------ */

class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data || null;
  }
}

function readCookie(name) {
  const prefix = `${name}=`;
  for (const part of String(document.cookie || "").split(";")) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      const raw = trimmed.slice(prefix.length);
      try {
        return decodeURIComponent(raw);
      } catch (err) {
        return raw;
      }
    }
  }
  return "";
}

async function apiFetch(path, options) {
  const opts = options || {};
  const session = readCookie("TMSESSNAME");
  const csrf = readCookie("X-Csrf-Token");
  const headers = {
    Accept: "application/json",
    "X-Csrf-Token": csrf,
    Cookie: `TMSESSNAME=${session}; X-Csrf-Token=${csrf};`,
  };
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: opts.method || "GET",
      credentials: "include",
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
  } catch (err) {
    throw new ApiError("Could not reach Storage Lens. Check your connection and try again.", 0, null);
  }

  let data = null;
  const text = await response.text().catch(() => "");
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (err) {
      data = null;
    }
  }

  if (!response.ok) {
    const message =
      data && typeof data.error === "string" && data.error
        ? data.error
        : `Request failed (${response.status}).`;
    throw new ApiError(message, response.status, data);
  }
  return data || {};
}

function isAuthError(err) {
  return err instanceof ApiError && (err.status === 401 || err.status === 403);
}

function showAuthPanel(err) {
  state.authBlocked = true;
  stopPolling();
  stopElapsedTimer();
  $("main").hidden = true;
  $("auth-panel").hidden = false;
  if (err && err.status === 403) {
    $("auth-title").textContent = "No permission to view storage usage";
    $("auth-message").textContent =
      "Your TOS account does not have permission to use Storage Lens, or it cannot " +
      "access any shared folders. Ask your NAS administrator for access, then reload this page.";
  } else {
    $("auth-title").textContent = "Sign in to TOS to continue";
    $("auth-message").textContent =
      "Storage Lens could not verify your TOS session. Sign in to TOS with an account " +
      "that can access the shared folders, then reload this page.";
  }
  announce($("auth-title").textContent);
}

/* Returns true when the error was an auth error (already handled). */
function handleError(err, fallbackMessage) {
  if (isAuthError(err)) {
    showAuthPanel(err);
    return true;
  }
  showBanner(err && err.message ? err.message : fallbackMessage);
  return false;
}

/* ------------------------------------------------------------------ */
/* Roots picker                                                        */
/* ------------------------------------------------------------------ */

async function loadRoots() {
  const data = await apiFetch("/roots");
  const roots = Array.isArray(data.roots) ? data.roots : [];
  state.roots = roots;
  state.rootByKey = new Map(roots.map((root) => [String(root.id), root]));

  const hint = $("permission-hint");
  if (typeof data.permission_hint === "string" && data.permission_hint.trim()) {
    hint.textContent = data.permission_hint;
    hint.hidden = false;
  } else {
    hint.hidden = true;
    hint.textContent = "";
  }

  /* First load: preselect every accessible root. Later loads keep the
     user's choices, dropping roots that vanished or became inaccessible. */
  if (!state.rootsLoadedOnce) {
    state.selectedRootKeys = new Set(
      roots.filter((root) => root.accessible).map((root) => String(root.id))
    );
    state.rootsLoadedOnce = true;
  } else {
    for (const key of Array.from(state.selectedRootKeys)) {
      const root = state.rootByKey.get(key);
      if (!root || !root.accessible) state.selectedRootKeys.delete(key);
    }
  }

  renderRoots();
}

function renderRoots() {
  const list = $("roots-list");
  clearChildren(list);

  if (state.roots.length === 0) {
    list.appendChild(
      el("p", "empty-note", "No shared folders are available to your account.")
    );
    updateScanButton();
    return;
  }

  const fragment = document.createDocumentFragment();
  for (const root of state.roots) {
    const key = String(root.id);
    const accessible = Boolean(root.accessible);
    const checked = accessible && state.selectedRootKeys.has(key);

    const label = el("label", "root-option");
    if (checked) label.classList.add("is-checked");
    if (!accessible) label.classList.add("is-inaccessible");

    const checkbox = el("input");
    checkbox.type = "checkbox";
    checkbox.value = key;
    checkbox.checked = checked;
    checkbox.disabled = !accessible || Boolean(state.activeScan);
    checkbox.setAttribute(
      "aria-label",
      `Scan ${root.label || root.path || key}${accessible ? "" : " (not accessible)"}`
    );
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.selectedRootKeys.add(key);
      else state.selectedRootKeys.delete(key);
      label.classList.toggle("is-checked", checkbox.checked);
      updateScanButton();
    });

    const text = el("span", "root-text");
    text.appendChild(el("span", "root-label", root.label || root.path || key));
    if (root.path && root.path !== root.label) {
      text.appendChild(el("span", "root-path", root.path));
    }
    if (!accessible) {
      text.appendChild(
        el("span", "root-error", root.error ? String(root.error) : "Not accessible")
      );
    }

    label.appendChild(checkbox);
    label.appendChild(text);
    fragment.appendChild(label);
  }
  list.appendChild(fragment);
  updateScanButton();
}

function updateScanButton() {
  const btn = $("scan-btn");
  const note = $("scan-selection-note");
  const accessibleCount = state.roots.filter((root) => root.accessible).length;
  const selectedCount = state.selectedRootKeys.size;

  if (state.activeScan) {
    btn.disabled = true;
    btn.textContent = "Scanning…";
    note.textContent = "A scan is already running.";
    return;
  }
  btn.textContent = "Scan now";
  btn.disabled = selectedCount === 0;
  if (accessibleCount === 0) {
    note.textContent = state.roots.length
      ? "None of the shared folders are accessible to your account."
      : "";
  } else if (selectedCount === 0) {
    note.textContent = "Select at least one folder to scan.";
  } else {
    note.textContent = `${selectedCount} of ${accessibleCount} accessible folder${
      accessibleCount === 1 ? "" : "s"
    } selected.`;
  }
}

/* ------------------------------------------------------------------ */
/* Scan lifecycle + polling                                            */
/* ------------------------------------------------------------------ */

function isActiveScan(scan) {
  return Boolean(scan) && ACTIVE_STATUSES.has(String(scan.status || "").toLowerCase());
}

async function startScan() {
  hideBanner();
  const rootIds = Array.from(state.selectedRootKeys).map((key) => {
    const root = state.rootByKey.get(key);
    return root ? root.id : key;
  });
  if (rootIds.length === 0) return;

  const btn = $("scan-btn");
  btn.disabled = true;
  btn.textContent = "Starting…";
  try {
    const data = await apiFetch("/scan", { method: "POST", body: { root_ids: rootIds } });
    state.viewingScanId = "latest";
    adoptActiveScan(data.scan || null);
    announce("Scan started.");
    schedulePoll(0);
  } catch (err) {
    if (err instanceof ApiError && err.status === 409 && err.data && err.data.scan) {
      showBanner("A scan is already running. Showing its progress.");
      adoptActiveScan(err.data.scan);
      schedulePoll(0);
      return;
    }
    if (!handleError(err, "Could not start the scan.")) updateScanButton();
  }
}

function adoptActiveScan(scan) {
  state.activeScan = isActiveScan(scan) ? scan : null;
  renderProgress(scan);
  renderScanBadge(scan);
  renderRoots();
}

function schedulePoll(delayMs) {
  stopPolling();
  if (state.authBlocked) return;
  state.pollTimer = window.setTimeout(pollStatus, delayMs);
}

function stopPolling() {
  if (state.pollTimer !== null) {
    window.clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

async function pollStatus() {
  state.pollTimer = null;
  try {
    const data = await apiFetch("/status");
    const scan = data.scan || null;
    const wasActive = Boolean(state.activeScan);
    if (data.latest_scan_id !== undefined) state.latestScanId = data.latest_scan_id;

    if (isActiveScan(scan)) {
      state.activeScan = scan;
      renderProgress(scan);
      renderScanBadge(scan);
      schedulePoll(POLL_INTERVAL_MS);
      return;
    }

    state.activeScan = null;
    renderProgress(scan);
    renderScanBadge(scan);
    renderRoots();
    stopElapsedTimer();

    if (wasActive) {
      if (scan && String(scan.status).toLowerCase() === "failed") {
        showBanner(
          scan.error
            ? `Scan failed: ${scan.error}`
            : "The scan failed. Check folder permissions and try again."
        );
      } else {
        announce("Scan complete. Results updated.");
      }
      state.viewingScanId = "latest";
      await Promise.allSettled([loadSummary(), loadHistory()]);
    }
  } catch (err) {
    if (handleError(err, "Lost contact with the scan status.")) return;
    /* Transient failure: keep polling while a scan is believed active. */
    if (state.activeScan) schedulePoll(POLL_INTERVAL_MS * 2);
  }
}

function renderScanBadge(scan) {
  const badge = $("scan-state-badge");
  clearChildren(badge);
  if (isActiveScan(scan)) {
    badge.hidden = false;
    badge.className = "badge badge-running";
    badge.appendChild(el("span", "badge-dot"));
    badge.appendChild(document.createTextNode("Scanning"));
  } else if (scan && String(scan.status).toLowerCase() === "failed") {
    badge.hidden = false;
    badge.className = "badge";
    badge.textContent = "Last scan failed";
  } else {
    badge.hidden = true;
    badge.textContent = "";
  }
}

function renderProgress(scan) {
  const wrap = $("progress");
  if (!isActiveScan(scan)) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  $("progress-label").textContent = "Scanning shared folders…";
  updateElapsed(scan);
  startElapsedTimer(scan);

  const stats = $("progress-stats");
  clearChildren(stats);
  const rows = [
    ["Files seen", formatCount(scan.files_seen)],
    ["Folders seen", formatCount(scan.dirs_seen)],
    ["Size so far", formatBytes(scan.bytes_seen)],
    ["Unreadable", formatCount(scan.errors_count)],
  ];
  for (const [term, value] of rows) {
    const div = el("div");
    div.appendChild(el("dt", null, term));
    div.appendChild(el("dd", null, value));
    stats.appendChild(div);
  }

  const pathNode = $("progress-path");
  const current = scan.current_path ? String(scan.current_path) : "";
  pathNode.textContent = current;
  pathNode.title = current;
  $("progress-bar").setAttribute(
    "aria-valuetext",
    `Scanning. ${formatCount(scan.files_seen)} files, ${formatBytes(scan.bytes_seen)} so far.`
  );
}

function updateElapsed(scan) {
  const elapsed = formatElapsed(scan && scan.started_at, null);
  $("progress-elapsed").textContent = elapsed ? `Elapsed ${elapsed}` : "";
}

function startElapsedTimer(scan) {
  stopElapsedTimer();
  state.elapsedTimer = window.setInterval(() => {
    if (state.activeScan) updateElapsed(state.activeScan);
    else stopElapsedTimer();
  }, 1000);
  updateElapsed(scan);
}

function stopElapsedTimer() {
  if (state.elapsedTimer !== null) {
    window.clearInterval(state.elapsedTimer);
    state.elapsedTimer = null;
  }
}

/* ------------------------------------------------------------------ */
/* Summary: totals, treemap, tables                                    */
/* ------------------------------------------------------------------ */

async function loadSummary() {
  const scanId = state.viewingScanId;
  let data;
  try {
    data = await apiFetch(`/summary?scan_id=${encodeURIComponent(scanId)}`);
  } catch (err) {
    /* No scan yet is an empty state, not an error worth a banner. */
    if (err instanceof ApiError && err.status === 404 && scanId === "latest") {
      state.summary = null;
      renderSummary();
      return;
    }
    throw err;
  }
  state.summary = data && data.scan ? data : null;
  renderSummary();
}

function renderSummary() {
  const summary = state.summary;
  const totals = (summary && summary.totals) || null;

  $("stat-bytes").textContent = totals ? formatBytes(totals.bytes) : "—";
  $("stat-files").textContent = totals ? formatCount(totals.files) : "—";
  $("stat-dirs").textContent = totals ? formatCount(totals.dirs) : "—";
  $("stat-errors").textContent = totals ? formatCount(totals.errors) : "—";

  if (!summary || !totals) {
    $("stat-bytes-sub").textContent = "No scan yet";
    $("stat-files-sub").textContent = "Run a scan to measure usage";
    $("stat-dirs-sub").textContent = " ";
    $("stat-errors-sub").textContent = " ";
    $("scan-meta").textContent = "";
  } else {
    const scan = summary.scan || {};
    $("stat-bytes-sub").textContent = `as of ${formatDateTime(scan.finished_at || scan.started_at)}`;
    $("stat-files-sub").textContent =
      toNumber(totals.files) > 0
        ? `average ${formatBytes(toNumber(totals.bytes) / toNumber(totals.files))} per file`
        : "no files found";
    const rootCount = Array.isArray(summary.roots) ? summary.roots.length : 0;
    $("stat-dirs-sub").textContent = rootCount
      ? `across ${rootCount} shared folder${rootCount === 1 ? "" : "s"}`
      : " ";
    $("stat-errors-sub").textContent =
      toNumber(totals.errors) > 0
        ? "skipped — check permissions"
        : "everything was readable";
    renderScanMeta(summary);
  }

  renderTreemap();
  renderFoldersTable();
  renderLargestTable();
  renderExtensions();
}

function renderScanMeta(summary) {
  const meta = $("scan-meta");
  clearChildren(meta);
  const scan = summary.scan || {};
  const parts = [];
  if (scan.id !== undefined && scan.id !== null) parts.push(`Scan #${scan.id}`);
  if (scan.started_at) parts.push(`started ${formatDateTime(scan.started_at)}`);
  if (scan.finished_at) parts.push(`finished ${formatDateTime(scan.finished_at)}`);
  const duration = formatElapsed(scan.started_at, scan.finished_at);
  if (duration && scan.finished_at) parts.push(`took ${duration}`);
  if (Array.isArray(summary.roots) && summary.roots.length) {
    const names = summary.roots.map((root) => root.label || root.path || String(root.id));
    parts.push(`folders: ${names.join(", ")}`);
  }
  meta.appendChild(document.createTextNode(parts.join(" · ")));

  if (state.viewingScanId !== "latest") {
    meta.appendChild(document.createTextNode("  "));
    const back = el("button", "btn btn-ghost btn-small", "Back to latest scan");
    back.type = "button";
    back.addEventListener("click", async () => {
      state.viewingScanId = "latest";
      try {
        await loadSummary();
        announce("Showing the latest scan.");
      } catch (err) {
        handleError(err, "Could not load the latest scan.");
      }
    });
    meta.appendChild(back);
  }
}

function sortedFolders() {
  if (!state.summary || !Array.isArray(state.summary.folders)) return [];
  return state.summary.folders
    .slice()
    .sort((a, b) => toNumber(b.bytes) - toNumber(a.bytes));
}

function emptyRow(colspan, message) {
  const row = el("tr");
  const cell = el("td", "empty-cell", message);
  cell.colSpan = colspan;
  row.appendChild(cell);
  return row;
}

function pathCell(path) {
  const cell = el("td", "cell-path");
  const { name, parent } = splitPath(path);
  cell.appendChild(el("span", "cell-name", name));
  if (parent) cell.appendChild(el("span", "cell-parent", parent));
  cell.title = String(path || "");
  return cell;
}

function renderFoldersTable() {
  const body = $("folders-body");
  clearChildren(body);
  const folders = sortedFolders();
  const totalBytes = state.summary && state.summary.totals
    ? toNumber(state.summary.totals.bytes)
    : 0;

  $("folders-count").textContent = folders.length
    ? `Top ${Math.min(folders.length, FOLDER_TABLE_MAX)} of ${formatCount(folders.length)}`
    : "";

  if (folders.length === 0) {
    body.appendChild(emptyRow(4, state.summary ? "No folders in this scan." : "No scan results yet."));
    return;
  }

  const fragment = document.createDocumentFragment();
  for (const folder of folders.slice(0, FOLDER_TABLE_MAX)) {
    const row = el("tr");
    if (state.selectedFolderPath === folder.path) row.className = "is-selected";

    const cell = el("td", "cell-path");
    const { name, parent } = splitPath(folder.path);
    const button = el("button", "path-button", name);
    button.type = "button";
    button.title = String(folder.path || "");
    button.setAttribute("aria-label", `Show details for ${folder.path}`);
    button.addEventListener("click", () => selectFolder(folder, { scrollToDetail: false }));
    cell.appendChild(button);
    if (parent) cell.appendChild(el("span", "cell-parent", parent));
    row.appendChild(cell);

    row.appendChild(el("td", "num", formatBytes(folder.bytes)));

    const shareCell = el("td", "num");
    shareCell.appendChild(document.createTextNode(formatPercent(folder.bytes, totalBytes)));
    const bar = el("span", "share-bar");
    const fill = el("span");
    const pct = totalBytes ? Math.min(100, (toNumber(folder.bytes) / totalBytes) * 100) : 0;
    fill.style.width = `${pct}%`;
    bar.appendChild(fill);
    shareCell.appendChild(bar);
    row.appendChild(shareCell);

    row.appendChild(el("td", "num", formatCount(folder.files)));
    fragment.appendChild(row);
  }
  body.appendChild(fragment);
}

function renderLargestTable() {
  const body = $("largest-body");
  clearChildren(body);
  const files =
    state.summary && Array.isArray(state.summary.largest_files)
      ? state.summary.largest_files
          .slice()
          .sort((a, b) => toNumber(b.bytes) - toNumber(a.bytes))
      : [];

  $("largest-count").textContent = files.length
    ? `Top ${Math.min(files.length, LARGEST_TABLE_MAX)}`
    : "";

  if (files.length === 0) {
    body.appendChild(emptyRow(3, state.summary ? "No files in this scan." : "No scan results yet."));
    return;
  }

  const fragment = document.createDocumentFragment();
  for (const file of files.slice(0, LARGEST_TABLE_MAX)) {
    const row = el("tr");
    row.appendChild(pathCell(file.path));
    row.appendChild(el("td", "num", formatBytes(file.bytes)));
    row.appendChild(el("td", "cell-muted", formatDateTime(file.modified_at)));
    fragment.appendChild(row);
  }
  body.appendChild(fragment);
}

function renderExtensions() {
  const list = $("extensions-list");
  clearChildren(list);
  const extensions =
    state.summary && Array.isArray(state.summary.extensions)
      ? state.summary.extensions
          .slice()
          .sort((a, b) => toNumber(b.bytes) - toNumber(a.bytes))
          .slice(0, EXTENSIONS_MAX)
      : [];

  $("extensions-count").textContent = extensions.length ? "By total size" : "";

  if (extensions.length === 0) {
    list.appendChild(el("li", "empty-note", state.summary ? "No files in this scan." : "No scan results yet."));
    return;
  }

  const maxBytes = Math.max(...extensions.map((ext) => toNumber(ext.bytes)), 1);
  const fragment = document.createDocumentFragment();
  extensions.forEach((ext, index) => {
    const row = el("li", "bar-row");
    const raw = ext.extension === null || ext.extension === undefined ? "" : String(ext.extension).trim();
    const name = raw === "" ? "(no extension)" : raw.startsWith(".") ? raw.toLowerCase() : `.${raw.toLowerCase()}`;
    row.appendChild(el("span", "bar-name", name));

    const track = el("span", "bar-track");
    const fill = el("span", "bar-fill");
    fill.style.width = `${Math.max(1.5, (toNumber(ext.bytes) / maxBytes) * 100)}%`;
    fill.style.background = PALETTE[index % PALETTE.length];
    track.appendChild(fill);
    row.appendChild(track);

    const value = el("span", "bar-value");
    value.appendChild(document.createTextNode(formatBytes(ext.bytes)));
    value.appendChild(
      el("span", "bar-files", `${formatCount(ext.files)} file${toNumber(ext.files) === 1 ? "" : "s"}`)
    );
    row.appendChild(value);
    fragment.appendChild(row);
  });
  list.appendChild(fragment);
}

/* ------------------------------------------------------------------ */
/* Treemap (squarified, canvas)                                        */
/* ------------------------------------------------------------------ */

function shadeColor(hex, factor) {
  const n = parseInt(hex.slice(1), 16);
  const clamp = (v) => Math.max(0, Math.min(255, Math.round(v)));
  const r = clamp(((n >> 16) & 255) * factor);
  const g = clamp(((n >> 8) & 255) * factor);
  const b = clamp((n & 255) * factor);
  return `rgb(${r}, ${g}, ${b})`;
}

function textColorFor(hex) {
  const n = parseInt(hex.slice(1), 16);
  const luminance =
    0.2126 * ((n >> 16) & 255) + 0.7152 * ((n >> 8) & 255) + 0.0722 * (n & 255);
  return luminance > 150 ? "#17222d" : "#ffffff";
}

function rootColorIndex(rootId) {
  const roots = state.summary && Array.isArray(state.summary.roots) ? state.summary.roots : state.roots;
  const idx = roots.findIndex((root) => String(root.id) === String(rootId));
  return idx >= 0 ? idx : 0;
}

function squarifiedTreemap(items, x, y, width, height) {
  const rects = [];
  const total = items.reduce((sum, item) => sum + item.value, 0);
  if (total <= 0 || width <= 0 || height <= 0) return rects;
  const scale = (width * height) / total;
  const queue = items.map((item) => ({ item, area: item.value * scale }));

  let cx = x;
  let cy = y;
  let cw = width;
  let ch = height;

  function worst(row, side) {
    const sum = row.reduce((s, entry) => s + entry.area, 0);
    let max = 0;
    for (const entry of row) {
      const ratio = Math.max(
        (side * side * entry.area) / (sum * sum),
        (sum * sum) / (side * side * entry.area)
      );
      if (ratio > max) max = ratio;
    }
    return max;
  }

  function layoutRow(row) {
    const sum = row.reduce((s, entry) => s + entry.area, 0);
    if (cw >= ch) {
      const rowWidth = sum / ch;
      let ry = cy;
      for (const entry of row) {
        const rh = entry.area / rowWidth;
        rects.push({ item: entry.item, x: cx, y: ry, w: rowWidth, h: rh });
        ry += rh;
      }
      cx += rowWidth;
      cw -= rowWidth;
    } else {
      const rowHeight = sum / cw;
      let rx = cx;
      for (const entry of row) {
        const rw = entry.area / rowHeight;
        rects.push({ item: entry.item, x: rx, y: cy, w: rw, h: rowHeight });
        rx += rw;
      }
      cy += rowHeight;
      ch -= rowHeight;
    }
  }

  let row = [];
  for (const entry of queue) {
    const side = Math.min(cw, ch);
    if (row.length === 0 || worst(row, side) >= worst(row.concat(entry), side)) {
      row.push(entry);
    } else {
      layoutRow(row);
      row = [entry];
    }
  }
  if (row.length) layoutRow(row);
  return rects;
}

function renderTreemap() {
  const canvas = $("treemap");
  const empty = $("treemap-empty");
  const folders = sortedFolders()
    .filter((folder) => toNumber(folder.bytes) > 0)
    .slice(0, TREEMAP_MAX_ITEMS);
  state.treemapItems = folders;

  if (folders.length === 0) {
    state.treemapRects = [];
    empty.hidden = false;
    empty.textContent = state.summary
      ? "No folder usage to map in this scan."
      : "Run a scan to see the folder map.";
    hideFolderDetail();
    drawTreemap();
    return;
  }
  empty.hidden = true;
  drawTreemap();

  /* Keep the detail panel in sync if the selected folder still exists. */
  if (state.selectedFolderPath) {
    const stillThere = folders.find((folder) => folder.path === state.selectedFolderPath);
    if (stillThere) showFolderDetail(stillThere);
    else hideFolderDetail();
  }
}

function drawTreemap() {
  const canvas = $("treemap");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;

  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const items = state.treemapItems.map((folder) => ({
    folder,
    value: toNumber(folder.bytes),
  }));
  const rects = squarifiedTreemap(items, 0, 0, width, height);
  state.treemapRects = rects;

  const dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
  const gapColor = dark ? "#1a232e" : "#ffffff";

  rects.forEach((rect, index) => {
    const folder = rect.item.folder;
    const base = PALETTE[rootColorIndex(folder.root_id) % PALETTE.length];
    /* Alternate lightness within a root so neighbouring blocks differ. */
    const factor = 1 - (index % 4) * 0.13;
    const x = rect.x + 1;
    const y = rect.y + 1;
    const w = Math.max(0, rect.w - 2);
    const h = Math.max(0, rect.h - 2);
    if (w <= 0 || h <= 0) return;

    ctx.fillStyle = shadeColor(base, factor);
    ctx.fillRect(x, y, w, h);

    if (state.selectedFolderPath === folder.path) {
      ctx.strokeStyle = gapColor;
      ctx.lineWidth = 3;
      ctx.strokeRect(x + 1.5, y + 1.5, w - 3, h - 3);
      ctx.strokeStyle = dark ? "#ffffff" : "#17222d";
      ctx.lineWidth = 1.5;
      ctx.strokeRect(x + 0.75, y + 0.75, w - 1.5, h - 1.5);
    }

    if (w >= 64 && h >= 36) {
      const { name } = splitPath(folder.path);
      ctx.fillStyle = textColorFor(base);
      ctx.textBaseline = "top";
      ctx.font = "600 12.5px -apple-system, 'Segoe UI', Roboto, sans-serif";
      ctx.fillText(truncateToWidth(ctx, name, w - 12), x + 6, y + 5);
      ctx.font = "12px -apple-system, 'Segoe UI', Roboto, sans-serif";
      ctx.fillText(formatBytes(folder.bytes), x + 6, y + 22);
    }
  });

  canvas.setAttribute(
    "aria-label",
    rects.length
      ? `Treemap of the ${rects.length} largest folders. Largest: ${splitPath(rects[0].item.folder.path).name}, ${formatBytes(rects[0].item.folder.bytes)}. Use arrow keys to move between folders, or the folder table below for the same data in text form.`
      : "Treemap of the largest folders. No data yet."
  );
}

function truncateToWidth(ctx, text, maxWidth) {
  if (ctx.measureText(text).width <= maxWidth) return text;
  let result = text;
  while (result.length > 1 && ctx.measureText(`${result}…`).width > maxWidth) {
    result = result.slice(0, -1);
  }
  return `${result}…`;
}

function treemapRectAt(offsetX, offsetY) {
  return state.treemapRects.find(
    (rect) =>
      offsetX >= rect.x && offsetX < rect.x + rect.w &&
      offsetY >= rect.y && offsetY < rect.y + rect.h
  );
}

function selectFolder(folder, options) {
  state.selectedFolderPath = folder ? folder.path : null;
  if (folder) showFolderDetail(folder);
  else hideFolderDetail();
  drawTreemap();
  renderFoldersTable();
  if (folder && options && options.announce) {
    announce(`${folder.path}: ${formatBytes(folder.bytes)}, ${formatCount(folder.files)} files.`);
  }
}

function showFolderDetail(folder) {
  const detail = $("folder-detail");
  clearChildren(detail);
  detail.hidden = false;
  const totalBytes = state.summary && state.summary.totals
    ? toNumber(state.summary.totals.bytes)
    : 0;

  detail.appendChild(el("span", "fd-path", folder.path || "(unknown folder)"));
  const items = [
    ["Size", `${formatBytes(folder.bytes)} (${formatPercent(folder.bytes, totalBytes)} of total)`],
    ["Files", formatCount(folder.files)],
    ["Subfolders", formatCount(folder.dirs)],
  ];
  const label = rootLabel(folder.root_id);
  if (label) items.push(["Shared folder", label]);
  for (const [term, value] of items) {
    const span = el("span", "fd-item");
    span.appendChild(document.createTextNode(`${term}: `));
    span.appendChild(el("strong", null, value));
    detail.appendChild(span);
  }
}

function hideFolderDetail() {
  state.selectedFolderPath = null;
  const detail = $("folder-detail");
  detail.hidden = true;
  clearChildren(detail);
}

function setupTreemapInteractions() {
  const canvas = $("treemap");
  const tooltip = $("treemap-tooltip");
  const wrap = $("treemap-wrap");

  canvas.addEventListener("mousemove", (event) => {
    const rect = canvas.getBoundingClientRect();
    const hit = treemapRectAt(event.clientX - rect.left, event.clientY - rect.top);
    if (!hit) {
      tooltip.hidden = true;
      canvas.style.cursor = "";
      return;
    }
    const folder = hit.item.folder;
    clearChildren(tooltip);
    tooltip.appendChild(el("span", "tt-path", folder.path));
    tooltip.appendChild(
      document.createTextNode(
        `${formatBytes(folder.bytes)} · ${formatCount(folder.files)} files`
      )
    );
    tooltip.hidden = false;
    canvas.style.cursor = "pointer";

    const wrapRect = wrap.getBoundingClientRect();
    const tipWidth = tooltip.offsetWidth;
    const tipHeight = tooltip.offsetHeight;
    let left = event.clientX - wrapRect.left + 14;
    let top = event.clientY - wrapRect.top + 14;
    if (left + tipWidth > wrapRect.width) left = event.clientX - wrapRect.left - tipWidth - 10;
    if (top + tipHeight > wrapRect.height) top = event.clientY - wrapRect.top - tipHeight - 10;
    tooltip.style.left = `${Math.max(0, left)}px`;
    tooltip.style.top = `${Math.max(0, top)}px`;
  });

  canvas.addEventListener("mouseleave", () => {
    tooltip.hidden = true;
    canvas.style.cursor = "";
  });

  canvas.addEventListener("click", (event) => {
    const rect = canvas.getBoundingClientRect();
    const hit = treemapRectAt(event.clientX - rect.left, event.clientY - rect.top);
    if (hit) selectFolder(hit.item.folder, { announce: true });
  });

  canvas.addEventListener("keydown", (event) => {
    if (state.treemapRects.length === 0) return;
    const currentIndex = state.treemapRects.findIndex(
      (rect) => rect.item.folder.path === state.selectedFolderPath
    );
    let nextIndex = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIndex = currentIndex < 0 ? 0 : Math.min(state.treemapRects.length - 1, currentIndex + 1);
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIndex = currentIndex < 0 ? 0 : Math.max(0, currentIndex - 1);
    } else if (event.key === "Home") {
      nextIndex = 0;
    } else if (event.key === "End") {
      nextIndex = state.treemapRects.length - 1;
    }
    if (nextIndex !== null) {
      event.preventDefault();
      selectFolder(state.treemapRects[nextIndex].item.folder, { announce: true });
    }
  });

  let resizeTimer = null;
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      window.clearTimeout(resizeTimer);
      resizeTimer = window.setTimeout(drawTreemap, 80);
    }).observe(canvas);
  } else {
    window.addEventListener("resize", drawTreemap);
  }
  window
    .matchMedia("(prefers-color-scheme: dark)")
    .addEventListener("change", drawTreemap);
}

/* ------------------------------------------------------------------ */
/* History + growth                                                    */
/* ------------------------------------------------------------------ */

async function loadHistory() {
  const data = await apiFetch("/history");
  renderHistory(Array.isArray(data.scans) ? data.scans : []);
  renderGrowth(
    Array.isArray(data.growth) ? data.growth : [],
    data.compared || null
  );
}

function statusPill(status) {
  const raw = String(status || "unknown");
  const pill = el("span", `status-pill status-${raw.toLowerCase()}`, raw);
  return pill;
}

function renderHistory(scans) {
  const chart = $("history-chart");
  const body = $("history-body");
  clearChildren(chart);
  clearChildren(body);

  $("history-note").textContent = scans.length
    ? `${formatCount(scans.length)} scan${scans.length === 1 ? "" : "s"}`
    : "";

  if (scans.length === 0) {
    chart.appendChild(
      el("p", "empty-note", "No scans yet. Your first scan will appear here.")
    );
    body.appendChild(emptyRow(7, "No scans yet."));
    return;
  }

  const byStartAsc = scans
    .slice()
    .sort((a, b) => String(a.started_at || "").localeCompare(String(b.started_at || "")));
  const chartScans = byStartAsc.slice(-HISTORY_CHART_MAX);
  const maxBytes = Math.max(...chartScans.map((scan) => toNumber(scan.bytes)), 1);
  const latestId = byStartAsc[byStartAsc.length - 1].id;

  const chartFragment = document.createDocumentFragment();
  for (const scan of chartScans) {
    const wrap = el("div", "history-bar-wrap");
    const bar = el("div", "history-bar");
    if (String(scan.id) === String(latestId)) bar.classList.add("is-latest");
    if (String(scan.status).toLowerCase() === "failed") bar.classList.add("is-failed");
    const heightPx = Math.max(3, (toNumber(scan.bytes) / maxBytes) * 96);
    bar.style.height = `${heightPx}px`;
    bar.title = `Scan #${scan.id} · ${formatDateTime(scan.started_at)} · ${formatBytes(scan.bytes)} · ${scan.status || ""}`;
    wrap.appendChild(bar);
    wrap.appendChild(el("span", "history-bar-label", formatShortDate(scan.started_at)));
    chartFragment.appendChild(wrap);
  }
  chart.appendChild(chartFragment);

  const tableFragment = document.createDocumentFragment();
  for (const scan of byStartAsc.slice().reverse()) {
    const row = el("tr");
    row.appendChild(el("td", null, `#${scan.id}`));
    row.appendChild(el("td", "cell-muted", formatDateTime(scan.started_at)));
    const statusCell = el("td");
    statusCell.appendChild(statusPill(scan.status));
    row.appendChild(statusCell);
    row.appendChild(el("td", "num", formatBytes(scan.bytes)));
    row.appendChild(el("td", "num", formatCount(scan.files)));
    row.appendChild(el("td", "num", formatCount(scan.errors_count)));

    const actionCell = el("td", "num");
    if (!isActiveScan(scan)) {
      const isViewing =
        state.viewingScanId !== "latest" &&
        String(state.viewingScanId) === String(scan.id);
      const viewBtn = el(
        "button",
        "btn btn-ghost btn-small",
        isViewing ? "Viewing" : "View"
      );
      viewBtn.type = "button";
      viewBtn.disabled = isViewing;
      viewBtn.setAttribute("aria-label", `View results of scan ${scan.id}`);
      viewBtn.addEventListener("click", async () => {
        state.viewingScanId = scan.id;
        try {
          await loadSummary();
          announce(`Showing scan ${scan.id}.`);
          $("totals-heading").scrollIntoView({ behavior: "smooth", block: "start" });
          await loadHistory().catch((err) => handleError(err, "Could not refresh history."));
        } catch (err) {
          state.viewingScanId = "latest";
          handleError(err, `Could not load scan ${scan.id}.`);
        }
      });
      actionCell.appendChild(viewBtn);
    }
    row.appendChild(actionCell);
    tableFragment.appendChild(row);
  }
  body.appendChild(tableFragment);
}

function renderGrowth(growth, compared) {
  const body = $("growth-body");
  clearChildren(body);

  $("growth-note").textContent =
    compared && compared.current_scan_id !== undefined && compared.previous_scan_id !== undefined
      ? `Scan #${compared.current_scan_id} vs #${compared.previous_scan_id}`
      : "";

  const rows = growth
    .slice()
    .sort((a, b) => toNumber(b.bytes_delta) - toNumber(a.bytes_delta))
    .slice(0, GROWTH_MAX);

  if (rows.length === 0) {
    body.appendChild(
      emptyRow(3, compared ? "No folder size changes between these scans." : "Growth appears after two scans.")
    );
    return;
  }

  const fragment = document.createDocumentFragment();
  for (const entry of rows) {
    const row = el("tr");
    row.appendChild(pathCell(entry.path));
    const delta = toNumber(entry.bytes_delta);
    const deltaCell = el(
      "td",
      `num ${delta > 0 ? "delta-up" : delta < 0 ? "delta-down" : ""}`,
      formatDelta(delta)
    );
    row.appendChild(deltaCell);
    const nowCell = el("td", "num");
    nowCell.appendChild(document.createTextNode(formatBytes(entry.current_bytes)));
    const was = el("span", "cell-parent", `was ${formatBytes(entry.previous_bytes)}`);
    nowCell.appendChild(was);
    row.appendChild(nowCell);
    fragment.appendChild(row);
  }
  body.appendChild(fragment);
}

/* ------------------------------------------------------------------ */
/* Boot / refresh                                                      */
/* ------------------------------------------------------------------ */

async function refreshAll() {
  if (state.refreshing || state.authBlocked) return;
  state.refreshing = true;
  const refreshBtn = $("refresh-btn");
  refreshBtn.disabled = true;
  try {
    hideBanner();
    await loadRoots();

    const statusData = await apiFetch("/status");
    const scan = statusData.scan || null;
    if (statusData.latest_scan_id !== undefined) {
      state.latestScanId = statusData.latest_scan_id;
    }
    state.activeScan = isActiveScan(scan) ? scan : null;
    renderProgress(scan);
    renderScanBadge(scan);
    renderRoots();
    if (state.activeScan) schedulePoll(POLL_INTERVAL_MS);
    else stopElapsedTimer();

    const jobs = [loadHistory()];
    if (
      (state.latestScanId !== null && state.latestScanId !== undefined) ||
      (scan && scan.id !== undefined && scan.id !== null) ||
      state.viewingScanId !== "latest"
    ) {
      jobs.push(loadSummary());
    } else {
      state.summary = null;
      renderSummary();
    }
    const results = await Promise.allSettled(jobs);
    for (const result of results) {
      if (result.status === "rejected") {
        if (handleError(result.reason, "Some data could not be loaded.")) return;
      }
    }
  } catch (err) {
    handleError(err, "Could not load Storage Lens data.");
  } finally {
    state.refreshing = false;
    refreshBtn.disabled = false;
  }
}

function init() {
  $("scan-btn").addEventListener("click", startScan);
  $("refresh-btn").addEventListener("click", refreshAll);
  $("banner-dismiss").addEventListener("click", hideBanner);
  $("auth-retry").addEventListener("click", () => {
    state.authBlocked = false;
    $("auth-panel").hidden = true;
    $("main").hidden = false;
    refreshAll();
  });
  setupTreemapInteractions();
  renderSummary();
  refreshAll();
}

document.addEventListener("DOMContentLoaded", init);
