"""Rig operating defaults -- defined ONCE.

The GUI takes these from the backend (GET /api/defaults) instead of writing
the numbers into its own code. Override on the backend with the environment
variable; the GUI follows without an edit.
"""
from __future__ import annotations

from ct import settings


def _int_setting(name: str) -> int:
    """The setting as an int; text that is not one falls back to its registered default."""
    try:
        return int(settings.get(name))
    except (TypeError, ValueError):
        return int(settings.REGISTRY[name][0])


IDLE_MA: int = _int_setting("CT_IDLE_MA")
"""IDLE heating current (mA) the GUI starts with (Heating "idle A", Idle all). source: bench practice, CT_IDLE_MA overrides. unit: mA."""

HV_SETTLE_MS: int = 12
"""Host-side wait between force-writing an HV switch bit and reading the 165
back: the firmware's own verify reads the switch-SENSE line the instant after
latching, racing the switch's settling. Used by the client's HV switch test
and the GUI's (served in GET /api/defaults). source: bench, switches settle
within a few ms. unit: ms."""

RETIRED_IDLE_MA: tuple[int, ...] = (1500,)
"""Values IDLE_MA had before. Per-filament GUI settings saved in a browser that
still hold one of these held the DEFAULT, not a choice, and are moved to the
current IDLE_MA when loaded. Append when IDLE_MA changes; never remove.
source: history of IDLE_MA. unit: mA."""


def as_dict() -> dict:
    """What GET /api/defaults serves."""
    return {"idle_ma": IDLE_MA, "retired_idle_ma": list(RETIRED_IDLE_MA), "hv_settle_ms": HV_SETTLE_MS}
