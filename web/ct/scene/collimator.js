// Collimator — a physical block INSIDE the source ring, over the 35-filament
// window, with one slit per covered filament; the active slit glows open.

import { CT, HALF_TURN_DEG } from '../constants.js';

/** Collimator body inner radius as a fraction of the source-ring radius. source: design choice. unit: fraction */
const BODY_R_IN_FRAC = 0.895;
/** Collimator body (and centre divider) outer radius as a fraction of the source-ring radius. source: design choice. unit: fraction */
const BODY_R_OUT_FRAC = 0.965;
/** Slit tick stroke width. source: design choice. unit: px */
const SLIT_LW_PX = 0.7;
/** Centre divider inner radius as a fraction of the source-ring radius. source: design choice. unit: fraction */
const DIVIDER_R_IN_FRAC = 0.85;
/** Centre divider stroke width. source: design choice. unit: px */
const DIVIDER_LW_PX = 1.8;

export function drawCollimator(r) {
  if (!r.opts.wedge) return;
  const ctx = r.ctx;
  const half = (CT.COVERAGE - 1) / 2;
  const cAng = r._collimatorAngle();
  const d0 = cAng - half * CT.STEP_DEG, d1 = cAng + half * CT.STEP_DEG;
  const rIn = CT.R_SOURCE * BODY_R_IN_FRAC, rOut = CT.R_SOURCE * BODY_R_OUT_FRAC;

  // body
  r._annulus(rIn, rOut, d0, d1);
  const grad = ctx.createRadialGradient(r._cx, r._cy, r._s(rIn), r._cx, r._cy, r._s(rOut));
  grad.addColorStop(0, 'rgba(46,58,66,0.95)');
  grad.addColorStop(1, 'rgba(28,38,45,0.95)');
  ctx.fillStyle = grad; ctx.fill();
  ctx.lineWidth = 1; ctx.strokeStyle = 'rgba(242,193,78,0.5)'; ctx.stroke();

  // slits — one neutral tick per covered filament (no colored boundary line)
  ctx.strokeStyle = 'rgba(10,16,22,0.8)'; ctx.lineWidth = SLIT_LW_PX;
  for (const i of r._windowIndices()) {
    const a = r._filamentAngle(i) * Math.PI / HALF_TURN_DEG; // rocks with the gantry
    ctx.beginPath();
    ctx.moveTo(r._x(rIn * Math.cos(a)), r._y(rIn * Math.sin(a)));
    ctx.lineTo(r._x(rOut * Math.cos(a)), r._y(rOut * Math.sin(a)));
    ctx.stroke();
  }

  // center divider — marks the collimator-center filament; stops short of the
  // filament dot so it doesn't touch the ring marker.
  const ca = cAng * Math.PI / HALF_TURN_DEG;
  const cIn = CT.R_SOURCE * DIVIDER_R_IN_FRAC, cOut = CT.R_SOURCE * BODY_R_OUT_FRAC;
  ctx.strokeStyle = 'rgba(242,193,78,0.95)'; ctx.lineWidth = DIVIDER_LW_PX;
  ctx.beginPath();
  ctx.moveTo(r._x(cIn * Math.cos(ca)), r._y(cIn * Math.sin(ca)));
  ctx.lineTo(r._x(cOut * Math.cos(ca)), r._y(cOut * Math.sin(ca)));
  ctx.stroke();
}
