"""The emission current limit (DS3502 ei) is put back after an STM32 restart.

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

# only ei: ev / fv never written by the restore
check("ev" not in FAKE_WIPERS["10.0.0.2"] and "fv" not in FAKE_WIPERS["10.0.0.2"], "voltages never touched")
print("ALL PASS" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
