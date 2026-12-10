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

from ct.client._pulse_match import match_rows, unwrap_u32

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


RUNS = json.loads((Path(__file__).parent / "data" / "pulse_match_2026-12-09.json").read_text(encoding="utf-8"))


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


# 6. Firmware f623325 (tOn = trigger ISR stamp), bench 2026-12-09 HV on: two rows
#    BACK TO BACK (one burst -- the row method cannot split it): paired pulse by pulse.
fx = json.loads((Path(__file__).parent / "data" / "pulse_match_f623325_bench.json").read_text(encoding="utf-8"))
m = match_rows(fx["rows"], [e[1] for e in fx["events"]])
check("f623325 bench, rows back to back: paired pulse by pulse", m["ok"] and m.get("method") == "precise"
      and m["pairs"] == {(ri, k): ri * 25 + k for ri in range(2) for k in range(25)}
      and m["residual_us"] < 100, (m.get("method"), m.get("why"), m.get("residual_us")))
# The old records (loop-time stamps) are NOT taken as trigger times.
check("old-firmware runs: not 'precise' (rows method)",
      all(match_rows([r["t_on_us"] for r in RUNS[k]["rows"]], [e[1] for e in RUNS[k]["events"]]).get("method")
          == "rows" for k in ("13:43:07", "14:11:55", "14:14:03")))

# 7. RP2350 ca45232, 2026-12-09 21:46-21:48, the TUBE-page flow (35 filaments x 50).
#    21:46:46: one clock line over the 65 s scan is off by up to 1 ms (the rate
#    wanders) -- the precise re-match must still take it. 21:48:31: the STM32's
#    32-bit t_us wrapped at row 21 -- unwrapped, it pairs like any other.
def check_ca45232_scans():
    """Each real scan: precise, and every pulse paired with its own event (in id order)."""
    fx7 = json.loads((Path(__file__).parent / "data" / "pulse_match_ca45232_scan.json").read_text(encoding="utf-8"))
    for key, run7 in fx7["runs"].items():
        m = match_rows(run7["rows"], [e[1] for e in run7["events"]])
        want = {}
        j = 0
        for ri, r in enumerate(run7["rows"]):
            for k in range(len(r)):
                want[(ri, k)] = j
                j += 1
        check(f"ca45232 scan {key}: precise, every pulse its own event", m["ok"] and m.get("method") == "precise"
              and m["pairs"] == want and m["residual_us"] < 50, (m.get("method"), m.get("why"), m.get("residual_us")))


check_ca45232_scans()
check("unwrap_u32: a wrap adds 2^32, a small step back stays",
      unwrap_u32([4294967000, 100, 200]) == [4294967000, 4294967396, 4294967496]
      and unwrap_u32([500, 400]) == [500, 400])
m = match_rows([[0, 30000]], [4294967200, 4294967296 + 29800 - 4294967296])
check("an event pair across the wrap pairs by time", m["ok"] and len(m["pairs"]) == 2, (m.get("why"), m["pairs"]))



def synth_precise(seed, n_rows=12, per=30, period=25980, ppm=-1100, back_to_back=False):
    rnd = random.Random(seed)
    rows, ev, t = [], [], 0.0
    for ri in range(n_rows):
        r = []
        for k in range(per):
            tt = t + k * period
            r.append(round(tt + rnd.uniform(-20, 20)))
            ev.append((3e9 + tt * (1 + ppm * 1e-6) + rnd.uniform(-20, 20), (ri, k)))
        rows.append(r)
        t += (per - 1) * period + (period if back_to_back else rnd.uniform(1.5e5, 3e6))
    return rows, ev


def check_precise_lost_and_strays():
    """Back-to-back rows, three lost events and three strays: every pair right."""
    rows, ev = synth_precise(11, back_to_back=True)
    lost = {(3, 0), (3, 29), (7, 12)}
    ev = [x for x in ev if x[1] not in lost]
    stray_t = [ev[100][0] + 12990, ev[0][0] - 82000, ev[-1][0] + 500000]      # mid-gap, before, after
    ev = sorted(ev + [(t, None) for t in stray_t])
    m = match_rows(rows, [round(x[0]) for x in ev])
    wrong = [key for key, j in m["pairs"].items() if ev[j][1] != key]
    check("precise, back to back, 3 lost + 3 strays: every pair right", m["ok"] and m.get("method") == "precise"
          and not wrong, (m.get("method"), m.get("why"), wrong[:3]))
    check("...the lost pulses listed, the strays unmatched",
          {(ri, k) for ri, ks in m["missing"].items() for k in ks} == lost
          and sorted(ev[j][0] for j in m["unmatched_events"]) == sorted(stray_t),
          (m["missing"], m["unmatched_events"]))
    check("...the stray before the first pulse is placed there",
          any(w.get("before_first_us", 0) > 50000 for w in m["where"].values()), m["where"])


check_precise_lost_and_strays()
rows, ev = synth_precise(12, n_rows=20, per=5, ppm=1400)          # short rows, 0.15-3 s apart
m = match_rows(rows, [round(x[0]) for x in ev])
check("precise, short rows far apart, +1400 ppm: all right", m["ok"] and m.get("method") == "precise"
      and all(ev[j][1] == key for key, j in m["pairs"].items()) and len(m["pairs"]) == 100, m.get("why"))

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
def check_pulse_without_event():
    """Row 7's pulse 23 has no event: only it is missing, its neighbours pair right."""
    rows, et = synth(seed=2)
    gone = 7 * 50 + 23
    m = match_rows(rows, et[:gone] + et[gone + 1:])
    check("a pulse in the middle with no event: that one missing, the rest right",
          m["ok"] and m["missing"] == {7: [23]} and m["pairs"][(7, 24)] == gone
          and m["pairs"][(7, 22)] == 22 + 7 * 50, (m.get("why"), m["missing"]))


check_pulse_without_event()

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



EVENT_LOSS_ROWS = 0.02
"""Share of events dropped in the random rows-method runs."""
EVENT_LOSS_PRECISE = 0.03
"""Share of events dropped in the random trigger-time runs."""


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
            if rnd.random() >= EVENT_LOSS_ROWS:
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


def check_random_runs(strays):
    """300 random runs: no crash (each one reported with its exception), most
    paired by time, (almost) no wrong pair."""
    crashed, not_ok, pairs, wrong = [], 0, 0, 0
    for seed in range(300):
        rows, ev = random_case(seed, strays)
        try:
            m = match_rows(rows, [round(x[0]) for x in ev])
        except Exception as exc:           # a crash is a finding: kept with its seed and reason
            crashed.append((seed, repr(exc)))
            continue
        if not m["ok"]:
            not_ok += 1
            check(f"random seed {seed}: not ok says why", bool(m.get("why")))
            continue
        pairs += len(m["pairs"])
        wrong += sum(1 for key, j in m["pairs"].items() if ev[j][1] != key)
    label = "with strays" if strays else "no strays"
    check(f"300 random runs ({label}): no crash", not crashed, crashed[:3])
    check(f"...most of them paired by time", not_ok <= 30, not_ok)
    # A stray that lands within a quarter period of the slot of a LOST event
    # cannot be told from it by time: a few in 100 000 with strays, none without.
    check(f"...wrong pairs: {wrong} of {pairs}", wrong == 0 if not strays else wrong <= pairs * 1e-4,
          (wrong, pairs))


for strays in (False, True):
    check_random_runs(strays)



# Trigger-time records (f623325): 200 random runs -- rows of 1-60 pulses, some
# back to back, period 8-50 ms, +-1500 ppm, 3 % of events lost, up to 4 strays
# anywhere within half a period of a real event. A pair is wrong only if a stray
# fell closer to the slot than its real event (tens of us: not two envelopes).
def random_precise(seed):
    rnd = random.Random(seed)
    period, ppm = rnd.choice([8000, 15000, 25980, 30000, 50000]), rnd.uniform(-1500, 1500)
    rows, ev, t = [], [], 0.0
    for _ in range(rnd.randint(1, 25)):
        if rnd.random() < 0.1:
            rows.append([])
            continue
        n, r = rnd.randint(1, 60), []
        for k in range(n):
            tt = t + k * period
            r.append(round(tt + rnd.uniform(-30, 30)))
            if rnd.random() >= EVENT_LOSS_PRECISE:
                ev.append((2e9 + tt * (1 + ppm * 1e-6) + rnd.uniform(-30, 30), (len(rows), k)))
        rows.append(r)
        t += (n - 1) * period + (period * rnd.randint(1, 3) if rnd.random() < 0.4 else rnd.uniform(1.5e5, 3e6))
    for _ in range(rnd.randint(0, 4)):
        if ev:
            ev.append((rnd.choice(ev)[0] + rnd.uniform(-0.5, 0.5) * period, None))
    ev.sort(key=lambda x: x[0])
    return rows, ev


bad, pairs, n_ok = [], 0, 0
for seed in range(200):
    rows, ev = random_precise(seed)
    m = match_rows(rows, [round(x[0]) for x in ev])
    if not m["ok"]:
        continue
    n_ok += 1
    real = {x[1]: x[0] for x in ev if x[1]}
    for key, j in m["pairs"].items():
        pairs += 1
        if ev[j][1] != key and not (key in real and abs(ev[j][0] - real[key]) < 100):
            bad.append((seed, key, ev[j][1]))
check(f"trigger-time records, 200 random runs: {n_ok} paired, {pairs} pairs, no wrong pair "
      f"except a stray within 100 us of the real event", n_ok >= 190 and not bad, bad[:5])

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: {FAILS}'}")
raise SystemExit(1 if FAILS else 0)
