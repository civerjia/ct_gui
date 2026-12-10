"""What the examples share: the HV values they start from, the lease they take,
and the command-line options several of them have.

Each example keeps its own heating currents at its top (they differ on
purpose); only what two or more of them share lives here.
"""
import argparse

LEASE_TTL_S = 120
"""Write lease an example takes; renewed while it runs, so only a crashed
script holds it this long. unit: s."""

EMISSION_V = 200.0
"""Emission voltage an example sets when it turns HV on. unit: V."""
EMISSION_LIMIT_MA = 80.0
"""Emission current limit set with it. unit: mA."""
FOCUS_V = 350.0
"""Focus voltage an example sets when it turns HV on. unit: V."""

# -- one heated shot (fire_steps, fire_voltage_mode) --
SHOT_WIDTH_US = 7000
"""Pulse width of a single heated shot. unit: us."""
IDLE_SETTLE_S = 15.0
"""IDLE settle before the first shot (and between shots). unit: s."""
IDLE_REACH_TIMEOUT_S = 30
"""Longest wait for a filament to reach IDLE with verify=True. unit: s."""
PULSE_INTERVAL_MS = 100
"""Spacing of the simulated edges (one pulse here, so only a bound). unit: ms."""
MAX_ON_MS = 165
"""Firmware cap on one pulse; the arm refuses a wider one. unit: ms."""
SHOT_TOTAL_MS = 6000
"""Firmware bound on the run, from arming. unit: ms."""
SHOT_WAIT_S = 6.0
"""Host-side wait for the pulse to finish. unit: s."""
BG_GAP_US = 100.0
"""Measured pulse: the background is read this long after the pulse (the client default is
200; the examples show the knob). unit: us."""


def add_hv_args(ap: argparse.ArgumentParser) -> None:
    """--emission-v / --emission-ma / --focus-v, defaulting to the values above."""
    ap.add_argument("--emission-v", type=float, default=EMISSION_V, help="emission voltage, V")
    ap.add_argument("--emission-ma", type=float, default=EMISSION_LIMIT_MA, help="emission current limit, mA")
    ap.add_argument("--focus-v", type=float, default=FOCUS_V, help="focus voltage, V")


def add_heating_args(ap: argparse.ArgumentParser, *, idle_ma: float, width_us: int,
                     active_ma: float | None = None) -> None:
    """--idle-ma [--active-ma] --width-us with the example's own defaults."""
    ap.add_argument("--idle-ma", type=float, default=idle_ma, help="IDLE heating current, mA")
    if active_ma is not None:
        ap.add_argument("--active-ma", type=float, default=active_ma, help="ACTIVE heating current, mA")
    ap.add_argument("--width-us", type=int, default=width_us, help="pulse width, us")
