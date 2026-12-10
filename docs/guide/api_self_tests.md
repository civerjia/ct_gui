# API reference — self-tests, diagnostics and test flows

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Board self-test and I²C diagnostics

**`firmware_selftest(controller=None, expect_vcap_mv=9500, expect_slew=None)`**
— check every connected RP2350 **over the bridge, no USB**, read-only and safe
at any time (nothing energised, nothing fired). Needs RP2350 firmware 98086b2+
for the boot part (`GET_BOOT_INFO`, 0x64); on older firmware or an older
backend that check is reported as not judged (`ok` None), not as a failure.

| check | passes when |
|---|---|
| `boot` | no failed boots before this one, no hardfault recorded, this boot stable (else: how far it got) |
| `firmware` | every controller runs the same git build, none built from uncommitted code |
| `vcap` | the output-voltage cap in force is `expect_vcap_mv` |
| `slew` | the slew rates in force are `expect_slew` (default `SLEW_DEFAULTS`) |
| `pulse_log` | pulse records are 20 bytes (heating voltage recorded); only judged when the log has records |

```python
r = ct.firmware_selftest()
r["ok"], r["problems"]           # e.g. ["P2 boot: 2 failed boot(s) before this one ..."]
ct.firmware_info()["controllers"]["1"]   # git, failed_boots, prev_stage, stage, fault_pc, uptime_s
```

For a bench board on USB, `tools/fw_selftest.py` in the firmware repo runs
the same checks on the console and can also fire `shvtest` and do a BOOTSEL
round trip.

"Is the hardware wired up and answering" — a different question from "is the
filament good". All return `{controller: {...}}` keyed 1/2, covering only
CONNECTED controllers.

| method | what it reads |
|---|---|
| `chip_health()` | presence scan — which chips answer |
| `diagnosis()` | per board+chip: **op / reg / addr / missing** |
| `read_tca9554()` | expander register dump + the per-read ACK flag `ok` |
| `self_test()` | TCA9554 toggle test — **drives pins** |
| `read_board_faults()` | per-filament TPS fault / HV-overcurrent, `None` when the validity twin says the read failed |

**`diagnosis()` is the one that earns its keep.** `chip_health()` only checks
the address ACK, so it happily reports `mux: 16, iso_io: 16` for a board where
nothing works. `addr` means the chip ACKs its address and will not talk
registers.

> ⚠️ **Three things in a `diagnosis()` dump that look like faults and are not.**
> Each of these was read as a fault on this bench before being run down:
>
> | reads | why it is normal |
> |---|---|
> | `hv_io_state` never better than `addr`, on **every** channel | the HV-current expander (0x23) is **not fitted** — these are 3-chip boards. The firmware's own `scan` says so: `hv=not fitted (3-chip board; 0x23 removed)`. Nothing to diagnose |
> | `tps_state` / `ina_state` = `addr` on a populated, healthy channel | those chips sit behind the isolated 12 V rail. With the filaments at STOP the rail is off, so they answer their address and nothing else. Energise before reading anything into it |
> | `tps_state` / `ina_state` = `op` — ever | impossible by construction: their operational-register writes have side effects, so the firmware leaves the `op` masks at 0 for both. `reg` is their ceiling |
>
> A board-wide `addr` **can** mean the control cable is unplugged — that cost a
> working RP2350 a near-replacement here before the distinction was read
> correctly — but check the three rows above first.

> ⚠️ **`diagnosis()` cannot tell a wedged bus from a silent device**, and the
> difference decides where to look. The RP2350's own counters can, and are
> reachable over its USB serial with `i2cstat`:
>
> - `timeouts` / `recoveries` / `busClears` / `sdaStuck` climbing → the **bus**
>   wedged; a slave was holding SDA
> - `nacks` climbing with `timeouts` flat → the bus is fine and the **devices**
>   are not answering, e.g. they have no ISO power
>
> Measured here: a channel whose whole board set read `missing` had
> `timeouts=0 recoveries=0 sdaStuck=0` with only NACKs — so nothing was ever
> stuck, and an hour spent on the I²C driver would have been an hour wasted.
> `i2cstat clear` zeroes them, which is what makes a single-operation
> before/after possible. There is no Python wrapper for this yet.

> ⚠️ **`read_tca9554()`'s values are only meaningful where `ok` says so.**
> `ok` is a 4-bit mask of which reads ACKed — bit0 config(0x03), bit1
> input(0x00), bit2 output(0x01), bit3 polarity(0x02) — and a register that did
> not answer comes back as **0**, which is a perfectly legal register value. A
> chip reading `config=0 input=0 output=0 polarity=0 ok=0` has told you
> nothing; the same four zeros with `ok=15` is a real, all-zero chip. Always
> gate on `ok` before reading a value, and `ok=15` is the only fully trusted
> row.
>
> The partial values matter too: `ok=1` means the FIRST read of the burst
> landed and the rest did not, which is a different fault from `ok=0`. On this
> bench that exact pattern — first transaction answered, everything after it
> silent until the bus went idle — was the whole signature of a bad channel,
> and it is invisible unless the mask is read.

`self_test()` is the only one that is not read-only. The backend refuses it on
a controller running a schedule and says so in `selftest_error` rather than
disarming for you.

### Reading a result

Every call returns a **`Result`** — a `dict` subclass. Nothing about the data
changes (`r["ok"]`, `r.get()`, `json.dumps(r)`, `**r`, `isinstance(r, dict)` all
work as before); only `repr()` differs, which is what a REPL and a bare
`print()` use.

**Everything is shown.** Nothing is folded away, summarised or truncated — you
cannot know in advance which field turns out to matter, and a formatter that
decides for you is one that will eventually hide the fault you were looking
for. What changes is the *shape*. **There are no separate print or format
functions: print the result.**

- **One field per line, nested structures indented.** The verdict leads (`ok`,
  `error`, `verdict`, …), then everything else in the order it was built.
- **Records in a list are grouped, one labelled line per group.** A pulse event
  has ~35 fields; as one wrapped run, the answer sat among raw ADC counts.
  Pulse events and pulse-log rows are grouped as `emission` / `net` /
  `absolute` / `counts` / `checks` / `verify` / `heating`; emission-curve and
  fit points as `emission` / `net` / `heating` / `resistance` / `temperature`.
  A field in no group goes on the last line, `other` — nothing is dropped. A
  record only gets grouped when most of its fields belong to a group and it
  has at least 6 fields; otherwise it prints as one wrapped row.
- **A dict of small records prints as a table**, one row per key, the verdict
  first — `mosfet_test`'s `results`, the per-controller readbacks of the
  rig-wide calls. Two controllers' values line up one above the other.
- **Lists of sentences** (`problems`, `warnings`) print one per line with a
  `-`, since the sentences have commas of their own.

```
Result(ok)
  filament: 8
  points: [1 items]
    [0] commanded_ma=2300  usable=True  n_used=2  n_fired=2  n_cold=0
        emission    emission_ma=0.703  pedestal_ma=1.973
        net         net_ma=2.676  net_ma_sd=0.042  charge_mams=2.6677
        heating     heat_mA=2272  heat_target_mA=2300  settled_ma=2275
                    heat_unavailable=None
        resistance  r_total_ohm=2.7868  r_drift_frac=0.02717  bus_mV=6326
                    vi_current_mA=2270
```

```
Result(FAILED)
  results:
    50: verdict=pass  measured_ma=1.0177  expected_ma=0.9818  ratio=1.037
        shots=3  note=None
    59: verdict=dead  measured_ma=-0.0417  expected_ma=0.9818  ratio=-0.042
        shots=3  note=None
  problems: [1 items]
    - filament 59: dead — -0.042 mA against 0.982 mA expected — the MOSFET is
      not conducting
```

Lines wrap on `k=v` boundaries, and inside a pair when one field is wider than
the line on its own. **Paths and URLs are never broken** — a wrapped path
cannot be copied, which is worse than a long line. `dict(r)` or `r.raw()` gives
the plain dict.

**`tests/test_result_repr.py`** checks this against every structure the client
actually produces — recorded runs from `calibration/`, live read-only calls
(`--live`), and synthetic edge cases: empty dicts, dicts with no `ok` key, deep
nesting, 96-element arrays, unicode, and a fire result carrying `hv_stuck_on`.
The invariant it enforces is that **every top-level key appears in the output**,
plus a bounded line length so "print everything" is not satisfied by dumping the
dict. 73/73 (with `--live`) at the time of writing.

### HV grid MOSFET test — does the switch actually conduct?

**`mosfet_test(filaments=None, emission_v=100.0, limit_ma=5.0, width_us=1000, pulses=3, ...)`**
— Fires a real HV pulse per filament with every filament **cold**, and measures
the current.

Cold is what makes it a MOSFET test rather than an emission test: with no
thermionic current the only path is the sub-board's two diodes in series with
its 100 kΩ resistor, so

```
I = (|V| − Vf₁ − Vf₂) / R = (100 − 0.82 − 2) / 100 kΩ = 0.972 mA at 100 V
```

Seeing that current means the device conducted. Near zero means it did not.

> ⚠️ **The filaments go to SLEEP, not STOP, and that is not a preference.** At
> STOP the board's isolated 12 V rail is off, so `ShvArm` **skips** the filament
> as unsafe — the envelope still fires for the counted trigger and the detector
> still records a shot. A STOPped filament would therefore read ~0 mA and be
> reported as a **dead MOSFET when nothing was ever tried**. SLEEP raises the
> rail without any heating current.

This **complements** `hv_switch_test()` rather than replacing it. That one reads
the 74HC165 sense back and proves the *control path* reached the gate — which a
dead MOSFET also passes. A disagreement between the two is the informative
result: switch bit set, no current, is a failed device.

Three verdicts, for the same reason the toggle test has three — a reading that
is neither the expected current nor zero is not a pass and not a failure:

| verdict | meaning |
|---|---|
| `pass` | within `tolerance_frac` (default 35%) of expected |
| `dead` | below 30% of expected — not conducting |
| `inconclusive` | in between, or no pulse was measured at all |

The tolerance is wide on purpose: a diode's Vf moves with temperature and with
the current through it, and at ~1 mA neither drop is the datasheet number. The
question is "does it conduct at all", not "is the resistor 1% tolerance".

`expected_ma` is computed from the rail voltage **actually read back**, not the
one that was asked for — a rail sitting 15 V low would otherwise make every good
MOSFET look 15% weak.

> **Already confirmed on this bench.** What the emission work called a
> non-emission "pedestal" turns out to match this diode path to within 3% at
> four voltages — measured 0.488 / 1.004 / 1.533 / 1.979 mA at 50 / 100 / 150 /
> 200 V against 0.472 / 0.972 / 1.472 / 1.972 expected. That current was the HV
> grid MOSFET conducting all along. It is still correctly subtracted from an
> emission curve (it is not thermionic), and now its identity is known.

### HV switch toggle test

**`hv_switch_test(controller=1, channel_mask=None)`** — force every HV grid
switch ON, read the 165 sense back twice, restore OFF. Tests the **switch**,
not emission; run with the HV voltage at 0. `channel_mask` takes `None` (all
8), a bitmask (`0b11` = CH1+CH2), or a list (`[0, 1]`).

Three outcomes, not two — a switch that reads back inconsistently is neither a
pass nor a failure, and collapsing it either way loses the one thing worth
knowing:

| verdict | meaning |
|---|---|
| `pass` | both reads returned 1 |
| `dead` | both reads returned 0 |
| `inconclusive` | the reads disagreed, or one never arrived |

Retries follow the same rule: a transport timeout or a busy mailbox is retried,
**`VERIFY_FAIL` never is** — retrying the failure the test exists to find would
turn a dead switch into a passing one. Every bit is restored OFF whatever the
reads said, and `restored_off` is reported as a count rather than assumed.

That third verdict paid for itself immediately: a wrong endpoint in the first
draft made all 8 switches come back `inconclusive` with `restored_off 0/8` on a
bench whose switches were fine. With only pass/fail, a tooling bug would have
read as 8 dead switches.

### Test & measurement flows

Ports of the GUI's "Calibration & Test" tab, runnable from a script instead of
a browser tab that has to stay open. Only the two flows that need nothing but
the INA219 exist so far — the other four need the DS3502s and ADS1115, which
are not fitted on the lab board, so they could be written but not verified.

**`measure_filament_resistance(filaments=None, settle_s=, short_ohm=, open_ma=,
cool_s=, progress=)`** — STANDBY every filament, settle, read one V+I pair
each, report `R = V/I` with a short/open verdict. The quick go/no-go screen.

**`sweep_filament_impedance(filaments=None, start_mv=, end_mv=, step_mv=,
dwell_s=, short_ohm=, cool_s=, hysteresis_tol=, save=, progress=)`** — per
filament, step the voltage up in VOLTAGE mode, dwell at each step, and fit the
V-I curve to `R(I) = a·I² + R₀`. Slow; saves curves and fits to the backend's
`calibration/` directory.

Both run inside `energised()`, so every filament is STOPped on the way out —
including on an exception or Ctrl-C.

#### Resistance is meaningless without a temperature

A filament that ran recently is still hot, and hot tungsten reads a much higher
resistance than cold. `R₀` is the fit's extrapolation to zero dissipated power,
so it is the room-temperature resistance only if the sweep both **starts** at
ambient and **stays in equilibrium** at every step. Neither condition shows up
in the fit — both just move R₀. Measured on this bench's dummy load, three runs
that all reported `verdict: ok`:

| start | dwell | R₀ | return-point drift | residual |
|---|---|---|---|---|
| 60 s off | 1.5 s | 0.192 Ω | **+51.1%** | 18.3% |
| straight after the previous sweep | 1.5 s | 0.473 Ω | **+16.8%** | 3.5% |
| 90 s off | 6.0 s | 0.481 Ω | +4.8% | 4.9% |

**R₀ swung 2.5× across runs that all succeeded**, and both variables do it:

- *Start temperature.* Rows 1 and 2 differ only in that — 0.192 vs 0.473 Ω.
- *Dwell too short.* Rows 1 and 3 both start cold. At 1.5 s the filament lags
  the voltage, so the low-current points read colder than equilibrium and the
  extrapolation is pulled **down** — toward a false SHORT. Row 3's 4.9%
  residual says the `a·I²+R₀` model fits once each point has settled; row 1's
  18.3% says it does not, and its R₀ is an artifact.

The only outputs that separate the trustworthy run from the other two are the
drift and the residual — R₀ alone looks equally authoritative in all three.
Which is the practical procedure: **raise `dwell_s` until the drift falls
inside tolerance**, then trust R₀. Two independent guards:

- **`cool_s`** — de-energise and wait this long first, crediting time already
  served (`cool_down()` does it standalone). There is deliberately **no default
  value** anywhere: the right number is the thermal time constant of the real
  filament in its vacuum envelope, which cannot be inferred from a bench dummy
  load. Establishes the start condition; reported under `"thermal"`.
- **The return point** — always taken. After the last step the sweep goes back
  to `start_mv` and re-measures. Same temperature as it opened ⇒ same R. This
  *tests* the premise instead of assuming it, and needs no prior knowledge of
  the filament, so it works on any rig. Drift past `hysteresis_tol` (default 5%)
  marks R₀ not-cold.

Per filament: `r0_is_cold` is `True` / `False` / `None` (unverified) with a
`cold_note`; run-level `r0_not_cold` lists every filament whose R₀ fitted but
is not a cold resistance. A not-cold R₀ is still returned — it is a real
measurement at an unknown temperature — but it is never labelled as cold, and
`r0_is_cold` is saved into the calibration file next to R₀.

`measure_filament_resistance()`'s R is **never** a cold resistance: 0.8 V into a
real filament is ~0.7 W, so it is heating throughout the settle. That is fine
for a short/open screen, where the thresholds are orders of magnitude from the
drift, but do not record it as a filament's cold resistance.

**`thermal_history(filaments=None)`** — how long each filament has been
de-energised, from the backend (which outlives any one script, so it remembers
what the *previous* script left hot). A filament missing from the result is
**unknown, not cold** — a fresh backend or a controller reconnect erases the
history. Needs backend `/api/thermal-history`; against an older backend the
flows report the precondition as unverifiable rather than failing or, worse,
assuming it held.

#### Where these deliberately differ from the GUI

Three of `fitR0()`'s outputs are unresolved fits wearing a number, and all
three feed a `R₀ < short_ohm` comparison, so each one is a potential false
SHORT:

1. **Singular fit** (every point at the same current — an empty board pinned at
   the voltage floor). GUI: `{R0: 0, a: 0}`. Here: `R0_ohm: None`.
2. **Ill-conditioned fit.** Over a narrow current range `I` and `I³` are nearly
   the same shape and the split between R₀ and `a` is not identifiable; R₀
   usually lands negative, which trips the GUI's `R0 < 0` branch and pins it to
   exactly 0. Observed on this bench: a load holding 0.99–1.11 A across an
   0.88–1.46 V sweep, R = 0.89–1.31 Ω throughout, fitted as R₀ = 0 Ω →
   reported SHORT. `collinearity` (0 … 1) was 0.9916 there vs ~0.85 for sweeps
   that fit properly, so the threshold sits between them at 0.95.
3. **Pinned R₀ = 0** from the surviving `R₀ < 0` branch is kept but flagged
   `r0_pinned`, and never called a short.

`fit_cold_resistance()` always returns a dict and never a bare number — R₀ is
`None` whenever it could not be resolved, with `reason` saying which way. Where
both resolve, it is bit-for-bit identical to the JS (verified across eight
curves, including the `R₀ < 0` branch). It also reports `rms_residual_frac`, how
well the model actually describes the load — reported, not gated on, since
calibrating a threshold needs a population of real filaments.

`tps_fault` is read with its `tps_fault_valid` twin: unreadable becomes `None`,
not "no fault". The GUI's test 1 reads the raw bit, which silently turns every
unreadable board into a passing one.
