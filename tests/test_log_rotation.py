"""backend.log rotation never drops log lines (2026-12-10: on Windows the
midnight rename failed -- another process had the file open -- and the stdlib
handler then retried and failed on EVERY record: nothing logged from 00:00)."""
import _path  # noqa: F401
import logging
import os
import tempfile
import time
from pathlib import Path

from ct.server._common import _DailySizeRotatingHandler

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  -- {detail}"))
    if not cond:
        FAILS.append(name)


def make(d: Path):
    h = _DailySizeRotatingHandler(d / "backend.log", max_bytes=4_000_000, backup_count=14, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(message)s"))
    lg = logging.getLogger(f"t{time.monotonic_ns()}")
    lg.propagate = False
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    return h, lg


def rename_fails(src, dst):
    raise PermissionError(32, "The process cannot access the file because it is being used by another process")


# 1. Rename fails at "midnight": copy + truncate, every line kept.
with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    h, lg = make(d)
    lg.info("before midnight")
    h.rotate = rename_fails
    h.rolloverAt = int(time.time()) - 1           # it is past midnight
    for i in range(5):
        lg.info(f"after midnight {i}")
    files = sorted(p.name for p in d.iterdir())
    cur = (d / "backend.log").read_text(encoding="utf-8")
    old = [p for p in d.iterdir() if p.name != "backend.log"]
    oldtxt = old[0].read_text(encoding="utf-8") if old else ""
    check("rename refused: yesterday's lines copied to the dated file", len(old) == 1 and "before midnight" in oldtxt,
          files)
    check("...and every line after midnight is in backend.log", all(f"after midnight {i}" in cur for i in range(5))
          and "before midnight" not in cur and "rename failed" in cur, cur)
    check("...next rollover is the next midnight, not every record", h.rolloverAt > time.time() + 60, h.rolloverAt)
    h.close()

# 2. Copy fails too: keeps writing the same file, retries later; nothing lost.
with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    h, lg = make(d)
    lg.info("before midnight")
    h.rotate = rename_fails
    import shutil as _sh
    real_copy = _sh.copyfile
    import ct.server._common as C
    C.shutil.copyfile = lambda a, b: (_ for _ in ()).throw(PermissionError(32, "busy"))
    try:
        h.rolloverAt = int(time.time()) - 1
        for i in range(5):
            lg.info(f"after midnight {i}")
    finally:
        C.shutil.copyfile = real_copy
    cur = (d / "backend.log").read_text(encoding="utf-8")
    check("rename and copy refused: all lines still in backend.log",
          "before midnight" in cur and all(f"after midnight {i}" in cur for i in range(5)), cur)
    check("...retried ROLL_RETRY_S later (not on every record)",
          abs(h.rolloverAt - (time.time() + h.ROLL_RETRY_S)) < 5 and cur.count("rename failed") == 1,
          (h.rolloverAt - time.time(), cur.count("rename failed")))
    h.close()

# 3. A normal rollover still renames.
with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    h, lg = make(d)
    lg.info("day 1")
    h.rolloverAt = int(time.time()) - 1
    lg.info("day 2")
    names = sorted(p.name for p in d.iterdir())
    check("normal rollover: dated file + fresh backend.log", len(names) == 2
          and (d / "backend.log").read_text(encoding="utf-8").strip() == "day 2", names)
    h.close()

print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: {FAILS}'}")
raise SystemExit(1 if FAILS else 0)
