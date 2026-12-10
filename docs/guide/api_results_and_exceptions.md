# API reference — recovery, results and exceptions

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

### Recovery and saving records

**`recover(stop_heating=False)`** — clear state a killed operation left behind:
a relay still armed, a schedule still loaded, filaments still energised.
`stop_heating=True` also de-energises what it finds.

A failed STOP is **reported, not swallowed**: `stop_heating_ok` and
`stop_heating_errors` say which controllers could not be stopped, with a
top-level error naming them. This is the call made BECAUSE something is already
wrong, so reporting the energised filaments it found while hiding that it could
not stop them would be the worst combination available.

**`save_calibration(name, data)`** — write a record to the backend's
`calibration/` directory as `<name>_<timestamp>.json` plus a flat `.csv` of
`data["curves"]`. The file lands next to `backend.py`, **not** next to the
calling script: the backend owns the disk here.

### Human-readable results

To read a result, print it — see [Reading a result](api_self_tests.md#reading-a-result).
`describe()` is for the other job: fitting a result into **one line**, of a log
or of another message (the client itself uses it to quote a failed step inside
an error).

**`describe(result)`** — Turn any result dict this client returns into one
short English sentence. Best-effort: it recognizes a result **shape** (which keys are
present), not which method produced it — so it works on a dict you've
stashed/reloaded too — and falls back to a short generic ok/error summary
for anything it doesn't recognize. Never raises.

```python
print(ct.describe(ct.active_one(5, current_ma=2900, verify=True)))
# "Filament 5 commanded to ACTIVE (2900 mA); verify: reached 2890.0 mA (target 2900.0 mA) in 1.4s."

print(ct.describe(ct.stop_one(7)))
# "Filament 7 commanded to STOP."

print(ct.describe(ct.hv_grid_set_all(on=True)))
# "Applied to 48 filament(s)."

print(ct.describe(ct.fire_single_pulse(5, num_pulses=3)))
# "Fired 3 pulse(s), schedule complete (stop reason: complete), 3 total pulses done, elapsed 118 ms."

print(ct.describe({"ok": False, "error": "controller not connected"}))
# "Failed: controller not connected"   (no trailing period on this one)
```

### Exceptions

See [Error handling](../CT_SIMPLE_CONTROL_README.md#error-handling--read-this-first) at the top of this
doc for the full picture. Short version: **almost nothing here raises.**
Every method returns `{"ok": bool, "error": str, ...}` — check `"ok"`.

| Class | Raised by | When |
|---|---|---|
| `CTLeaseError` | `acquire_lease()` / `with ct.lease():` | Another client already holds the write lock. **The one deliberate exception on the hardware path** — see below. |
| `CTError` | nothing, by default | Base class, kept for compatibility. Not raised by any method here. |
| `CTConnectionError` | nothing, by default | Kept for compatibility. A connection failure now comes back as `{"ok": False, "connection_error": True, "error": ...}` instead of raising. |
| `ValueError` | `set_filament_order()` | Raised when the 96-entry order isn't a valid one-to-one mapping — wrong length, a value outside `0..95`, or duplicates — and when a dict is passed instead of the explicit list. The message names the offending entries. Validate input you build from user data. |
| `CTTimeoutError` | nothing, by default | Kept for compatibility. `fire_single_pulse`'s poll timeout now comes back as `{"ok": False, "timeout": True, ...}` instead of raising. |

```python
from ct_simple_control import CTClient, CTLeaseError

ct = CTClient()

try:
    ct.acquire_lease(ttl=30, note="my test")
except CTLeaseError as e:
    print(f"someone else is driving: {e}")
    raise SystemExit(1)

# everything else: check "ok", don't try/except
r = ct.set_emission_v(30)
if not r["ok"]:
    print(f"HV set failed: {r['error']}")

r = ct.fire_single_pulse(filament=5, shot_wait_timeout_s=5)
if not r["ok"]:
    reason = "timed out" if r.get("timeout") else r.get("error")
    print(f"pulse did not complete: {reason}")

ct.release_lease()
```

For extra insurance beyond the non-raising design (e.g. protecting against
a bug in your *own* code, or a `Ctrl+C`), wrap your script in
[`with ct.session():`](api_lease_and_safety.md#session--guaranteed-safe-teardown) — it guarantees
HV/heating gets torn down on the way out no matter what happens inside.

---
