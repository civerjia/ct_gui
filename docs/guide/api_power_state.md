# API reference — power state

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Power state

Every filament sits in one of five states: STOP → SLEEP → STANDBY → IDLE →
ACTIVE, in increasing order of readiness (ACTIVE is the only state that
actually heats to firing current). There is also a sixth, out-of-ladder
state, **VOLTAGE** — a fixed-voltage hold for bench/calibration use, see
`voltage_one`/`voltage_all` below.

**There are two distinct APIs, and they are NOT interchangeable:**

| | Batch (`*_all`) | Single (`*_one`) |
|---|---|---|
| Targets | every populated board, or a list | exactly one filament |
| Wire format | RP2350's masked multi-board frame (one frame per channel group) | RP2350's dedicated single-board frame |
| Endpoint | `/api/filament-prep` | `/api/filament-state` |
| Soft per-board failure | returned in `"failed": [...]`, **and the batch `"ok"` goes `False`** | returned as `{"ok": False, ...}`, no exception |
| Dead filament in the target set | skipped, and listed in `"dead_skipped": [...]` | `stop_one`/etc. return `{"ok": False, "dead": True, ...}` immediately, no exception |

Passing `filaments=[5]` to a `*_all` method technically works (it's a
1-element batch), but it still goes through the masked multi-board wire
format meant for groups — **use the dedicated `*_one` method whenever
you're targeting exactly one filament.** It's a different, simpler frame
on the wire, and its response shape is honest about targeting one board
instead of reusing the batch response shape for a batch of one.

#### Single filament — `*_one`

**Setting a state only confirms the RP2350 accepted the command — it says
nothing about whether the filament actually got there.** A board can be
absent, faulted, or thermally slow, and the command would still return
`ok: True`. Every `*_one` method below takes an optional `verify=True` to
get REAL feedback, merged under `result["heating"]`.

#### What `verify=True` actually checks

`verify` used to compare host-polled current against the target. That was the
wrong place for the judgement and produced false successes: commanding
`idle_one(f, 1500)` on a cold filament, the inrush passes **down** through
1569 mA within 0.4 s, so the comparison declared arrival while the loop was
still ramping. The CC loop sees every sample; this host sees one every
50-100 ms across a shared link.

The firmware now reports its own verdict, and `verify` uses that. Four outcomes,
each meaning something different:

| `result["heating"]` | meaning | what to do |
|---|---|---|
| `ok: True`, `arrival: "settled"` | the loop reports it arrived and is stable | proceed |
| `cannot_start: True` | the firmware cannot bring the output up at all | **check the load — a SHORT looks exactly like this** |
| `capped: True`, `arrival: "capped"` | pinned at the voltage cap with the target unreached | raise the cap or change the load; waiting cannot help |
| `faulted: True` | open filament, or a real OCP, confirmed over consecutive reads | investigate the board |
| `ok: False` with none of the above | still ramping when the timeout expired | give it longer — see the timings below |

Three of those could not be told apart before: everything that was not success
came back as a generic "did not reach target" after burning the full timeout.

> ⚠️ **`cannot_start` is the only signal that catches a short.** A shorted board
> never sets the fault bits — those need `feedbackMv >= 2000` and a short cannot
> reach 2 V — and its arrival bits read `"ramping"` indefinitely. Measured on a
> deliberately shorted board: mode 1, arrival `"ramping"`, 1 mA, for minutes.
> It comes from the firmware's `struggling` flag (3 consecutive failed revives
> of a collapsed output), which is checked from 2 s into the wait — the flag
> latches while the output stays down, so checking at t=0 would refuse a
> repaired load forever.

> ⚠️ **A startup OCP that recovers is NORMAL and is not reported as a fault.**
> A board can trip on the inrush and come up on the next revive; the fault bits
> can flash while that happens. `faulted` requires three consecutive reads, so a
> transient does not end the wait.

#### Timings, and one trap that will cost you 20%

Measured on a simulated filament load, so treat them as shape rather than spec:

| | time |
|---|---|
| cold → IDLE 1500 mA settled | ~14 s |
| settled IDLE → ACTIVE 2950 mA | ~3.0 s |
| cold → ACTIVE directly | **refused — see below** |

`idle_one`'s default `timeout_s=5.0` is **not enough for a cold start**. Pass
`timeout_s=30`.

> ⚠️ **Do not watch a ramp with live V/I reads.** `read_filament_vi_live` is a
> live INA219 read over the same I2C the CC loop uses to rewrite its setpoint,
> so polling it *slows the ramp you are measuring*. Measured on the same ramp:
> 3.61 s while polling live at 4 Hz, 3.28 s polling the zero-I2C cache, **3.0 s
> not polling at all** — a 20% observer effect. Use
> `read_filament_current_cached`, or command, sleep, and read once.

#### ACTIVE may only be entered from IDLE

`active_one` is refused unless the filament is **already settled at IDLE**.
Going straight to firing current damages the filament, and a filament that fails
inside the vacuum cannot be repaired. Measured on a simulated load, ACTIVE from
cold produced 2067 mA of inrush and then collapsed the output to 0 V for ~10 s
before the firmware revived it.

Refused with `{"ok": False, "ladder_blocked": True, "error": ...}` when the
filament is not at IDLE, when it was *commanded* to IDLE but the loop reports it
never got there, or when this backend does not KNOW its state (after a
reconnect — unknown refuses rather than allows). The RP2350 firmware refuses the
transition too, so this is a second line rather than the only one.

ACTIVE below **1500 mA** (the idle operating current) is also refused, on the
live paths and inside a downloaded schedule's heating deltas alike — promoting
to ACTIVE must not lower the current. IDLE is separately clamped to 2 A by the
firmware, and schedules may not use VOLTAGE mode at all.

    ct.sleep_one(f); ct.standby_one(f)
    ct.idle_one(f, 1500, verify=True, timeout_s=30)
    ct.active_one(f, 2950, verify=True)

Wrap anything that heats in `ct.energised()` so a crash cannot leave it on:

```python
with ct.energised(7):
    ct.idle_one(7, 1500, verify=True, timeout_s=30)
    ct.active_one(7, 2950, verify=True)
    ...                      # an exception here still STOPs filament 7
```

It covers a normal return, an exception, and Ctrl-C. It does **not** cover the
process being killed outright — nothing does yet.

**`stop_one(filament, verify=False, timeout_s=5.0)`** /
**`sleep_one(filament, verify=False, timeout_s=5.0)`** /
**`standby_one(filament, verify=False, timeout_s=5.0)`**
— Set one filament to STOP / SLEEP / STANDBY. Never raises: returns
`{"ok": False, "dead": True, ...}` if the filament is dead, or
`{"ok": False, "error": ...}` if it has no board mapping or the board
simply didn't ACK (e.g. temporarily unseated) — always check `"ok"`.
For `stop_one`/`sleep_one`, `verify=True` polls until the measured current
drops to ~0 mA (confirms it actually stopped heating).

`standby_one(verify=True)` is different: STANDBY has **no current target** — it
holds the firmware's 0.8 V floor and draws whatever the filament's resistance
allows (measured: 2.1 A of inrush decaying to ~885 mA by ~5 s at 0.78 V). So it
confirms the board actually reports STANDBY and reports the current as an
observation, not a pass/fail, under `result["standby"]`. Wait ~5 s before
calling a STANDBY current abnormal.

```python
ct.stop_one(5)
ct.sleep_one(5)
ct.standby_one(5)

# With real feedback:
r = ct.stop_one(5, verify=True)
print(r["heating"])   # {"ok": True, "measured_ma": 0.0, "elapsed_s": 0.2, ...}
```

**`idle_one(filament, current_ma, verify=False, tolerance_ma=150.0, timeout_s=5.0)`**
— Idle exactly one filament at `current_ma` mA (warm pool, ready to promote
to ACTIVE quickly).

> ⚠️ **IDLE has a 2000 mA ceiling, and it is not enforced the way the ACTIVE
> floor is.** The two bounds live in different places and used to behave
> differently:
>
> | bound | value | defined in | over/under |
> |---|---|---|---|
> | ACTIVE floor | 1500 mA | `backend.py` `ACTIVE_FLOOR_MA` | **refused**, with the reason |
> | IDLE ceiling | 2000 mA | RP2350 `kIdleMaxMilliamps` | **silently clamped** by the firmware |
>
> A silent clamp means `idle_one(f, 2500)` returned `ok`, ran at 2000 mA, and
> left `verify=True` waiting for a current that was never going to arrive —
> with nothing at any layer saying it had been clamped. The ceiling is now
> mirrored host-side (`_IDLE_CEILING_MA`, `IDLE_CEILING_MA`) and **refused**
> instead, at all three entry points: the single-filament call, the batch prep
> (per filament, so a `currents` override is checked too, not just the batch
> default), and schedule validation.
>
> The two numbers are **not** a dividing line: 1500 is also the firmware's
> `kIdleCurrentMaDefault`, so 1500–2000 mA is legal for IDLE and for ACTIVE
> both. Need more than 2000 mA? That is what ACTIVE is for.

```python
ct.idle_one(5, current_ma=1500)

# With real feedback — confirms it actually reached 1500 mA (±150 mA),
# not just that the command was accepted:
r = ct.idle_one(5, current_ma=1500, verify=True, timeout_s=5.0)
print(r["heating"])
# {"ok": True, "filament": 5, "target_ma": 1500.0, "measured_ma": 1487.0,
#  "measured_valid": True, "elapsed_s": 1.4, "present": True, "cc_mode": 1}
if not r["heating"]["ok"]:
    print(f"WARNING: filament 5 only reached {r['heating']['measured_ma']} mA "
          f"of {r['heating']['target_ma']} mA target — board absent or faulted?")
```

**`active_one(filament, current_ma, verify=False, tolerance_ma=150.0, timeout_s=5.0)`**
— Promote exactly one filament to ACTIVE at `current_ma` mA — the state
that actually fires HV-ready. Same `verify=True` feedback shape as
`idle_one`.

```python
ct.active_one(5, current_ma=2900)

r = ct.active_one(5, current_ma=2900, verify=True, timeout_s=5.0)
if not r["heating"]["ok"]:
    raise RuntimeError(f"filament 5 not at firing current: {r['heating']}")
```

**`voltage_one(filament, millivolts, verify=False, timeout_s=5.0, active_s=None, then_idle_ma=None)`** — Drive
exactly one filament to manual **VOLTAGE** mode (PowerState 6) at
`millivolts` mV — a fixed voltage hold, NOT current-regulated (unlike
`idle_one`/`active_one`'s closed CC loop). Mostly for bench/calibration use
(probing a point on the load curve) rather than normal heating control.
Firmware clamps the target to 0.8–15 V (800–15000 mV); out-of-range values
are rejected here before any frame is sent.

```python
ct.voltage_one(5, millivolts=5000)   # hold filament 5's board at 5.0 V

# verify=True has no current target to poll (unlike idle_one/active_one) —
# it instead polls until the board reports cc_mode==0 (voltage), confirming
# it actually entered voltage-regulation rather than a fault:
r = ct.voltage_one(5, millivolts=5000, verify=True, timeout_s=5.0)
print(r["heating"])
# {"ok": True, "filament": 5, "cc_mode": 0, "elapsed_s": 0.4, "present": True}
```

**Timed VOLTAGE** (`active_s`, 2026-10-14) — VOLTAGE as a stand-in for a timed
ACTIVE: heat to a known voltage with no CC loop. The backend treats it exactly
like a timed ACTIVE: only from a settled IDLE (the ladder guard), back to
`then_idle_ma` (default: the filament's last IDLE current) when `active_s` runs
out, watched by the dead-man watchdog like ACTIVE. It is refused outside
800 mV..the rig's voltage cap (11 V), because the firmware would clamp an
over-cap request silently, and it is single-filament only (`/api/filament-prep`
refuses a timed VOLTAGE). Without `active_s` it is the plain debug setting above.
`fire_single_pulse(active_mv=...)` uses it.

```python
ct.voltage_one(5, 7600, active_s=10, then_idle_ma=1200)   # 7.6 V for 10 s, then IDLE 1200 mA
```

**`wait_for_current(filament, target_ma, tolerance_ma=150.0, timeout_s=5.0, poll_interval_s=0.2)`**
— The primitive `verify=True` uses internally. Call it directly if you want
to check status separately from the command (e.g. re-check later, or check
without re-commanding anything). Never raises — always returns a dict;
check `["ok"]` yourself.

```python
status = ct.wait_for_current(5, target_ma=1500, tolerance_ma=150, timeout_s=5.0)
print(status)
# {"ok": bool, "filament": 5, "target_ma": 1500.0, "measured_ma": ...,
#  "measured_valid": bool, "elapsed_s": ..., "present": bool, "cc_mode": int}
```

`measured_valid` is `False` when the board never returned a live measurement
(the RP2350 flags its cached current as stale). `measured_ma` is then `0.0`
filler, and `ok` is forced `False` — so a stale reading can't masquerade as a
real 0 mA and make `stop_one(verify=True)` report a success it never saw.

A typical single-filament cycle with real feedback at each step — nothing
here raises, so a bad filament just gets logged and skipped instead of
killing the whole loop (wrap the whole thing in `with ct.session():` for
guaranteed teardown too — see [Session](api_lease_and_safety.md#session--guaranteed-safe-teardown)):

```python
r = ct.idle_one(5, current_ma=1500, verify=True, timeout_s=5.0)
if not r["ok"] or not r["heating"]["ok"]:
    print(f"filament 5 didn't reach idle, skipping: {r}")
else:
    r = ct.active_one(5, current_ma=2900, verify=True, timeout_s=5.0)
    if not r["ok"] or not r["heating"]["ok"]:
        print(f"filament 5 didn't reach active, skipping: {r}")
    else:
        # ... fire_single_pulse(filament=5) ...
        pass

ct.idle_one(5, current_ma=1500)   # demote back to warm pool
# ... or ...
ct.stop_one(5)                     # fully de-energize when done with it
```

#### Batch — `*_all`

All batch methods accept `filaments=None` (every populated board minus the
dead mask) or an explicit list of 0–95 filament indices — dead ones are
always silently removed.

**`stop_all(filaments=None, verify=False, timeout_s=5)`** — Fully de-energise
a batch's **heating**: TPS output off, EN pin off, isolated 12 V rail off. The
safe resting state; always call this when you're done. It does not touch the
emission/focus HV rails — those are `enable_emission(False)` /
`enable_focus(False)`, or `session()`, which does both. Dead filaments are
included: the dead mask only ever blocks energising.

```python
ct.stop_all()                    # every populated filament
ct.stop_all(filaments=[5, 6, 7]) # just these three
r = ct.stop_all(verify=True)     # ...and read back that they are off
if r.get("not_reached"):
    print("still on:", r["not_reached"], r["readback"])
```

**`sleep_all(filaments=None, verify=False, timeout_s=5)`** — One step above
STOP: isolated rail and EN pin on, **TPS output enable off** — biased, no
heating current. The state to use for a cold filament that must stay
armable (a STOPped filament's rail is off, so ShvArm skips it).

**A dead filament is STOPped, not slept.** SLEEP powers the board (rail and EN
on), and a dead filament is one that must not be used. The backend sends it
STOP instead — lower and fully off; skipping it would leave a dead filament at
whatever it was, ACTIVE included — and lists it per controller in
`dead_stopped`. The same applies to `sleep_one`, and to the dead-man
watchdog's ACTIVE → SLEEP fallback.

```python
ct.sleep_all(verify=True)
```

**`standby_all(filaments=None, verify=False, timeout_s=5)`** — Powered but not
heating, for a batch: output on at the fixed 0.8 V voltage-mode floor. Use
between scans when you want to keep boards ready without drawing idle current.

```python
ct.standby_all(filaments=[0, 1, 2, 3], verify=True)
```

**`verify=True`** on `stop_all`, `sleep_all` and `standby_all` reads back, for
every filament that was actually commanded, what the state *means* in
hardware — one bulk TPS status read per controller per poll (`GET
/api/tps-status`), never a per-board loop, plus one bulk cached read for
STANDBY — and puts the outcome under `readback`: per filament `{"ok", "en",
"oe", "cc_mode"?, "error"?}`, the stragglers in `not_reached` (printed right
under `ok`). The top-level `ok` still means "the command was accepted".

| state | confirmed when | not confirmable |
|---|---|---|
| STOP | EN pin off, output enable not seen on | the board was not read |
| SLEEP | output enable **read back** and off (EN stays on) | output enable not read — RP2350 firmware before `f08faa7`, or the MODE read failed |
| STANDBY | EN on, output enable **read back** on, **and** the CC loop in voltage mode (`cc_mode` 0) — IDLE/ACTIVE have EN and OE on too, and differ only in regulating current | output enable not read, or no cached CC-loop row |

A current reading cannot confirm an off state: an output that is off has no
measurement, and a missing measurement is not evidence of anything. An
unconfirmable filament is reported as such, never as reached. IDLE and ACTIVE
are confirmed by their current instead — see `idle_all(verify=True)` below.

**`idle_all(filaments=None, currents=None, default_ma=0, verify=False, tolerance_ma=150, timeout_s=20)`**
— Warm pool for a BATCH of filaments at once. See the dedicated section below.

**`active_all(filaments=None, currents=None, default_ma=0, verify=False, tolerance_ma=150, timeout_s=10)`**
— Promote a BATCH of filaments to ACTIVE at once. Same `currents` /
`default_ma` shape as `idle_all`. Less common than firing filaments one at a
time via `active_one` — mainly useful for multi-filament group tests. Only
from IDLE, like `active_one`.

```python
r = ct.active_all(filaments=[0, 1, 2], default_ma=2900, verify=True)
if r.get("not_reached"):
    print("did not settle:", r["not_reached"], r["heating"])
```

**`verify=True`** on either waits until every filament that was actually
commanded has settled at its own current — one bulk polling loop for the
whole batch (`wait_for_currents`), never one loop per filament — and puts the
outcome under `heating`, shaped like `idle_one`'s. `not_reached` (printed right
under `ok`) lists the stragglers, plus any filament commanded to ~0 mA, which
the bulk read cannot confirm and which is therefore never counted as arrived.
The top-level `ok` still means "the command was accepted", as for `idle_one`;
arrival is `heating["ok"]`. Filaments that were dead, unslotted or failed to
command are not waited for — they were never commanded.

**`voltage_all(filaments=None, millivolts=None, default_mv=800)`** — Drive a
BATCH of filaments to manual VOLTAGE mode at once. Same
`millivolts`/`default_mv` shape as `idle_all`'s `currents`/`default_ma`,
except `default_mv` defaults to **800** (the firmware's own STANDBY floor),
not 0 — 0 mV is below the firmware's 0.8–15 V clamp, so unlike
`idle_all`/`active_all` there's no "silently does nothing" footgun from
omitting it.

```python
ct.voltage_all(filaments=[0, 1, 2], default_mv=5000)
```

#### `idle_all` — changing idle current

`currents` maps `{filament_index: mA}` for explicit per-filament targets.
Any filament not listed in `currents` gets `default_ma` instead — there is
**no firmware-side default**, so a filament with neither an entry in
`currents` nor a `default_ma` idles at **0 mA** (i.e. no heat).

```python
# 1. Idle EVERY populated filament at the same current
ct.idle_all(default_ma=1500)

# 2. Idle every filament at 1500 mA, except a few overridden individually
ct.idle_all(default_ma=1500, currents={5: 1300, 6: 1300, 40: 1800})
# filaments 5, 6 -> 1300 mA; filament 40 -> 1800 mA; everyone else -> 1500 mA

# 3. Idle only a specific subset, all at the same current
ct.idle_all(filaments=[0, 1, 2, 3], default_ma=1500)

# 4. Idle a subset with per-filament currents from a lookup table
IDLE_MA = {0: 1500, 1: 1600, 2: 1400, 3: 1500}
ct.idle_all(filaments=list(IDLE_MA), currents=IDLE_MA)

# 5. Ramp one filament's idle current up in steps (e.g. thermal soak test)
import time
for ma in (500, 1000, 1500, 2000):        # IDLE is capped at 2000 mA
    r = ct.idle_all(filaments=[7], currents={7: ma}, verify=True)
    print(ma, r["heating"]["ok"], r.get("not_reached"))

# 6. CAUTION: calling idle_all() with no arguments idles every filament
#    at 0 mA — it will NOT warm anything up. Always pass default_ma or a
#    full currents dict when the intent is to actually heat.
```

`active_all` takes the same `currents` / `default_ma` shape for the ACTIVE
state. Dead-masked filaments are always stripped from both `filaments` and
`currents` before the request is sent — see [Dead mask](api_lease_and_safety.md#dead-mask).

#### IDLE in voltage mode

IDLE can hold a **voltage** instead of a current (2026-11-02). The CC loop's
IDLE failed where the voltage loop held (P2 CH3, 2026-11-01), so a voltage IDLE
is the steadier one. The firmware runs it as its VOLTAGE state at the
filament's own IDLE voltage. The backend knows it is an IDLE:

- the ladder guard lets ACTIVE / timed VOLTAGE start from it;
- timed returns go back to it;
- the HV guard does not count it as hot;
- the GUI shows it as `IDLE V`.

```python
ct.idle_all(default_ma=1200, verify=True, timeout_s=30)   # CC IDLE first
ct.learn_idle_voltages()          # each one's voltage at that current, saved
ct.idle_voltages()                # {"filaments": {f: {"mV", "mA", ...}}, ...}
ct.idle_voltage_all()             # everything to its voltage IDLE
ct.idle_voltage_one(5)            # one filament, its own IDLE voltage
ct.idle_voltage_one(5, 2450)      # ...or a given one (<= 4000 mV)
ct.set_idle_voltages({5: 2450})   # by hand (None removes it)
ct.voltage_one(5, 7600, active_s=10, then_idle_voltage=True)
```

**Learning the IDLE voltages:**

- `learn_idle_voltages()` reads each filament's load voltage while it holds its
  CC IDLE. It takes six monitor reads and keeps the median of those within
  100 mA (or 8 %) of the target.
- Filaments that are not at a CC IDLE, or that read off-target, are listed under
  `skipped` with the reason.
- A filament with no IDLE voltage is refused, never given a default.
- At 1200 mA the rig's filaments sit at 2.1–2.9 V.

**When a voltage IDLE counts as warm for ACTIVE:** the voltage arrives in a
second or two whatever the filament's temperature, so arrival alone does not
mean the filament is warm. It counts as warm when all of these hold:

- the voltage has arrived;
- it has been at IDLE (either mode) for 10 s;
- the current is at least half of the current the voltage was learned at.

A switch from a warm CC IDLE is warm at once. A filament just down from heating
is warm for 30 s.

**Where a timed ACTIVE / VOLTAGE returns to** (`active_s`):

- `then_idle_ma` returns to a CC IDLE.
- `then_idle_voltage=True` returns to the voltage IDLE.
- With neither, it returns to whichever IDLE the filament was last at.
