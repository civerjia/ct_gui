"""The emission current limit (DS3502 ei) is put back after an STM32 restart,
and after an ESP32 restart (the ESP32 zeroes the pots once the STM32 answers).

Offline: a fake STM32 whose wipers go to 0 on reset.   python tests/test_ei_restore.py
"""
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ct.server import _server as s  # noqa: E402

tmp = Path(tempfile.mkdtemp())
s.EI_LIMIT_PATH = tmp / "ei_limit.json"
s.EI_RESTORE_TRY_S = 3.0
s.EI_RESTORE_POLL_S = 0.01
s.EI_RESTORE_HOLD_S = 0.05
lines = []
h = logging.Handler(); h.emit = lambda r: lines.append(r.getMessage()); s.log.addHandler(h)

FAKE_WIPERS = {"10.0.0.2": {"ei": 0}, "10.0.0.3": {"ei": 0}}
BOOTING = {"n": 0}
def get(host, ch):
    if BOOTING["n"] > 0:
        BOOTING["n"] -= 1
        return {"ok": False, "error": "HTTP 502: no response from STM32"}
    return {"ok": True, "wiper": FAKE_WIPERS[host][ch]}
def put(host, ch, w):
    FAKE_WIPERS[host][ch] = w
    return {"ok": True}
s.stm32_ds3502_get, s.stm32_ds3502_set = get, put

class Link:
    def __init__(self, host): self.host, self.name = host, f"Power({host})"

fails = []
def check(cond, what):
    print(("PASS " if cond else "FAIL ") + what)
    if not cond: fails.append(what)

# nothing remembered: a reset writes nothing
s._ei_restore_after_reset(Link("10.0.0.2"))
check(FAKE_WIPERS["10.0.0.2"]["ei"] == 0 and not lines, "nothing set before -> nothing written")

# set 44 on .2, the STM32 restarts (wiper 0) and is still BOOTING for 2 reads
s.ei_limit_remember("10.0.0.2", 44, "gui-1")
FAKE_WIPERS["10.0.0.2"]["ei"] = 0; BOOTING["n"] = 2
s._ei_restore_after_reset(Link("10.0.0.2"))
check(FAKE_WIPERS["10.0.0.2"]["ei"] == 44, "ei put back to 44 after the restart")
check(any("put back" in l and "ei=44" in l for l in lines), "logged with the read-back")
check(FAKE_WIPERS["10.0.0.3"]["ei"] == 0, "the other controller's STM32 untouched")

# a later setting replaces it; it survives a backend restart (on disk)
s.ei_limit_remember("10.0.0.2", 30, "gui-2")
check(s._ei_load()["10.0.0.2"]["wiper"] == 30, "latest value kept on disk")

# the write never lands: an ERROR, not silence
lines.clear(); s.stm32_ds3502_set = lambda host, ch, w: {"ok": False, "error": "nak"}
FAKE_WIPERS["10.0.0.2"]["ei"] = 0
s._ei_restore_after_reset(Link("10.0.0.2"))
check(any("NOT put back" in l for l in lines), "failure is logged as an error")

# --- ESP32 restart (2026-12-10: an ESP32 update left ei at 0) ---------------
import threading, time, types  # noqa: E402
from ct.server._link import ControllerLink  # noqa: E402
s.stm32_ds3502_set = put
hooked = []
fake = types.SimpleNamespace(name="Power(10.0.0.3)", host="10.0.0.3", _last_hb_count=None, _esp_restarts=0,
                             esp_restart_hooks=[lambda link: hooked.append(link.host)])
for n in (10, 11, 12):
    ControllerLink._note_esp_restart(fake, {"heartbeat_count": n})
check(not hooked, "heartbeat count growing: no restart")
ControllerLink._note_esp_restart(fake, {"heartbeat_count": 0})
time.sleep(0.05)
check(hooked == ["10.0.0.3"] and fake._esp_restarts == 1, "heartbeat count dropped: one ESP32 restart, hook run")
ControllerLink._note_esp_restart(fake, {"error": "timed out"})
ControllerLink._note_esp_restart(fake, {"heartbeat_count": 1})
time.sleep(0.05)
check(hooked == ["10.0.0.3"], "a failed read and the next count: no second restart")

# the race: put back, then the ESP32 zeroes it once more -> written again
s.ei_limit_remember("10.0.0.3", 59, "gui-3")
FAKE_WIPERS["10.0.0.3"]["ei"] = 0
ZEROED = {"done": False}
def get_race(host, ch):
    if host == "10.0.0.3" and FAKE_WIPERS[host][ch] == 59 and not ZEROED["done"]:
        ZEROED["done"] = True
        FAKE_WIPERS[host][ch] = 0          # the ESP32's boot zeroing lands after our write
    return {"ok": True, "wiper": FAKE_WIPERS[host][ch]}
s.stm32_ds3502_get = get_race
lines.clear()
s._ei_restore_after_esp_restart(types.SimpleNamespace(name="Power(10.0.0.3)", host="10.0.0.3"))
check(FAKE_WIPERS["10.0.0.3"]["ei"] == 59 and ZEROED["done"], "ZEROED again after the first write: put back again")
check(any("ESP32 restart" in l and "ei=59" in l and "2 write(s)" in l for l in lines), "logged as the ESP32 restart, 2 writes")

# set by hand meanwhile: the new value wins, the old one is not forced back
s.stm32_ds3502_get = get
FAKE_WIPERS["10.0.0.3"]["ei"] = 0
def later():
    time.sleep(0.02)
    s.ei_limit_remember("10.0.0.3", 20, "gui-4")
    FAKE_WIPERS["10.0.0.3"]["ei"] = 20
t = threading.Thread(target=later); t.start()
s._ei_restore_after_esp_restart(types.SimpleNamespace(name="Power(10.0.0.3)", host="10.0.0.3"))
t.join()
check(FAKE_WIPERS["10.0.0.3"]["ei"] == 20, "a limit set by hand during the restore is kept")

# only ei: ev / fv never written by the restore
check("ev" not in FAKE_WIPERS["10.0.0.2"] and "fv" not in FAKE_WIPERS["10.0.0.2"], "voltages never touched")
print("ALL PASS" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
