#!/usr/bin/env python3
"""scan_view's measured events paired with pulses BY TIME (ct/client/_pulse_match).

Real runs of 2026-12-09 (tests/data/pulse_match_2026-12-09.json: per row the
RP2350 records' tOnUs, per event id / STM32 t_us / on_us), plus synthetic
cases for what the real ones do not cover. Offline.

    python3 tests/test_pulse_match.py
"""
import _path  # noqa: F401

import json
import random
from pathlib import Path

from ct.client._pulse_match import match_rows

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


RUNS = json.loads((Path(__file__).parent / "data" / "pulse_match_2026-12-09.json").read_text())


def run(key):
    v = RUNS[key]
    rows = [r["t_on_us"] for r in v["rows"]]
    ev = v["events"]
    return v, rows, ev, match_rows(rows, [e[1] for e in ev])


def order_pairs(rows, n_ev, skip=()):
    """What pairing by order gives: (row, k) -> event index."""
    out, c = {}, 0
    for ri, r in enumerate(rows):
        for k in range(len(r)):
            while c in skip:
                c += 1
            if c < n_ev:
                out[(ri, k)] = c
            c += 1
    return out


# 1. A clean run: time pairing == order pairing, nothing left over.
v, rows, ev, m = run("13:43:07")
check("13:43 clean run: ok, every pulse paired", m["ok"] and len(m["pairs"]) == 1350, m.get("why"))
check("...exactly as order pairs them", m["pairs"] == order_pairs(rows, len(ev)))
check("...no unmatched event, no missing pulse", m["unmatched_events"] == [] and m["missing"] == {})

# 2. 14:11:55: an event 82 ms before the first row, envelope timed out (65535).
v, rows, ev, m = run("14:11:55")
first_row = next(ri for ri, r in enumerate(rows) if r)
check("14:11 extra event: ok", m["ok"], m.get("why"))
check("...the 65535 event is left out", [ev[j][0] for j in m["unmatched_events"]] == [10115]
      and ev[0][2] == 65535, m["unmatched_events"])
check("...said to be before the first pulse of the first row",
      m["where"][0]["row"] == first_row and m["where"][0]["before_first_us"] > 20000, m["where"])
check("...that row's first pulse has no event (the long envelope swallowed it)",
      m["missing"] == {first_row: [0]}, m["missing"])
second_row = next(ri for ri, r in enumerate(rows) if r and ri > first_row)
check("...every later pulse keeps ITS event (order would shift them all by one)",
      all(m["pairs"][(first_row, k)] == k for k in range(1, 50))
      and m["pairs"][(second_row, 0)] == 50, [m["pairs"].get((first_row, 1)), m["pairs"].get((second_row, 0))])

# 3. 14:40:14: the same, 624 ms before.
v, rows, ev, m = run("14:40:14")
check("14:40 extra event 624 ms early: left out, ok", m["ok"] and [ev[j][0] for j in m["unmatched_events"]] == [15513],
      (m.get("why"), m["unmatched_events"]))

# 4. 14:14:03: a 3 us glitch event in the middle -- order mis-paired 549 pulses.
v, rows, ev, m = run("14:14:03")
glitch = [j for j in range(len(ev)) if ev[j][2] < 100]
check("14:14 3-us glitch event: left out", m["ok"] and m["unmatched_events"] == glitch and len(glitch) == 1,
      (m["unmatched_events"], glitch))
op = order_pairs(rows, len(ev), skip=set(glitch))
same = sum(1 for key, j in m["pairs"].items() if op.get(key) == j)
check("...every pulse paired as if the glitch were not there", same == len(m["pairs"]) == 899,
      (same, len(m["pairs"])))

# 5. Stopped runs (14:39, 17:23): fewer events than pulses, the last row cut.
for key in ("14:39:05", "17:23:18"):
    v, rows, ev, m = run(key)
    check(f"{key} stopped run: ok, every event paired, the cut row's pulses missing",
          m["ok"] and len(m["pairs"]) == len(ev) and m["unmatched_events"] == [] and len(m["missing"]) == 1,
          (m.get("why"), len(m["pairs"]), len(ev), m["missing"].keys()))


# ── synthetic ────────────────────────────────────────────────────────────────
def synth(n_rows=20, per=50, period=25980, row_gap=1_600_000, jitter=10000, ppm=-1200,
          off=2_700_000_000, seed=1):
    """Rows of pulses on the records' timeline (jittered) and the exact
    STM32 event times (rate error ppm)."""
    rnd = random.Random(seed)
    rows, ev_true, t = [], [], 0.0
    for _ in range(n_rows):
        r = []
        for k in range(per):
            true = t + k * period
            r.append(round(true + rnd.uniform(-jitter, jitter)))
            ev_true.append(off + true * (1 + ppm * 1e-6))
        rows.append(r)
        t += (per - 1) * period + row_gap
    return rows, [round(x) for x in ev_true]


rows, et = synth()
m = match_rows(rows, et)
check("synthetic 1000 pulses, +-10 ms jitter, -1200 ppm: all paired in order",
      m["ok"] and m["pairs"] == order_pairs(rows, len(et)), m.get("why"))

# A pulse in the middle with no event.
rows, et = synth(seed=2)
gone = 7 * 50 + 23
et2 = et[:gone] + et[gone + 1:]
m = match_rows(rows, et2)
check("a pulse in the middle with no event: that one missing, the rest right",
      m["ok"] and m["missing"] == {7: [23]} and m["pairs"][(7, 24)] == gone and m["pairs"][(7, 22)] == 22 + 7 * 50,
      (m.get("why"), m["missing"]))

# An extra event between two pulses of a row, and one between rows.
rows, et = synth(seed=3)
extra_in = et[5 * 50 + 10] + 9000            # 9 ms after a pulse: off the grid
extra_between = et[11 * 50 + 49] + 700_000   # in the gap after row 11
et3 = sorted(et + [extra_in, extra_between])
m = match_rows(rows, et3)
ue = [et3[j] for j in m["unmatched_events"]]
check("extra events inside a row and between rows: both left out", m["ok"] and sorted(ue) == sorted([extra_in, extra_between]),
      (m.get("why"), ue))
check("...nothing missing", m["missing"] == {}, m["missing"])

# Rows with no pulses (skipped / fake turns) in between.
rows, et = synth(seed=4)
rows2 = rows[:3] + [[]] + rows[3:6] + [[], []] + rows[6:]
m = match_rows(rows2, et)
check("empty rows in between: ignored, all paired", m["ok"] and len(m["pairs"]) == len(et), m.get("why"))

# Things it must refuse (caller pairs by order and says so).
check("no events -> not ok", match_rows(rows, [])["ok"] is False)
check("a pulse without a time -> not ok", match_rows([[0, None, 52000]], [1, 2, 3])["ok"] is False)
check("events out of id order -> not ok", match_rows([[0, 26000, 52000]], [10, 5, 30])["ok"] is False)
rows, et = synth(n_rows=3, seed=5)
noise = sorted(random.Random(9).uniform(et[0], et[-1]) for _ in range(len(et)))
check("events that do not fit any timing -> not ok", match_rows(rows, [round(x) for x in noise])["ok"] is False)



# Random runs: row sizes 3-60, rows 0.15-3 s apart, empty rows, trigger
# period 8-50 ms, records' jitter up to 10 ms, clock error up to 1500 ppm,
# 2 % of events lost, and (second set) up to 3 stray events each.
def random_case(seed, strays):
    rnd = random.Random(seed)
    period = rnd.choice([8000, 15000, 25980, 30000, 50000])
    ppm, jit = rnd.uniform(-1500, 1500), rnd.uniform(0, min(10000, 0.38 * period))
    off = rnd.uniform(1e8, 3e9)
    rows, ev, t = [], [], 0.0
    for _ in range(rnd.randint(1, 30)):
        if rnd.random() < 0.15:
            rows.append([])
            continue
        n, r = rnd.randint(3, 60), []
        for k in range(n):
            tt = t + k * period
            r.append(round(tt + rnd.uniform(-jit, jit)))
            if rnd.random() > 0.02:
                ev.append((off + tt * (1 + ppm * 1e-6) + rnd.uniform(-30, 30), (len(rows), k)))
        rows.append(r)
        t += (n - 1) * period + rnd.uniform(max(150000, 4 * period), 3e6)
    for _ in range(rnd.randint(0, 3) if strays else 0):
        if ev:
            base = rnd.choice(ev)[0]
            ev.append((base + rnd.choice([1, -1]) * rnd.uniform(0.35, 0.65) * period
                       if rnd.random() < 0.5 else base + rnd.uniform(-9e5, 9e5), None))
    ev.sort(key=lambda x: x[0])
    return rows, ev


for strays in (False, True):
    crashed, not_ok, pairs, wrong = 0, 0, 0, 0
    for seed in range(300):
        rows, ev = random_case(seed, strays)
        try:
            m = match_rows(rows, [round(x[0]) for x in ev])
        except Exception:
            crashed += 1
            continue
        if not m["ok"]:
            not_ok += 1
            check(f"random seed {seed}: not ok says why", bool(m.get("why")))
            continue
        pairs += len(m["pairs"])
        wrong += sum(1 for key, j in m["pairs"].items() if ev[j][1] != key)
    label = "with strays" if strays else "no strays"
    check(f"300 random runs ({label}): no crash", crashed == 0, crashed)
    check(f"...most of them paired by time", not_ok <= 30, not_ok)
    # A stray that lands within a quarter period of the slot of a LOST event
    # cannot be told from it by time: a few in 100 000 with strays, none without.
    check(f"...wrong pairs: {wrong} of {pairs}", wrong == 0 if not strays else wrong <= pairs * 1e-4,
          (wrong, pairs))

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: {FAILS}'}")
raise SystemExit(1 if FAILS else 0)
