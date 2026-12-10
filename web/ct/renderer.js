/*
 * CTGeometry — the renderer core.
 *
 * Owns the canvas, the world↔screen transform, the low-level drawing
 * primitives, and the machine-geometry helpers. The actual scene (filaments,
 * collimator, detector, beam, cues, HUD) lives in ./scene/* modules; draw()
 * just composes them in z-order. Each scene module is a pure function of the
 * renderer instance, so they share the primitives without inheritance.
 */

import { CT, D2R, DEG_PER_TURN, HALF_TURN_DEG, mod, filamentBaseAngle } from './constants.js';
import { drawBackground } from './scene/background.js';
import { drawFilaments } from './scene/filaments.js';
import { drawCollimator } from './scene/collimator.js';
import { drawDetectorRing, drawFOV, drawDetector } from './scene/detector.js';
import { drawBeam } from './scene/beam.js';
import { drawRotationCues } from './scene/cues.js';
import { drawHud } from './scene/hud.js';
import { sizeCanvas } from '../dom.js';

/** Smallest canvas side. source: design choice. unit: px */
const MIN_CANVAS_PX = 320;
/** World margin beyond the outer band for filament labels, gantry indicator and readout. source: design choice. unit: mm */
const WORLD_MARGIN_MM = 48;
/** Source-ring outline stroke width. source: design choice. unit: px */
const SOURCE_RING_LW_PX = 1.2;
/** Glow blur of a radial bar. source: design choice. unit: px */
const BAR_GLOW_BLUR_PX = 10;
/** Hit-test margin inside the source ring and outside the outer band. source: design choice. unit: mm */
const HIT_MARGIN_MM = 6;
/** Initial (infinite) best angular distance of the hit-test search. source: sentinel. unit: deg */
const HIT_DIST_INIT_DEG = 1e9;
/** Offset (3 half turns) that keeps the hit-test angle difference positive before the modulo. source: geometry. unit: deg */
const ANGLE_WRAP_OFFSET_DEG = 540;
/** Hit-test slack beyond half a filament step. source: design choice. unit: deg */
const HIT_SLACK_DEG = 0.3;

export class CTGeometry {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.dpr = Math.max(1, window.devicePixelRatio || 1);
    this.opts = { beam: true, indices: false, wedge: true, detGrid: true };
    this.state = null;
    new ResizeObserver(() => this._resize()).observe(canvas.parentElement);
    this._resize();
  }

  setOptions(o) { Object.assign(this.opts, o); this.draw(); }
  update(state) { this.state = state; this.draw(); }

  // radii of the two spectrum bands (mm), both growing outward from the ring
  _bands() {
    const masBase = CT.R_SOURCE + CT.MAS_GAP;
    const masTop = masBase + CT.MAS_LEN;
    const viBase = masTop + CT.BAND_GAP;
    const viTop = viBase + CT.VI_LEN;
    return { masBase, masTop, viBase, viTop, outer: viTop };
  }
  _outerR() { return this._bands().outer; }

  _resize() {
    const box = this.canvas.parentElement.getBoundingClientRect();
    const w = Math.max(MIN_CANVAS_PX, box.width), h = Math.max(MIN_CANVAS_PX, box.height);
    sizeCanvas(this.canvas, w, h, this.dpr);
    this.cssW = w; this.cssH = h;
    const worldR = this._outerR() + WORLD_MARGIN_MM; // room for filament labels + gantry indicator + readout
    this.scale = Math.min(w, h) / (2 * worldR);
    this.draw();
  }

  // screen (css px) -> world (mm), plus polar form for drag hit-testing
  screenToWorld(cssX, cssY) {
    const x = (cssX - this._cx) / this.scale;
    const y = -(cssY - this._cy) / this.scale;
    return { x, y, r: Math.hypot(x, y), ang: Math.atan2(y, x) / D2R };
  }

  // world (mm) -> screen (css px); y flipped
  _x(x) { return this.cssW / 2 + x * this.scale; }
  _y(y) { return this.cssH / 2 - y * this.scale; }
  _s(v) { return v * this.scale; }
  get _cx() { return this.cssW / 2; }
  get _cy() { return this.cssH / 2; }

  draw() {
    const ctx = this.ctx;
    ctx.save();
    ctx.scale(this.dpr, this.dpr);
    ctx.clearRect(0, 0, this.cssW, this.cssH);

    drawBackground(this);
    // HUD right above the background: the ring, beam and filaments draw OVER
    // it, so it never hides them (2026-11-23).
    if (this.state) drawHud(this);
    drawDetectorRing(this);
    drawFOV(this);
    if (this.state) {
      drawCollimator(this);
      drawDetector(this);
      drawBeam(this);
      drawFilaments(this);
      drawRotationCues(this);
    }
    this._ring(CT.R_SOURCE, 'rgba(150,170,180,0.28)', SOURCE_RING_LW_PX);
    ctx.restore();
  }

  // The HUD's fold toggle (set by drawHud): the ▾ button when open, the whole
  // chip when folded. Only that spot takes the click, so dragging over the
  // rest of the HUD still moves the geometry underneath.
  hudToggleAt(cssX, cssY) {
    const t = this._hudToggle;
    return !!t && cssX >= t.x && cssX <= t.x + t.w && cssY >= t.y && cssY <= t.y + t.h;
  }
  setHudCollapsed(on) {
    this.opts.hudCollapsed = !!on;
    this.draw();
  }

  // --- primitives -------------------------------------------------------------
  _rrect(x, y, w, h, r) {
    const ctx = this.ctx;
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  _ring(r, color, lw) {
    const ctx = this.ctx;
    ctx.strokeStyle = color; ctx.lineWidth = lw;
    ctx.beginPath(); ctx.arc(this._cx, this._cy, this._s(r), 0, 2 * Math.PI); ctx.stroke();
  }
  // Closed path through world points [{x, y}, ...] (mm); the caller fills/strokes.
  _polygonPath(pts) {
    const ctx = this.ctx;
    ctx.beginPath();
    pts.forEach((p, i) => (i ? ctx.lineTo : ctx.moveTo).call(ctx, this._x(p.x), this._y(p.y)));
    ctx.closePath();
  }
  // Linear gradient between world points p0 -> p1 with stops [[offset, color], ...].
  _linearGradient(p0, p1, stops) {
    const g = this.ctx.createLinearGradient(this._x(p0.x), this._y(p0.y), this._x(p1.x), this._y(p1.y));
    for (const [off, color] of stops) g.addColorStop(off, color);
    return g;
  }
  // Arc of radius r (mm) from d0 to d1 degrees, counter-clockwise on screen.
  _arcPath(r, d0, d1, ccw) {
    this.ctx.arc(this._cx, this._cy, this._s(r), -d0 * D2R, -d1 * D2R, ccw);
  }
  _annulusStroke(r, d0, d1) {
    this.ctx.beginPath();
    this._arcPath(r, d0, d1, true);
    this.ctx.stroke();
  }
  // Closed path of the ring sector rIn..rOut between d0 and d1 (caller fills).
  _annulus(rIn, rOut, d0, d1) {
    this.ctx.beginPath();
    this._arcPath(rOut, d0, d1, true);
    this._arcPath(rIn, d1, d0, false);
    this.ctx.closePath();
  }

  // radial bar centered at tangential offset `off` (mm), r0->r1, optional glow
  _radialBar(angDeg, r0, r1, halfW, off, fill, glow) {
    const ctx = this.ctx;
    const a = angDeg * D2R, ca = Math.cos(a), sa = Math.sin(a);
    const tx = -sa, ty = ca;
    const pt = (r, s) => [this._x(r * ca + s * tx), this._y(r * sa + s * ty)];
    const [ax, ay] = pt(r0, off - halfW);
    const [bx, by] = pt(r0, off + halfW);
    const [cx, cy] = pt(r1, off + halfW);
    const [dx, dy] = pt(r1, off - halfW);
    if (glow) { ctx.shadowColor = glow; ctx.shadowBlur = BAR_GLOW_BLUR_PX; }
    ctx.fillStyle = fill;
    ctx.beginPath();
    ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.lineTo(cx, cy); ctx.lineTo(dx, dy);
    ctx.closePath(); ctx.fill();
    ctx.shadowBlur = 0;
  }

  // --- machine-geometry helpers ----------------------------------------------
  // The gantry rock rotates the whole imaging assembly (filaments + collimator
  // + detector + beam) rigidly, so everything stays aligned and the rotation is
  // visible. _gantry() is that shared rotation offset (deg).
  _gantry() { return this.state ? (this.state.gantryAngle || 0) : 0; }
  _filamentAngle(i) { return filamentBaseAngle(i) + this._gantry(); }
  _filamentPos(i) {
    const a = this._filamentAngle(i) * D2R;
    return { x: CT.R_SOURCE * Math.cos(a), y: CT.R_SOURCE * Math.sin(a) };
  }
  _windowIndices() {
    const half = (CT.COVERAGE - 1) / 2, c = this.state.collimatorCenter, out = [];
    for (let k = -half; k <= half; k++) out.push(mod(c + k, CT.N_FILAMENTS));
    return out;
  }
  _collimatorAngle() { return filamentBaseAngle(this.state.collimatorCenter) + this._gantry(); }
  _detectorAngle() { return this._collimatorAngle() + HALF_TURN_DEG; }
  _detectorCenter() {
    const a = this._detectorAngle() * D2R;
    return { x: CT.R_DETECTOR * Math.cos(a), y: CT.R_DETECTOR * Math.sin(a) };
  }

  // map a canvas px to the nearest filament index, or -1 if off the source ring
  hitTest(cssX, cssY) {
    if (!this.state) return -1;
    const { r, ang } = this.screenToWorld(cssX, cssY);
    if (r < CT.R_SOURCE - HIT_MARGIN_MM || r > this._bands().outer + HIT_MARGIN_MM) return -1;
    let best = -1, bestd = HIT_DIST_INIT_DEG;
    for (let i = 0; i < CT.N_FILAMENTS; i++) {
      const d = Math.abs(((this._filamentAngle(i) - ang + ANGLE_WRAP_OFFSET_DEG) % DEG_PER_TURN) - HALF_TURN_DEG);
      if (d < bestd) { bestd = d; best = i; }
    }
    return bestd <= CT.STEP_DEG / 2 + HIT_SLACK_DEG ? best : -1;
  }
}
