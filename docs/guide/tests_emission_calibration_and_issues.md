# Tests and calibration — emission path, calibration, schedule checks, console, known issues

Part of [TESTS_AND_CALIBRATION](../TESTS_AND_CALIBRATION.md) — back to the entry page.

## 5. The emission path: MOSFET R_eq sweep

🟠 **HV on (≤ 60 V), filaments cold.** Every filament tested is at SLEEP: the
isolated rail on, no heating. The only current path is the sub-board's two
diodes and its 100 kΩ resistor through the grid MOSFET: I = (V − Vf) / R. One
voltage cannot tell a healthy path from an offset, so the rail is stepped
through **n ≥ 3 voltages** and each filament's points are fitted: the **slope
gives R_eq**, an offset only moves the intercept.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="MOSFET R_eq sweep"):
    r = ct.mosfet_sweep([0, 1, 2, 3], v_start=30, v_step=10, n=4, limit_ma=30)   # 30/40/50/60 V
print(r)
```

Leave the list out to sweep every live filament (minutes). **(real)**:

```
  volts: [30, 40, 50, 60]
  rail_v: [-29.5, -40, -50.3, -60.6]
    1:
      points: [[29.5, 0.279], [40, 0.404], [50.3, 0.474], [60.6, 0.5853]]
      r_kohm: 104.7
      r2: 0.99
      verdict: pass
    0:
      points: [[29.5, -1.3175], [40, -1.1987], [50.3, -1.617], [60.6, -1.9933]]
      verdict: dead
      note: not conducting
```

| verdict | meaning |
|---|---|
| `pass` | conducts, R_eq within ±35 % of 100 kΩ, r² ≥ 0.9 |
| `dead` | slope ≤ 0, R_eq > 5× nominal, or the top current < 30 % of expected |
| `odd` | conducts, but R_eq is off or the fit is poor |
| `unmeasured` | fewer than 3 usable points |

- **Emission must be OFF before you start** — the sweep sets its own voltages.
- The rail is **read back at every step**; the sweep stops at a step more than
  10 % off. At a 30 mA limit this bench's rail follows to 60 V and stops near
  65 V — stay at or below 60 V with `limit_ma=30`.
- On teardown the rail goes **off first**, then the filaments go to STOP.
- A **negative** current like F0's above is not a real current — see
  [known issues](#10-known-issues).

The GUI's **Calibration & Test → 4 · Emission path R_eq** runs the same sweep.

---

## 6. Calibration

Records land in the **backend machine's** `calibration/` folder (JSON + CSV).

**🔴 Every example in this section heats a filament. Run one only after the
bench owner has agreed to that filament, that current and that time.** They
walk the power ladder themselves (STOP → SLEEP → STANDBY → IDLE → ACTIVE) and
leave the filament at STOP whatever happens.

### Cold resistance R₀ — sweep_filament_impedance()

🔴 VOLTAGE mode, 0.8 → 1.5 V by default (about 1 A through a filament), one
filament at a time.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="R0 sweep"):
    r = ct.sweep_filament_impedance([1], cool_s=60)
print(r)
print(r["results"][1]["R0_ohm"], r["results"][1]["verdict"], r["results"][1].get("reason"))
```

**(real)** — on this bench the defaults do **not** give a fit:

```
      curve: [8 items]
        [0] mv_set=800  v=0.78  i=1.025
        ...
        [7] mv_set=1500  v=1.468  i=0.998
      hysteresis:
        r_open_ohm: 0.760976
        r_return_ohm: 1.32677
        drift_frac: 0.743506
      R0_ohm: None
      verdict: no_fit
      reason: current moved only 8% over the sweep (collinearity 0.9963 ≥
          0.95) — R₀ and the I² term are not separable
```

The filament heats as the voltage rises, so the current barely moves (~1 A
throughout) and the return point reads 74 % higher: the steps are shorter
than the filament's thermal settling. The function says so and gives no number
rather than a wrong one. Parameters that fit on this bench are not established
yet ([known issues](#10-known-issues)).

### HV voltage LUT (GUI only)

The **Cal** button next to **Emission −V** (or **Focus −V**) on the HV card:
sweeps that channel's DS3502 wiper 0 → 127, reads the rail at each step, and
stores the wiper → volts table every **Set V** / `set_emission_v()` uses. Turn
that channel's HV on first (the sweep will not energise it) — it zeroes the
wiper when done. Rerun after changing anything in the HV supply.

### Emission current limit

At 200 V use a **55 mA** limit: on this bench a 30 mA limit holds the emission
rail at about 65 V; at 55 mA it reaches 197.8 V.

### Emission pedestal — measure_emission_pedestal()

🔴 Heats to 1400 mA (below emission) plus a STANDBY check. HV must be on at the
voltage the curve will be measured at — the pedestal scales with the rail.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

ct.set_emission_i(55); ct.set_emission_v(200); ct.enable_emission(True)
try:
    with ct.lease(note="pedestal F1"):
        p = ct.measure_emission_pedestal(1, heat_ma=1400)
    print(p)
finally:
    ct.enable_emission(False)
```

**(real)**: `pedestal_ma: 1.994`, `temperature_independent: True` — matching
the calculated diode path (200 − 2.82) V / 100 kΩ = 1.97 mA.

### Emission vs heating — quick: emission_ramp()

🔴 **ACTIVE**, one ramp through the CC loop up to `to_ma`, a few seconds.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

ct.set_emission_i(55); ct.set_emission_v(200); ct.enable_emission(True)
try:
    with ct.lease(note="emission ramp F1"):
        r = ct.emission_ramp(1, from_ma=1500, to_ma=2800)
    print(r)
finally:
    ct.enable_emission(False)
```

Each shot reports the heating current **at the instant it fired**. `span_ma` /
`gap_max_ma` say what the ramp actually covered.

### Emission vs heating — precise: emission_vs_heating() + fit_richardson()

🔴 **ACTIVE for tens of seconds** (~43 s for the four points below).

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

ct.set_emission_i(55); ct.set_emission_v(200); ct.enable_emission(True)
try:
    with ct.lease(note="emission curve F1"):
        r = ct.emission_vs_heating(1, start_ma=2500, max_ma=2800, step_ma=100,
                                   save_as="emission_curve")
    print(r)
    print(ct.fit_richardson(r))
finally:
    ct.enable_emission(False)
```

**(real)**, F1:

```
    [0] commanded_ma=2500  usable=True  n_used=3  n_fired=3  n_cold=0
        emission    emission_ma=2.621  emission_mams=2.6114  pedestal_ma=1.951
        heating     heat_mA=2469  heat_target_mA=2500  settled_ma=2472
    [1] commanded_ma=2600  usable=True  n_used=3  n_fired=3  n_cold=0
        emission    emission_ma=4.754  emission_mams=4.7592  pedestal_ma=1.951
        heating     heat_mA=2568  heat_target_mA=2600  settled_ma=2584
```

- The x-axis is `heat_mA`, the firmware's snapshot at each pulse — not the
  commanded value. Shots more than 20 % under target are dropped (`n_cold`);
  shots whose path did not conduct are dropped too (`n_not_conducted`).
- `fit_richardson()`: read `trustworthy` and `warnings` first. With a narrow
  heating range it says the lead resistance is not determined (it did here) —
  widen the range before quoting a work function.

---

## 7. Schedule checks

🟠 A complete, safe run of the path: a one-shot plan with **no heating
steps**, downloaded and verified (nothing fires), then one **cold** shot
(filament at SLEEP, HV off — a dry run of the switching) and its records.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

plan = ct.build_scan_plan([{"filament": 1, "trigger": 0}], no_heat=[1])
print(ct.download(plan))
print(ct.verify_schedule(plan))       # counts + CRC read back from every controller

cursor = ct.pulse_cursor()
with ct.lease(note="one cold shot"):
    ct.stop_one(1, verify=True)
    ct.sleep_one(1, verify=True)      # iso rail on, no heating
    r = ct.fire_single_pulse(1, trigger="sim", measure=True)
    ct.stop_one(1, verify=True)
print(r)
print(ct.shv_pulse_log())
print(ct.scan_report(since=cursor, plan=plan))
```

- `verify_schedule(plan)` after `download(plan)`, before arming, catches a
  partial or corrupted transfer before anything fires. A timed-out read is
  retried; a real mismatch never is.
- `print(r)` / `print(ct.shv_pulse_log())` give one line per pulse: when it
  fired, the filament, the width, the **heating current at that instant**
  (measured / target / diff), the emission, and flags (`ON-MISMATCH`,
  `STUCK-ON`, `NO-CURRENT`). **(real)**, from a shot at ACTIVE:

  ```
    pulses: [1]  (heat = RP2350 snapshot at the instant each pulse fired)
      #  fil  t_on ms  width us  heat mA  target  diff  emission mA  mA*ms  flags
      0    7      0.0      6000     2569    2600   -31        3.697  22.23  -
  ```
- `scan_report()` puts what fired, the run's counters and what the STM32
  measured side by side; `fired_cold` lists pulses below their heating setpoint.

---

## 8. USB console

The RP2350's USB serial console has a few commands the API does not wrap.

```bash
python3 -m serial.tools.miniterm /dev/cu.usbmodemXXXX 115200    # Windows: COMx
```

**Make sure it is the controller you think it is** — two RP2350s can be on USB
at once and the port names move whenever one is replugged: SLEEP one filament
of that controller through the backend and check which chip's `ccstat` shows it.

| Command | What | API equivalent |
|---|---|---|
| `health` | lost / dark + the power job's internals | `board_health()` |
| `i2cstat` / `i2cstat clear` | bus counters | `i2c_stats()` |
| `pinreport` / `pinprobe` | GPIO health | `pin_report()` / `pin_probe()` |
| `ccstat` | per-board power state, CC mode, V/I | — |
| `safecheck <ch> <bit>` | why a board is refused for firing | — |
| `i2creinit <ch>` | rebuild one channel's I²C state machine | — |
| `bootsel` | reboot into the UF2 bootloader | — |

Avoid `tps 4500`, `scan` and `test` on a live rig: they energise outputs.

---

## 9. Symptom → test

| Symptom | Run | Then |
|---|---|---|
| A whole channel vanished from the GUI | `board_health()` | DARK → `i2c_stats()`: timeouts = bus; NAK streak only = cable/supply |
| One board absent while on | `board_health()` | LOST: being probed and restored; check its cable |
| Commands "did not land" on some boards | `i2c_stats(clear=True)`, repeat, `i2c_stats()` | NAKs under load = marginal bus |
| "MOSFET read-back mismatch" (ON / OFF) on pulses | `hv_switch_test()` | dead / stuck_on / inconclusive per switch |
| Every switch on a controller dead | `pin_report()`, `pin_probe()` | a pin that will not follow = RP2350 or its line |
| Emission ~0 on one filament | `mosfet_sweep([f])` | dead = the path; pass = look at the filament |
| Schedule fired but data looks off | `shv_pulse_log()`, `scan_report()` | heating at each pulse, fired_cold, counters |

---

## 10. Known issues

Open as of 2026-09-25; each is a measurement or test limitation, reported
by the code rather than hidden:

- **Negative pulse currents are never real.** Two sources:
  1. *Fixed:* a pulse whose switch did not close used to report
     `emission_ma` = 0 − the calculated diode current (−1.95 mA at 200 V). It now
     reports `path_conducted: False` and no emission (`NO-CURRENT` in the table).
  2. *Not fixed yet:* the **first filament fired on each channel** (CHx.1) can
     saturate the current front end with a large edge spike; the plateau then
     reads the ADC floor and the net current comes out ≈ −1.5 mA (F0 above).
     The MOSFET sweep calls such a filament `dead` — treat a CHx.1 `dead` with
     negative points as **unmeasured**, not as a failed MOSFET.
- **R₀ sweep** does not fit on this bench with its defaults (the current does
  not move enough; the filament is not in thermal equilibrium per step).
- **Emission rail at 30 mA** stops near 65 V; use ≤ 60 V there, 55 mA at 200 V.
- **Focus leak scan (GUI test 3)** — rewritten 2026-09-28: no heating
  (filaments at SLEEP), emission ON at −30 V with a 20 mA limit, focus OFF.
  Each filament's grid MOSFET is closed in turn and the focus voltage read; a
  leak pulls focus up to about the emission voltage. The focus reading at rest
  is not 0 V, so it is judged against the focus baseline (every switch open,
  read before and after the scan): leak when a filament moves focus ≥ 80 % of
  the way to the emission voltage. A baseline that does not come back is
  reported as "results unreliable". Refuses to start with emission or focus on.
  Not yet run on hardware.
