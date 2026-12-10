# Tests, self-tests and calibration — tutorial

Every hardware check and calibration the controllers offer, from Python. **Each
example is complete: copy one block into a file (or a Python prompt) and run
it.** The only line you may need to change is the backend address.

The GUI's **Calibration & Test** panel runs several of the same tests; this is
the scripted side. Outputs marked **(real)** were captured on this bench on
2026-09-25; nothing shown is invented.

**What each example does to the hardware** — read the tag before running:

| Tag | Means |
|---|---|
| 🟢 **read-only** | reads counters and caches; safe any time, even during a schedule run |
| 🟡 **drives pins / switches** | actuates pins, expanders or grid switches; **HV must be off**; takes the lease |
| 🟠 **HV on, filaments cold** | turns the emission rail on (≤ 60 V here); filaments stay at SLEEP (no heating) |
| 🔴 **heats a filament** | heats to IDLE / ACTIVE (firing current). **Only with the bench owner's go-ahead, for that filament, that current, that time.** |

Contents

- [0. Setup](#0-setup)
- [1. Which test answers which question](#1-which-test-answers-which-question)
- [2. Recommended order](#2-recommended-order)
- [3. 🟢 Read-only checks](#3-read-only-checks)
- [4. 🟡 Pins, expanders, switches (HV off)](#4-pins-expanders-switches)
- [5. 🟠 The emission path: MOSFET R_eq sweep](guide/tests_emission_calibration_and_issues.md#5-the-emission-path-mosfet-r_eq-sweep)
- [6. Calibration (🔴 heats)](guide/tests_emission_calibration_and_issues.md#6-calibration)
- [7. 🟠 Schedule checks](guide/tests_emission_calibration_and_issues.md#7-schedule-checks)
- [8. USB console](guide/tests_emission_calibration_and_issues.md#8-usb-console)
- [9. Symptom → test](guide/tests_emission_calibration_and_issues.md#9-symptom--test)
- [10. Known issues](guide/tests_emission_calibration_and_issues.md#10-known-issues)

---

## 0. Setup

```bash
pip install -r requirements.txt       # once, in the ct_gui folder
```

Every example starts with these two lines. Put **your backend's** address in
the first one — the IP the backend prints in its banner (`shared API on
http://<ip>:8770`):

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")
print(ct.status())            # both controllers "connected": True?
```

If a controller shows `connected: False` (e.g. right after the backend
restarted), connect it once — here C1 at .242 and C2 at .203:

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")
print(ct.connect(1, "192.168.8.242"))
print(ct.connect(2, "192.168.8.203"))
```

How results work, for every call below:

- **`print(r)` shows the answer.** Detail is left out and the print says so
  (`detail hidden ...`). `print(r.full())` shows every field; the call log
  (`logs/client/*.jsonl` on the machine running the script) keeps the whole
  result anyway. In code, every field is there: `r["..."]`.
- **Failures are results, not exceptions.** `r["ok"]` is False and `r["error"]`
  / `r["problems"]` say why. A test that could not measure says so
  (`unmeasured`, `inconclusive`, `None`) — never a plausible-looking 0.
- **Per controller.** Diagnostics cover every connected controller, or one with
  `controller=1` / `2`; results sit under `r["controllers"]["1"]`.
- **Anything that changes hardware takes the lease** (`with ct.lease(...)`), so
  nobody else's command lands in the middle. Reads never need it.
- Channels 7 and 8 are not used; the diagnostics look at CH1–CH6.

---

## 1. Which test answers which question

| Question | Method | Tag | Time |
|---|---|---|---|
| Is a board lost / a channel dark right now? | `board_health()` | 🟢 | ~1 s |
| Is an I²C bus wedged, or are the chips just silent? | `i2c_stats()` | 🟢 | ~1 s |
| Which chips answer on each board? | `chip_health()` | 🟢 | ~1 s |
| Does each chip answer registers, or only its address? | `diagnosis()` | 🟢 | < 1 s |
| Are the RP2350's own GPIOs healthy? | `pin_report()` | 🟢 | < 1 s |
| Do the HV-chain output pins actually move? | `pin_probe()` | 🟡 | < 1 s |
| Do the I/O expanders toggle? | `self_test()` | 🟡 | ~1 s |
| Does every HV grid switch close and open? | `hv_switch_test()` | 🟡 | ~25 s |
| Is the 165 read-back chain intact on a channel? | `read_hv_diag165()` | 🟡 | < 1 s |
| Which filaments are physically there? | `present_filaments()` | 🟡 (SLEEPs boards) | ~3 s |
| Does each emission path conduct, with the right R? | `mosfet_sweep()` | 🟠 | ~20 s per filament |
| Cold resistance R₀ of a filament | `sweep_filament_impedance()` | 🔴 (voltage sweep) | ~40 s per filament |
| Emission per heating current | `emission_ramp()` / `emission_vs_heating()` | 🔴 ACTIVE | 15 s / ~50 s |
| Did the schedule download intact? | `verify_schedule()` | 🟢 | < 1 s |
| What fired, at what heating? | `shv_pulse_log()` / `scan_report()` | 🟢 | < 1 s |

---

## 2. Recommended order

**After swapping hardware** (an RP2350, a control board, a cable) — cheapest
first; stop at the first failure. 🟡, HV off:

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.pin_report())                 # RP2350 GPIOs, read-only
with ct.lease(note="bring-up"):
    print(ct.pin_probe())              # the HV-chain pins really move
    ct.i2c_stats(clear=True)           # zero the counters: a clean window
    print(ct.diagnosis())              # every chip on every board
    print(ct.i2c_stats())              # what the diagnosis cost the buses
    print(ct.hv_switch_test(controller=1, channel_mask=0x3F))
```

**Start of the day** 🟢 (safe with anything running):

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.board_health())
print(ct.i2c_stats())
```

**Before a scan:** `board_health()`, then `mosfet_sweep()` on the filaments you
will fire, then `verify_schedule(plan)` after `download(plan)` ([section 7](guide/tests_emission_calibration_and_issues.md#7-schedule-checks)).

---

## 3. Read-only checks

🟢 Safe any time, including during a schedule run — except `pin_report()`,
which the firmware refuses (Busy) while a schedule is armed or running.

### board_health() — lost boards and dark channels

The RP2350 marks a board **LOST** when it fails ≥ 2 visits over ≥ 1 s: its
control work is suspended and it is probed on a backoff (0.25 → 5 s). When it
answers again it is brought back to the state it was **commanded** (an ACTIVE
board through a converged IDLE first). A channel whose mux stops answering is
**DARK**: only the mux is probed until it returns. Boards at STOP are never
lost — their INA is unpowered there on purpose.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

r = ct.board_health()
print(r)
for c, h in r["controllers"].items():       # one entry per connected controller
    print(f"C{c} lost: {h['lost']}  dark: {h['dark']}")
```

**(real)**:

```
Result(ok)
  controllers:
    1:
      ok: True
      lost: []
      dark: []
      channels:
        CH1: state=ok  boards_ok=8  lost=-  recovering=-  dark_for_ms=None
             times_dark=1
        CH2: state=ok  boards_ok=8  lost=-  recovering=-  dark_for_ms=None
             times_dark=0
        ...
      attention: {}
```

- `lost` — boards not answering **now**. An empty slot that was commanded on
  (a whole-controller STANDBY) sits here, and that is correct.
- `attention` — only boards with something to say (lost now, recovering, or a
  history of it).
- `times_dark` > 0 — that channel's mux dropped out and came back on its own.
  Check its control cable and supply.

### i2c_stats() — is the bus wedged, or are the chips silent?

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.i2c_stats())               # since boot / the last clear
ct.i2c_stats(clear=True)            # read, then zero: start a clean window
# ... do the thing you suspect here ...
print(ct.i2c_stats())               # exactly what it cost
```

**(real)**:

```
        CH1: timeouts=0  nacks=142  recoveries=0  bus_clears=0  sda_stuck=0
             retry_fails=0  nak_streak=1  max_nak_streak=2  last_ok_ms_ago=24
             bad_ina_reads=0  last_timeout_ms_ago=None  last_timeout_addr=None
             bus=pio
```

| Pattern | Meaning |
|---|---|
| `timeouts` / `recoveries` / `bus_clears` climbing | the **bus wedged** (a slave held SDA) |
| `sda_stuck` > 0 | SDA still low after the unwedge — **hardware** |
| `nak_streak` growing and never resetting, `timeouts` 0 | the channel's **chips stopped answering** (cable, supply) — the dark-channel signature |
| only `nacks` | normal — every probe of an empty slot is a NAK |
| `bad_ina_reads` > 0 | corrupted INA219 transfers, discarded |

### chip_health() — which chips answer

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.chip_health())
```

Not the same as `present_filaments()`: a board can answer I²C and still be
unusable as a filament.

### diagnosis() — does each chip really work?

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.diagnosis())
```

Each chip lands in **op** / **reg** / **addr** / **missing**. Three things that
look like faults and are not: `hv_io_state` never better than `addr` (that
expander is not fitted); `tps`/`ina` at `addr` with the filaments at STOP (their
isolated rail is off — SLEEP them first); `tps`/`ina` never `op` (`reg` is their
ceiling). A whole channel `missing` is a dark channel — see `i2c_stats()`.

### pin_report() — the RP2350's own GPIOs

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

print(ct.pin_report())
```

**(real)**:

```
      ok: True
      summary: 41 pins, 0 FAIL, 0 WARN
      fail: []
      warn: []
      inputs:
        MISO: input: high 50/50, 0 edges
        READY_IN: input: high 0/50, 0 edges
        SYNC_IN: input: high 0/50, 0 edges
```

**FAIL** = a driven output whose pad reads the other level (held from outside —
the 2026-09-24 GP31/SCK fault), a stuck I²C line, a wrong owner, pad isolation.
**A pass here does not clear a pin**: a driver that died at the level it is
driven to reads fine. That is what `pin_probe()` is for.

---

## 4. Pins, expanders, switches

🟡 **HV must be off.** These take the lease and are refused (Busy) while a
schedule is armed or running.

### pin_probe() — do the HV-chain pins move?

Drives SCK, MOSI, LOAD_N, CLKINH, S0–S2 high and low and times each edge, then
clocks the 165 read-back chain. The LATCH pins are never touched: **no grid
switch can move.**

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="pin probe"):
    print(ct.pin_probe())
```

**(real)**, C1 in circuit:

```
        SCK:    verdict=OK  gpio=31  rise=1 us  fall=1 us  note=None
        MOSI:   verdict=OK  gpio=25  rise=0 us  fall=0 us  note=None
        ...
      chain_165: 1111111111111111111111111111111111111111111111111111111111111111
      chain_transitions: 0
```

Every edge should be 0–2 µs; `>20000 us` = the pin never followed. The 165
clock-out reads whichever channel S0–S2 address, and with every switch off its
inputs are all equal, so **a constant stream is normal in circuit**. The real
in-circuit chain test is `read_hv_diag165()` / `hv_switch_test()`.

### self_test() — do the I/O expanders toggle?

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="expander self-test"):
    print(ct.self_test())
```

### hv_switch_test() — does every HV grid switch close and open?

**HV voltage at 0.** It really switches every grid MOSFET on and off.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="HV switch test"):
    r = ct.hv_switch_test(controller=1, channel_mask=0x3F)    # CH1-CH6
print(r)
```

**(real)**, C1:

```
Result(ok)
  pass: True
  stuck_on: []
  dead: []
  inconclusive: []
  counts:
    pass: 48
  channels: [1, 2, 3, 4, 5, 6]
  restored_off: 48/48
```

Per switch: **pass**; **dead** (never actuated); **stuck_on** (closed, would not
open — the grid stays connected, worse than dead); **inconclusive** (the two
read-backs disagreed — marginal). `r["results"]` has every switch.

### read_hv_diag165() — the 165 chain of one channel

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="165 diag"):
    print(ct.read_hv_diag165(controller=1, channel=1))       # CH2
```

Writes `test_byte` (0x55), reads it back twice, clears. `r1`/`r2` should equal
the test byte and `r0`/`r3` zero. A stable wrong value = wiring/alignment; one
that changes between `r1` and `r2` = timing/noise.

### present_filaments() — which filaments are there

SLEEPs every board to power the presence rail, re-scans, and leaves them at
SLEEP (no heating); the example puts them back to STOP.

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.218", client_id="tutorial")

with ct.lease(note="presence scan"):
    present = sorted(ct.present_filaments())
    print(present)
    print(ct.stop_all(verify=True))      # back to STOP
```

To mark everything absent as dead (**this replaces the dead mask**):
`ct.set_dead(sorted(set(range(96)) - set(ct.to_physical(present))), reason="not fitted")`.
The dead mask uses physical filament numbers, so the present list is converted first.

---

Sections 5–10 continue in [Tests and calibration — emission path, calibration, schedule checks, console, known issues](guide/tests_emission_calibration_and_issues.md).
