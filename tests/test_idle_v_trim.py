"""Voltage IDLE is held at a CURRENT: the start guess and the trim loop.

Offline, a fake filament whose resistance rises with its current.
    python tests/test_idle_v_trim.py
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

def amps(mv, r0=1.35, k=0.55):
    """mA of a filament at mv: R = r0 * (1 + k * I[A]) -- hotter, higher R."""
    i = 0.5
    for _ in range(60):
        i = (mv / 1000.0) / (r0 * (1 + k * i))
    return int(round(i * 1000))

# table learned at 1000 mA (as on the rig, 2026-11-23)
F = 12
mv1000 = next(v for v in range(800, 4000) if amps(v) >= 970)
S.IDLE_MV_TABLE.clear(); S.IDLE_MV_TABLE[F] = {"mV": mv1000, "mA": amps(mv1000), "at_mA": 1000}
S.IDLE_VOLT_NOW.clear(); S.IDLE_V_TARGET_MA.clear(); S._IDLE_V_TRIM.clear()
S.LAST_POWER_STATE.clear(); S.ACTIVE_DEADLINES.clear()
saved = []; S._idle_mv_save = lambda: saved.append(dict(S.IDLE_MV_TABLE)) and None
S.log.setLevel(logging.INFO); lines = []; h = logging.Handler(); h.emit = lambda r: lines.append(r.getMessage()); S.log.addHandler(h)

class Cl: connected = True
class Link: client = Cl()
S.CONTROLLERS.clear(); S.CONTROLLERS[2] = Link()
S.board_monitor_snapshot = lambda cid: {"run_owns": False}
sent = []
def prep(link, c0, state, fils, currents=None, idle_v=False):
    f = fils[0]; v = currents[f]; sent.append(v)
    S.IDLE_VOLT_NOW[f] = v
    return {"landed": [f]}
S.prep_filaments = prep
S._idle_v_readings = lambda: {f: (v, amps(v), 1) for f, v in S.IDLE_VOLT_NOW.items()}

# the start guess for 1200 mA: scaled, and LOW (never overshoots)
got, err = S.idle_mv_for([F], 1200)
g = int(got[F])
check(err is None and mv1000 < g, f"guess for 1200 mA above the 1000 mA voltage ({mv1000} -> {g} mV)")
check(amps(g) < 1200, f"guess lands below target ({amps(g)} mA), never above")
S.idle_target_set([F], 1200)
S.IDLE_VOLT_NOW[F] = g

# busy: a filament heating -> no trim at all
S.LAST_POWER_STATE[5] = (S.POWER_STATE_ACTIVE, 0.0)
for t in range(0, 60, 1):
    S._idle_v_trim_tick(1000.0 + t)
check(not sent, "nothing trimmed while another filament is ACTIVE")
S.LAST_POWER_STATE.clear()

t = 2000.0
for _ in range(400):
    S._idle_v_trim_tick(t); t += 1.0
final = S.IDLE_VOLT_NOW[F]
check(abs(amps(final) - 1200) <= 18, f"converged: {final} mV -> {amps(final)} mA (target 1200)")
steps = [b - a for a, b in zip([g] + sent, sent)]
check(sent and max(abs(x) for x in steps) <= S.IDLE_V_TRIM_MAX_STEP_MV, f"every step <= 120 mV ({steps})")
check(all(amps(v) <= 1200 * 1.02 for v in sent), "never above the target by more than 2 %")
ent = S.IDLE_MV_TABLE[F]
check(ent["mV"] == final and ent["at_mA"] == 1200 and saved, "table updated to the new voltage, saved")
check(any("on target" in l for l in lines), "convergence logged")

# a later request at 1200 starts from the trimmed table entry itself
got, _ = S.idle_mv_for([F], 1200)
check(int(got[F]) == final, "next voltage IDLE at 1200 mA starts at the learned voltage")

# no target given: held at the current its entry was learned at (1200 now)
S.IDLE_V_TARGET_MA.clear(); n = len(sent)
for _ in range(60):
    S._idle_v_trim_tick(t); t += 1.0
check(len(sent) == n, "on target already: no more writes")

# leaving voltage IDLE drops the target
S.idle_target_set([F], 900); S.IDLE_VOLT_NOW.pop(F)
S._idle_v_trim_tick(t)
check(F not in S.IDLE_V_TARGET_MA, "target dropped when it leaves voltage IDLE")

# bad target refused
check(S.idle_target_from({"idle_target_ma": 99999})[1] is not None, "target above the IDLE ceiling refused")
check(S.idle_target_from({"idle_target_ma": "x"})[1] is not None, "non-number target refused")
print("ALL PASS" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
