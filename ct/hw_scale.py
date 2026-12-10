"""Hardware scale factors shared by the backend and the client -- defined ONCE.

Both sides convert between a DS3502 wiper code and the physical value it sets;
until 2026-12-10 each kept its own copy of these numbers (server _common.py
_EM_I_FULL_MA, client _hv.py EM_I_FULL_MA, and a bare 127 in seven places).
"""
from __future__ import annotations

DS3502_WIPER_MAX = 127
"""Highest DS3502 wiper code (7-bit WR register, 0..127).
source: DS3502 datasheet. unit: code."""

EM_I_FULL_MA = 85.7
"""Emission current limit at wiper DS3502_WIPER_MAX on the "ei" DS3502 channel.
source: measured on the rig (memory ds3502-hv-setpoint-scaling, emI 85.7 mA). unit: mA."""
