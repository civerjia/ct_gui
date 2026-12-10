# ct_simple_control — CT Power Controller guide

A thin Python HTTP client for the CT power-controller backend. Third-party
programs import this module to drive pre-heat, HV setpoints, readback,
schedules, and HV pulses without touching the GUI.

## This is a guide, not the API reference

**The API reference is generated from the docstrings:**

```
cd tools/ct_gui && CT_NO_AUTO_UPDATE=1 PYTHONPATH=$PWD pdoc ./ct/client -o docs/api
                                   # -> docs/api/ct/client.html (pdoc 16)
```

The docstrings are the reference — they carry the measured numbers, the failure
modes and the "do not do this" notes, and they are what you see in an editor
anyway. Keeping a second copy here meant the two drifting apart, so this
document sticks to what a reference cannot give you: which calls belong
together, which order to make them in, and the traps that only show up when you
put them in sequence.

The generated output is not committed (it is derived and it churns); run the
command.

## Requirements

```
pip install requests      # runtime
pip install pdoc          # only to regenerate the API reference
```

Python 3.10+ required (uses `X | Y` type union syntax).

---

## Error handling — read this first

**This client drives real HV and heating hardware. Almost NOTHING in it
raises an exception.** Every method returns a dict with an `"ok"` key (and
an `"error"` key on failure) — check `"ok"` yourself. A dead filament hit in
a loop, a board that's temporarily absent, a transient UART hiccup talking
to the STM32 — none of these raise. They come back as `{"ok": False, ...}`
so your loop can log it and move on to the next filament, instead of your
whole script crashing and leaving HV energized or a filament heating with
no cleanup.

```python
r = ct.active_one(6, current_ma=2900)
if not r["ok"]:
    print(f"filament 6 failed: {r.get('error')}")   # continues, doesn't crash
```

**The one exception**: `acquire_lease()` (and the `with ct.lease():`
context manager) *does* raise `CTLeaseError` if another client already
holds the write lock. Proceeding without it risks two scripts fighting
over the same hardware at once, which genuinely is unsafe — so this one
call fails loudly on purpose rather than silently continuing. It's a
single, deliberate call site — easy to wrap once at the top of your script:

```python
from ct_simple_control import CTClient, CTLeaseError

try:
    ct.acquire_lease(ttl=120, note="my test run")
except CTLeaseError as e:
    print(f"someone else has the bench: {e}")
    raise SystemExit(1)
```

**For belt-and-suspenders safety**, wrap your script body in
`with ct.session():` — it guarantees HV gets disabled and every filament
gets stopped when the block exits, even if your *own* code raises an
unrelated exception (a bug, a `Ctrl+C`, anything):

```python
with ct.session():
    ct.active_one(5, current_ma=2900)
    ct.enable_emission(True)
    ...  # if this raises, HV still gets shut off safely on the way out
```

See [`session()`](guide/api_connection.md#connection) below for exactly what it tears down.

**Automatic retry.** `backend.py` almost always answers with HTTP 200 even
when the ESP32↔STM32 or ESP32↔RP2350 hop underneath it failed — the real
error (a UART timeout, an ESP32-reported "Bad Gateway" from *its* proxy to
the STM32, a dropped frame) comes back embedded in that 200 response as
`{"ok": False, "error": "..."}`, not as an HTTP-level failure. So every
request here automatically retries up to `ct.max_retries` times (default
`2`, i.e. 3 attempts total) with a short, doubling backoff — but **only**
for failures that look like a one-off communication hiccup. A dead
filament, a bad argument, a held lease, a rejected arm — none of those are
retried, since retrying a deterministic rejection just wastes time instead
of surfacing the real problem. A response that got retried carries a
`"retries"` key with the count:

```python
r = ct.read_ads_all()
if r.get("retries"):
    print(f"took {r['retries']} retries to succeed")
```

Tune or disable it per instance:

```python
ct.max_retries = 0        # disable retry entirely
ct.retry_delay_s = 0.5    # base delay between attempts (doubles each retry)
```

---

## Architecture

```
Your script          GUI (browser)
     │                    │
     └──── HTTP ──────────┘
                  │
            backend.py          ← owns ALL hardware logic
                  │
            ESP32 (WiFi TCP)
                  │
         RP2350b + STM32G431   ← actual hardware
```

The backend process (`backend.py`) runs on the host machine, binds to the
ESP32 over TCP, and exposes an HTTP API on port **8770** (default).
Both the GUI and your script call the same API simultaneously — no hardware
access happens in the client.

---

## Starting the backend

```bash
cd tools/ct_gui
python3 backend.py
```

This prints something like:

```
CT GUI server listening on http://0.0.0.0:8770
  open http://127.0.0.1:8770 · shared API on http://192.168.50.112:8770
```

**There are two completely different IP addresses in this whole setup —
don't mix them up:**

| | What it is | Where it's used |
|---|---|---|
| **ESP32's IP** (e.g. `192.168.50.173`) | The WiFi bridge board's own address on your network | Only in the `/api/connect` call below, so **backend.py** knows which ESP32 to talk to |
| **backend.py's IP** (e.g. `192.168.50.112`, the "shared API" line above) | The machine running `backend.py` | What **your script's `CTClient(host=...)`** connects to |

Of the three addresses backend.py prints:
- `0.0.0.0` — just the *bind* address (means "all network interfaces").
  **Never** use this as a value to connect to.
- `127.0.0.1` — use this (or `"localhost"`, `CTClient`'s default) when
  your script runs on the **same machine** as `backend.py`.
- The "shared API" IP (`192.168.50.112` above) — use this when your
  script runs on a **different machine** on the network. This is
  `backend.py`'s own address, copied from its startup banner each time.

Once the backend is running, connect it to the ESP32 (one-time per
backend restart) — either through the GUI at `http://localhost:8770`
(connect the controller to the ESP32's IP there), or via the API:

```bash
curl -X POST http://localhost:8770/api/connect \
     -H "Content-Type: application/json" \
     -d '{"controller": 1, "host": "192.168.50.173"}'
```

`"host"` here is the **ESP32's** IP — different from the `CTClient(host=...)`
your script will use below, which is `backend.py`'s IP.

---

## Runnable examples

Before reading further: `examples/walkthrough.py` is this whole API as ten
runnable, individually selectable sections, verified against the bench.

```bash
python3 examples/walkthrough.py --list                    # what the sections are
python3 examples/walkthrough.py                           # READ-ONLY sections
python3 examples/walkthrough.py --only 8                  # just the schedule builder
python3 examples/walkthrough.py --energise -f 27          # + heating/measurement
python3 examples/walkthrough.py --energise --fire -f 27   # + firing pulses
```

Nothing energises without `--energise`, nothing fires without `--fire`, and a
section whose permission is missing is skipped loudly rather than silently
downgraded. See [`examples/README.md`](../examples/README.md).

Hardware bring-up and reliability scripts live in
[`tests/`](../tests/README.md) — those are bench tests against real hardware, not
a unit-test suite.

## Quick start

```python
from ct_simple_control import CTClient

ct = CTClient("localhost", port=8770, client_id="my-script")

# Connect controller 1 to the ESP32 if the GUI hasn't already
if not ct.status().get("controllers", {}).get("1", {}).get("connected"):
    r = ct.connect(1, "192.168.50.173")   # the ESP32's own IP
    if not r["ok"]:
        print(f"connect failed: {r['error']}")

# ── Dead filaments ───────────────────────────────────────────────────────
# A "dead" filament is one that MUST NOT BE ENERGISED — e.g. a burnt-out
# emitter or a known-bad HV switch. The board it sits on may be perfectly
# fine; the filament is the faulty part.
#
# It lives in the BACKEND, so it outlives your script and applies to every
# client — the GUI and a bare curl are stopped by it too, not just scripts
# that remember to filter. Nothing clears an entry automatically, and in
# particular not a board dropping out of presence: presence is about the
# board, this is about the filament. Repaired one? remove_dead() — it is
# meant to be changeable, just rarely changed.
# Once marked, EVERY batch call below (stop_all,
# sleep_all, standby_all, idle_all, active_all, hv_grid_set_all, ...)
# silently skips it — you never have to remember to exclude it yourself.
# Any call that targets ONE specific filament (active_one, idle_one,
# fire_single_pulse, hv_grid_set, ...) returns {"ok": False, "dead": True}
# immediately instead — it does NOT raise (see "Error handling" above) — so
# a script iterating every filament in a loop just skips it and moves on.
ct.set_dead([6, 26, 73], reason="burnt emitters, 2026-09 bench")

# with ct.session(): guarantees HV/heating gets torn down on exit even if
# something below raises unexpectedly — see "Error handling" above.
with ct.session():
    # ── Startup safety ladder (batch control) ───────────────────────────
    # A common startup sequence: walk every populated filament DOWN through
    # the safe states first, in case anything was left mid-ladder from a
    # previous run — then bring the whole bench up to STANDBY as a
    # known-clean baseline.
    ct.stop_all()      # HV off, heating off — the safe resting state
    ct.sleep_all()     # low-power resting state, one step above STOP
    ct.standby_all()   # powered, not heating — ready state before pre-heating

    # ── Batch control: pre-heat several filaments at once ───────────────
    ct.idle_all(filaments=[0, 1], currents={0: 1500, 1: 1500})   # filaments= scopes it to just these two

    # ── Single-filament control: promote exactly ONE to fire ────────────
    # active_one (like idle_one, stop_one, sleep_one, standby_one) uses the
    # RP2350's dedicated single-board wire format — not a batch call with
    # one item in it. Use these whenever you're targeting exactly one
    # filament. Never raises — check "ok":
    r = ct.active_one(filament=0, current_ma=2900)
    if not r["ok"]:
        print(f"active_one failed: {r.get('error')}")

    # Set HV
    ct.set_emission_v(30)     # −30 V emission (magnitude, backend applies LUT)
    ct.set_focus_v(200)       # −200 V focus
    ct.set_emission_i(10)     # 10 mA emission current reference

    # Enable HV output
    ct.enable_emission(True)

    # Read back — these return None on failure (e.g. STM32 momentarily
    # unreachable over UART — a real, recoverable condition, not a crash):
    v = ct.read_emission_v()
    if v is not None:
        print(f"emission: {v} V")

    # Fire one HV pulse on filament 0 — two ways to trigger it:

    # (a) trigger="sim": the ESP32 generates the SyncIn edge itself. No
    #     external wiring needed — use this for bench testing.
    result = ct.fire_single_pulse(
        filament=0,
        num_pulses=1,
        width_us=1000,       # 1 ms pulse
        controller=1,
        trigger="sim",
    )
    if result["ok"]:
        print(result)  # {"ok": True, "fired": 1, "records": [...], "status": {...}}
    else:
        print(f"fire failed: {result['error']}")

    # (b) trigger="ext": arms the schedule, then just WAITS (polling) for a
    #     real electrical edge on the RP2350's SyncIn pin — from a gantry
    #     encoder, a bench pulse generator, a manual trigger button, or an
    #     upstream controller's chained SyncOut. This call does not
    #     generate anything itself; make sure whatever supplies the real
    #     edge is ready to fire before (or shortly after) calling this,
    #     within shot_wait_timeout_s.
    result = ct.fire_single_pulse(
        filament=0,
        num_pulses=1,
        width_us=1000,
        controller=1,
        trigger="ext",
        shot_wait_timeout_s=30.0,   # give the external source enough time to fire
    )
    print(result)

    # Tear down (also happens automatically at the end of the `with`
    # block above, even on error — this is just the explicit happy path)
    ct.enable_emission(False)
    ct.stop_all()
```

---

## Multi-client / GUI co-existence

The GUI and your script share the same backend and can run simultaneously.

### What the lease is for

Several programs drive the bench through one backend — the GUI, your script,
somebody else's script. Every command goes through one serialised link, so two
programs can never corrupt a frame; but without a lease their **writes
interleave command by command**. Nothing stops the GUI from changing a
filament's state, re-downloading the schedule, changing the trigger delay or
disarming halfway through your sequence — and your script would carry on as if
it had not happened.

**While you hold the lease, every other client's write is refused** (`ok:
False`, `error: "another client holds the write lease: <you> (<note>)"`, and
logged as `AUDIT … FAILED` in `backend.log`). What it does *not* do:

- **Reads are never refused** — status, telemetry, pulse logs, HV readback,
  `shv_status`, trigger-delay and fault-policy reads. The GUI keeps monitoring.
- **It gates only OTHERS.** Your own calls are neither ordered nor slowed.
- **It de-energises nothing** and turns nothing off on exit.
  `energised()` / `session()` and the backend's dead-man watchdog (`safety()`)
  do that.
- **It never refuses turning things OFF.** STOP and SLEEP, HV off, a grid
  clear, a disarm, stopping a simulated trigger or a measurement — from anyone,
  lease or not. The GUI's stop buttons always work. Such a write is logged as
  `AUDIT … [de-energising: let through the lease held by <you>]`, so a run
  that was stopped from outside can find out who did it.

### Inside or outside

**Rule: from the first command that changes the bench to the last read of the
results, everything goes in one lease** — including setup and teardown.

| inside the lease | why |
|---|---|
| filament order / dead list, trigger delay, fault policy, slew rates, OCP, HV set-points and enables | a change by someone else mid-run silently retargets or retimes what follows |
| the heating ladder (`sleep/standby/idle/active_*`, `*_all`) before a measurement | the GUI could move the filament to another state between your ladder and your shot |
| `download` → `verify_schedule` → `arm_all` / `shv_arm` → trigger → `shv_pulse_log` / `scan_report` | a download or disarm from someone else lands between your steps |
| `fire_single_pulse`, `mosfet_test`, `emission_vs_heating`, `emission_ramp`, `hv_switch_test` | each is itself a download–arm–fire–read sequence of many commands |
| the teardown (`stop_all`, HV off) | not for permission — turning off is never refused — but so it runs before the lease is let go |

| fine outside | why |
|---|---|
| every read: `status`, `hv_status`, `read_emission_v`, `shv_status`, `get_*`, `diode_path_ma`, `pulse_events_ma`, `ready_status` | reads are never gated |
| backend configuration: `safety_config`, `keepalive`, `save_emission_curves` (and the GUI's master selection, schedule staging, LUT save) | changes the backend's own settings and files, never the hardware — **never gated**, even while someone else holds the lease |
| a single write while you are alone at the bench (a quick `idle_one` from the REPL, `connect`) | nothing to interleave with — but, being a write, it is refused if someone else holds the lease |

Nest the teardown **inside** the lease, so it runs before the lease is let go:

```python
with ct.lease(note="liuxing scan — ask Shuang"):
    with ct.session():                  # teardown runs first, lease still held
        ct.set_trigger_delay(3000)
        ct.set_emission_v(200); ct.enable_emission(True)
        for f in filaments:
            ct.idle_one(f, 1000, verify=True)
            ct.active_one(f, 1700, verify=True)
            print(ct.fire_single_pulse(f, measure=True))
            ct.idle_one(f, 1000)
# lease released here, after the teardown
```

### How long

`with ct.lease(ttl=60)` **renews itself in the background** (every ttl/3) for
as long as the block runs, however long that is. `ttl` is how long the lease
outlives your process if it dies without releasing it — keep it short; the
backend caps it at 600 s. If a renewal finds the lease taken (someone used
`steal`), it prints to stderr and sets `ct.lease_lost`; check it after a long
run. `acquire_lease()` / `renew_lease()` are the manual form, and do **not**
renew themselves.

---

## The rest of this guide

- [API reference — constructor, connection, active list, filament order](guide/api_connection.md)
- [API reference — lease, session, dead mask, bake-out](guide/api_lease_and_safety.md)
- [API reference — power state](guide/api_power_state.md)
- [API reference — heating status, slew rates, OCP](guide/api_heating_status_and_ocp.md)
- [API reference — HV grid switch, HV set and readback](guide/api_hv_grid_and_readback.md)
- [API reference — filament heating current and board voltage](guide/api_filament_readback.md)
- [API reference — HV enable and schedules](guide/api_hv_enable_and_schedule.md)
- [API reference — single-filament HV pulse](guide/api_single_pulse.md)
- [API reference — firing a list of filaments (scan_view)](guide/api_scan_view.md)
- [API reference — trigger timing, pulse-time heating current, SyncIn simulate](guide/api_scan_view_timing.md)
- [API reference — STM32 per-pulse HV current measurement](guide/api_hv_current_measurement.md)
- [API reference — how each HV current number is derived](guide/api_hv_current_derivation.md)
- [API reference — emission current](guide/api_emission.md)
- [API reference — polling and the dead-man watchdog](guide/api_polling_and_watchdog.md)
- [API reference — self-tests, diagnostics and test flows](guide/api_self_tests.md)
- [API reference — recovery, results and exceptions](guide/api_results_and_exceptions.md)
- [Pre-heat workflow example](guide/preheat_workflow.md)
