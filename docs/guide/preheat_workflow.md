# Pre-heat workflow example

Part of [CT_SIMPLE_CONTROL_README](../CT_SIMPLE_CONTROL_README.md) — back to the entry page.

## Pre-heat workflow example

A loop over many filaments is exactly the case where a raising API would
be dangerous — one dead or momentarily-absent filament would otherwise
crash the whole run with HV still on. This example checks `"ok"` at every
step and keeps going; `with ct.session():` is the safety net underneath
that in case anything still goes wrong.

```python
from ct_simple_control import CTClient
import time

ct = CTClient("localhost", port=8770, client_id="preheat-script")

# Known-bad boards on this bench — silently skipped by every batch call,
# and every single-filament call below returns {"ok": False, "dead": True}
# for these instead of doing anything.
ct.set_dead([6, 26, 73], reason="burnt emitters")

IDLE_CURRENTS  = {i: 1500 for i in range(48)}  # mA per filament — typical idle hold
ACTIVE_CURRENT = 2900                           # mA for the firing filament

with ct.session():                              # guaranteed HV/heat teardown on exit
    with ct.lease(ttl=300, note="preheat run"):  # the one call that DOES raise

        # 1. Ramp these 48 filaments to idle (warm pool) — filaments= scopes
        #    the batch to exactly the keys in IDLE_CURRENTS, so nothing
        #    outside that set gets silently idled at the 0 mA default.
        #    Dead filaments in the set are silently skipped.
        r = ct.idle_all(filaments=list(IDLE_CURRENTS), currents=IDLE_CURRENTS)
        if not r["ok"]:
            print(f"idle_all reported failures: {r.get('failed')}")
        time.sleep(5)   # allow heating to settle

        # 2. Set HV setpoints (LUT-based, backend owns the calculation)
        ct.set_emission_v(30)    # −30 V
        ct.set_focus_v(150)      # −150 V
        ct.set_emission_i(10)    # 10 mA

        # 3. Enable HV
        ct.enable_emission(True)
        ct.enable_focus(True)

        # 4. Fire filaments one by one — every step checked, nothing raises,
        #    a bad filament just gets logged and the loop moves on
        for fil in range(48):
            r = ct.active_one(fil, ACTIVE_CURRENT)
            if not r["ok"]:
                print(f"fil {fil}: active_one failed ({r.get('error')}), skipping")
                continue
            time.sleep(0.1)   # allow active current to settle

            result = ct.fire_single_pulse(filament=fil, width_us=1000)
            if not result["ok"]:
                print(f"fil {fil}: fire failed — {result.get('error')}")
            else:
                dur = result['records'][0]['durationUs'] if result['records'] else '?'
                print(f"fil {fil}: fired={result['fired']} duration={dur} µs")

            ct.idle_one(fil, current_ma=1500)  # demote back to idle — single-filament API

        # 5. Tear down (also happens automatically via session() above,
        #    even on error — this is just the explicit happy path)
        ct.enable_emission(False)
        ct.enable_focus(False)
        ct.hv_grid_clear_all()   # instant hardware clear
        ct.stop_all()
```
