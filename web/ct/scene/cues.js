// Rotation cues — collimator-ring step direction arrow on the detector side,
// and the gantry rock indicator (fixed to the gantry home, +y).

import { CT, D2R, FILAMENT0_ANGLE_DEG } from '../constants.js';
import { GANTRY_MAX_DEFAULT_DEG } from '../constants.js';

/** Step-direction arrowhead length. source: design choice. unit: px */
const ARROW_HEAD_LEN_PX = 7;
/** Radius of the collimator-ring step arrow as a fraction of the detector-ring radius. source: design choice. unit: fraction */
const STEP_ARROW_R_FRAC = 0.78;
/** Half angular span of the step arrow either side of the detector. source: design choice. unit: deg */
const STEP_ARROW_HALF_SPAN_DEG = 14;
/** Gantry indicator radius beyond the outer band (clear of the index labels). source: design choice. unit: mm */
const GANTRY_RING_OFFSET_MM = 20;
/** Half length of the gantry-home tick. source: design choice. unit: mm */
const HOME_TICK_HALF_LEN_MM = 5;
/** Stroke width of the gantry-home tick. source: design choice. unit: px */
const HOME_TICK_LW_PX = 1.6;
/** Radius of the live gantry marker dot. source: design choice. unit: px */
const MARKER_R_PX = 3.2;
/** Gap between the gantry arc and its angle readout. source: design choice. unit: mm */
const READOUT_GAP_MM = 13;

function arrowHead(r, wx, wy, headingRad, color) {
  const ctx = r.ctx;
  const sx = r._x(wx), sy = r._y(wy), sh = -headingRad, len = ARROW_HEAD_LEN_PX, spread = 0.5;
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.moveTo(sx, sy);
  ctx.lineTo(sx - len * Math.cos(sh - spread), sy - len * Math.sin(sh - spread));
  ctx.lineTo(sx - len * Math.cos(sh + spread), sy - len * Math.sin(sh + spread));
  ctx.closePath(); ctx.fill();
}

function curvedArrow(r, radius, d0, d1, color, dir) {
  const ctx = r.ctx;
  ctx.strokeStyle = color; ctx.lineWidth = 2;
  r._annulusStroke(radius, d0, d1);
  const tip = d1 * D2R;
  arrowHead(r, radius * Math.cos(tip), radius * Math.sin(tip), tip + (dir > 0 ? Math.PI / 2 : -Math.PI / 2), color);
}

/**
 * Fixed gantry reference: filament-0 home at +y. The gantry rock is a
 * rotation about this frame, so the indicator lives here regardless of where
 * the collimator/detector are. source: CT hardware design (= FILAMENT0_ANGLE_DEG). unit: deg
 */
const GANTRY_REF = FILAMENT0_ANGLE_DEG;

export function drawRotationCues(r) {
  const ctx = r.ctx;

  // collimator-ring step direction (moves with the detector/collimator)
  const dir = r.state.collimatorDir || 1;
  curvedArrow(r, CT.R_DETECTOR * STEP_ARROW_R_FRAC, r._detectorAngle() - STEP_ARROW_HALF_SPAN_DEG * dir, r._detectorAngle() + STEP_ARROW_HALF_SPAN_DEG * dir, 'rgba(120,170,210,0.8)', dir);

  // gantry rock indicator — bound to the gantry frame (fixed at +y); sits well
  // outside the filament index labels (which are at outerR + 9).
  const g = r.state.gantryAngle || 0;
  const maxA = r.state.gantryMax || GANTRY_MAX_DEFAULT_DEG;
  const rad = r._outerR() + GANTRY_RING_OFFSET_MM;
  const radialTick = (deg, len, col, lw) => {
    const a = deg * D2R;
    ctx.strokeStyle = col; ctx.lineWidth = lw;
    ctx.beginPath();
    ctx.moveTo(r._x((rad - len) * Math.cos(a)), r._y((rad - len) * Math.sin(a)));
    ctx.lineTo(r._x((rad + len) * Math.cos(a)), r._y((rad + len) * Math.sin(a)));
    ctx.stroke();
  };
  // range arc + end ticks
  ctx.strokeStyle = 'rgba(154,167,176,0.45)'; ctx.lineWidth = 2;
  r._annulusStroke(rad, GANTRY_REF - maxA, GANTRY_REF + maxA);
  radialTick(GANTRY_REF - maxA, 3, 'rgba(154,167,176,0.55)', 1);
  radialTick(GANTRY_REF + maxA, 3, 'rgba(154,167,176,0.55)', 1);
  // 0° tick (gantry home)
  radialTick(GANTRY_REF, HOME_TICK_HALF_LEN_MM, 'rgba(214,224,228,0.9)', HOME_TICK_LW_PX);
  // live marker at home + gantry angle
  const cur = (GANTRY_REF + g) * D2R;
  ctx.fillStyle = '#ffd27a';
  ctx.beginPath(); ctx.arc(r._x(rad * Math.cos(cur)), r._y(rad * Math.sin(cur)), MARKER_R_PX, 0, 2 * Math.PI); ctx.fill();

  // gantry angle readout — in world space above the arc, with a clear gap so it
  // never lands on the indicator/marker
  ctx.fillStyle = 'rgba(225,234,238,0.92)';
  ctx.font = '700 11px var(--mono, monospace)';
  ctx.textAlign = 'center'; ctx.textBaseline = 'bottom';
  ctx.fillText(`gantry ${g >= 0 ? '+' : ''}${g.toFixed(1)}°`, r._x(0), r._y(rad + READOUT_GAP_MM));
}
