# API reference — HV grid switch, HV set and readback

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### HV grid switch (Force toggle)

Directly toggle a filament's HV isolation relay, bypassing the normal
power-state ladder — the same operation as the GUI's HV grid tiles with the
**Force** checkbox checked. Useful for bench debugging (e.g. energising one
board manually) or clearing a switch stuck in the wrong state.

`force=True` (the default) uses writeMode=2 — it bypasses the firmware's
fault/verify checks, matching the GUI's Force checkbox. Set `force=False`
to require the firmware's own verify pass instead (writeMode=1).

> ⚠️ **This is the CONTINUOUS DC path, and it is an alternative to pulsing —
> not a step before it.** Closing this switch leaves HV routed to the board
> until you open it again. `fire_single_pulse` drives the *same* switch as a
> brief scheduled pulse and must own it for the duration, so the grid has to be
> **off** when you pulse. Either route DC with `hv_grid_set` and read the
> steady-state current, or leave the grid off and fire a pulse — never both on
> the same filament. `fire_single_pulse` refuses (and fires nothing) if the
> target's grid switch is already closed.

**As with every batch call, dead-masked filaments are always excluded** —
`hv_grid_set` returns `{"ok": False, "dead": True, ...}` immediately if the
target is dead (never raises), and `hv_grid_set_all` / `hv_grid_off_all`
silently strip dead filaments from the batch before sending the request.

```python
ct.set_dead([3, 7, 12], reason="damaged emitters")   # must not be energised

# Toggle ONE filament's switch ON (returns {"ok": False, "dead": True} if
# filament 3 is dead — never raises)
ct.hv_grid_set(10, on=True, force=True)

# Toggle a batch ON — filament 12 is silently skipped (dead)
ct.hv_grid_set_all(filaments=[10, 11, 12], on=True)

# Turn OFF every populated board (skips the whole dead mask automatically)
ct.hv_grid_off_all()

# Turn off only a subset
ct.hv_grid_off_all(filaments=[10, 11])

# Read back actual switch state (desired vs. feedback sense line — a
# mismatch flags a stuck/dead switch)
status = ct.hv_grid_status(controller=1)
for fil, s in status["filaments"].items():
    if s["desired"] != s["feedback"]:
        print(f"filament {fil}: switch mismatch! desired={s['desired']} feedback={s['feedback']}")
```

| Method | Description |
|--------|-------------|
| `hv_grid_set(filament, on, force=True)` | Toggle one filament's switch; `{"ok": False, "dead": True}` if dead |
| `hv_grid_set_all(filaments=None, on=False, force=True)` | Toggle a batch, excluding dead mask |
| `hv_grid_off_all(filaments=None, force=True)` | Convenience for `hv_grid_set_all(on=False)` |
| `hv_grid_status(controller=1)` | Read `{filament: {desired, feedback}}` for every populated board |
| `hv_grid_clear_all()` | Instant hardware clear of EVERY channel (see below) |

#### `hv_grid_clear_all` — instant hardware clear

Zeros **every** HV grid output on **every** connected controller at once,
using the 74HC595 shift register's hardware `/SRCLR` clear pin — an
asynchronous clear that bypasses the normal per-bit shift-and-latch write
path entirely. This is the fastest possible way to kill all HV grid outputs,
and it's a whole-chain hardware operation: **the dead mask does not apply**
here, since there's no per-filament targeting — every channel on every
board goes to 0 regardless of which filaments are marked dead.

Use it as an emergency "kill everything now": before walking away from the
bench, after an unexpected fault, or whenever you want a known-clean
starting point before re-arming.

**It also DISARMS the schedule engine.** The call POSTs `/api/disarm`,
which sends `SHV_DISARM` to every connected controller — so calling it
during an armed or running schedule kills that run, not just the grid
outputs. That is what you want from an emergency stop, but it means this
is not a "clear the grid and carry on" operation. `session()` teardown
uses it for exactly this reason.

```python
ct.hv_grid_clear_all()
print(ct.hv_grid_status(1))   # every filament: desired=False, feedback=False
```

```python
r = ct.hv_grid_clear_all()
print(r)   # {"ok": True, "results": {"1": {"ok": True}, "2": {"ok": True}}}
```

### SHV run policy & HV bit-bang diagnostics

**`get_fault_policy(controller=None)`** / **`set_fault_policy(controller=None, board=None, mismatch=None)`**
— Two independent stop/continue switches for a run that hits trouble:
`board` (0=stop, 1=continue on a CC/OCP hardware fault) and `mismatch`
(0=stop, 1=continue on an HC165 read-back mismatch). `set_fault_policy`
leaves either policy unchanged if you omit it. Both calls also report
which boards actually faulted — the only record of that under a
"continue" policy.

```python
ct.set_fault_policy(board=1, mismatch=0)   # every controller: continue past CC/OCP
                                           # faults, but still stop on a mismatch
r = ct.get_fault_policy()
print(r)
# {"ok": True, "board": 1, "mismatch": 0, "mismatchCount": 0,
#  "faultedSlots": [...], "faultedFilaments": [...]}   # your USER_INDEX numbering
```

> **Rig-wide by default.** With `controller` omitted these act on EVERY connected
> controller (a two-controller schedule needs the same values on both). A read
> reports the shared value only when every board agrees; otherwise `ok: False`
> and each board's values. `controller=N` addresses one board.

> ⚠️ **On a bench with unpopulated slots you almost certainly want
> `board=1`.** The default (`board=0`, stop) ends the whole run at the FIRST
> filament that faults, and an empty slot promoted to ACTIVE faults by
> definition — it is an open circuit. Measured on a 16-pulse scan with 14 empty
> slots: `done=2/16`, `stopReason=5` (Fault), `faultFilament=3`. The same
> schedule with `board=1` completed `16/16` and recorded the offenders in
> `faultedFilaments`.
>
> This only bites when a heating delta promotes a filament **during** the run —
> a schedule whose deltas all sit at trigger 0 never exposes it, which is why
> a sliding-window plan can fail where a simpler one passes.
>
> An open circuit does not fault instantly: `FaultOpen` needs the output voltage
> to climb past ~2 V with no current, so each board gets there at its own time
> (measured on six empty slots at IDLE 1500 mA: two still healthy at 4 s, all
> six faulted by 10 s). So a single snapshot showing only *some* slots faulted
> is a timing artefact, not a difference between the slots.

> ⚠️ **`faultedFilaments` is CUMULATIVE, not per-run.** `arm` does not clear it,
> unlike `mismatches`/`uncounted`/`underfed`/`triggerEdges`, which it zeroes. A
> clean run leaves the previous run's entries in place (verified: the list was
> identical before and after a run with no faults), so it answers "which
> filaments have ever faulted since the controller came up", not "which faulted
> this run". `faultFilament` in `shv_status` is the single filament that stopped
> the current run — a different question again.

**`get_trigger_delay()`** / **`set_trigger_delay(delay_us)`**
— Always the whole rig: there is no `controller` argument. The master frames
the other board's pulses, so the two delays must be identical; the set writes
every connected controller, the get returns `delayUs: None, ok: False` when
they disagree, and arming is refused (`trigger_delay_mismatch`) until they
match. Re-check after any RP2350 reset — a reset zeroes it.
A small, deliberate offset (µs, uint16, 0–65535) between the SyncIn
trigger edge and the RP2350 actually firing. **Always check `"applies"`**:
a set that the live fire path (e.g. PIO precision mode) can't currently
honour still returns `"ok": True` (the setting was stored) but
`"applies": False` — meaning it won't actually change anything when
pulses fire, without you being able to tell unless you check this field.

```python
r = ct.set_trigger_delay(500)   # 500 µs, every controller
print(r)   # {"ok": True, "delayUs": 500, "applies": True}
if not r["applies"]:
    print("WARNING: delay set but not honoured by the live fire path")
```

**`read_hv_diag165(controller=1, channel=0, test_byte=0x55, settle_ms=5)`**
— Raw HC165 shift-register readback diagnostic for one channel: writes
`test_byte`, reads it back twice, then clears. Safe at any time (doesn't
touch HV/heating) — a bench/signal-integrity check, not something you'd
call during normal operation.

```python
r = ct.read_hv_diag165(1, channel=0, test_byte=0x55, settle_ms=5)
print(r)
# {"ok": True, "channel": 0, "test_byte": 85, "r0": 0, "r1": 85, "r2": 85, "r3": 0}
# r0/r3 should read 0 (baseline/final clear); r1/r2 should match test_byte
# — a mismatch flags a shift-chain or cabling problem on that channel.
```

**`set_hv_shift_hz(hz, controller=None)`** — Set the HC165 readback bit-bang
SCK frequency (Hz) — for signal-integrity testing on long cables (e.g. drop
it to 1 kHz to see a spike-free waveform on a scope). **SET-only**: there's
no separate "read current value" request — the firmware always requires a
fresh value and echoes back the ACTUAL frequency now in effect (clamped
100 Hz–2 MHz, so what you ask for and what you get may differ slightly).
Survives until the next reboot. Rig-wide by default (every connected
controller); `controller=N` for one.

```python
r = ct.set_hv_shift_hz(1000)
print(r)   # {"ok": True, "actualHz": 1000, "controllers": {1: {...}, 2: {...}}}
```

### HV set

The backend loads the calibrated wiper→voltage LUT (built via the GUI's
Calibrate sweep) and interpolates the DS3502 wiper for you — you always pass
a **magnitude** (positive number); the actual rail is negative. If no LUT has
been calibrated yet, the backend falls back to a linear approximation so the
call still does something reasonable.

Every method returns `{"ok", "wiper", "expect_v"/"expect_ma", "method"}`,
where `method` is `"lut"` (interpolated from calibration), `"lut(clamped)"`
(target was outside the calibrated range, clamped to the nearest edge), or
`"linear(no-lut)"` (no calibration exists — used the hardware full-scale
constant instead).

**`set_emission_v(volts)`** — Set the emission HV magnitude.

```python
r = ct.set_emission_v(30)   # target −30 V
print(r)   # {"ok": True, "wiper": 41, "expect_v": -29.8, "method": "lut"}
```

**`set_focus_v(volts)`** — Set the focus HV magnitude.

```python
r = ct.set_focus_v(150)     # target −150 V
print(r)   # {"ok": True, "wiper": 38, "expect_v": -150.0, "method": "lut"}
```

**`set_emission_i(ma)`** — Set the emission current reference (0–85.7 mA).
This channel has no calibrated LUT — it is always a linear DS3502 scale.

```python
r = ct.set_emission_i(10)   # target 10 mA
print(r)   # {"ok": True, "wiper": 15, "expect_ma": 10.12}
```

### HV readback (ADS1115)

Live measured values from the STM32's ADS1115 ADC — use these to confirm
the setpoints above actually landed, or to monitor HV during a run.

**`read_ads_all()`** — Read all four channels in one call (most efficient
if you need more than one value).

```python
a = ct.read_ads_all()
print(a["emiss_v"], a["emiss_i_ma"], a["focus_v"], a["ref_mv"])
# -29.8 9.94 -149.6 1200.1
print(a["codes"])   # [int×4] raw ADS1115 counts, for debugging
```

**`read_emission_v()`** — Measured emission voltage (V, negative). Single-
value convenience wrapper around `read_ads_all()`.

```python
v = ct.read_emission_v()
print(f"emission: {v} V")
```

**`read_emission_i()`** — Measured emission **beam** current (mA), off the
shared ADS1115 bus. This is NOT a per-filament heating current — it's
whichever filament currently has its [HV grid switch](#hv-grid-switch-force-toggle)
on. For a filament's own cathode HEATING current, see
[Filament heating current](api_filament_readback.md#filament-heating-current) below.

```python
i = ct.read_emission_i()
print(f"emission beam current: {i} mA")
```

**`read_focus_v()`** — Measured focus voltage (V, negative).

```python
v = ct.read_focus_v()
print(f"focus: {v} V")
```
