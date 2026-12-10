# API reference — emission current

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Emission: two functions, two jobs

They are not interchangeable. Pick by what the answer has to survive.

| | `emission_vs_heating()` | `emission_ramp()` |
|---|---|---|
| **for** | the precise measurement | quick verification |
| time at firing current | 45–96 s | **~6 s** |
| how | steps setpoints, measures V+I *with* the shots | one ramp, nothing settles |
| temperature | **yes** — every point has a resistance | **no** — no live V during a run |
| feeds `fit_richardson()` | yes | no (declines: `r_total_ohm` is `None`) |
| the curve it returns | as close to steady as the hardware allows | **dynamic** — see thermal lag |

Use the ramp to ask *is this filament emitting, and roughly how much* — across
a rig, or after a change. Use the stepped one when the number has to stand up.

### Emission current vs heating current

**`emission_vs_heating(filament, start_ma=2500, max_ma=2800, step_ma=100, width_us=1000, pulses_per_point=3, idle_ma=1500, end_state="stop", ...)`**
— How much a filament emits depends on how hot it is, so the curve that matters
is net emission current against **heating** current. Pre-heats through the
ladder, walks ACTIVE from `start_ma` up to `max_ma`, fires and measures
`pulses_per_point` shots at each step, and leaves the filament in `end_state`.

```python
ct.set_emission_v(200); ct.set_focus_v(350); ct.enable_emission(True)
r = ct.emission_vs_heating(8, save_as="emission_vs_heating")
print(r)
```

```
Result(ok)
  filament: 8
  points: [2 items]
    [0] commanded_ma=2300  settled_ma=2275  heat_mA=2272  heat_target_mA=2300
        heat_unavailable=None  bus_mV=6326  vi_current_mA=2270
        r_total_ohm=2.7868  r_drift_frac=0.02717  net_ma=2.676
        net_ma_sd=0.042  charge_mams=2.6677  pedestal_ma=1.973
        emission_ma=0.703  n_used=2  n_fired=2  n_cold=0  usable=True
        note=resistance moved +2.7% across this point's own shots — it is
            still heating, so its temperature is a mean over a moving target
    [1] commanded_ma=2350  settled_ma=2325  heat_mA=2321.5
        heat_target_mA=2350  heat_unavailable=None  bus_mV=6778
        vi_current_mA=2327.5  r_total_ohm=2.91201  r_drift_frac=0.0201
        net_ma=2.969  net_ma_sd=0  charge_mams=2.9824  pedestal_ma=1.973
        emission_ma=0.996  n_used=2  n_fired=2  n_cold=0  usable=True
        note=resistance moved +2.0% across this point's own shots — it is
            still heating, so its temperature is a mean over a moving target
      ...
```

> ⚠️ **The x-axis is `heat_mA`, not `commanded_ma`.** Each point carries three
> heating numbers and they are not interchangeable:
>
> | field | what it is |
> |---|---|
> | `commanded_ma` | what ACTIVE was *told* to hold. A label, not a measurement |
> | `settled_ma` | what the CC loop reported after settling — one host poll, before the shots |
> | `heat_mA` | the mean of the **firmware's per-pulse snapshots**: the filament's current at the *instant* each pulse fired |
>
> `heat_mA` is the only one of the three the host could not have produced
> itself. The CC loop settles *near*, not at, its target, and a shot that lands
> during the ramp sits at a current no later poll can recover — the ACTIVE
> window is a few triggers wide and sampling it hard enough to align perturbs
> the ramp being sampled. It comes from the RP2350's pulse log (`heat_meas_mA`);
> see [`scan_report()`](api_scan_view_timing.md#scan-report)'s `heating_at_pulse`.
>
> When the firmware supplies no snapshot, `heat_mA` is **`None`** with a
> `heat_unavailable` reason and the point is kept as `usable: False` — it does
> **not** fall back to `commanded_ma`. A curve whose x-axis silently mixes
> "measured" with "asked for" is worse than one with a gap in it.

> ⚠️ **Pulses that fired cold are dropped, not averaged.** A shot whose snapshot
> is more than 20% below the point's target landed before the filament got
> there, and its emission is not comparable with the rest. Those are recorded
> individually with `cold: True`, excluded from the point's mean, and counted in
> `n_cold`.

> ⚠️ **HV must already be on.** This does not touch the HV rails. It checks
> `hv_status()` before heating anything and **refuses** if emission is off —
> because the alternative is a complete, plausible-looking curve of zeros that
> looks exactly like a filament that does not emit.

**Safety.** The ladder is walked in full (STOP→SLEEP→STANDBY→IDLE→ACTIVE), the
sweep only ever steps **up**, `max_ma` is a hard ceiling (a `step_ma` that would
overshoot simply is not taken), ACTIVE is held only as long as the shots need,
and `active_s` in the result reports how long that actually was. `end_state`
accepts `stop` (default) / `sleep` / `standby` / `idle` — **not** `ACTIVE`: the
point of an end state is that the filament is no longer at firing current when
the call returns. The teardown runs on an exception and on Ctrl-C.

A point that fails to reach its current is **not** fatal — a filament that
cannot hold 2800 mA may well have held 2500, and those points are real. Only a
`ladder_blocked` / dead refusal stops the sweep, because the next point is
higher and will not get through either.

**`save_emission_curves(name, results, params=None)`** — Write one or more
`emission_vs_heating()` results (as `{filament: result}`) to the backend's
`calibration/` directory: one JSON with everything including the per-shot
detail, and one flat CSV of the points covering every filament. Built to take a
whole sweep at once rather than one file per filament — the interesting
comparison is *between* filaments. `emission_vs_heating(save_as=...)` calls it
for a single curve. A failed save does not fail the measurement; it is reported
under the result's `saved` key.


### The fast way — one ramp, no settling

**`emission_ramp(filament, from_ma=1500, to_ma=2800, num_pulses=30, pulse_interval_ms=100, ...)`**
— The whole curve in one ramp. The schedule is armed first, the ACTIVE command
is issued in the gap between arming and triggering (`fire_single_pulse`'s
`on_armed` hook), and the train fires straight through the CC loop's ramp. Each
shot lands at whatever current the filament was passing through, and the
firmware's per-pulse snapshot says which — so the x axis comes out of the log
instead of out of a setpoint that was waited for.

| | time at ACTIVE | points |
|---|---|---|
| `emission_vs_heating()`, settle 1.0 s | 95.6 s | 15 |
| `emission_vs_heating()`, bracketed, settle 0.3 s | 45.5 s | 11 |
| **`emission_ramp()`** | **5.75 s** | 30 |

Waiting was never what made the stepped version right — measuring the pair
*together* was. And waiting does not reach equilibrium anyway: at a fixed
2400 mA the CC loop reports settled in 2.6 s while the filament keeps warming
for tens of seconds (R +12.7%, emission +17% between 8 s and 33 s). Every
"settled" point was on a transient too, just a slower one.

> ⚠️ **No temperature.** A live INA219 read is I2C and the backend refuses it
> while a schedule is firing; the cached CC read carries current only. So this
> gives emission against heating **current** — the curve — but not the
> Richardson reduction, which needs R. Points come back with
> `r_total_ohm: None` rather than a resistance borrowed from a neighbour, and
> `fit_richardson()` declines them. Use `emission_vs_heating()` when
> temperature is the point.

**`problems` vs `notes`.** `problems` means the run is invalid — no events, an
unpairable log, an ACTIVE command that never landed — and clears `ok`. `notes`
describes what a ramp inherently *is*: thermal lag, shots bunching at the
destination, partial coverage. Those are properties of measuring on a
transient, not faults, and they leave `ok` True. Filing them as problems made a
perfectly good quick check report `ok: False`, which teaches a reader to ignore
the field on the one function whose whole job is to be run often.

> ⚠️ **It is a DYNAMIC curve.** The current arrives before the temperature
> does, so emission at a given heating current is not a function of that
> current alone. The run measures this on itself: wherever two shots fired at
> the same current at different times, it compares them. Bench, 20 shots over a
> 1500→2800 mA ramp — two shots 4.4 s apart at 2768 and 2780 mA read **10.03
> and 13.54 mA, +35%**. Reported, not corrected: there is no correction, and
> how far a ramp sits below the settled curve depends on the slew rate.

**Match the train to the ramp, not the other way round.** Firing faster adds no
resolution once the ramp is over — every extra shot lands at the destination.
Measured: 20 shots at 400 ms spanned 8 s against a ~2.8 s ramp, so 7 covered it
and 13 piled up at the top with a 222 mA hole in the middle (flagged). The knob
for resolution is the **slew rate** (`set_slew_rates()`), not the pulse rate.
`span_ma` and `gap_max_ma` report what was actually covered, so a ramp that
finished early reads as a hole rather than as a curve with an invented middle.

**`fire_single_pulse(..., on_armed=callable)`** — runs after arming, one
instant before the trigger. The only place a caller can start something that
must be *concurrent* with the firing. An exception from it disarms and fires
nothing. Through the remote client (the default) the call itself runs in the
backend and `on_armed` is called back in your script, in the calling thread —
so the fire uses the backend's code, not the copy your program loaded at start.

### The grid's own diode current — subtract it, by formula

A fired pulse's net current is **not** emission. The same MOSFET that gates the
emission also puts the sub-board's two diodes and its 100 kΩ resistor across the
rail for the duration of the pulse, so every shot carries

```
I_diode = (|V| − Vf₁ − Vf₂) / R = (|V| − 2.82) / 100 kΩ
        = 0.972 mA at 100 V,  1.982 mA at 200 V
```

on top of whatever the filament emitted. At the cold end of a curve that is the
*entire* signal: between 1500 and 2100 mA of heating, net sat at 2.0 mA while
the filament crossed several hundred K.

**`diode_path_ma(emission_v=None, ...)`** computes it. `emission_v=None` reads
the rail **live** — the voltage actually there, not the one commanded, since a
rail sitting low would under-subtract by exactly its error. `ma` is `None` when
the rail cannot be read, never `0.0`, which would silently mean "nothing to
subtract".

It is applied automatically:

- **`pulse_events_ma()`** gives every event `diode_ma` and `emission_ma`
  (= `plateau_net_ma − diode_ma`), and `emission_mams` for the charge
  (= `integral_mams − diode_ma × on_us/1000`); printed, they sit on their own
  `emission` line, apart from the `net` values that still contain the diode
  path.
- **`emission_vs_heating()` / `emission_ramp()`** default `pedestal_ma=None` to
  this formula. `"measure"` fires at a cold filament and measures it instead (a
  minute and four extra firings), a float overrides, `0.0` subtracts nothing.
  `pedestal["source"]` records which was used.

> **The formula and the measurement agree.** Measured 0.488 / 1.004 / 1.533 /
> 1.979 mA at 50 / 100 / 150 / 200 V against 0.472 / 0.972 / 1.472 / 1.972
> computed — mean ratio 1.028. Replaying a real −201 V sweep, the formula gives
> 1.982 mA where the measurement that day gave 2.035: a **constant 0.053 mA
> offset**, 0.6% at the hot end of the curve and visible only at the cold end.
> The formula is the default because it is free, deterministic, and cannot be
> contaminated by a filament that was already emitting when it was measured.

### mAms cut — end a pulse at a set charge (v3)

The master's STM32 sums each pulse's net emission charge as it happens — the
same Σ(sample − background) that `pulse_events_ma()` reports as
`integral_mams` — and once it reaches the set value it raises its CUT line
(PA2 → U23 → the RP2350's GP46). The RP2350 takes /OE high at once, which ends
the pulse; the next pulse fires normally. One cut per pulse. Needs STM32
fw_build ≥ 0x00030002 and the v3 RP2350.

```python
ct.mams_cut(0.5)            # every pulse ends at 0.5 mA*ms from now on
ct.mams_cut_status()        # {on, mams, threshold, rate_hz, ma_per_lsb, cuts, last_cut_us}
ct.mams_cut(None)           # off
ct.cut_pulse_test(200)      # wiring test, no HV: {rp2350_saw_it: True, ...}
```

- `mams` is converted with the same constants as `integral_mams`
  (`CT_PULSE_R_SENSE_OHM`, `CT_PULSE_ADC_VREF_V`, the AMC3301 gain) and the
  detector rate, so "cut at X" means X as the measurement would report it. The
  STM32 threshold is an integer: the reply's `mams` is what is really set.
- The cut stays set (on every pulse, measured or not) until changed. It lives
  in STM32 RAM, so a restart clears it — and it is put back for you: the ESP32
  re-sends it right after an STM32 reset, and the backend keeps it on disk
  (`state/mams_cut.json`) and restores it within 30 s, and before every arm,
  when both restarted. `mams_cut_status()` shows `esp32_keeps_mams`,
  `backend_keeps_mams` and `esp32_restores`.
- Arming is **refused** while a cut is set and the master's STM32 is offline or
  holds a different threshold — nothing would cut the pulses. `mams_cut(None)`
  to fire uncut.
- Works for both controllers: the master's cut reaches controller 2 as well
  (its `shv_status(2)["cuts"]` counts it).
- Delay from the charge reaching the value to the cut: up to one detector block
  (64 samples, 0.064 ms at 1 MSPS) plus a few µs. From CUT to the gate off it
  is hardware plus one RP2350 GPIO interrupt.
- A cut pulse's `integral_mams` covers rise → 200 µs after the cut, which
  collects the turn-off charge; `on_us` is still the full envelope. Measured on
  the v3 bench, 20 shots each: 100 V (~11.6 mA) cut 30 → **+0.65 mA·ms** mean
  (sd 0.19); 200 V (~22 mA) cut 100 → **+1.4** (sd 0.4). The overshoot is
  roughly 60 µs of current, so it scales with the current.
- Invalid values (`"abc"`, NaN, inf, negative) return `{ok: False, error}`.
- `shv_status()` carries the RP2350's side: `cuts` (a pulse was on) and
  `cutsLate` (a cut edge with no pulse on — what `cut_pulse_test` counts).
- `cut_pulse_test` is refused while a cut is set: `mams_cut(None)` first.

### The measured pedestal — the cross-check

**`measure_emission_pedestal(filament, heat_ma=1400, widths_us=(1000, 10000), ...)`**
— A fired pulse's net current is not all emission: heating-supply noise
contributes a floor. On this bench at −200 V it is **~2.0 mA**, and it sat under
every point of the first sweeps — between 1500 and 2100 mA of heating, net
stayed at 2.0 mA while the filament crossed several hundred K.

Left in, it dominates the cold end and bends the Richardson slope **while the
fit still looks tidy**, which is what makes it dangerous. Measured here, with
every positive point kept: r² 0.998 → 0.891 and work function 4.12 → 2.41 eV.

`emission_vs_heating()` measures and subtracts it by default, giving each point
an `emission_ma` (= `net_ma − pedestal_ma`) alongside the raw `net_ma`. Pass
`pedestal_ma=0.0` to opt out, or a float to supply your own.

> ⚠️ **It scales with the emission rail**, so it must be measured at the voltage
> the curve will use — 0.49 mA at −50 V against 1.98 mA at −200 V. The voltage
> in force is recorded in the result.

Two properties have to hold for one subtracted number to be right across a whole
sweep, and both are **checked**, not assumed:

| check | what it rules out | bench |
|---|---|---|
| `width_independent` | edge charge from the switching (would fall as 1/width) | 2.13 mA at 500 µs vs 2.01 mA at 10 ms |
| `temperature_independent` | that `heat_ma` is already emitting, so the "pedestal" contains signal | STANDBY 2.08 mA vs IDLE 1400 mA 2.02 mA |

`pedestal_ma` comes back `None` — never a plausible number with the checks
quietly failed — when the measurement does not hold together.

`emission_ma` is **not clamped at zero**: at the cold end it scatters either
side of it, which is the correct behaviour of a subtracted pedestal. Flooring it
would bias the bottom of the curve upward and bend the Arrhenius slope, the same
reason `integral` is signed.

### Richardson-Dushman — temperature and work function

**`fit_richardson(result, r_cold_ohm=0.257, r_lead_ohm=None, min_snr=5.0, ...)`**
— Fits `I = A_eff·T²·exp(−φ/kT)` to an `emission_vs_heating()` result. Two
relations over the same sweep:

- **resistance thermometry** — tungsten's resistivity is a known function of
  temperature, so `R_filament / r_cold_ohm` gives T
- **Richardson-Dushman** — `ln(I/T²)` against `1/T` is a straight line of slope
  `−φ/k`

What is measured is `R_total = V_bus/I_heat`, which is the filament **in series
with its leads**; the leads are outside the INA219's sense point and differ per
filament. `r_lead_ohm=None` scans for the value giving the straightest
Richardson line; a float pins it.

> ⚠️ **The emission curve cannot determine the lead resistance.** Measured on
> this bench: r² moves only from 0.99807 to 0.99766 across 0 → 0.30 Ω, while φ
> swings 4.12 → 3.41 eV. Shifting `R_lead` rescales every temperature in nearly
> the same way and an Arrhenius slope absorbs that, so the fit is blind to it.
> The result says so — `r_lead_plateau_ohm` is the width of the band fitting
> within 1% of the best, and `r_lead_at_edge` flags an optimum that merely ran
> into the scan limit. **Take `R_lead` from the I–V side and pin it.**

`sensitivity_to_r_lead` is the number that couples the two measurements:

```
sensitivity_to_r_lead:
  d_work_function_eV_per_ohm: -2.28      # per +0.1 ohm: -0.228 eV
  d_mean_T_K_per_ohm: -590               # per +0.1 ohm: -59 K
```

**Bench result** (filament 8, −201 V, 1 ms pulses, `r_lead_ohm=0.20`):

```
Richardson-Dushman fit · 10 points · r^2 0.99854
  work function     3.646 eV
  temperature span  297 K            T = 2038 .. 2335 K
  dropped           5 point(s) below the pedestal noise
```

`min_snr` drops points whose emission is not significantly above the pedestal
noise. A log fit treats 0.015 mA and 0.085 mA as a factor of 5.7 apart when both
are the same zero seen through noise. The default of 5 sits inside a plateau —
5 and 8 select the identical point set, while 3 admitted two points whose
residuals were 3–5× every other point's and took r² to 0.9795. Dropped points
are listed under `dropped`.

`trustworthy` is True only when **no** warning fired. Warnings cover: an
unconstrained or edge-pinned `R_lead`; a work function outside 1.5–6.0 eV
(tungsten 4.55, thoriated ~2.6, oxide ~1–2); temperatures near tungsten's 3695 K
melting point; a temperature span under 200 K; r² under 0.98; and a curve with
no pedestal correction at all.


**`tungsten_resistivity(T)` / `tungsten_temperature(ratio, t_ref_k=293)`** —
the thermometry, usable on their own. Resistivity is the Desai *et al.* (J.
Phys. Chem. Ref. Data **13**, 1069, 1984) reference fit, within ~2% of the
tabulated values over 300–3000 K; `tungsten_temperature()` inverts the ratio by
bisection and returns **`None`** outside 300–3600 K rather than a clamped edge
value — a ratio below 1 means the hot resistance came out under the cold one,
which is an input error (usually too large an `R_lead`).
