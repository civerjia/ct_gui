/*
 * Compact on-canvas readout for the current (active) filament:
 * index, angle, V, I, R (=V/I), P (=V·I), accumulated mAs — packed in two
 * columns with a state-colored accent bar.
 */

import { filamentBaseAngle, MV_PER_V, MVMA_PER_W } from '../constants.js';

/** HUD distance from the canvas top-left corner (both axes). source: design choice. unit: px */
const HUD_MARGIN_PX = 10;
/** HUD width. source: design choice. unit: px */
const HUD_W_PX = 150;
/** HUD inner padding. source: design choice. unit: px */
const HUD_PAD_PX = 8;
/** HUD line height. source: design choice. unit: px */
const HUD_LINE_H_PX = 14;
/** Text lines in the open HUD. source: design choice. unit: count */
const HUD_LINES = 5;
/** Horizontal padding of the folded chip around its label. source: design choice. unit: px */
const HUD_CHIP_PAD_PX = 16;
/** Height of the folded chip. source: design choice. unit: px */
const HUD_CHIP_H_PX = 20;
/** Corner radius of the folded chip. source: design choice. unit: px */
const HUD_CHIP_RADIUS_PX = 6;
/** Left inset of the folded-chip label. source: design choice. unit: px */
const HUD_CHIP_TEXT_INSET_PX = 9;
/** Corner radius of the open HUD. source: design choice. unit: px */
const HUD_RADIUS_PX = 7;
/** Corner radius of the state accent bar. source: design choice. unit: px */
const HUD_ACCENT_RADIUS_PX = 1.5;
/** Offset of the right text column from the left one. source: design choice. unit: px */
const HUD_COL_R_OFFSET_PX = 74;
/** Gap between a label and its value. source: design choice. unit: px */
const KV_GAP_PX = 5;
/** Fold button distance from the HUD right edge. source: design choice. unit: px */
const FOLD_BTN_INSET_PX = 18;
/** Offset of the fold glyph from the button corner (both axes). source: design choice. unit: px */
const FOLD_BTN_GLYPH_OFFSET_PX = 8;
/** Fold button side. source: design choice. unit: px */
const FOLD_BTN_SIZE_PX = 16;

export function drawHud(r) {
  const ctx = r.ctx, s = r.state;
  // show the hovered filament in any mode; fall back to the current/active one
  const idx = (s.hover != null && s.hover >= 0) ? s.hover : s.activeFilament;
  const f = (s.filaments && s.filaments[idx]) || { state: 1, voltage_mV: 0, current_mA: 0, mAs: 0 };
  const ang = filamentBaseAngle(idx) + (s.gantryAngle || 0);
  const V = f.voltage_mV / MV_PER_V;                   // V
  const I = f.current_mA;                           // mA
  const R = I > 0.5 ? f.voltage_mV / I : null;      // mV/mA = Ω
  const P = (f.voltage_mV * f.current_mA) / MVMA_PER_W;    // W
  const muted = 'rgba(150,170,182,0.6)';
  const neutral = 'rgba(195,208,214,0.95)';
  const sc = (s.stateColor && s.stateColor[f.state]) || '#888';

  // filament id -> board id: P(ower) 1-2 · CH(annel) 1-8 · B(oard) 1-8
  const hw = s.hwMap ? s.hwMap(idx) : null;
  const board = hw ? `P${hw.controller} · CH${hw.channel + 1} · B${hw.mux + 1}` : '—';

  const x = HUD_MARGIN_PX, y = HUD_MARGIN_PX, w = HUD_W_PX, pad = HUD_PAD_PX, lh = HUD_LINE_H_PX;
  const h = pad * 2 + lh * HUD_LINES;

  // folded: one chip, "FIL n ▸" -- the whole chip unfolds it
  if (r.opts.hudCollapsed) {
    ctx.font = '700 10.5px var(--mono, monospace)';
    const label = `FIL ${idx} ▸`;
    const cw = ctx.measureText(label).width + HUD_CHIP_PAD_PX, ch = HUD_CHIP_H_PX;
    ctx.fillStyle = 'rgba(8,13,18,0.62)';
    r._rrect(x, y, cw, ch, HUD_CHIP_RADIUS_PX); ctx.fill();
    ctx.fillStyle = sc; r._rrect(x, y, 3, ch, HUD_ACCENT_RADIUS_PX); ctx.fill();
    ctx.fillStyle = neutral; ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
    ctx.fillText(label, x + HUD_CHIP_TEXT_INSET_PX, y + ch / 2);
    r._hudToggle = { x, y, w: cw, h: ch };
    r._hudBox = { x, y, w: cw, h: ch };
    return;
  }
  ctx.fillStyle = 'rgba(8,13,18,0.74)';
  r._rrect(x, y, w, h, HUD_RADIUS_PX); ctx.fill();
  ctx.strokeStyle = 'rgba(120,150,162,0.28)'; ctx.lineWidth = 1; ctx.stroke();
  ctx.fillStyle = sc; r._rrect(x, y, 3, h, HUD_ACCENT_RADIUS_PX); ctx.fill();

  ctx.textBaseline = 'middle';
  const colL = x + pad, colR = x + pad + HUD_COL_R_OFFSET_PX;
  let yy = y + pad + lh / 2;

  // label + value, packed tight (value sits right after the label)
  const kv = (cx, label, val, col) => {
    ctx.font = '10.5px var(--mono, monospace)';
    ctx.textAlign = 'left'; ctx.fillStyle = muted;
    ctx.fillText(label, cx, yy);
    const lw = ctx.measureText(label).width;
    ctx.fillStyle = col; ctx.fillText(val, cx + lw + KV_GAP_PX, yy);
  };

  ctx.font = '700 10.5px var(--mono, monospace)';
  ctx.textAlign = 'left'; ctx.fillStyle = sc;
  ctx.fillText(`FIL ${idx}`, colL, yy);
  if (f.unregulated) {   // listed absent, output ON: say it where the eye lands first
    ctx.font = '800 10.5px var(--mono, monospace)'; ctx.fillStyle = '#ff5cb8';
    ctx.fillText('UNREG', colR, yy);
  } else kv(colR, 'θ', ang.toFixed(1) + '°', neutral);
  yy += lh;
  ctx.font = '700 10.5px var(--mono, monospace)';
  ctx.textAlign = 'left'; ctx.fillStyle = neutral;
  ctx.fillText(board, colL, yy); yy += lh;
  const na = !!f.absent;   // no board / controller offline: no numbers
  kv(colL, 'V', na ? '—' : V.toFixed(2) + ' V', '#5fd0bb');
  kv(colR, 'I', na ? '—' : I.toFixed(0) + ' mA', '#f2c14e'); yy += lh;
  kv(colL, 'R', na || R == null ? '—' : R.toFixed(1) + ' Ω', neutral);
  kv(colR, 'P', na ? '—' : P.toFixed(2) + ' W', neutral); yy += lh;
  kv(colL, 'mAs', f.mAs.toFixed(3), '#c48cff');
  const num = s.numbersOf && s.numbersOf(idx);   // FIL is the user number; this is the physical one
  kv(colR, 'FID', num ? String(num.fid) : '?', neutral);

  // fold button, top-right corner
  const bx = x + w - FOLD_BTN_INSET_PX, by = y + 3;
  ctx.font = '11px var(--mono, monospace)'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
  ctx.fillStyle = muted; ctx.fillText('▾', bx + FOLD_BTN_GLYPH_OFFSET_PX, by + FOLD_BTN_GLYPH_OFFSET_PX);
  r._hudToggle = { x: bx, y: by, w: FOLD_BTN_SIZE_PX, h: FOLD_BTN_SIZE_PX };
  r._hudBox = { x, y, w, h };   // ring labels stay out of it
}
