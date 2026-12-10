#!/usr/bin/env python3
"""GUI dead/power-state display and readable batch errors, offline:
- the raw proxies (/api/cmd, /api/power-cmd) refuse to power a DEAD filament
  and refuse STOP->ACTIVE, naming the board; STOP/SLEEP and non-power
  commands pass; an accepted command is tracked by the ladder;
- board-snapshot rows carry fid / dead / dead_reason / power_state, with the
  firmware's state preferred and the backend's as fallback;
- a failed batch power command reads as a sentence naming each board and why.

    python3 tests/test_gui_dead_and_errors.py
"""

import _path  # noqa: F401

import os

os.environ.setdefault("CT_NO_AUTO_UPDATE", "1")
os.environ["CT_NO_AUTO_CONNECT"] = "1"

import ct.server._server as S  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def board_of(fid):
    c0, ch, pos, _ = S.filament_to_board(fid)
    return c0, ch, pos


S.LAST_POWER_STATE.clear()
# pick two filaments on controller 1 from the live mapping
fids = [f for f in range(S.FILAMENT_COUNT) if board_of(f)[0] == 0 and board_of(f)[1] is not None][:3]
dead_f, live_f, other_f = fids
S.DEAD_FIDS.clear()
S.DEAD_FIDS[dead_f] = {"reason": "open circuit (2 mA capped)", "by": "test"}
_, dch, dpos = board_of(dead_f)
_, lch, lpos = board_of(live_f)

# --- raw proxy guard -----------------------------------------------------------
single = lambda ch, pos, **kw: {"target": "single", "channel": ch, "mux_port": pos, **kw}
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(dch, dpos, state=4, arg=1500))
check("IDLE on a dead filament is refused", ref and ref.get("refused"), str(ref))
check("...and the error names the board and the reason",
      ref and f"CH{dch + 1}.{dpos + 1}" in ref["error"] and "open circuit" in ref["error"]
      and "nothing was sent" in ref["error"], ref and ref["error"])
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(dch, dpos, state=1))
check("STOP on a dead filament is allowed", ref is None)
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(dch, dpos, state=4, arg=1500,
                                                                allow_dead=True))
check("allow_dead: IDLE on a dead filament passes (the include-dead test option)", ref is None, str(ref))
S.LAST_POWER_STATE.pop(dead_f, None)
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(dch, dpos, state=5, arg=2600,
                                                                allow_dead=True))
check("allow_dead never waives the ACTIVE ladder", ref and "ACTIVE" in ref["error"], str(ref))
ref, _, _ = S._raw_power_guard(1, "CH_SET_TPS_ENABLE", single(dch, dpos, enable=True))
check("TPS enable on a dead filament is refused", ref is not None)
ref, _, _ = S._raw_power_guard(1, "CH_SET_TPS_ENABLE", single(dch, dpos, enable=False))
check("TPS disable on a dead filament is allowed", ref is None)
ref, _, _ = S._raw_power_guard(1, "CH_GET_INA219", single(dch, dpos))
check("a read is never guarded", ref is None)

MASK = [0] * 8
MASK[dch] |= 1 << dpos
MASK[lch] |= 1 << lpos
body = {"board_mask": list(MASK), "state": 3}
ref, got, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", body)
check("board_mask with one dead board: the dead one taken out, the rest sent (2026-10-30)",
      ref is None and not (body["board_mask"][dch] >> dpos) & 1
      and (body["board_mask"][lch] >> lpos) & 1 and dead_f not in got and live_f in got, (ref, body))
check("...and the reply names it", any(f"filament {dead_f}" in x for x in body.get("_dead_skipped", [])),
      body.get("_dead_skipped"))
ONLY = [0] * 8
ONLY[dch] |= 1 << dpos
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", {"board_mask": ONLY, "state": 3})
check("board_mask of only dead boards: refused, nothing sent", ref and ref.get("refused"), str(ref))
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE",
                               {"channel": dch, "mux_port": dpos, "state": 4, "arg": 1500})
check("/api/cmd single form (no target, no board_mask) is guarded too", ref and ref.get("refused"),
      str(ref))

# --- the firmware's reply decides ok (2026-10-30: a batch VOLTAGE with every CH3
# board failed came back ok:true and the GUI said "VOLTAGE -> 47 boards") ---
BOARD_MASK = [0] * 8
BOARD_MASK[dch] |= 1 << dpos
BOARD_MASK[lch] |= 1 << lpos
APPLIED = [0] * 8
APPLIED[lch] |= 1 << lpos
FAILED = [0] * 8
FAILED[dch] |= 1 << dpos
resp = {"status": "BUS_ERROR", "raw": [0x0B] + BOARD_MASK + APPLIED + FAILED + [6, 0x98, 0x08]}
out, done = S._power_reply(1, "CH_SET_POWER_STATE", {"board_mask": BOARD_MASK}, resp, [dead_f, live_f])
check("partial batch: not ok, the failed board named, the applied one kept",
      not out["ok"] and out.get("failed") and f"filament {dead_f}" in out["failed"][0]
      and done == [live_f] and out.get("applied") == 1, (out, done))
resp = {"status": "OK", "raw": [0] + BOARD_MASK + BOARD_MASK + [0] * 8 + [6, 0x98, 0x08]}
out, done = S._power_reply(1, "CH_SET_POWER_STATE", {"board_mask": BOARD_MASK}, resp, [dead_f, live_f])
check("whole batch applied: ok, both recorded", out["ok"] and sorted(done) == sorted([dead_f, live_f]),
      (out, done))
out, done = S._power_reply(1, "CH_SET_POWER_STATE", single(lch, lpos, state=4),
                           {"status": "BUS_ERROR", "raw": [0x0B, lch, lpos, 0, 4, 0, 0]}, [live_f])
check("single board refused by the firmware: not ok, nothing recorded",
      not out["ok"] and not done and "did not apply" in out["error"], (out, done))

ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(lch, lpos, state=5, arg=2600))
check("STOP->ACTIVE (state unknown) is refused", ref and "ACTIVE" in ref["error"], str(ref))
S.note_power_state([live_f], S.POWER_STATE_STANDBY)
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(lch, lpos, state=5, arg=2600))
check("STANDBY->ACTIVE is refused", ref and "STANDBY" in ref["error"], str(ref))
S.note_power_state([live_f], S.POWER_STATE_IDLE, {live_f: 1500})
# No vacuum reading -> refused (the interlock: an unknown vacuum is not a good one).
ref, _, _ = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(lch, lpos, state=5, arg=2600))
check("IDLE->ACTIVE with no vacuum reading: refused by the vacuum interlock",
      ref and "vacuum interlock" in ref["error"], str(ref))
# A fresh, good reading from the gauge (control2 relays it).
S._spellman_on_message({"type": "pressure_point", "data": {"pressure_torr": 5.9e-6, "raw": "VAC=5.9e-06"}},
                       S.time.monotonic())
ref, fl, st = S._raw_power_guard(1, "CH_SET_POWER_STATE", single(lch, lpos, state=5, arg=2600))
check("IDLE->ACTIVE is allowed, with the fid and state to track",
      ref is None and fl == [live_f] and st == 5, f"{ref} {fl} {st}")

# --- board rows ----------------------------------------------------------------
rows = [{"channel": ch, "mux_port": m, "label": f"CH{ch + 1}.{m + 1}", "power_state": None}
        for ch in range(8) for m in range(8)]
for r in rows:
    if (r["channel"], r["mux_port"]) == (lch, lpos):
        r["power_state"] = S.POWER_STATE_SLEEP           # firmware says SLEEP
S.LAST_POWER_STATE.clear()
S.note_power_state([live_f], S.POWER_STATE_IDLE, {live_f: 1500})   # backend thinks IDLE
_, och, opos = board_of(other_f)
S.note_power_state([other_f], S.POWER_STATE_STANDBY)
S._annotate_board_rows(1, rows)
by = {(r["channel"], r["mux_port"]): r for r in rows}
d, lv, ot = by[(dch, dpos)], by[(lch, lpos)], by[(och, opos)]
check("dead row flagged with its reason", d["dead"] and "open circuit" in (d["dead_reason"] or ""))
check("row carries its fid", lv["fid"] == live_f)
check("firmware state wins over the backend's",
      lv["power_state_name"] == "SLEEP" and lv["power_state_src"] == "firmware", str(lv))
check("backend state used when the firmware gave none",
      ot["power_state_name"] == "STANDBY" and ot["power_state_src"] == "backend", str(ot))
check("no state anywhere -> None, not STOP", d["power_state"] is None)

# --- readable batch error ------------------------------------------------------
out = {"ok": False, "applied": 1, "failed": [live_f], "excluded": [], "ladder_blocked": [other_f]}
results = {"1": {"ok": False, "ladder_reasons": {str(other_f): "currently at STANDBY; ACTIVE may only be entered from IDLE(4)"},
                 "dead_skipped": [dead_f]},
           "2": {"ok": False, "error": "running — disarm first"}}
msg = S._prep_summary(S.POWER_STATE_ACTIVE, None, out, results)
print("   summary:", msg)
check("summary leads with the state and the count", msg.startswith("ACTIVE: 1 of 2 applied"), msg)
check("failed board named with a reason",
      f"Power 1 CH{lch + 1}.{lpos + 1} (filament {live_f})" in msg and "Power 1 is not connected" in msg, msg)
check("ladder refusal carries its reason", "refused — currently at STANDBY" in msg, msg)
check("controller-level error included", "Power 2: running — disarm first" in msg, msg)
check("dead ones listed as left off on purpose", "marked dead, left off on purpose" in msg, msg)

# --- /api/filament-prep end to end: a dead filament in an "all" batch -------
# The GUI's "Standby all" asks for all 96; the dead ones are skipped on
# purpose and must not turn the batch into a failure ("no board answers").
import json  # noqa: E402
import threading  # noqa: E402
import urllib.request  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


class _Cl:
    connected = True


class _Link:
    client = _Cl()
    name = "Power 1"

    def request(self, *a, **k):
        return {}


def _fake_prep(link, c0, state, fids, currents=None, default_arg=0, channels=None, allow_dead=False,
               idle_v=False):
    mine = [f for f in fids if board_of(f)[0] == c0]
    dead = [f for f in mine if f in S.DEAD_FIDS]
    live = [f for f in mine if f not in S.DEAD_FIDS]
    return {"controller": c0, "ok": True, "applied": len(live), "failed": [], "state": state,
            "landed": live, "touched": live, "dead_skipped": dead, "not_this_controller": [],
            "unslotted": [], "ladder_blocked": [], "ladder_reasons": {}}


S.prep_filaments = _fake_prep
S.decode_shv_status = lambda r: {"state": 0}
S.CONTROLLERS.clear()
S.CONTROLLERS[1] = _Link()
srv = ThreadingHTTPServer(("127.0.0.1", 0), S.CtHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
want = [f for f in range(S.FILAMENT_COUNT) if board_of(f)[0] == 0 and board_of(f)[1] is not None]
req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/filament-prep",
                             data=json.dumps({"state": 3, "filaments": want}).encode(),
                             headers={"Content-Type": "application/json", "X-CT-Client": "test"})
r = json.loads(urllib.request.urlopen(req, timeout=10).read())
check("batch including a dead filament is ok", r.get("ok") is True, str(r.get("error") or r)[:300])
check("...the dead one is not 'excluded'", dead_f not in (r.get("excluded") or []), str(r.get("excluded")))
check("...and the summary says it was left off on purpose",
      "marked dead, left off on purpose" in (r.get("summary") or ""), r.get("summary"))
seen = {}


def _spy_prep(link, c0, state, fids, currents=None, default_arg=0, channels=None, allow_dead=False,
              idle_v=False):
    seen["allow_dead"] = allow_dead
    return _fake_prep(link, c0, state, fids, currents, default_arg, channels)


S.prep_filaments = _spy_prep
req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/filament-prep",
                             data=json.dumps({"state": 3, "filaments": want, "allow_dead": True}).encode(),
                             headers={"Content-Type": "application/json", "X-CT-Client": "test"})
json.loads(urllib.request.urlopen(req, timeout=10).read())
check("filament-prep hands allow_dead through", seen.get("allow_dead") is True, str(seen))
S.prep_filaments = _fake_prep


def _fake_grid(link, c0, fids, on, force):
    mine = [int(f) for f in fids if board_of(f)[0] == c0]
    dead = [f for f in mine if f in S.DEAD_FIDS] if on else []
    live = [f for f in mine if f not in dead]
    return {"controller": c0, "ok": True, "applied": live, "failed": [], "mismatched": [],
            "touched": live, "dead_skipped": dead, "not_this_controller": [], "unslotted": []}


S.hv_grid_set = _fake_grid
S.note_grid_commanded = lambda *a, **k: None
req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/hv-grid",
                             data=json.dumps({"on": True, "filaments": want}).encode(),
                             headers={"Content-Type": "application/json", "X-CT-Client": "test"})
r = json.loads(urllib.request.urlopen(req, timeout=10).read())
check("HV grid ON including a dead filament is ok", r.get("ok") is True, str(r.get("error") or r)[:300])
S.hv_grid_set = lambda link, c0, fids, on, force: {**_fake_grid(link, c0, fids, on, force),
                                                    "ok": False, "failed": [live_f]}
r = json.loads(urllib.request.urlopen(req, timeout=10).read())
check("a real HV grid failure reads as a sentence naming the board",
      not r.get("ok") and f"CH{lch + 1}.{lpos + 1}" in (r.get("error") or ""), str(r.get("error")))
print("   hv-grid error:", r.get("error"))


def _dead(body):
    req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/dead-fids",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-CT-Client": "script"})
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


# A script re-asserting the dead list at start-up must not wipe the reasons it
# was marked with (2026-10-06: every reason became "heat-short survey ...").
S.DEAD_FIDS.clear()
S.DEAD_FIDS[dead_f] = {"reason": "open circuit (2 mA capped)", "by": "gui", "at": "2026-10-05"}
_dead({"op": "set", "fids": [dead_f, other_f], "reason": "script boilerplate"})
check("set keeps an already-dead filament's original reason",
      S.DEAD_FIDS[dead_f].get("reason") == "open circuit (2 mA capped)"
      and S.DEAD_FIDS[dead_f].get("by") == "gui", str(S.DEAD_FIDS.get(dead_f)))
check("set gives a newly dead filament this call's reason",
      S.DEAD_FIDS[other_f].get("reason") == "script boilerplate", str(S.DEAD_FIDS.get(other_f)))
# A set must not drop an entry that carries a written reason (2026-12-02: a
# script's set at start-up dropped 18/19, then the run fired them). Only an
# explicit op "remove" takes it off. A placeholder-reason entry still goes.
r = _dead({"op": "set", "fids": [other_f], "reason": "again"})
check("set keeps a reasoned entry it leaves out, and says so",
      dead_f in S.DEAD_FIDS and S.DEAD_FIDS[dead_f].get("reason") == "open circuit (2 mA capped)"
      and r.get("kept") == [dead_f] and dead_f in r.get("dead", []), str(r))
third_f = live_f
S.DEAD_FIDS[third_f] = {"reason": "(no reason recorded \u2014 set by ct_simple_control)",
                        "by": "ct_simple_control", "at": "2026-12-02"}
r = _dead({"op": "set", "fids": [other_f], "reason": "again"})
check("set still removes a placeholder-reason entry it leaves out",
      third_f not in S.DEAD_FIDS and dead_f in S.DEAD_FIDS, str(r))
r = _dead({"op": "remove", "fids": [dead_f]})
check("op remove takes a reasoned entry off", dead_f not in S.DEAD_FIDS and not r.get("kept"), str(r))
srv.shutdown()

S.DEAD_FIDS.clear()
S.LAST_POWER_STATE.clear()
print("\nALL PASS" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
raise SystemExit(1 if FAILS else 0)
