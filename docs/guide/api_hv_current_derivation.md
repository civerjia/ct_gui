# API reference — how each HV current number is derived

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

#### How each number is derived

The STM32's own `pulse_measurement.md` (in the STM32G431ADC repo root) is the
authoritative definition; this is the host-side summary. Envelope = samples
`R+1 … F`, where `R`/`F` are the rising/falling PA4 edges, each placed within
~1 sample of the real edge.

| field | how the STM32 computes it | background subtracted? |
|---|---|---|
| `t_us` (`rise_sample`) | `R`, sample index **since boot** | — |
| `integral` | `round(Σ x − (F−R)·Σbg/n)` using the **exact** background mean | **yes**, exact mean |
| `on_us` (`duration_samples`) | `F − R` | — |
| `peak` | `max x` over the envelope | no — raw code |
| `bg` | `floor(Σbg / n)` over the `bg_window` samples before `R` | — |
| `bg_sigma4` | `floor(4·√(n·Σbg² − (Σbg)²) / n)`; σ = value/4, **population** σ | — |
| `plateau` | `floor(mean x)` over `R+m+1 … F`, m = `plateau_margin` | no — raw code |
| `post_bg` | `floor(mean x)` over `F+g+1 … F+g+k` | no — raw code |

Because `peak`/`plateau`/`bg`/`post_bg` are **absolute raw codes**, converting
them needs the full affine map — which is what `pulse_ma()` applies. `integral`
already has the background removed, so only the slope applies, which is why
`integral_mams` and `integral_mams_sigma` use `k` alone.

`0xFFFF` is the not-measured sentinel for `peak`, `plateau` and `post_bg` — not
a valid 12-bit code, so it can never collide with a real sample. The ESP32 turns
it into `null` for all three in one place, and the Python layer converts only
non-`None` fields. `integral` has no such sentinel (`0` is one of its legitimate
values), which is why the duration test carries that one.

Parameters this client actually sends (`PULSE_CFG`, re-sent on every arm — a
reset reverts the STM32 to its own defaults, which happen to match):

| parameter | value sent | changeable from here |
|---|---|---|
| `bg_window` | 50 samples | yes — `bg_window_us` (**both** sides) |
| `bg_gap` | 200 samples | yes — `bg_gap_us` (**both** sides) |
| `plateau_margin` | 0 (plateau = whole envelope) | no — firmware constant |
| `post_bg_gap` | 200 samples | same `bg_gap_us` — not separately settable |
| `post_bg_n` | 50 samples | same `bg_window_us` — not separately settable |

Four behaviours worth knowing before you trust a number:

- **`t_us` wraps.** It is a free-running sample counter, so it rolls over every
  2³² samples — about **71.6 minutes at 1 MSPS**. Differencing two `t_us` across
  a wrap gives a large negative or nonsense gap; use `id` for ordering, and
  `recv_ms` for wall-clock.
- **A glitch on PA4 arrives as a normal-looking event.** If a rise and a fall
  land on the same sample, the STM32 commits a complete event with
  `on_us = 0`, `integral = 0`, and `peak = 0` — where that `peak` is the
  field's *initial value*, never a measurement. Converted naively, `0` counts
  becomes a confident **≈ −32 mA** and the integral a legal **`0.0`** charge.
  This client flags them `empty_envelope: True` and withholds
  `peak_ma`/`plateau_ma`/`integral_mams`; `bg` and `post_bg` are real
  measurements on these events and still convert. `on_us == 0` is the reliable
  test — and with `plateau_margin > 0` the corresponding test is
  `on_us <= margin`, still on the duration, never on `plateau`.
  Note that the STM32's `edge_rise_abandoned` / `edge_fall_ignored` counters do
  **not** count these: a rise and fall that pair up on one sample is a complete
  envelope as far as the firmware is concerned. Both counters reading zero
  therefore says nothing about whether glitch events occurred.
- **`plateau` is `None` when its range is empty** (envelope shorter than
  `plateau_margin`) on firmware carrying the `measure_flags` capability; older
  firmware reports `peak` there instead, unflagged. **Don't test
  `plateau == peak` to catch that** — a genuinely flat pulse has
  `floor(mean) == max`, so the test fires on the *cleanest* data, not the
  broken data. With the margin at 0 the empty case needs
  `duration_samples <= 0`, which a real pulse never produces.
- **The background can be stale.** The window holds the last 20 samples *before
  the rise*; if the previous pulse ended less than 20 samples earlier, it still
  contains samples from before **that** pulse. Back-to-back firing quietly
  degrades `bg`, and with it `integral` and σ.
- **Two different backgrounds are in play.** `integral` subtracts the *exact*
  mean `Σbg/n`; a hand-computed `plateau − bg` uses the *rounded* `bg`, so the
  two disagree by up to one ADC code. Prefer `integral_mams` where it matters.

> ⚠️ **`on_us` and `integral` are SAMPLE COUNTS, and the rate is not a
> constant.** The STM32's timer runs at 170 MHz ÷ an integer divider, so the
> achieved rate rarely equals the one you requested, and it can change between
> pulses — which is why each event carries its own `rate_hz`. Use that field,
> never an assumed 1 MSPS: charge and duration scale 1:1 with it, so a guessed
> rate produces a wrong answer wearing the right units.

> ⚠️ **Which fields have the background removed** — read this before quoting
> any of them as "the pulse current":
>
> | field | | |
> |---|---|---|
> | `peak` | **ABSOLUTE** — background INCLUDED | single sample (noisy) |
> | `plateau` | **ABSOLUTE** — background INCLUDED | mean over the envelope |
> | `bg` / `post_bg` | **ABSOLUTE** | the background level itself |
> | `integral` | **NET** — background ALREADY REMOVED | `Σx − (F−R)·mean_bg` |
>
> `peak` and `plateau` are measured against the ADC's own zero, **not** against
> the filament's standing emission. Bench, at 2.8 A heating: `bg` 5.78 mA,
> `plateau` 15.86 mA — the pulse contributed **10.08 mA** and the other 5.78 mA
> was already flowing before it. Quoting `plateau_ma` as the pulse current
> overstates it by the whole background, and the hotter the filament the worse
> it gets. Subtract — or let `pulse_events_ma()` do it, via `plateau_net_ma`.
> `integral`/`integral_mams` need no subtraction; doing it twice is the
> mirror-image mistake.
>
> `peak` is additionally **not a level at all** — one conversion, carrying that
> conversion's full noise. On this bench it ran 9–39 mA on five pulses whose
> `plateau` never left 15.86–16.07 mA. Use `plateau`.

`peak`/`plateau`/`bg`/`post_bg` are **raw
ADC counts**, not mA; convert with `pulse_ma()`/`pulse_events_ma()`
below, never by hand. Persist the returned `last_id` and pass it back as
`since` to get only the delta next time, and use `pulse_cursor()` to read the
cursor before a run — not a large `since`, which saturates at `2**31-1` in the
ESP32's query parsing (see the warning above).

**`get_ads1115_ref_mv()`** — The external differential circuit's LIVE
reference voltage (mV), off the ADS1115's "1.2V ref" channel. Nominally
~1.2 V, but it drifts board-to-board and with temperature — treating it
as a fixed constant is exactly what overstated measured current by ~35%
in the GUI's own history before this was fixed there. `pulse_ma()` needs
a live reading of this for an accurate conversion.

> ⚠️ **A board with no analog front end reads zero, and zero converts to about
> −32 mA.** The lab test board's STM32 is a *bare* board — no DS3502, no
> ADS1115, no AMC3301. On it `i2c_present` is `0x80` (probe valid, all four
> absent), `get_ads1115_ref_mv()` returns `None`, `adc_window` reads
> `min=0 max=0` with **zero variance**, every `peak`/`plateau`/`bg`/`post_bg`
> is 0, and `integral_mams` is `0.0` with `background_flat: True`.
>
> None of that is a fault to diagnose — **the parts are absent, not broken and
> not switched off**, and no supply will change it. Everything digital still
> works there (heating, schedules, firing, envelope widths, sentinels); only
> emission-current *magnitudes* need a populated board.

**`pulse_ma(raw, ref_mv=None)`** — Convert one raw ADC count to emission
current (mA). Formula: `V = raw*3.3/4095; Ie = 2*(V - 0.5*ref_v) /
R_sense / G_amc` (A→mA), with `R_sense=4.7 Ω`, `G_amc=8.2` (AMC3301's
fixed gain — both live as class constants, `_PULSE_R_SENSE_OHM`/
`_PULSE_AMC3301_GAIN`, change them there only) — the STM32's *own*
internal ADC scale, not an ESP32-ADC constant (those numbers belong to a
different chip entirely). Omitting `ref_mv` fetches one live reading itself
(an extra HTTP round trip) —
fine for one-off conversions, but fetch it once and reuse it for a batch
instead (see `pulse_events_ma()`).

**`pulse_events_ma(since=0)`** — Like `pulse_events()`, but every event
also gets `peak_ma`/`plateau_ma`/`bg_ma`/`post_bg_ma` fields, converted with ONE live
reference reading shared across the whole batch. Returns `{"ok",
"events": [...], "last_id", "ref_mv"}`.

Those are **absolute** (see the warning above), so it also adds the
subtracted forms — nobody should have to remember to do it by hand:

| field | meaning |
|---|---|
| `plateau_net_ma` | `plateau_ma − bg_ma` — **the pulse's own current** |
| `peak_net_ma` | `peak_ma − bg_ma` (still a single noisy sample) |

Both are **absent** — not `0.0`, not `None` — when there is no background to
subtract, for the same reason the `_ma` fields are: a net current with no
background behind it is not a measurement.

It also adds the **charge** per event, so you don't have to know the sample
rate or the ADC scale yourself:

| field | meaning |
|---|---|
| `integral_mams` | charge in **mA·ms** = `slope × integral / rate_hz`. `None` when it can't be computed |
| `integral_mams_unavailable` | present only when the above is `None`: `"rate_unknown"`, `"integral_clamped"`, `"integral_form_unknown"`, or `"saturated"` — see below |
| `integral_saturated` | `True` when `integral` hit `INT32_MAX`/`INT32_MIN` (charge unusable) |
| `duration_saturated` | `True` when `on_us` hit `65535` (width is a lower bound; charge still valid, σ is `None`) |
| `integral_mams_sigma` | the scatter in that charge from background noise alone (`σ√N`). **`None` when `bg_sigma4 == 0`** |
| `background_flat` | `True` when `bg_sigma4 == 0` — the background window had zero spread, i.e. a stuck or unpowered input |

> ⚠️ **Charge is refused, not approximated, when the STM32 is the wrong
> firmware.** `integral` changed meaning without changing shape — it used to be
> clamped at zero per sample, which biases weak pulses **upward** (measured:
> ~57% of a 976 µs reading was clamp bias, not signal). Same offset, same width,
> nothing in the value to tell them apart. So the STM32's `GET_INFO` capability
> bit decides: `"integral_clamped"` means it is the old form and the conversion
> is refused; `"integral_form_unknown"` means it never answered, which is *not*
> the same as knowing it is old. Both give `None`, never a number.
>
> The ESP32 relays this once per response as `integral_signed`
> (`true`/`false`/`null`) on `/api/pulse-events`. **All of this arithmetic runs
> host-side** — the firmware only forwards raw integers.

> ⚠️ **A negative charge is a legal result, not a fault.** `integral` is a
> *signed* sum with no per-sample clamp, so pure noise sums to about zero and a
> pulse dimmer than the background it was measured against lands below it.
> Don't floor these at zero or treat them as errors — doing so reintroduces
> exactly the upward bias the signed accumulation was changed to remove.

> ⚠️ **`bg_sigma4 == 0` disables that test rather than passing it.** A live
> 12-bit front end always has *some* background spread, so zero means the input
> is stuck or unpowered — not that the measurement is noise-free. Reported as
> `background_flat: True` with `integral_mams_sigma: None`, because a σ of `0`
> would make `|charge| > σ` true for **any** charge: the one guard against
> over-reading a weak signal would silently stop guarding. Found on hardware
> with the analog front end unpowered — every sample `0`, `bg_sigma4` `0`.

> ⚠️ **Compare `|integral_mams|` against `integral_mams_sigma` before believing a
> small value.** A charge smaller than its own σ has not been distinguished
> from noise, and roughly a third of pure-noise pulses land outside ±1σ by
> chance. The σ field exists so you can make that call from the data instead of
> eyeballing the magnitude.

> ⚠️ **`integral_saturated` exists because the firmware clamps without setting
> any flag.** A saturated `integral` is indistinguishable from a real one by
> value alone, so `integral_mams` is `None` there rather than a number that
> looks like an unusually large — but plausible — charge. This is reachable, not
> theoretical: the integral accumulates over the STM32's *internal* `u32` sample
> count, which is **not** bounded by `duration_samples`' `u16`, so at full scale
> it hits `INT32_MAX` in roughly 520k samples (~0.5 s at 1 MSPS).
>
> `-1` is **not** treated as saturation, even though the pre-signed firmware
> used `0xFFFFFFFF` as its marker (which reads as `-1` once parsed signed). With
> the clamp gone, `-1` is an ordinary noise result — far too common to discard.
> Mixing the two firmware generations is ruled out by flashing both sides
> together, not by guessing from the value.

> ⚠️ **`duration_saturated` is separate from `integral_saturated`.** `on_us` is
> truncated to `65535`, so a longer envelope reports a width that is only a
> *lower bound* — but its **charge is still valid**, since `integral_mams` never
> uses the duration. What is lost is `integral_mams_sigma`, which needs the real
> `N`: it is `None` there rather than computed from `65535`, which would
> understate the scatter on exactly the longest pulses.

```python
since = ct.pulse_cursor()                           # cursor, no history

# fire_single_pulse(measure=True) arms the detector AND the envelope relay,
# fires, and tears both down -- the grid stays off, which is the point.
ct.fire_single_pulse(5, width_us=1000, measure=True)

r = ct.pulse_events_ma(since)
print(r)                            # grouped per event -- see below

# ...or by hand, if you need the numbers rather than a report:
for e in r["events"]:
    print(f"emission {e.get('emission_ma')} mA, {e.get('emission_mams')} mA*ms "
          f"(net {e.get('plateau_net_ma')} mA incl. the diode path; "  # NOT plateau_ma
          f"plateau {e.get('plateau_ma')} over bg {e.get('bg_ma')})")
    if e.get("integral_mams") is None:
        print(f"  charge unavailable: {e.get('integral_mams_unavailable')}")
```

**Printing.** There is no separate print function: print the result. Each
event is laid out one labelled line per group, every field present:

```
Result(ok)
  events: [1 items]
    [0] id=91  on_us=1000  empty_envelope=False
        emission  emission_ma=51.129  emission_mams=51.1185  diode_ma=1.9818
        net       plateau_net_ma=53.111  peak_net_ma=56.958
                  integral_mams=53.1003  integral_mams_sigma=0.00958774
        absolute  plateau_ma=64.649  peak_ma=68.496  bg_ma=11.538
                  bg_sigma_ma=0.2997  post_bg_ma=-5.985
        counts    plateau=2308  peak=2400  bg=1038  post_bg=619
                  integral=1269751  bg_sigma4=29  background_n=50
                  background_gap=100
        checks    background_suspect=True  background_pre_post_delta=419
                  background_partial=False  background_windowing=True
                  integral_saturated=False  duration_saturated=False
                  background_note=pre-pulse background is +419.0 counts off
                      the post-pulse one (57.8 sigma). The PRE window has no
                      settle guard, so it is the suspect one — and the charge
                      depends on it.
        other     t_us=1561250884  rate_hz=1000000  recv_ms=5865898
  ref_mv: 1228.3
```

| group | what is in it | subtracted |
|---|---|---|
| (first line) | which event: `id`, `on_us` (envelope width), `empty_envelope` | — |
| `emission` | **the answer**: `emission_ma` (current), `emission_mams` (charge), and the `diode_ma` that was removed | background **and** diode path |
| `net` | `plateau_net_ma`, `peak_net_ma`, `integral_mams` (+ its sigma) | background only — the diode path (~2 mA at 200 V) is still in these |
| `absolute` | `plateau_ma`, `peak_ma`, `bg_ma`, `bg_sigma_ma`, `post_bg_ma` | nothing — the standing emission is still in them |
| `counts` | the same levels in raw ADC counts, the integral, the background window | — |
| `checks` | anything that says a number is not a measurement: `background_suspect`, saturation, partial window, `background_note` | — |
| `other` | every field not in a group — nothing is dropped | — |

Quoting an `absolute` figure as "the pulse current" is the easiest mistake to
make with this data and the hardest to notice: the number looks perfectly
reasonable, it is just the pulse *plus* whatever the filament was already
emitting. Read `checks` before trusting the lines above it — in the example,
`background_suspect=True` with `post_bg_ma` 6 mA *below* the baseline marks
the 51 mA as an artefact.

`emission_mams = integral_mams − diode_ma × on_us / 1000`: the diode path is a
constant DC while the switch is closed. `integral_mams_sigma` applies to both
charges unchanged — the subtraction adds no scatter.

**`measure_pulse_current(filament, num_pulses=1, width_us=1000, rate_hz=1000000, ...)`**
— Identical work to `fire_single_pulse(..., measure=True)`, which is the
recommended call. This differs only in **shape**: it nests the fire result
under `"fired"` instead of merging it, which is handy when you want to log the
two halves apart.

```python
r = ct.measure_pulse_current(filament=5, num_pulses=3, width_us=1000)
print(ct.describe(r))
# Measured 3 pulse(s), peak mA: 5.83, 5.79, 5.85 (ref 1227.4 mV)
if not r["ok"]:
    print("fire or measurement failed:", r["fired"].get("error"))
```

Returns `{"ok", "fired": <the full fire_single_pulse result>, "measured": [...],
"ref_mv"}`. Same arming, correlation and strict-`ok` rules as `measure=True`;
it takes the same `fire_single_pulse` parameters.
