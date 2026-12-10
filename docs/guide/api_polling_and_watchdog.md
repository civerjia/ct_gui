# API reference — polling and the dead-man watchdog

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Waiting on state — what is polled, and what that costs

There is no push path for "this filament arrived". The firmware *knows* — the
CC loop sets `arrival` (ramping / settled / capped) in the 0x3A cached read —
but the host has to ask. The one push channel that exists (`EVENT_TELEMETRY`
mode 2, 20 fps) deliberately **cannot** be used for this: its entries are
`(channel, port, bus_mV, current_mA)` with *no validity flag*, so a failed read
arrives as `0 mA` and a stale value arrives looking live. It is advisory, for
the live view only. Verification goes through 0x3A, which carries the flags.

So every wait here is host-side polling of a **single, shared** link. Measured
round trips on this bench, idle:

| polled endpoint | transport | median RTT |
|---|---|---|
| cached current (bulk 0x3A) | RP2350 link | 39 ms |
| `shv_status` | RP2350 link | 15 ms |
| `/api/tps-struggling` | RP2350 link | 68 ms |
| `/api/pulse-events` | **ESP32 HTTP** | 65 ms (200–300 ms under load) |

Two consequences that are easy to get wrong:

**A short fixed sleep is not a poll rate.** `sleep(0.05)` around a 15 ms or
65 ms request is not "20 Hz" — it is back-to-back requests with a gap smaller
than the round trip. Both wait loops that run *while the thing they watch is
happening* now back off geometrically (`_poll_intervals`), staying fast for the
first few checks and then settling to ~2 req/s:

- the schedule-completion wait shares the link with the firing run itself and
  with the 20 fps telemetry push;
- `/api/pulse-events` is served by the ESP32's `config_portal`, which is
  single-threaded with the `tcp_bridge` relay carrying those very pulses — so
  polling harder for pulse events makes them arrive *later*.

**Verify in batches, not one filament at a time.** The cached read is a bulk
command: it returns every board whether you ask for one or ninety-six. Use
**`wait_for_currents({filament: mA, ...})`** — one polling loop, one bulk read
per tick, one shared `struggling` check every 2 s — instead of calling
`wait_for_current()` per filament, which pays the same bulk read N times over.
Same rules and the same per-filament result shape.

`wait_for_currents()` refuses ~0 mA targets: confirming a stop needs the
live-INA219 and power-state fallbacks (stopping drops the rail, so the current
reading ceases to exist), and those are per-board reads that would put back the
traffic this removes. Use `stop_one(verify=True)` for those.

> ⚠ `energised()` does not survive `SIGKILL`/`SIGTERM` — the `finally` never
> runs. Observed here: a test script killed by a harness timeout left a filament
> at 880 mA. For any script that may be killed, install a handler that turns the
> signal into an exception so the context manager can do its job:
> ```python
> for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
>     signal.signal(s, lambda n, f: (_ for _ in ()).throw(KeyboardInterrupt()))
> ```
> A `SIGKILL` still cannot be caught by anything in this process — only a
> backend-side watchdog could cover that, and there isn't one yet.

### The dead-man safety watchdog

A client that dies mid-run leaves the hardware where it was: a filament at
ACTIVE and HV grid MOSFETs closed, with nothing left to open them. `session()`
and `energised()` cover a crash *inside* the process; they cannot cover
`SIGKILL`, a hung process, or the machine dying. The lease self-expires but
de-energises nothing — expiry frees write access, it does not touch hardware.

So the **backend** holds a dead-man timer. It outlives every client and sees
every command.

| | default | on expiry |
|---|---|---|
| a filament at **ACTIVE** | 30 s | commanded to **SLEEP** (`active_fallback`) |
| a closed **HV grid MOSFET** | 10 s | **every** grid MOSFET opened (`SHV_DISARM` clear-all) |

The watchdog **never** turns the emission or focus rail off — that is always a
person's decision. (Until 2026-09-23 it did, which made the GUI unable to keep
emission on: the GUI polls, polls do not renew, so the rail went off
`hv_timeout_s` after every turn-on.) An **armed** or running schedule holds the
timer, since clearing the grid would disarm it.

> ⚠️ **COMMANDS renew the timer. READS DO NOT.** This is the whole design. The
> GUI polls continuously and must keep doing so — it is the monitoring
> interface and has to coexist with any script — so if a read renewed the
> timer, an open browser tab in another room would hold a filament at firing
> current indefinitely. Only something that asks the hardware to *do* something
> renews it.

**It will not interrupt normal work.** Long holds are everywhere — a voltage
sweep, a 40 s `wait_for_current` (polls, and polls deliberately do not renew), a
thermal settle, a schedule that the firmware drives for minutes, or any script
that commands ACTIVE and then spends a minute on its own arithmetic. Two things
cover all of them, rather than a keepalive bolted onto each one:

- **The client renews itself.** The first time it energises anything it arms a
  background keepalive and leaves it running. `CTClient(keepalive=False)` opts
  out; `keepalive(filaments=None)` renews by hand.
- **A running schedule holds the watchdog off.** A run *is* active control, and
  it ends on its own. Checked only when a timer has already expired — one
  `SHV_GET_STATUS` at the moment of decision, not a poll at 1 Hz forever on the
  shared link.

> ⚠️ **What the guarantee actually is:** this protects against the **client
> process dying** — the keepalive thread is a daemon, so it stops the instant
> the process does and the backend's timer starts running. It does **not**
> protect against a live client that has simply been abandoned, such as an
> interactive session someone walked away from. That is the trade for never
> interrupting a legitimate long run.

If the backend cannot confirm whether a schedule is running, it **defers** and
retries rather than acting blind: writing power states into a live run is the
worse of the two failures, and a link too sick to answer that is a link the
fallback could not be written over anyway. The deferral is recorded in
`events`.

**`safety()`** reads it: the config, which filaments it considers ACTIVE and how
long each has gone uncommanded, the commanded rail states, and `events` — what
it has actually had to do. An empty `events` is the healthy answer; a non-empty
one is a record of the hardware being walked back with nobody asking, worth
reading after a run that ended badly.

**`radiation()`** reads the GMC-300S Geiger counter from its own WebSocket on
raspberrypi5:8771 (combined_backend's GMC backend; `CT_GMC_WS` to change it),
read-only -- the backend never sends it anything: `cpm`, `usvh`, `delta_cpm`, `age_s` and
`counter` (connected / port / version). `cpm` and `usvh` are `None`, not the
last value, once no reading came for a few seconds. The GUI shows it next to
the vacuum and plots cpm in the supply & vacuum trend.

`never_commanded: True` on a filament means this backend has seen no command
for one it believes is ACTIVE — normally because it restarted while the
filament was already hot. That counts as **expired**, not as fresh: it is
exactly the case the watchdog exists for.

**`safety_config(enabled=, active_timeout_s=, active_fallback=, hv_timeout_s=)`**
changes the rules.

`active_fallback` takes a **`PowerState`**, its name, or its number — these are
the same call, and the first is the one to write:

```python
from ct_simple_control import STOP, SLEEP, PowerState
ct.safety_config(active_fallback=STOP)      # PowerState.STOP
ct.safety_config(active_fallback="stop")    # case-insensitive
ct.safety_config(active_fallback=1)         # still accepted
```

`PowerState` is an `IntEnum`, so `PowerState.SLEEP == 2` and JSON still carries
a plain `2` — the protocol did not change, only what you have to write and
read. The module-level `STOP`/`SLEEP`/`STANDBY`/`IDLE`/`ACTIVE`/`VOLTAGE` *are*
those members, `str()` gives `SLEEP(2)`, and `PowerState.X.energising` answers
whether a state puts power on the filament (STANDBY counts — it enables the
output at the firmware's 0.8 V floor). Every reply carries
`active_fallback_name` beside the number so nothing downstream keeps its own
copy of the ladder.

Two refusals are deliberate:

- `active_fallback` must be **de-energising** (STOP or SLEEP). A watchdog that
  fired from one energised state into another would be firing into a second
  hazard. The refusal names the ladder rather than the number that was
  rejected.
- a **zero or negative timeout** is refused. Switching the watchdog off goes
  through `enabled=False`, so turning off the thing that protects an unattended
  filament is a visible decision in the log rather than a number someone set
  to 0.
