/*
 * One filament, three names:
 *   board  P1 CH2.6  where the sub-board is plugged in
 *   FID    25        the physical filament number (dead list, backend, firmware)
 *   user   25        the number scripts use = the position on the ring
 * board <-> FID is the saved power mapping (/api/mapping); user <-> FID is the
 * filament order (/api/filament-order, order[user] = FID). Both are read from
 * the backend; until BOTH have been read there is no table -- never a guessed
 * identity. Display and conversion only: nothing here commands hardware.
 */

import { getJ } from './net.js';
import { CT } from './ct/constants.js';
import { state as ctState } from './state.js';
import { noteFailure } from './failures.js';
import { CHANNELS_PER_CONTROLLER } from './shared_constants.js';

/** Filaments on the ring (CT.N_FILAMENTS, ct/constants.js -- the GUI's one copy). unit: filaments. */
export const N = CT.N_FILAMENTS;
/** Numbering table re-read period. source: design choice. unit: ms */
const REFRESH_MS = 10000;
/** Sort key for a board with no controller: after P1 and P2. source: design choice. unit: controller number */
const UNASSIGNED_CTRL_SORT_KEY = 9;

// -> {fid: [...], user: [...]}: the same 96 rows, indexed by FID and by user number
export function buildTable(order, filaments) {
  if (!Array.isArray(order) || order.length !== N || !Array.isArray(filaments)) return null;
  const fid = Array.from({ length: N }, (_, f) => ({ fid: f, user: null, ctrl: null, ch: null, pos: null, board: null }));
  const user = new Array(N).fill(null);
  order.forEach((f, u) => { if (fid[f]) { fid[f].user = u; user[u] = fid[f]; } });
  if (user.includes(null) || new Set(user).size !== N) return null;   // not a permutation
  filaments.forEach((r) => {
    const t = fid[r.filament];
    if (!t || (r.controller !== 0 && r.controller !== 1) || r.channel == null || r.position == null) return;
    Object.assign(t, { ctrl: r.controller + 1, ch: r.channel + 1, pos: r.position + 1 });
    t.board = `P${t.ctrl} CH${t.ch}.${t.pos}`;
  });
  return { fid, user };
}

const boardOrder = (a, b) => ((a.ctrl ?? UNASSIGNED_CTRL_SORT_KEY) - (b.ctrl ?? UNASSIGNED_CTRL_SORT_KEY)) || (a.ch - b.ch) || (a.pos - b.pos) || (a.fid - b.fid);
export const rowsBy = (t, kind) => (kind === 'board' ? [...t.fid].sort(boardOrder) : t[kind]);

// "0-3, 16" -> rows, in the order typed. kind: 'fid' | 'user'
function parseNumbers(t, kind, text) {
  const rows = [];
  for (const w of text.replace(/\s*-\s*/g, '-').split(/[\s,;]+/).filter(Boolean)) {
    const m = /^#?(\d+)(?:-(\d+))?$/.exec(w);
    if (!m) return { error: `"${w}" is not a number or a range like 0-7` };
    const a = +m[1], b = m[2] == null ? a : +m[2];
    if (a >= N || b >= N) return { error: `"${w}": numbers go from 0 to ${N - 1}` };
    for (let i = a; ; i += a <= b ? 1 : -1) { rows.push(t[kind][i]); if (i === b) break; }
  }
  return { rows };
}

// "P1 CH2.6", "p1ch2.6", "1.2.6"; "P1 CH2" = the whole channel; without the
// controller ("CH2.6") both controllers' boards are given. A controller named
// once stays in force: "P2 CH1.1, CH1.2".
function parseBoards(t, text) {
  const rows = []; let ctrl = null;
  for (const part of text.split(/[,;\n]+/).map((s) => s.trim()).filter(Boolean)) {
    const items = part.match(/(?:P\s*\d+\W*)?CH\s*\d+(?:\s*\.\s*\d+)?|\d+\.\d+\.\d+/gi);
    const left = part.replace(/(?:P\s*\d+\W*)?CH\s*\d+(?:\s*\.\s*\d+)?|\d+\.\d+\.\d+/gi, '').trim();
    if (!items || left) return { error: `"${part}" is not a board: write P1 CH2.6 (or P1 CH2 for the whole channel)` };
    for (const it of items) {
      const m = /^(?:P\s*(\d+)\W*)?CH\s*(\d+)(?:\s*\.\s*(\d+))?$/i.exec(it) || /^(\d+)\.(\d+)\.(\d+)$/.exec(it);
      if (m[1] != null) ctrl = +m[1];
      const hit = rowsBy(t, 'board').filter((r) => r.board && (ctrl == null || r.ctrl === ctrl)
        && r.ch === +m[2] && (m[3] == null || r.pos === +m[3]));
      if (!hit.length) return { error: `${ctrl == null ? '' : `P${ctrl} `}CH${m[2]}${m[3] == null ? '' : `.${m[3]}`}: no filament is mapped there` };
      rows.push(...hit);
    }
  }
  return { rows };
}

export const parse = (t, kind, text) => (kind === 'board' ? parseBoards(t, text) : parseNumbers(t, kind, text));
export const format = (kind, rows) => rows.map((r) => (kind === 'board' ? r.board || 'unassigned' : r[kind])).join(', ');

// ---- live table -------------------------------------------------------------
let table = null, meta = { read: false, error: 'not read yet' };
const listeners = [];
export const numbers = () => table;
export const onNumbers = (fn) => listeners.push(fn);
export const userOfFid = (f) => (table && table.fid[f] ? table.fid[f].user : null);

// ---- ring position <-> FID, for drawing and for commanding -------------------
// The filament order read below (order[ring position] = FID) -- this module is
// its ONE reader; app.js and power.js used to keep their own copies. Until it
// has been read, fidOfRing/ringOfFid answer the identity: good for DRAWING only.
// Anything that commands hardware checks orderKnown() first (buildPlan does).
let ringToFid = null, fidToRing = null, orderRead = false, orderSerial = 0;
export const fidOfRing = (r) => (ringToFid ? ringToFid[r] : r);
export const ringOfFid = (f) => (fidToRing && fidToRing[f] != null ? fidToRing[f] : f);
export const orderKnown = () => orderRead;
export const orderArray = () => ringToFid;
// Goes up by one each time the order in force changes (the first read counts):
// a listener compares it to the value it last saw.
export const orderChanges = () => orderSerial;
function takeOrder(order) {
  const o = Array.isArray(order) && order.length === N ? order.map(Number) : null;   // null = natural order
  if (orderRead && JSON.stringify(o) === JSON.stringify(ringToFid)) return;
  ringToFid = o;
  fidToRing = o ? Object.fromEntries(o.map((fid, ring) => [fid, ring])) : null;
  orderRead = true;
  orderSerial += 1;
}

// Filament -> board id via the live ACTIVE-LIST mapping (mapping.js), not fixed
// wiring. Each controller packs its assigned filaments into slots 0-63 in
// ascending filament order. Derived from the per-filament controller assignment
// so it stays correct mid-edit (before Apply repopulates the server slot
// detail). Returns null when unassigned or overflowing the 64 slots.
/** Board positions on one channel. source: hardware (8-way mux per channel). unit: positions. */
const POSITIONS_PER_CHANNEL = 8;
/** Power slots of one controller. source: firmware active list. unit: slots. */
export const SLOTS_PER_CONTROLLER = CHANNELS_PER_CONTROLLER * POSITIONS_PER_CHANNEL;
export function filamentToBoard(i) {
  const get = ctState.filamentController;
  if (!get) return null;
  const c = get(i);
  if (c !== 0 && c !== 1) return null;        // unassigned
  let slot = 0;
  for (let g = 0; g < i; g++) if (get(g) === c) slot++;
  if (slot >= SLOTS_PER_CONTROLLER) return null;   // beyond the 64 power slots
  return { controller: c + 1, channel: Math.floor(slot / POSITIONS_PER_CHANNEL), mux: slot % POSITIONS_PER_CHANNEL };
}

export async function reloadNumbers() {
  const [o, m] = await Promise.all([getJ('/api/filament-order'), getJ('/api/mapping')]);
  if (o && o.ok) takeOrder(o.order);
  const t = o && o.ok && m && m.ok ? buildTable(o.order, m.mapping && m.mapping.filaments) : null;
  if (t) { table = t; meta = { read: true, error: null, setBy: o.set_by, mappingChanged: !!o.mapping_changed }; }
  else meta = { ...meta, error: (o && o.error) || (m && m.error) || 'the backend sent no usable order or mapping' };
  listeners.forEach((fn) => fn());
}

// ---- card -------------------------------------------------------------------
/** Card view modes: key -> tab label. source: design choice. unit: none */
const VIEWS = { user: 'User order', fid: 'FID order', board: 'By board' };
/** Per numbering field: [label, placeholder, tooltip]. source: design choice. unit: none */
const FIELDS = {
  board: ['Board', 'P1 CH2.6', 'Where the sub-board is plugged in. "P1 CH2" = the whole channel; "CH2.6" = that place on both controllers.'],
  fid: ['FID', '25 or 0-7, 16', 'Physical filament number: the dead list, the backend and the firmware use it.'],
  user: ['User', '25 or 0-7, 16', 'The number scripts use (after the filament order) = the position on the ring.'],
};
/** localStorage key of the chosen card view. source: design choice. unit: none */
const VIEW_KEY = 'ctgui.numView';
const el = (id) => document.getElementById(id);
let view = 'user', source = null, picked = [];      // source = the field last typed in

function convert() {
  const msg = el('numMsg'); picked = [];
  const text = source ? el(`num_${source}`).value.trim() : '';
  let err = null;
  if (text && table) {
    const r = parse(table, source, text);
    if (r.error) err = r.error; else picked = r.rows;
  }
  // a field that was not typed in never keeps the answer to an older question
  Object.keys(FIELDS).forEach((k) => { if (k !== source) el(`num_${k}`).value = picked.length ? format(k, picked) : ''; });
  const stale = meta.error ? `${meta.read ? 'Showing the last numbers read' : 'No numbers yet'}: ${meta.error}` : null;
  const warn = stale || (meta.mappingChanged ? 'The power mapping changed after this filament order was set: set the order again.' : null);
  msg.textContent = err || warn || '';
  msg.className = 'summary' + (err || warn ? ' bad' : '');
}

function renderGrid() {
  const grid = el('numGrid');
  if (!table) { grid.innerHTML = ''; el('numCounts').textContent = ''; return; }
  const on = new Set(picked), small = { user: 'U', fid: 'F' };
  grid.innerHTML = rowsBy(table, view).map((r) => {
    const name = { user: r.user, fid: r.fid, board: r.board ? `${r.ctrl}·${r.ch}.${r.pos}` : '—' };
    const rest = ['user', 'fid', 'board'].filter((k) => k !== view).map((k) => `<span>${small[k] || ''}${name[k]}</span>`).join('');
    return `<button type="button" class="num-cell${r.ctrl ? ` p${r.ctrl}` : ''}${r.user !== r.fid ? ' moved' : ''}${on.has(r) ? ' on' : ''}" data-fid="${r.fid}"`
      + ` title="User ${r.user} = FID ${r.fid} = ${r.board || 'no board'}"><b>${name[view]}</b>${rest}</button>`;
  }).join('');
  const moved = table.fid.filter((r) => r.user !== r.fid).length;
  el('numCounts').textContent = moved ? `${moved} where user ≠ FID` : 'user = FID for all';
}

export function initNumbering() {
  const host = el('numbersCard'); if (!host) return;
  try { const v = localStorage.getItem(VIEW_KEY); if (VIEWS[v]) view = v; } catch (e) { noteFailure('numbering: initNumbering', e); /* convenience only */ }
  host.innerHTML = `
    <p class="hint compact-hint">Type in any box; the other two follow. Lists and ranges work. Nothing here commands hardware.</p>
    <div class="num-fields">${Object.entries(FIELDS).map(([k, [name, ph, tip]]) =>
    `<label title="${tip.replace(/"/g, '&quot;')}">${name}<input id="num_${k}" type="text" placeholder="${ph}" autocomplete="off" spellcheck="false" data-nostick /></label>`).join('')}</div>
    <div id="numMsg" class="summary"></div>
    <div class="row compact num-tools">
      <div class="seg sm" id="numView">${Object.entries(VIEWS).map(([k, name]) =>
    `<button type="button" class="seg-btn${k === view ? ' active' : ''}" data-v="${k}">${name}</button>`).join('')}</div>
      <span class="hint">U = user · F = FID · 1·2.6 = P1 CH2.6 · <span class="num-key">yellow</span> = user ≠ FID · click a cell to look it up</span>
    </div>
    <div id="numGrid" class="num-grid"></div>`;
  Object.keys(FIELDS).forEach((k) => el(`num_${k}`).addEventListener('input', () => { source = k; convert(); renderGrid(); }));
  el('numView').addEventListener('click', (e) => {
    const b = e.target.closest('[data-v]'); if (!b) return;
    view = b.dataset.v;
    try { localStorage.setItem(VIEW_KEY, view); } catch (e) { noteFailure('numbering: initNumbering', e); /* convenience only */ }
    el('numView').querySelectorAll('.seg-btn').forEach((x) => x.classList.toggle('active', x === b));
    renderGrid();
  });
  el('numGrid').addEventListener('click', (e) => {
    const b = e.target.closest('[data-fid]'); if (!b) return;
    source = 'fid'; el('num_fid').value = b.dataset.fid;
    convert(); renderGrid();
  });
  let last = null;
  onNumbers(() => {
    // Rebuild only on a change: replacing cells under the pointer drops clicks.
    const sig = JSON.stringify([table && table.fid, meta]);
    if (sig === last) return;
    last = sig; convert(); renderGrid();
  });
  reloadNumbers();
  setInterval(() => { if (!document.hidden) reloadNumbers(); }, REFRESH_MS);
}
