# API reference — trigger timing, pulse-time heating current, SyncIn simulate

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

#### Controlling exactly *when* the simulated trigger fires

`fire_single_pulse(trigger="sim")` triggers immediately, right after
arming — you don't get to choose the moment. If you need to decide *when*
the pulse fires (a fixed delay, a sensor check, a keypress, coordination
with something else), split arming from triggering yourself: arm, do
whatever you need in between, then call
[`simulate_sync()`](#syncin-simulate-standalone) at the exact moment you
choose.

**What `simulate_sync()` actually does:** it tells the ESP32 firmware to
toggle its SyncIn output pin — an electrical edge wired directly into the
RP2350. If the RP2350 is armed, it's sitting in an interrupt handler
waiting for exactly that edge; the instant it sees it, the pulse fires.
It's a "generate one trigger edge right now" call, nothing more.

```python
import time
from ct_simple_control import CTClient

ct = CTClient()

# 1. Build the plan, then download + verify it (once)
plan = {
    "config": {"interPulseMs": 3000, "maxOnMs": 40, "totalMs": 60000,
               "triggerEdge": 0},   # 0=rising — see download() above
    "emission": [{"filament": 5, "numPulses": 1, "widthUs": 1000}],
    "heating": [],
}
ct.shv_disarm(1)
ct.download(plan)
ct.verify_schedule(plan)

# 2. Arm — RP2350 now WAITS for a SyncIn edge. Nothing fires yet.
ct.shv_arm(1, repeats=1)
print("armed — waiting. Nothing fires until we call simulate_sync().")

# 3. YOUR code decides when — a fixed delay here, but this could be a
#    sensor reading, a keypress, a condition check, anything:
time.sleep(2)
print("2 seconds elapsed — triggering now")

# 4. Trigger — THIS call is the exact moment the pulse fires
ct.simulate_sync(count=1)

# 5. Poll for the result
deadline = time.monotonic() + 10
while time.monotonic() < deadline:
    st = ct.shv_status(1)
    if st.get("state") in (3, 4):   # 3=complete, 4=fault ({} on a failed read)
        print("done:", st)
        break
    time.sleep(0.05)

ct.stop_all()
```

**Low-level SHV ops** — raw single-command building blocks. **Prefer
[`download()`](api_hv_enable_and_schedule.md#schedule-download) for loading an actual schedule** — these
bypass its retry logic and CRC verification, so hand-calling them on a
slow or lossy link is easy to get subtly wrong (a dropped frame here fails
silently). They're mainly useful for tweaking one thing (e.g. just the
timing config) without a full re-download, or for inspecting/clearing state:

**`shv_clear(controller=1)`** — Clear the schedule table on the RP2350.

```python
ct.shv_clear(controller=1)
```

**`shv_push_active_list(controller=1)`** — Push the power-slot → filament
mapping so the RP2350 knows which physical board each schedule entry
refers to.

```python
ct.shv_push_active_list(controller=1)
```

**`shv_set_entry(controller, filament, num_pulses=1, width_us=1000)`** —
Write ONE schedule entry directly (no retry, no CRC check). For anything
beyond a single quick tweak, use `download()` with a full `plan["emission"]`
list instead.

```python
ct.shv_set_entry(1, filament=5, num_pulses=1, width_us=1000)
```

**`shv_set_config(controller, max_on_ms=40, total_ms=30000, trigger_edge=0, trigger_timeout_ms=3000)`**
— Update just the timing config without touching the emission/heat tables.
All four are enforced by the RP2350 itself, independent of this Python
process:

- **`trigger_timeout_ms`** (old name `inter_pulse_ms`, still accepted —
  here both mean the same thing; 1 – 4294967295 ms, default 3000) — the
  LONGEST wait between triggers, not a spacing: a **runtime watchdog** while Armed/Running: if no
  new SyncIn trigger arrives within this many ms of the last one, the
  RP2350 faults the **whole schedule** (`shv_status()["stopReason"]` comes
  back `"inter-pulse timeout"`) — a late trigger isn't skipped or ignored,
  the run just stops. The 3000 ms default here is workable for a real
  trigger source; the 30000 ms (30 s) default of `shv_set_config`'s **`total_ms`** is sized
  instead for slow *manual* bench triggers.
- **`max_on_ms`** — checked **once, at `shv_arm()` time**, against every
  entry already in the table: if *any* entry's `width_us` exceeds it,
  `arm()` itself is **rejected** (`reject` code `WidthTooLarge`, `2`) and
  **nothing fires at all** — it is not a runtime cutoff that would
  truncate a pulse already in flight. If arm keeps getting rejected,
  either shrink the offending entry's width or raise this.
- **`total_ms`** — the RP2350's own deadline for the whole armed
  schedule, arm to last pulse; exceeding it faults the run
  (`stopReason` `"total timeout"`) **independent of whether any Python
  process is even watching**. This is a completely separate clock from
  `fire_single_pulse`'s `shot_wait_timeout_s` (old name `timeout_s`),
  which lives in *this* process and only bounds how long *it* waits — see
  `fire_single_pulse`'s docstring ("total_ms vs shot_wait_timeout_s") for
  the full two-clocks explanation and why it should be set a bit larger
  than `total_ms / 1000`.
- **`trigger_edge`** — `0` = rising, `1` = falling: which SyncIn edge
  fires the schedule. Match this to whatever actually drives SyncIn (the
  ESP32 bridge's own Sync I/O "ext edge" setting, or an external pulse
  source) — get this wrong and every real trigger is invisible to the
  engine, so you'll just sit Armed until `trigger_timeout_ms` above faults the
  run with nothing having fired. `fire_single_pulse` hardcodes this to `0`
  (rising) and doesn't expose it — use `shv_set_config` directly if you
  need falling-edge.

```python
ct.shv_set_config(1, trigger_timeout_ms=3000, max_on_ms=40, total_ms=15000, trigger_edge=0)
```

**`shv_arm(controller=1, repeats=1)`** — Arm the schedule. Returns
immediately; the RP2350 then waits for a SyncIn edge before actually
firing. Never raises: check `result["ok"]`; a rejection (e.g. a targeted
filament's ISO switch isn't enabled — idle/active it first) comes back as
`{"ok": False, "reject": <code>}`.

`repeats` is how many times the RP2350 **auto-loops the whole downloaded
table** before completing — seamlessly, on the firmware side: it does
**not** wait for a fresh external "start the next repeat" signal, SyncIn
triggers just keep driving individual pulses as usual and the engine
re-stages entry 0 once the table's last entry finishes. `repeats=0` fires
the table exactly once (same as `1`). `shv_status()["totalPulsesDone"]`
counts across **all** repeats, not per-loop — divide by the table's
per-loop pulse count if you need to know which repeat is currently running.

```python
r = ct.shv_arm(1, repeats=1)
if not r["ok"]:
    print(f"arm rejected, code {r.get('reject')}")
```

**`shv_disarm(controller=1)`** — Cancel an armed or running schedule.
Safe to call at any time, including when already idle.

**`arm_all(repeats=1)`** — Arm EVERY connected controller: the call for a
two-controller run. Other boards first, the master last — the master forwards
the trigger only while it is armed itself, so a trigger arriving mid-arm is
dropped by both boards instead of counted by one (which would leave them an
entry apart for the whole run). All-or-nothing: on a failure the master is not
armed and every board that did arm is disarmed. Returns `{"ok", "order",
"results": {controller: {"ok", "reject", ...}}}`.

<a id="scan-report"></a>**`scan_report(controller=None, since=None, plan=None)`** — After a run:
reads the status and pulse log of every connected controller (or one, with
`controller=N`), merges the logs (each record tagged `controller`, sorted by
`tOnUs`) and lists `problems`, per board (`controller N: ...`). With two boards
it also compares their trigger-edge counts: a difference means they are out of
step, and the master framed the other board's pulses with the wrong entries.

```python
ct.shv_disarm(1)
```

**`shv_status(controller=1)`** — Read the current schedule state.

```python
st = ct.shv_status(1)
print(st)
# {"state": 2, "filamentIndex": 5, "totalPulsesDone": 1,
#  "totalPulsesTarget": 1, "elapsedMs": 42, ...}
# state: 0=idle 1=armed 2=running 3=complete 4=fault
```

Diagnostics worth reading after a run. All are **per run** — `arm` zeroes them,
so two identical runs both reporting 1 is not accumulation:

| field | meaning |
|---|---|
| `triggerEdges` | trigger edges the firmware counted |
| `uncounted` | pulses the PIO fired but the edge-count ISR missed. **Exact only when `rbSaturated == 0`**, otherwise a lower bound |
| `underfed` | triggers that arrived with nothing staged |
| `mismatches` | pulses whose 165 read-back disagreed with the commanded byte — **see the warning below** |
| `rbSaturated` | times the 165 read-back FIFO was full when a pulse was accounted |
| `off_mismatches` | pulses whose OFF read-back was non-zero — **MOSFET read-back mismatch (OFF): the grid MOSFET may still be closed**. The per-run count of the pulse log's `hv_stuck_on` |
| `unsafeSlots` | bitmap of power slots `arm` SKIPPED as unsafe. **Non-zero means those filaments did not fire even though the run looks normal** |

Two more, and they are **cumulative** rather than per-run — see the warning below:

| field | meaning |
|---|---|
| `rbDropped` | the read-back ring OVERRAN. Real data loss, the CPU fell behind |
| `rbStale` | samples discarded because their pulse was already reported unverified — the pairing **recovering as designed**, about two per unverified pulse |

`rbIrqs` (per-run, like the first group) counts the pulses the **hardware**
actually fired:

> ✅ **The invariant worth asserting after a run is `totalPulsesDone == rbIrqs`**
> — the host's bookkeeping agreeing with what the hardware did.
>
> It is **not** `done == triggerEdges == rbIrqs`. `triggerEdges` counts edges the
> ISR *saw*, and on the real pin-trigger path an edge arriving mid-pulse is
> counted and fires nothing. So **`triggerEdges >= done` is normal** and means
> the trigger source is running faster than width + recovery — not that pulses
> were lost.
>
> ⚠️ **And that excess cannot be seen from here.** `simulate_sync()` uses the
> simulated-trigger path, which discards an edge arriving mid-pulse *before*
> counting it. Equal `done`/`triggerEdges` out of a simulated run is therefore
> not evidence that a real pin-triggered run would be equal too — the same
> over-triggering reports differently depending on which trigger path fired it.

> ⚠️ **`rbStale > 0` with `rbDropped == 0` is a HEALTHY run**, not a fault. It is
> the recovery mechanism working: a late pulse costs one `unverified` pulse and
> the stale samples behind it are thrown away instead of being handed to the
> next pulse. Only `rbDropped` is data loss.

> ⚠️ **Not every counter resets on `arm`.** `triggerEdges` / `uncounted` /
> `underfed` / `mismatches` / `off_mismatches` are **per-run** — `arm` zeroes
> them. `rbStale`, `rbDropped` and `faultedFilaments` are **cumulative** and
> survive it. Take a reading before and after and use the delta: dividing a
> cumulative `rbStale` by one run's `unverified` count produces a ratio that
> grows every run and looks exactly like a defect (measured 4.7–6.7 that way,
> versus the ~2.0 the deltas actually give).

> ⚠️ **A non-zero `mismatches` is a real verify failure** — a pulse whose 165
> read-back did not match the byte that was commanded. There is exactly ONE
> read-back per pulse (post-ON, mid-pulse), so there is no second read to fall
> back on.
>
> It briefly meant something else: for one firmware revision a cross-channel
> schedule reported one mismatch per channel boundary, because the channel
> select moved before the read-back had been taken. That is fixed at the source,
> and a cross-channel table now reads 0 (measured: 0 / 3 / 15 crossings, all 0).
> If you ever see `mismatches` tracking the number of channel boundaries again,
> that is the regression — not a property of crossing channels.

**`shv_pulse_log(controller=1, start=0)`** — Fetch fired-pulse records
after a run, to confirm what actually happened on the hardware.

```python
log = ct.shv_pulse_log(1)
for rec in log:
    print(rec)
# {"filament": 5, "seq": 0, "tOnUs": ..., "durationUs": 998, "flags": 0,
#  "read165": 32, "on_mismatch": False, "hv_stuck_on": False, "unverified": False}
```

`flags` is a bitfield, decoded into the three booleans above. They are not
equally serious:

| bit | field | meaning |
|---|---|---|
| `0x01` | **`on_mismatch`** | **MOSFET read-back mismatch (ON): the read-back did not equal the commanded byte — the MOSFET did not close, or the read-back is wrong** |
| `0x02` | **`hv_stuck_on`** | **the OFF read-back was non-zero — MOSFET read-back mismatch (OFF), the grid MOSFET may still be closed** |
| `0x04` | `unverified` | a read-back was unavailable: the pulse fired, the firmware has no evidence either way |

> ⚠️ **`hv_stuck_on` is the most dangerous of the three.** A non-zero OFF read-back means the grid switch
> may still be closed with HV on the filament after the pulse, so
> `fire_single_pulse` fails on it and names the filament. It was invisible
> before: `flags` was a raw byte nobody decoded, so this could occur and be
> reported as a fully successful shot.

> ⚠️ **`on_mismatch` fails the shot too** — reported as "MOSFET read-back
> mismatch (ON)" with the commanded and read-back bytes. It is about the grid
> MOSFET, not the emission/focus rails. Two causes look the same in the flag: the
> MOSFET did not close (filament 50, 2026-09-23: read 0x00, ≈0 mA), or the
> read-back is wrong while the MOSFET did close (P1, 2026-10-07: the NEIGHBOURING
> bit read back, 0x02 for 0x01). With `measure=True` the measured current
> decides: the error ends with "current FLOWED ... the READ-BACK is wrong" or
> "no current flowed ... the MOSFET did NOT close", and `mosfet_conducted` is
> True / False. The measured events are kept on a failed shot — print them.
> Without a measurement, the trigger was still counted and the envelope still
> opened, so fired=1 looks like a normal shot of a pulse that may never have
> reached the filament. `fire_single_pulse` returns `ok: False` with
> `on_mismatch: [filament, ...]`, and `mosfet_test` reports such a filament as
> `inconclusive` rather than `dead`: the MOSFET was never put across the rail,
> so ≈0 mA says nothing about it. (Filament 50, 2026-09-23: read165=0, ≈0 mA,
> previously reported `ok: True`.)

`unverified` does **not** clear `ok` — the pulse fired, and the firmware's own
mismatch counter deliberately skips it. It is reported separately so you can
tell "verified good" from "no evidence", which `ok` alone cannot express.

`read165` is the 165 read-back (expected value: `1 << position` for that
filament). It is `None`, not a number, when the read-back was unavailable — the
firmware writes a `0xEE` sentinel there and its bits mean nothing.

#### The heating current at the moment each pulse fired

Every pulse record carries `heat_meas_mA` (what the filament was actually
drawing) and `heat_target_mA` (what it had been commanded to hold) — and, from
RP2350 fw 530b925 (20-byte record), the voltage:

| field | what |
|---|---|
| `heat_bus_mV` | the **measured** load voltage (INA219 bus) |
| `heat_cmd_mV` | the TPS output setpoint being **commanded** at that instant (exact, no age) |
| `heat_meas_dt_ms` | WHEN `heat_meas_mA` was read: ms relative to the pulse's trigger, `-` before / `+` after (24-byte record, feat/pulse-instant-heat) |
| `heat_bus_dt_ms` | the same for `heat_bus_mV` |
| `trigger_time_approx` | the trigger's time stamp was lost; the dt are against the firmware's accounting time instead |
| `heat_from_cache` | `True`: the reading is NOT from the pulse watch but the CC-loop / guardian cache (the dt says how old), or there was none. `None` on firmware before the 24-byte record |

A pulse fires in hardware; nothing reads I2C at that instant. The firmware takes
the reading **nearest the trigger**:

- **24-byte firmware (pulse watch):** while a schedule is armed or running, the
  board firing now / next is read every 5 ms (current and voltage from one
  INA219 read), at the lowest priority on its channel — only when the CC loop
  and the voltage ramp have nothing due, and it feeds nothing back into control.
  The record takes the sample nearest the trigger, so `heat_meas_dt_ms` is
  typically within ±5 ms, and current and voltage come from the same read (same
  dt): they can be divided into a resistance. The INA219 value describes the
  ~1 ms before its read (one 12-bit conversion of shunt + bus).
- **Without a watch sample, or older firmware:** the cached value — the CC loop's
  last reading (every 20 ms while ramping, every 500 ms on a converged ACTIVE
  port), or in VOLTAGE / STANDBY the guardian's (~2 s). On 20-byte firmware a
  VOLTAGE-mode record has no measured voltage (`heat_bus_mV` `stale`) — the
  guardian read it but did not keep it; fixed with the 24-byte firmware.

They are in the printed pulse table (`heat mV` / `cmd mV` columns when the
firmware records voltage, `read at ms` when it records the time), in
`scan_report()`'s `heating_at_pulse` (`bus_mV`, `cmd_mV`), and per shot / per
point in emission ramps and calibrations (`heat_bus_mV`, `heat_cmd_mV`).

This is what makes an emission reading interpretable. A shot on a filament that
had not reached current is not comparable with one on a hot filament, and
without this you cannot tell them apart — the run reports 16/16 fired either
way.

> **The host cannot supply this, which is why the firmware does.** A filament's
> ACTIVE window is a few triggers wide and one host poll round is ~250 ms, so
> host sampling cannot be aligned to pulses — and sampling hard enough to try
> perturbs the ramp being measured (measured: a live-INA poll stretches
> IDLE→ACTIVE by 20%). The firmware never touches I2C on the firing path: it
> picks from the pulse-watch samples or the cache.

Both fields are `None` when there is no reading, with a `*_unavailable` reason
rather than a number — `0` is a legal current and must never stand for unknown:

| reason | meaning |
|---|---|
| `no_answer` | the board did not answer / is not present |
| `no_live_sample` | never measured, or the sample was older than the firmware's 6 s freshness limit |
| `not_current_mode` | `heat_target_mA` only — the board is not current-regulated, so there is no setpoint |
| `stale` | `heat_bus_mV` only — the last measured voltage is older than the firmware's 10 s limit |
| `output_off` | `heat_bus_mV` / `heat_cmd_mV` — the output was off (STOP / SLEEP); never reported as 0 V |
| `firmware_no_voltage` | `heat_bus_mV` / `heat_cmd_mV` — older firmware (16-byte record) does not record voltage |
| `firmware_no_timing` | `heat_dt_unavailable` — firmware before the 24-byte record does not date the reading; `heat_*_dt_ms` are `None` |

> ⚠️ **A small number is not a sentinel.** `1 mA` against a `1500 mA` target is a
> *real* reading from a powered board whose filament is open — it is exactly the
> "fired before it was hot" case this field exists to surface, and
> `scan_report()` flags it as `fired_cold`. On a bench of empty slots every row
> looks like this, which is correct.

> ⚠️ **The pulse log PAGES, and the page size is not fixed.** It shrank from 32
> records to 14 when the record grew from 12 to 16 bytes (and to 11 at 20 bytes), because a page has to
> fit the link's ~242 deliverable bytes — and an oversized frame is dropped
> *silently*, so a reader that assumed the old size would have seen a run stop
> reporting past ~19 pulses, i.e. exactly on the long runs. `shv_pulse_log()`
> loops on what each page actually returned; do not assume a size if you read
> the endpoint directly.

> **A healthy run has all three false on every pulse.** Two firmware defects on
> this path were fixed after being found here, and the shape of each is worth
> keeping as a regression signature:
>
> - **`on_mismatch` cascading to the end of a table** was an unframed read-back
>   FIFO whose consumer popped two entries per pulse and outran the producer.
>   One pulse reported `unverified`, consumed nothing, and every pulse after it
>   read the *previous* pulse's bit — permanently, because nothing re-anchored
>   the pairing. If this shape ever returns, the framing is broken.
> - **Scattered `unverified`** was the CPU's pulse accounting running on the
>   trigger clock while the read-backs do not exist until one pulse WIDTH later.
>   Fixed by accounting a pulse only once its samples exist.
>
> Throughout both, the pulses themselves were always correct — durations,
> envelope measurements, `done` and `uncounted` were unaffected. Only the
> verification was lost, which is exactly why decoding these flags matters: a
> run that looks perfect by every other measure can have no verification behind
> it.

Full manual sequence, equivalent to what `fire_single_pulse` does
internally (using [`download()`](api_hv_enable_and_schedule.md#schedule-download) — the real transfer
path — not the raw `shv_set_entry`/`shv_set_config` calls above):

```python
ct.shv_disarm(1)
plan = {
    "config": {"interPulseMs": 3000, "maxOnMs": 40, "totalMs": 15000,
               "triggerEdge": 0},   # 0=rising — see download() above
    "emission": [{"filament": 0, "numPulses": 1, "widthUs": 1000}],
    "heating": [],
}
ct.download(plan)
ct.verify_schedule(plan)
ct.shv_arm(1, repeats=1)
ct.simulate_sync(count=1)   # ESP32 generates the SyncIn edge
status = ct.shv_status(1)
log    = ct.shv_pulse_log(1)
ct.shv_disarm(1)
```

### SyncIn simulate (standalone)

`fire_single_pulse(trigger="sim")` uses this internally for a single burst —
these are the same three calls exposed directly, for when you want to start,
monitor, or stop a simulated SyncIn train independently of the high-level
wrapper (e.g. driving a longer sequence, or generating edges for a custom
`download()`-based sequence like the one just above).

**`simulate_sync(count=1, interval_ms=None, duration_s=None, controller=None, expect=None, active_ma=2900)`**
— Tell the ESP32 to generate `count` SyncIn pulses. Fires from the head of the
chain — the **current master** when `controller` is left unset — and the
master forwards the edge to the second power unit (only while the master is
armed). Leave it unset: a hard-coded controller number stops being the master
the moment the master moves, and a trigger fired at the non-master never
reaches the master, so no envelope frames the pulse.

- Pass **either** `interval_ms` (fixed gap between pulses) **or**
  `duration_s` (spread `count` pulses evenly across that many seconds) —
  not both. Omit both and pulses fire back-to-back with no delay.
- `expect` (optional list of filament indices) and `active_ma` seed the
  run-report's expected-filament tracking, same as a real scan — leave them
  out for ad-hoc single-pulse testing.
- Never raises: if a simulation is already running, returns
  `{"ok": False, "error": "..."}` — call `simulate_sync_stop()` first.

```python
ct.simulate_sync(count=1)                       # one pulse, no delay
ct.simulate_sync(count=5, interval_ms=200)       # 5 pulses, 200 ms apart
ct.simulate_sync(count=10, duration_s=3.0)       # 10 pulses spread over 3 s
```

**`simulate_sync_stop()`** — Stop an in-progress simulated train early.
Safe to call even when nothing is running.

```python
ct.simulate_sync_stop()
```

**`simulate_sync_status()`** — Poll progress while a simulated train runs.

```python
import time
ct.simulate_sync(count=20, interval_ms=500)
while True:
    st = ct.simulate_sync_status()
    print(f"{st['fired']}/{st['count']} fired")
    if not st["running"]:
        break
    time.sleep(0.5)
```
