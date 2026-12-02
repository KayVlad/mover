'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const ROLE_LABELS = {
  cache: 'Cache',
  cold: 'Cold storage',
  unassigned: 'Unassigned',
};

const STATUS_LABELS = {
  unverified: 'Unverified',
  error: 'Scan error',
  locked: 'Locked',
  empty: 'Empty',
  ready: 'Ready',
};

const PHASE_LABELS = {
  waking: 'Waking drive',
  copying: 'Copying',
  file_copied: 'Copied',
  verifying: 'Verifying',
  file_verified: 'Verified',
  cleaning: 'Cleaning source',
  source_removed: 'Cleaned',
  directory_removed: 'Cleaned',
  completed: 'Completed',
};

const ICON_LOCK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="11" width="14" height="10" rx="2"></rect><path d="M8 11V7a4 4 0 0 1 8 0v4"></path></svg>';
const ICON_UNLOCK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="11" width="14" height="10" rx="2"></rect><path d="M8 11V7a4 4 0 0 1 7.4-2"></path></svg>';

let state = null;
let loading = false;
let activeView = 'storage';
let selected = new Set();
let lastClickedIndex = null;
let visibleRows = [];
let moveRows = [];
let reviewToken = null;
let sortField = 'name';
let sortDir = 1;

let settingsDirty = false;
let draftRoles = {};

let scheduleId = null;
let policyId = null;
let policyReviewToken = null;
let deleteId = null;

let logRows = [];
let logOffset = 0;
let logBusy = false;
let logPending = false;
let logGeneration = 0;

let activeTaskId = null;
let parentTaskStack = [];
let taskMode = 'inspector'; // 'inspector' | 'dialog'
let eventSeq = 0;
let eventBusy = false;

let noticeTimer = null;
let pollTimer = null;

const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => ({
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}[ch]));

const formatBytes = (n) => {
  if (n === null || n === undefined) return 'Unknown';
  if (!n) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  const idx = Math.min(Math.floor(Math.log(n) / Math.log(1024)), units.length - 1);
  return `${(n / 1024 ** idx).toFixed(idx > 1 ? 1 : 0)} ${units[idx]}`;
};

const formatDate = (iso) => (iso ? new Date(iso).toLocaleString() : '—');

const formatShortTime = (iso) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
};

const rowKey = (r) => JSON.stringify([r.drive, r.category, r.name]);

const formatRoute = (r) => {
  const src = r.source || '—';
  const dst = r.target === 'auto' ? 'Auto (Cold)' : (r.target || '—');
  return `${src} → ${dst}`;
};

/* Theme */
function applyTheme(theme) {
  const resolved = theme === 'light' ? 'light' : 'dark';
  document.documentElement.dataset.theme = resolved;
  try {
    localStorage.setItem('mover-theme', resolved);
  } catch (_) {}
  $$('[data-theme-choice]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.themeChoice === resolved);
  });
}

function initTheme() {
  let saved = 'dark';
  try {
    saved = localStorage.getItem('mover-theme') || 'dark';
  } catch (_) {}
  applyTheme(saved);
}

/* Notices */
function showNotice(message, success = false) {
  clearTimeout(noticeTimer);
  const el = $('#notice');
  if (!message) {
    el.hidden = true;
    return;
  }
  $('#notice-text').textContent = message;
  el.className = success ? 'notice success' : 'notice';
  el.hidden = false;
  if (success) {
    noticeTimer = setTimeout(() => {
      el.hidden = true;
    }, 6000);
  }
}

/* API */
async function api(path, data) {
  const token = sessionStorage.getItem('mover-token') || '';
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers.Authorization = 'Bearer ' + token;
  const response = await fetch('/api/' + path, {
    method: data === undefined ? 'GET' : 'POST',
    headers,
    ...(data === undefined ? {} : { body: JSON.stringify(data) }),
  });
  const result = await response.json();
  if (response.status === 401) {
    if (!$('#auth-dialog').open) $('#auth-dialog').showModal();
    throw new Error('Enter your access token to connect.');
  }
  if (!response.ok) {
    throw new Error(result.error || 'Request failed');
  }
  return result;
}

/* Navigation */
function setView(name, scrollToId = null) {
  activeView = name;
  for (const v of ['storage', 'activity', 'settings']) {
    $('#' + v + '-view').hidden = v !== name;
  }
  $$('.tab[data-view]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === name);
  });
  if (name === 'activity') {
    refresh();
    loadLogs(true);
  }
  if (scrollToId) {
    const target = $('#' + scrollToId);
    if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

/* Folder helpers */
function folderStatus(row) {
  if (row.error) return 'error';
  if (state && state.inventory_stale) return 'unverified';
  if (row.locked) return 'locked';
  if (row.age === null) return 'empty';
  return 'ready';
}

function selectedRows() {
  if (!state) return [];
  return state.folders.filter((r) => selected.has(rowKey(r)));
}

function driveRole(name) {
  return (state && state.global_settings && state.global_settings.location_roles[name]) || 'unassigned';
}

function compareRows(a, b) {
  const dir = sortDir;
  if (sortField === 'size') {
    return ((a.size ?? -1) - (b.size ?? -1)) * dir || a.name.localeCompare(b.name);
  }
  if (sortField === 'age') {
    return ((a.age ?? -1) - (b.age ?? -1)) * dir || a.name.localeCompare(b.name);
  }
  if (sortField === 'drive') {
    return a.drive.localeCompare(b.drive) * dir || a.category.localeCompare(b.category) || a.name.localeCompare(b.name);
  }
  if (sortField === 'status') {
    return folderStatus(a).localeCompare(folderStatus(b)) * dir || a.name.localeCompare(b.name);
  }
  return a.name.localeCompare(b.name) * dir || a.category.localeCompare(b.category) || a.drive.localeCompare(b.drive);
}

/* Render Drives */
function renderDrives() {
  const selectedDrive = $('#filter-drive').value;
  $('#drives').innerHTML = state.drives.map((d) => {
    const pct = d.total ? Math.round((d.used / d.total) * 100) : null;
    const role = d.role || 'unassigned';
    const fillClass = pct === null ? role : (pct >= 88 ? 'critical' : pct >= 75 ? 'high' : role);
    const active = selectedDrive === d.name;
    const unavail = d.status !== 'ready';
    return `<button type="button" class="drive-card ${active ? 'is-selected' : ''} ${unavail ? 'is-unavailable' : ''}" data-drive-card="${esc(d.name)}" aria-pressed="${active}">
      <div class="drive-head">
        <div class="drive-name-wrap">
          <span class="drive-status-dot ${esc(d.status)}" title="Status: ${esc(d.status)}"></span>
          <span class="drive-name">${esc(d.name)}</span>
        </div>
        <span class="role-pill ${esc(role)}">${esc(ROLE_LABELS[role] || role)}</span>
      </div>
      <div class="drive-metrics">
        <span class="drive-free">${formatBytes(d.free)}<small>free</small></span>
        <span class="drive-pct">${pct === null ? 'Unknown' : pct + '% used'}</span>
      </div>
      <div class="meter"><div class="meter-fill ${esc(fillClass)}" style="width:${pct || 0}%"></div></div>
      <div class="drive-foot">
        <span class="drive-path" title="${esc(d.path)}">${esc(d.path)}</span>
        <span>${formatBytes(d.total)}</span>
      </div>
    </button>`;
  }).join('');

  $$('[data-drive-card]').forEach((card) => {
    card.onclick = () => {
      const name = card.dataset.driveCard;
      const select = $('#filter-drive');
      select.value = select.value === name ? '' : name;
      renderDrives();
      renderFolders();
    };
  });

  const pill = $('#drive-filter-pill');
  if (selectedDrive) {
    $('#drive-filter-label').textContent = 'Location: ' + selectedDrive;
    pill.hidden = false;
  } else {
    pill.hidden = true;
  }
}

/* Render Live Queue */
function renderLiveQueue() {
  const active = (state.jobs || []).filter((j) => j.status === 'running' || j.status === 'queued');
  const containers = [$('#live-queue'), $('#activity-queue')];
  if (!active.length) {
    containers.forEach((el) => { el.hidden = true; el.innerHTML = ''; });
    return;
  }

  const running = active.find((j) => j.status === 'running') || active[0];
  const queuedCount = active.filter((j) => j.status === 'queued').length;
  const total = running.total_bytes || 0;
  const done = running.completed_bytes || 0;
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : (running.status === 'running' ? 10 : 0);
  const phaseLabel = running.status === 'queued'
    ? 'Queued'
    : (PHASE_LABELS[running.phase] || 'Running');
  const req = running.request || {};
  const folderLabel = (req.category ? req.category + '/' : '') + (req.name || running.id);
  const subParts = [formatRoute(req)];
  if (running.current) subParts.push(running.current);
  if (total > 0) subParts.push(`${formatBytes(done)} / ${formatBytes(total)} (${pct}%)`);
  if (queuedCount > 0 && running.status === 'running') subParts.push(`+${queuedCount} queued`);
  else if (queuedCount > 1) subParts.push(`${queuedCount} queued`);

  const html = `<div class="queue-row">
      <div class="queue-main">
        <div class="queue-title">
          <span class="state ${esc(running.status)}">${esc(phaseLabel)}</span>
          <strong>${esc(folderLabel)}</strong>
        </div>
        <div class="queue-sub">${esc(subParts.join(' · '))}</div>
      </div>
      <div class="queue-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-queue-inspect="${esc(running.id)}">Inspect</button>
        <button type="button" class="btn btn-secondary btn-sm" data-queue-cancel="${esc(running.id)}" ${running.cancel_requested ? 'disabled' : ''}>${running.cancel_requested ? 'Stopping…' : 'Stop'}</button>
      </div>
    </div>
    <div class="queue-progress"><div class="queue-progress-fill" style="width:${pct}%"></div></div>`;

  containers.forEach((el) => {
    el.innerHTML = html;
    el.hidden = false;
    el.querySelector('[data-queue-inspect]').onclick = () => openTask(running.id, true);
    el.querySelector('[data-queue-cancel]').onclick = () => cancelJob(running.id);
  });
}

/* Render Selection Bar */
function renderSelection() {
  const rows = selectedRows();
  const count = rows.length;
  const stale = !!(state && state.inventory_stale);
  const totalBytes = rows.reduce((sum, r) => sum + (r.size || 0), 0);

  $('#selection-bar').dataset.hasSelection = String(count > 0);
  $('#selection-count').textContent = count
    ? `${count} selected · ${formatBytes(totalBytes)}`
    : 'No folders selected';
  $('#selection-hint').hidden = count > 0;
  $('#clear-selection').hidden = count === 0;

  for (const id of ['move-selected', 'lock-selected', 'unlock-selected']) {
    $('#' + id).disabled = !count || stale;
  }
  $('#quick-target').disabled = stale;

  const selectAll = $('#select-all');
  selectAll.checked = visibleRows.length > 0 && visibleRows.every((r) => selected.has(rowKey(r)));
  selectAll.indeterminate = visibleRows.some((r) => selected.has(rowKey(r))) && !selectAll.checked;
}

/* Render Folders */
function renderFolders() {
  if (!state) return;
  const available = new Set(state.folders.map(rowKey));
  selected = new Set([...selected].filter((k) => available.has(k)));

  const q = $('#search').value.trim().toLowerCase();
  const fDrive = $('#filter-drive').value;
  const fCat = $('#filter-category').value;
  const fStatus = $('#filter-status').value;

  visibleRows = state.folders
    .filter((r) => {
      if (q && !(r.category + '/' + r.name).toLowerCase().includes(q) && !r.drive.toLowerCase().includes(q)) return false;
      if (fDrive && r.drive !== fDrive) return false;
      if (fCat && r.category !== fCat) return false;
      if (fStatus && folderStatus(r) !== fStatus) return false;
      return true;
    })
    .sort(compareRows);

  const stale = !!state.inventory_stale;
  $('#folder-count').textContent = stale
    ? (state.inventory_updated ? `${visibleRows.length} last known` : 'Unknown')
    : `${visibleRows.length} ${visibleRows.length === 1 ? 'folder' : 'folders'}`;
  $('#empty').hidden = visibleRows.length > 0 || stale;

  $$('.sort-btn').forEach((btn) => {
    const ind = btn.querySelector('.sort-ind');
    if (btn.dataset.sort === sortField) {
      ind.textContent = sortDir === 1 ? '▲' : '▼';
    } else {
      ind.textContent = '';
    }
  });

  $('#folders').innerHTML = visibleRows.map((r, i) => {
    const st = folderStatus(r);
    const isSel = selected.has(rowKey(r));
    const role = driveRole(r.drive);
    const badgeLabel = r.parent_locked ? 'Category lock' : STATUS_LABELS[st];
    const lockDisabled = stale || r.parent_locked;
    const lockTitle = r.parent_locked
      ? 'Locked by parent category'
      : (r.folder_locked ? 'Unlock folder' : 'Lock folder');
    return `<tr data-row="${i}" class="${isSel ? 'is-selected' : ''}">
      <td class="col-check">
        <input type="checkbox" data-select="${i}" aria-label="${esc('Select ' + r.name + ' on ' + r.drive)}" ${isSel ? 'checked' : ''}>
      </td>
      <td class="col-name">
        <div class="folder-name-cell">
          <div class="folder-title-line">
            <span class="folder-title">${esc(r.name)}</span>
            <span class="cat-tag">${esc(r.category)}</span>
          </div>
          ${r.error ? `<span class="folder-err">${esc(r.error)}</span>` : ''}
        </div>
      </td>
      <td class="col-drive">
        <span class="loc-cell"><span class="loc-dot ${esc(role)}"></span>${esc(r.drive)}</span>
      </td>
      <td class="col-size num">${formatBytes(r.size)}</td>
      <td class="col-age num">${r.age === null ? '—' : r.age + 'd'}</td>
      <td class="col-status"><span class="state ${esc(st)}">${esc(badgeLabel)}</span></td>
      <td class="col-actions">
        <div class="row-actions">
          <button type="button" class="row-btn ${r.locked ? 'is-locked' : ''}" data-row-lock="${i}" title="${esc(lockTitle)}" aria-label="${esc(lockTitle + ' ' + r.name)}" ${lockDisabled ? 'disabled' : ''}>
            ${r.locked ? ICON_LOCK : ICON_UNLOCK}
          </button>
          <button type="button" class="row-btn" data-row-move="${i}" ${stale ? 'disabled' : ''}>Move</button>
        </div>
      </td>
    </tr>`;
  }).join('');

  $$('#folders tr[data-row]').forEach((tr) => {
    const idx = Number(tr.dataset.row);
    tr.onclick = (e) => {
      if (e.target.closest('button, input, a')) return;
      toggleRowSelection(idx, e.shiftKey);
    };
  });

  $$('#folders [data-select]').forEach((cb) => {
    cb.onclick = (e) => {
      e.stopPropagation();
      const idx = Number(cb.dataset.select);
      if (e.shiftKey && lastClickedIndex !== null) {
        selectRange(lastClickedIndex, idx, cb.checked);
      } else {
        const k = rowKey(visibleRows[idx]);
        cb.checked ? selected.add(k) : selected.delete(k);
        lastClickedIndex = idx;
        renderFolders();
      }
    };
  });

  $$('#folders [data-row-lock]').forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      const row = visibleRows[Number(btn.dataset.rowLock)];
      toggleSingleLock(row, btn);
    };
  });

  $$('#folders [data-row-move]').forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      const row = visibleRows[Number(btn.dataset.rowMove)];
      openMoveDialog([row]);
    };
  });

  renderSelection();
}

function toggleRowSelection(idx, shiftKey) {
  const k = rowKey(visibleRows[idx]);
  const willSelect = !selected.has(k);
  if (shiftKey && lastClickedIndex !== null) {
    selectRange(lastClickedIndex, idx, willSelect);
  } else {
    willSelect ? selected.add(k) : selected.delete(k);
    lastClickedIndex = idx;
    renderFolders();
  }
}

function selectRange(from, to, checked) {
  const [start, end] = from < to ? [from, to] : [to, from];
  for (let i = start; i <= end; i++) {
    const k = rowKey(visibleRows[i]);
    checked ? selected.add(k) : selected.delete(k);
  }
  lastClickedIndex = to;
  renderFolders();
}

/* Locations & Categories Select Options */
function fillLocationSelect(select, placeholder, includeAuto = false) {
  const prev = select.value;
  select.innerHTML = `<option value="">${esc(placeholder)}</option>`
    + (includeAuto ? '<option value="auto">Auto · Cold storage (most free)</option>' : '')
    + state.drives.map((d) => `<option value="${esc(d.name)}">${esc(d.name)}</option>`).join('');
  select.value = prev;
}

function renderLocations() {
  const signature = JSON.stringify(state.drives.map((d) => d.name));
  if ($('#filter-drive').dataset.locations === signature) return;
  fillLocationSelect($('#filter-drive'), 'All locations', false);
  fillLocationSelect($('#quick-target'), 'Move destination…', true);
  fillLocationSelect($('#move-target'), 'Choose destination…', true);
  fillLocationSelect($('#schedule-form').elements.source, 'Choose source…', false);
  fillLocationSelect($('#schedule-form').elements.target, 'Choose destination…', true);
  $('#filter-drive').dataset.locations = signature;
}

function renderCategories() {
  for (const [id, label] of [
    ['filter-category', 'All categories'],
    ['move-category', 'Keep each folder’s category'],
  ]) {
    const select = $('#' + id);
    const chosen = select.value;
    select.innerHTML = `<option value="">${esc(label)}</option>`
      + state.categories.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
    select.value = state.categories.includes(chosen) ? chosen : '';
  }
}

/* Settings: Roles & Margin */
function fillSettings() {
  draftRoles = { ...state.global_settings.location_roles };
  renderRoleControls();
  const form = $('#settings-form');
  form.elements.margin_gb.value = state.global_settings.margin_gb;
  form.elements.wake_concurrency.value = state.global_settings.wake_concurrency ?? 1;
  form.elements.low_io_priority.checked = state.global_settings.low_io_priority !== false;
  setSettingsDirty(false);
}

function setSettingsDirty(dirty) {
  settingsDirty = dirty;
  $('#settings-dirty-pill').hidden = !dirty;
}

function renderRoleControls() {
  $('#location-roles').innerHTML = state.drives.map((d) => {
    const current = draftRoles[d.name] || 'unassigned';
    return `<div class="role-row" data-role-row="${esc(d.name)}">
      <div class="role-info">
        <strong>${esc(d.name)}</strong>
        <span>${esc(d.path)}</span>
      </div>
      <div class="segmented" role="group" aria-label="${esc('Role for ' + d.name)}" data-role="${esc(d.name)}">
        ${['cache', 'cold', 'unassigned'].map((role) => (
          `<button type="button" class="seg-btn ${current === role ? 'active' : ''}" data-role-drive="${esc(d.name)}" data-role-val="${role}">${esc(ROLE_LABELS[role])}</button>`
        )).join('')}
      </div>
    </div>`;
  }).join('');

  $$('[data-role-drive]').forEach((btn) => {
    btn.onclick = () => {
      draftRoles[btn.dataset.roleDrive] = btn.dataset.roleVal;
      setSettingsDirty(true);
      renderRoleControls();
    };
  });
}

/* Settings: Schedules */
function renderSchedules() {
  const list = state.schedules || [];
  $('#schedules').innerHTML = list.length ? list.map((s) => {
    const freqDesc = s.frequency === 'monthly'
      ? `Monthly (day ${s.day})`
      : (s.frequency === 'weekdays' ? 'Selected weekdays' : 'Daily');
    const limits = [`Max ${s.max_folders} folders`];
    if (s.max_gb) limits.push(`Max ${s.max_gb} GB`);
    const guards = [`Min age ${s.age_days}d`, `Keep ${s.margin_gb} GB free`];
    if (s.min_fill_pct) {
      guards.push(s.target_fill_pct ? `Run ≥${s.min_fill_pct}% → ${s.target_fill_pct}%` : `Run ≥${s.min_fill_pct}%`);
    }
    if (s.quiet_minutes) guards.push(`Quiet ${s.quiet_minutes}m`);
    return `<article class="schedule-card">
      <div class="schedule-top">
        <div class="schedule-title-wrap">
          <strong>${esc(s.name)}</strong>
          <span class="route-badge">${esc(formatRoute(s))}</span>
        </div>
        <label class="toggle" title="${s.enabled ? 'Disable schedule' : 'Enable schedule'}">
          <input type="checkbox" data-schedule-toggle="${esc(s.id)}" aria-label="${esc('Enable ' + s.name)}" ${s.enabled ? 'checked' : ''}>
          <span></span>
        </label>
      </div>
      <div class="schedule-meta">
        <span>${esc(freqDesc)} · ${esc(s.time)} (${esc(s.timezone)})</span>
        <span>${esc(guards.join(' · '))} · ${esc(limits.join(' · '))}</span>
      </div>
      <div class="schedule-meta">
        <span>Next run: <strong>${s.enabled ? esc(formatDate(s.next_run)) : 'Disabled'}</strong></span>
        <span>Categories: ${esc(s.categories.length ? s.categories.join(', ') : 'None')}</span>
      </div>
      <div class="schedule-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-preview="${esc(s.id)}">Preview</button>
        <button type="button" class="btn btn-secondary btn-sm" data-run="${esc(s.id)}">Run now…</button>
        <button type="button" class="btn btn-secondary btn-sm" data-edit="${esc(s.id)}">Edit</button>
        <button type="button" class="btn btn-secondary btn-sm" data-delete="${esc(s.id)}">Delete</button>
      </div>
    </article>`;
  }).join('') : '<div class="empty-state">No automated schedules yet. Add one to offload folders on a timer.</div>';

  $$('[data-schedule-toggle]').forEach((cb) => {
    cb.onchange = async () => {
      const desired = cb.checked;
      cb.disabled = true;
      try {
        await api('schedules/toggle', { id: cb.dataset.scheduleToggle, enabled: desired });
        await refresh();
      } catch (e) {
        cb.checked = !desired;
        cb.disabled = false;
        showNotice(e.message);
      }
    };
  });

  const actions = [
    ['edit', openSchedule],
    ['preview', (id) => previewSchedule(id, false)],
    ['run', (id) => previewSchedule(id, true)],
    ['delete', (id) => {
      deleteId = id;
      const found = state.schedules.find((x) => x.id === id);
      $('#delete-name').textContent = found ? found.name : id;
      $('#delete-dialog').showModal();
    }],
  ];
  for (const [attr, fn] of actions) {
    $$('[data-' + attr + ']').forEach((btn) => {
      btn.onclick = () => fn(btn.dataset[attr]);
    });
  }
}

/* Main Refresh */
async function refresh(force = false) {
  if (loading) return;
  loading = true;
  if (force) {
    $('#refresh').classList.add('is-scanning');
    $('#inventory-status').textContent = 'Scanning drives; waking disks may take a moment…';
  }
  try {
    state = await api(force ? 'scan' : 'state', force ? {} : undefined);
    $('#demo').hidden = !state.demo;
    $('#auth-status-copy').textContent = state.demo
      ? 'Running in local demo mode (no token required).'
      : 'Access token is stored in session storage for this browser tab only.';
    $('#change-token').hidden = !!state.demo;

    const statusEl = $('#inventory-status');
    const staleBanner = $('#stale-banner');
    if (state.inventory_status === 'waking') {
      statusEl.textContent = 'Scanning drives; waking disks may take a moment…';
      staleBanner.hidden = true;
    } else if (state.inventory_stale) {
      statusEl.textContent = state.inventory_updated
        ? 'Unverified · last scan ' + formatDate(state.inventory_updated)
        : 'Storage unavailable or unverified';
      $('#stale-banner-text').textContent = (state.error || 'Refresh to verify the drives.')
        + (state.inventory_updated ? ' Showing last known folders from ' + formatDate(state.inventory_updated) + '.' : ' Contents are unknown.');
      staleBanner.hidden = false;
    } else {
      statusEl.textContent = 'Checked ' + formatDate(state.inventory_updated);
      staleBanner.hidden = true;
    }

    const enabledSchedules = state.schedules.filter((s) => s.enabled);
    const nextRun = enabledSchedules
      .map((s) => s.next_run)
      .filter(Boolean)
      .sort((a, b) => new Date(a) - new Date(b))[0];
    $('#schedule-chip').classList.toggle('is-active', enabledSchedules.length > 0);
    $('#schedule-summary').textContent = enabledSchedules.length
      ? `${enabledSchedules.length} active · Next ${formatShortTime(nextRun)}`
      : (state.schedules.length ? `Auto-move off (${state.schedules.length})` : 'Auto-move off');

    const badge = $('#active-count');
    badge.textContent = state.active_jobs || '';
    badge.hidden = !state.active_jobs;

    if (state.error && !state.inventory_stale) {
      showNotice(state.error);
    }

    renderLocations();
    renderCategories();
    renderDrives();
    renderLiveQueue();
    renderFolders();
    renderSchedules();
    if (!settingsDirty) fillSettings();

    if (activeView === 'activity' && logOffset <= 50) {
      await loadLogs(true);
    }
    if (activeTaskId) {
      const moreBtn = taskMode === 'dialog' ? $('#more-events') : $('#inspector-more');
      const isOpen = taskMode === 'dialog' ? $('#task-dialog').open : activeView === 'activity';
      if (isOpen && moreBtn.hidden) {
        await loadTaskEvents();
      }
    }
    schedulePoll();
  } catch (e) {
    showNotice(e.message);
  } finally {
    loading = false;
    $('#refresh').classList.remove('is-scanning');
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  const interval = state && state.active_jobs > 0 ? 2000 : 5000;
  pollTimer = setTimeout(() => {
    const modalOpen = ['#move-dialog', '#policy-dialog', '#schedule-dialog', '#delete-dialog', '#auth-dialog']
      .some((sel) => $(sel).open);
    if (!document.hidden && !modalOpen) {
      refresh();
    } else {
      schedulePoll();
    }
  }, interval);
}

/* Locks */
async function toggleSingleLock(row, btn) {
  const desired = !row.folder_locked;
  btn.disabled = true;
  try {
    await api('lock', {
      drive: row.drive,
      category: row.category,
      name: row.name,
      locked: desired,
    });
    $('#selection-errors').hidden = true;
    showNotice(`${row.name} ${desired ? 'locked' : 'unlocked'}.`, true);
    await refresh(true);
  } catch (e) {
    btn.disabled = false;
    $('#selection-errors').textContent = `${row.name}: ${e.message}`;
    $('#selection-errors').hidden = false;
    showNotice(e.message);
  }
}

async function changeBatchLocks(locked) {
  const rows = selectedRows();
  for (const id of ['lock-selected', 'unlock-selected']) $('#' + id).disabled = true;
  try {
    const r = await api('batch/lock', {
      locked,
      items: rows.map((x) => ({ drive: x.drive, category: x.category, name: x.name })),
    });
    $('#selection-errors').hidden = !r.errors.length;
    $('#selection-errors').textContent = r.errors.map((e) => `${e.name}: ${e.error}`).join('\n');
    showNotice(
      `${r.changed.length} ${r.changed.length === 1 ? 'folder' : 'folders'} ${locked ? 'locked' : 'unlocked'}${r.errors.length ? ` · ${r.errors.length} errors` : ''}.`,
      !r.errors.length,
    );
    await refresh(true);
  } catch (e) {
    showNotice(e.message);
    renderSelection();
  }
}

/* Move & Review */
function resetReview() {
  reviewToken = null;
  $('#review-result').hidden = true;
  $('#review-result').className = 'review-box';
  $('#confirm-move').hidden = true;
  $('#review-move').hidden = false;
  $('#move-error').textContent = '';
  $('#move-error').hidden = true;
}

function openMoveDialog(rows) {
  moveRows = rows;
  resetReview();
  $('#move-title').textContent = rows.length === 1
    ? rows[0].name
    : `${rows.length} folders selected`;
  $('#move-source').innerHTML = rows.map((r) => (
    `<span class="selected-chip">${esc(r.drive + ' / ' + r.category + ' / ' + r.name)} (${esc(formatBytes(r.size))})</span>`
  )).join('');

  $('#move-category').value = '';
  const quickDest = $('#quick-target').value;
  $('#move-target').value = quickDest || '';

  const hasLocked = rows.some((r) => r.locked);
  $('#override-label').hidden = !hasLocked;
  $('#override-lock').checked = false;
  $('#move-dialog').showModal();

  // Fast-path: if destination was already chosen inline, no locked override needed,
  // and destination differs from sources, immediately run review to save a click.
  const canAutoReview = Boolean(quickDest)
    && !hasLocked
    && rows.every((r) => r.drive !== quickDest);
  if (canAutoReview) {
    runMoveReview();
  }
}

async function runMoveReview() {
  const btn = $('#review-move');
  btn.disabled = true;
  try {
    const result = await api('batch/review', {
      items: moveRows.map((r) => ({
        source: r.drive,
        category: r.category,
        name: r.name,
        destination_category: $('#move-category').value || r.category,
        target: $('#move-target').value,
        override_lock: $('#override-lock').checked,
      })),
    });
    reviewToken = result.review_token;
    const reviewBox = $('#review-result');
    reviewBox.className = result.errors.length ? 'review-box has-errors' : 'review-box';
    reviewBox.innerHTML = result.items.map((p) => (
      `<div class="preview-item">
        <strong>${esc(p.name)}</strong>
        <small>${esc(p.source + ' / ' + p.category)} &rarr; ${esc(p.target + ' / ' + p.destination_category)} · ${formatBytes(p.size)} · ${p.files} files${p.merge ? ' · Merge' : ''}${p.creates_category ? ' · Creates category' : ''}</small>
        ${p.source_branches.length ? `<small class="folder-err">Other parts remain in original category: ${p.source_branches.map((b) => esc(b.drive + ' / ' + b.category)).join(', ')}</small>` : ''}
      </div>`
    )).join('');
    reviewBox.hidden = !result.items.length;

    const errText = result.errors.map((e) => `${e.folder}: ${e.error}`).join('\n');
    $('#move-error').textContent = errText;
    $('#move-error').hidden = !errText;

    $('#confirm-move').hidden = !!result.errors.length || !reviewToken;
    btn.hidden = !result.errors.length && !!reviewToken;
  } catch (e) {
    $('#move-error').textContent = e.message;
    $('#move-error').hidden = false;
  } finally {
    btn.disabled = false;
  }
}

/* Schedule Editor */
function syncScheduleFields() {
  const freq = $('#schedule-form').elements.frequency.value;
  $('#weekdays-field').hidden = freq !== 'weekdays';
  $('#schedule-day-field').hidden = freq !== 'monthly';
}

function openSchedule(id = null) {
  scheduleId = id;
  const existing = id ? state.schedules.find((s) => s.id === id) : null;
  const s = existing || {
    name: '',
    enabled: false,
    frequency: 'daily',
    weekdays: [0, 1, 2, 3, 4, 5, 6],
    day: 1,
    time: '03:00',
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
    source: '',
    target: '',
    categories: state.categories,
    age_days: 0,
    margin_gb: state.global_settings.margin_gb,
    max_folders: 10,
    max_gb: 0,
    min_fill_pct: 0,
    target_fill_pct: 0,
    quiet_minutes: 0,
  };
  const f = $('#schedule-form');
  for (const k of ['name', 'frequency', 'day', 'time', 'timezone', 'source', 'target', 'age_days', 'margin_gb', 'max_folders', 'max_gb', 'min_fill_pct', 'target_fill_pct', 'quiet_minutes']) {
    f.elements[k].value = s[k] ?? 0;
  }
  f.elements.enabled.checked = s.enabled;
  $('#weekdays').innerHTML = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((label, i) => (
    `<label><input type="checkbox" value="${i}" ${s.weekdays.includes(i) ? 'checked' : ''}> ${label}</label>`
  )).join('');
  $('#categories').innerHTML = [...new Set([...state.categories, ...s.categories])].sort().map((c) => (
    `<label><input type="checkbox" value="${esc(c)}" ${s.categories.includes(c) ? 'checked' : ''}> ${esc(c)}</label>`
  )).join('');
  $('#schedule-title').textContent = id ? 'Edit schedule' : 'New schedule';
  $('#schedule-error').textContent = '';
  $('#schedule-error').hidden = true;
  syncScheduleFields();
  $('#schedule-dialog').showModal();
}

async function previewSchedule(id, allowRun) {
  try {
    const p = await api('preview', { id });
    policyId = id;
    policyReviewToken = p.review_token;
    const sched = state.schedules.find((s) => s.id === id);
    $('#policy-title').textContent = sched ? sched.name : 'Schedule preview';
    const summary = `<p class="modal-note" style="margin-top:0;margin-bottom:10px">${p.folders.length} eligible ${p.folders.length === 1 ? 'folder' : 'folders'} · ${formatBytes(p.total_bytes)}</p>`;
    const items = p.folders.map((r) => (
      `<div class="preview-item"><strong>${esc(r.category + '/' + r.name)}</strong><small>${esc(formatRoute(r))} · ${formatBytes(r.size)}</small></div>`
    )).join('');
    const errs = p.errors.map((r) => (
      `<p class="inline-error" style="margin-top:8px">${esc(r.folder)}: ${esc(r.error)}</p>`
    )).join('');
    const empty = !p.folders.length ? '<p class="empty-state">No eligible folders match this schedule right now.</p>' : '';
    $('#policy-preview').innerHTML = summary + items + errs + empty;
    $('#confirm-policy').hidden = !allowRun || !policyReviewToken;
    $('#policy-dialog').showModal();
  } catch (e) {
    showNotice(e.message);
  }
}

/* Activity Logs & Task Inspector */
async function cancelJob(id) {
  try {
    await api('cancel', { id });
    showNotice('Cancellation requested; remaining source files will be kept.', true);
    await refresh();
    if (activeView === 'activity') await loadLogs(true);
  } catch (e) {
    showNotice(e.message);
  }
}

function renderLogs() {
  $('#jobs').innerHTML = logRows.length ? logRows.map((t) => {
    const isSelected = activeTaskId === t.id && taskMode === 'inspector';
    const canStop = t.kind === 'move' && (t.status === 'queued' || t.status === 'running');
    return `<article class="task-item ${isSelected ? 'is-selected' : ''}" data-task-card="${esc(t.id)}">
      <div class="task-item-top">
        <span class="task-item-title">${esc(t.name)}</span>
        <span class="state ${esc(t.status)}">${esc(t.status)}</span>
      </div>
      <div class="task-item-meta">
        <span>${esc(t.kind)}</span>
        <span>${esc(formatDate(t.created))}</span>
        ${t.request.source ? `<span>${esc(formatRoute(t.request))}</span>` : ''}
      </div>
      ${t.details.error ? `<div class="task-item-err">${esc(t.details.error)}</div>` : ''}
      ${canStop ? `<div class="task-item-actions"><button type="button" class="btn btn-secondary btn-sm" data-cancel="${esc(t.id)}" ${t.details.cancel_requested ? 'disabled' : ''}>${t.details.cancel_requested ? 'Stopping…' : 'Stop job'}</button></div>` : ''}
    </article>`;
  }).join('') : '<div class="empty-state">No tasks match these filters.</div>';

  $$('[data-task-card]').forEach((card) => {
    card.onclick = (e) => {
      if (e.target.closest('button')) return;
      parentTaskStack = [];
      openTask(card.dataset.taskCard, false);
    };
  });

  $$('#jobs [data-cancel]').forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      cancelJob(btn.dataset.cancel);
    };
  });
}

async function loadLogs(reset = false) {
  if (logBusy) {
    if (reset) {
      logGeneration++;
      logPending = true;
    }
    return;
  }
  logBusy = true;
  const gen = ++logGeneration;
  try {
    const query = new URLSearchParams({
      offset: reset ? 0 : logOffset,
      search: $('#log-search').value,
      status: $('#log-status').value,
      kind: $('#log-kind').value,
    });
    const r = await api('tasks?' + query);
    if (gen !== logGeneration) return;
    logRows = reset ? r.tasks : [...logRows, ...r.tasks];
    logOffset = logRows.length;
    $('#log-count').textContent = `${r.total} ${r.total === 1 ? 'task' : 'tasks'}`;
    $('#more-logs').hidden = !r.has_more;
    renderLogs();
    if (reset && logRows.length && !activeTaskId && window.innerWidth > 1024) {
      openTask(logRows[0].id, false);
    }
  } catch (e) {
    showNotice(e.message);
  } finally {
    logBusy = false;
    if (logPending) {
      logPending = false;
      loadLogs(true);
    }
  }
}

function formatEventChips(data) {
  const entries = Object.entries(data || {}).filter(([, v]) => v !== null && v !== undefined && v !== '');
  if (!entries.length) return '';
  return '<div class="event-kv">' + entries.map(([k, v]) => {
    let display = typeof v === 'object' ? JSON.stringify(v) : String(v);
    if ((k.endsWith('_bytes') || k === 'size') && typeof v === 'number') {
      display = formatBytes(v);
    }
    return `<span class="kv-chip">${esc(k)}: ${esc(display)}</span>`;
  }).join('') + '</div>';
}

function taskContainers() {
  if (taskMode === 'dialog') {
    return {
      title: $('#task-title'),
      meta: $('#task-meta'),
      children: $('#task-children'),
      events: $('#task-events'),
      more: $('#more-events'),
    };
  }
  return {
    title: $('#inspector-title'),
    meta: $('#inspector-meta'),
    children: $('#inspector-children'),
    events: $('#inspector-events'),
    more: $('#inspector-more'),
  };
}

async function openTask(id, forceDialog = false) {
  taskMode = (forceDialog || activeView !== 'activity' || window.innerWidth <= 1024) ? 'dialog' : 'inspector';
  activeTaskId = id;
  eventSeq = 0;

  const ui = taskContainers();
  ui.events.innerHTML = '';
  ui.children.innerHTML = '';
  ui.title.textContent = 'Loading…';

  if (taskMode === 'dialog') {
    if (!$('#task-dialog').open) $('#task-dialog').showModal();
  } else {
    $('#inspector-empty').hidden = true;
    $('#inspector-body').hidden = false;
    $('#inspector-back').hidden = parentTaskStack.length === 0;
    renderLogs();
  }
  await loadTaskEvents();
}

async function loadTaskEvents() {
  if (!activeTaskId || eventBusy) return;
  eventBusy = true;
  const requested = activeTaskId;
  const ui = taskContainers();
  try {
    const r = await api('tasks/' + encodeURIComponent(activeTaskId) + '?after=' + eventSeq);
    if (requested !== activeTaskId) return;
    const t = r.task;
    ui.title.textContent = t.name;
    if (taskMode === 'inspector') {
      $('#inspector-eyebrow').textContent = t.kind.toUpperCase() + ' · ' + t.id;
    }
    ui.meta.innerHTML = `
      <div class="task-meta-row">
        <span class="state ${esc(t.status)}">${esc(t.status)}</span>
        <span>${esc(t.kind)}</span>
        <span>${esc(formatDate(t.created))}</span>
        ${t.request.source ? `<span class="route-badge">${esc(formatRoute(t.request))}</span>` : ''}
      </div>
      ${t.details.error ? `<div class="task-item-err">${esc(t.details.error)}</div>` : ''}
      <details><summary>Task parameters</summary><pre>${esc(JSON.stringify(t.request, null, 2))}</pre></details>`;

    ui.children.innerHTML = r.children.length
      ? `<h3>Included moves (${r.children.length})</h3><div class="child-list">${r.children.map((c) => (
          `<button type="button" class="child-task" data-child="${esc(c.id)}">
            <span>${esc(c.name)}</span>
            <span class="state ${esc(c.status)}">${esc(c.status)}</span>
          </button>`
        )).join('')}</div>`
      : '';
    ui.children.querySelectorAll('[data-child]').forEach((btn) => {
      btn.onclick = () => {
        parentTaskStack.push(activeTaskId);
        openTask(btn.dataset.child, taskMode === 'dialog');
      };
    });

    ui.events.insertAdjacentHTML('beforeend', r.events.map((ev) => (
      `<div class="event ${esc(ev.level)}">
        <time>${esc(formatDate(ev.created))}</time>
        <strong>${esc(ev.message)}</strong>
        ${formatEventChips(ev.data)}
      </div>`
    )).join(''));

    if (r.events.length) {
      eventSeq = r.events[r.events.length - 1].seq;
    }
    ui.more.hidden = !r.has_more;
  } catch (e) {
    showNotice(e.message);
  } finally {
    eventBusy = false;
  }
}

/* Wire Events */
$$('.tab[data-view]').forEach((btn) => {
  btn.onclick = () => setView(btn.dataset.view);
});

$('#schedule-chip').onclick = () => setView('settings', 'schedules-section');
$('#configure-tiers').onclick = () => setView('settings');
$('#refresh').onclick = () => refresh(true);
$('#stale-rescan').onclick = () => refresh(true);
$('#notice-close').onclick = () => showNotice('');

$('#theme-toggle').onclick = () => {
  applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
};
$$('[data-theme-choice]').forEach((btn) => {
  btn.onclick = () => applyTheme(btn.dataset.themeChoice);
});

$('#clear-drive-filter').onclick = () => {
  $('#filter-drive').value = '';
  renderDrives();
  renderFolders();
};

for (const id of ['search', 'filter-drive', 'filter-category', 'filter-status']) {
  $('#' + id).oninput = () => {
    if (id === 'filter-drive') renderDrives();
    renderFolders();
  };
}

$$('.sort-btn').forEach((btn) => {
  btn.onclick = () => {
    const field = btn.dataset.sort;
    if (sortField === field) {
      sortDir *= -1;
    } else {
      sortField = field;
      sortDir = (field === 'size' || field === 'age') ? -1 : 1;
    }
    renderFolders();
  };
});

$('#select-all').onchange = (e) => {
  for (const r of visibleRows) {
    e.target.checked ? selected.add(rowKey(r)) : selected.delete(rowKey(r));
  }
  renderFolders();
};

$('#clear-selection').onclick = () => {
  selected.clear();
  lastClickedIndex = null;
  $('#selection-errors').hidden = true;
  renderFolders();
};

$('#lock-selected').onclick = () => changeBatchLocks(true);
$('#unlock-selected').onclick = () => changeBatchLocks(false);
$('#move-selected').onclick = () => openMoveDialog(selectedRows());

$('#move-form').onsubmit = (e) => {
  e.preventDefault();
  runMoveReview();
};

$('#confirm-move').onclick = async () => {
  const btn = $('#confirm-move');
  btn.disabled = true;
  try {
    const r = await api('move', { review_token: reviewToken });
    $('#move-dialog').close();
    selected.clear();
    $('#selection-errors').hidden = true;
    showNotice(`Queued ${r.jobs.length} ${r.jobs.length === 1 ? 'move' : 'moves'}. Live progress is shown below.`, true);
    await refresh();
  } catch (e) {
    resetReview();
    $('#move-error').textContent = e.message;
    $('#move-error').hidden = false;
  } finally {
    btn.disabled = false;
  }
};

for (const id of ['move-category', 'move-target', 'override-lock']) {
  $('#' + id).onchange = resetReview;
}
$('#close-move').onclick = () => $('#move-dialog').close();
$('#close-move-x').onclick = () => $('#move-dialog').close();

$('#settings-form').oninput = () => setSettingsDirty(true);
$('#settings-form').onsubmit = async (e) => {
  e.preventDefault();
  try {
    await api('global-settings', {
      margin_gb: Number(e.target.elements.margin_gb.value),
      wake_concurrency: Number(e.target.elements.wake_concurrency.value),
      low_io_priority: e.target.elements.low_io_priority.checked,
      location_roles: { ...draftRoles },
    });
    setSettingsDirty(false);
    showNotice('Storage tier settings saved.', true);
    await refresh();
  } catch (err) {
    showNotice(err.message);
  }
};

$('#new-schedule').onclick = () => openSchedule();
$('#close-schedule').onclick = () => $('#schedule-dialog').close();
$('#close-schedule-x').onclick = () => $('#schedule-dialog').close();
$('#schedule-form').elements.frequency.onchange = syncScheduleFields;
$('#schedule-form').onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  const data = { id: scheduleId, enabled: f.elements.enabled.checked };
  for (const k of ['name', 'frequency', 'time', 'timezone', 'source', 'target']) {
    data[k] = f.elements[k].value;
  }
  for (const k of ['day', 'age_days', 'margin_gb', 'max_folders', 'max_gb', 'min_fill_pct', 'target_fill_pct', 'quiet_minutes']) {
    data[k] = Number(f.elements[k].value);
  }
  const checkedDays = $$('#weekdays :checked').map((x) => Number(x.value));
  data.weekdays = data.frequency === 'weekdays' ? checkedDays : (checkedDays.length ? checkedDays : [0, 1, 2, 3, 4, 5, 6]);
  data.categories = $$('#categories :checked').map((x) => x.value);
  try {
    await api('schedules/save', data);
    $('#schedule-dialog').close();
    showNotice('Schedule saved.', true);
    await refresh();
  } catch (err) {
    $('#schedule-error').textContent = err.message;
    $('#schedule-error').hidden = false;
  }
};

$('#cancel-delete').onclick = () => $('#delete-dialog').close();
$('#cancel-delete-x').onclick = () => $('#delete-dialog').close();
$('#confirm-delete').onclick = async () => {
  try {
    await api('schedules/delete', { id: deleteId });
    $('#delete-dialog').close();
    showNotice('Schedule deleted. Task history remains.', true);
    await refresh();
  } catch (e) {
    showNotice(e.message);
  }
};

$('#close-policy').onclick = () => $('#policy-dialog').close();
$('#close-policy-x').onclick = () => $('#policy-dialog').close();
$('#confirm-policy').onclick = async () => {
  const btn = $('#confirm-policy');
  btn.disabled = true;
  try {
    const p = await api('run-now', { id: policyId, review_token: policyReviewToken });
    $('#policy-dialog').close();
    showNotice(
      `Queued ${p.folders.length} ${p.folders.length === 1 ? 'move' : 'moves'}${p.errors.length ? ` · ${p.errors.length} errors recorded in Activity` : ''}.`,
      !p.errors.length,
    );
    setView('activity');
    await refresh();
  } catch (e) {
    policyReviewToken = null;
    $('#confirm-policy').hidden = true;
    showNotice(e.message);
  } finally {
    btn.disabled = false;
  }
};

let searchTimer = null;
for (const id of ['log-search', 'log-status', 'log-kind']) {
  $('#' + id).oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadLogs(true), 200);
  };
}
$('#more-logs').onclick = () => loadLogs(false);
$('#more-events').onclick = loadTaskEvents;
$('#inspector-more').onclick = loadTaskEvents;
$('#inspector-back').onclick = () => {
  const prev = parentTaskStack.pop();
  if (prev) openTask(prev, false);
};

$('#close-task').onclick = () => {
  $('#task-dialog').close();
  if (taskMode === 'dialog') activeTaskId = null;
};
$('#close-task-x').onclick = () => {
  $('#task-dialog').close();
  if (taskMode === 'dialog') activeTaskId = null;
};
$('#task-dialog').addEventListener('close', () => {
  if (taskMode === 'dialog') activeTaskId = null;
});

$('#change-token').onclick = () => {
  $('#auth-token').value = '';
  $('#auth-dialog').showModal();
};

$('#auth-form').onsubmit = async (e) => {
  e.preventDefault();
  sessionStorage.setItem('mover-token', $('#auth-token').value);
  $('#auth-token').value = '';
  $('#auth-dialog').close();
  await refresh();
};

initTheme();
refresh();
