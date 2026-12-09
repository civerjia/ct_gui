"""Pair the STM32's measured pulse events with scan_view's rows and pulses
BY TIME, not by order.

Until 2026-12-09 scan_view gave the k-th measured event to the k-th counted
pulse. One extra event -- a current with no pulse of the run behind it --
moved every later pulse onto its neighbour's measurement, and the run's last
real event was never collected. 14:11:55 and 14:40:14 that day: an event
82 ms / 624 ms BEFORE the first row's first pulse (a switch closed with ~no
emission; the envelope timed out at 65.5 ms) became "pulse 0".

What the two sides give (measured on the 2026-12-09 runs):
  * the RP2350 records' tOnUs share ONE run timeline across both
    controllers, but they are NOT the pulse times: in precision mode the PIO
    fires each pulse on its trigger edge, and the record is written later,
    when the main loop's tick (SimpleHvSchedule::pioTick_, micros() of that
    tick) accounts for it -- several pulses per tick at times. So the
    records' times scatter by up to ~10 ms (gaps of 14-36 ms for a 26 ms
    trigger) while the pulses themselves do not. The two timelines also run
    ~1200 ppm apart (-67 ms over a 57 s run; most likely the STM32's clock,
    not measured);
  * the STM32 events' t_us are the envelope starts: 25.98 ms apart within a
    row, every one.
A pulse-by-pulse time match cannot work with that jitter. Two levels can:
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

ROW_MARGIN_MAX_US = 60000     # a row's window: its pulses +- this much ...
ROW_MARGIN_GAP_FRAC = 0.4     # ... and never more than this fraction of the gap to the next row
GRID_TOL = 0.25               # an event further than this many spacings off the grid is not a pulse
MIN_MATCH_FRAC = 0.9          # pairs / min(pulses, events) below this: not trusted
BURST_GAP = 2.5               # events further apart than this many spacings: separate bursts
START_ROWS = 6                # first rows x ...
START_BURSTS = 10             # ... first bursts that may set the starting offset
START_CHECK = 6               # following rows that vote on it
DRIFT_MAX = 0.002             # the two clocks part by at most this (measured ~0.0012)
START_TOL_US = 30000          # a following row's burst must start this close to the prediction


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
    if any(b < a for a, b in zip(event_t, event_t[1:])):
        out["why"] = "event times not in id order"
        return out
    spacing = _spacing(event_t)
    wins = _windows(rows)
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
            if not miss and not left and len(got) >= 5:
                clean.append(((lo + hi) / 2.0,
                              statistics.median(event_t[j] - rows[ri][k] for k, j in got.items())))
        return pairs, extra, missing, clean

    def extrapolate(t, clean):
        """Pass 1: the last clean row's offset, moved by the drift rate the
        clean rows so far show."""
        if len(clean) >= 2 and clean[-1][0] - clean[0][0] > 2e6:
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
    if len(clean1) >= 2 and clean1[-1][0] - clean1[0][0] > 1e6:
        xs, ys = [c[0] for c in clean1], [c[1] for c in clean1]
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 0 else 0.0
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
    out.update(ok=True, pairs=pairs, unmatched_events=unmatched, missing=missing, where=where)
    out.pop("why", None)
    return out
