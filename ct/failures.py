"""A read or command that failed, answered with "unknown" -- recorded, never silent.

Most hardware reads in the backend and client fall back to an ABSENT answer
(None, {}, "not confirmed") when they fail: that is the rule (a failed read
never returns a legal-looking value). Until 2026-12-10 161 of those fallbacks
also threw the exception away, so a dead link, a decode error and a plain bug
(KeyError, TypeError) looked the same and left no trace. note_failure() keeps
the fallback and writes the failure to the log: once per place per
FAILURE_LOG_INTERVAL_S with the number of repeats in between (the board
monitor reads every second; a link that is down must not flood the log), and
with the traceback when the exception is not a link / I/O error -- that one is
most likely a bug.
"""
from __future__ import annotations

import logging
import threading
import time

FAILURE_LOG_INTERVAL_S = 300.0
"""The same place's failures are logged at most once this often (the rest are
counted and reported with the next line). source: design choice -- the board
monitor polls every ~1 s, five minutes keeps a dead link to one line. unit: s."""

EXPECTED_FAILURES = (OSError, TimeoutError, RuntimeError, ValueError, ConnectionError)
"""Exception types a link / device / file read raises in normal operation (the
link raises RuntimeError for "not connected" and "send failed", TimeoutError
for a late reply, ValueError for a bad frame). Anything else at a fallback is
logged with its traceback as a probable bug."""

_LOG = logging.getLogger("ct_gui")
"""The backend's logger (backend.log); a client outside the backend has no
handler on it and logging's last resort prints warnings to stderr."""
_LOCK = threading.Lock()
"""Guards _SEEN (any thread can fail)."""
_SEEN: dict[str, list] = {}
"""where -> [failures since the last log line, monotonic time of that line]."""


def note_failure(where: str, exc: BaseException) -> None:
    """Record that `where` failed with `exc` and fell back to "unknown".

    `where` names the place and what it was reading ("board monitor: health
    P1"); the same `where` is rate-limited, different ones are not."""
    now = time.monotonic()
    with _LOCK:
        seen = _SEEN.setdefault(where, [0, None])
        seen[0] += 1
        if seen[1] is not None and now - seen[1] < FAILURE_LOG_INTERVAL_S:
            return
        repeats, seen[0], seen[1] = seen[0], 0, now
    more = f" ({repeats} times since the last report)" if repeats > 1 else ""
    if isinstance(exc, EXPECTED_FAILURES):
        _LOG.warning("%s failed: %s: %s%s", where, type(exc).__name__, exc, more)
    else:
        _LOG.error("%s failed with an unexpected %s: %s%s", where, type(exc).__name__, exc, more,
                   exc_info=(type(exc), exc, exc.__traceback__))


def failure_counts() -> dict[str, int]:
    """{where: failures not yet reported in a log line} -- for a status view."""
    with _LOCK:
        return {w: s[0] for w, s in _SEEN.items() if s[0]}
