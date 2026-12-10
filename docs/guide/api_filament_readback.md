# API reference — filament heating current and board voltage

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Filament heating current

Distinct from `read_emission_i()` above: that reads the shared emission
**beam** current off the ADS1115. These read each filament's own **cathode
heating** current from the CC loop (INA219, cached — no I2C on the
firmware side, so it's safe to poll even while a schedule is running).
Use them to confirm `idle_one()`/`active_one()` actually landed at the
current you commanded, or to check a filament's state before firing it.

> **Which of these two do I want?** They are not a currents/voltages pair —
> they are two different firmware commands with different costs, and the names
> now say so. Prefer the capability-led names; the old ones still work.
>
> | need | call | voltage? | safe while a schedule fires? |
> |---|---|---|---|
> | a current, cheaply | `read_filament_current_cached()` | no — always `None` | **yes** (no I2C) |
> | a voltage, or a live V+I pair | `read_filament_vi_live()` | yes | **no** (does an I2C mux sweep) |
>
> `read_filament_currents()` and `read_filament_voltages()` are kept as aliases
> for the two above, so existing scripts are unchanged. The old names implied a
> symmetry that does not exist: the cached read has no voltage and never will,
> because there is no voltage field in its firmware response.

**`read_filament_current_cached(filaments=None)`** (alias:
`read_filament_currents`) — Measured heating current for
one filament or many, same call. **Current only**, and safe to poll mid-run.

```python
all_currents = ct.read_filament_currents()          # every populated filament
for fil, c in all_currents.items():
    print(f"fil {fil}: {c['current_mA']} mA (target {c['target_mA']} mA, "
          f"present={c['present']})")

subset = ct.read_filament_currents([0, 1, 2])       # a few
one    = ct.read_filament_currents(5)               # one — bare int is fine
one    = ct.read_filament_currents([5])             # identical to the above
```

**Single and bulk are different firmware commands, not one read filtered two
ways.** Ask for exactly one filament and it goes out as a single small frame
(`CH_GET_CACHED_CURRENTS` `FLAG_SINGLE`) to only that filament's controller —
that's what makes a per-filament poll cheap. Ask for several (or all) and you
get the paged bulk sweep across every used channel, because looping the
single read over many boards would flood the one shared bridge link. The
return shape is identical either way, so you never branch on which one ran.

Each entry: `{"current_mA", "target_mA", "present", "cc_mode"}`.
`cc_mode`: `0`=voltage, `1`=current (Idle/Active regulating), `2`/`3`=fault.
`current_mA` is `None` — not `0` — when the board's cached reading isn't a
live measurement yet; guard it with `is not None` rather than treating it as
0 mA. `present` is inferred from whether the CC loop is actively regulating
that board — not a live I2C presence scan (see
[`present_filaments()`](api_connection.md#connection) for that).

**`read_filament_current(filament)`** — Convenience wrapper for one
filament. Returns `0.0` if it isn't present/regulated.

```python
ma = ct.read_filament_current(5)
print(f"filament 5 heating current: {ma} mA")
```

A typical use: confirm a filament actually reached its idle target before
promoting it to active:

```python
import time

ct.idle_one(5, current_ma=1500)
time.sleep(2)   # let the CC loop settle
measured = ct.read_filament_current(5)
if abs(measured - 1500) > 100:   # mA tolerance
    raise RuntimeError(f"filament 5 didn't reach idle target: {measured} mA")
ct.active_one(5, current_ma=2900)
```

### Filament board voltage

**`read_filament_vi_live(filaments=None)`** (alias: `read_filament_voltages`)
— Bulk read of every populated
filament's measured board voltage (mV) **and** current (mA) together. **The only
source of a voltage**, and **not** safe to poll while a schedule is firing.
Unlike `read_filament_currents()` above (CC-loop cached current, no I2C,
always safe to poll), this is a real INA219 **I2C sweep** — it requests
`/api/telemetry?live=1`, because the plain telemetry read is the no-I2C
cached one and carries **no bus voltage at all**. The backend refuses the
sweep while a schedule is firing (I2C would stall pulses) and falls back to
the cached read for that window: mid-run, entries come back with
`"bus_mV": 0` and `"cached": True` — voltage genuinely isn't available
then; call again once the run completes.

```python
v = ct.read_filament_voltages()
for fil, row in v.items():
    print(f"fil {fil}: {row['bus_mV']} mV, {row['current_mA']} mA "
          f"(present={row['present']}, cached={row.get('cached', False)})")
```

**Reading one filament's V and I together** — take both from a single
`read_filament_vi_live()` entry. It accepts a bare int:

```python
d = ct.read_filament_vi_live(7)[7]
# {"index": 7, "present": True, "bus_mV": 1048.0, "current_mA": 1073.0,
#  "target_mA": None, "cc_mode": None, "source": "live", "valid": True}
if d["valid"]:
    print(f"R = {d['bus_mV'] / d['current_mA']:.3f} ohm")
```

⚠️ **Do not build a V/I pair by calling `read_filament_voltage()` and
`read_filament_current()` together.** They deliberately read different
sources — the voltage from the live INA219 (the only command that has one),
the current from the CC-loop cache — so you get two numbers from two commands
sampled at two different instants. While a filament's resistance is still
moving with temperature that is a real difference, not jitter: measured 92 mA
apart mid-ramp, against 1–7 mA once settled. One `read_filament_vi_live()`
entry gives you both from one INA219 conversion, so `bus_mV / current_mA` is a
meaningful resistance.

**`read_filament_voltage(filament)`** — Convenience wrapper for one
filament. Returns `None` (not `0.0`) if the filament isn't present, or if
voltage isn't available right now (mid-run) — distinct from a genuine 0 mV
reading.

```python
mv = ct.read_filament_voltage(5)
if mv is None:
    print("filament 5 not present, or voltage unavailable mid-run")
else:
    print(f"filament 5: {mv} mV")
```
