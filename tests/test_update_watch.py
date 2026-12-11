#!/usr/bin/env python3
"""The periodic GitHub update check, offline (GitHub mocked):
- remote_check says "available" only when GitHub's head is not what runs;
- the development copy never reports an update;
- the watch loop publishes the answer in /api/version's "update", and a
  failed check keeps the last answer instead of hiding a known update.

    python3 tests/test_update_watch.py
"""

import _path  # noqa: F401

import os

os.environ.setdefault("CT_NO_AUTO_UPDATE", "1")
os.environ["CT_NO_AUTO_CONNECT"] = "1"

from ct import update as U  # noqa: E402
import ct.server._server as S  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


HEAD = "abcdef1234567890abcdef1234567890abcdef12"
U._latest_commit = lambda: HEAD
U._is_dev_copy = lambda: False
r = U.remote_check("abcdef1")
check("same commit -> no update", r["ok"] and not r["available"], str(r))
r = U.remote_check("1234567")
check("older commit -> update available, names both",
      r["available"] and r["latest"] == "abcdef1" and r["current"] == "1234567", str(r))
r = U.remote_check(None)
check("unknown running version -> offered", r["available"], str(r))
U._is_dev_copy = lambda: True
r = U.remote_check("1234567")
check("dev copy never reports an update", not r["available"] and r.get("dev_copy"), str(r))
U._is_dev_copy = lambda: False

# --- the loop: run single iterations by making the wake-up wait raise after the
# check. The loop waits on _UPDATE_WAKE (an Event the GUI's "Check for updates"
# sets), not on time.sleep: the first wait is the start-up delay, the second
# (the wait for the next check) ends the run.
class Stop(Exception):
    pass


class OneShotWake:
    def __init__(self):
        self.n = 0

    def wait(self, timeout=None):
        self.n += 1
        if self.n > 1:
            raise Stop
        return False

    def set(self):
        pass

    def clear(self):
        pass

    def is_set(self):
        return False


def run_once(check_fn):
    U.remote_check = check_fn
    # No GUI check just happened: the loop asks GitHub itself (it reuses an
    # answer younger than UPDATE_RECHECK_MIN_S, which run 2 would otherwise get).
    S._UPDATE_CHECKED_AT[0] = 0.0
    S._UPDATE_WAKE, real = OneShotWake(), S._UPDATE_WAKE
    try:
        S._update_watch_loop()
    except Stop:
        pass
    finally:
        S._UPDATE_WAKE = real


# Announce only: applying an update (waiting for a quiet rig, restarting) is
# tests/test_auto_update.py's subject, not this one's.
S.AUTO_UPDATE = False


S.BACKEND_VERSION["commit"] = "1234567"
run_once(lambda cur: {"ok": True, "latest": "abcdef1", "current": cur, "available": True})
st = dict(S.UPDATE_STATUS)
check("loop publishes an available update", st.get("available") and st.get("latest") == "abcdef1", str(st))


def boom(cur):
    raise OSError("GitHub unreachable")


run_once(boom)
st = dict(S.UPDATE_STATUS)
check("a failed check keeps the known update and adds the error",
      st.get("available") and "unreachable" in (st.get("error") or ""), str(st))

print("\nALL PASS" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
raise SystemExit(1 if FAILS else 0)
