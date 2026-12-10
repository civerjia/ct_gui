# API reference — firing a list of filaments (scan_view)

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Firing a list of filaments: `scan_view`

**Runnable example** with every argument: [`examples/scan_view.py`](../../examples/scan_view.py).
**Design and flow** (timeline and who-tells-whom diagrams, every fault and
timeout): [`docs/scan_view_design.md`](../scan_view_design.md). Needs RP2350
firmware 5c77778+ on every controller it uses.

`scan_view` fires a list of filaments **strictly in that order**, each the
moment it is **hot**, with the next ones already heating. Every filament ends
at its **voltage IDLE** (since 2026-11-02; see
[IDLE in voltage mode](api_power_state.md#idle-in-voltage-mode)). Learn the IDLE voltages once with
`ct.learn_idle_voltages()`. A filament without one refuses the run. `idle_ma` is
no longer used: pass `None`.

```python
def on_armed(filament):        # the SYSTEM calls this, once per filament,
    my_trigger.send(20)        # in list order: that filament is hot and
                               # its row released -- send its edges now
                               # (my_trigger = your trigger source)

r = ct.scan_view(
    [23, 24, 25],              # fired in this order
    active_mv={23: 7688, 24: 7698, 25: 8228},  # each one's voltage, mV
    idle_ma=None,              # unused: back to each one's IDLE voltage
    settle_ms=1000,            # hot = this long after its FIRST arrival, ms
    preheat_ahead="auto",      # heat ahead: "auto" (learnt) or N filaments
    preheat_margin_s=0.3,      # "auto": start heating this much earlier, s
    max_hot=6,                 # at most this many heating at once
    max_voltage_drop_mv=500,   # dropping more than this below = not hot
    on_armed=on_armed,         # required with trigger="ext"
    trigger="ext",             # "sim" = the library fires, "ext" = your edges
    num_pulses=20,             # pulses per filament = edges per filament
    width_us=15000,            # pulse width, us
    pulse_interval_ms=None,    # "sim": spacing of its pulses, ms
    trigger_timeout_ms=30,     # firmware: longest wait for the next edge
                               # of the SAME filament, ms (not between them)
    max_on_ms=66,              # firmware cap on one pulse, ms
    total_ms=None,             # firmware cap on the whole list (None = computed)
    shot_wait_timeout_s=9.0,   # its pulses done within this after on_armed, s
    heat_timeout_s=6.0,        # first arrival within this after its raise, s
    on_armed_timeout_s=None,   # on_armed must return within this (None = 9.0)
    no_pulse_timeout_s=None,   # stop if no pulse at all for this long
                               # (None = heat_timeout_s + settle + shot_wait)
    link_lost_timeout_s=5.0,   # stop if a controller is lost this long, s
    verify=True,               # read the schedule back before arming
    measure=True,              # STM32 measures every pulse: mA, mAms
    rate_hz=1000000, bg_gap_us=100.0, bg_window_us=50.0)
for x in r["rows"]:
    print(x["filament"], x["fired"], x.get("skipped"), x.get("mams"))
```

**Hot** is decided by the RP2350 (`CH_GET_HOT`): `settle_ms` has passed
since the filament FIRST arrived at its voltage (within 150 mV), and its
heating has not been interrupted since. Interrupted means:
- an output fault;
- a lost board;
- more than `max_voltage_drop_mv` below its target on 3 reads.

Voltage wobble short of that does not matter.

**Order.** The whole list is one gated schedule. The firmware fires only the
row the host released, and only while that row's filament is hot. Any other
edge is dropped and counted (`dropped_edges`). So:
- a filament that is hot early waits for its turn, and then goes at once;
- a stray or extra edge can never fire another filament.

**`on_armed(filament)`.** The SYSTEM calls your function once per filament,
in list order, with the filament number, when that filament is hot and its row
is released. Send its `num_pulses` edges there and return. It runs in its own
thread and must return within `on_armed_timeout_s`. Faults are still watched
while it runs.

**Faults.**

Dangerous ones stop the run at once (disarm, everything to IDLE). The reason
is in `r["stopped"]`.
- SHV fault;
- a MOS stuck on after a pulse;
- HV guard tripped;
- vacuum over its limit;
- a controller lost longer than `link_lost_timeout_s`;
- host and firmware disagree on the row;
- `on_armed` still running after `on_armed_timeout_s`, or taking the wrong
  arguments;
- no pulse at all for `no_pulse_timeout_s`;
- Ctrl-C.

Data loss is recorded on that filament's row, and the rest goes on.
- never hot within `heat_timeout_s` + `settle_ms`: skipped;
- heating interrupted: skipped; a faulted output is put to SLEEP after the
  run;
- `on_armed` raised;
- its edges incomplete within `shot_wait_timeout_s`: the rest of its pulses
  are skipped.

**No filament is skipped** (2026-10-30). One that cannot fire -- not hot,
heating interrupted, VOLTAGE refused, dead -- gets a **fake turn**: at its
place in the order `on_armed(f)` is still called (sim: the train still runs),
so the detector gets its frames, but there is no HV. Its firmware row is
skipped (a dead filament has none), and the next row is released only after
all `num_pulses` of those edges were dropped (or `shot_wait_timeout_s`), so a
fake edge never fires the next filament. The row says `fake_armed`, `skipped`
(why) and `ignored_edges`; the result's `ignored_edges` counts them apart from
`dropped_edges`. The run is not `ok` (that filament's data is missing). A dead
filament no longer refuses the call; only a list of nothing but dead ones does.
A board the firmware's pre-arm check would refuse -- at STOP (isolated rail
off), absent, lost, or on a dark channel -- is found from the board snapshot
before the arm and gets the same fake turn (2026-11-01: after an HV-guard trip
set eleven filaments to STOP, every scan failed to arm). It is not raised from
STOP; bring it up yourself when it is safe.

**Before:** every filament of the list at IDLE. The emission and focus rails
are not checked or switched (as `fire_single_pulse`) -- that is the
operator's job; with them off a measured pulse reads ~0 mA.

`scan_views(views, active_mv, idle_ma, settle_ms, move_to=..., move_s=...,
**scan_view_args)` runs `scan_view` per view. Every view runs every one of its
filaments -- one that cannot fire gets a fake turn in each view, so every view
gives the detector the same frames; `failed` lists, per filament, the views it
had a fake turn in (`left_out` is always `[]` now). A dangerous stop ends the
run.

**`filament_perf(filaments=None)`** returns the per-filament table that
`scan_view` keeps (`state/filament_perf.json`), which `preheat_ahead="auto"`
learns from:
- voltage;
- time to arrive;
- time hot and only waiting;
- failures.

#### VOLTAGE heating in `fire_single_pulse` (`active_mv=`)

**The voltage loop** (RP2350 fw `feat/pulse-instant-heat`): the output ramps
at the slew without being read; once it is at its setpoint the firmware reads
the INA219 load voltage (and current) every 50 ms, trims the setpoint by the
error (cable / shunt drop, up to +1.5 V above the target, never past the
voltage cap) and reports **arrived** when the measured load voltage is within
**±150 mV** of `active_mv` on two reads in a row; after that it keeps reading
every 500 ms — a drift is trimmed, one past ±150 mV drops "arrived" again. An
output that collapses (TPS trip) is the guardian's to re-enable; the loop then
brings it back. Two registers per read: far lighter on I²C than the 20 ms
current loop.

Give `active_ma` **or** `active_mv`, not both; `idle_ma` is required with
either. After the arm the filament goes to a *timed* VOLTAGE
(`voltage_one(active_s=...)`, below: IDLE-first guard, dead-man, back to
`idle_ma`, refused above the voltage cap); `on_armed` and the trigger wait for
the firmware's **arrival** within `heat_timeout_s`, exactly as for ACTIVE —
not arrived (still climbing, `capped` at the output limit, or a fault) = not
fired, back to `idle_ma`. Firmware without the voltage loop never reports
arrival in VOLTAGE mode, so on it every voltage shot is refused, with that
reason. The current and voltage it actually fired at are in
every pulse record (`heat_meas_mA`, `heat_bus_mV`, `heat_cmd_mV`, see
[the heating at the moment each pulse fired](api_scan_view_timing.md#the-heating-current-at-the-moment-each-pulse-fired)),
which is the data for choosing each filament's voltage.
`result["heating"]` = `{"mode": "voltage", "commanded_mv", "arrival", "elapsed_s",
"measured_ma", "cc_mode", ...}`.

```python
r = ct.fire_single_pulse(5, active_mv=7600, idle_ma=1200, measure=True)
for rec in r["records"]:
    print(rec["heat_meas_mA"], "mA at", rec["heat_bus_mV"], "mV (cmd", rec["heat_cmd_mV"], ")")
```

> The wait polls the cached-current read (no I2C on the RP2350; the voltage loop
> keeps it fresh), backing off from 0.1 to 0.3 s. `examples/fire_voltage_mode.py`
> is a complete run.

**Return value** — a dict, always; never raises:

```python
# success:
{
    "ok": True,          # whether the fired-pulse log confirms this filament actually fired
    "fired": 1,           # count of matching pulse-log records
    "records": [...],     # [{"filament": 0, "seq": 0, "tOnUs": ..., "durationUs": 998, "flags": 0}]
    "status": {...},      # the final shv_status() snapshot (state, elapsedMs, totalPulsesDone, ...)
}
# failure (dead filament, download/verify/arm failure, SHV fault, or timeout)
# — "fired"/"records"/"status" are still present so you can destructure the
# same shape either way:
{
    "ok": False,
    "error": "...",      # human-readable reason
    "fired": 0, "records": [], "status": {},
    "dead": True,        # present only if the filament was in the dead mask
    "timeout": True,     # present only if the poll timed out
}
```

#### `trigger` — `"sim"` vs. `"ext"`

The RP2350 always fires on a **SyncIn** electrical edge — `fire_single_pulse`
downloads the schedule and arms it either way; `trigger` only controls
**where that edge comes from**.

**`trigger="sim"`** (the default) — after arming, the call additionally
tells the ESP32 firmware to generate the SyncIn pulse(s) itself (a
loopback/simulate path, no external wiring needed). Use this for bench
testing with nothing hooked up to the SyncIn line.

```python
result = ct.fire_single_pulse(filament=0, trigger="sim")
```

**`trigger="ext"`** — the call arms the schedule and then just **polls**
`shv_status()` until it completes; it does **not** generate any pulse
itself. A real electrical edge must appear on the RP2350's SyncIn hardware
pin from somewhere outside this API — typically the actual scan hardware
(a gantry rotary encoder pulse, a bench pulse/function generator, a manual
trigger button, or the chained `SyncOut` of an upstream controller).
Your script's job is only to arm in time and then wait; the physical
trigger is out of the Python API's control entirely.

```python
# Arm and wait for a real external SyncIn edge (e.g. someone presses a
# hardware trigger button, or an encoder pulse arrives from the gantry).
# fire_single_pulse blocks (polling) until the RP2350 reports COMPLETE,
# FAULT, or shot_wait_timeout_s elapses.
result = ct.fire_single_pulse(
    filament=0,
    trigger="ext",
    shot_wait_timeout_s=30.0,   # give the external source enough time to fire
)
print(result)  # {"ok": True, "fired": 1, "records": [...], "status": {...}}
```

If you need to confirm the schedule is armed and WAITING before the
external edge arrives (e.g. to signal a separate trigger system "go
ahead now"), build it with [`download()`](api_hv_enable_and_schedule.md#schedule-download) — the real
transfer path, same as `fire_single_pulse` uses internally — instead of
`fire_single_pulse`'s all-in-one wrapper:

```python
import time

ct.shv_disarm(1)
plan = {
    "config": {"interPulseMs": 3000, "maxOnMs": 40, "totalMs": 30000,
               "triggerEdge": 0},   # 0=rising — see download() above
    "emission": [{"filament": 0, "numPulses": 1, "widthUs": 1000}],
    "heating": [],
}
ct.download(plan)
ct.verify_schedule(plan)
ct.shv_arm(1, repeats=1)

print("armed — waiting for external SyncIn edge")
# ... signal your external trigger system to fire now ...

deadline = time.monotonic() + 30.0
while time.monotonic() < deadline:
    st = ct.shv_status(1)
    if st.get("state") == 3:  # COMPLETE (shv_status returns {} on a failed read)
        print("fired:", ct.shv_pulse_log(1))
        break
    if st["state"] == 4:      # FAULT
        print("fault:", st)
        break
    time.sleep(0.05)
```
