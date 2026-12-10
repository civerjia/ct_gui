#!/usr/bin/env python3
"""Draw the timing figures the API reference shows (docs/img/*.svg).

    python3 scripts/make_doc_figures.py

Plain SVG, no dependencies beyond the standard library (Python 3.11+ for
tomllib). The docstrings link them as ../img/<name>.svg (relative to
docs/api/ct/client.html); scripts/make_api_docs.sh copies docs/img into
docs/api/img. The SVGs are committed so the README on GitHub shows them too.
Edit the numbers here, not the SVGs: each figure's geometry (canvas size,
positions, offsets) is in scripts/doc_figures.toml, one table per figure; the
shared style (fonts, strokes, margins, legend spacing, colours) is the
constants below.

Colour = what happens when that timeout runs out:
    STOP  -- the whole run stops (red)
    SKIP  -- that filament is skipped, the run goes on (amber)
    WAIT  -- a wait, not a timeout (slate)
"""
import tomllib
from pathlib import Path
from types import SimpleNamespace

OUT = Path(__file__).resolve().parent.parent / "docs" / "img"
"""Where the SVGs are written (tools/ct_gui/docs/img)."""

GEOMETRY_FILE = Path(__file__).resolve().with_name("doc_figures.toml")
"""Per-figure geometry: one table per figure, numbers in px, s or ms."""

FONT = ('system-ui,-apple-system,&quot;Segoe UI&quot;,Roboto,&quot;Helvetica Neue&quot;,'
        'Arial,sans-serif')
"""Font stack for all prose text (already XML-escaped)."""
MONO = 'SFMono-Regular,Menlo,Monaco,Consolas,monospace'
"""Font stack for parameter names on spans."""

INK = "#1e293b"
"""Main text colour. unit: CSS hex colour."""
MUTED = "#64748b"
"""Secondary text colour (notes, axis labels). unit: CSS hex colour."""
RULE = "#cbd5e1"
"""Event markers, baselines, request bars. unit: CSS hex colour."""
BAND = "#e2e8f0"
"""The arrival band and the backend flag bar. unit: CSS hex colour."""
TRACE = "#0f766e"
"""The heating voltage trace. unit: CSS hex colour."""
PULSE = "#334155"
"""Pulses and edges. unit: CSS hex colour."""
WAITFILL = "#f1f5f9"
"""Background of the "waits for its turn" box. unit: CSS hex colour."""
STOP = "#b91c1c"
"""A timeout that stops the whole run. unit: CSS hex colour."""
SKIP = "#b45309"
"""A timeout that skips one filament. unit: CSS hex colour."""
WAIT = "#475569"
"""A wait, not a timeout. unit: CSS hex colour."""
GRID = "#eef2f6"
"""Time-axis grid lines. unit: CSS hex colour."""
WHITE = "#ffffff"
"""Canvas background and marks drawn on dark fills. unit: CSS hex colour."""
COUNTED = "#94a3b8"
"""An edge that is counted but fires no pulse. unit: CSS hex colour."""
RETRY_FILL = "#fecaca"
"""A sim request refused with "already running". unit: CSS hex colour."""

SIZE_HEADING = 15
"""Panel headings and span labels; the default text size. unit: px."""
SIZE_EVENT = 14.5
"""Event labels and failure-row names. unit: px."""
SIZE_LABEL = 14
"""Row names, span notes, legend. unit: px."""
SIZE_NOTE = 13.5
"""Notes under spans and on the heating trace. unit: px."""
SIZE_SMALL = 13
"""Captions and colour keys of the timing figures. unit: px."""
SIZE_TAG = 12.5
"""Short tags on lanes and markers. unit: px."""
SIZE_TICK = 12
"""Time-axis labels in seconds and lane notes. unit: px."""
SIZE_AXIS = 11.5
"""Time-axis labels in ms. unit: px."""
WEIGHT_REGULAR = 400
"""Normal font weight. unit: CSS font-weight."""
WEIGHT_BOLD = 600
"""Emphasised font weight. unit: CSS font-weight."""

TRACE_WIDTH = 2.2
"""Stroke width of the heating trace. unit: px."""
LANE_AXIS_WIDTH = 1.5
"""Stroke width of a filament lane's centre line. unit: px."""
PLOT_MARGIN = 60
"""Left and right margin of a panel's plot area. unit: px."""
AXIS_RIGHT_PAD = 50
"""Right end of a pulse row's baseline, from the canvas edge. unit: px."""
TEXT_LEFT = 24
"""Left edge of legends and row headings in the 940 px figures. unit: px."""
PANEL_TEXT_X = 16
"""Left edge of headings and captions in the timing figures. unit: px."""
ROW_LABEL_GAP = 14
"""Gap between a row's right-aligned name and the time axis. unit: px."""
EVENT_LINE_DY = 8
"""An event's dashed line starts this far below its label. unit: px."""
TICK_HALF = 7
"""Half height of a span's end ticks. unit: px."""
ARROW_LEN = 9
"""Length of a span's arrow head. unit: px."""
ARROW_HALF = 5
"""Half height of a span's arrow head. unit: px."""
SPAN_LABEL_DY = 10
"""A span's label sits this far above its bar. unit: px."""
NOTE_DX = 12
"""Gap between a span's end and its side note. unit: px."""
LEGEND_SWATCH = 26
"""Length of a legend entry's colour line. unit: px."""
LEGEND_TEXT_DX = 34
"""Start of a legend entry's text, from its colour line. unit: px."""
LEGEND_CHAR_W = 7.6
"""Estimated width of one legend character. unit: px."""
LEGEND_GAP = 26
"""Gap after a legend entry's text. unit: px."""
LANE_H = 22
"""Height of a filament lane in the timing figures. unit: px."""
WINDOW_PAD = 7
"""The dashed heating window extends this far around its lane. unit: px."""
WINDOW_LABEL_DY = 11
"""The window's label sits this far above the lane. unit: px."""

HEATFILL = "#99d5cc"
"""Timing figures: heating. unit: CSS hex colour."""
HOTFILL = "#2a9d8f"
"""Timing figures: HOT, waiting for its turn. unit: CSS hex colour."""
FIREFILL = "#1e293b"
"""Timing figures: firing its pulses. unit: CSS hex colour."""


def _namespace(value):
    """TOML tables -> attribute access (g.x_arm), recursively."""
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _namespace(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_namespace(v) for v in value]
    return value


def _load_geometry(path):
    with path.open("rb") as f:
        return _namespace(tomllib.load(f))


GEOMETRY = _load_geometry(GEOMETRY_FILE)
"""All figure geometry from GEOMETRY_FILE; one attribute per figure table."""


class Svg:
    def __init__(self, w, h, title):
        self.w, self.h, self.parts = w, h, []
        self.title = title

    def add(self, s):
        self.parts.append(s)

    def text(self, x, y, s, size=SIZE_HEADING, color=INK, anchor="start", weight=WEIGHT_REGULAR,
             mono=False):
        fam = MONO if mono else FONT
        s = str(s).replace("<", "&lt;").replace(">", "&gt;")
        self.add(f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" '
                 f'font-weight="{weight}" fill="{color}" text-anchor="{anchor}">{s}</text>')

    def line(self, x1, y1, x2, y2, color=RULE, width=1, dash=None):
        d = f' stroke-dasharray="{dash}"' if dash else ""
        self.add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
                 f'stroke-width="{width}"{d}/>')

    def rect(self, x, y, w, h, fill, rx=0, stroke=None):
        s = f' stroke="{stroke}"' if stroke else ""
        self.add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}"{s}/>')

    def path(self, d, color=TRACE, width=TRACE_WIDTH):
        self.add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" '
                 f'stroke-linejoin="round" stroke-linecap="round"/>')

    def event(self, x, y_top, y_bot, label):
        """A dashed vertical marker with its label on top."""
        self.line(x, y_top + EVENT_LINE_DY, x, y_bot, RULE, 1, "4 4")
        self.text(x, y_top - 4, label, SIZE_EVENT, INK, "middle", WEIGHT_BOLD)

    def span(self, x1, x2, y, label, color, note=None, note_side="right"):
        """A timeout drawn as a bar with end ticks; label above, note beside."""
        self.line(x1, y, x2, y, color, 3)
        self.line(x1, y - TICK_HALF, x1, y + TICK_HALF, color, 2)
        self.line(x2, y - TICK_HALF, x2, y + TICK_HALF, color, 2)
        self.add(f'<path d="M{x2 - ARROW_LEN},{y - ARROW_HALF} L{x2 - 1},{y} '
                 f'L{x2 - ARROW_LEN},{y + ARROW_HALF}" fill="none" '
                 f'stroke="{color}" stroke-width="2"/>')
        self.text((x1 + x2) / 2, y - SPAN_LABEL_DY, label, SIZE_HEADING, color, "middle",
                  WEIGHT_BOLD, mono=True)
        if note:
            if note_side == "right":
                self.text(x2 + NOTE_DX, y + 4, note, SIZE_LABEL, MUTED)
            else:
                self.text(x1 - NOTE_DX, y + 4, note, SIZE_LABEL, MUTED, "end")

    def legend(self, y, items):
        x = TEXT_LEFT
        for color, label in items:
            self.line(x, y, x + LEGEND_SWATCH, y, color, 3)
            self.text(x + LEGEND_TEXT_DX, y + 4, label, SIZE_LABEL, MUTED)
            x += LEGEND_TEXT_DX + LEGEND_CHAR_W * len(label) + LEGEND_GAP

    def save(self, name):
        OUT.mkdir(parents=True, exist_ok=True)
        body = "\n  ".join(self.parts)
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" '
               f'viewBox="0 0 {self.w} {self.h}" role="img" aria-label="{self.title}">\n'
               f'  <title>{self.title}</title>\n'
               f'  <rect width="{self.w}" height="{self.h}" fill="{WHITE}"/>\n  {body}\n</svg>\n')
        (OUT / name).write_text(svg, encoding="utf-8")
        print(f"-> docs/img/{name}")


LEGEND = [(STOP, "runs out: the whole run STOPS"),
          (SKIP, "runs out: this filament is skipped, the run goes on"),
          (WAIT, "a wait, not a timeout")]
"""Legend entries: (colour, meaning) for STOP, SKIP and WAIT."""


def heating_panel(s, x_raise, x_arrive, x_end, x_idle, top, depth, band_note=True, wobble=None):
    """IDLE -> VOLTAGE trace with the +-150 mV arrival band. The trace enters
    the band exactly at x_arrive (that IS the arrival)."""
    t = GEOMETRY.heating_trace
    y_t, y_idle = top + t.band_dy, top + depth
    s.rect(PLOT_MARGIN, y_t - t.band_half, s.w - 2 * PLOT_MARGIN, 2 * t.band_half, BAND)
    if band_note:
        s.text(PLOT_MARGIN + t.label_gap, y_t - t.band_note_dy, "ACTIVE_MV &#177; 150 mV (arrived)",
               SIZE_NOTE, MUTED)
    s.text(PLOT_MARGIN - t.label_gap, y_idle + 4, "IDLE", SIZE_NOTE, MUTED, "end")
    d = f"M{PLOT_MARGIN},{y_idle} L{x_raise},{y_idle} "
    d += (f"C{x_raise + t.rise_ctrl},{y_idle} {x_arrive - t.arrive_ctrl},{y_t + t.arrive_ctrl_dy} "
          f"{x_arrive},{y_t + t.band_half} "
          f"C{x_arrive + t.settle1_dx},{y_t + t.settle1_dy} {x_arrive + t.settle2_dx},{y_t + 1} "
          f"{x_arrive + t.flat_dx},{y_t + 1} ")
    if wobble:
        w1, w2 = wobble
        dip = y_t + t.wobble_depth
        d += (f"L{w1 - t.wobble_ramp},{y_t + 1} C{w1},{y_t + 2} {w1 + 4},{dip} "
              f"{w1 + t.wobble_ramp},{dip} "
              f"L{w2 - t.wobble_ramp},{dip} C{w2 - 4},{dip} {w2},{y_t + 1} "
              f"{w2 + t.wobble_ramp},{y_t} ")
    d += f"L{x_end},{y_t} "
    if x_idle:
        d += (f"C{x_end + t.fall_ctrl},{y_t} {x_idle - t.idle_ctrl},{y_idle} {x_idle},{y_idle} "
              f"L{s.w - PLOT_MARGIN},{y_idle}")
    else:
        d += f"L{s.w - PLOT_MARGIN},{y_t}"
    s.path(d)
    return y_t, y_idle


def _pulse_row(s, xs, y, w, h, y_top, y_bot, markers, numbered):
    """A row of pulses on a baseline, one event per marker, then one event per
    pulse but the last, numbered "<numbered> 1", "<numbered> 2", ..."""
    s.line(PLOT_MARGIN, y + h, s.w - AXIS_RIGHT_PAD, y + h, RULE, 1)
    for x in xs:
        s.rect(x, y, w, h, PULSE, 2)
    for x, label in markers:
        s.event(x, y_top, y_bot, label)
    for i, x in enumerate(xs[:-1]):
        s.event(x, y_top, y_bot, f"{numbered} {i + 1}")


def fig_turn():
    g = GEOMETRY.turn
    s = Svg(g.width, g.height, "scan_view: one filament's turn and its timeouts")
    top = g.top
    x_mid_wait = (g.x_hot + g.x_release) / 2
    s.rect(g.x_hot, top + g.wait_dy, g.x_release - g.x_hot, g.wait_h, WAITFILL)
    s.text(x_mid_wait, top + g.wait_text_dy, "waits for", SIZE_LABEL, MUTED, "middle")
    s.text(x_mid_wait, top + g.wait_text_dy2, "its turn", SIZE_LABEL, MUTED, "middle")
    heating_panel(s, g.x_raise, g.x_arrive, g.x_done + g.end_dx, g.x_done + g.idle_dx, top, g.depth)
    s.text(s.w - g.note_right, top + g.note_dy, "IDLE once the next", SIZE_NOTE, MUTED, "end")
    s.text(s.w - g.note_right, top + g.note_dy2, "one is released", SIZE_NOTE, MUTED, "end")
    # pulses
    yp = top + g.pulse_dy
    for i in range(g.pulse_count):
        s.rect(g.x_return + g.pulse_dx + i * g.pulse_pitch, yp, g.pulse_w, g.pulse_h, PULSE, 1)
    s.text(g.x_return + g.pulse_dx + g.pulse_label_col * g.pulse_pitch, yp + g.pulse_label_dy,
           "its num_pulses pulses", SIZE_NOTE, MUTED, "middle")
    for x, lab in ((g.x_raise, "raise to VOLTAGE"), (g.x_arrive, "first arrival"), (g.x_hot, "HOT"),
                   (g.x_release, "release + on_armed(A)"), (g.x_done, "all pulses counted")):
        s.event(x, top, g.event_bottom, lab)
    s.span(g.x_raise, g.x_arrive, g.y_heat, "heat_timeout_s", SKIP, None)
    s.span(g.x_arrive, g.x_hot, g.y_heat, "settle_ms", WAIT, None)
    s.span(g.x_release, g.x_return, g.y_armed, "on_armed_timeout_s", STOP, None)
    s.text((g.x_release + g.x_return) / 2, g.y_armed + g.span_note_dy, "until on_armed RETURNS",
           SIZE_NOTE, MUTED, "middle")
    s.span(g.x_release, g.x_done, g.y_shot, "shot_wait_timeout_s", SKIP, None)
    s.text((g.x_release + g.x_done) / 2, g.y_shot + g.span_note_dy, "until ALL its pulses are "
           "counted; else the rest of A is skipped", SIZE_NOTE, MUTED, "middle")
    s.legend(g.y_legend, LEGEND)
    s.save("scan_view_turn.svg")


def fig_edges():
    g = GEOMETRY.edges
    s = Svg(g.width, g.height, "scan_view: the edges of one filament")
    edges = g.edges
    _pulse_row(s, edges, g.y_pulse, g.pulse_w, g.pulse_h, g.event_top, g.event_bottom,
               ((g.x_release, "release"), (g.x_arm, "on_armed(A)")), "edge")
    s.span(g.x_release, edges[0], g.y_release, "not timed by the firmware", WAIT, None)
    s.text((g.x_release + edges[0]) / 2, g.y_release_note,
           "(the host's shot_wait_timeout_s covers it)", SIZE_NOTE, MUTED, "middle")
    s.span(edges[0], edges[0] + g.pulse_w, g.y_width, "width_us", WAIT,
           "&#8804; max_on_ms (checked at ARM)")
    s.span(edges[0], edges[1], g.y_gap, "gap", WAIT, None)
    s.text((edges[0] + edges[1]) / 2, g.y_gap_note, "sim: pulse_interval_ms  |  ext: your source",
           SIZE_NOTE, MUTED, "middle")
    # the deadline window after edge 2
    dl = edges[1] + g.deadline_len
    s.span(edges[1], dl, g.y_deadline, "trigger_timeout_ms", STOP, "next edge before this")
    s.text(dl + NOTE_DX, g.y_restart_note, "(restarts at every edge)", SIZE_NOTE, MUTED)
    s.legend(g.y_legend, LEGEND)
    s.save("scan_view_edges.svg")


def fig_settle():
    g = GEOMETRY.settle
    s = Svg(g.width, g.height, "settle_ms: fire_single_pulse vs scan_view")
    x_raise, x_arr = g.x_raise, g.x_arrive
    w1, w2 = g.wobble
    top = g.top
    y_t, _ = heating_panel(s, x_raise, x_arr, s.w - PLOT_MARGIN, None, top, g.depth,
                           wobble=(w1, w2))
    s.text(w2 + g.wobble_note_dx, y_t + g.wobble_note_dy, "&#8592; a wobble out of the band",
           SIZE_NOTE, MUTED)
    y_drop = y_t + g.drop_dy
    s.line(PLOT_MARGIN, y_drop, s.w - PLOT_MARGIN, y_drop, STOP, 1, "6 4")
    s.text(s.w - PLOT_MARGIN, y_drop + g.drop_note_dy, "target &#8722; max_voltage_drop_mv: below "
           "this on 3 reads = interrupted (scan_view only)", SIZE_NOTE, STOP, "end")
    s.event(x_raise, top - g.event_lift, g.event_bottom, "VOLTAGE")
    s.event(x_arr, top - g.event_lift, g.event_bottom, "first arrival")
    y_hold, y_hot = g.y_hold, g.y_hot
    s.text(TEXT_LEFT, y_hold - g.heading_dy, "fire_single_pulse(settle_ms=...): held CONTINUOUSLY",
           SIZE_HEADING, INK, weight=WEIGHT_BOLD)
    s.span(x_arr, w1 + g.clock_overrun, y_hold, "clock", WAIT, None)
    s.text(w1 + g.restart_dx, y_hold + 4, "restarts", SIZE_LABEL, STOP, weight=WEIGHT_BOLD)
    s.span(w2 + g.clock_overrun, w2 + g.clock_overrun + g.settle_len, y_hold, "settle_ms", WAIT,
           "settled: on_armed + trigger")
    s.text(TEXT_LEFT, y_hot - g.heading_dy, "scan_view(settle_ms=...): HOT, from the FIRST arrival",
           SIZE_HEADING, INK, weight=WEIGHT_BOLD)
    s.span(x_arr, x_arr + g.settle_len, y_hot, "settle_ms", WAIT,
           "HOT: may fire (the wobble did not restart it)")
    s.save("settle_ms.svg")


def fig_single():
    g = GEOMETRY.single
    s = Svg(g.width, g.height, "fire_single_pulse: ARM, triggers and their limits")
    x_arm, trig = g.x_arm, g.triggers
    _pulse_row(s, trig, g.y_pulse, g.pulse_w, g.pulse_h, g.event_top, g.event_bottom,
               ((x_arm, "ARM"),), "trigger")
    s.span(x_arm, trig[0], g.y_spans, "wait for trigger 1", WAIT, None)
    s.text((x_arm + trig[0]) / 2, g.y_wait_note, "(Armed: only total_ms limits it)", SIZE_NOTE,
           MUTED, "middle")
    s.span(trig[0], trig[1], g.y_spans, "gap 1", STOP, None)
    s.span(trig[1], trig[2], g.y_spans, "gap 2", STOP, None)
    s.text((trig[0] + trig[2]) / 2, g.y_gap_note, "each gap < trigger_timeout_ms (sim: gap = "
                                                  "pulse_interval_ms)", SIZE_NOTE, MUTED, "middle")
    s.span(x_arm, trig[-1] + g.pulse_w, g.y_total, "total_ms", STOP, "ARM to the last pulse")
    s.legend(g.y_legend, LEGEND[:1] + LEGEND[2:])
    s.save("fire_single_pulse_triggers.svg")


# ---- the timing design (docs/scan_view_timing_design.md) -------------------


def _time_scale(left, px_per_unit):
    """Time -> x: t = 0 at `left`, `px_per_unit` px per second (or ms)."""
    return lambda t: left + t * px_per_unit


def _lane(s, x, w_s, y, segs, h=LANE_H):
    """One filament's lane: segs = [(t0, t1, kind)], kind heat|hot|fire."""
    s.line(x(0), y + h / 2, x(w_s), y + h / 2, RULE, LANE_AXIS_WIDTH)
    fills = {"heat": HEATFILL, "hot": HOTFILL, "fire": FIREFILL, "wait": HOTFILL}
    for t0, t1, kind in segs:
        if kind == "pulses":
            continue
        s.rect(x(t0), y, x(t1) - x(t0), h, fills[kind], 3)


def _pulses(s, x, t0, n, gap, y, h=LANE_H):
    for i in range(n):
        xi = x(t0 + i * gap)
        s.line(xi, y + 3, xi, y + h - 3, WHITE, 2)


def _window(s, x, t0, t1, y, label=True):
    """The heating window: a dashed bracket from the raise to its hard end."""
    s.add(f'<rect x="{x(t0)}" y="{y - WINDOW_PAD}" width="{x(t1) - x(t0)}" '
          f'height="{LANE_H + 2 * WINDOW_PAD}" rx="5" '
          f'fill="none" stroke="{SKIP}" stroke-width="1.5" stroke-dasharray="5 4"/>')
    if label:
        s.text(x(t1) - 4, y - WINDOW_LABEL_DY, "window ends (heat_timeout_s)", SIZE_TAG, SKIP,
               "end")


def _time_axis(s, x, ticks, y_label, y_top, y_bottom, unit, size):
    """Grid line and label for every tick of a time axis."""
    for t in ticks:
        s.line(x(t), y_top, x(t), y_bottom, GRID, 1)
        s.text(x(t), y_label, f"{t} {unit}", size, MUTED, "middle")


def fig_timing_normal():
    g = GEOMETRY.timing_normal
    left = g.left
    x = _time_scale(left, g.px_per_s)
    s = Svg(g.width, g.height, "scan_view timing: three filaments, normal run")
    top = g.top
    _time_axis(s, x, range(0, g.axis_end_s), top, top + g.grid_dy, g.grid_bottom, "s", SIZE_TICK)
    # host row
    yh = g.y_host
    s.text(left - ROW_LABEL_GAP, yh + g.host_text_dy, "release +", SIZE_LABEL, INK, "end",
           WEIGHT_BOLD)
    s.text(left - ROW_LABEL_GAP, yh + g.host_text_dy2, "on_armed", SIZE_LABEL, INK, "end",
           WEIGHT_BOLD)
    for t, lab in zip(g.releases_s, ("A", "B", "C")):
        s.line(x(t), yh, x(t), yh + g.release_h, INK, 2)
        s.text(x(t) + g.tag_dx, yh + g.tag_dy, lab, SIZE_LABEL, INK, weight=WEIGHT_BOLD)
    # edges row (sim trains)
    ye = g.y_edges
    s.text(left - ROW_LABEL_GAP, ye + g.edges_text_dy, "edges", SIZE_LABEL, INK, "end", WEIGHT_BOLD)
    for t0 in g.train_starts_s:
        for i in range(g.edge_count):
            xi = x(t0 + i * g.edge_gap_s)
            s.line(xi, ye + 3, xi, ye + g.edge_bottom_dy, PULSE, g.edge_width)
    # lanes
    y = g.y_lanes
    for lane in g.lanes:
        s.text(left - ROW_LABEL_GAP, y + g.lane_text_dy, f"filament {lane.name}", SIZE_LABEL, INK,
               "end", WEIGHT_BOLD)
        _window(s, x, lane.raise_s, lane.window_end_s, y, label=(lane.name == "A"))
        _lane(s, x, g.lane_end_s, y, [(lane.raise_s, lane.hot_s, "heat"),
                                      (lane.hot_s, lane.release_s, "hot"),
                                      (lane.release_s, lane.fire1_s, "fire")])
        _pulses(s, x, lane.fire0_s, g.edge_count, g.edge_gap_s, y)
        s.line(x(lane.arrive_s), y - 2, x(lane.arrive_s), y + LANE_H + 2, WHITE, 2)
        y += g.lane_pitch
    # annotations under the lanes
    s.text(x(0.0), y - g.blank_dy, "", 1)
    yl = y - g.key_dy
    key_text_y = yl + g.key_text_dy
    s.rect(left, yl, g.key_w, g.key_h, HEATFILL, 3)
    s.line(left + g.key_w // 2, yl, left + g.key_w // 2, yl + g.key_h, WHITE, 2)
    s.text(left + g.key_text_dx, key_text_y, "heating; white tick = first arrival, then settle_ms",
           SIZE_SMALL, MUTED)
    s.rect(left + g.key2_x, yl, g.key_w, g.key_h, HOTFILL, 3)
    s.text(left + g.key2_x + g.key_text_dx, key_text_y, "HOT, waiting for its turn", SIZE_SMALL,
           MUTED)
    s.rect(left + g.key3_x, yl, g.key_w, g.key_h, FIREFILL, 3)
    s.text(left + g.key3_x + g.key_text_dx, key_text_y, "firing its pulses", SIZE_SMALL, MUTED)
    s.text(left, yl + g.foot_dy, "Each filament: back to IDLE once its pulses are counted. Its "
           "window (dashed) is a hard limit; a normal turn ends well inside it.", SIZE_SMALL, MUTED)
    s.text(left, yl + g.foot_dy2, "B is raised early (preheat_ahead) so it is HOT about when A is "
           "done; C is raised when A is done.", SIZE_SMALL, MUTED)
    s.save("timing_normal.svg")


def fig_timing_failures():
    g = GEOMETRY.timing_failures
    x = _time_scale(g.left, g.px_per_s)
    w_end, hot = g.window_end_s, g.hot_s
    rows = [
        ("never gets HOT", "was: heat_timeout_s (arrival)",
         [(0, w_end, "heat")], None, "back to IDLE, skipped", SKIP),
        ("HOT, its turn comes late", "was: renewed timed VOLTAGE",
         [(0, hot, "heat"), (hot, w_end, "hot")], None, "back to IDLE, re-heated at its turn (Q1)",
         WAIT),
        ("on_armed hangs", "was: on_armed_timeout_s",
         [(0, hot, "heat"), (hot, w_end, "fire")], "onarmed", "STOP (your code is stuck)", STOP),
        ("no edge comes", "was: shot_wait / no_pulse timeouts",
         [(0, hot, "heat"), (hot, g.no_edge_s, "fire")], "noedge", "STOP at the first filament",
         STOP),
        ("edges stop half way", "trigger_timeout_ms",
         [(0, hot, "heat"), (hot, g.gap_end_s, "fire")], "gap", "STOP (firmware)", STOP),
        ("pulses outlast the window", "was: shot_wait_timeout_s",
         [(0, hot, "heat"), (hot, w_end, "fire")], "slow",
         "stop the sim train, then IDLE; rest skipped", SKIP),
    ]
    s = Svg(g.width, g.height_pad + g.row_pitch * len(rows),
            "scan_view timing: what ends each failure, now")
    top = g.top
    _time_axis(s, x, range(0, g.axis_end_s), top, top + g.grid_dy,
               g.grid_bottom_pad + g.row_pitch * len(rows), "s", SIZE_TICK)
    s.text(PANEL_TEXT_X, top, "one filament, heat_timeout_s = 8 s", SIZE_SMALL, MUTED)
    y = g.first_row_y
    for name, was, segs, extra, outcome, color in rows:
        text_y = y + g.row_text_dy
        s.text(PANEL_TEXT_X, y + g.row_name_dy, name, SIZE_EVENT, INK, weight=WEIGHT_BOLD)
        s.text(PANEL_TEXT_X, y + g.row_was_dy, was, SIZE_SMALL, MUTED)
        _window(s, x, 0, w_end, y, label=False)
        _lane(s, x, g.lane_end_s, y, segs)
        if segs[-1][2] == "fire" and extra != "onarmed":
            if extra == "gap":
                _pulses(s, x, g.fire_start_s, g.gap_pulses, g.gap_pulse_s, y)
            elif extra == "slow":
                _pulses(s, x, g.fire_start_s, g.slow_pulses, g.slow_pulse_s, y)
        if extra == "onarmed":
            s.text(x(g.onarmed_text_s), text_y, "on_armed still running", SIZE_TAG, WHITE, "middle")
        if extra == "noedge":
            s.text(x(g.no_edge_s) + g.end_text_dx, text_y, "none within trigger_timeout_ms",
                   SIZE_TAG, STOP)
        if extra == "gap":
            s.text(x(g.gap_end_s) + g.end_text_dx, text_y, "gap > trigger_timeout_ms", SIZE_TAG,
                   STOP)
            end_x = x(g.gap_end_s) + 4
        elif extra == "noedge":
            end_x = x(g.no_edge_s) + 4
        else:
            end_x = x(w_end)
        s.line(end_x, y - g.end_mark_top, end_x, y + g.end_mark_bottom, color, 3)
        s.text(x(w_end) + g.outcome_dx, text_y, outcome, SIZE_NOTE, color, weight=WEIGHT_BOLD)
        y += g.row_pitch
    s.text(PANEL_TEXT_X, y + g.foot_dy, "The window limits each filament's heating. "
           "trigger_timeout_ms is the safety backstop for the trigger: a dead source stops the "
           "run", SIZE_SMALL, MUTED)
    s.text(PANEL_TEXT_X, y + g.foot_dy2, "at the first filament. total_ms is computed (filaments x "
           "heat_timeout_s + 30 s) as the firmware's last backstop.", SIZE_SMALL, MUTED)
    s.save("timing_failures.svg")


def _case_header(s, left, y, title, title_color, sub, g):
    """Panel 2 of timing_sim: a case's title, its subtitle and its A / B lane names."""
    s.text(PANEL_TEXT_X, y + 4, title, SIZE_LABEL, title_color, weight=WEIGHT_BOLD)
    s.text(PANEL_TEXT_X, y + g.case_sub_dy, sub, SIZE_TICK, MUTED)
    s.text(left - ROW_LABEL_GAP, y - g.lane_a_dy, "A", SIZE_SMALL, INK, "end", WEIGHT_BOLD)
    s.text(left - ROW_LABEL_GAP, y + g.lane_b_dy, "B", SIZE_SMALL, INK, "end", WEIGHT_BOLD)


def fig_timing_sim():
    """trigger="sim": where the edges come from, the request/poll delays, and
    why a train must be stopped before the next row is released."""
    g = GEOMETRY.timing_sim
    left = g.left
    label_x = left - ROW_LABEL_GAP
    s = Svg(g.width, g.height, "scan_view timing, trigger=sim")
    px = g.px_per_ms                                      # px per ms, panel 1
    x = _time_scale(left, px)
    top = g.top
    s.text(PANEL_TEXT_X, top - g.heading_dy, "1. Normal: A is on C1 (the master), B on C2. "
           "20 pulses, 26 ms apart.", SIZE_HEADING, INK, weight=WEIGHT_BOLD)
    _time_axis(s, x, range(0, g.axis_end_ms, g.axis_step_ms), top + 2, top + g.grid_dy,
               g.grid_bottom, "ms", SIZE_AXIS)
    rows = vars(g.rows)
    names = {"host": ("host (scan_view)", None),
             "flag": ("backend sim flag", "polls the ESP32 every 300 ms"),
             "esp": ("master ESP32 timer", "sends the edges"), "c1": ("C1 RP2350 (master)", "ReadyIn"),
             "c2": ("C2 RP2350", "via C1 SyncOut")}
    for k, y in rows.items():
        a, b = names[k]
        s.text(label_x, y + 4, a, SIZE_NOTE, INK, "end", WEIGHT_BOLD)
        if b:
            s.text(label_x, y + g.row_sub_dy, b, SIZE_TICK, MUTED, "end")
        s.line(x(0), y + g.baseline_dy, x(g.panel_end_ms), y + g.baseline_dy, RULE, 1)
    yh = rows["host"]
    bar_y, bar_text_y = yh + 4, yh + g.bar_text_dy
    # host events
    for t, lab in ((0, "release A"), (g.release_b_ms, "release B")):
        s.line(x(t), yh - 2, x(t), yh + g.mark_bottom_dy, INK, 2)
        s.text(x(t) + g.mark_text_dx, yh - g.mark_text_dy, lab, SIZE_TAG, INK, weight=WEIGHT_BOLD)
    s.rect(x(g.request_ms), bar_y, x(g.train_a_ms) - x(g.request_ms), g.bar_h, RULE, 3)
    s.text((x(g.request_ms) + x(g.train_a_ms)) / 2, bar_text_y, "sim request", SIZE_TICK, INK,
           "middle")
    s.rect(x(g.retry_ms), bar_y, x(g.request_b_ms) - x(g.retry_ms), g.bar_h, RETRY_FILL, 3)
    s.text(x(g.retry_ms), yh + g.host_note_dy, "“already running”: retried", SIZE_TICK, STOP)
    s.rect(x(g.request_b_ms), bar_y, x(g.train_b_ms) - x(g.request_b_ms), g.bar_h, RULE, 3)
    s.text((x(g.request_b_ms) + x(g.train_b_ms)) / 2, bar_text_y, "sim request", SIZE_TICK, INK,
           "middle")
    s.text(x(g.request_ms), yh + g.host_note_dy, "65 ms idle, 200-300 ms under load", SIZE_TICK,
           MUTED)
    # backend flag
    yf = rows["flag"]
    s.rect(x(g.request_ms), yf + 4, x(g.flag_clear_ms) - x(g.request_ms), g.bar_h, BAND, 3)
    s.text(x(g.flag_text_ms), yf + g.bar_text_dy, "running", SIZE_TICK, INK)
    s.rect(x(g.request_b_ms), yf + 4, x(g.panel_end_ms) - x(g.request_b_ms), g.bar_h, BAND, 3)
    for t in g.polls_ms:
        s.line(x(t), yf, x(t), yf + g.poll_h, WAIT, g.poll_width)
    s.text(x(g.flag_clear_ms) + 4, yf + g.flag_note_dy, "cleared only at this poll", SIZE_TICK,
           STOP)
    # trains
    ye = rows["esp"]
    trains = (g.train_a_ms, g.train_b_ms)
    for t0 in trains:
        for i in range(g.pulse_count):
            xi = x(t0 + i * g.interval_ms)
            s.line(xi, ye + 3, xi, ye + g.edge_bottom_dy, PULSE, g.edge_width)
    x_last = x(g.train_a_ms + (g.pulse_count - 1) * g.interval_ms)
    s.line(x_last, ye - 4, x_last, ye + g.train_end_dy, WAIT, 1, "3 3")
    s.text(x(g.train_a_ms), ye - g.train_text_dy, "num_pulses = 20 edges, pulse_interval_ms = 26 "
           "apart (each edge: a fixed 5 us ESP32 pulse)", SIZE_TICK, INK)
    # RP2350 lanes: emitted (dark) vs consumed (light)
    for lane, t0, emit in (("c1", g.train_a_ms, True), ("c2", g.train_a_ms, False),
                           ("c1", g.train_b_ms, False), ("c2", g.train_b_ms, True)):
        y = rows[lane]
        for i in range(g.pulse_count):
            xi = x(t0 + i * g.interval_ms)
            if emit:
                s.rect(xi, y + 2, g.width_ms * px + 3, g.pulse_h, FIREFILL, 1)
            else:
                s.line(xi, y + g.counted_top_dy, xi, y + g.counted_bottom_dy, COUNTED,
                       g.counted_width)
    s.text(x(g.train_a_ms), rows["c1"] + g.lane_note_dy,
           "A's pulses: width_us = 12 ms each (RP2350 PIO)", SIZE_TICK, INK)
    s.text(x(g.train_a_ms), rows["c2"] + g.lane_note_dy,
           "edges counted, no pulse (not its filament)", SIZE_TICK, MUTED)
    s.text(x(g.train_b_ms), rows["c1"] + g.lane_note_dy, "no pulse", SIZE_TICK, MUTED)
    s.text(x(g.train_b_ms), rows["c2"] + g.lane_note_dy, "B's pulses", SIZE_TICK, INK)
    s.text(PANEL_TEXT_X, g.y_foot, "Both RP2350s walk the same table: each edge fires a pulse only "
           "on the board whose filament's row is released; the other counts it.", SIZE_TAG, MUTED)
    s.text(PANEL_TEXT_X, g.y_foot2, "From A's first edge, the RP2350s time every gap against "
           "trigger_timeout_ms (sim default 2 x 26 + 100 = 152 ms).", SIZE_TAG, MUTED)

    # ---- panel 2: the leftover train ---------------------------------------
    p = g.leftover
    x2 = _time_scale(left, p.px_per_ms)
    top2 = p.top
    s.text(PANEL_TEXT_X, top2 - g.heading_dy, "2. A's window ends mid-train (edges 200 ms apart): "
           "the rest of the train is still coming.", SIZE_HEADING, INK, weight=WEIGHT_BOLD)
    _time_axis(s, x2, range(0, p.axis_end_ms, p.axis_step_ms), top2 + 2, top2 + g.grid_dy,
               p.grid_bottom, "ms", SIZE_AXIS)
    edges = [i * p.edge_gap_ms for i in range(p.edge_count)]
    wend = p.window_end_ms
    # edges row
    ye2 = top2 + p.edges_dy
    s.text(label_x, ye2 + p.edges_text_dy, "ESP32 edges", SIZE_NOTE, INK, "end", WEIGHT_BOLD)
    s.text(label_x, ye2 + p.edges_text_dy2, "(if never stopped)", SIZE_TICK, MUTED, "end")
    for t in edges:
        s.line(x2(t), ye2 + 2, x2(t), ye2 + p.edge_bottom_dy, PULSE, p.edge_width)
    s.line(x2(wend), top2 + p.window_line_dy, x2(wend), p.grid_bottom, SKIP, p.window_width)
    s.text(x2(wend) + p.window_text_dx, top2 + p.window_text_dy, "A's window ends", SIZE_TAG, SKIP,
           weight=WEIGHT_BOLD)
    # bad
    yb = top2 + p.bad_dy
    _case_header(s, left, yb, "WITHOUT stopping the train", STOP, "B released at once", p)
    for t in edges:
        if t < wend:
            s.rect(x2(t), yb - p.pulse_up_dy, p.pulse_w, p.pulse_h, FIREFILL, 1)
        else:
            s.rect(x2(t), yb + p.pulse_down_dy, p.pulse_w, p.pulse_h, STOP, 1)
    s.text(x2(p.leftover_text_ms), yb + p.result_dy,
           "A's leftover edges fire B: wrong count, wrong timing", SIZE_TAG, STOP)
    # good
    yg = top2 + p.good_dy
    _case_header(s, left, yg, "WITH the rule", INK, "stop, confirm, then release", p)
    stop_at, conf_at = wend + p.stop_after_ms, wend + p.confirm_after_ms
    for t in edges:
        if t < wend:
            s.rect(x2(t), yg - p.pulse_up_dy, p.pulse_w, p.pulse_h, FIREFILL, 1)
        elif t < stop_at:
            s.line(x2(t), yg - 4, x2(t), yg + p.dropped_bottom_dy, COUNTED, p.edge_width)
    s.rect(x2(wend), yg - 2, x2(stop_at) - x2(wend), p.stop_bar_h, RULE, 2)
    s.text(x2(wend) + 2, yg + p.stop_text_dy, "stop request", SIZE_AXIS, MUTED)
    s.line(x2(conf_at), yg - p.confirm_top_dy, x2(conf_at), yg + p.confirm_bottom_dy, WAIT, 2)
    s.text(x2(conf_at) + 4, yg - p.confirm_text_dy, "ESP32: running = false", SIZE_TICK, WAIT)
    x_rel = x2(conf_at + p.release_after_ms)
    s.line(x_rel, yg + p.release_top_dy, x_rel, yg + p.release_bottom_dy, INK, 2)
    s.text(x_rel + p.release_text_dx, yg + p.release_text_dy, "release B; its own train",
           SIZE_TICK, INK)
    s.text(x2(wend) + 2, yg + p.result_dy, "the 1 edge before the stop lands on no released row: "
           "dropped and counted; none after it", SIZE_TICK, MUTED)
    s.save("timing_sim.svg")


if __name__ == "__main__":
    fig_turn()
    fig_edges()
    fig_settle()
    fig_single()
    fig_timing_normal()
    fig_timing_failures()
    fig_timing_sim()
