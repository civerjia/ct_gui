# API reference — heating status, slew rates, OCP

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Board heating status

Distinct from [`read_filament_currents()`](api_filament_readback.md#filament-heating-current)
above: that reads the CACHED CC-loop current (no I2C, cheap, bulk). This
reads the RP2350's own **last-commanded PowerState and fault kind** for
ONE board directly (a single-board I2C round-trip) — use it when you need
to know the actual state/fault, not just the measured current.

**`read_board_status(filament)`** — Never raises; check `"ok"`.

```python
st = ct.read_board_status(5)
print(st)
# {"ok": True, "filament": 5, "controller": 1, "channel": 0, "mux_port": 5,
#  "state": 1, "state_name": "STOP", "fault": 0, "fault_name": "none"}
if st["ok"] and st["fault"] != 0:
    print(f"filament 5 fault: {st['fault_name']}")
```

`state`: 1=STOP, 2=SLEEP, 3=STANDBY, 4=IDLE, 5=ACTIVE, 6=VOLTAGE.
`fault`: 0=none, 1=open filament, 2=OCP/SCP.

### Slew rates

**`get_slew_rates(controller=None)`** / **`set_slew_rates(below, above, warm,
controller=None)`** — how fast the CC loop may ramp the output, in mV/s. Three
bands: `below`/`above` are the COLD-start rates, `warm` applies once the
filament is hot.

⚠ **The ceilings are NOT the defaults.**

| | below | above | warm |
|---|---|---|---|
| `SLEW_DEFAULTS` | 1000 | 4000 | 4000 |
| `SLEW_CEILINGS` | 2000 | 5000 | 5000 |

`SLEW_DEFAULTS` are the rig's rates since 2026-10-14 — below 2 V (the cold
start) 1000, above 2 V and warm 80 % of the ceiling — and the RP2350 firmware's
own defaults from fw 5051982 (before: 400 / 1000 / 2800). The backend keeps
them on every controller (`SLEW_RIG`; `CT_SLEW_PCT`, if set, scales every
ceiling instead), so older firmware is corrected within 30 s of a reset.

The below-2 V rate sits well under its ceiling deliberately — fast cold
ramping is what trips OCP on the cold inrush. "Resetting to defaults" by writing the ceilings
once made cold starts 5×/10× faster. To restore: `ct.set_slew_rates(
**CTClient.SLEW_DEFAULTS)`.

Below 400 mV/s is **clamped up** to it and the clamp is reported in
`floored_to_min`. The firmware's own floor is 1 mV/s and it installs that
silently, which is not "unlimited" but "ramp 10 V in about three hours" — a
`set_slew_rates(0, 0, 0)` returned ok=True and left this bench at 1/1/1 until a
readback caught it. Above the ceilings it still clamps, reported separately via
`clamped`, so the two causes never merge.

### OCP protection

**Two distinct, unrelated OCP mechanisms exist in this firmware** — don't
conflate them:

| | Per-board threshold | Global startup floor |
|---|---|---|
| Scope | ONE board's TPS55289 | Whole controller (RP2350), not per-board |
| What it is | The "real" steady-state OCP trip current | A two-stage floor: STARTUP (tolerates cold-inrush) then STEADY ~2 s later |
| Method | `get_ocp_threshold_one`/`set_ocp_threshold_one`/`_all` | `get_ocp_startup`/`set_ocp_startup` |

**Not exposed**: the ~2 s timing delay between STARTUP and STEADY, and the
TPS55289's internal deglitch-bit settings, are compiled-in firmware
constants — there's no UART command to change them, only the two current
thresholds. If you need the delay itself tunable, that requires a firmware
change (a new UART opcode) first.

**`get_ocp_threshold_one(filament)`** — Read back ONE board's *currently
configured* TPS55289 OCP trip current — a real hardware register read, not
just "whatever you last called `set_ocp_threshold_one` with" (catches a
threshold set by another client, or one that predates this process).
`CH_SET_TPS_OCP_THRESHOLD` is SET-only in firmware; this decodes the raw
TPS55289 register instead (single-board I2C read — a fine one-off check,
don't loop this to poll many boards).

```python
r = ct.get_ocp_threshold_one(5)
print(r)   # {"ok": True, "filament": 5, "controller": 1, "channel": 0,
           #  "mux_port": 0, "enabled": True, "threshold_ma": 3200}
if r.get("ok") and not r["enabled"]:   # no "enabled" key on a failed read
    print("OCP protection is currently OFF for filament 5")
```

**`set_ocp_threshold_one(filament, threshold_ma)`** — Set ONE board's
TPS55289 OCP trip current. No dead-mask guard (OCP is a protection
setting, not a heating/HV action) — call it even on a dead filament if you
want to lower its trip point.

```python
ct.set_ocp_threshold_one(5, 3200)
```

**`set_ocp_threshold_all(filaments=None, threshold_ma=0)`** — Set a BATCH
of boards' OCP trip current. No native batch opcode exists for this — the
backend loops one frame per board (same pattern as the batch power-state
calls).

```python
ct.set_ocp_threshold_all(threshold_ma=3200)                     # every populated board
ct.set_ocp_threshold_all(filaments=[5, 10, 15], threshold_ma=3200)
```

**`get_ocp_startup(controller=None)`** / **`set_ocp_startup(startup_ma, steady_ma=None, controller=None)`**
— Read/write the global two-stage floor. Rig-wide by default, both of them:
every connected controller, with `startup_ma`/`steady_ma` hoisted only if every
board agrees (otherwise `ok: False` and each board's values). `controller=N`
addresses one board. `steady_ma` is optional on set —
omit it to leave the steady threshold unchanged and only update startup.

```python
r = ct.get_ocp_startup()      # every controller
print(r)   # {"ok": True, "startup_ma": 3400, "steady_ma": 3200, "controllers": {1: {...}, 2: {...}}}

ct.set_ocp_startup(startup_ma=4000, steady_ma=3000)   # every controller
```
