# CT filament & HV control

Host software for the 96-source ring CT: a **browser GUI**, a **Python API**
(`ct_simple_control`) for scripts, and the **backend** (`backend.py`) that both
of them talk to. The backend owns the connections to the two power controllers;
nothing talks to the hardware except through it.

```
  browser GUI ─┐                          ┌─ ESP32 bridge (C1, master) ─ RP2350: filament power, HV grid
               ├─ HTTP :8770 ─ backend.py ─┤                              └ STM32: HV rails, current sense
  your script ─┘   (one per bench)          └─ ESP32 bridge (C2) ────────── RP2350: filament power, HV grid
```

**API reference:** https://civerjia.github.io/ct_gui/ct/client.html -- every
method, its arguments, what it returns and how it fails, rebuilt from the code
on every push. **Client guide:** [docs/CT_SIMPLE_CONTROL_README.md](docs/CT_SIMPLE_CONTROL_README.md).
**Tests, self-tests and calibration (tutorial):** [docs/TESTS_AND_CALIBRATION.md](docs/TESTS_AND_CALIBRATION.md).
**Examples:** [examples/](examples/).

## 1. Install

```bash
git clone https://github.com/civerjia/ct_gui.git
cd ct_gui
pip install -r requirements.txt     # requests (+ matplotlib, optional, for plots)
```

Python 3.11+ and `git` on the PATH. Clone OUTSIDE a synced folder (OneDrive,
Dropbox): a sync client rewriting files under `.git` can corrupt it.

## 2. Start the backend -- once per bench

```bash
python backend.py
```

Its banner prints the address other machines use:
`shared API on http://192.168.8.165:8770`. Keep it running; it holds the
controller connections, the safety watchdog and the logs.

Only ONE backend may run per bench: each ESP32 bridge accepts a single
connection, and a second backend is refused ("bridge slot already owned").

**This bench's settings go in `state/rig_env.toml`, not in the start script.**
The backend reads it at every start, before anything else, so a setting can be
changed from another machine: edit the file (ssh/scp), then restart remotely
(`POST /api/restart`, or the GUI's Update). A variable set only in a `.bat`
needs someone at the machine to reopen the window, because a remote restart
reuses the window's original environment. The auto-update never touches
`state/`. Only `CT_*` names are accepted; values in the file win over the
environment, and a file that cannot be read stops the start with the reason.
`GET /api/version` shows what was applied (`rig_env`).

```toml
[env]
CT_PULSE_R_SENSE_OHM = "2.55"   # v3 HV board: pulse shunt 2x 5.1 ohm in parallel
CT_PULSE_ADC_VREF_V = "3.3"     # STM32 ADC reference
```

## 3. Connect the two controllers

**Automatic -- nothing to type.** On start the backend scans the LAN, connects
the bridge whose ESP32 has seen an STM32 as **Power 1** (the master) and the
other as **Power 2**, and keeps filling an empty slot in the background (every
30 s, backing off to 5 min). It never takes a bridge another client already
holds, never re-connects a slot you disconnected or connected yourself, and does
nothing while someone holds the write lease. **Scan** in the Power Controllers
card does the same immediately (`POST /api/auto-connect`). Turn the background
part off with `CT_NO_AUTO_CONNECT=1`.

By hand, if you need a specific bridge, from the GUI (**Power Controllers**
card -> **Connect**) or from Python:

```python
from ct_simple_control import CTClient
ct = CTClient("192.168.8.165")               # the BACKEND's IP, never the ESP32's
ct.connect(1, "192.168.8.242")               # controller 1 (master: STM32 + HV)
ct.connect(2, "192.168.8.203")               # controller 2
print(ct.status())                           # both "connected": True?
```

Every GUI and script then shares these connections. Do not press Connect again
in a second GUI: it re-opens the connection and interrupts everyone using it.

## 4. The GUI

Open `http://<backend IP>:8770` in a browser -- any number of tabs, on any
machine. They all read the same data (the backend reads the hardware once and
serves every tab), so extra tabs add no load to the controllers.

- **Power** panel: the 8x8 board matrix per controller (V, I, presence,
  enable/fault dots), batch power states, the HV rails and grid switches.
- **Geometry / Live**: the 96-filament ring with live heating currents; follows
  a running schedule.
- **Scan schedule**: build an emission + heating plan, download, arm, run.
- **Tests**: calibration and hardware tests (open/short, emission, MOSFETs).

Details of every panel: [GUI reference](docs/GUI_REFERENCE.md).

## 5. Python scripts

A complete, safe single-filament shot:

```python
from ct_simple_control import CTClient

ct = CTClient("192.168.8.165", client_id="my_test")    # client_id shows in the logs
F = 8                                                   # filament number

with ct.lease(ttl=120, note="emission test F8"):       # write access (see below)
    try:
        # Power ladder -- ALWAYS in this order, never skipping a step.
        ct.stop_one(F, verify=True)
        ct.sleep_one(F, verify=True)
        ct.standby_one(F, verify=True)
        print(ct.idle_one(F, current_ma=1200, verify=True))
        print(ct.active_one(F, current_ma=2000, verify=True))

        # HV
        ct.set_emission_v(200)          # V (the output is negative)
        ct.set_emission_i(80)           # mA current limit, 0..85.7
        ct.set_focus_v(350)
        ct.enable_emission(True)
        ct.enable_focus(True)

        # Fire and measure
        r = ct.fire_single_pulse(filament=F, width_us=1000, trigger="sim", measure=True)
        print(r)                                   # readable summary
        print(r["measured"][0]["emission_mams"])   # one field
    finally:
        ct.enable_emission(False)       # always: HV off, filament back to STOP
        ct.enable_focus(False)
        ct.stop_one(F, verify=True)
```

**Your script's `ct` runs inside the backend.** `CTClient(...)` returns a thin
proxy: every call is executed by the backend on a client of its own, and the
result comes back with the same type (Result, dict with int keys, frozenset,
...) and errors as the same exceptions. So the client logic is the backend's
code -- **restart the backend and every running script uses the new version at
its next call; the scripts themselves do not need restarting.** If the backend
restarts mid-script the proxy reconnects by itself, keeping the script's
filament numbering and its watchdog keepalive. If the script dies, the backend
notices within ~15 s and closes it like a crash: open `with` blocks are exited
(lease released, `session()` / `energised()` teardown run). Calls given a
function (`progress=...`, `on_armed=...`) run in the backend too: when the call
reaches the function, the backend calls it back in your script, in the calling
thread, and carries on with what it returned. An exception or Ctrl-C inside the
function unwinds the backend call (its cleanup runs). If the backend is not up
when `CTClient(...)` is built, you still get the proxy; it connects at the
first call. Older backend, or `CT_CLIENT_LOCAL=1`: the client runs in your
process, as before. If your copy of ct_gui differs from the backend's, both
sides warn (a banner on the script's stderr, a WARNING in `backend.log`) --
restart that program to load the backend's version. `GET /api/remote/sessions`
lists the scripts connected this way, with each one's `version` and `stale`.

**Things every script needs to know:**

- **Check results, don't catch exceptions.** Methods never raise for a hardware
  failure; they return `{"ok": False, "error": "..."}`. `print(r)` shows a
  readable summary, `r.raw()` the plain dict. Only a refused lease raises
  (`CTLeaseError`).
- **`verify=True`** reads the hardware back and says whether the state was
  really reached (`r["readback"]`, `r["not_reached"]`). Use it on anything that
  energises or de-energises. A batch verify does not wait for a filament that has
  stopped getting closer to its target (or has no reading) for 3 s: it is
  reported `stalled` and the rest of the batch returns as soon as it arrives.
- **The ladder is STOP -> SLEEP -> STANDBY -> IDLE -> ACTIVE**, one step at a
  time; ACTIVE is refused unless the filament is at IDLE (a cold filament must
  not see operating current). Going down (STOP) is always allowed. ACTIVE below
  1500 mA (the idle operating current) is refused too.
- **Batches:** `stop_all / sleep_all / standby_all()`,
  `idle_all(default_ma=1000)`, `active_all(...)` -- every live filament, or
  `filaments=[...]`; one frame per controller, all channels in parallel.
- **Heating time limit:** `active_one(F, 2600, active_s=20)` holds ACTIVE for
  20 s, then the **backend** returns the filament to IDLE -- at the IDLE current
  it was last given, or `then_idle_ma=1500`. The clock is in the backend, so it
  still fires if the script dies. Any later STOP/IDLE/ACTIVE for that filament
  cancels it; while a schedule is armed or running it waits for the run to end.
  `active_all(filaments=[...], default_ma=2600, active_s=20)` does the same for
  a batch. Time left: `GET /api/safety` -> `timed_active`.
- **The backend knows each filament's power state from the firmware**, so a
  backend restart no longer makes ACTIVE refuse with "power state unknown"
  while the filament is really at IDLE. A filament that left ACTIVE less than
  30 s ago may go back up while its CC loop is still settling (it is hot);
  anything colder must have settled at IDLE first.
- **Heating in VOLTAGE mode for a shot:** `fire_single_pulse(F, active_mv=7600,
  idle_ma=1200)` heats at a fixed LOAD voltage instead of an ACTIVE current: the
  RP2350 voltage loop trims the output until the measured load voltage is within
  ±150 mV and reports arrival; it arms at IDLE, waits for that arrival (up to
  `heat_timeout_s`, else not fired), fires, and drops back to `idle_ma`.
  Every pulse record carries the current and voltage it fired at
  (`heat_meas_mA`, `heat_bus_mV`, `heat_cmd_mV`), which is the data for choosing
  each filament's voltage. `voltage_one(F, mv, active_s=10, then_idle_ma=1200)`
  is the same timed hold on its own; it gets ACTIVE's guards (IDLE first,
  dead-man, back to IDLE, refused above the voltage cap).
- **Voltage-ramp slew rates are kept at 1000 / 4000 / 4000 mV/s** (below 2 V --
  the cold start -- / above 2 V / warm) on every controller. These are also the
  RP2350 firmware's defaults from fw 5051982, so a reset no longer drops to
  slower ones; older firmware is corrected within 30 s. A `set_slew_rates(...)`
  becomes the kept value. `CT_SLEW_PCT` (if set) scales every ceiling instead;
  `CT_SLEW_KEEP=0` turns it off. The output-voltage cap is kept at 11 V
  (`CT_VCAP_MV`), also the firmware default from fw 260966c.
- **The lease** (`with ct.lease(...)`) gives this script exclusive WRITE access;
  other clients' writes are refused meanwhile. Reads never need it. It expires
  on its own if the script dies.
- **Dead filaments:** `ct.set_dead([6, 26], reason="open")` -- PHYSICAL filament
  numbers, never shifted by `set_filament_order()`; kept by the
  backend, refused for anything that energises (STOP still works). `ct.dead`
  lists them.
- **External trigger:** `trigger="ext"` fires on YOUR edge. Pass `on_armed=`
  a function; it is called at the moment everything is armed -- send the
  trigger then (an earlier edge is lost). See `fire_single_pulse` in the API
  reference ("EXTERNAL TRIGGER") and [examples/external_trigger.py](examples/external_trigger.py).
- **Reading back:** `ct.read_filament_current_cached()` (heating currents, safe
  during a run), `ct.hv_status()`, `ct.read_ads_all()` (HV rails), and the
  board matrix at `/api/board-snapshot?controller=1`.
- Every call is recorded to `logs/client/ct_client_<date>.jsonl` on the
  machine the script runs on (arguments and full result).

## 6. Safety

- **Dead-man watchdog (in the backend):** a filament left at ACTIVE with no
  command for 30 s falls back to SLEEP; an HV grid switch left closed with no
  HV-grid command for 10 s opens every switch. It never turns the HV rails off
  -- that is always your call (`enable_emission(False)`). `ct.safety()` shows
  it; a running schedule holds it off.
- **During a schedule run** the firmware refuses I2C-heavy queries (they would
  disturb the run) and the backend polls only a 1 Hz status; cached readings
  stay available.
- **Always end with HV off and filaments at STOP** -- a `try/finally` as above,
  or `with ct.session():` (which also STOPs every other filament).
- Controller channels 7 and 8 are not used.

## 7. Several machines, one bench

- One backend; every other machine uses `CTClient("<backend IP>")` or a
  browser. Scripts on different machines coordinate through the lease.
- Who is connected: `http://<backend IP>:8770/api/clients`.
- The backend machine's logs, from anywhere: `ct.list_logs()`,
  `ct.read_log(tail=100)`, `ct.read_log(grep="WARNING")`,
  `ct.read_log("client/ct_client_2026-09-24.jsonl", tail=20)`.

### Moving the backend to another PC

1. **Stop the old backend first.** Each ESP32 bridge accepts ONE client;
   two backends fight over the controllers.
2. **Port.** If the new PC already serves something on 8770 (control2 does:
   the Spellman backend), start this one on another port:
   `set CT_GUI_PORT=8780`. On Windows the backend binds its port
   exclusively, so a taken port is a clear start-up error, never a shared
   port.
3. **Copy the state**, from the old copy's `state/` (filament order, dead
   list, per-filament history, vacuum limit) and `calibration/` (HV LUTs).
   Use a local clone, not a synced folder another PC also runs from --
   both would write the same state files.
4. **Spellman / vacuum.** The vacuum is read straight from the Lesker gauge's
   own WebSocket, `ws://raspberrypi5:8769` (`CT_LESKER_WS`), read-only. The
   Spellman backend's relay of the same gauge is used only while that feed is
   silent, so the vacuum interlock does not depend on the Spellman backend.
   The Spellman supply itself: on control2 (backend not on 8770) the local
   Spellman backend is tried first (`ws://127.0.0.1:8770`), then
   `ws://control2:8770`; `CT_SPELLMAN_WS` overrides both. `GET /api/vacuum`
   shows both feeds (`feeds`). The `websockets` package must be installed,
   or the vacuum interlock has no reading and refuses HV ON / ACTIVE.
5. **Point everything at the new address:** scripts (`CTClient(host, port)`),
   browser bookmarks, other programs that call the API, and any port
   forwarding to the old PC.
6. **Firewall:** allow the port for the LAN (and Tailscale if used).

## 8. Updates

`import ct_simple_control` and `python backend.py` ask GitHub which version
is current, once at start-up. If this copy is not that version, they download
it, write every file that differs, and restart the script on the new code --
never mid-run. **No git needed**: it works on a plain download, and on a clone
whose `.git` is broken (a synced folder).

- Only files that exist on GitHub are written. `calibration/`, `state/`,
  `logs/` and your own `*_local.py` scripts are never touched.
- A file you edited here is backed up to `logs/update_backup/<time>/` before
  it is overwritten (on the very first update every changed file is, since
  there is no record yet of what was installed).
- Every start prints one `[ct_update]` line: `up to date (<commit>)`, what it
  updated, or why it could not check. Updates are logged to `logs/update.log`.
- `CT_NO_AUTO_UPDATE=1` turns it off. A script warns once if the backend runs
  different code -- restart the backend (`ct.restart_backend()`) to update it.
- **A running backend updates itself.** Every 7 minutes it asks GitHub; when an
  update is there it restarts in place to apply it as soon as the rig is quiet:
  no lease held, no schedule armed or running, no script call in progress or
  `with` block open, no backend test job, the grid commanded open, and no
  filament or HV command for 5 minutes. Reads (the GUI, a script polling
  currents) do not count. It tries once per version (a restart that comes up
  still behind does not loop). What it is waiting for: `GET /api/version` ->
  `update.auto_waiting`. `CT_AUTO_UPDATE=0` turns it off (announce only);
  `CT_AUTO_UPDATE_QUIET_S` sets the quiet window.
- **Dependencies are checked before an update is applied.** The new version's
  `requirements.txt` (lines marked OPTIONAL excepted) is compared with what this
  Python has; anything missing is installed with `python -m pip install`. If
  that fails, the update is **not applied** -- the current version keeps
  running -- and the reason, with the pip command to run by hand, goes to the
  console, `logs/update.log`, `backend.log` and the GUI's red "Update FAILED"
  badge. `CT_NO_AUTO_INSTALL=1`: check only, never install. Every start also
  checks the version already here. (The backend and the Python client
  themselves need nothing beyond the standard library.)


**Restart the backend remotely** -- from any machine, e.g. to pick up an
update: `ct.restart_backend()`. It restarts in place, in the same terminal
window (it prints `[ct] backend RESTARTED -- now pid ...`), re-opens the
controller connections it had, and runs the update check on the way up. It is
refused while a schedule is armed/running or another client holds the lease.
If a start prints no `[ct_update]` line at all, the update check could not
run; since 2026-09-25 it always says why.

## 9. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `cannot reach backend http://...:8770` | backend not running, wrong IP (the banner shows it), or firewall blocking TCP 8770 |
| `master (Power 1) not connected` | connect the controllers (step 3) |
| `another client holds the write lease: X` | another script is running; wait, or check `/api/clients` |
| `bridge slot already owned by another client` | a second backend is connected somewhere; stop it |
| `version mismatch` warning | restart `backend.py` (it updates at start-up) |
| `currently at SLEEP; ACTIVE may only be entered from IDLE` | go up the ladder one step at a time |
| a filament reads `not_reached` after STOP | its channel may be unreadable -- check that board at the bench |
| HV status reads fail (`UART timeout`) | the ESP32 <-> STM32 link on controller 1; check it is powered and cabled |

## Layout

```
backend.py              start the server:  python backend.py
ct_simple_control.py    the Python API's name for scripts:  from ct_simple_control import CTClient
ct/                     the package
  client/               CTClient (the code behind ct_simple_control), one mixin per area:
                          _client (CTClient: HTTP, lease, session, watchdog, mapping...),
                          _power _hv _schedule _measure _emission _diagnostics _decode,
                          _base (Result, exceptions, PowerState, constants)
  server/               the HTTP backend (the code behind backend.py):
                          _server (routes + the state that changes at runtime),
                          _common _wire _link _mapping _access _shared _logfiles
                          _monitor _reads _safety _recording _schedule
  protocol.py           framed UART/TCP protocol to the RP2350 controllers
  update.py             self-update from GitHub at start-up
  paths.py              every directory the software uses (logs, state, web UI)
  analysis/             offline tools:  python -m ct.analysis.emission_plot --latest
web/                    the browser UI (served by the backend)
docs/                   CT_SIMPLE_CONTROL_README.md (the client guide), TODO, reports
examples/  tests/       scripts that use the API against real hardware
scripts/                maintenance (make_api_docs.sh)
logs/ state/ calibration/ recordings/ run_reports/    runtime output, git-ignored
```

The two top-level files are thin: `backend.py` starts `ct.server`, and
`ct_simple_control` IS the `ct.client` module under its old name, so existing
scripts and commands need no change. `from ct.client import CTClient` works too.

# GUI reference

What every panel of the web GUI does, the logs it keeps, and the schedule and
power panels: [docs/GUI_REFERENCE.md](docs/GUI_REFERENCE.md).
