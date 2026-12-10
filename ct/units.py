"""Unit conversion factors -- defined ONCE for the backend, the client and (generated
from this file) the web GUI.

Until 2026-12-10 MS_PER_S, US_PER_MS, MA_PER_A, MV_PER_V ... were written out
in a dozen modules (and their JS twins). The values are fixed by the SI
prefixes; what matters is that there is one place to import them from.
"""
from __future__ import annotations

MS_PER_S = 1000.0
"""Milliseconds per second. source: SI. unit: ms/s."""
US_PER_MS = 1000
"""Microseconds per millisecond. source: SI. unit: us/ms."""
US_PER_S = 1_000_000
"""Microseconds per second. source: SI. unit: us/s."""
MA_PER_A = 1000.0
"""Milliamps per amp. source: SI. unit: mA/A."""
MV_PER_V = 1000.0
"""Millivolts per volt. source: SI. unit: mV/V."""
SECONDS_PER_HOUR = 3600.0
"""Seconds per hour. source: SI. unit: s/h."""
PERCENT = 100.0
"""Percent per unit fraction. source: definition. unit: %."""
S_PER_MIN = 60
"""Seconds per minute. source: SI. unit: s/min."""
