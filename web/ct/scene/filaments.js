/*
 * Filament-ring spectrum.
 *
 * Per filament: a state-colored marker on the source ring (color = firmware
 * PowerState) plus two outward bands — inner mAs (violet), outer V+I (teal/
 * amber). Dim baseline stubs keep the ring reading full. Index labels every 24
 * filaments (0/24/48/72); the "indices" option adds one every 4. No band text
 * labels (the colors are explained in the page legend).
 */

import { CT, D2R, clamp01 } from '../constants.js';

/** Tangential offset of the V and I bars either side of the filament. source: design choice. unit: mm */
const BAR_OFFSET_MM = 3.1;
/** Half width of the mAs bar. source: design choice. unit: mm */
const MAS_BAR_HALF_W_MM = 2.5;
/** Smallest fraction of full scale that still draws a value bar. source: design choice. unit: fraction */
const BAR_MIN_FRAC = 0.004;
/** Radius of the red ring around a hardware-dead filament. source: design choice. unit: px */
const HW_DEAD_RING_R_PX = 5;
/** Stroke width of the ring around a hardware-dead filament. source: design choice. unit: px */
const HW_DEAD_RING_LW_PX = 1.2;
/** Stroke width of the cross of a hardware-dead filament. source: design choice. unit: px */
const HW_DEAD_X_LW_PX = 1.6;
/** Stroke width of the cross of a plan-disabled filament. source: design choice. unit: px */
const DEAD_X_LW_PX = 1.3;
/** Radius of the hollow ring of a no-HV filament. source: design choice. unit: px */
const NOHV_RING_R_PX = 3.2;
/** Stroke width of the hollow ring of a no-HV filament. source: design choice. unit: px */
const NOHV_RING_LW_PX = 1.4;
/** Radius of the state dot of the active filament. source: design choice. unit: px */
const ACTIVE_DOT_R_PX = 4.4;
/** Radius of the hollow dot of an absent filament. source: design choice. unit: px */
const ABSENT_DOT_R_PX = 2.4;
/** Stroke width of the hover arcs. source: design choice. unit: px */
const HOVER_LW_PX = 1.4;
/** Glow blur around the active filament dot. source: design choice. unit: px */
const ACTIVE_GLOW_BLUR_PX = 14;
/** Stroke width of the orange lost-board ring. source: design choice. unit: px */
const LOST_RING_LW_PX = 2.2;
/** Stroke width of the magenta unregulated ring. source: design choice. unit: px */
const UNREG_RING_LW_PX = 2.4;
/** Radial distance of the index labels beyond the V/I band. source: design choice. unit: mm */
const LABEL_OFFSET_MM = 9;
/** Horizontal clearance kept between ring labels and the HUD box. source: design choice. unit: px */
const HUD_AVOID_PAD_X_PX = 8;
/** Vertical clearance kept between ring labels and the HUD box. source: design choice. unit: px */
const HUD_AVOID_PAD_Y_PX = 6;

/** Index-label spacing: one label per quarter ring (0/24/48/72). source: CT.N_FILAMENTS / 4. unit: filaments */
const LABEL_EVERY = CT.N_FILAMENTS / 4;

export function drawFilaments(r) {
  const s = r.state, ctx = r.ctx;
  const covered = new Set(r._windowIndices());
  const fil = s.filaments || [];
  const { masBase, masTop, viBase, viTop } = r._bands();

  // band guide rings (baseline + full-scale)
  r._ring(masBase, 'rgba(154,110,210,0.20)', 1);
  r._ring(masTop, 'rgba(154,110,210,0.07)', 1);
  r._ring(viBase, 'rgba(120,150,162,0.22)', 1);
  r._ring(viTop, 'rgba(120,150,162,0.07)', 1);

  const offV = -BAR_OFFSET_MM, offI = BAR_OFFSET_MM, hw = 2.0, hwM = MAS_BAR_HALF_W_MM;

  for (let i = 0; i < CT.N_FILAMENTS; i++) {
    const f = fil[i] || { state: 1, voltage_mV: 0, current_mA: 0, mAs: 0 };
    const a = r._filamentAngle(i); // rocks with the gantry
    const isActive = i === s.activeFilament;
    const isHover = i === s.hover;

    // dead/disabled filament: a hollow gray ✕ on the ring, no bars
    // hwDead (the backend's enforced dead mask) is a red ✕ in a ring, so it
    // never reads like a plan-disabled/absent filament or a STOP marker.
    if (f.dead) {
      const p = r._filamentPos(i), sx = r._x(p.x), sy = r._y(p.y), d = 3;
      if (f.hwDead) {
        ctx.strokeStyle = 'rgba(255,93,93,0.95)'; ctx.lineWidth = HW_DEAD_RING_LW_PX;
        ctx.beginPath(); ctx.arc(sx, sy, HW_DEAD_RING_R_PX, 0, 2 * Math.PI); ctx.stroke();
        ctx.lineWidth = HW_DEAD_X_LW_PX;
      } else {
        ctx.strokeStyle = 'rgba(120,130,138,0.85)'; ctx.lineWidth = DEAD_X_LW_PX;
      }
      ctx.beginPath();
      ctx.moveTo(sx - d, sy - d); ctx.lineTo(sx + d, sy + d);
      ctx.moveTo(sx + d, sy - d); ctx.lineTo(sx - d, sy + d);
      ctx.stroke();
      if (isHover) { ctx.strokeStyle = 'rgba(255,255,255,0.5)'; r._annulusStroke(masBase, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2); }
      continue;
    }

    // noHv: heats normally but fires no HV pulse — show heating bars + hollow ring circle
    if (f.noHv) {
      r._radialBar(a, viBase, viBase + 2, hw, offV, 'rgba(120,150,162,0.16)');
      r._radialBar(a, viBase, viBase + 2, hw, offI, 'rgba(120,150,162,0.16)');
      r._radialBar(a, masBase, masBase + 2, hwM, 0, 'rgba(154,110,210,0.16)');
      const vFrac = clamp01(f.voltage_mV / s.vMax), iFrac = clamp01(f.current_mA / s.iMax);
      if (vFrac > BAR_MIN_FRAC) r._radialBar(a, viBase, viBase + CT.VI_LEN * vFrac, hw, offV, '#3fb6a0');
      if (iFrac > BAR_MIN_FRAC) r._radialBar(a, viBase, viBase + CT.VI_LEN * iFrac, hw, offI, '#f2c14e');
      const p = r._filamentPos(i), sx = r._x(p.x), sy = r._y(p.y);
      ctx.strokeStyle = 'rgba(100,170,240,0.75)'; ctx.lineWidth = NOHV_RING_LW_PX;
      ctx.beginPath(); ctx.arc(sx, sy, NOHV_RING_R_PX, 0, 2 * Math.PI); ctx.stroke();
      if (isHover) { ctx.strokeStyle = 'rgba(255,255,255,0.5)'; r._annulusStroke((masBase + viTop) / 2, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2); }
      continue;
    }

    // noHeat: fires HV but gets no heating deltas (always at idle) — amber dot, no heating bars
    if (f.noHeat) {
      const p = r._filamentPos(i), sx = r._x(p.x), sy = r._y(p.y);
      const rad = isActive ? ACTIVE_DOT_R_PX : 3;
      ctx.fillStyle = isActive ? 'rgba(242,140,50,1.0)' : 'rgba(210,140,60,0.75)';
      ctx.beginPath(); ctx.arc(sx, sy, rad, 0, 2 * Math.PI); ctx.fill();
      if (isHover) { ctx.strokeStyle = 'rgba(255,255,255,0.5)'; ctx.lineWidth = HOVER_LW_PX; r._annulusStroke((masBase + viTop) / 2, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2); }
      continue;
    }

    // absent (no board / controller not connected): a hollow dim dot and no
    // bars -- never the last numbers of a board that is not there
    if (f.absent) {
      r._radialBar(a, viBase, viBase + 2, hw, offV, 'rgba(120,150,162,0.10)');
      r._radialBar(a, viBase, viBase + 2, hw, offI, 'rgba(120,150,162,0.10)');
      const p = r._filamentPos(i), sx = r._x(p.x), sy = r._y(p.y);
      ctx.strokeStyle = 'rgba(120,130,138,0.45)'; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.arc(sx, sy, ABSENT_DOT_R_PX, 0, 2 * Math.PI); ctx.stroke();
      if (isHover) { ctx.strokeStyle = 'rgba(255,255,255,0.5)'; ctx.lineWidth = HOVER_LW_PX; r._annulusStroke((masBase + viTop) / 2, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2); }
      continue;
    }

    // dim baseline stubs so the ring always reads full
    r._radialBar(a, viBase, viBase + 2, hw, offV, 'rgba(120,150,162,0.16)');
    r._radialBar(a, viBase, viBase + 2, hw, offI, 'rgba(120,150,162,0.16)');
    r._radialBar(a, masBase, masBase + 2, hwM, 0, 'rgba(154,110,210,0.16)');

    // value bars (grow outward)
    const vFrac = clamp01(f.voltage_mV / s.vMax);
    const iFrac = clamp01(f.current_mA / s.iMax);
    const mFrac = clamp01(f.mAs / s.mAsMax);
    const glowV = isActive ? 'rgba(63,182,160,0.9)' : null;
    const glowI = isActive ? 'rgba(242,193,78,0.9)' : null;
    if (vFrac > BAR_MIN_FRAC) r._radialBar(a, viBase, viBase + CT.VI_LEN * vFrac, hw, offV, '#3fb6a0', glowV);
    if (iFrac > BAR_MIN_FRAC) r._radialBar(a, viBase, viBase + CT.VI_LEN * iFrac, hw, offI, '#f2c14e', glowI);
    if (mFrac > BAR_MIN_FRAC) r._radialBar(a, masBase, masBase + CT.MAS_LEN * mFrac, hwM, 0,
      isActive ? '#c48cff' : '#9a6ed2');

    // hover indicators: the slot arc (between the rings) plus a second arc on
    // the mAs-ring side, close to the filament
    if (isHover) {
      ctx.strokeStyle = 'rgba(255,255,255,0.6)'; ctx.lineWidth = HOVER_LW_PX;
      r._annulusStroke((masBase + viTop) / 2, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2);
      r._annulusStroke(masBase, a - CT.STEP_DEG / 2, a + CT.STEP_DEG / 2);
    }

    // state marker on the source ring
    const color = (s.stateColor && s.stateColor[f.state]) || '#888';
    const p = r._filamentPos(i);
    const sx = r._x(p.x), sy = r._y(p.y);
    const rad = isActive ? ACTIVE_DOT_R_PX : 3;
    if (isActive) { ctx.shadowColor = 'rgba(255,93,93,0.9)'; ctx.shadowBlur = ACTIVE_GLOW_BLUR_PX; }
    ctx.fillStyle = color;
    ctx.beginPath(); ctx.arc(sx, sy, rad, 0, 2 * Math.PI); ctx.fill();
    ctx.shadowBlur = 0;
    if (covered.has(i) && !isActive) { ctx.strokeStyle = 'rgba(242,193,78,0.7)'; ctx.lineWidth = 1; ctx.stroke(); }
    // lost board / dark channel: a thick orange ring -- its state above is
    // only the last one known, the board is not answering right now.
    if (f.lost) {
      ctx.strokeStyle = '#ff7a1a'; ctx.lineWidth = LOST_RING_LW_PX;
      ctx.beginPath(); ctx.arc(sx, sy, rad + 3, 0, 2 * Math.PI); ctx.stroke();
    }
    // UNREGULATED: listed absent by the firmware, output read ON -- its real
    // V/I bars are drawn above; this ring says nobody is regulating them.
    if (f.unregulated) {
      ctx.strokeStyle = '#e0309a'; ctx.lineWidth = UNREG_RING_LW_PX; ctx.setLineDash([3, 2]);
      ctx.beginPath(); ctx.arc(sx, sy, rad + 4, 0, 2 * Math.PI); ctx.stroke();
      ctx.setLineDash([]);
    }
  }
  drawLabels(r, viTop + LABEL_OFFSET_MM);
}

// Number labels, for every kind of filament (dead ones too). What is written is
// opts.labelKind: 'user' (= ring position, the default), 'fid' or 'board'; the
// filaments never move. User numbers run in order, so every 24th (every 4th
// with "indices") is enough; FIDs do not, so all are written.
function drawLabels(r, lr) {
  const s = r.state, ctx = r.ctx, kind = r.opts.labelKind || 'user';
  ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
  for (let i = 0; i < CT.N_FILAMENTS; i++) {
    const isActive = i === s.activeFilament, major = i % LABEL_EVERY === 0;
    const every = kind === 'fid' ? 1 : kind === 'board' ? 2 : r.opts.indices ? 4 : LABEL_EVERY;
    if (i % every && !isActive) continue;
    const n = kind === 'user' ? null : s.numbersOf && s.numbersOf(i);
    const text = kind === 'user' ? String(i) : !n ? '?' : kind === 'fid' ? String(n.fid) : n.board ? `${n.ch}.${n.pos}` : '—';
    const ar = r._filamentAngle(i) * D2R;
    const x = r._x(lr * Math.cos(ar)), y = r._y(lr * Math.sin(ar)), h = r._hudBox;
    if (h && x > h.x - HUD_AVOID_PAD_X_PX && x < h.x + h.w + HUD_AVOID_PAD_X_PX && y > h.y - HUD_AVOID_PAD_Y_PX && y < h.y + h.h + HUD_AVOID_PAD_Y_PX) continue;   // keep the readout legible; fold it to see these
    ctx.fillStyle = isActive ? '#ff9a9a' : kind === 'board' && n && n.ctrl === 2 ? 'rgba(242,193,78,0.85)' : 'rgba(170,190,200,0.8)';
    ctx.font = `${major ? '700 ' : ''}9px monospace`;
    ctx.fillText(text, x, y);
  }
}
