# API reference — STM32 per-pulse HV current measurement

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### STM32 per-pulse HV current measurement

Everything above (`fire_single_pulse`, `hv_grid_set`, ...) controls **when
and which** HV switch fires. None of it tells you how much current
actually flowed — that's a completely separate measurement subsystem: the
STM32G431 sitting on the **master** controller's link runs a hardware
`pulse_detector` that measures every REAL rise/fall edge on the
emission-current line directly (no amplitude threshold, no guessed
timing) once armed. There is exactly **one** detector, on the master —
none of these methods take a `controller` argument, unlike every
board/HV method above.

#### The normal way: `fire_single_pulse(..., measure=True)`

> ⚠️ **It does not heat the filament.** The schedule it builds carries an empty
> heating table and it calls nothing in the power-state ladder — the filament
> stays in whatever state you left it in. What runs end to end is the *schedule*
> path, not the whole operation.
>
> At **minimum** the filament's isolated rail must be on, or `arm` silently
> SKIPS it and the run still looks normal (`sleep_one()` is enough; the result
> then carries `skipped_unsafe`). For a real emission measurement it has to be
> at operating current — walk the ladder first, as in the example below.

**Don't fire and measure as two steps.** Firing and measuring are separate
subsystems but a single operation: a pulse you fired without measuring tells
you almost nothing, and arming the detector *after* firing has already missed
it. One flag runs the whole flow:

> ⚠️ **Do NOT call `hv_grid_set(f, on=True)` before pulsing.** That is the
> *continuous DC* path — it closes the filament's grid switch and leaves HV
> routed to it. `fire_single_pulse` drives that same switch as a brief pulse,
> and the schedule must own it. The two are **alternatives, not steps**: pulse
> with the grid off, or route DC with `hv_grid_set` and don't pulse.
>
> **Nothing in the client enforces this** — an earlier client-side guard was
> removed because it was bypassable, checked the wrong surface (the firmware's
> `beginRun` rewrites the whole channel byte), and could brick the main firing
> path after a fault. The schedule owns the switch; keeping DC off before a
> pulse is yours to get right.

```python
from ct_simple_control import CTClient

ct = CTClient("192.168.8.214")
with ct.lease(ttl=120, note="pulse measurement"):
    ct.idle_one(5, current_ma=1500, verify=True)      # get the filament hot
    # grid stays OFF — the schedule owns the switch for the duration of the pulse

    r = ct.fire_single_pulse(5, num_pulses=3, width_us=1000, measure=True)

    print(ct.describe(r))
    # Measured 3 pulse(s), peak mA: 5.83, 5.79, 5.85 (ref 1227.4 mV)

    if r["ok"]:
        for e in r["measured"]:
            # post_bg_ma is ABSENT (not zero) when the post-pulse window
            # wasn't measured — so read it with .get(), not e["post_bg_ma"]
            print(f"{e['on_us']} us  peak {e['peak_ma']:.2f} mA  "
                  f"post {e.get('post_bg_ma', 'not measured')}  "
                  f"plateau {e['plateau_ma']:.2f} mA "
                  f"background {e['bg_ma']:.2f} mA")
    else:
        print("not trustworthy:", r.get("error"))

    ct.stop_one(5, verify=True)
```

That call arms the detector, notes where the event stream is, fires, collects
exactly the events *this* fire produced, and releases the detector — including
if the fire fails or times out.

**What `measure=True` adds to the result**

| key | meaning |
|---|---|
| `measured` | one event per pulse: `on_us`, `peak_ma`, `plateau_ma`, `bg_ma`, `post_bg_ma`, `id` |
| `ref_mv` | the live reference reading actually used for the mA conversion |
| `ok` | stricter — True only if the fire succeeded **and** every fired pulse produced a measured event |

**Tuning the background** — the background is measured **symmetrically** around
the envelope, from ONE pair of numbers applied to both sides: settle for
`bg_gap_us`, then average `bg_window_us`.

```
    <- gap 200 -><- win 50 ->| envelope |<- win 50 -><- gap 200 ->
          (pre: SUBTRACTED)                 (post: reference)
```

Pre and post share the numbers on purpose — same front end, same disturbance
beside each edge — and one pair is half the wire and half the ways to get it
wrong. Defaults 200 µs / 50 µs.

```python
r = ct.fire_single_pulse(25, num_pulses=3, width_us=1000, measure=True,
                         bg_gap_us=400,       # let it settle longer
                         bg_window_us=100)    # then average 100 µs
```

**Why the gap matters most on the PRE side.** The charge is
`integral = Σx − (F−R)·mean_bg`, so an error in the **pre**-pulse background
biases the charge in proportion to pulse width — 1 LSB of background error on a
1000-sample pulse is 1000 LSB·samples of integral error, arriving as a
perfectly plausible number. The pre side used to have **no gap at all** and a
shorter window than the post side (20 vs 50): the less accurate average was the
one being subtracted. While the STM32 processed samples in coarse batches, edges
landed late and the window sat well before the real edge by accident; once edges
were placed at the exact sample, the window began abutting the edge and picking
up whatever leads the envelope.

If `post_bg` comes back looking like the tail of the pulse rather than a settled
level, the gap is too short. `bg_window_us=0` turns the measurement off, and
`post_bg` then reports `None` — **not** `0`, which would be a legal post-pulse
current.

**Minimum pulse spacing.** gap + window on each side is 500 µs of quiet per
pulse, so `MIN_INTER_PULSE_US` is derived, not chosen.
`fire_single_pulse(measure=True)` **refuses** a tighter interval: firing closer
measures one pulse's background over its neighbour's tail, which produces no
error and no flag, just a biased charge. Only enforced when `measure=True` —
firing faster is legitimate when nobody is integrating.

**Limits.** window 1–1024 samples, gap 0–3072, and their sum ≤ 4096 (the STM32's
raw-sample history). Both the ESP32 and the STM32 **refuse** out-of-range values
rather than clamping, so a request for 2000 can never silently average 1024.

**Knowing whether it worked** — three fields, all on every event:

| field | meaning |
|---|---|
| `background_n` | samples that actually backed the mean. Short of the request only when history is short (fresh reset, rate change, ADC restart). **`0` = no background at all** |
| `background_gap` | gap actually left before the rise. Equal to your request = the pre-gap took effect |
| `background_windowing` | whether this firmware does exact windowing at all (`fw_build ≥ 0x00030000`) |

`background_n == 0` **refuses the charge** (`integral_mams` None,
`integral_mams_unavailable="no_background"`). Without a background, `integral`
degenerates to the raw in-envelope sum with nothing subtracted — a large,
entirely plausible number that is not a charge.

`background_n` short of the request sets `background_partial`. It is `None`, not
`False`, on firmware that does not report the field: unknown must not read as
complete.

⚠ **Check `background_n == 0` before `bg_sigma4 == 0`.** When there is no
background, sigma is 0 too — but that is "no background", not "flat input".
Deciding on sigma first files a missing background as a dead front end and sends
someone to check an analog path that is fine.

This was verified on hardware: three pulses, `background_n = 50` and
`background_gap = 200` on every one, exactly as requested.

These are microseconds here and samples on the wire; the client converts using
the `rate_hz` it is arming. They are sent on **every** arm, because the STM32
loses them on reset — leaving that to a one-time setup would mean a reset
silently reverts to "not measured" without the host noticing.

That stricter `ok` is the point. A fire that "worked" while the detector saw
nothing — link down, detector not really armed, events dropped — reports
`ok=False` rather than letting a silent measurement gap look like success. And
if the detector cannot be armed at all, **nothing is fired**: `measure=True`
never leaves you guessing whether HV went out.

Requires the STM32 link to be up. If it isn't, you get the refusal, with the
reason:

```python
r = ct.fire_single_pulse(5, num_pulses=1, measure=True)
# {"ok": False, "fired": 0, "measured": [], "ref_mv": None,
#  "error": "detector arm failed, nothing fired: HTTP 502: hsadc_config failed (UART)"}
```

#### The pieces, if you need them separately

Everything below is what `measure=True` does for you. Reach for it only when
you need to measure pulses this client didn't fire (an external trigger
source, or the GUI firing), or to hold one arm across many fires.

**Shared with the GUI**: `pulse_arm()`/`pulse_disarm()` hit the *same*
backend endpoints as the GUI's "Stream" button and "Record measurement"
card, which the backend reference-counts — arming here while a GUI tab
already has Stream or Record running just **joins** that arm (your
`rate_hz` is ignored if you weren't the first arm-er); disarming here
only actually disarms the hardware once nothing else still wants it
armed. Safe to run this script alongside an open GUI tab.

**`ready_arm(rate_hz=1000000, n_samples=2000, bg_gap_us=None, bg_window_us=None)`**
/ **`ready_disarm()`** — Arm/release the pulse-envelope **relay** *and* the STM32
detector inside it. This is what `fire_single_pulse(measure=True)` uses, and
what you want if you are arming by hand and intend to measure.

> The relay is the part that makes measurement work at all. The STM32 times each
> pulse from the real edge on its PA4 pin, and that pin only moves while the
> ESP32 is mirroring the RP2350's pulse-envelope output onto it. Arm only the
> detector (`pulse_arm` below) and PA4 never moves — the detector sits there
> sampling and never sees a pulse start, so a fire measures **nothing** while
> everything else looks healthy.

```python
ct.ready_arm(bg_gap_us=200, bg_window_us=50)   # relay + detector
try:
    ...                                              # fire from elsewhere
finally:
    ct.ready_disarm()
```

**`pulse_arm(rate_hz=1000000)`** / **`pulse_disarm()`** — Arm/release the
detector. Arming doesn't measure anything by itself — it just gets the
STM32 ADC streaming and the edge-triggered detector waiting for a real
pulse.

```python
ct.pulse_arm(1000000)
# ... fire pulses some other way (the GUI's pulse controls, a schedule run) ...
ct.pulse_disarm()
```

> ⚠️ **`pulse_arm` alone measures nothing, and `hv_grid_set` cannot trigger it.**
> The detector is *envelope-gated only* — it starts on a real edge at the
> STM32's PA4 pin, relayed from the RP2350's pulse envelope, and there is no
> amplitude self-trigger any more. `hv_grid_set` routes DC and never moves PA4,
> so arming and toggling the grid yields **zero events while everything looks
> healthy**. Either use `fire_single_pulse(..., measure=True)`, which arms the
> relay for you, or pair `pulse_arm` with `ready_arm` and fire a real pulse.

**`pulse_events(since=0)`** — Poll measured events newer than `since`.

`since` is a **cursor**. The ESP32 keeps a rolling log of measured pulses with
monotonically increasing `id`s, and it keeps growing — firing does not clear it.
Passing `since` returns only events newer than that id; without it you get the
whole backlog, including pulses from someone else's run, with no way to tell
which were yours.

```python
since = ct.pulse_cursor()      # where the log is right now
...                            # fire
r = ct.pulse_events(since)     # only your events
```

Keep `r["last_id"]` and pass it as the next `since`. `since=0` means "everything
still in the log", which is rarely what you want.

> ⚠️ **Do not read the cursor by passing a huge `since`.** The obvious trick —
> pass a number nothing can exceed, get zero events and a truthful `last_id` —
> has a ceiling. `pulse_id` is a `uint32`, but the ESP32 parses the query
> parameter through Arduino's `String::toInt()`, which returns a **signed**
> long: anything above `2**31-1` **saturates** rather than wrapping. Verified on
> the wire — `since=2**32` returns 0 events, where a wrap to 0 would have
> returned the whole ring.
>
> So no cursor above **2,147,483,647** can be expressed, and once `pulse_id`
> passes that the trick stops excluding old events *silently* instead of
> failing. At one scan a minute that is centuries away; at 1000 pulses/s it is
> 23 days, and the id only resets when the ESP32 reboots.
> `pulse_cursor()` reads `last_id` out of an ordinary reply instead, which is
> correct for the whole range.

| field | meaning |
|---|---|
| `id` | monotonic event id — pass it back as the next `since` |
| `t_us` | STM32 timestamp of the pulse start |
| `on_us` | **measured** pulse width, from the real envelope on the STM32's PA4 pin — not the width you commanded. Compare the two; they should agree closely |
| `peak` | highest sample inside the pulse |
| `plateau` | mean raw code over `[rise + margin, fall)`, margin = 0 → whole envelope. **`None` when not measured** |
| `bg` | background **before** the pulse — an exact window `[R−gap−win+1, R−gap]`, no longer a rolling accumulator |
| `post_bg` | mean **after** the pulse — the STM32 waits ~50 µs to settle, then averages ~50 µs. **`None` when not measured** (see below) |
| `bg_sigma4` | 4× the background σ (σ = `bg_sigma4/4`) |
| `integral` | background-subtracted sum over the pulse, raw counts: `round(Σ(sample − bg))`. **Signed** — see below |
| `empty_envelope` | `True` when `on_us == 0` — a PA4 glitch, not a pulse. See below |
| `rate_hz` | the rate this pulse was **actually** sampled at. **`None` on firmware too old to report it** |
| `recv_ms` | host receive time |

> ⚠️ **`post_bg` is `None`, not `0`, when it wasn't measured.** That happens
> when the post-pulse window is configured to 0 samples, or when the next pulse
> arrives before even one sample could be taken. `0` is a perfectly legal
> post-pulse current, so the two must not look alike — guard with
> `is not None`, never `if e["post_bg"]:`.
