# API reference — HV enable and schedules

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### HV enable

**This is NOT the same concept as "arming" a schedule.** `shv_arm` /
`fire_single_pulse` arm the RP2350's PULSE SCHEDULE — whether it's ready to
fire a brief, timed pulse on a SyncIn trigger. `enable_emission` /
`enable_focus` are a completely separate master power switch on the STM32
board — whether the HV rail itself is even powered at all. Nothing (pulsed
or continuous) can appear on the emission/focus bus unless the relevant
`enable_*` is `True`, regardless of the SHV schedule's armed state.

**`enable_emission(on: bool)`** — Turn the emission HV rail on or off. This
is an **absolute set, not a toggle**: `on=True` always commands ON and
`on=False` always commands OFF, regardless of whatever state it was in
before the call — matches the GUI's explicit **Emission ON** / **Emission
OFF** buttons and the wire-level `/stm32/hv_enable` request, which both
take an absolute `on` value.
`set_emission_v` only sets the DS3502 wiper (the target voltage) — it does
NOT energize the rail by itself; `enable_emission(True)` is the actual
power switch.

```python
ct.enable_emission(True)    # energize
...
ct.enable_emission(False)   # de-energize (always do this when finished)
```

**`enable_focus(on: bool)`** — Turn the focus HV rail on or off. Same
relationship to `set_focus_v` as above.

```python
ct.enable_focus(True)
ct.enable_focus(False)
```

**`hv_status()`** — Read the current HV enable/fault state.

```python
s = ct.hv_status()
print(s)   # {"emission_on": True, "focus_on": False,
           #  "ads1115_alert": False, "amc3301_diag": False}
if s["ads1115_alert"]:
    print("WARNING: ADS1115 alert flag set")
```

#### DC HV toggle — continuous current test (not a pulse)

A different bench-test shape than `fire_single_pulse`: instead of a brief,
scheduled pulse fired via the SHV schedule engine, this routes HV
*continuously* to one filament's board and reads the *steady-state* DC
current straight off the ADS1115 — useful for bench calibration or
verifying a board's HV switch and current path without going through the
pulse-schedule machinery at all.

The flow: [route HV to the filament's board](api_hv_grid_and_readback.md#hv-grid-switch-force-toggle)
→ wait for the switch to settle → [read the DC current](api_hv_grid_and_readback.md#hv-readback-ads1115)
→ switch it back off. `enable_emission` must already be `True` (and a
target voltage set) before this does anything — `hv_grid_set` only decides
*which* filament sees the already-live rail, exactly like a physical
mosfet/relay gating power to one board.

```python
import time

ct.set_emission_v(30)
ct.enable_emission(True)
time.sleep(0.3)   # let the rail settle

# Toggle the filament's HV grid switch ON — this is the per-filament
# "emission mosfet" that routes the live rail to board #5 specifically.
ct.hv_grid_set(5, on=True, force=True)
time.sleep(0.3)   # let the switch settle before reading

# Read the steady-state DC current (ADS1115), not a per-pulse measurement.
dc_ma = ct.read_emission_i()
print(f"filament 5 DC emission current: {dc_ma} mA")

# Switch it back off before moving to the next filament or tearing down.
ct.hv_grid_set(5, on=False, force=True)
time.sleep(0.1)

ct.enable_emission(False)   # de-energize the rail when fully done
```

To sweep several filaments, toggle one at a time — never grid more than one
on at once unless you specifically intend to sum their currents on the
shared bus:

```python
results = {}
ct.set_emission_v(30)
ct.enable_emission(True)
time.sleep(0.3)

for fil in [5, 6, 7]:
    ct.hv_grid_set(fil, on=True, force=True)
    time.sleep(0.3)
    results[fil] = ct.read_emission_i()
    ct.hv_grid_set(fil, on=False, force=True)
    time.sleep(0.1)

ct.enable_emission(False)
print(results)   # {5: 8.4, 6: 0.1, 7: 9.1}  (fil 6's switch may be
                  # unseated/faulty here — near-zero current with the
                  # switch commanded ON is worth investigating)
```

### Building a schedule

Nothing produced an emission table before these existed — a script either
hand-wrote the rows or read `buildSchedule`/`stepScan` out of `app.js`.

```python
sch  = ct.build_scan_schedule(mode="stationary", collimator_center=0)
plan = ct.build_scan_plan(sch["emission"], active_count=35, rotation_ms=360000)
v    = ct.validate_plan(plan, rotation_ms=360000, t_settle_ms=2000)
print(ct.gantt(plan, width=72))
```

**`build_scan_schedule(...)`** — ring geometry → emission rows. A faithful port
of the GUI's `buildSchedule`/`stepScan`, verified field-by-field against the
original JS under node across four parameter sets.

⚠ `ring_order` maps a RING POSITION to a filament. It is **not** the client's
`filament_order` (USER_INDEX → FID), which is applied later, on the wire.
Conflating them silently reorders the scan geometry while every index still
looks valid.

⚠ `truncated` is returned, not left implicit. Precision mode generates roughly
`N × (2·steps+1) × coverage` rows, so hitting the firmware's 8192 cap is the
**normal** case there — and a scan that quietly ends at ring step 21 of 96
reads exactly like one that ran fine.

**`build_scan_plan(emission, active_count, rotation_ms)`** — emission rows →
heating deltas + timing config, holding `active_count` filaments hot at once.

**`validate_plan(plan, rotation_ms, t_settle_ms)`** — is the pre-heat lead long
enough? This is the public view of the plan's timing: read `lead_ms`,
`lead_triggers` and `peak_active` from here, **not** from the plan dict's own
`_lead_triggers`/`_peak_active`, which are underscore-prefixed internals.

**`gantt(plan, width=72)`** — a text overlap chart. **`heating_windows(plan)`**
and **`is_active_at(plan, filament, trigger)`** answer "was F7 hot when trigger
42 fired?" without re-deriving the plan.

All four refuse a plan with no emission rows. An empty plan makes every count
compare 0 against 0, so `validate_plan`, `verify_schedule` and `download` all
used to pass vacuously — and `verify_schedule` runs immediately before arming,
so "nothing to check" was being reported as "checked".

### Schedule download

Loading a schedule onto the RP2350 is a multi-frame transfer (active-list
mapping, channel mask, timing config, the emission table itself, plus an
optional heat table) that has to land completely and correctly before arming
means anything. `download()` is the **same reliable, pipelined path the GUI
itself uses** — per-frame retries, currents caching, and a CRC you can check
with `verify_schedule()`. `fire_single_pulse` uses these two internally; you
rarely need to call them directly, but they're here for custom sequences.

**`download(plan, timeout=30.0)`** — Send a schedule plan to every connected
controller. The full emission list goes to *every* connected controller —
each RP2350 only fires the entries for filaments its own active-list
mapping actually owns, so this is safe even in a single-controller setup.

```python
plan = {
    # triggerEdge 0=rising, 1=falling — must match whatever actually drives
    # SyncIn (see shv_set_config below for the full explanation and the
    # failure mode when it's wrong: nothing fires, the run just times out).
    "config": {"interPulseMs": 3000, "maxOnMs": 40, "totalMs": 15000, "triggerEdge": 0},
    "emission": [{"filament": 5, "numPulses": 1, "widthUs": 1000}],
    "heating": [],   # empty — no pre-heat automation needed for an ad-hoc pulse
}
r = ct.download(plan)
print(r)   # {"ok": True, "results": [{"controller": 0, "ok": True, "emit": 1,
           #                           "heat": 0, "frames": 6, ...}]}
```

**`verify_schedule(plan)`** — Read the emission/heat table counts and CRC
back from every connected controller and confirm they match `plan`. Call
this after `download()`, before arming, to catch a corrupted or partial
transfer before firing anything.

```python
v = ct.verify_schedule(plan)
print(v)   # {"ok": True, "results": {"1": {"match": True, "emit": 1,
           #                                "crc": 418803015, ...}}}
if not v["ok"]:
    raise RuntimeError("schedule did not land correctly — do not arm")
```

Multi-filament plan (several entries in one schedule):

```python
plan = {
    "config": {"interPulseMs": 2000, "maxOnMs": 40, "totalMs": 30000,
               "triggerEdge": 0},   # 0=rising — see download() above
    "emission": [
        {"filament": 5,  "numPulses": 1, "widthUs": 1000},
        {"filament": 10, "numPulses": 1, "widthUs": 1000},
        {"filament": 15, "numPulses": 2, "widthUs": 800},
    ],
    "heating": [],
}
ct.download(plan)
ct.verify_schedule(plan)
ct.shv_arm(1, repeats=1)
```
