# API reference — lease, session, dead mask, bake-out

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Lease

Coordinates write access between your script and the GUI (or other scripts).
See [Multi-client / GUI co-existence](../CT_SIMPLE_CONTROL_README.md#multi-client--gui-co-existence) for
the full explanation of when a lease is needed.

**`acquire_lease(ttl=60.0, note="")`** — Take the exclusive write lock for up
to `ttl` seconds. **This is the one method in this client that raises by
default** — `CTLeaseError` if someone else already holds it. See
[Error handling](../CT_SIMPLE_CONTROL_README.md#error-handling--read-this-first) above for why.

```python
ct.acquire_lease(ttl=120, note="overnight soak test")
```

**`release_lease()`** — Release the lease early. Safe to call even if you
don't currently hold it (no-op).

```python
ct.release_lease()
```

**`renew_lease(ttl=60.0)`** — Extend a lease taken with `acquire_lease()`
before it expires. Not needed with `with ct.lease()`, which renews itself.

```python
import time
ct.acquire_lease(ttl=30)
for i in range(96):          # filaments are 0-95
    ct.active_one(i, 2900)
    time.sleep(1)
    ct.renew_lease(ttl=30)   # keep the lease alive for the next iteration
ct.release_lease()
```

**`with ct.lease(ttl=60.0, note=""):`** — Context manager: acquires on enter,
**renews in the background while the block runs**, always releases on exit
(even if an exception is raised inside the block). This is the recommended way
to use the lease; see [What the lease is for](../CT_SIMPLE_CONTROL_README.md#what-the-lease-is-for) for what
belongs inside it.

```python
with ct.lease(ttl=60, note="firing sequence"):
    ct.shv_arm(1)
    result = ct.fire_single_pulse(filament=5)
# lease released automatically here, even on error
```

#### What expires on its own, and what it actually does

Three things here self-expire so a killed script cannot wedge the bench. It is
worth knowing exactly what each one does on expiry, because none of them does
what people usually assume:

| mechanism | where | default | on expiry |
|---|---|---|---|
| **Lease** (`/api/lock`) | backend | 30 s (max 600) | **Releases the write lock. Sends no hardware command.** |
| **`ready_relay` arm TTL** | ESP32 firmware | 60 s (`kDefaultArmTtlMs`) | `disarm()` — stops relaying the pulse envelope, releases the STM32 CS claim |
| **poll-pause** | backend | 15 s | Background PING polling **resumes** |

**None of these three de-energises a filament.** That is the job of the
backend's dead-man watchdog (`safety()`): ACTIVE with no command for 30 s falls
back to SLEEP, HV with no command for 10 s is turned off, and a running
schedule holds both off. It covers a script killed outright, which
`energised()` cannot.

Read the failure direction of each before worrying about it:

- **Lease** — the risk is the opposite of "it turned my stuff off": if a long
  operation stops renewing, another client may begin writing while you are
  mid-run. Reads are never gated at all — a lease reserves the right to
  *change* the hardware, not to *look* at it. `with ct.lease()` renews itself;
  with `acquire_lease()`, call `renew_lease()` inside a long loop.
- **`ready_relay` TTL** — the only one that actively does something, and its
  blast radius is just *pulse measurement*: it does not fire, power, or stop
  anything, so the worst case is a later pulse going unmeasured. It exists
  because an abandoned arm makes **every subsequent arm fail** with "already
  armed" — observed after an interrupted script. For a run legitimately longer
  than the TTL, pass a larger `ttl_ms` or call `ready_renew()`. Check
  `ready_status()["ttl_expiries"]`: non-zero means somebody's cleanup is not
  running.
- **poll-pause** — fails safe in the direction of doing *more* work, not less;
  at worst background pings resume during a long operation.

A backend restart additionally clears `LAST_POWER_STATE`, so
[`thermal_history()`](api_self_tests.md#resistance-is-meaningless-without-a-temperature) reports
every filament as **unknown** (not cold) until something is commanded again. The
dead mask is persisted to disk and survives.

### Session — guaranteed safe teardown

`with ct.session():` wraps your script body and guarantees a safe teardown
runs on exit — even if your own code raises an unrelated exception (a bug,
a `Ctrl+C`, anything) partway through. It does NOT suppress the exception;
it re-raises after cleanup so you still see what broke.

Teardown, in order (each step attempted independently — one failing
doesn't block the rest): disable emission HV, disable focus HV, instantly
clear the HV grid ([`hv_grid_clear_all()`](api_hv_grid_and_readback.md#hv-grid-switch-force-toggle)),
then STOP every populated filament.

This is on top of — not instead of — the fact that this client's methods
already don't raise by default (see
[Error handling](../CT_SIMPLE_CONTROL_README.md#error-handling--read-this-first)). Use it as extra
insurance for the whole script:

```python
with ct.session():
    ct.active_one(5, 2900)
    ct.enable_emission(True)
    ...  # if this raises, HV still gets shut off safely on the way out
# HV disabled, grid cleared, all filaments stopped — guaranteed, even on error
```

`cleanup=False` skips the teardown (e.g. if you're deliberately leaving HV
on across multiple `with ct.session():` blocks and handling shutdown
yourself):

```python
with ct.session(cleanup=False):
    ...
```

### Dead mask

Block specific filaments from **all** heating and HV pulse operations.
Set once at startup; every subsequent batch call silently skips them, and
`active_one` / `fire_single_pulse` / other single-filament calls return
`{"ok": False, "dead": True, ...}` immediately if asked to operate on a
dead filament — they do NOT raise (see
[Error handling](../CT_SIMPLE_CONTROL_README.md#error-handling--read-this-first)).

```python
ct.set_dead([3, 7, 12, 55], reason="burnt emitters")  # replace the whole mask
ct.add_dead(20, 21, reason="HV switch stuck closed")  # add individual ones
ct.remove_dead(7)                                     # repaired — un-block it
ct.dead                        # frozenset of YOUR indices (backend-held)
ct.dead_details()              # ... with {reason, by, at} for each
print(ct.dead)                 # {3, 12, 20, 21, 55}
```

Every filament can also carry a free-text **note** (what was seen, what was
swapped, why it is dead), by physical number, kept on the backend's disk with
who and when. Notes decide nothing, so writing one needs no lease. The GUI's
**Filaments** card shows all 96 with their dead state and note, and edits both.

```python
ct.set_filament_note(26, "emits ~30 % low since 2026-11-02; sub-board swapped 11-05")
ct.filament_notes()["notes"][26]   # {"note": ..., "by": ..., "at": ...}
ct.set_filament_note(26, "")       # delete it
```

### Bake-out (after the tube was opened)

A backend job, so it needs no script, terminal or open browser: every
filament rests at its CC IDLE and takes a turn at a fixed voltage for a few
seconds, around the ring, ONE at a time, round and round. The vacuum sets the
pace -- a turn waits while the pressure is above `pause_above` (until it is
under `resume_below`) and is cut short above `cut_above` (defaults 0.5 / 0.4
/ 0.8 x the vacuum limit), so the vacuum latch is never what paces it; a
latched trip stops it. No HV is touched. GUI: the **Bake-out** card. CSV per
run in `logs/bake/`, and a summary per cycle with the gassiest five.

```python
ct.bake_start(5000, 5, 1000, skip=[26],          # 5 V for 5 s each, IDLE 1 A between
              pause_above=1.4e-5, resume_below=1.2e-5, cut_above=1.7e-5)
ct.bake_status()["cycles"][-1]                    # {"ok", "turns", "vac_peak", "gassiest": [...]}
ct.bake_stop()                                    # current turn ends now, back to IDLE
```
