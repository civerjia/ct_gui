"""Voltage IDLE at a target current: CC IDLE first, its voltage taken there,
then voltage IDLE at exactly that voltage.   python tests/test_idle_v_from_cc.py
"""
import logging
import sys

import _path  # noqa: F401
import ct.server._server as S  # noqa: E402

fails = []
def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        fails.append(what)

F = 12
S.IDLE_MV_TABLE.clear(); S.IDLE_MV_TABLE[F] = {"mV": 1672, "mA": 972, "at_mA": 1000}
S.IDLE_VOLT_NOW.clear(); S.IDLE_V_PENDING.clear(); S.LAST_POWER_STATE.clear(); S.LAST_IDLE_MA.clear()
saved = []; S._idle_mv_save = lambda: saved.append(dict(S.IDLE_MV_TABLE)) and None
S.log.setLevel(logging.INFO); lines = []
h = logging.Handler(); h.emit = lambda r: lines.append(r.getMessage()); S.log.addHandler(h)
class Cl: connected = True
class Link: client = Cl()
S.CONTROLLERS.clear(); S.CONTROLLERS[2] = Link()
sent = []
def prep(link, c0, state, fils, currents=None, idle_v=False):
    sent.append((fils[0], currents[fils[0]], idle_v)); S.IDLE_VOLT_NOW[fils[0]] = currents[fils[0]]
    S.LAST_POWER_STATE[fils[0]] = (S.POWER_STATE_VOLTAGE, 0.0)
    return {"landed": [fils[0]]}
S.prep_filaments = prep
READING = {"mv": 2300, "ma": 1190}
S._idle_v_readings = lambda: {F: (READING["mv"], READING["ma"], 1)}

# the timed return with a target: back to CC IDLE at the target, pending
timed, err = S._parse_timed_active({"active_s": 30, "then_idle_voltage": True, "idle_target_ma": 1200},
                                   S.POWER_STATE_VOLTAGE, [F], allow_voltage=True)
check(err is None and timed["idle_ma"] == {F: 1200}, f"timed return goes to CC IDLE 1200 ({timed}, {err})")
check(S.IDLE_V_PENDING[F]["target"] == 1200, "pending: take the voltage at 1200 mA")

# still heating (VOLTAGE): nothing happens
S.LAST_POWER_STATE[F] = (S.POWER_STATE_VOLTAGE, 0.0)
CLOCK = {"t": 100.0}


def tick():
    """One settle tick at the fake clock, then one second on."""
    S._idle_v_settle_tick(CLOCK["t"])
    CLOCK["t"] += 1


for _ in range(10):
    tick()
check(not sent, "nothing while it is still heating")

# at CC IDLE 1200 but the current still falling: not taken
S.LAST_POWER_STATE[F] = (S.POWER_STATE_IDLE, 0.0); S.LAST_IDLE_MA[F] = 1200
for ma in (1500, 1400, 1300, 1240, 1215, 1195):
    READING["ma"] = ma; tick()
check(not sent, "not taken while the current still moves")

# on target, voltage still moving > 50 mV: not taken
READING["ma"] = 1199
for mv in (2400, 2340, 2290):
    READING["mv"] = mv; tick()
check(not sent, "not taken while the voltage still moves")

# on target and steady: taken (median of the last 3) and switched
for mv in (2281, 2276, 2279, 2277):
    READING["mv"] = mv; tick()
took = sent[0][1] if sent else None
check(len(sent) == 1 and sent[0][2] and abs(took - 2277) <= 15,
      f"switched once to voltage IDLE at the voltage read at 1200 mA ({sent})")
ent = S.IDLE_MV_TABLE[F]
check(ent["mV"] == took and ent["at_mA"] == 1200 and saved, f"table entry is the new point ({ent})")
check(F not in S.IDLE_V_PENDING, "done: no longer pending")
check(any(f"voltage IDLE {took} mV" in l for l in lines), "logged")

# never settles: it stays at CC IDLE, logged, no voltage IDLE
sent.clear(); S.IDLE_VOLT_NOW.clear()
S.idle_v_pending_add([F], 1200)
S.LAST_POWER_STATE[F] = (S.POWER_STATE_IDLE, 0.0); READING["ma"] = 900
S._idle_v_settle_tick(S.time.monotonic() + S.IDLE_V_PENDING_MAX_S + 1)
check(not sent and F not in S.IDLE_V_PENDING and any("stays at CC IDLE" in l for l in lines),
      "never settled: left at CC IDLE, said so")

# no target: the old table path, unchanged
timed, err = S._parse_timed_active({"active_s": 30, "then_idle_voltage": True},
                                   S.POWER_STATE_VOLTAGE, [F], allow_voltage=True)
check(err is None and int(timed["idle_ma"][F]) == took, "no target: voltage from the table")
check(S.idle_target_from({"idle_target_ma": 99999})[1] is not None, "target above the IDLE ceiling refused")
print("ALL PASS" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
