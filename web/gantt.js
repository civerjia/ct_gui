/*
 * Schedule Gantt — the bound schedule as filament-rows × trigger-timeline.
 *
 * Each filament (Y) gets a horizontal ACTIVE bar over the trigger span it's
 * heated (from the derived heating plan), with emission pulses as ticks inside
 * it. The gap between a bar's start and its first tick IS the settle lead; the
 * tail past the last tick is the hold. A vertical playhead marks the live
 * trigger. Scroll to zoom (around the cursor), drag to pan, double-click resets.
 */

import { CT } from './ct/constants.js';
/** Filaments on the ring (CT.N_FILAMENTS, ct/constants.js -- the GUI's one copy). unit: filaments. */
const N = CT.N_FILAMENTS;

// ---- layout / drawing constants (design choices) ----------------------------
/** Fixed canvas height. source: design choice. unit: css px */
const CANVAS_HEIGHT_PX = 240;
/** Minimum canvas width. source: design choice. unit: css px */
const CANVAS_MIN_WIDTH_PX = 280;
/** Plot margins around the bars (left holds the filament labels). source: design choice. unit: css px */
const MARGIN_LEFT_PX = 30, MARGIN_RIGHT_PX = 8, MARGIN_TOP_PX = 6, MARGIN_BOTTOM_PX = 16;
/** Smallest zoomed-in span of the trigger axis. source: design choice. unit: triggers */
const MIN_SPAN_TRIGGERS = 20;
/** Zoom factor per wheel notch (zoom in multiplies the span by it, out divides). source: design choice. unit: ratio */
const WHEEL_ZOOM_FACTOR = 0.82;
/** First filament of the P2 band shaded on the plot (P1 = 0-47, P2 = 48-95). source: design choice. unit: filament index */
const P2_FIRST_FILAMENT = 48;
/** Bar top inset and bar height as a fraction of the row height. source: design choice. unit: ratio of row height */
const BAR_INSET_FRAC = 0.15, BAR_HEIGHT_FRAC = 0.7;
/** Minimum drawn width of an emission burst. source: design choice. unit: px */
const MIN_BURST_W_PX = 0.6;
/** Spacing of the filament axis labels. source: design choice. unit: filaments */
const AXIS_LABEL_STEP = 24;
/** Gap between the filament axis labels and the plot. source: design choice. unit: px */
const AXIS_LABEL_GAP_PX = 4;
/** Offset of the 'P2' tag from the plot's left edge and below the band's top. source: design choice. unit: px */
const P2_TAG_DX_PX = 2, P2_TAG_DY_PX = 7;
/** Trigger tick labels keep this far from the plot edges. source: design choice. unit: px */
const TICK_LABEL_EDGE_PX = 8;
/** Gap between the plot's bottom margin and the trigger tick labels. source: design choice. unit: px */
const TICK_LABEL_DY_PX = 3;
/** Hover label: horizontal text padding total, offset right of the cursor, box height, text inset. source: design choice. unit: px */
const HOVER_PAD_PX = 10, HOVER_DX_PX = 6, HOVER_BOX_H_PX = 15, HOVER_TEXT_INSET_PX = 5;

export class ScheduleGantt {
  static HEIGHT = CANVAS_HEIGHT_PX;

  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.dpr = Math.max(1, window.devicePixelRatio || 1);
    this.state = null;
    this.hover = null;
    this._len = 0;
    this.v0 = 0;          // view start (trigger)
    this.vSpan = null;    // visible span (triggers); null = uninitialized
    this._pan = null;
    new ResizeObserver(() => this._resize()).observe(canvas.parentElement);
    canvas.addEventListener('mousemove', (e) => this._onMove(e));
    canvas.addEventListener('mousedown', (e) => this._onDown(e));
    window.addEventListener('mouseup', () => this._onUp());
    canvas.addEventListener('mouseleave', () => { if (!this._pan) { this.hover = null; this.draw(); } });
    canvas.addEventListener('wheel', (e) => this._onWheel(e), { passive: false });
    canvas.addEventListener('dblclick', () => { this.v0 = 0; this.vSpan = this._len; this.draw(); });
    this._resize();
  }

  update(state) {
    // Frame-fit only on first paint (or when the schedule emptied). On a mere
    // length change, keep the user's pan/zoom — _clampView() below re-clamps it
    // to the new length — so a live-growing schedule doesn't snap back each tick.
    if (this.vSpan == null || !state.len) { this.v0 = 0; this.vSpan = state.len; }
    this._len = state.len;
    this.state = state;
    this._clampView();
    this.draw();
  }

  _resize() {
    const w = Math.max(CANVAS_MIN_WIDTH_PX, this.canvas.parentElement.getBoundingClientRect().width);
    const h = ScheduleGantt.HEIGHT;
    if (this.cssW === w && this.cssH === h) return;
    this.canvas.width = Math.round(w * this.dpr);
    this.canvas.height = Math.round(h * this.dpr);
    this.canvas.style.width = w + 'px';
    this.canvas.style.height = h + 'px';
    this.cssW = w; this.cssH = h;
    this.draw();
  }

  get _m() { return { l: MARGIN_LEFT_PX, r: MARGIN_RIGHT_PX, t: MARGIN_TOP_PX, b: MARGIN_BOTTOM_PX }; }
  get _plotW() { const m = this._m; return this.cssW - m.l - m.r; }
  _x(t) { return this._m.l + ((t - this.v0) / this.vSpan) * this._plotW; }
  _t(px) { return this.v0 + ((px - this._m.l) / this._plotW) * this.vSpan; }
  _y(f) { const m = this._m; return m.t + (f / N) * (this.cssH - m.t - m.b); }
  get _rowH() { const m = this._m; return (this.cssH - m.t - m.b) / N; }

  _clampView() {
    const len = this._len || 1;
    const minSpan = Math.min(MIN_SPAN_TRIGGERS, len);
    this.vSpan = Math.max(minSpan, Math.min(this.vSpan || len, len));
    this.v0 = Math.max(0, Math.min(this.v0, len - this.vSpan));
  }

  _onWheel(e) {
    if (!this.state) return;
    e.preventDefault();
    const mx = e.clientX - this.canvas.getBoundingClientRect().left;
    const tAt = this._t(mx);
    this.vSpan *= e.deltaY < 0 ? WHEEL_ZOOM_FACTOR : 1 / WHEEL_ZOOM_FACTOR;
    this._clampView();
    this.v0 = tAt - ((mx - this._m.l) / this._plotW) * this.vSpan; // keep cursor trigger fixed
    this._clampView();
    this.draw();
  }

  _onDown(e) {
    if (!this.state) return;
    const mx = e.clientX - this.canvas.getBoundingClientRect().left;
    this._pan = { mx, v0: this.v0 };
    this.canvas.style.cursor = 'grabbing';
  }
  _onUp() { if (this._pan) { this._pan = null; this.canvas.style.cursor = ''; } }

  _onMove(e) {
    if (!this.state) return;
    const rect = this.canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    if (this._pan) {
      this.v0 = this._pan.v0 - ((mx - this._pan.mx) / this._plotW) * this.vSpan;
      this._clampView();
      this.draw();
      return;
    }
    const m = this._m;
    const f = Math.floor((my - m.t) / this._rowH);
    const t = Math.round(this._t(mx));
    this.hover = (f >= 0 && f < N && mx >= m.l && t >= 0 && t <= this._len) ? { f, t, mx } : null;
    this.draw();
  }

  draw() {
    const ctx = this.ctx;
    ctx.save();
    ctx.scale(this.dpr, this.dpr);
    ctx.clearRect(0, 0, this.cssW, this.cssH);
    ctx.fillStyle = '#0a1016';
    ctx.fillRect(0, 0, this.cssW, this.cssH);
    if (!this.state) { ctx.restore(); return; }

    const s = this.state, len = s.len, rowH = this._rowH, m = this._m;
    const x0 = m.l, x1 = this.cssW - m.r;
    const clampX = (x) => Math.max(x0, Math.min(x1, x));

    // controller bands (P2 = 48-95)
    ctx.fillStyle = 'rgba(120,170,210,0.06)';
    ctx.fillRect(x0, this._y(P2_FIRST_FILAMENT), x1 - x0, this._y(N) - this._y(P2_FIRST_FILAMENT));

    // ACTIVE bars per filament (clipped to the view)
    ctx.fillStyle = 'rgba(255,93,93,0.32)';
    for (let f = 0; f < N; f++) {
      const iv = s.intervals.get(f);
      if (!iv) continue;
      const y = this._y(f) + rowH * BAR_INSET_FRAC, bh = rowH * BAR_HEIGHT_FRAC;
      const seg = (a, b) => { const xa = clampX(this._x(a)), xb = clampX(this._x(b)); if (xb > xa) ctx.fillRect(xa, y, xb - xa, bh); };
      if (iv.promote <= iv.demote) seg(iv.promote, iv.demote);
      else { seg(iv.promote, len); seg(0, iv.demote); }
    }

    // emission bursts (one bar per burst, width = its pulse count)
    ctx.fillStyle = 'rgba(255,205,120,0.95)';
    for (const r of s.emissions) {
      const x = this._x(r.trigger);
      if (x > x1) continue;
      const w = Math.max(MIN_BURST_W_PX, this._x(r.trigger + (r.burstLen || 1)) - x);
      if (x + w < x0) continue;
      ctx.fillRect(Math.max(x0, x), this._y(r.filament) + rowH * BAR_INSET_FRAC, w, rowH * BAR_HEIGHT_FRAC);
    }

    // filament axis labels (every 24)
    ctx.fillStyle = 'rgba(160,185,195,0.65)';
    ctx.font = '9px var(--mono, monospace)';
    ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
    for (let f = 0; f < N; f += AXIS_LABEL_STEP) ctx.fillText(String(f), m.l - AXIS_LABEL_GAP_PX, this._y(f) + rowH / 2);
    ctx.textAlign = 'left'; ctx.fillStyle = 'rgba(120,170,210,0.6)';
    ctx.fillText('P2', m.l + P2_TAG_DX_PX, this._y(P2_FIRST_FILAMENT) + P2_TAG_DY_PX);

    // trigger axis (visible range)
    ctx.fillStyle = 'rgba(160,185,195,0.55)'; ctx.textAlign = 'center'; ctx.textBaseline = 'top';
    for (let k = 0; k <= 4; k++) {
      const t = Math.round(this.v0 + this.vSpan * k / 4);
      ctx.fillText(String(t), Math.max(x0 + TICK_LABEL_EDGE_PX, Math.min(x1 - TICK_LABEL_EDGE_PX, this._x(t))), this.cssH - m.b + TICK_LABEL_DY_PX);
    }
    // zoom readout
    if (this.vSpan < len) {
      ctx.textAlign = 'right'; ctx.fillStyle = 'rgba(150,170,182,0.6)';
      ctx.fillText(`${Math.round(this.v0)}–${Math.round(this.v0 + this.vSpan)} / ${len}`, x1, this.cssH - m.b + TICK_LABEL_DY_PX);
    }

    // playhead (only if in view)
    if (s.liveSeq >= this.v0 && s.liveSeq <= this.v0 + this.vSpan) {
      const px = this._x(s.liveSeq);
      ctx.strokeStyle = 'rgba(255,255,255,0.8)'; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(px, m.t); ctx.lineTo(px, this.cssH - m.b); ctx.stroke();
    }

    // hover crosshair + label
    if (this.hover) {
      const { f, t } = this.hover;
      ctx.strokeStyle = 'rgba(255,255,255,0.25)'; ctx.lineWidth = 1;
      ctx.strokeRect(x0, this._y(f), x1 - x0, rowH);
      const iv = s.intervals.get(f);
      const on = iv && (iv.promote <= iv.demote ? (t >= iv.promote && t < iv.demote) : (t >= iv.promote || t < iv.demote));
      const lbl = `fil ${f} · trig ${t} · ${on ? 'ACTIVE' : 'idle'}`;
      ctx.font = '10px var(--mono, monospace)'; ctx.textAlign = 'left'; ctx.textBaseline = 'top';
      const lw = ctx.measureText(lbl).width + HOVER_PAD_PX;
      const lx = Math.min(this.hover.mx + HOVER_DX_PX, x1 - lw);
      ctx.fillStyle = 'rgba(10,16,22,0.85)'; ctx.fillRect(lx, m.t + 2, lw, HOVER_BOX_H_PX);
      ctx.fillStyle = '#dfeaee'; ctx.fillText(lbl, lx + HOVER_TEXT_INSET_PX, m.t + HOVER_TEXT_INSET_PX);
    }
    ctx.restore();
  }
}
