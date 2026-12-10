"""Filament power ladder and current limits shared by the backend and the
client -- defined ONCE.

Until 2026-12-10 the server (_common.py) and the client (_base.py) each had
their own copy of PowerState, ACTIVE_FLOOR_MA, IDLE_CEILING_MA and
FILAMENT_COUNT, and the two PowerState docstrings had already drifted apart.
"""
from __future__ import annotations

import enum

FILAMENT_COUNT = 96
"""Filaments on the ring, global indices 0..95. source: rig (2 controllers x
6 channels x 8 positions). unit: filaments."""

CHANNELS_PER_CONTROLLER = 8
"""I2C mux channels on one RP2350 power controller (CH1-CH8). source: hardware. unit: channels."""

BOARDS_PER_CHANNEL = 8
"""Sub-board positions on one channel (8-way mux). source: hardware. unit: boards."""

ACTIVE_FLOOR_MA = 1500
"""ACTIVE below this is refused: it is the idle operating current, and
promoting to ACTIVE must not LOWER the current. source: firmware
kIdleCurrentMaDefault. unit: mA."""

IDLE_CEILING_MA = 2000
"""The RP2350's own IDLE ceiling (tps55289_board_constants.h kIdleMaxMilliamps),
mirrored to REFUSE: the firmware CLAMPS an over-ceiling IDLE silently, so an
IDLE 2500 mA request would come back ok and run at 2000. 1500-2000 mA is
legal for IDLE and ACTIVE both. source: RP2350 firmware. unit: mA."""


class PowerState(enum.IntEnum):
    """The power ladder, as an enum rather than six loose integers.

    IntEnum, not Enum: every one of these already travels over the wire and
    through JSON as a plain number, and an IntEnum member IS that number --
    `PowerState.SLEEP == 2` is True and json.dumps emits `2`. So this is a
    readability change with no protocol change, and the existing
    POWER_STATE_* spellings below keep working unchanged.

    Nothing here should be spelled as a bare digit again. A fallback state
    written as `2` in a config, a log line or a docstring is one nobody can
    check without going to find the table.
    """
    STOP = 1
    """Power state STOP. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""
    SLEEP = 2
    """Power state SLEEP. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""
    STANDBY = 3
    """Power state STANDBY. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""
    IDLE = 4
    """Power state IDLE. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""
    ACTIVE = 5
    """Power state ACTIVE. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""
    VOLTAGE = 6
    """Power state VOLTAGE. source: RP2350b uart_protocol.md CH_SET_POWER_STATE (0x35) state byte. unit: state code."""

    @property
    def energising(self) -> bool:
        """True if this state puts power ON the filament.

        STANDBY counts: it enables the output at the firmware's 0.8 V floor
        (~0.9 A into a real filament), so it is NOT a no-power state. STOP and
        SLEEP leave the output off.
        """
        return self >= PowerState.STANDBY

    def __str__(self) -> str:          # "SLEEP(2)" everywhere one is printed
        return f"{self.name}({self.value})"
