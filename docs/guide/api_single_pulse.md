# API reference — single-filament HV pulse

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Single-filament HV pulse

**High-level** (recommended):

```python
result = ct.fire_single_pulse(
    filament=0,          # 0–95
    num_pulses=1,
    width_us=1000,       # pulse width in µs
    pulse_interval_ms=400,    # spacing between pulses (sim: what is fired)
    trigger_timeout_ms=None,  # longest wait for the next trigger (default: sim 2x+100, ext 3000)
    max_on_ms=40,        # firmware safety guard (ms)
    total_ms=15000,      # schedule timeout (ms)
    controller=1,        # 1 or 2
    trigger="sim",       # "sim" = ESP32 SyncIn; "ext" = external edge
    timeout_s=15.0,
    verify=True,         # confirm the download landed before arming
)
```

Internally: `disarm → download() → verify_schedule() → arm → trigger → poll`
— it builds a one-entry plan from your arguments and runs it through the
same [download](api_hv_enable_and_schedule.md#schedule-download) path described above, not a hand-rolled
sequence of individual SHV commands.

#### Arguments, one at a time

**`filament`** (required, int, 0–95) — the global filament index to fire.
Resolved server-side to a physical (controller, channel, position) via the
active-list mapping. Returns `{"ok": False, "dead": True, ...}`
immediately if the filament is in your dead mask — does not raise.

```python
ct.fire_single_pulse(filament=42)
```

**`num_pulses`** (default `1`) — how many pulses fire in this one burst.
Each pulse is `width_us` long, spaced `pulse_interval_ms` apart. Use more than
1 to fire a repeated burst on the same filament in one schedule.

```python
ct.fire_single_pulse(filament=0, num_pulses=1)   # single shot
ct.fire_single_pulse(filament=0, num_pulses=5)   # 5-pulse burst
```

**`width_us`** (default `1000`) — the HV-on duration of each pulse, in
microseconds. Must stay under the firmware's `max_on_ms` safety guard
(1000 µs = 1 ms here, comfortably under the 40 ms default). **Wire-format
limit: a uint16 field, 0–65535 µs** (~65.5 ms) — a value outside that range
is rejected client-side with a clear error before any network call.

```python
ct.fire_single_pulse(filament=0, width_us=500)    # 0.5 ms pulse
ct.fire_single_pulse(filament=0, width_us=2000)   # 2 ms pulse
```

**`pulse_interval_ms`** (default `CTClient.SHOT_PULSE_INTERVAL_MS` = `400`
with `trigger="sim"`; it was 3000 before 2026-10-14) — the spacing
between pulses, in ms. With `trigger="sim"` it is exactly what is fired:
the simulated trigger produces one edge every `pulse_interval_ms`. With an
external trigger the spacing is whatever your trigger source does; pass it
only so the `measure=True` spacing check and the detector's timeout know it.

```python
ct.fire_single_pulse(filament=0, num_pulses=3, pulse_interval_ms=500)
# 3 pulses, 500 ms apart
```

**`trigger_timeout_ms`** (default: sim `2 × pulse_interval_ms + 100`,
external `3000`) — NOT a spacing: the **longest** wait for the next trigger.
It is the firmware's runtime watchdog (`interPulseMs` on the wire): if no
trigger arrives within this long after the last one, the RP2350 faults the
whole run (`stopReason` "inter-pulse timeout"); a late trigger is not
skipped. With a slow or irregular external trigger, set it above the
longest gap your source can produce. Must be longer than
`pulse_interval_ms` — equal values make every edge race its own deadline
(measured: faulted after one pulse).

```python
# external trigger that fires about every 2 s, sometimes 4 s apart
ct.fire_single_pulse(filament=0, num_pulses=10, trigger="ext",
                     trigger_timeout_ms=6000, total_ms=60000)
```

**One name, two defaults, everywhere.** Every function that fires pulses
takes the spacing as `pulse_interval_ms` (old names `inter_pulse_ms`,
`pulse_gap_ms`, `simulate_sync`'s `interval_ms` still accepted; giving an
old and the new name together is refused). Defaults are two class
constants, not per-function numbers:

| Constant | Value | Used by | Why |
|---|---|---|---|
| `SHOT_PULSE_INTERVAL_MS` | 400 ms | `fire_single_pulse`, `shot_prepare`, `measure_pulse_current`, `mosfet_test`, `mosfet_sweep`, `emission_vs_heating`, `measure_emission_pedestal` | single shots and per-filament tests; what the MOSFET / emission tests have run at on the rig |
| `TRAIN_PULSE_INTERVAL_MS` | 100 ms | `emission_ramp` (30 pulses = 3 s), `emission_calibration` | a train fired through a heating climb: the spacing is the sampling of the climb |

Before 2026-10-14 the defaults were 3000 / 400 / 800 / 120 / 100 depending on
the function, with no stated reason.

**`inter_pulse_ms`** — the OLD name, still accepted with its old meaning,
which depended on the trigger: with `trigger="sim"` it is
`pulse_interval_ms`; with an external trigger it is `trigger_timeout_ms`
(only the timeout — it never set the spacing, despite the old "minimum gap"
description). The result then carries a `"note"` saying which one it was
taken as. Passing it together with either new name is refused.

**Limits** — refused with `ok=False` and the reason, never silently
changed:

| Argument | Range | Why |
|---|---|---|
| `num_pulses` | 1 – 255 | one byte on the wire |
| `width_us` | 1 – 65535 µs | uint16; also ≤ `max_on_ms × 1000` or arm is rejected |
| `max_on_ms` | 0 – 65535 ms | uint16; checked once at arm |
| `pulse_interval_ms` | sim: 10 – 2147483597 ms | the simulated trigger cannot space edges closer than 10 ms (it used to raise smaller values to 10 silently); the top keeps `2 × interval + 100` inside uint32 |
| | > `width_us / 1000` | the next pulse may not start before this one ends |
| | `measure=True`: ≥ 0.5 ms | each pulse's backgrounds need 2 × (gap 200 + window 50) µs |
| `trigger_timeout_ms` | 1 – 4294967295 ms, > `pulse_interval_ms` | uint32 |
| `total_ms` | 1 – 4294967295 ms | uint32; with sim it must exceed `(num_pulses − 1) × pulse_interval_ms + width` |

**`max_on_ms`** (default `40`) — firmware safety guard, checked at **arm
time** (not a live runtime cutoff mid-pulse): the RP2350 compares
`width_us` against `max_on_ms × 1000` for every entry in the schedule, and
if any pulse would exceed it, `arm()` itself is rejected — the schedule
never starts firing at all. Keep `width_us` comfortably under this value.

**Wire-format limit: a uint16 field, 0–65535 ms** (~65.5 s). A value
outside that range is rejected client-side immediately, with a clear
`{"ok": False, "error": "max_on_ms=<value> out of range (0-65535)"}` —
before it would otherwise reach the backend's own wire encoding, which
raises a much less readable `OverflowError` for the same case.

```python
ct.fire_single_pulse(filament=0, width_us=1000, max_on_ms=40)  # 1 ms << 40 ms, safe
```

**`total_ms`** (default `15000`) — the overall schedule timeout on the
RP2350 itself, in milliseconds. Must be long enough to cover
`num_pulses * pulse_interval_ms` plus margin, or the firmware will time out
the schedule before all pulses fire — with `trigger="sim"` a train that
cannot fit is refused before anything is sent. Wire-format field is uint32
(0–4294967295 ms).

```python
# 10 pulses at 3000 ms apart needs >= 30000 ms; give it margin
ct.fire_single_pulse(filament=0, num_pulses=10, pulse_interval_ms=3000,
                     total_ms=40000)
```

**`controller`** (default `None`) — which RP2350's **schedule engine** to
arm/trigger/poll. `None` (the default) **auto-infers it from `filament`**
via [`filament_to_board()`](api_connection.md#active-list-mapping) — you don't need to pass
this at all in the common case.

Why it's a separate parameter instead of always being implicit like
`active_one`/`idle_one`/`hv_grid_set`: those commands are single-board and
fully filament-scoped, so the backend resolves the board and routes there
for you. `fire_single_pulse` underneath calls `download()`/`shv_arm()`/
`shv_disarm()`/`shv_status()`/`shv_pulse_log()`/`simulate_sync()` — commands
to a **whole controller's schedule engine** (which can hold entries for
many filaments at once), not to one board. For this single-filament
wrapper, "which engine to arm" is almost always just "whichever controller
owns this filament", so that's the default — but you can still override it
explicitly if you need to (e.g. deliberately targeting a different chained
controller).

**Passing the wrong explicit controller is a real footgun**: `download()`
always reaches every connected controller (harmless), but arming the WRONG
one means the controller that actually owns the board never gets
triggered — the pulse silently never fires, with no direct error pointing
at the mismatch (you'd just see `shv_status` never leave `armed`, or a
timeout). Let auto-inference handle it unless you have a specific reason
not to.

```python
ct.fire_single_pulse(filament=50)              # controller inferred automatically
ct.fire_single_pulse(filament=50, controller=2) # explicit override
```

**`trigger`** (default `"sim"`) — `"sim"` or `"ext"`; see the dedicated
section right below for the full explanation and examples of each.

**`shot_wait_timeout_s`** (default `15.0`; old name `timeout_s`, still
accepted) — `shot_wait`'s timeout: how long, in seconds, the Python call
waits from READY (armed) for the trigger AND the run to finish, before giving
up, disarming and returning `{"ok": False, "timeout": True, ...}` (it does
**not** raise — see the exceptions table). With an external trigger it
includes the wait for the edge. This is a **client-side** limit, separate
from `total_ms` (the firmware's own limit, counted from arm). Set it
comfortably above `total_ms / 1000` so the firmware gets to report
COMPLETE/FAULT before Python gives up waiting.

```python
# total_ms=40000 (40 s) -> give the client poll a bit more headroom
ct.fire_single_pulse(filament=0, num_pulses=10, pulse_interval_ms=3000,
                     total_ms=40000, shot_wait_timeout_s=45.0)
```

**`verify`** (default `True`) — after `download()`, call `verify_schedule()`
and return `{"ok": False, "error": ...}` (without arming) if the table
didn't land correctly — never raises. Costs one extra round-trip; set
`False` only if you're firing rapidly and have already confirmed the link
is reliable.

```python
ct.fire_single_pulse(filament=0, verify=False)   # skip the post-download check
```

**`reuse`** (default `False`) — skip the (expensive, ~6-frame) `download()`
round-trip entirely and go straight to a cheap `verify_schedule()` check
(~2 frames, no data transfer) when **both** of these hold:

1. This exact plan (filament, `num_pulses`, `width_us`, timing config) is
   the last one **this client instance** successfully downloaded to this
   controller — a cheap, local, no-network pre-filter.
2. A **fresh table CRC** (the firmware-computed checksum from
   `ShvGetTableInfo`, read via `verify_schedule()`) still matches the CRC
   this client recorded right after its own last successful write.

That second check is real content verification, not just an entry-count
check — `verify_schedule()`'s own `"match"` field only compares counts (no
CRC in that logic), which would miss a *different* client overwriting the
table with a same-sized-but-different schedule. Comparing the CRC directly
closes that gap, without needing to know the RP2350's CRC algorithm — we
just remember what CRC *our own* write produced and check it's still there.

If either check fails, `reuse` falls back to a full `download()` +
`verify()` automatically and self-heals for next time — it never trades
correctness for speed, only skips work when it's confident. Measured
speedup on a repeat call with an unchanged plan: **~65× faster**
(download-bound calls took ~2–5 s in testing; a reused call took ~0.05 s).

```python
with ct.lease(ttl=60, note="repeated fire"):
    for i in range(20):
        r = ct.fire_single_pulse(filament=5, width_us=1000, reuse=True)
        print(i, r["ok"])
        # first call: full download (captures a CRC baseline). Every call
        # after: skips straight to a CRC check + arm, since the content on
        # the RP2350 is confirmed unchanged from what we last wrote.
```

**Still hold the lease anyway.** The CRC check protects you even without
one — it was specifically verified against another client downloading a
*different* same-entry-count schedule mid-sequence, and it correctly
detected the change and fell back to a full re-download. But the lease is
still the better first line of defense: it blocks other clients' writes
outright at the backend level, rather than relying on catching the change
after the fact. Use both.

**`active_ma`** / **`idle_ma`** / **`heat_timeout_s`** (defaults `None` /
`None` / `5.0`) — heat the filament for this shot only. The filament must be
at IDLE; every setup step (detector arm, download, verify, arm) runs at IDLE,
ACTIVE `active_ma` is raised after the arm and must ARRIVE within
`heat_timeout_s` (not arrived = not fired, `ok=False`), then `on_armed` is
called and the trigger follows, and the filament drops back to `idle_ma` the
moment the run is over. As a backstop the ACTIVE is timed in the backend, so a
script that dies mid-shot still returns to `idle_ma`. `result["heating"]` is the
arrival check.

**`active_mv`** (default `None`) — the same, but the heat-up is **VOLTAGE
mode** at `active_mv` mV of LOAD voltage instead of ACTIVE at a current.
The wait is the firmware's arrival (+-150 mV, at most `heat_timeout_s`)
plus `settle_ms` (below). `scan_view`'s `settle_ms` has the same name but a
different rule: it counts from the FIRST arrival and ignores wobble ("HOT");
here every exit from the band restarts the clock. Both are drawn in the API
reference (`fire_single_pulse`, `scan_view`).

> **Heating is entirely host software — in both modes.** The schedule this
> downloads holds ONE emission entry (`heating: []`); the RP2350's own heating
> table (pre-heat by trigger count) is not used, and it refuses VOLTAGE entries
> anyway. The ACTIVE / VOLTAGE command, the wait for arrival and the drop back
> to `idle_ma` are sent by this client (through the backend, which times them);
> the firmware's loops REGULATE them (current loop / voltage loop) and report
> arrival; the schedule fires (PIO pulse, 165 read-backs, envelope) and writes
> the pulse record with the heating reading nearest the trigger.

**`sim_delay_ms`**, **`voltage_settle_s`** — **deleted** (2026-10-28;
passing one is a `TypeError`). Both were host-side sleeps: `sim_delay_ms`
between arrival and the simulated trigger, `voltage_settle_s` a fixed 2 s
after the VOLTAGE command (ignored since 2026-10-23). `settle_ms` below does
the wait in the RP2350, for every trigger source.

**`settle_ms`** (default `None`, with `active_ma` or `active_mv`, 0..60000) —
how long the heating must **stay** arrived before `on_armed` is called and the
trigger goes out, **timed by the RP2350** (`CH_ARRIVAL_SETTLE` 0x83, fw
`903cd23`+): an ACTIVE or VOLTAGE board reports arrival `"settling"` until it
has held the current (CC converged) or the voltage (±150 mV) for `settle_ms`
without a break, then `"settled"`; dropping out restarts the clock. IDLE is not
affected. Written to every connected controller for the shot and set back to 0
afterwards (an RP2350 reset also clears it). `heat_timeout_s` is the wait for
arrival; `settle_ms` is added on top. So an external trigger source can fire
the moment `on_armed` says so. Older firmware: error, not fired. The GUI shot
panel's "settle ms".
`ct.get_arrival_settle()` / `ct.set_arrival_settle(ms)` read/write it directly.
