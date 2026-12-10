"""Pair the STM32's measured pulse events with scan_view's rows and pulses
BY TIME, not by order.

Until 2026-12-09 scan_view gave the k-th measured event to the k-th counted
pulse. One extra event -- a current with no pulse of the run behind it --
moved every later pulse onto its neighbour's measurement, and the run's last
real event was never collected. 14:11:55 and 14:40:14 that day: an event
82 ms / 624 ms BEFORE the first row's first pulse (a switch closed with ~no
emission; the envelope timed out at 65.5 ms) became "pulse 0".

What the two sides give:
  * the RP2350 records' tOnUs share ONE run timeline across both
    controllers. Since RP2350 f623325 (2026-12-09) a record's tOn is its
    trigger's ISR stamp, the pulse's own time (bench: gaps 25.986-26.013 ms
    for a 26 ms trigger). Before it, tOn was the main-loop tick that
    accounted the pulse (SimpleHvSchedule::pioTick_): the PULSES were exact,
    only the logged times scattered (gaps of 14-36 ms) -- the row method
    below exists for those runs;
  * the STM32 events' t_us are the envelope starts, a 32-bit microsecond
    count (wraps every 71.6 min, see unwrap_u32);
  * the two clocks run ~700-1200 ppm apart, and the rate difference wanders
    by ~30 ppm within a scan.
Two methods, tried in this order:
  0. PRECISE (records carry trigger times): each pulse takes the event at
     its time, tracking offset and rate (_match_precise).
  1. ROWS: a row's pulses span a window on the run timeline, rows are
     >100 ms apart. Walking the rows in time order with an offset that is
     re-measured on every row (median of the row's own pairs: the drift is
     a few ms per row), each event falls in one row's window -- or in none,
     and then it is an unmatched event.
  2. PULSES within a row: the STM32 times give each event its place on the
     trigger grid (round(dt / spacing)); one integer shift then lines the
     grid up with the row's pulses, chosen to keep the most events and, on
     a tie, closest to the records' times. An event off the grid or outside
     the row's pulses is unmatched; a pulse with no event has none.
Nothing is forced: when the result is not trustworthy (too few pairs) the
caller falls back to order and says so. Pure functions, no I/O."""
from __future__ import annotations

import bisect
import statistics

ROW_MARGIN_MAX_US = 60000
"""A row's window on the event clock: its pulses +- this much (rows method).
source: 2026-12-09 strays sat 40-82 ms before a row; rows are >100 ms apart. unit: us."""
ROW_MARGIN_GAP_FRAC = 0.4
"""... and never more than this fraction of the gap to the neighbouring row,
so two windows never overlap. source: design choice (< 0.5). unit: fraction."""
GRID_TOL = 0.25
"""An event further than this many trigger spacings off the row's grid is not
a pulse of the row. source: design choice (a quarter period). unit: spacings."""
MIN_MATCH_FRAC = 0.9
"""Pairs / min(pulses, events) below this: the pairing is not trusted and the
caller pairs by order (and says so). source: design choice. unit: fraction."""
BURST_GAP = 2.5
"""Events further apart than this many spacings belong to separate bursts
(rows). source: design choice (> 2 = one lost event inside a row). unit: spacings."""
START_ROWS = 6
"""First rows tried as the one that sets the starting offset. source: design choice. unit: rows."""
START_BURSTS = 10
"""First bursts tried against each of those rows. source: design choice. unit: bursts."""
START_CHECK = 6
"""Following rows that vote on a starting-offset candidate. source: design choice. unit: rows."""
DRIFT_MAX = 0.002
"""Most the RP2350 and STM32 clocks part, as a fraction of elapsed time.
source: measured 700-1200 ppm on 2026-12-09, x ~2 margin. unit: fraction (2000 ppm)."""
START_TOL_US = 30000
"""A following row's burst must start this close to the starting offset's
prediction to vote for it. source: design choice (> 1 spacing). unit: us."""
CLEAN_ROW_MIN_PAIRS = 5
"""A row that paired one to one counts towards the drift line only with at
least this many pairs. source: design choice. unit: pairs."""
EXTRAPOLATE_MIN_SPAN_US = 2_000_000
"""Pass 1 extrapolates with a drift rate only once its clean rows span this
much of the run. source: design choice (2 s at 1200 ppm = 2.4 ms). unit: us."""
FIT_MIN_SPAN_US = 1_000_000
"""Pass 2 fits a drift line only when the clean rows span this much; less
and the median offset is used. source: design choice. unit: us."""


def _fit_line(xs: list, ys: list) -> tuple[float, float, float]:
    """Least-squares line through (xs, ys): (mean x, mean y, slope). A line
    is y = mean_y + slope * (x - mean_x); slope 0 when every x is the same."""
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0
    return mx, my, slope


def _spacing(event_t: list) -> float | None:
    """The trigger period: the median gap between consecutive events that
    are close together (within a row)."""
    gaps = sorted(b - a for a, b in zip(event_t, event_t[1:]) if b > a)
    if not gaps:
        return None
    short = gaps[: max(1, len(gaps) * 3 // 4)]     # rows are longer than the gaps between them
    return float(statistics.median(short))


def _windows(rows: list) -> list:
    """[(row_index, first, last, margin)] of the rows that have pulses, in time order."""
    spans = [(ri, min(ts), max(ts)) for ri, ts in enumerate(rows) if ts]
    spans.sort(key=lambda s: s[1])
    out = []
    for k, (ri, a, b) in enumerate(spans):
        gaps = []
        if k > 0:
            gaps.append(a - spans[k - 1][2])
        if k + 1 < len(spans):
            gaps.append(spans[k + 1][1] - b)
        m = min([ROW_MARGIN_MAX_US] + [ROW_MARGIN_GAP_FRAC * g for g in gaps if g > 0])
        out.append((ri, a, b, m))
    return out


def _in_window(event_t: list, lo: float, hi: float) -> list:
    i, j = bisect.bisect_left(event_t, lo), bisect.bisect_right(event_t, hi)
    return list(range(i, j))


def _bursts(event_t: list, spacing: float) -> list:
    """[(first_idx, n)] runs of events no more than BURST_GAP spacings apart."""
    out, i0 = [], 0
    for i in range(1, len(event_t) + 1):
        if i == len(event_t) or event_t[i] - event_t[i - 1] > BURST_GAP * spacing:
            out.append((i0, i - i0))
            i0 = i
    return out


def _clean_grid(event_t: list, i0: int, n: int, spacing: float) -> bool:
    """Every gap in the burst one spacing (within GRID_TOL): no stray in it,
    no pulse missing from it -- so it can pair in order with a row of n."""
    return all(abs((event_t[i + 1] - event_t[i]) / spacing - 1.0) <= GRID_TOL
               for i in range(i0, i0 + n - 1))


def _start_offset(event_t: list, rows: list, wins: list, spacing: float) -> float | None:
    """The offset (event clock - run timeline) at the start of the run.

    From a row whose event burst has exactly as many events as the row has
    pulses: then they pair in order, and the median of (event - pulse) is
    exact to ~1 ms whatever the records' jitter. Candidates are the first
    rows x the first bursts; the one that the most following rows agree
    with (a burst of their size starting where it predicts) wins, earliest
    row on a tie. A lone event before a row -- 14:11:55 / 14:40:14 -- is a
    burst of its own and never sets the offset."""
    bursts = _bursts(event_t, spacing)
    best, best_key = None, None
    for wi, (ri, _lo, _hi, _m) in enumerate(wins[:START_ROWS]):
        n = len(rows[ri])
        for i0, bn in bursts[:START_BURSTS]:
            if bn != n or not _clean_grid(event_t, i0, bn, spacing):
                continue
            off = statistics.median(event_t[i0 + k] - rows[ri][k] for k in range(n))
            score = 0
            for rj, _a, _b, _mm in wins[wi + 1: wi + 1 + START_CHECK]:
                want = rows[rj][0] + off
                if any(bn2 == len(rows[rj]) and abs(event_t[j0] - want) <= START_TOL_US
                       for j0, bn2 in bursts):
                    score += 1
            # Events BEFORE the first row or AFTER the last one under this
            # offset can only be strays: a handful at most. Pairing a row with
            # its neighbour's burst leaves a whole row's worth at one end --
            # with evenly spaced rows of one size that candidate would
            # otherwise score as well as the right one.
            last = wins[-1]
            before = bisect.bisect_left(event_t, wins[0][1] + off - wins[0][3])
            slack = DRIFT_MAX * (last[2] - wins[0][1])      # the clocks part over the run
            after = len(event_t) - bisect.bisect_right(event_t, last[2] + off + last[3] + slack)
            key = (score - (before + after) / max(1, n), -wi)
            if best_key is None or key > best_key:
                best, best_key = off, key
    return best


def _place_in_row(ev_idx: list, event_t: list, pulse_t: list, off: float,
                  spacing: float) -> tuple[dict, list]:
    """Within one row: {pulse_k: event_idx} and the events left over."""
    if not ev_idx:
        return {}, []
    # Anchor the grid on the event that the most others line up with -- not
    # simply the first: a stray just before the row (inside its margin)
    # would put every real one off the grid.
    def on_grid(ta):
        return sum(1 for j in ev_idx
                   if abs((event_t[j] - ta) / spacing - round((event_t[j] - ta) / spacing)) <= GRID_TOL)
    t0 = max((event_t[j] for j in ev_idx), key=lambda ta: (on_grid(ta), -ta))
    grid, err, extra = {}, {}, []
    for j in ev_idx:
        x = (event_t[j] - t0) / spacing
        g = round(x)
        e = abs(x - g)
        if e > GRID_TOL:
            extra.append(j)
        elif g in grid:                       # two on one slot: the nearer is the pulse
            if e < err[g]:
                extra.append(grid[g])
                grid[g], err[g] = j, e
            else:
                extra.append(j)
        else:
            grid[g], err[g] = j, e
    n = len(pulse_t)
    gs = sorted(grid)
    best = None
    # shift s: grid g -> pulse g + s. Try every shift that keeps at least one event.
    for s in range(-gs[-1], n - gs[0]):
        inside = [(g, grid[g]) for g in gs if 0 <= g + s < n]
        cost = sum(abs((event_t[j] - off) - pulse_t[g + s]) for g, j in inside)
        key = (len(inside), -cost)
        if best is None or key > best[0]:
            best = (key, s, inside)
    _key, s, inside = best
    pairs = {g + s: j for g, j in inside}
    used = set(pairs.values())
    extra += [grid[g] for g in gs if grid[g] not in used]
    return pairs, sorted(extra)


PRECISE_TOL_US = 2000
"""Per-pulse match window once the records carry the trigger time.
source: residuals 4-245 us on 2026-12-09 runs, x ~8 margin. unit: us."""
PRECISE_TOL_FRAC = 0.2
"""... and never more than this fraction of the trigger spacing.
source: design choice (well inside half a period). unit: fraction."""
PRECISE_MAX_RESID_US = 300
"""Median |error| above this: the records are not trigger times (older
firmware) and the precise method is not used. source: 2026-12-09, per-row
fit residual 6-9 us; old firmware's loop stamps scattered ms. unit: us."""
PRECISE_CANDIDATES = 12
"""First pulses x first events tried as the starting offset. source: design
choice (covers strays before the first pulse). unit: count."""
PRECISE_WINDOW_MAX_FRAC = 0.45
"""The widened window after a long gap never exceeds this fraction of the
spacing, so it cannot reach the neighbouring pulse. source: design choice
(< 0.5). unit: fraction."""
RATE_MIN_SPAN_US = 200_000
"""The clocks' rate is taken from the first pair to the current one only once
they are this far apart. source: design choice (200 ms x 1000 ppm = 0.2 ms,
above the pairs' noise). unit: us."""
LINE_MIN_PAIRS = 3
"""A row gets its own clock line in the re-match only with at least this
many pairs; fewer use the line through all pairs. source: two points fit
any line exactly. unit: pairs."""


def _match_precise(flat: list, event_t: list, spacing: float) -> dict | None:
    """Since RP2350 f623325 (2026-12-09) every record's tOn is its trigger's
    ISR stamp: within ~30 us of the STM32's envelope start once the clocks'
    rate difference (~0.1 %) is taken out. Then each pulse simply takes the
    event at its time -- whatever the row structure (rows back to back make
    one burst the row method cannot split). Walks the pulses in time order,
    tracking offset and rate from the pairs so far. None when the records do
    not behave like trigger times (older firmware: loop-time stamps)."""
    tol = min(PRECISE_TOL_US, PRECISE_TOL_FRAC * spacing)
    pts = sorted(range(len(flat)), key=lambda i: flat[i][2])
    best, tried = None, []
    for pi in pts[:PRECISE_CANDIDATES]:
        for ej in range(min(PRECISE_CANDIDATES, len(event_t))):
            off, rate, anchor = event_t[ej] - flat[pi][2], 0.0, None
            off_start = off
            pairs, resid, last_j, last_p = {}, [], -1, None
            for i in pts:
                p = flat[i][2]
                want = p + off + (rate * (p - anchor[0]) if anchor else 0.0)
                # After a long gap the rate may not be known well yet (a short
                # first row): allow for the clocks parting by up to DRIFT_MAX
                # since the last pair, never past half a spacing.
                w = tol if last_p is None else min(PRECISE_WINDOW_MAX_FRAC * spacing,
                                                   tol + DRIFT_MAX * max(0.0, p - last_p))
                k = bisect.bisect_left(event_t, want)
                cand = [j for j in (k - 1, k) if 0 <= j < len(event_t) and j > last_j
                        and abs(event_t[j] - want) <= w]
                if not cand:
                    continue
                j = min(cand, key=lambda jj: abs(event_t[jj] - want))
                pairs[i] = j
                resid.append(abs(event_t[j] - want))
                last_j, last_p = j, p
                if anchor is None:
                    anchor = (p, event_t[j] - p)
                elif p - anchor[0] > RATE_MIN_SPAN_US:   # rate from the first pair to this one
                    rate = ((event_t[j] - p) - anchor[1]) / (p - anchor[0])
                off = event_t[j] - p - (rate * (p - anchor[0]) if anchor else 0.0)
            key = (len(pairs), -statistics.median(resid) if resid else 0)
            tried.append((len(pairs), off_start))
            if best is None or key > best[0]:
                best = (key, pairs, resid, off_start)
    if best is None:
        return None
    _key, pairs, resid, off_best = best
    # One uniform train with events lost at its ends lines up equally well
    # shifted by a pulse: the clocks have no common zero, so nothing tells the
    # two apart. Gaps between rows normally do; when they do not, this says
    # "cannot tell" rather than picking one.
    if any(n >= len(pairs) and abs(o - off_best) >= 0.5 * spacing for n, o in tried):
        return {"ambiguous": True}
    # Re-match once against straight lines through the pairs: an early pair
    # taken with a wide window (rate not known yet) is decided again with the
    # final offset and rate. One line PER ROW: the two clocks' rate difference
    # wanders (~30 ppm within a scan; one line over a 65 s scan was off by up
    # to 1 ms at its ends, 2026-12-09 21:46), inside a row it is a few tens
    # of us. A row with too few pairs uses the line through all of them.
    if len(pairs) >= LINE_MIN_PAIRS:
        def line(items):
            return _fit_line([flat[i][2] for i, _j in items],
                             [event_t[j] - flat[i][2] for i, j in items])
        glob = line(list(pairs.items()))
        by_row = {}
        for i, j in pairs.items():
            by_row.setdefault(flat[i][0], []).append((i, j))
        lines = {ri: line(it) for ri, it in by_row.items() if len(it) >= LINE_MIN_PAIRS}
        re_pairs, re_resid, used = {}, [], set()
        for i in pts:
            mx, my, rb = lines.get(flat[i][0], glob)
            want = flat[i][2] + my + rb * (flat[i][2] - mx)
            k = bisect.bisect_left(event_t, want)
            cand = [j for j in (k - 1, k) if 0 <= j < len(event_t) and j not in used
                    and abs(event_t[j] - want) <= tol]
            if cand:
                j = min(cand, key=lambda jj: abs(event_t[jj] - want))
                re_pairs[i] = j
                re_resid.append(abs(event_t[j] - want))
                used.add(j)
        if len(re_pairs) >= len(pairs):
            pairs, resid = re_pairs, re_resid
    if len(pairs) < MIN_MATCH_FRAC * min(len(flat), len(event_t)) or not resid \
            or statistics.median(resid) > PRECISE_MAX_RESID_US:
        return None
    return {"pairs": pairs, "residual_us": round(statistics.median(resid), 1), "tol_us": tol}


U32 = 1 << 32
"""The STM32 event clock's range: t_us is an unsigned 32-bit microsecond
count. source: STM32 pulse-event record (uint32 t_us). unit: us."""


def unwrap_u32(event_t: list) -> list:
    """The STM32's event t_us is a 32-bit microsecond count: it wraps every
    71.6 min (2026-12-09 21:48 a scan's events went 4.29e9 -> 0 at its 21st
    row, and every pairing by time failed). In id order a step back of more
    than half the range is a wrap; a smaller step back stays as it is (and is
    refused below as out of order)."""
    out, add = [], 0
    for t in event_t:
        if out and t + add < out[-1] - U32 // 2:
            add += U32
        out.append(t + add)
    return out


def match_rows(rows: list, event_t: list) -> dict:
    """rows: per row, its pulses' tOnUs (run timeline), [] for a row with no
    pulses. event_t: the events' t_us in id order.

    Returns {"ok", "pairs": {(row, k): event_idx}, "unmatched_events":
    [event_idx], "missing": {row: [k...]} (pulses with no event),
    "spacing_us", "offset_us" (at the first row), "drift_us" (last - first
    row offset), "why"?}. ok False = not trusted: pair by order instead."""
    n_p = sum(len(r) for r in rows)
    out = {"ok": False, "pairs": {}, "unmatched_events": list(range(len(event_t))), "missing": {}}
    if not n_p or not event_t:
        out["why"] = "no pulses or no events"
        return out
    if any(t is None for r in rows for t in r) or any(t is None for t in event_t):
        out["why"] = "a pulse or an event has no time"
        return out
    event_t = unwrap_u32(event_t)
    if any(b < a for a, b in zip(event_t, event_t[1:])):
        out["why"] = "event times not in id order"
        return out
    spacing = _spacing(event_t)
    wins = _windows(rows)
    if spacing:
        flat = [(ri, k, t) for ri, r in enumerate(rows) for k, t in enumerate(r)]
        pm = _match_precise(flat, event_t, spacing)
        if pm is not None and pm.get("ambiguous"):
            pm = None          # the row method may still tell (it needs a row that pairs one to one)
        if pm is not None:
            pairs = {(flat[i][0], flat[i][1]): j for i, j in pm["pairs"].items()}
            got = set(pairs)
            missing = {}
            for ri, k, _t in flat:
                if (ri, k) not in got:
                    missing.setdefault(ri, []).append(k)
            used = set(pairs.values())
            unmatched = [j for j in range(len(event_t)) if j not in used]
            # Where each unmatched event fell: between the pulses around it.
            by_e = sorted((event_t[j], ri, k) for (ri, k), j in pairs.items())
            where = {}
            for j in unmatched:
                x = bisect.bisect_left(by_e, (event_t[j],))
                if x < len(by_e):
                    ri = by_e[x][1]
                    k0 = min(k for (r2, k) in pairs if r2 == ri)
                    first_e = pairs[(ri, k0)]
                    if event_t[j] < event_t[first_e]:
                        where[j] = {"row": ri, "before_first_us": round(event_t[first_e] - event_t[j])}
                    else:
                        where[j] = {"row": ri, "inside_from_first_us": round(event_t[j] - event_t[first_e])}
                elif by_e:
                    ri = by_e[-1][1]
                    where[j] = {"row": ri, "after_last_us": round(event_t[j] - by_e[-1][0])}
            out.update(ok=True, method="precise", pairs=pairs, missing=missing, unmatched_events=unmatched,
                       where=where, spacing_us=round(spacing, 1), residual_us=pm["residual_us"])
            out.pop("why", None)
            return out
    off = _start_offset(event_t, rows, wins, spacing) if spacing else None
    if spacing is None or off is None or spacing <= 0:
        out["why"] = "no row whose events line up one to one (no starting offset)"
        return out
    off0 = off

    def walk(predict):
        """Every row in time order: its window, its events placed. Returns
        (pairs, extra, missing, clean) -- clean = [(row mid time, offset)] of
        the rows that paired one to one."""
        pairs, extra, missing, used, clean = {}, [], {}, set(), []
        for ri, lo, hi, m in wins:
            o = predict((lo + hi) / 2.0, clean)
            idx = [j for j in _in_window(event_t, lo + o - m, hi + o + m) if j not in used]
            got, left = _place_in_row(idx, event_t, rows[ri], o, spacing)
            for k, j in got.items():
                pairs[(ri, k)] = j
                used.add(j)
            extra += left
            used.update(left)
            miss = [k for k in range(len(rows[ri])) if k not in got]
            if miss:
                missing[ri] = miss
            if not miss and not left and len(got) >= CLEAN_ROW_MIN_PAIRS:
                clean.append(((lo + hi) / 2.0,
                              statistics.median(event_t[j] - rows[ri][k] for k, j in got.items())))
        return pairs, extra, missing, clean

    def extrapolate(t, clean):
        """Pass 1: the last clean row's offset, moved by the drift rate the
        clean rows so far show."""
        if len(clean) >= 2 and clean[-1][0] - clean[0][0] > EXTRAPOLATE_MIN_SPAN_US:
            rate = (clean[-1][1] - clean[0][1]) / (clean[-1][0] - clean[0][0])
            return clean[-1][1] + rate * (t - clean[-1][0])
        return clean[-1][1] if clean else off0

    # Pass 1 finds the rows that pair one to one whatever the offset is
    # within the margin (their event count forces it). The drift line fitted
    # through ALL of them then places every row in pass 2 -- interpolated,
    # not extrapolated from rows before it: a row with a pulse missing at an
    # end is decided by that offset, and an extrapolation 15 s ahead at
    # 1200 ppm is 18 ms off, more than half a pulse period.
    _p, _e, _m, clean1 = walk(extrapolate)
    a, b = off0, 0.0
    if len(clean1) >= 2 and clean1[-1][0] - clean1[0][0] > FIT_MIN_SPAN_US:
        mx, my, b = _fit_line([c[0] for c in clean1], [c[1] for c in clean1])
        a = my - b * mx
    elif clean1:
        a = statistics.median(c[1] for c in clean1)

    def fitted(t, _clean=None):
        return a + b * t
    pairs, extra, missing, clean = walk(fitted)
    predict = fitted
    off = fitted(wins[-1][2]) if wins else off0
    off0 = fitted(wins[0][1]) if wins else off0
    unmatched = sorted(set(range(len(event_t))) - set(pairs.values()))
    out.update(spacing_us=round(spacing, 1), offset_us=round(off0, 1), drift_us=round(off - off0, 1))
    if len(pairs) < MIN_MATCH_FRAC * min(n_p, len(event_t)):
        out["why"] = f"only {len(pairs)} of {min(n_p, len(event_t))} pulses paired"
        return out
    where = {}
    for j in unmatched:
        t = event_t[j] - predict(event_t[j] - off0)          # on the run timeline (1 step is enough)
        best = None
        for ri, lo, hi, _m in wins:
            if t < lo:
                w = {"row": ri, "before_first_us": round(lo - t)}
                d = lo - t
            elif t > hi:
                w = {"row": ri, "after_last_us": round(t - hi)}
                d = t - hi
            else:
                w = {"row": ri, "inside_from_first_us": round(t - lo)}
                d = 0.0
            if best is None or d < best[0]:
                best = (d, w)
        if best:
            where[j] = best[1]
    out.update(ok=True, method="rows", pairs=pairs, unmatched_events=unmatched, missing=missing, where=where)
    out.pop("why", None)
    return out
