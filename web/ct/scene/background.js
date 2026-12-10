// Instrument backdrop — deep radial gradient behind everything.

/** Inner radius of the backdrop gradient. source: design choice. unit: px */
const GRADIENT_INNER_R_PX = 8;
/** Outer gradient radius = longer canvas side / this. source: design choice. unit: ratio */
const GRADIENT_OUTER_DIVISOR = 1.25;
/** Position of the middle colour stop. source: design choice. unit: fraction 0-1 */
const GRADIENT_MID_STOP = 0.62;

export function drawBackground(r) {
  const ctx = r.ctx;
  const g = ctx.createRadialGradient(r._cx, r._cy, GRADIENT_INNER_R_PX, r._cx, r._cy, Math.max(r.cssW, r.cssH) / GRADIENT_OUTER_DIVISOR);
  g.addColorStop(0, '#0f1820');
  g.addColorStop(GRADIENT_MID_STOP, '#0a1016');
  g.addColorStop(1, '#05080b');
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, r.cssW, r.cssH);
}
