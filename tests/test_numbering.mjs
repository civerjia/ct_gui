// board <-> FID <-> user conversion (web/numbering.js), with the rig's real
// non-identity order and mapping (2026-12-08).   node tests/test_numbering.mjs
import assert from 'node:assert/strict';
import { buildTable, parse, format, rowsBy, reloadNumbers, fidOfRing, ringOfFid, orderKnown, orderChanges } from '../web/numbering.js';

const r = (a, b) => Array.from({ length: b - a + 1 }, (_, i) => a + i);
const order = [16, 17, 19, 18, ...r(20, 23), ...r(8, 15), 0, 1, 3, 2, ...r(4, 7), ...r(24, 47),
  ...r(60, 71), 48, 49, ...r(51, 59), 72, 50, ...r(73, 95)];
const NEXT = [0, 0];   // alternating groups of 12, slots packed in FID order
const mapping = r(0, 95).map((f) => { const c = Math.floor(f / 12) % 2, s = NEXT[c]++;
  return { filament: f, controller: c, slot: s, channel: s >> 3, position: s & 7 }; });
const t = buildTable(order, mapping);
const go = (from, text, to) => { const x = parse(t, from, text); assert.ok(!x.error, x.error); return format(to, x.rows); };

// known boards on the rig
assert.equal(go('board', 'P1 CH2.6', 'fid'), '25');
assert.equal(go('board', 'P1 CH5.5', 'user'), '71');      // FID 72
assert.equal(go('user', '72', 'fid'), '50');              // dead P1 CH4.3
assert.equal(go('user', '72', 'board'), 'P1 CH4.3');
assert.equal(go('fid', '20', 'board'), 'P2 CH2.1');
// lists keep the typed order; ranges may run down
assert.equal(go('user', '0-3, 16', 'fid'), '16, 17, 19, 18, 0');
assert.equal(go('fid', '3 - 1', 'user'), '18, 19, 17');
// ways to write a board
for (const w of ['p1ch2.6', '1.2.6', 'P1 · CH2.6', 'P1.CH2.6']) assert.equal(go('board', w, 'fid'), '25', w);
assert.equal(go('board', 'CH2.6', 'board'), 'P1 CH2.6, P2 CH2.6');
assert.equal(go('board', 'P2 CH1.1, CH1.2', 'fid'), '12, 13');
assert.equal(go('board', 'P1 CH2', 'board'), r(1, 8).map((p) => `P1 CH2.${p}`).join(', '));
// every filament survives every round trip
for (const a of ['fid', 'user', 'board']) for (const b of ['fid', 'user', 'board'])
  for (const row of t.fid) assert.equal(parse(t, b, format(b, parse(t, a, format(a, [row])).rows)).rows[0], row);
for (const k of ['fid', 'user', 'board']) assert.equal(new Set(rowsBy(t, k)).size, 96);
// bad input is an error, never a wrong filament
for (const [k, w] of [['fid', '96'], ['fid', '-1'], ['user', '2.5'], ['user', 'x'], ['board', '25'], ['board', 'P3 CH1.1'],
  ['board', 'P1 CH7.1'], ['board', 'P1 CH1.9'], ['board', 'P1 CH1.1 foo']]) assert.ok(parse(t, k, w).error, `${k} ${w}`);
// no usable order = no table, never identity
assert.equal(buildTable(null, mapping), null);
assert.equal(buildTable(order.map(() => 0), mapping), null);
// an unmapped filament has no board
assert.equal(buildTable(order, mapping.filter((m) => m.filament !== 5)).fid[5].board, null);
// The ring <-> FID order: numbering.js is its one reader (app.js and power.js
// use it). Identity before the read (drawing only), not "known".
assert.equal(orderKnown(), false);
assert.equal(fidOfRing(7), 7);
let served = order;
globalThis.fetch = async (path) => ({ json: async () => (path === '/api/filament-order'
  ? { ok: true, order: served } : { ok: true, mapping: { filaments: mapping } }) });
await reloadNumbers();
assert.equal(orderKnown(), true);
const c1 = orderChanges();
for (let ring = 0; ring < 96; ring++) assert.equal(ringOfFid(fidOfRing(ring)), ring);
assert.equal(fidOfRing(0), order[0]);
await reloadNumbers();                       // same order again: no change
assert.equal(orderChanges(), c1);
served = [...order].reverse();               // a new order: one change, lookups follow it
await reloadNumbers();
assert.equal(orderChanges(), c1 + 1);
assert.equal(fidOfRing(0), order[95]);
console.log('ALL PASS');
