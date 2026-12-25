'use strict';

/* ---------------------------------------------------------------------------
 * State
 * ------------------------------------------------------------------------ */

/* Browser-side sidebar preferences, kept in localStorage. Declared before
 * `state` because its initial reads happen when the state object is built. */
const COLLAPSED_GROUPS_KEY = 'chatclient.collapsedGroups';
const SORT_GROUPS_KEY = 'chatclient.sortGroupsByActivity';
const CURRENT_SESSION_KEY = 'chatclient.currentSession';

const state = {
  profiles: [],
  activeProfileId: null,
  sessions: [],          // summaries from the server
  groups: [],            // chat groups, in creation order
  assignments: {},       // session id -> group id
  collapsedGroups: loadCollapsedGroups(),
  sortGroupsByActivity: loadSortGroupsByActivity(),
  search: { query: '', hits: null, loading: false, error: null },
  selecting: false,      // sidebar multi-select mode
  selected: new Set(),   // session ids picked in that mode
  warnings: [],
  current: null,         // the open session, as the server has it
  editingProfileId: null, // profile being edited in Settings, or null
  models: [],            // model ids fetched for the open session's profile
  modelEfforts: new Map(), // model id -> thinking levels it reports, when known
  modelLists: new Map(),   // profile id -> the list the server has saved
  modelRequests: new Set(), // profile ids being loaded right now
  modelsWantedProfileId: null, // the profile the panel is showing
  modelsProfileId: null  // which profile those ids belong to
};

// Replies still arriving, keyed by session id. They keep running while you
// look at another chat.
const runs = new Map();
// Errors to show the next time a chat is opened, so a failure in a background
// reply is not lost.
const runErrors = new Map();
// Whether the message list should follow the bottom as text arrives.
let stickToBottom = true;

const pending = {};      // session fields changed in the panel, not saved yet
let saveTimer = null;
let saveChain = Promise.resolve();
let modelMenuIndex = -1; // highlighted row in the model menu

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/* An in-app confirmation dialog, instead of the browser's default confirm. */
let confirmResolve = null;

function confirmAction({ title, message, confirmLabel = 'Delete' }) {
  const dialog = $('confirm-dialog');
  if (confirmResolve) {
    const previous = confirmResolve;
    confirmResolve = null;
    if (dialog.open) dialog.close();
    previous(false);
  }
  $('confirm-title').textContent = title;
  $('confirm-message').textContent = message;
  $('confirm-ok').textContent = confirmLabel;
  dialog.showModal();
  $('confirm-cancel').focus();
  return new Promise((resolve) => {
    confirmResolve = resolve;
  });
}

function closeConfirm(result) {
  const dialog = $('confirm-dialog');
  const resolve = confirmResolve;
  confirmResolve = null;
  if (dialog.open) dialog.close();
  if (resolve) resolve(result);
}

const activeProfile = () => state.profiles.find((p) => p.id === state.activeProfileId) || null;
const profileById = (id) => state.profiles.find((p) => p.id === id) || null;
const sessionProfile = (session) => (session && profileById(session.profile_id)) || activeProfile();

/* Which groups are folded shut belongs to this browser, not the server. */
function loadCollapsedGroups() {
  try {
    return new Set(JSON.parse(localStorage.getItem(COLLAPSED_GROUPS_KEY) || '[]'));
  } catch {
    return new Set();
  }
}

function saveCollapsedGroups() {
  try {
    localStorage.setItem(COLLAPSED_GROUPS_KEY, JSON.stringify([...state.collapsedGroups]));
  } catch { /* a private window may refuse storage; folding still works for the session */ }
}

/* Whether groups are listed by newest chat activity rather than creation order. */
function loadSortGroupsByActivity() {
  try {
    return localStorage.getItem(SORT_GROUPS_KEY) === '1';
  } catch {
    return false;
  }
}

function saveSortGroupsByActivity() {
  try {
    if (state.sortGroupsByActivity) localStorage.setItem(SORT_GROUPS_KEY, '1');
    else localStorage.removeItem(SORT_GROUPS_KEY);
  } catch { /* storage may be unavailable; the choice still holds for this visit */ }
}

/* The chat that was open, so a refresh comes back to it rather than the newest.
 * Kept in sessionStorage: each tab remembers its own open chat, so opening a
 * different chat in another tab does not move this one on refresh. */
function readSavedSessionId() {
  try {
    return sessionStorage.getItem(CURRENT_SESSION_KEY);
  } catch {
    return null;
  }
}

function rememberCurrentSession() {
  try {
    if (state.current) sessionStorage.setItem(CURRENT_SESSION_KEY, state.current.id);
    else sessionStorage.removeItem(CURRENT_SESSION_KEY);
  } catch { /* storage may be unavailable; a refresh falls back to the newest chat */ }
}

/* ---------------------------------------------------------------------------
 * API
 * ------------------------------------------------------------------------ */

async function api(path, { method = 'GET', body } = {}) {
  const init = { method, headers: {} };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const response = await fetch(path, init);
  if (response.status === 204) return null;
  let data = null;
  try { data = await response.json(); } catch { /* not JSON */ }
  if (!response.ok) throw new Error(errorText(data, response.status));
  return data;
}

function errorText(data, status) {
  const detail = data && data.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg || JSON.stringify(item)).join('; ');
  return `Request failed (HTTP ${status}).`;
}

async function loadProfiles() {
  const data = await api('/api/profiles');
  state.profiles = data.profiles;
  state.activeProfileId = data.active_profile_id;
}

async function loadSessions() {
  const data = await api('/api/sessions');
  state.sessions = data.sessions;
  state.warnings = data.warnings;
}

async function loadGroups() {
  try {
    const data = await api('/api/groups');
    state.groups = data.groups || [];
    state.assignments = data.assignments || {};
  } catch {
    state.groups = state.groups || [];
    state.assignments = state.assignments || {};
  }
}

/* ---------------------------------------------------------------------------
 * Sessions
 * ------------------------------------------------------------------------ */

async function openSession(id) {
  try {
    state.current = await api(`/api/sessions/${id}`);
    rememberCurrentSession();
    expandSessionGroup(state.current.id);
    clearPending();
    hideError();
    showPendingError(id);
  } catch (err) {
    showError(err.message);
  }
  stickToBottom = true;
  renderAll();
  scrollToBottom(true);
  showCurrentInSidebar();
  // On a phone the list is a drawer: picking a chat puts it away.
  if (isNarrow()) setSidebarClosed(true);
}

async function newChat(groupId = null) {
  // A new chat starts from the one on screen: same provider, model, system
  // prompt, temperature and thinking level, but with no messages.
  const source = state.current;
  const profile = source ? sessionProfile(source) : activeProfile();
  if (!profile) {
    openSettings('Add a provider profile to start chatting.');
    return;
  }
  const body = source
    ? {
      profile_id: profile.id,
      model: source.model || profile.default_model,
      system_prompt: source.system_prompt || '',
      temperature: source.temperature ?? null,
      reasoning_effort: source.reasoning_effort ?? null
    }
    : { profile_id: profile.id, model: profile.default_model };
  try {
    state.current = await api('/api/sessions', { method: 'POST', body });
    if (groupId) {
      await api(`/api/sessions/${state.current.id}/group`, { method: 'PUT', body: { group_id: groupId } });
      state.assignments[state.current.id] = groupId;
    }
    rememberCurrentSession();
    expandSessionGroup(state.current.id);
    clearPending();
    hideError();
    await loadSessions();
  } catch (err) {
    showError(err.message);
  }
  stickToBottom = true;
  renderAll();
  scrollToBottom(true);
  showCurrentInSidebar();
  $('input').focus();
}

async function deleteSession(id) {
  const session = state.sessions.find((s) => s.id === id);
  const ok = await confirmAction({
    title: 'Delete chat?',
    message: `Delete "${session ? session.title : 'this chat'}"? This cannot be undone.`,
    confirmLabel: 'Delete chat'
  });
  if (!ok) return;
  // Stop a reply for this chat first: its text has nowhere to go once the file
  // is gone.
  const run = runs.get(id);
  if (run) {
    run.stopped = true;  // deliberate, not a broken connection
    run.controller.abort();
    try { await run.promise; } catch { /* reported by the run itself */ }
  }
  runErrors.delete(id);
  try {
    await api(`/api/sessions/${id}`, { method: 'DELETE' });
    delete state.assignments[id];
    if (state.current && state.current.id === id) {
      state.current = null;
      rememberCurrentSession();
      clearPending();
      hideError();
    }
    await loadSessions();
    if (state.search.query) await runSearch(state.search.query);
  } catch (err) {
    showError(err.message);
  }
  renderAll();
}

/* Copy a chat and open the copy: same settings and messages, new id. */

async function duplicateSession(id) {
  try {
    const copy = await api(`/api/sessions/${id}/duplicate`, { method: 'POST' });
    // The copy joins the group its source was in.
    const groupId = state.assignments[id];
    if (groupId) {
      await api(`/api/sessions/${copy.id}/group`, { method: 'PUT', body: { group_id: groupId } });
      state.assignments[copy.id] = groupId;
    }
    state.current = copy;
    rememberCurrentSession();
    expandSessionGroup(copy.id);
    clearPending();
    hideError();
    await loadSessions();
    stickToBottom = true;
    renderAll();
    scrollToBottom(true);
    showCurrentInSidebar();
    $('input').focus();
  } catch (err) {
    showError(err.message);
  }
}

/* Copy a chat up to and including one of its messages and open the copy. */
async function branchSession(upTo) {
  if (!state.current) return;
  const sourceId = state.current.id;
  try {
    const copy = await api(`/api/sessions/${sourceId}/branch`, {
      method: 'POST',
      body: { up_to: upTo }
    });
    // The branch joins the group its source was in.
    const groupId = state.assignments[sourceId];
    if (groupId) {
      await api(`/api/sessions/${copy.id}/group`, { method: 'PUT', body: { group_id: groupId } });
      state.assignments[copy.id] = groupId;
    }
    state.current = copy;
    rememberCurrentSession();
    expandSessionGroup(copy.id);
    clearPending();
    hideError();
    await loadSessions();
    stickToBottom = true;
    renderAll();
    scrollToBottom(true);
    showCurrentInSidebar();
    $('input').focus();
  } catch (err) {
    showError(err.message);
  }
}

/* ---------------------------------------------------------------------------
 * Groups
 * ------------------------------------------------------------------------ */

function toggleGroup(groupId) {
  if (state.collapsedGroups.has(groupId)) state.collapsedGroups.delete(groupId);
  else state.collapsedGroups.add(groupId);
  saveCollapsedGroups();
  renderSessions();
}

/* Make sure the section a chat lives in is unfolded, so its row is on screen. */
function expandSessionGroup(sessionId) {
  const groupId = state.assignments[sessionId];
  const known = Boolean(groupId) && state.groups.some((group) => group.id === groupId);
  const key = known ? groupId : UNGROUPED_KEY;
  if (!state.collapsedGroups.has(key)) return;
  state.collapsedGroups.delete(key);
  saveCollapsedGroups();
}

/* Scroll the sidebar list just enough that the open chat's row is visible. */
function showCurrentInSidebar() {
  const list = $('session-list');
  if (!state.current) return;
  const row = [...list.querySelectorAll('li.session, li.search-hit')]
    .find((item) => item.dataset.sessionId === state.current.id);
  if (!row) return;
  const listBox = list.getBoundingClientRect();
  const rowBox = row.getBoundingClientRect();
  const margin = 6;
  if (rowBox.top < listBox.top + margin) list.scrollTop += rowBox.top - listBox.top - margin;
  else if (rowBox.bottom > listBox.bottom - margin) list.scrollTop += rowBox.bottom - listBox.bottom + margin;
}

/* Create a group from the sidebar; when started from a chat's move menu or the
 * selection bar, the pending chat(s) join the new group. */
function startNewGroup(pending = null) {
  const pendingIds = Array.isArray(pending) ? pending : (pending ? [pending] : []);
  if ($('session-list').querySelector('.group-new input')) return;
  const item = document.createElement('li');
  item.className = 'group-new';
  const input = document.createElement('input');
  input.placeholder = 'Group name';
  input.maxLength = 80;
  input.setAttribute('aria-label', 'New group name');
  item.appendChild(input);
  $('session-list').prepend(item);
  input.focus();

  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const value = input.value.trim();
    item.remove();
    if (!save || !value) return;
    const before = new Set(state.groups.map((group) => group.id));
    try {
      await api('/api/groups', { method: 'POST', body: { name: value } });
      await loadGroups();
      if (pendingIds.length) {
        const created = state.groups.find((group) => !before.has(group.id));
        if (created) await assignSelected(pendingIds, created.id, { keepSelection: true });
      }
      if (state.selecting && pendingIds.length) exitSelection();
      else renderAll();
    } catch (err) {
      showError(err.message);
    }
  };
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') finish(true);
    if (event.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
}

/* ---------------------------------------------------------------------------
 * Selecting several chats at once
 * ------------------------------------------------------------------------ */

function syncSelectModeButton() {
  const button = $('select-mode');
  button.textContent = state.selecting ? '✓' : '☑';
  button.title = state.selecting ? 'Finish selecting' : 'Select chats';
  button.setAttribute('aria-label', state.selecting ? 'Finish selecting' : 'Select chats');
  button.setAttribute('aria-pressed', String(state.selecting));
}

function setSelecting(on) {
  closeMoveMenu();
  state.selecting = on;
  state.selected = new Set();
  syncSelectModeButton();
  renderAll();
}

function exitSelection() {
  state.selecting = false;
  state.selected = new Set();
  syncSelectModeButton();
  renderAll();
}

function toggleSelect(sessionId) {
  if (state.selected.has(sessionId)) state.selected.delete(sessionId);
  else state.selected.add(sessionId);
  renderSessions();
}

/* The bar's group picker: apply the choice and leave selection mode. */
function updateSelectionBar() {
  const bar = $('selection-bar');
  bar.hidden = !state.selecting;
  if (!state.selecting) return;
  const count = state.selected.size;
  $('selection-count').textContent = count === 1 ? '1 selected' : `${count} selected`;

  const select = $('selection-group');
  select.textContent = '';
  // Shown as the closed select's hint, but not offered as a choice.
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Move to…';
  placeholder.disabled = true;
  placeholder.hidden = true;
  select.appendChild(placeholder);
  const add = (value, label) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = label;
    select.appendChild(option);
  };
  add('__none__', 'No group');
  for (const group of state.groups) add(group.id, group.name);
  add('__new__', 'New group…');
  select.value = '';
  select.disabled = count === 0;
  $('selection-delete').disabled = count === 0;
  $('selection-cancel').disabled = false;
}

async function assignSelected(ids, groupId, { keepSelection = false } = {}) {
  try {
    await api('/api/sessions/bulk/group', { method: 'POST', body: { ids, group_id: groupId } });
    for (const id of ids) {
      if (groupId) state.assignments[id] = groupId;
      else delete state.assignments[id];
    }
    if (!keepSelection) exitSelection();
    else renderSessions();
  } catch (err) {
    showError(err.message);
  }
}

function onSelectionGroupChange() {
  const value = $('selection-group').value;
  if (!value) return;
  const ids = [...state.selected];
  if (!ids.length) return;
  if (value === '__new__') {
    $('selection-group').value = '';
    startNewGroup(ids);
    return;
  }
  assignSelected(ids, value === '__none__' ? null : value);
}

async function deleteSelected() {
  const ids = [...state.selected];
  if (!ids.length) return;
  const label = ids.length === 1 ? 'this chat' : `${ids.length} chats`;
  const ok = await confirmAction({
    title: ids.length === 1 ? 'Delete chat?' : `Delete ${ids.length} chats?`,
    message: `Delete ${label}? This cannot be undone.`,
    confirmLabel: 'Delete'
  });
  if (!ok) return;
  // Stop any reply that is still arriving in the selected chats first.
  for (const id of ids) {
    const run = runs.get(id);
    if (run) {
      run.stopped = true;
      run.controller.abort();
      try { await run.promise; } catch { /* reported by the run itself */ }
    }
  }
  try {
    await api('/api/sessions/bulk/delete', { method: 'POST', body: { ids } });
    for (const id of ids) {
      delete state.assignments[id];
      runErrors.delete(id);
      if (state.current && state.current.id === id) {
        state.current = null;
        rememberCurrentSession();
        clearPending();
        hideError();
      }
    }
    await loadSessions();
    if (state.search.query) await runSearch(state.search.query);
  } catch (err) {
    showError(err.message);
  }
  exitSelection();
}

/* ---------------------------------------------------------------------------
 * Dragging a chat onto a group
 * ------------------------------------------------------------------------ */

let draggedSessionId = null;

function clearDropTargets(keep = null) {
  for (const group of $('session-list').querySelectorAll('.group.drop-target')) {
    if (group !== keep) group.classList.remove('drop-target');
  }
}

function stopDragging() {
  for (const row of $('session-list').querySelectorAll('.session.dragging')) row.classList.remove('dragging');
  clearDropTargets();
}

function onSessionDragStart(event) {
  if (state.selecting) return;
  const row = event.target.closest('li.session');
  if (!row) return;
  draggedSessionId = row.dataset.sessionId;
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', draggedSessionId);
  }
  row.classList.add('dragging');
}

function onSessionDragEnd() {
  draggedSessionId = null;
  stopDragging();
}

function onSessionDragOver(event) {
  if (!draggedSessionId) return;
  const group = event.target.closest('.group');
  if (!group) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
  clearDropTargets(group);
  group.classList.add('drop-target');
}

function onSessionDrop(event) {
  if (!draggedSessionId) return;
  const group = event.target.closest('.group');
  if (!group) return;
  event.preventDefault();
  const sessionId = draggedSessionId;
  draggedSessionId = null;
  stopDragging();
  const targetGroupId = group.dataset.groupId || null;
  if ((state.assignments[sessionId] || null) === targetGroupId) return;
  assignSession(sessionId, targetGroupId);
}

/* ---------------------------------------------------------------------------
 * Dragging group headers to reorder them
 * ------------------------------------------------------------------------ */

/* Only the manual order can be dragged; when groups are sorted by latest
 * activity the order is computed, so dragging is off (and the saved manual
 * order comes back when that sort is turned off again). */

let draggedGroupId = null;

function canReorderGroups() {
  return !state.sortGroupsByActivity && !state.selecting && !state.search.query;
}

function clearGroupDropTargets() {
  for (const group of $('session-list').querySelectorAll('.group.drop-before, .group.drop-after')) {
    group.classList.remove('drop-before', 'drop-after');
  }
}

function stopGroupDragging() {
  for (const group of $('session-list').querySelectorAll('.group.dragging')) group.classList.remove('dragging');
  clearGroupDropTargets();
}

function onGroupDragStart(event) {
  if (!canReorderGroups()) return;
  const toggle = event.target.closest('.group-toggle');
  if (!toggle) return;
  const group = toggle.closest('.group');
  if (!group || !group.dataset.groupId) return;
  draggedGroupId = group.dataset.groupId;
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', draggedGroupId);
  }
  group.classList.add('dragging');
}

function onGroupDragEnd() {
  draggedGroupId = null;
  stopGroupDragging();
}

/* A real group takes before/after based on its header's midpoint; the
 * Ungrouped section means "after every group". */
function groupDropSpot(event, target) {
  if (!target.dataset.groupId) return 'end';
  const head = target.querySelector('.group-head');
  if (!head) return 'end';
  const rect = head.getBoundingClientRect();
  return event.clientY > rect.top + rect.height / 2 ? 'after' : 'before';
}

function onGroupDragOver(event) {
  if (!draggedGroupId) return;
  const target = event.target.closest('li.group');
  if (!target) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
  clearGroupDropTargets();
  if (target.dataset.groupId === draggedGroupId) return;
  const spot = groupDropSpot(event, target);
  if (spot === 'end') target.classList.add('drop-before');
  else target.classList.add(spot === 'after' ? 'drop-after' : 'drop-before');
}

function onGroupDrop(event) {
  if (!draggedGroupId) return;
  const target = event.target.closest('li.group');
  if (!target) return;
  event.preventDefault();
  const movedId = draggedGroupId;
  draggedGroupId = null;
  stopGroupDragging();
  const targetId = target.dataset.groupId;
  if (targetId === movedId) return;
  const order = state.groups.map((group) => group.id).filter((id) => id !== movedId);
  if (!targetId) {
    order.push(movedId);
  } else {
    const spot = groupDropSpot(event, target);
    const index = order.indexOf(targetId);
    if (index === -1) return;
    order.splice(spot === 'after' ? index + 1 : index, 0, movedId);
  }
  const current = state.groups.map((group) => group.id);
  if (order.join('\u0000') === current.join('\u0000')) return;
  reorderGroups(order);
}

async function reorderGroups(ids) {
  try {
    const data = await api('/api/groups/order', { method: 'PUT', body: { ids } });
    state.groups = data.groups;
    state.assignments = data.assignments;
    renderSessions();
  } catch (err) {
    showError(err.message);
  }
}

/* ---------------------------------------------------------------------------
 * Sidebar width
 * ------------------------------------------------------------------------ */

const COMPACT_SIDEBAR_WIDTH = 250;

function applySidebarWidth(pixels) {
  const width = Math.max(200, Math.min(420, Math.round(pixels)));
  $('app').style.setProperty('--sidebar-width', `${width}px`);
  // Below this width the header tightens its paddings/icons so "New chat"
  // keeps its label on one line.
  $('app').classList.toggle('sidebar-compact', width < COMPACT_SIDEBAR_WIDTH);
  return width;
}

function loadSidebarWidth() {
  const saved = Number(window.localStorage.getItem('chatclient.sidebarWidth'));
  if (Number.isFinite(saved) && saved >= 200 && saved <= 420) applySidebarWidth(saved);
}

function startSidebarResize(event) {
  if (isNarrow() || event.button !== 0) return;
  const resizer = $('sidebar-resizer');
  resizer.classList.add('dragging');
  document.body.classList.add('resizing');
  // A chat row starting a native drag would cancel the pointer mid-resize.
  const blockDrag = (dragEvent) => dragEvent.preventDefault();
  window.addEventListener('dragstart', blockDrag, true);
  let width = $('sidebar').getBoundingClientRect().width;
  const onMove = (move) => { width = applySidebarWidth(move.clientX); };
  const onEnd = () => {
    resizer.classList.remove('dragging');
    document.body.classList.remove('resizing');
    window.localStorage.setItem('chatclient.sidebarWidth', String(width));
    window.removeEventListener('dragstart', blockDrag, true);
    window.removeEventListener('pointermove', onMove);
    window.removeEventListener('pointerup', onEnd);
    window.removeEventListener('pointercancel', onEnd);
  };
  window.addEventListener('pointermove', onMove);
  window.addEventListener('pointerup', onEnd);
  window.addEventListener('pointercancel', onEnd);
}

function resetSidebarWidth() {
  window.localStorage.removeItem('chatclient.sidebarWidth');
  $('app').style.removeProperty('--sidebar-width');
}

async function renameGroup(group, toggleEl) {
  if ($('session-list').querySelector('.group-rename-input')) return;
  const input = document.createElement('input');
  input.className = 'group-rename-input';
  input.maxLength = 80;
  input.value = group.name;
  input.setAttribute('aria-label', `Rename group ${group.name}`);
  toggleEl.replaceWith(input);
  input.focus();
  input.select();

  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const value = input.value.trim();
    if (input.isConnected) input.replaceWith(toggleEl);
    if (save && value && value !== group.name) {
      try {
        await api(`/api/groups/${group.id}`, { method: 'PATCH', body: { name: value } });
        await loadGroups();
      } catch (err) {
        showError(err.message);
      }
    }
    renderAll();
  };
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') finish(true);
    if (event.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
}

async function deleteGroup(group) {
  const count = state.sessions.filter((session) => state.assignments[session.id] === group.id).length;
  const note = count ? ` Its ${count} chat${count > 1 ? 's' : ''} become ungrouped.` : '';
  const ok = await confirmAction({
    title: 'Delete group?',
    message: `Delete the group "${group.name}"?${note}`,
    confirmLabel: 'Delete group'
  });
  if (!ok) return;
  try {
    await api(`/api/groups/${group.id}`, { method: 'DELETE' });
    state.collapsedGroups.delete(group.id);
    saveCollapsedGroups();
    await loadGroups();
    renderAll();
  } catch (err) {
    showError(err.message);
  }
}

async function assignSession(sessionId, groupId) {
  closeMoveMenu();
  try {
    await api(`/api/sessions/${sessionId}/group`, {
      method: 'PUT',
      body: { group_id: groupId }
    });
    if (groupId) state.assignments[sessionId] = groupId;
    else delete state.assignments[sessionId];
    renderSessions();
  } catch (err) {
    showError(err.message);
  }
}

/* The per-chat menu (⋯): rename, duplicate, move between groups, delete.
 * It opens under the row and is the only place a chat's group is set here. */

let moveMenu = null;
let moveMenuTrigger = null;
let submenuCloseTimer = null;

function cancelSubmenuClose() {
  if (submenuCloseTimer) {
    clearTimeout(submenuCloseTimer);
    submenuCloseTimer = null;
  }
}

function closeMoveMenu() {
  cancelSubmenuClose();
  if (!moveMenu) return;
  moveMenu.remove();
  moveMenu = null;
  if (moveMenuTrigger) {
    moveMenuTrigger.setAttribute('aria-expanded', 'false');
    moveMenuTrigger = null;
  }
  document.removeEventListener('click', closeMoveMenuOnOutside, true);
  document.removeEventListener('keydown', closeMoveMenuOnEscape, true);
  document.removeEventListener('scroll', closeMoveMenuOnScroll, true);
  window.removeEventListener('resize', closeMoveMenu);
}

function closeMoveMenuOnOutside(event) {
  if (!moveMenu || moveMenu.contains(event.target)) return;
  // The ⋯ button toggles its own menu; let its click handler decide.
  if (moveMenuTrigger && event.target.closest('.session-more') === moveMenuTrigger) return;
  closeMoveMenu();
}

function closeMoveMenuOnScroll(event) {
  if (moveMenu && moveMenu.contains(event.target)) return;
  closeMoveMenu();
}

function closeMoveMenuOnEscape(event) {
  if (event.key === 'Escape') closeMoveMenu();
}

const ROW_MENU_WIDTH = 176;

function positionMoveMenu(menu, row) {
  // Anchor under/over the row, with the menu's right edge lined up with the ⋯
  // button so it sits directly above or below that button.
  const rowBox = row.getBoundingClientRect();
  const button = row.querySelector('.session-more');
  const buttonBox = (button || row).getBoundingClientRect();
  const gap = 2;
  const edge = 8;
  const width = Math.min(ROW_MENU_WIDTH, window.innerWidth - edge * 2);
  menu.style.width = `${width}px`;
  menu.style.left = `${Math.max(edge, Math.min(buttonBox.right - width, window.innerWidth - width - edge))}px`;
  const menuBox = menu.getBoundingClientRect();
  let top = rowBox.bottom + gap;
  if (top + menuBox.height > window.innerHeight - edge && rowBox.top - gap - menuBox.height >= edge) {
    top = rowBox.top - gap - menuBox.height;
  }
  menu.style.top = `${Math.max(edge, Math.min(top, window.innerHeight - menuBox.height - edge))}px`;
}

/* The group submenu opens to the right of its menu; if that would run off the
 * screen it flips to the left, and it is always clamped vertically. */
function positionMoveSubmenu(menu, submenu, trigger) {
  const edge = 8;
  const gap = 2;
  const width = Math.min(ROW_MENU_WIDTH, window.innerWidth - edge * 2);
  submenu.style.width = `${width}px`;
  const submenuBox = submenu.getBoundingClientRect();
  const menuBox = menu.getBoundingClientRect();
  const triggerBox = trigger.getBoundingClientRect();
  let left = menuBox.right + gap;
  if (left + width > window.innerWidth - edge) {
    const otherSide = menuBox.left - gap - width;
    left = otherSide >= edge ? otherSide : Math.max(edge, window.innerWidth - width - edge);
  }
  let top = triggerBox.top;
  if (top + submenuBox.height > window.innerHeight - edge) {
    top = Math.max(edge, window.innerHeight - submenuBox.height - edge);
  }
  submenu.style.left = `${left}px`;
  submenu.style.top = `${top}px`;
}

function openMoveMenu(sessionId, row) {
  closeMoveMenu();
  const menu = document.createElement('div');
  menu.className = 'move-menu';
  menu.setAttribute('role', 'menu');

  const addAction = (label, action, extraClass = '') => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'move-item' + (extraClass ? ` ${extraClass}` : '');
    button.setAttribute('role', 'menuitem');
    button.textContent = label;
    button.addEventListener('click', () => {
      closeMoveMenu();
      action();
    });
    menu.appendChild(button);
  };

  const separator = () => {
    const line = document.createElement('div');
    line.className = 'move-separator';
    menu.appendChild(line);
  };

  addAction('Rename', () => renameSession(sessionId, row.querySelector('.session-open')));
  addAction('Duplicate', () => duplicateSession(sessionId));
  separator();

  // "Move to group" opens a submenu to the right rather than growing this menu.
  const groupToggle = document.createElement('button');
  groupToggle.type = 'button';
  groupToggle.className = 'move-item move-group-toggle';
  groupToggle.setAttribute('role', 'menuitem');
  groupToggle.setAttribute('aria-haspopup', 'menu');
  groupToggle.setAttribute('aria-expanded', 'false');
  const toggleLabel = document.createElement('span');
  toggleLabel.textContent = 'Move to group';
  const toggleCaret = document.createElement('span');
  toggleCaret.className = 'move-caret';
  toggleCaret.setAttribute('aria-hidden', 'true');
  toggleCaret.textContent = '▸';
  groupToggle.append(toggleLabel, toggleCaret);

  const submenu = document.createElement('div');
  submenu.className = 'move-submenu';
  submenu.setAttribute('role', 'menu');
  submenu.setAttribute('aria-label', 'Move to group');
  submenu.hidden = true;

  menu.append(groupToggle, submenu);

  const addItem = (label, current, action) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'move-item' + (current ? ' current' : '');
    button.setAttribute('role', 'menuitemradio');
    button.setAttribute('aria-checked', String(current));
    button.textContent = label;
    button.addEventListener('click', action);
    submenu.appendChild(button);
  };

  const current = state.assignments[sessionId];
  addItem('No group', !current, () => assignSession(sessionId, null));
  for (const group of state.groups) {
    addItem(group.name, current === group.id, () => assignSession(sessionId, group.id));
  }
  addItem('New group…', false, () => {
    closeMoveMenu();
    startNewGroup(sessionId);
  });

  const openSubmenu = () => {
    cancelSubmenuClose();
    if (!submenu.hidden) return;
    submenu.hidden = false;
    groupToggle.setAttribute('aria-expanded', 'true');
    toggleCaret.textContent = '▾';
    positionMoveSubmenu(menu, submenu, groupToggle);
  };
  const closeSubmenu = () => {
    cancelSubmenuClose();
    if (submenu.hidden) return;
    submenu.hidden = true;
    groupToggle.setAttribute('aria-expanded', 'false');
    toggleCaret.textContent = '▸';
  };
  // Leaving the submenu or its trigger (to the left, below, anywhere) folds it
  // after a short grace period. That lets the pointer cross the small gap
  // between the "Move to group" item and the submenu without it vanishing.
  const scheduleSubmenuClose = () => {
    cancelSubmenuClose();
    submenuCloseTimer = setTimeout(closeSubmenu, 160);
  };

  groupToggle.addEventListener('mouseenter', openSubmenu);
  groupToggle.addEventListener('mouseleave', (event) => {
    if (event.relatedTarget && submenu.contains(event.relatedTarget)) return;
    scheduleSubmenuClose();
  });
  submenu.addEventListener('mouseenter', cancelSubmenuClose);
  submenu.addEventListener('mouseleave', (event) => {
    if (event.relatedTarget && groupToggle.contains(event.relatedTarget)) return;
    scheduleSubmenuClose();
  });
  menu.addEventListener('mouseleave', (event) => {
    if (event.relatedTarget && submenu.contains(event.relatedTarget)) return;
    scheduleSubmenuClose();
  });
  groupToggle.addEventListener('click', () => {
    if (submenu.hidden) openSubmenu();
    else closeSubmenu();
  });
  for (const child of menu.children) {
    if (child !== groupToggle && child.classList.contains('move-item')) {
      child.addEventListener('mouseenter', closeSubmenu);
    }
  }

  separator();
  addAction('Delete', () => deleteSession(sessionId), 'danger');

  row.appendChild(menu);
  moveMenu = menu;
  const trigger = row.querySelector('.session-more');
  if (trigger) {
    moveMenuTrigger = trigger;
    trigger.setAttribute('aria-expanded', 'true');
  }
  positionMoveMenu(menu, row);

  document.addEventListener('click', closeMoveMenuOnOutside, true);
  document.addEventListener('keydown', closeMoveMenuOnEscape, true);
  document.addEventListener('scroll', closeMoveMenuOnScroll, true);
  window.addEventListener('resize', closeMoveMenu);
}

function startRename() {
  const title = $('chat-title');
  if (!state.current || title.tagName === 'INPUT') return;
  const input = document.createElement('input');
  input.className = 'title-input';
  input.maxLength = 200;
  input.value = state.current.title;
  title.replaceWith(input);
  input.focus();
  input.select();

  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const value = input.value.trim();
    input.replaceWith(title);
    if (save && value && value !== state.current.title) {
      try {
        state.current = await api(`/api/sessions/${state.current.id}`, { method: 'PATCH', body: { title: value } });
        await loadSessions();
      } catch (err) {
        showError(err.message);
      }
    }
    renderAll();
  };
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') finish(true);
    if (event.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
}

/* Renaming from the sidebar: edit the title in place, whichever chat it is.
 * The field replaces the row's open button rather than sitting inside it, so
 * clicking into it cannot open the chat. */

async function renameSession(sessionId, openButton) {
  const summary = state.sessions.find((session) => session.id === sessionId);
  if (!summary || $('session-list').querySelector('.session-rename-input')) return;
  const input = document.createElement('input');
  input.className = 'session-rename-input';
  input.maxLength = 200;
  input.value = summary.title;
  input.setAttribute('aria-label', `Rename ${summary.title}`);
  openButton.replaceWith(input);
  input.focus();
  input.select();

  let finished = false;
  const finish = async (save) => {
    if (finished) return;
    finished = true;
    const value = input.value.trim();
    if (input.isConnected) input.replaceWith(openButton);
    if (save && value && value !== summary.title) {
      try {
        const updated = await api(`/api/sessions/${sessionId}`, { method: 'PATCH', body: { title: value } });
        if (state.current && state.current.id === sessionId) state.current = updated;
        await loadSessions();
      } catch (err) {
        showError(err.message);
      }
    }
    renderAll();
  };
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') finish(true);
    if (event.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
}

/* ---------------------------------------------------------------------------
 * Session panel: edits are saved as they are made
 * ------------------------------------------------------------------------ */

function queuePatch(field, value, debounce = 0) {
  pending[field] = value;
  clearTimeout(saveTimer);
  if (debounce > 0) saveTimer = setTimeout(flushPanel, debounce);
  else flushPanel();
}

function clearPending() {
  clearTimeout(saveTimer);
  saveTimer = null;
  for (const key of Object.keys(pending)) delete pending[key];
}

function flushPanel() {
  clearTimeout(saveTimer);
  saveTimer = null;
  const fields = { ...pending };
  for (const key of Object.keys(fields)) delete pending[key];
  if (!state.current || Object.keys(fields).length === 0) return saveChain;
  const id = state.current.id;
  // PATCHes run one after another so they reach the server in order.
  saveChain = saveChain.then(async () => {
    if (!state.current || state.current.id !== id) return;
    try {
      state.current = await api(`/api/sessions/${id}`, { method: 'PATCH', body: fields });
    } catch (err) {
      showError(err.message);
    }
  });
  return saveChain;
}

function onProfileChange() {
  const id = $('session-profile').value || null;
  const profile = id ? profileById(id) : activeProfile();
  // The PATCH below is asynchronous; update the session now so the model list
  // loaded for the new profile is not the previous profile's list.
  if (state.current) state.current.profile_id = id;
  if (profile) $('session-model').value = profile.default_model;
  clearModels();
  $('models-status').textContent = '';
  ensureModels(id || (profile ? profile.id : null));
  queuePatch('profile_id', id);
  queuePatch('model', $('session-model').value.trim());
}

/* The model field is a combobox: a text field for free entry plus a list of
 * the models the provider reports. Fetch fills the list and opens it. */

function modelMenu() {
  return $('model-menu');
}

function modelOptions() {
  return [...modelMenu().querySelectorAll('.combo-option')];
}

function isModelMenuOpen() {
  return !modelMenu().hidden;
}

function clearModels() {
  state.models = [];
  state.modelEfforts = new Map();
  state.modelsProfileId = null;
  closeModelMenu();
  renderThinkingOptions();
}

/* Model lists are saved by the server, so opening a chat reuses the last list
 * instead of asking the provider every time. Fetch refreshes it. */

function formatWhen(iso) {
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return 'earlier';
  return when.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function applyModelList(profileId, entry) {
  state.models = entry.models.map((model) => model.id);
  state.modelEfforts = new Map(entry.models.map((model) => [model.id, model.reasoning_efforts ?? null]));
  state.modelsProfileId = profileId;
  renderThinkingOptions();
}

function rememberModelList(profileId, data) {
  const entry = {
    models: data.models,
    fetchedAt: data.fetched_at,
    warning: data.warning || null
  };
  state.modelLists.set(profileId, entry);
  return entry;
}

function ensureModels(profileId = null) {
  const profile = profileId ? profileById(profileId) : sessionProfile(state.current);
  // Remember which profile the panel is waiting for: a slow answer for a
  // profile the user has left must not be applied on top of another one.
  state.modelsWantedProfileId = profile ? profile.id : null;
  if (!profile) return;
  if (state.modelsProfileId === profile.id) return;
  const known = state.modelLists.get(profile.id);
  if (known) {
    applyModelList(profile.id, known);
    return;
  }
  if (state.modelRequests.has(profile.id)) return;
  state.modelRequests.add(profile.id);
  api(`/api/profiles/${profile.id}/models`)
    .then((data) => {
      const entry = rememberModelList(profile.id, data);
      if (state.modelsWantedProfileId !== profile.id) return;
      applyModelList(profile.id, entry);
      if (data.cached && !$('models-status').textContent) {
        $('models-status').textContent = `Saved list from ${formatWhen(data.fetched_at)} — Fetch to refresh.`;
      }
    })
    .catch(() => { /* offline with no saved list: Fetch will explain */ })
    .finally(() => state.modelRequests.delete(profile.id));
}

function openModelMenu(filter = '') {
  const menu = modelMenu();
  const query = filter.trim().toLowerCase();
  const matches = state.models.filter((id) => !query || id.toLowerCase().includes(query));
  menu.textContent = '';
  modelMenuIndex = -1;
  if (!matches.length) {
    closeModelMenu();
    return;
  }
  const current = $('session-model').value.trim();
  matches.forEach((id, index) => {
    const option = document.createElement('li');
    option.className = 'combo-option';
    option.id = `model-option-${index}`;
    option.setAttribute('role', 'option');
    option.dataset.value = id;
    option.classList.toggle('selected', id === current);
    option.textContent = id;
    // mousedown, not click: preventDefault keeps focus in the field, so the
    // blur handler cannot close the menu before the choice lands.
    option.addEventListener('mousedown', (event) => {
      event.preventDefault();
      chooseModel(id);
    });
    menu.appendChild(option);
  });
  menu.hidden = false;
  $('session-model').setAttribute('aria-expanded', 'true');
  const selected = matches.indexOf(current);
  if (selected >= 0) setModelHighlight(selected);
}

function closeModelMenu() {
  const menu = modelMenu();
  if (menu.hidden) return;
  menu.hidden = true;
  menu.textContent = '';
  modelMenuIndex = -1;
  $('session-model').setAttribute('aria-expanded', 'false');
  $('session-model').removeAttribute('aria-activedescendant');
}

function setModelHighlight(index) {
  const items = modelOptions();
  modelMenuIndex = index;
  const input = $('session-model');
  items.forEach((item, position) => {
    const active = position === index;
    item.classList.toggle('active', active);
    item.setAttribute('aria-selected', String(active));
  });
  if (index >= 0 && items[index]) {
    input.setAttribute('aria-activedescendant', items[index].id);
    items[index].scrollIntoView?.({ block: 'nearest' });
  } else {
    input.removeAttribute('aria-activedescendant');
  }
}

function chooseModel(id) {
  $('session-model').value = id;
  closeModelMenu();
  queuePatch('model', id);
  renderThinkingOptions();
}

function commitModelField() {
  // Free text is saved when the field loses focus; a choice from the list is
  // already saved, so the value then matches and nothing is sent.
  const value = $('session-model').value.trim();
  renderThinkingOptions();
  if (!state.current || value === state.current.model) return;
  queuePatch('model', value);
}

/* Thinking levels. The provider's model list may say which levels a model
 * supports (capabilities.reasoning.effort); Fetch records that, and the list
 * then offers only those. Unknown means all seven. */

const THINKING_LEVELS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'];
const THINKING_LABELS = {
  none: 'None', minimal: 'Minimal', low: 'Low', medium: 'Medium',
  high: 'High', xhigh: 'Xhigh', max: 'Max'
};

function modelReasoningEfforts() {
  return state.modelEfforts.get($('session-model').value.trim()) ?? null;
}

function addOption(select, label, value) {
  const option = document.createElement('option');
  option.value = value;
  option.textContent = label;
  select.appendChild(option);
}

function renderThinkingOptions() {
  const select = $('session-thinking');
  const supported = modelReasoningEfforts();
  const value = select.value;
  let levels;
  if (supported === null) {
    levels = [...THINKING_LEVELS];
  } else if (supported.length === 0) {
    // The model reports no levels: keep only what is already saved.
    levels = value ? [value] : [];
  } else {
    levels = THINKING_LEVELS.filter((level) => supported.includes(level));
  }
  // Never hide the saved value, even if the model no longer lists it.
  if (value && !levels.includes(value)) levels.push(value);

  select.textContent = '';
  addOption(select, 'Default', '');
  for (const level of levels) addOption(select, THINKING_LABELS[level] || level, level);
  select.value = value;
}

async function fetchModels() {
  const status = $('models-status');
  const profile = sessionProfile(state.current);
  if (!profile) {
    status.textContent = 'Add a provider profile in Settings first.';
    return;
  }
  status.textContent = 'Loading…';
  try {
    // Ask the provider again; the server keeps the answer for next time.
    const data = await api(`/api/profiles/${profile.id}/models?refresh=1`);
    const entry = rememberModelList(profile.id, data);
    applyModelList(profile.id, entry);
    if (!state.models.length) {
      closeModelMenu();
      status.textContent = 'The provider returned no models.';
      return;
    }
    if (data.warning) {
      // The provider could not be reached: the saved list is still usable.
      status.textContent = `${data.warning} Using the saved list from ${formatWhen(data.fetched_at)}.`;
    } else {
      const withLevels = data.models.filter((model) => model.reasoning_efforts?.length).length;
      status.textContent = withLevels
        ? `${state.models.length} models available; thinking levels follow the chosen model.`
        : `${state.models.length} models available — pick one below.`;
    }
    $('session-model').focus();
    openModelMenu();
  } catch (err) {
    closeModelMenu();
    status.textContent = err.message;
  }
}

function onModelFieldFocus() {
  if (state.models.length) openModelMenu();
}

function onModelFieldClick() {
  // Clicking the field selects its current model name, so typing replaces it.
  // Focus alone is not enough: after a choice the field keeps focus, so a
  // second click would not fire another focus event.
  $('session-model').select();
  if (state.models.length && !isModelMenuOpen()) openModelMenu();
}

function onModelFieldInput() {
  if (!state.models.length) return;
  openModelMenu($('session-model').value);
}

function onModelFieldKeydown(event) {
  if (event.key === 'Escape') {
    closeModelMenu();
    return;
  }
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    if (!state.models.length) return;
    event.preventDefault();
    if (!isModelMenuOpen()) {
      openModelMenu();
      return;
    }
    const items = modelOptions();
    if (!items.length) return;
    const step = event.key === 'ArrowDown' ? 1 : -1;
    const next =
      modelMenuIndex < 0
        ? step > 0
          ? 0
          : items.length - 1
        : (modelMenuIndex + step + items.length) % items.length;
    setModelHighlight(next);
    return;
  }
  if (event.key === 'Enter') {
    const items = modelOptions();
    if (isModelMenuOpen() && modelMenuIndex >= 0 && items[modelMenuIndex]) {
      event.preventDefault();
      chooseModel(items[modelMenuIndex].dataset.value);
      return;
    }
    closeModelMenu();
  }
}

/* ---------------------------------------------------------------------------
 * Chat
 * ------------------------------------------------------------------------ */

async function send({ retry = false } = {}) {
  const session = state.current;
  if (!session || runs.has(session.id)) return;
  const input = $('input');
  const content = input.value;
  if (!retry && !content.trim()) {
    // A trailing user message with no reply yet — such as a chat branched at
    // a user message — can be sent again as-is. Pressing Send on the empty
    // box asks for its answer without appending a second copy of the question.
    const last = session.messages.length ? session.messages[session.messages.length - 1] : null;
    if (!last || last.role !== 'user') return;
    retry = true;
    if (content) {
      input.value = '';
      autoGrow(input);
    }
  }

  await flushPanel();
  if (!state.current || state.current.id !== session.id || runs.has(session.id)) return;
  hideError();
  runErrors.delete(session.id);

  if (!retry) {
    input.value = '';
    autoGrow(input);
    session.messages.push({ role: 'user', content, created_at: new Date().toISOString(), model: null });
  }

  const run = {
    sessionId: session.id,
    controller: new AbortController(),
    text: '',
    reasoning: '',
    error: null,
    aborted: false,
    stopped: false,     // the reader pressed Stop (or deleted the chat)
    done: false,        // the server reported a completed reply
    textStarted: false, // the answer has begun; the thinking folds once here
    reasoningOpen: null, // null until the reader opens or closes the thinking
    retry,
    content,
    bubble: null,       // the live bubble, while this chat is on screen
    renderQueued: false,
    promise: null
  };
  runs.set(session.id, run);
  // Sending a message means the reader wants to see the reply.
  stickToBottom = true;
  renderMessages();
  updateComposer();
  renderSessions();

  run.promise = pumpRun(run);
}

/* Reads one reply to the end, whatever chat is on screen meanwhile. */

async function pumpRun(run) {
  const { sessionId } = run;
  try {
    try {
      const response = await fetch(`/api/sessions/${sessionId}/chat`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(run.retry ? { retry: true } : { content: run.content }),
        signal: run.controller.signal
      });
      if (!response.ok) {
        let data = null;
        try { data = await response.json(); } catch { /* not JSON */ }
        throw new Error(errorText(data, response.status));
      }
      await readEvents(response.body, (name, data) => {
        if (name === 'token') run.text += data.text;
        else if (name === 'reasoning') run.reasoning += data.text;
        else if (name === 'done') run.done = true;
        else if (name === 'error') run.error = data.message || 'The reply failed.';
        else return;
        scheduleLiveRun(run);
      });
    } catch (err) {
      if (err.name === 'AbortError') {
        // An abort is either the reader pressing Stop or the connection dying
        // under us; only the first is expected.
        if (run.stopped) run.aborted = true;
        else run.error = 'The connection to the server closed unexpectedly.';
      } else if (!run.error) {
        run.error = err.message;
      }
    }
  } finally {
    await finishRun(run);
  }
}

async function finishRun(run) {
  const { sessionId } = run;
  runs.delete(sessionId);

  // The server is the source of truth: it saves the reply (complete or the
  // part that arrived) when the stream ends.
  let saved = null;
  try { saved = await api(`/api/sessions/${sessionId}`); } catch { /* deleted meanwhile */ }
  if (run.aborted && saved) {
    // After Stop the server saves as the connection closes; give it a moment.
    for (let i = 0; i < 20; i++) {
      const last = saved.messages[saved.messages.length - 1];
      if (last && last.role === 'assistant') break;
      await sleep(150);
      try { saved = await api(`/api/sessions/${sessionId}`); } catch { break; }
    }
  }

  const open = Boolean(state.current && state.current.id === sessionId);
  if (open && saved) state.current = saved;
  const last = saved && saved.messages.length ? saved.messages[saved.messages.length - 1] : null;

  // Give the text back only when the server never received the question. The
  // last message is the answer after a successful reply, so look for the last
  // user message instead.
  const lastUser = saved ? [...saved.messages].reverse().find((m) => m.role === 'user') : null;
  if (open && !run.retry && (!lastUser || lastUser.content !== run.content)) {
    if (!$('input').value) {
      $('input').value = run.content;
      autoGrow($('input'));
    }
  }
  let error = run.error;
  if (run.aborted && !error && (!last || last.role !== 'assistant')) {
    error = 'Stopped before the provider sent anything.';
  }
  if (!error && !run.stopped && !run.done) {
    // The stream ended without the server saying the reply was complete.
    error = 'The stream ended before the reply finished; the partial reply was kept.';
  }
  if (error) {
    const retry = Boolean(last && last.role === 'user');
    runErrors.set(sessionId, { message: error, retry });
    if (open) showError(error, { retry });
  }

  try { await loadSessions(); } catch { /* the list is not critical here */ }
  renderAll();
}

function showPendingError(sessionId) {
  const pending = runErrors.get(sessionId);
  if (!pending) return;
  runErrors.delete(sessionId);
  showError(pending.message, { retry: pending.retry });
}

function stopCurrentRun() {
  const session = state.current;
  const run = session ? runs.get(session.id) : null;
  if (!run) return;
  run.stopped = true;
  run.controller.abort();
}

/* Live rendering of the reply that is still arriving. */

function scheduleLiveRun(run) {
  if (run.renderQueued) return;
  run.renderQueued = true;
  requestAnimationFrame(() => {
    run.renderQueued = false;
    if (!state.current || state.current.id !== run.sessionId) return;
    if (!run.bubble) {
      renderMessages();
      return;
    }
    updateLiveBubble(run);
    scrollToBottom();
  });
}
async function readEvents(body, onEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let index = buffer.indexOf('\n\n');
    while (index !== -1) {
      const event = parseEvent(buffer.slice(0, index));
      buffer = buffer.slice(index + 2);
      if (event) onEvent(event.name, event.data);
      index = buffer.indexOf('\n\n');
    }
  }
}

function parseEvent(raw) {
  let name = 'message';
  let data = '';
  for (const line of raw.split('\n')) {
    if (line.startsWith('event:')) name = line.slice(6).trim();
    else if (line.startsWith('data:')) data += line.slice(5).trim();
  }
  if (!data) return null;
  try {
    return { name, data: JSON.parse(data) };
  } catch {
    return { name, data: { text: data } };
  }
}

function currentRun() {
  return state.current ? runs.get(state.current.id) || null : null;
}

/* The Send button is only live when a message could actually be sent: the box
 * has text, or the chat ends on an unanswered user question (empty-box resend).
 * Its grey/blue disabled/enabled look follows the same rule. */
function syncSendState() {
  const running = Boolean(currentRun());
  const session = state.current;
  const last = session && session.messages.length ? session.messages[session.messages.length - 1] : null;
  const awaiting = Boolean(!running && last && last.role === 'user');
  const hasText = Boolean($('input').value.trim());
  const canSend = !running && (hasText || awaiting);
  const send = $('send');
  send.disabled = !canSend;
  send.title = canSend
    ? (hasText ? 'Send message' : 'Answer the last question')
    : 'Type a message to send';
  $('input').placeholder = awaiting
    ? 'Send to answer the last question, or type a follow-up…'
    : 'Message…';
}

function updateComposer() {
  const running = Boolean(currentRun());
  $('send').hidden = running;
  $('stop').hidden = !running;
  $('streaming-badge').hidden = !running;
  document.body.classList.toggle('streaming', running);
  syncSendState();
  renderPanel();
}

/* ---------------------------------------------------------------------------
 * Rendering
 * ------------------------------------------------------------------------ */

function renderAll() {
  renderSessions();
  $('chat-title').textContent = state.current ? state.current.title : '';
  renderMessages();
  renderPanel();
  updateComposer();
}

function renderSessions() {
  const list = $('session-list');
  list.textContent = '';

  // While a query is active the sidebar shows matches instead of groups.
  if (state.search.query) {
    renderSearchResults(list);
    showWarnings();
    $('toggle-all-groups').hidden = true;
    $('sort-groups').hidden = true;
    updateSelectionBar();
    return;
  }

  const byGroup = new Map(state.groups.map((group) => [group.id, []]));
  const ungrouped = [];
  for (const session of state.sessions) {
    const groupId = state.assignments[session.id];
    if (groupId && byGroup.has(groupId)) byGroup.get(groupId).push(session);
    else ungrouped.push(session);
  }

  for (const group of orderedGroups(byGroup)) {
    list.appendChild(groupSection(group, group.name, byGroup.get(group.id)));
  }
  if (ungrouped.length) list.appendChild(groupSection(null, 'Ungrouped', ungrouped));
  if (!state.sessions.length && !state.groups.length) list.appendChild(sidebarEmpty());

  showWarnings();
  syncToggleAllGroups();
  syncSortGroups();
  updateSelectionBar();
}

/* The groups in the order they are listed. The default is the saved manual
 * order (drag group headers to change it). With sorting by activity: the group
 * whose newest chat changed most recently comes first, empty groups go last,
 * and the manual order breaks ties. */
function orderedGroups(byGroup) {
  if (!state.sortGroupsByActivity) return state.groups;
  const manual = new Map(state.groups.map((group, index) => [group.id, index]));
  const newest = (group) => {
    let time = -Infinity;
    for (const session of byGroup.get(group.id) || []) {
      const when = Date.parse(session.updated_at);
      if (!Number.isNaN(when) && when > time) time = when;
    }
    return time;
  };
  return [...state.groups].sort((a, b) => {
    const timeA = newest(a);
    const timeB = newest(b);
    const emptyA = timeA === -Infinity;
    const emptyB = timeB === -Infinity;
    if (emptyA !== emptyB) return emptyA ? 1 : -1;
    if (!emptyA && timeA !== timeB) return timeB - timeA;
    return manual.get(a.id) - manual.get(b.id);
  });
}

function syncSortGroups() {
  const button = $('sort-groups');
  button.hidden = state.groups.length === 0;
  button.setAttribute('aria-pressed', String(state.sortGroupsByActivity));
  button.setAttribute('aria-label', 'Sort groups by latest chat activity');
  button.title = state.sortGroupsByActivity
    ? 'Sorted by latest activity — click for manual order'
    : 'Manual order — drag group headers to reorder, or click to sort by latest activity';
}

function toggleSortGroups() {
  state.sortGroupsByActivity = !state.sortGroupsByActivity;
  saveSortGroupsByActivity();
  renderSessions();
}

/* The sidebar when there is nothing in it at all. */
function sidebarEmpty() {
  const item = document.createElement('li');
  item.className = 'sidebar-empty';
  const line = document.createElement('p');
  line.textContent = 'No chats yet';
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'primary';
  button.textContent = 'New chat';
  button.addEventListener('click', () => newChat());
  item.append(line, button);
  return item;
}

/* Every group that is on screen, the ungrouped section included when shown. */
function visibleGroupKeys() {
  const keys = state.groups.map((group) => group.id);
  const groupIds = new Set(state.groups.map((group) => group.id));
  const hasUngrouped = state.sessions.some((session) => {
    const groupId = state.assignments[session.id];
    return !groupId || !groupIds.has(groupId);
  });
  if (hasUngrouped) keys.push(UNGROUPED_KEY);
  return keys;
}

function syncToggleAllGroups() {
  const button = $('toggle-all-groups');
  const keys = visibleGroupKeys();
  button.hidden = state.groups.length === 0 || !keys.length;
  if (button.hidden) return;
  const allCollapsed = keys.every((key) => state.collapsedGroups.has(key));
  button.textContent = allCollapsed ? '▸' : '▾';
  const label = allCollapsed ? 'Expand all groups' : 'Collapse all groups';
  button.title = label;
  button.setAttribute('aria-label', label);
}

function toggleAllGroups() {
  const keys = visibleGroupKeys();
  if (!keys.length) return;
  const allCollapsed = keys.every((key) => state.collapsedGroups.has(key));
  if (allCollapsed) for (const key of keys) state.collapsedGroups.delete(key);
  else for (const key of keys) state.collapsedGroups.add(key);
  saveCollapsedGroups();
  renderSessions();
}

function showWarnings() {
  const warnings = $('warnings');
  warnings.hidden = state.warnings.length === 0;
  warnings.textContent = state.warnings.length
    ? `${state.warnings.length} session file(s) could not be read and are not listed.`
    : '';
}

/* ---------------------------------------------------------------------------
 * Search
 * ------------------------------------------------------------------------ */

let searchTimer = null;

function syncSearchClear() {
  $('clear-search').hidden = $('search').value.length === 0;
}

function onSearchInput() {
  clearTimeout(searchTimer);
  syncSearchClear();
  const query = $('search').value.trim();
  searchTimer = setTimeout(() => runSearch(query), 180);
}

async function runSearch(query) {
  clearTimeout(searchTimer);
  if (!query) {
    state.search = { query: '', hits: null, loading: false, error: null };
    renderSessions();
    return;
  }
  state.search = { query, hits: null, loading: true, error: null };
  renderSessions();
  try {
    const data = await api(`/api/search?q=${encodeURIComponent(query)}`);
    // A newer query may have been typed while this one was in flight.
    if ($('search').value.trim() !== query) return;
    state.search = { query, hits: data.sessions || [], loading: false, error: null };
  } catch (err) {
    if ($('search').value.trim() !== query) return;
    state.search = { query, hits: [], loading: false, error: err.message };
  }
  renderSessions();
}

function clearSearch() {
  clearTimeout(searchTimer);
  $('search').value = '';
  syncSearchClear();
  state.search = { query: '', hits: null, loading: false, error: null };
  renderSessions();
  // Back to the grouped list: keep the open chat's row in view.
  showCurrentInSidebar();
}

function clearSearchAndFocus() {
  clearSearch();
  $('search').focus();
}

function searchHint(text) {
  const item = document.createElement('li');
  item.className = 'search-empty';
  item.textContent = text;
  return item;
}

/* Adds text with every occurrence of the query wrapped in <mark>. */
function appendHighlighted(el, text, query) {
  const needle = query.toLowerCase();
  const lower = text.toLowerCase();
  let index = 0;
  for (;;) {
    const found = lower.indexOf(needle, index);
    if (found === -1) {
      el.appendChild(document.createTextNode(text.slice(index)));
      return;
    }
    if (found > index) el.appendChild(document.createTextNode(text.slice(index, found)));
    const mark = document.createElement('mark');
    mark.textContent = text.slice(found, found + needle.length);
    el.appendChild(mark);
    index = found + needle.length;
  }
}

function renderSearchResults(list) {
  const { query, hits, loading, error } = state.search;
  if (loading) {
    list.appendChild(searchHint('Searching…'));
    return;
  }
  if (error) {
    list.appendChild(searchHint(error));
    return;
  }
  if (!hits.length) {
    list.appendChild(searchHint(`No chats match “${query}”.`));
    return;
  }
  for (const hit of hits) {
    const item = document.createElement('li');
    const selecting = state.selecting;
    const picked = selecting && state.selected.has(hit.id);
    item.className = 'search-hit' + (selecting ? ' selecting' : '') + (picked ? ' selected' : '');
    item.dataset.sessionId = hit.id;

    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'search-open';

    const titleRow = document.createElement('span');
    titleRow.className = 'search-title';
    const title = document.createElement('span');
    title.className = 'search-hit-title';
    appendHighlighted(title, hit.title, query);
    const count = document.createElement('span');
    count.className = 'search-count';
    count.textContent = hit.matches.length ? `${hit.matches.length}` : 'title';
    titleRow.append(title, count);

    open.appendChild(titleRow);
    for (const match of hit.matches) {
      const line = document.createElement('span');
      line.className = 'search-snippet';
      const role = document.createElement('span');
      role.className = 'search-role';
      role.textContent = match.role === 'user' ? 'You' : 'AI';
      const text = document.createElement('span');
      appendHighlighted(text, match.snippet, query);
      line.append(role, text);
      open.appendChild(line);
    }

    if (selecting) {
      const box = document.createElement('span');
      box.className = 'select-box';
      box.textContent = picked ? '✓' : '';
      box.setAttribute('aria-hidden', 'true');
      item.appendChild(box);
      open.setAttribute('aria-pressed', String(picked));
      open.addEventListener('click', () => toggleSelect(hit.id));
      item.appendChild(open);
      list.appendChild(item);
      continue;
    }

    open.addEventListener('click', () => openSession(hit.id));
    item.appendChild(open);
    list.appendChild(item);
  }
}

/* A group header with its chats, or the ungrouped section (group === null). */
/* The ungrouped section folds like a group; its key cannot collide with a
 * group id, which is always a slug. */
const UNGROUPED_KEY = '__ungrouped__';

function groupSection(group, label, sessions) {
  const key = group ? group.id : UNGROUPED_KEY;
  const collapsed = state.collapsedGroups.has(key);
  const wrapper = document.createElement('li');
  wrapper.className = 'group' + (group ? '' : ' group-ungrouped');
  if (collapsed) wrapper.classList.add('collapsed');

  const head = document.createElement('div');
  head.className = 'group-head';

  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'group-toggle';
  toggle.setAttribute('aria-expanded', String(!collapsed));
  const caret = document.createElement('span');
  caret.className = 'group-caret';
  caret.textContent = '▾';
  const name = document.createElement('span');
  name.className = 'group-name';
  name.textContent = label;
  name.title = label;
  const count = document.createElement('span');
  count.className = 'group-count';
  count.textContent = String(sessions.length);
  toggle.append(caret, name, count);
  toggle.addEventListener('click', () => toggleGroup(key));
  // Group headers are drag handles only when the manual order is active.
  const reorderable = Boolean(group) && canReorderGroups();
  toggle.draggable = reorderable;
  if (reorderable) toggle.title = 'Drag to reorder groups; click to fold or unfold';

  head.appendChild(toggle);

  if (group) {
    const actions = document.createElement('div');
    actions.className = 'group-actions';

    const rename = document.createElement('button');
    rename.type = 'button';
    rename.className = 'group-rename';
    rename.textContent = '✎';
    rename.title = 'Rename group';
    rename.setAttribute('aria-label', `Rename group ${group.name}`);
    rename.addEventListener('click', () => renameGroup(group, toggle));

    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'group-delete';
    remove.textContent = '×';
    remove.title = 'Delete group (its chats become ungrouped)';
    remove.setAttribute('aria-label', `Delete group ${group.name}`);
    remove.addEventListener('click', () => deleteGroup(group));

    actions.append(rename, remove);

    // The new-chat + sits at the far right; rename and delete appear on hover.
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'group-add';
    add.textContent = '+';
    add.title = 'New chat in this group';
    add.setAttribute('aria-label', `New chat in group ${group.name}`);
    add.addEventListener('click', () => newChat(group.id));

    head.append(actions, add);
  }

  const items = document.createElement('ul');
  items.className = 'group-sessions';
  for (const session of sessions) items.appendChild(sessionItem(session));
  if (!sessions.length) {
    const empty = document.createElement('li');
    empty.className = 'group-empty';
    empty.textContent = 'No chats yet';
    items.appendChild(empty);
  }
  wrapper.dataset.groupId = group ? group.id : '';
  wrapper.append(head, items);
  return wrapper;
}

function sessionItem(session) {
  const selecting = state.selecting;
  const picked = selecting && state.selected.has(session.id);
  const item = document.createElement('li');
  item.className = 'session'
    + (state.current && state.current.id === session.id ? ' current' : '')
    + (selecting ? ' selecting' : '')
    + (picked ? ' selected' : '');
  item.dataset.sessionId = session.id;
  // Dragging a row onto a group moves the chat there (not while selecting).
  item.draggable = !selecting;

  const open = document.createElement('button');
  open.type = 'button';
  open.className = 'session-open';
  const title = document.createElement('span');
  title.className = 'session-title';
  title.textContent = session.title;
  const meta = document.createElement('span');
  meta.className = 'session-meta';
  const running = runs.has(session.id);
  meta.textContent = running ? 'generating…' : relativeTime(session.updated_at);
  item.classList.toggle('running', running);
  open.append(title, meta);

  if (selecting) {
    // Selecting: a click on the row ticks it instead of opening the chat.
    const box = document.createElement('span');
    box.className = 'select-box';
    box.textContent = picked ? '✓' : '';
    box.setAttribute('aria-hidden', 'true');
    item.append(box);
    open.setAttribute('aria-pressed', String(picked));
    open.addEventListener('click', () => toggleSelect(session.id));
    item.append(open);
    return item;
  }

  open.addEventListener('click', () => openSession(session.id));

  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'session-more';
  more.textContent = '⋯';
  more.title = 'Chat actions';
  more.setAttribute('aria-label', `Actions for ${session.title}`);
  more.setAttribute('aria-haspopup', 'menu');
  more.setAttribute('aria-expanded', 'false');
  more.addEventListener('click', (event) => {
    event.stopPropagation();
    if (more.getAttribute('aria-expanded') === 'true') closeMoveMenu();
    else openMoveMenu(session.id, item);
  });

  item.append(open, more);
  return item;
}

function renderMessages() {
  const box = $('messages');
  const previousTop = box.scrollTop;
  const wasStuck = stickToBottom;
  box.textContent = '';
  const session = state.current;
  if (!session) {
    box.appendChild(emptyState('No chat open', 'Pick a chat on the left, or start a new one.', {
      label: 'New chat',
      onClick: () => newChat()
    }));
    return;
  }
  for (const [index, message] of session.messages.entries()) {
    box.appendChild(messageElement(message, index));
  }

  // A reply still arriving is shown live, from the run's own buffer.
  const run = runs.get(session.id);
  if (run) {
    run.bubble = appendLiveBubble(run);
    updateLiveBubble(run);
  }

  if (!box.childElementCount) {
    box.appendChild(emptyState('No messages yet', 'Send a message to begin.', {
      label: 'Write a message',
      onClick: () => $('input').focus()
    }));
  }
  // Rebuilding resets the scroll position: keep the reader where they were
  // unless they were following the bottom.
  if (wasStuck) scrollToBottom(true);
  else box.scrollTop = previousTop;
  updateJump();
}

/* Whitespace-only thinking is no thinking at all: keep the block away. */
function hasReasoning(text) {
  return Boolean(text && text.trim());
}

function reasoningElement(text, { open = false, streaming = false } = {}) {
  const details = document.createElement('details');
  details.className = 'reasoning';
  details.open = open;
  const summary = document.createElement('summary');
  summary.textContent = streaming ? 'Reasoning…' : 'Reasoning';
  const body = document.createElement('pre');
  body.className = 'reasoning-text';
  body.textContent = text || '';
  details.append(summary, body);
  details.hidden = !hasReasoning(text);
  return details;
}

/* Copies text to the clipboard and reports on the button itself. The label
 * comes back after a moment; a second copy restarts that timer. */
async function copyToClipboard(text, button, restore = 'Copy') {
  if (button._copyReset) clearTimeout(button._copyReset);
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = 'Copied';
  } catch {
    button.textContent = 'Failed';
  }
  button._copyReset = setTimeout(() => { button.textContent = restore; }, 1200);
}

function messageCopyButton(getText) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'message-copy';
  button.textContent = 'Copy';
  button.title = 'Copy this message';
  button.addEventListener('click', () => copyToClipboard(getText(), button));
  return button;
}

function messageBranchButton(index) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'message-branch';
  button.textContent = 'Branch';
  button.title = 'Create a copy of this chat up to this message';
  button.setAttribute('aria-label', 'Create a copy of this chat up to this message');
  button.addEventListener('click', () => branchSession(index));
  return button;
}

function messageHead(label, getText, model = '', branchIndex = null) {
  const head = document.createElement('div');
  head.className = 'message-head';
  const name = document.createElement('span');
  name.textContent = label;
  head.append(name);
  if (model) {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'message-model';
    chip.textContent = model;
    chip.title = `Copy model name: ${model}`;
    chip.setAttribute('aria-label', `Copy model name ${model}`);
    chip.addEventListener('click', () => copyToClipboard(model, chip, model));
    head.append(chip);
  }
  if (getText) head.append(messageCopyButton(getText));
  if (branchIndex !== null) head.append(messageBranchButton(branchIndex));
  return head;
}

function messageElement(message, index = null) {
  const el = document.createElement('article');
  el.className = `message ${message.role}`;
  const isUser = message.role === 'user';
  el.append(messageHead(
    isUser ? 'You' : 'Assistant',
    () => message.content,
    isUser ? '' : message.model,
    index
  ));
  if (message.role === 'assistant' && hasReasoning(message.reasoning)) {
    el.appendChild(reasoningElement(message.reasoning));
  }
  const body = document.createElement('div');
  body.className = 'message-body';
  if (message.role === 'assistant') renderMarkdown(body, message.content);
  else body.textContent = message.content;
  el.append(body);
  return el;
}

function appendLiveBubble(run) {
  const el = document.createElement('article');
  el.className = 'message assistant';
  const model = (state.current && state.current.model) || '';
  const head = messageHead('Assistant', () => run.text, model);
  // Open while the reply is only thinking; folded once the answer starts, and
  // whatever the reader chooses afterwards is left alone.
  const open = run.reasoningOpen ?? !run.textStarted;
  const reasoning = reasoningElement(run.reasoning, { open, streaming: true });
  // Record only the reader's own clicks. A `toggle` listener would also catch
  // the programmatic fold below (and the queued event of the initial open).
  reasoning.querySelector('summary').addEventListener('click', () => {
    setTimeout(() => { run.reasoningOpen = reasoning.open; }, 0);
  });
  const body = document.createElement('div');
  body.className = 'message-body';
  const caret = document.createElement('span');
  caret.className = 'stream-caret';
  el.append(head, reasoning, body);
  $('messages').appendChild(el);
  return { el, head, body, reasoning, caret };
}

function updateLiveBubble(run) {
  const bubble = run.bubble;
  if (!bubble) return;
  const thinking = hasReasoning(run.reasoning);
  bubble.reasoning.hidden = !thinking;
  if (thinking) {
    bubble.reasoning.querySelector('.reasoning-text').textContent = run.reasoning;
    // Fold the thinking once, when the answer starts; never force it shut
    // again, so the reader can open it while the reply is still arriving.
    if (run.text && !run.textStarted) {
      run.textStarted = true;
      if (run.reasoningOpen === null) bubble.reasoning.open = false;
    }
  }
  renderMarkdown(bubble.body, run.text);
  if (!run.done) {
    // Blinking caret at the end of what has arrived so far.
    (bubble.body.lastElementChild || bubble.body).appendChild(bubble.caret);
  }
}

function renderMarkdown(el, text) {
  el.innerHTML = DOMPurify.sanitize(marked.parse(normalizeMath(text), { breaks: true, gfm: true }));
  for (const code of el.querySelectorAll('pre code')) {
    hljs.highlightElement(code);
    const pre = code.parentElement;

    const language = [...code.classList]
      .find((name) => name.startsWith('language-'))
      ?.slice('language-'.length);
    if (language && language !== 'plaintext') {
      const label = document.createElement('span');
      label.className = 'code-lang';
      label.textContent = language;
      pre.appendChild(label);
    }

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'copy';
    button.textContent = 'Copy';
    button.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(code.textContent);
        button.textContent = 'Copied';
      } catch {
        button.textContent = 'Failed';
      }
      setTimeout(() => { button.textContent = 'Copy'; }, 1200);
    });
    pre.appendChild(button);
  }
  renderMath(el);
}

/* Formulas written as $…$, $$…$$, \(…\) or \[…\] become KaTeX; code is left alone. */
function renderMath(el) {
  if (typeof window.renderMathInElement !== 'function') return;
  window.renderMathInElement(el, {
    delimiters: [
      { left: '$$', right: '$$', display: true },
      { left: '\\[', right: '\\]', display: true },
      { left: '\\(', right: '\\)', display: false },
      { left: '$', right: '$', display: false }
    ],
    ignoredTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code'],
    throwOnError: false,
    errorColor: 'inherit'
  });
}

/* Marked eats backslash escapes, so \(…\) and \[…\] would reach KaTeX without
 * their backslashes. Rewrite them to dollar delimiters before parsing, skipping
 * fenced blocks and inline code. Multi-line display formulas are flattened so
 * the Markdown line breaks cannot split them. */
function normalizeMath(text) {
  const chunks = [];
  let current = [];
  let inFence = false;
  for (const line of text.split('\n')) {
    const trimmed = line.trimStart();
    if (trimmed.startsWith('```') || trimmed.startsWith('~~~')) {
      if (inFence) {
        current.push(line);
        chunks.push({ text: current.join('\n'), code: true });
        current = [];
        inFence = false;
      } else {
        chunks.push({ text: current.join('\n'), code: false });
        current = [line];
        inFence = true;
      }
      continue;
    }
    current.push(line);
  }
  chunks.push({ text: current.join('\n'), code: inFence });
  return chunks.map((chunk) => (chunk.code ? chunk.text : mathChunk(chunk.text))).join('\n');
}

function mathChunk(text) {
  const codes = [];
  const protectedText = text.replace(/(`+)([^`]*?)\1/g, (match) => {
    codes.push(match);
    return `\u0000${codes.length - 1}\u0000`;
  });
  const withMath = protectedText
    .replace(/\\\[([\s\S]*?)\\\]/g, (_, body) => `$$${body.replace(/\s*\n\s*/g, ' ')}$$`)
    .replace(/\\\(([\s\S]*?)\\\)/g, (_, body) => `$${body.replace(/\s*\n\s*/g, ' ')}$`)
    .replace(/\$\$([\s\S]*?)\$\$/g, (_, body) => `$$${body.replace(/\s*\n\s*/g, ' ')}$$`);
  return withMath.replace(/\u0000(\d+)\u0000/g, (_, index) => codes[Number(index)]);
}

function renderPanel() {
  const session = state.current;
  const disabled = !session || Boolean(currentRun());
  for (const el of document.querySelectorAll('#panel input, #panel select, #panel textarea, #panel button')) {
    el.disabled = disabled;
  }

  // A different profile means a different model list; reuse the saved one.
  const profile = sessionProfile(session);
  const profileId = profile ? profile.id : null;
  if (profileId !== state.modelsProfileId) {
    clearModels();
    $('models-status').textContent = '';
    ensureModels();
  }

  // The profile list holds real profiles only; a session without one shows the
  // active profile as its current value.
  const select = $('session-profile');
  select.textContent = '';
  if (!state.profiles.length) {
    const none = document.createElement('option');
    none.value = '';
    none.textContent = 'No profile configured';
    select.appendChild(none);
  } else {
    for (const profile of state.profiles) {
      const option = document.createElement('option');
      option.value = profile.id;
      option.textContent = profile.name;
      select.appendChild(option);
    }
    const chosen = session && profileById(session.profile_id)
      ? session.profile_id
      : (activeProfile() || state.profiles[0]).id;
    select.value = chosen;
  }

  $('session-model').value = session ? session.model : '';
  $('session-system').value = session ? session.system_prompt : '';
  $('session-thinking').value = (session && session.reasoning_effort) || '';
  renderThinkingOptions();
  renderTemperature();
}

/* Temperature is either a number from the slider, or "auto": no temperature is
 * sent at all, so the provider applies its own default. */

const TEMPERATURE_FALLBACK = 0.7;

function renderTemperature() {
  const session = state.current;
  const auto = !session || session.temperature === null || session.temperature === undefined;
  const slider = $('session-temperature');
  $('session-temperature-auto').checked = auto;
  slider.disabled = auto || Boolean(currentRun());
  if (!auto) slider.value = String(session.temperature);
  else if (!slider.value) slider.value = String(TEMPERATURE_FALLBACK);
  $('temperature-value').textContent = auto ? 'auto' : Number(slider.value).toFixed(1);
}

function onTemperatureAutoChange() {
  const auto = $('session-temperature-auto').checked;
  $('session-temperature').disabled = auto;
  $('temperature-value').textContent = auto ? 'auto' : Number($('session-temperature').value).toFixed(1);
  queuePatch('temperature', auto ? null : Number($('session-temperature').value));
}

function emptyState(title, text, action = null) {
  const box = document.createElement('div');
  box.className = 'empty';
  const heading = document.createElement('h3');
  heading.textContent = title;
  const line = document.createElement('p');
  line.textContent = text;
  box.append(heading, line);
  if (action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'primary';
    button.textContent = action.label;
    button.addEventListener('click', action.onClick);
    box.appendChild(button);
  }
  return box;
}

function scrollToBottom(force = false) {
  if (!force && !stickToBottom) return;
  const box = $('messages');
  box.scrollTop = box.scrollHeight;
}

/* Follow the reply only while the reader is at the bottom. Scrolling up during
 * a stream holds the view still; scrolling back down resumes following. */

const NEAR_BOTTOM = 48;

function isNearBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight <= NEAR_BOTTOM;
}

function updateStick() {
  stickToBottom = isNearBottom($('messages'));
  updateJump();
}

/* The floating button offers the bottom back after the reader scrolled away. */
function updateJump() {
  $('jump-bottom').hidden = isNearBottom($('messages'));
}

function jumpToBottom() {
  stickToBottom = true;
  scrollToBottom(true);
  updateJump();
}

function autoGrow(el) {
  el.style.height = 'auto';
  el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
}

function relativeTime(iso) {
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return '';
  const seconds = Math.round((Date.now() - then) / 1000);
  if (seconds < 60) return 'now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  if (seconds < 86400 * 7) return `${Math.floor(seconds / 86400)}d`;
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function showError(message, { retry = false } = {}) {
  $('error-text').textContent = message;
  $('retry').hidden = !retry;
  $('error-banner').hidden = false;
}

function hideError() {
  $('error-banner').hidden = true;
}

function setPanelClosed(closed, { persist = true } = {}) {
  $('app').classList.toggle('panel-closed', closed);
  $('toggle-panel').setAttribute('aria-expanded', String(!closed));
  if (persist) localStorage.setItem('chatclient.panelClosed', closed ? '1' : '0');
}

/* Restore the panel's hidden/shown choice from the last visit in this browser. */
function loadPanelState() {
  const saved = localStorage.getItem('chatclient.panelClosed');
  if (saved === '1') setPanelClosed(true, { persist: false });
  else if (saved === '0') setPanelClosed(false, { persist: false });
}

function updateSidebarScrim() {
  $('sidebar-scrim').hidden = !isNarrow() || $('app').classList.contains('sidebar-closed');
}

function setSidebarClosed(closed) {
  $('app').classList.toggle('sidebar-closed', closed);
  $('toggle-sidebar').setAttribute('aria-expanded', String(!closed));
  updateSidebarScrim();
}

const isNarrow = () => window.innerWidth <= 900;

/* ---------------------------------------------------------------------------
 * Settings: provider profiles
 * ------------------------------------------------------------------------ */

function openSettings(hint = '') {
  $('settings-hint').textContent = hint;
  $('settings-error').hidden = true;
  resetProfileForm();
  renderProfileList();
  $('settings-dialog').showModal();
}

function showSettingsError(message) {
  $('settings-error').textContent = message;
  $('settings-error').hidden = false;
}

function renderProfileList() {
  const list = $('profile-list');
  list.textContent = '';
  if (!state.profiles.length) {
    const item = document.createElement('li');
    item.className = 'hint';
    item.textContent = 'No profiles yet.';
    list.appendChild(item);
    return;
  }
  for (const profile of state.profiles) {
    const isActive = profile.id === state.activeProfileId;
    const item = document.createElement('li');

    const info = document.createElement('div');
    info.className = 'profile-info';
    const name = document.createElement('strong');
    name.textContent = isActive ? `${profile.name} (active)` : profile.name;
    const meta = document.createElement('span');
    meta.className = 'hint';
    meta.textContent = [
      profile.base_url,
      profile.default_model || 'no default model',
      profile.has_key ? 'key set' : 'no key',
      headerNote(profile)
    ].filter(Boolean).join(' · ');
    info.append(name, meta);

    const actions = document.createElement('div');
    actions.className = 'profile-actions';
    actions.append(
      makeButton('Use', () => activateProfile(profile.id), { disabled: isActive, title: 'Make this the active profile' }),
      makeButton('Edit', () => editProfile(profile)),
      makeButton('Delete', () => deleteProfile(profile))
    );

    item.append(info, actions);
    list.appendChild(item);
  }
}

function makeButton(label, onClick, { disabled = false, title = '' } = {}) {
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = label;
  button.disabled = disabled;
  if (title) button.title = title;
  button.addEventListener('click', onClick);
  return button;
}

function headerNote(profile) {
  const count = Object.keys(profile.headers || {}).length;
  return count ? `${count} custom header${count > 1 ? 's' : ''}` : '';
}

function addHeaderRow(name = '', value = '') {
  const row = document.createElement('div');
  row.className = 'header-row';

  const nameInput = document.createElement('input');
  nameInput.className = 'header-name';
  nameInput.placeholder = 'x-opencode-session';
  nameInput.value = name;
  nameInput.setAttribute('aria-label', 'Header name');

  const valueInput = document.createElement('input');
  valueInput.className = 'header-value';
  valueInput.placeholder = '{session_id}';
  valueInput.value = value;
  valueInput.setAttribute('aria-label', 'Header value');

  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'header-remove';
  remove.textContent = '×';
  remove.title = 'Remove header';
  remove.setAttribute('aria-label', 'Remove header');
  remove.addEventListener('click', () => row.remove());

  row.append(nameInput, valueInput, remove);
  $('profile-headers').appendChild(row);
  return row;
}

function renderHeaderRows(headers) {
  $('profile-headers').textContent = '';
  for (const [name, value] of Object.entries(headers || {})) addHeaderRow(name, value);
}

function collectHeaders() {
  const headers = {};
  for (const row of $('profile-headers').querySelectorAll('.header-row')) {
    const name = row.querySelector('.header-name').value.trim();
    if (!name) continue;
    headers[name] = row.querySelector('.header-value').value.trim();
  }
  return headers;
}

function resetProfileForm() {
  state.editingProfileId = null;
  $('profile-form').reset();
  $('profile-form-title').textContent = 'New profile';
  $('profile-api-key').placeholder = 'sk-…';
  $('profile-cancel').hidden = true;
  renderHeaderRows({});
  $('profile-form').hidden = true;
  $('add-profile').hidden = false;
  $('settings-error').hidden = true;
}

/* The form stays hidden until "Add profile" or "Edit" asks for it. */
function startNewProfile() {
  resetProfileForm();
  $('profile-form').hidden = false;
  $('add-profile').hidden = true;
  $('profile-cancel').hidden = false;
  $('profile-form').scrollTop = 0;
  $('profile-name').focus();
}

function editProfile(profile) {
  state.editingProfileId = profile.id;
  $('settings-error').hidden = true;
  $('profile-form-title').textContent = `Edit ${profile.name}`;
  $('profile-name').value = profile.name;
  $('profile-base-url').value = profile.base_url;
  $('profile-api-key').value = '';
  $('profile-api-key').placeholder = profile.has_key ? 'Leave blank to keep the current key' : 'No key set';
  $('profile-default-model').value = profile.default_model;
  renderHeaderRows(profile.headers);
  $('add-profile').hidden = true;
  $('profile-form').hidden = false;
  $('profile-form').scrollTop = 0;
  $('profile-cancel').hidden = false;
  $('profile-name').focus();
}

async function saveProfile(event) {
  event.preventDefault();
  const body = {
    name: $('profile-name').value.trim(),
    base_url: $('profile-base-url').value.trim(),
    default_model: $('profile-default-model').value.trim(),
    headers: collectHeaders()
  };
  const key = $('profile-api-key').value;
  const editing = state.editingProfileId;
  // When editing, an empty key field keeps the stored key.
  if (!editing || key) body.api_key = key;
  try {
    if (editing) await api(`/api/profiles/${editing}`, { method: 'PUT', body });
    else await api('/api/profiles', { method: 'POST', body });
    await loadProfiles();
    resetProfileForm();
    renderProfileList();
    renderPanel();
    $('settings-error').hidden = true;
  } catch (err) {
    showSettingsError(err.message);
    return;
  }
  if (!state.current && state.sessions.length === 0) {
    $('settings-dialog').close();
    await newChat();
  }
}

async function activateProfile(id) {
  try {
    await api(`/api/profiles/${id}/activate`, { method: 'POST' });
    await loadProfiles();
    $('settings-error').hidden = true;
    renderProfileList();
    renderPanel();
  } catch (err) {
    showSettingsError(err.message);
  }
}

async function deleteProfile(profile) {
  const ok = await confirmAction({
    title: 'Delete profile?',
    message: `Delete the profile "${profile.name}"? Sessions using it fall back to the active profile.`,
    confirmLabel: 'Delete profile'
  });
  if (!ok) return;
  try {
    await api(`/api/profiles/${profile.id}`, { method: 'DELETE' });
    state.modelLists.delete(profile.id);
    await loadProfiles();
    if (state.editingProfileId === profile.id) resetProfileForm();
    $('settings-error').hidden = true;
    renderProfileList();
    renderPanel();
  } catch (err) {
    showSettingsError(err.message);
  }
}

/* ---------------------------------------------------------------------------
 * Start
 * ------------------------------------------------------------------------ */

function bindEvents() {
  $('new-chat').addEventListener('click', () => newChat());
  $('new-group').addEventListener('click', () => startNewGroup());
  $('sort-groups').addEventListener('click', toggleSortGroups);
  $('select-mode').addEventListener('click', () => setSelecting(!state.selecting));
  $('toggle-all-groups').addEventListener('click', toggleAllGroups);
  $('selection-cancel').addEventListener('click', exitSelection);
  $('selection-delete').addEventListener('click', deleteSelected);
  $('selection-group').addEventListener('change', onSelectionGroupChange);
  $('close-sidebar').addEventListener('click', () => setSidebarClosed(true));
  $('sidebar-scrim').addEventListener('click', () => setSidebarClosed(true));
  $('sidebar-resizer').addEventListener('pointerdown', startSidebarResize);
  $('sidebar-resizer').addEventListener('dblclick', resetSidebarWidth);
  $('session-list').addEventListener('dragstart', onSessionDragStart);
  $('session-list').addEventListener('dragend', onSessionDragEnd);
  $('session-list').addEventListener('dragover', onSessionDragOver);
  $('session-list').addEventListener('drop', onSessionDrop);
  $('session-list').addEventListener('dragstart', onGroupDragStart);
  $('session-list').addEventListener('dragend', onGroupDragEnd);
  $('session-list').addEventListener('dragover', onGroupDragOver);
  $('session-list').addEventListener('drop', onGroupDrop);
  window.addEventListener('resize', updateSidebarScrim);
  $('open-settings').addEventListener('click', () => openSettings());
  $('search').addEventListener('input', onSearchInput);
  $('search').addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      clearSearch();
    }
  });
  $('clear-search').addEventListener('click', clearSearchAndFocus);
  document.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      $('search').focus();
      $('search').select();
    }
  });
  $('close-settings').addEventListener('click', () => $('settings-dialog').close());
  // Clicking the dimmed area outside the dialog closes it too.
  $('settings-dialog').addEventListener('click', (event) => {
    if (event.target === $('settings-dialog')) $('settings-dialog').close();
  });
  $('chat-title').addEventListener('dblclick', startRename);
  $('toggle-panel').addEventListener('click', () => setPanelClosed(!$('app').classList.contains('panel-closed')));
  $('toggle-sidebar').addEventListener('click', () => setSidebarClosed(!$('app').classList.contains('sidebar-closed')));
  $('close-panel').addEventListener('click', () => setPanelClosed(true));
  $('dismiss-error').addEventListener('click', hideError);
  $('retry').addEventListener('click', () => send({ retry: true }));
  $('stop').addEventListener('click', stopCurrentRun);
  $('jump-bottom').addEventListener('click', jumpToBottom);  // Scrolling up during a reply stops the list from following the bottom.
  $('messages').addEventListener('scroll', updateStick, { passive: true });

  $('composer').addEventListener('submit', (event) => {
    event.preventDefault();
    send();
  });
  $('input').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send();
    }
  });
  $('input').addEventListener('input', () => {
    autoGrow($('input'));
    syncSendState();
  });

  $('session-profile').addEventListener('change', onProfileChange);
  $('session-model').addEventListener('focus', onModelFieldFocus);
  $('session-model').addEventListener('click', onModelFieldClick);
  $('session-model').addEventListener('input', onModelFieldInput);
  $('session-model').addEventListener('keydown', onModelFieldKeydown);
  $('session-model').addEventListener('blur', () => {
    closeModelMenu();
    commitModelField();
  });
  $('session-model').addEventListener('change', commitModelField);
  $('session-system').addEventListener('input', () => queuePatch('system_prompt', $('session-system').value, 500));
  $('session-thinking').addEventListener('change', () => {
    queuePatch('reasoning_effort', $('session-thinking').value || null);
  });
  $('session-temperature-auto').addEventListener('change', onTemperatureAutoChange);
  $('session-temperature').addEventListener('input', () => {
    $('temperature-value').textContent = Number($('session-temperature').value).toFixed(1);
  });
  $('session-temperature').addEventListener('change', () => {
    if (!$('session-temperature-auto').checked) {
      queuePatch('temperature', Number($('session-temperature').value));
    }
  });
  $('fetch-models').addEventListener('click', fetchModels);

  $('profile-form').addEventListener('submit', saveProfile);
  $('profile-cancel').addEventListener('click', resetProfileForm);
  $('add-profile').addEventListener('click', startNewProfile);
  $('confirm-cancel').addEventListener('click', () => closeConfirm(false));
  $('confirm-ok').addEventListener('click', () => closeConfirm(true));
  $('confirm-dialog').addEventListener('click', (event) => {
    if (event.target === $('confirm-dialog')) closeConfirm(false);
  });
  $('confirm-dialog').addEventListener('close', () => {
    if (confirmResolve && !$('confirm-dialog').open) {
      const resolve = confirmResolve;
      confirmResolve = null;
      resolve(false);
    }
  });
  $('add-header').addEventListener('click', () => {
    const row = addHeaderRow();
    row.querySelector('.header-name').focus();
  });
}

async function init() {
  bindEvents();
  loadSidebarWidth();
  syncSelectModeButton();
  loadPanelState();
  if (isNarrow()) {
    // On a phone-width window the panel is a closed overlay by default; this
    // does not overwrite the remembered choice for wider windows.
    setPanelClosed(true, { persist: false });
    setSidebarClosed(true);
  }
  try {
    await loadProfiles();
    await loadGroups();
    await loadSessions();
    if (state.sessions.length) {
      // Come back to the chat that was open, unless it is gone; then the newest.
      const savedId = readSavedSessionId();
      const wanted = state.sessions.find((summary) => summary.id === savedId) || state.sessions[0];
      state.current = await api(`/api/sessions/${wanted.id}`);
      // After a refresh, unfold the open chat's section so its row can be seen.
      expandSessionGroup(state.current.id);
    }
    rememberCurrentSession();
  } catch (err) {
    showError(err.message);
  }
  renderAll();
  showCurrentInSidebar();
  if (!state.profiles.length) openSettings('Add a provider profile to start chatting.');
  else $('input').focus();
}

init();
