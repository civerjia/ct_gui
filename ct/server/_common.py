"""backend: constants, opcodes, power states, logging setup.

Moved verbatim out of _server.py. It reads no global that is reassigned at
runtime (those, and everything that reads them, stay in _server.py), so a
star-imported name here can never be a stale copy.
"""
from __future__ import annotations
import copy
import csv
import enum
import datetime
import json
import logging
import logging.handlers
import os
import shutil
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from ct.protocol import (
    BRIDGE_PORT,
    TYPE_NAMES,
    TcpProtocolClient,
    build_command_payload,
    fetch_bridge_info,
    fetch_stm32_status,
    fetch_wifi_diag,
    mark_low_priority,
    scan_for_bridge,
    sync_post_fire,
    sync_post_config,
    sync_post_abort,
    sync_post_burst,
    sync_get_burst_status,
    sync_post_burst_stop,
    sync_get_status,
    adc_get_burst,
    adc_spi_shot_arm,
    adc_spi_shot_data,
    adc_ring_start,
    adc_ring_stop,
    adc_ring_peek,
    adc_ring_window,
    adc_ring_window_data,
    adc_pulse_arm,
    adc_pulse_diag,
    adc_ready_arm,
    adc_ready_disarm,
    adc_ready_renew,
    adc_ready_status,
    adc_pulse_disarm,
    primary_local_ip,
    EspCmdClient,
    pulse_events_get,
    stm32_ds3502_get,
    stm32_ds3502_set,
    stm32_hv_enable_set,
    stm32_hv_status,
    stm32_mams_cut,
    stm32_cut_pulse,
    stm32_ads1115,
    stm32_adc_window,
    stm32_hv_set_target,
    stm32_hv_get_target,
    stm32_hv_clear_target,
)
from ct.paths import CALIB_DIR, LOG_DIR, RECORD_DIR, RUN_REPORT_DIR, STATE_DIR  # noqa: E402
from ct.paths import WEB_DIR as STATIC_DIR  # noqa: E402



FILAMENTS_PER_CONTROLLER = 48
"""nominal (alt-12 default: 4 groups of 12 / controller)
source: rig layout, 96 filaments on 2 controllers. unit: filaments."""


SCOPE_PER_CONTROLLER = 64
"""power slots per controller (8 channels x 8 positions)
source: rig layout. unit: slots."""




POWER_SLOTS = 64
"""firmware kSimpleHvFilamentsPerController
source: RP2350b firmware include/. unit: slots."""












LOG_MAX_BYTES = 4_000_000
"""Size at which backend.log rolls within a day. source: design choice. unit: bytes."""


LOG_BACKUP_COUNT = 14
"""Rolled backend.log files kept (counts FILES; a size roll makes an extra one per day).
source: design choice, at least two weeks. unit: files."""


NO_FILAMENT = 0xFF
"""active-list "unused power slot" sentinel
source: RP2350b uart_protocol.md SHV_SET_ACTIVE_LIST (0x70). unit: filament byte."""


DEFAULT_GROUP_SIZE = 12
"""alternating-12: 0-11->P1, 12-23->P2, 24-35->P1, ...
source: rig layout. unit: filaments."""


DEFAULT_CHANNELS = [0, 1, 2, 3, 4, 5]
"""legacy default (channels now derived from MAPPING)
source: rig layout, CH1-6 used. unit: 0-based channel index."""


GEOMETRY = {
    "n_filaments": 96,
    "source_diameter_mm": 436,
    "detector_diameter_mm": 308,
    "collimator_coverage": 35,
    "detector_pixels": 256,
    "detector_pixel_mm": 0.1,
    "gantry_max_deg": 10,
    "filament0_axis": "y+",
    "controllers": 2,
    "channels_used": 6,
    "boards_per_channel": 8,
}
"""Scanner geometry served to clients. source: scanner design. unit: mm, deg, pixels as named."""


DEAD_STATE_PATH = STATE_DIR / "dead_fids.json"
"""Saved dead-filament list."""
ORDER_STATE_PATH = STATE_DIR / "filament_order.json"
"""Saved filament-order (ring position <-> FID) table."""
NOTES_STATE_PATH = STATE_DIR / "filament_notes.json"
"""free-text note per filament (FID)"""


TPS_STATUS_TIMEOUT_S = 8.0
"""bulk CH_GET_TPS_STATUS (verify only) -- see read_tps_status()
source: design choice. unit: s."""


BRIDGE_DOWN_REMIND_S = 600
"""while a controller stays unreachable, re-log it this often
source: design choice. unit: s."""


FLAG_SINGLE = 0x10
"""kTargetIsSingleBoard
source: RP2350b uart_protocol.md. unit: bit mask."""


ALL_BOARDS_MASK = bytes([0xFF] * 8)
"""Board mask with all 64 boards selected. source: RP2350b uart_protocol.md (mask[8]). unit: 8 bytes."""


PING_TYPE = 0x01
"""PING command type. source: RP2350b uart_protocol.md section 12.1. unit: command code."""


PING_PAYLOAD = (0xCAFEF00D).to_bytes(4, "little")
"""PING payload (echoed by the firmware). source: RP2350b uart_protocol.md section 12.1. unit: 4 bytes little-endian."""


# Bound-schedule / config opcodes (firmware ahead of net_protocol; built here).
SHV_SET_ACTIVE_LIST = 0x70
"""payload = 64 bytes: power slot k -> global filament (0xFF unused)
source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_GET_ACTIVE_LIST = 0x71
"""-> OK + 64-byte power->filament map
source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_CLEAR_TABLE = 0x72
"""UART command code of SHV_CLEAR_TABLE. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_SET_ENTRIES = 0x73
"""UART command code of SHV_SET_ENTRIES. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_GET_TABLE_INFO = 0x74
"""UART command code of SHV_GET_TABLE_INFO. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_SET_CONFIG = 0x75
"""UART command code of SHV_SET_CONFIG. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_GET_CONFIG = 0x76
"""UART command code of SHV_GET_CONFIG. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_ARM = 0x77
"""UART command code of SHV_ARM. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_DISARM = 0x78
"""UART command code of SHV_DISARM. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_GET_STATUS = 0x79
"""UART command code of SHV_GET_STATUS. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_GET_PULSE_LOG = 0x7A
"""UART command code of SHV_GET_PULSE_LOG. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_CAPABILITY = 0x7B
"""UART command code of SHV_CAPABILITY. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_HEAT_CLEAR = 0x7C
"""UART command code of SHV_HEAT_CLEAR. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_HEAT_SET_ENTRIES = 0x7D
"""UART command code of SHV_HEAT_SET_ENTRIES. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_HEAT_GET_INFO = 0x7E
"""-> OK + u16 heatCount + u16 maxHeatEntries
source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_FAULT_POLICY = 0x81
"""GET/SET board+mismatch policies; response has faulted-slots bitmask
source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_TRIGGER_DELAY = 0x82
"""GET/SET SyncIn trigger delay (µs); response reports whether it applies
source: RP2350b uart_protocol.md (command table). unit: command code."""


HV_SET_SHIFT_HZ = 0x80
"""SET-only: 165-readback bit-bang SCK frequency (Hz), clamped 100-2e6
source: RP2350b uart_protocol.md (command table). unit: command code."""


HV_SET_BIT = 0x10
"""UART command code of HV_SET_BIT. source: RP2350b uart_protocol.md 13.1. unit: command code."""


HV_GET_ALL_BYTES = 0x13
"""UART command code of HV_GET_ALL_BYTES (the firmware's desired bytes, no hardware read).
source: RP2350b uart_protocol.md 13.4. unit: command code."""


HV_SET_MULTI_CHANNEL = 0x15
"""UART command code of HV_SET_MULTI_CHANNEL. source: RP2350b uart_protocol.md 13.6. unit: command code."""


HV_REPLY_BYTES = 9
"""Length of an HV_GET_ALL_BYTES / HV_REFRESH_FEEDBACK reply: status + one byte per channel.
source: RP2350b uart_protocol.md 13.4. unit: bytes."""


HV_VG_REPLY_BYTES = 17
"""Length of the same reply from RP2350 v3: 8 more bytes, the second 165 = MOSFET Vg feedback.
source: RP2350b uart_protocol.md 13.5 (v3, 2026-11-24). unit: bytes."""


TCA_CHIP_BYTES = 5
"""Bytes per chip in a CH_READ_TCA9554 reply (config, input, output, polarity, ok).
source: RP2350b uart_protocol.md (CH_READ_TCA9554 0x61). unit: bytes."""


TCA_READ_REPLY_BYTES = 22
"""Length of a complete CH_READ_TCA9554 reply: status, channel, 4 chips x TCA_CHIP_BYTES.
source: RP2350b uart_protocol.md (CH_READ_TCA9554 0x61). unit: bytes."""


CH_FILAMENT_CURRENTS = 0x39
"""UART command code of CH_FILAMENT_CURRENTS. source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_SET_POWER_STATE = 0x35
"""ch,mux,state,arg16 (Idle/Active→mA, Voltage→mV)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_SET_I2C_ENABLE_MASK = 0x34
"""UART command code of CH_SET_I2C_ENABLE_MASK. source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_INA219 = 0x24
"""UART command code of CH_GET_INA219. source: RP2350b uart_protocol.md (command table). unit: command code."""


HV_REFRESH_FEEDBACK = 0x14
"""REALLY re-reads the 74HC165 (payload 0xFF = all 8
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_CACHED_CURRENTS = 0x3A
"""CC-loop cached currents, NO I2C (run-safe telemetry)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_BOARD_CACHE = 0x3D
"""every board's cached V/I/presence, NO I2C (RP2350 fw: idle monitor)
source: RP2350b uart_protocol.md (command table). unit: command code."""
CH_GET_BOARD_HEALTH = 0x3E
"""one channel's dark / lost / recovering state, NO I2C (RP2350 fw)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_PRESENT = 0x25
"""I2C presence scan (mux/tps/ina/io per board)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_DIAGNOSIS = 0x2E
"""deep diagnosis: addr-ACK / reg-read / operational
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_I2C_ENABLE_MASK = 0x2F
"""read the channel enable mask
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_RESET_MUX = 0x5F
"""pulse TCA9548A reset + re-detect (power-cutting)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_TCA9554_SELF_TEST = 0x60
"""per-pin TCA9554 toggle test
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_READ_TCA9554 = 0x61
"""read-only TCA9554 Config/Input/Output dump
source: RP2350b uart_protocol.md (command table). unit: command code."""
CH_I2C_SCAN = 0x67
"""raw I2C address sweep, one channel bus / mux port (fw d34d343+)
source: RP2350b uart_protocol.md (command table). unit: command code."""


CH_GET_BOARD_BITMAPS = 0x26
"""iso/tps enable + tps fault + hv overcurrent masks
source: RP2350b uart_protocol.md (command table). unit: command code."""


SET_EVENT_CONFIG = 0x06
"""UART command code of SET_EVENT_CONFIG. source: RP2350b uart_protocol.md (command table). unit: command code."""


SHV_EMIT_CHUNK = 64
"""emission entries per frame (64*4+3 = 259 B). Bigger chunks
source: RP2350b uart_protocol.md (frame size limit). unit: entries."""


SHV_HEAT_CHUNK = 56
"""firmware caps ShvHeatSetEntries at 56
source: RP2350b uart_protocol.md. unit: entries."""


EVENT_TELEMETRY_ENABLE_BIT = 0x08
"""kEventEnableTelemetry (1<<3)
source: RP2350b uart_protocol.md section 12.6. unit: bit mask."""


TELEMETRY_MODE_CACHED = 2
"""firmware kTelemetryModeCached"""


SCAN_TELEMETRY_PERIOD_MS = 50
"""~20 fps push cadence
source: design choice. unit: ms."""


TELEMETRY_INVALID_MIN = 0xFFF0
"""Telemetry values from here up to 0xFFFF are sentinels, not readings.
source: RP2350b uart_protocol.md (EVENT_TELEMETRY entries). unit: raw counts."""


CC_STALE = 0x80
"""Cached-currents mode byte bit 7: not a live measurement.
source: RP2350b uart_protocol.md 17A.1 (CH_GET_CACHED_CURRENTS). unit: bit mask."""


CC_UNAVAILABLE = 0x40
"""Cached-currents mode byte bit 6: the channel answered nothing.
source: RP2350b uart_protocol.md 17A.1 (CH_GET_CACHED_CURRENTS). unit: bit mask."""


CC_BASE_MASK = 0x0F
"""Cached-currents mode byte bits 0-3: base mode (0 voltage, 1 current, 2 FaultOpen, 3 FaultOcp).
source: RP2350b uart_protocol.md 17A.1 (CH_GET_CACHED_CURRENTS). unit: bit mask."""


CC_ARRIVAL_MASK = 0x30
"""Cached-currents mode byte bits 4-5: arrival (ramping / settled / capped / settling).
source: RP2350b uart_protocol.md 17A.1 (CH_GET_CACHED_CURRENTS). unit: bit mask."""


CC_ARRIVAL_NAMES = {0x00: "ramping", 0x10: "settled", 0x20: "capped", 0x30: "settling"}
"""Arrival bits of the cached-currents mode byte -> name. 0x30 (fw 903cd23+): ACTIVE/VOLTAGE
arrived but still inside the arrival settle time (CH_ARRIVAL_SETTLE), not ready to fire yet.
source: RP2350b uart_protocol.md 17A.1 (CH_GET_CACHED_CURRENTS). unit: mode byte bits 4-5."""


READ_TIMEOUT_S = 1.5
"""Reply timeout of an ordinary short control read (mask, paged board reads).
source: design choice. unit: s."""


DIAGNOSIS_TIMEOUT_S = 5.0
"""Reply timeout of CH_GET_DIAGNOSIS (deep diagnosis scans every chip).
source: design choice. unit: s."""


PAGED_READ_MAX_PAGES = 16
"""Pages one paged board read may take before it gives up (guard against a runaway reply).
source: design choice, 64 boards fit in two pages. unit: pages."""


PAGED_READ_ENTRIES = 33
"""Largest entries per page the 7-byte-entry 0x24 / 0x3A replies can carry; above it the firmware
silently dropped the reply. source: RP2350 firmware 9973f10. unit: entries."""


from ct.power_state import (  # noqa: E402  (defined once, shared with the client)
    ACTIVE_FLOOR_MA, FILAMENT_COUNT, IDLE_CEILING_MA, PowerState)


# Long-standing spellings, kept so nothing downstream has to change at once.
POWER_STATE_STOP = PowerState.STOP
"""Alias of PowerState.STOP (ct/power_state.py)."""


POWER_STATE_SLEEP = PowerState.SLEEP
"""Alias of PowerState.SLEEP (ct/power_state.py)."""


POWER_STATE_STANDBY = PowerState.STANDBY
"""Alias of PowerState.STANDBY (ct/power_state.py)."""


POWER_STATE_IDLE = PowerState.IDLE
"""Alias of PowerState.IDLE (ct/power_state.py)."""


POWER_STATE_ACTIVE = PowerState.ACTIVE
"""Alias of PowerState.ACTIVE (ct/power_state.py)."""


POWER_STATE_VOLTAGE = PowerState.VOLTAGE
"""Alias of PowerState.VOLTAGE (ct/power_state.py)."""


ENERGISING_STATES = frozenset(s for s in PowerState if s.energising)
"""The power states that put current through a filament (derived from PowerState)."""


# Derived, not written out a second time: two hand-maintained copies of the
# same ladder is how one of them ends up wrong.
POWER_STATE_NAMES = {int(s): s.name for s in PowerState}
"""Power-state number -> name. source: ct/power_state.py PowerState."""






UART_STATUS_NAMES = {0: "Ok", 1: "BadFrame", 2: "BadArgument", 3: "Busy",
                     4: "Unsupported", 5: "NotReady", 6: "I2cError",
                     7: "OutOfRange", 8: "VerifyFail"}
"""Status byte of an RP2350b reply -> name. source: RP2350b uart_protocol.md (status codes). unit: status byte."""


_HV_FULL_V: dict[str, float] = {"emission": 350.0, "focus": 495.0}
"""Full-scale voltage of each HV rail. source: DS3502 scaling, ct/hw_scale.py (emission 350 V, focus 495 V). unit: V."""


_HV_DS_CH:  dict[str, str]   = {"emission": "ev",  "focus": "fv"}
"""DS3502 channel name of each HV rail (emission -> ev, focus -> fv). source: ct/hw_scale.py."""


from ct.power_state import BOARDS_PER_CHANNEL, CHANNELS_PER_CONTROLLER as I2C_CHANNELS_PER_CONTROLLER  # noqa: E402
from ct.units import MS_PER_S, SECONDS_PER_HOUR  # noqa: E402  (the one unit table)
from ct.protocol import BYTE_MASK  # noqa: E402  (wire byte mask, defined with the frame)
from ct.hw_scale import DS3502_WIPER_MAX, EM_I_FULL_MA  # noqa: E402  (defined once, shared with the client)


# TPS55289 IOUT_LIMIT register (tps55289_registers.h kIoutLimitAddr) — used to
# read back CH_SET_TPS_OCP_THRESHOLD (0x28), which is SET-only in firmware, via
# CH_READ_TPS_REGISTER (0x29). Decode matches the firmware's own SET-side
# encoding (tps55289.cpp setOcpThresholdAmps/Millivolts): mA -> mV
# (= mA * kOcpSenseResistorOhms) -> code (= round(mV / 0.5 mV LSB)), register =
# kIoutLimitEnable(0x80) | (code & kIoutLimitMask(0x7F)).
_TPS_IOUT_LIMIT_REG = 0x02
"""TPS55289 IOUT_LIMIT register address. source: RP2350b tps55289_registers.h kIoutLimitAddr. unit: register address."""


_OCP_SENSE_RESISTOR_OHMS = 0.015
"""tps55289_board_constants::kOcpSenseResistorOhms
source: RP2350b firmware. unit: ohm."""


_OCP_MA_PER_CODE = 0.5 / _OCP_SENSE_RESISTOR_OHMS
"""≈ 33.33 mA/code"""


_DIAG_CHIPS = ["mux", "tps", "ina", "enable_io", "fault_io", "iso_io", "hv_io"]
"""Chip order of the CH_GET_DIAGNOSIS reply. source: RP2350b uart_protocol.md (CH_GET_DIAGNOSIS)."""


# ── Dead-man safety watchdog ───────────────────────────────────────────────
# A client that dies mid-run leaves the hardware where it was: a filament at
# ACTIVE and HV grid MOSFETs closed, with nothing left to open them. Nothing
# in the lease covers this -- the lease expires, but expiry only frees WRITE
# ACCESS; it has never de-energised anything.
#
# So the backend, which outlives the client and sees every command, holds a
# dead-man timer. Miss it and the hardware is walked back on its own.
#
# WHAT COUNTS AS BEING CONTROLLED: commands, never reads. This is the whole
# design and it is not negotiable -- the GUI polls continuously and must keep
# doing so (it is the monitoring interface and has to coexist with any script),
# so if a read renewed the timer an open browser tab would hold a filament at
# firing current indefinitely with nobody in the room. Only something that
# ASKS the hardware to do something renews, plus an explicit keepalive for a
# caller that is legitimately holding a state while doing its own work.
SAFETY_ACTIVE_TIMEOUT_S = 30.0
"""ACTIVE with nobody commanding -> fall back
source: design choice (dead-man timer). unit: s."""


SAFETY_ACTIVE_FALLBACK = 2
"""...to SLEEP. Not STOP: a re-warm is slow,
and SLEEP already removes the current.
Must be a non-energising state or the
timer would "fire" into another hazard."""
SAFETY_HV_TIMEOUT_S = 10.0
"""HV grid MOSFET closed with nobody commanding
-> every MOSFET opened (SHV_DISARM clear-all).
The watchdog NEVER touches the emission or
focus rails: turning HV off is the
operator's decision, never a timer's. It
used to drop both rails, so with the GUI
only polling, emission went off by itself
hv_timeout_s after every turn-on.
source: design choice (dead-man timer). unit: s."""
SAFETY_TICK_S = 1.0
"""how often the timer is checked"""


LOCK_TTL_DEFAULT_S = 30.0
"""Default lifetime of the write lease. source: design choice. unit: s."""


LOCK_TTL_MAX_S = 600.0
"""Longest lifetime a client may ask for the write lease. source: design choice. unit: s."""


WIFI_DIAG_PERIOD_S = 10.0
"""bridge ESP32 /wifi/diag (RSSI) read period
source: design choice. unit: s."""
LINK_SILENT_S = 10.0
"""connected but nothing received this long -> reconnect
source: design choice. unit: s."""
MONITOR_YIELD_S = 2.0
"""board monitor stays off a link this long after a schedule op"""
DOWNLOAD_FRAME_TIMEOUTS_S = (1.0, 2.0, 4.0)
"""per download frame: first try short (a lost
reply, not a slow one, is what a timeout means)"""
POLL_PAUSE_MAX_S = 15.0
"""max time a background-PING pause survives without a re-arm
source: design choice. unit: s."""

# Schedule download pacing (overridable per /api/download request: "window",
# "parallel"). window = frames in flight per controller: the RP2350 handles
# every frame it has buffered each main-loop pass, so with the filaments
# heating (a pass takes 100-200 ms) a window of N lands ~N frames per pass
# instead of one. parallel = both controllers at once (separate bridges).
# Pipelining needs RP2350 fw 3fd1ff5+ (2026-10-07): before it, a reply written
# while a request arrived ate bytes of that request and a pipelined download
# re-sent 19 of 20 frames (9 s). With it: 0 re-sent, a 20-frame table in
# 0.13-0.2 s per controller vs ~0.4 s serial. Older firmware still works --
# the first unconfirmed frame falls back to serial from there on.
DOWNLOAD_WINDOW = 8
"""Schedule download frames in flight per controller (see the pacing notes above). source: bench, RP2350 fw 3fd1ff5 2026-10-07. unit: frames."""
DOWNLOAD_PARALLEL = True
"""Download to both controllers at once (separate bridges). source: bench, 2026-10-07."""


# ---------------------------------------------------------------------------
# Logging. There was none: everything went to stdout and died with the terminal,
# so a fault that happened overnight -- or a 40 kV arc that reset the STM32 while
# nobody was watching -- left no record at all. File-backed now, with the console
# output preserved so nothing that used to be visible stops being visible.
log = logging.getLogger("ct_gui")


class _DailySizeRotatingHandler(logging.handlers.TimedRotatingFileHandler):
    """Roll at midnight AND at a size cap, keeping the date in the filename.

    Size-only rotation (what this used to do) never produces a huge file, but
    `backend.log.3` does not say which day it covers -- finding "what happened
    on the 17th" means opening files and guessing from their contents. Date-only
    rotation fixes that and reintroduces the unbounded-file problem for a
    chatty day. Neither alone is right, and the stdlib has no handler that does
    both.

    Same-day size rolls get a numeric suffix (backend.log.2026-09-18.1) instead
    of overwriting: TimedRotatingFileHandler deletes an existing destination,
    which on a second roll within one day would silently discard that day's
    earlier entries -- losing log lines to make room for log lines.
    """

    def __init__(self, filename, max_bytes: int, backup_count: int, encoding=None):
        super().__init__(filename, when="midnight", backupCount=backup_count,
                         encoding=encoding, utc=False)
        self.max_bytes = max_bytes

    def shouldRollover(self, record) -> int:
        if super().shouldRollover(record):
            return 1
        if self.max_bytes <= 0:
            return 0
        if self.stream is None:
            self.stream = self._open()
        self.stream.seek(0, 2)
        return 1 if self.stream.tell() + len(self.format(record)) + 1 >= self.max_bytes else 0

    ROLL_RETRY_S = 300.0
    """After a rollover that could neither rename nor copy, try again this much
    later (and keep writing backend.log meanwhile). source: design choice. unit: s."""

    def doRollover(self) -> None:
        """The stdlib's rollover renames backend.log. On Windows the rename
        fails while any other process has the file open; the stdlib then
        leaves rolloverAt in the past and the stream closed, so EVERY later
        record tries the rollover again, fails again and is dropped -- on
        2026-12-10 nothing was logged from 00:00 on, through a whole night of
        scans. Here a failed rename falls back to copy + truncate; if that
        fails too the file is simply kept and written on, and the rollover is
        tried again ROLL_RETRY_S later. A log line is never lost to rotation."""
        try:
            super().doRollover()
            return
        except OSError as exc:
            err = exc
        if self.stream is not None:
            try:
                self.stream.close()
            except OSError:
                pass
            self.stream = None
        how = "kept writing backend.log"
        try:
            t = self.rolloverAt - self.interval
            dfn = self.rotation_filename(self.baseFilename + "." + time.strftime(self.suffix, time.localtime(t)))
            shutil.copyfile(self.baseFilename, dfn)
            with open(self.baseFilename, "w", encoding=self.encoding):
                pass                                   # truncate: the copy has it all
            how = f"copied to {os.path.basename(dfn)} and truncated"
            now = int(time.time())
            self.rolloverAt = self.computeRollover(now)
        except OSError as exc2:
            how += f" (copy fallback failed too: {exc2})"
            self.rolloverAt = int(time.time() + self.ROLL_RETRY_S)
        self.stream = self._open()
        try:
            self.stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} WARNING log rotation: rename failed "
                              f"({err}); {how}\n")
            self.stream.flush()
        except OSError:
            pass

    def rotation_filename(self, default_name: str) -> str:
        # Only ever called with the dated name; disambiguate a same-day repeat.
        if not os.path.exists(default_name):
            return default_name
        n = 1
        while os.path.exists(f"{default_name}.{n}"):
            n += 1
        return f"{default_name}.{n}"


def _setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    # 14 days kept. backupCount counts FILES, and a size roll makes an extra one
    # for that day, so this is "at least two weeks" rather than exactly 14 days.
    fh = _DailySizeRotatingHandler(
        LOG_DIR / "backend.log", max_bytes=LOG_MAX_BYTES, backup_count=LOG_BACKUP_COUNT, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-5s %(message)s",
                                      "%Y-%m-%d %H:%M:%S"))
    log.addHandler(fh)
    log.propagate = False


# Does this firmware flag a FAILED single-board 0x3A sample, or return a bare 0?
# Keyed by controller; None = not probed yet. See _single_read_is_trusted().
_SINGLE_0X3A_TRUSTED: dict[int, bool] = {}
"""Per controller: whether a single-board 0x3A read is trusted (None = not probed yet), see _single_read_is_trusted()."""


# ── Dead filaments ───────────────────────────────────────────────────────────
# "dead" means THIS FILAMENT MUST NOT BE ENERGISED. The board it sits on may be
# perfectly fine; the filament is the thing that is faulty. It is an operator
# decision, never an inference -- in particular it is NOT presence: a board
# going offline and coming back says nothing about whether its filament is
# usable, so nothing here ever clears an entry automatically.
#
# It lives here rather than in the client for two reasons, and the second is
# the real one:
#   1. a client-side set dies with the script, so the next script energises a
#      filament someone already determined was bad;
#   2. a client-side set is only enforced by clients that bother to. The GUI, a
#      curl, someone else's script -- all could energise a dead filament, and
#      backend.py would carry it out. Storage here is convenience; ENFORCEMENT
#      here is the point.
#
# Stored in FID space (the canonical 0..95 the firmware agrees on), never in a
# client's own numbering: a faulty filament is faulty regardless of any
# per-script remapping, and a set stored in one script's numbering would mean
# something different to the next. Clients cross at their own boundary.
_DEAD_LOCK = threading.Lock()
"""Guards the dead-filament list."""
_NOTES_LOCK = threading.Lock()
"""Guards the filament notes."""


def parse_power_state(value) -> tuple["PowerState | None", str]:
    """Accept a PowerState, its number, or its name. Returns (state, why).

    Names are case-insensitive. On failure the state is None and `why` lists
    what WOULD have been accepted -- an error that names the field but not its
    legal values makes the reader go find the table, which is the thing an
    enum is supposed to have ended.
    """
    if isinstance(value, PowerState):
        return value, ""
    if isinstance(value, str):
        key = value.strip().upper()
        for st in PowerState:
            if st.name == key:
                return st, ""
        if not key.lstrip("+-").isdigit():
            return None, (f"{value!r} is not a power state — expected one of "
                          f"{', '.join(s.name for s in PowerState)}")
        value = key
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None, (f"{value!r} is not a power state — expected a name "
                      f"({', '.join(s.name for s in PowerState)}) or its number")
    try:
        return PowerState(n), ""
    except ValueError:
        return None, (f"{n} is not a power state — the ladder is "
                      f"{', '.join(str(s) for s in PowerState)}")


def power_state_name(state: int) -> str:
    """"STANDBY(3)" for a known state, "3" for anything else. Never invents a
    name for a value the ladder does not define."""
    n = POWER_STATE_NAMES.get(int(state))
    return f"{n}({int(state)})" if n else str(state)


# fid -> (state, monotonic when it was commanded). The backend is the ONLY
# writer to the bridge (single-client TCP), so what it last commanded is what
# the hardware has -- except across a reconnect, where the board may have been
# reflashed and reset to STOP. Cleared there, and an UNKNOWN state refuses
# ACTIVE rather than allowing it: not knowing must not read as permission.
LAST_POWER_STATE: dict[int, tuple[int, float]] = {}
"""FID -> (last commanded power state, monotonic time). Not knowing must not read as permission to go ACTIVE."""


_ORDER_LOCK = threading.Lock()
"""Guards the filament-order table."""


# ESP32 framed-protocol client (TCP 3334) for the Mode-2 fire-correlated
# per-pulse source: RING_PULSE_ARM/DISARM + pushed RING_PULSE_EVENT frames.
def reply_raw(resp) -> list | None:
    """The reply bytes of a send_request() answer, or None when there is no
    usable reply (not a dict, or no "raw" field)."""
    return resp.get("raw") if isinstance(resp, dict) else None


from ct.protocol import BYTE_BITS  # noqa: E402  (one definition)


def u16le_samples(raw: bytes) -> list[int]:
    """Little-endian 16-bit ADC samples from a byte download (an odd last
    byte is dropped)."""
    return [raw[i] | (raw[i + 1] << BYTE_BITS) for i in range(0, len(raw) - 1, 2)]


def header_int(hdr: dict, name: str, fallback=0) -> int:
    """Integer value of header `name` (lower-case) in `hdr`; `fallback` when it
    is missing, and 0 when either is empty."""
    return int(hdr.get(name, fallback) or 0)


def reply_headers(reply: dict) -> dict:
    """The HTTP headers of a bridge byte download, names lower-cased."""
    return {k.lower(): v for k, v in reply.get("headers", {}).items()}


ESPCMD = EspCmdClient()
"""Client of the ESP32 command interface (per-pulse ring events)."""


# Every name above, for `from ... import *` (underscore names included).
# A LITERAL list, not computed: editors (Pylance/pyright) read __all__
# statically, and a computed one left every star-imported helper
# "not defined" -- goto definition stopped working. tests/test_star_exports.py
# fails if this falls out of step with the module's globals.
__all__ = [
    "BYTE_BITS",
    "reply_raw", "reply_headers", "header_int", "u16le_samples",
    "BOARDS_PER_CHANNEL", "BYTE_MASK", "CC_ARRIVAL_NAMES", "I2C_CHANNELS_PER_CONTROLLER", "DIAGNOSIS_TIMEOUT_S", "HV_GET_ALL_BYTES", "HV_REPLY_BYTES", "HV_SET_BIT", "HV_SET_MULTI_CHANNEL", "HV_VG_REPLY_BYTES", "LOG_BACKUP_COUNT", "LOG_MAX_BYTES", "MS_PER_S", "PAGED_READ_ENTRIES", "PAGED_READ_MAX_PAGES", "READ_TIMEOUT_S", "SECONDS_PER_HOUR", "TCA_CHIP_BYTES", "TCA_READ_REPLY_BYTES",
    "CC_ARRIVAL_MASK", "CC_BASE_MASK", "CC_STALE", "CC_UNAVAILABLE", "TELEMETRY_INVALID_MIN",
    "DOWNLOAD_FRAME_TIMEOUTS_S",
    "DOWNLOAD_WINDOW",
    "DOWNLOAD_PARALLEL",
    "ACTIVE_FLOOR_MA", "ALL_BOARDS_MASK", "Any", "BRIDGE_DOWN_REMIND_S", "BRIDGE_PORT",
    "BaseHTTPRequestHandler", "CALIB_DIR", "CH_FILAMENT_CURRENTS",
    "CH_GET_BOARD_BITMAPS", "CH_GET_BOARD_CACHE", "CH_GET_BOARD_HEALTH",
    "CH_GET_CACHED_CURRENTS", "CH_GET_DIAGNOSIS", "CH_GET_I2C_ENABLE_MASK",
    "CH_GET_INA219", "CH_GET_PRESENT", "CH_READ_TCA9554", "CH_RESET_MUX",
    "CH_SET_I2C_ENABLE_MASK", "CH_SET_POWER_STATE", "CH_TCA9554_SELF_TEST",
    "DEAD_STATE_PATH", "NOTES_STATE_PATH", "ORDER_STATE_PATH", "DEFAULT_CHANNELS", "DEFAULT_GROUP_SIZE", "ENERGISING_STATES",
    "ESPCMD", "EVENT_TELEMETRY_ENABLE_BIT", "EspCmdClient", "FILAMENTS_PER_CONTROLLER",
    "FILAMENT_COUNT", "FLAG_SINGLE", "GEOMETRY", "HTTPStatus", "HV_REFRESH_FEEDBACK",
    "HV_SET_SHIFT_HZ", "IDLE_CEILING_MA", "LAST_POWER_STATE", "LOCK_TTL_DEFAULT_S",
    "LOCK_TTL_MAX_S", "LOG_DIR", "NO_FILAMENT", "PING_PAYLOAD", "PING_TYPE",
    "LINK_SILENT_S", "MONITOR_YIELD_S", "WIFI_DIAG_PERIOD_S", "POLL_PAUSE_MAX_S", "POWER_SLOTS", "POWER_STATE_ACTIVE", "POWER_STATE_IDLE",
    "POWER_STATE_NAMES", "POWER_STATE_SLEEP", "POWER_STATE_STANDBY", "POWER_STATE_STOP",
    "POWER_STATE_VOLTAGE", "Path", "PowerState", "RECORD_DIR", "RUN_REPORT_DIR",
    "SAFETY_ACTIVE_FALLBACK", "SAFETY_ACTIVE_TIMEOUT_S", "SAFETY_HV_TIMEOUT_S",
    "SAFETY_TICK_S", "SCAN_TELEMETRY_PERIOD_MS", "SCOPE_PER_CONTROLLER",
    "SET_EVENT_CONFIG", "SHV_ARM", "SHV_CAPABILITY", "SHV_CLEAR_TABLE", "SHV_DISARM",
    "SHV_EMIT_CHUNK", "SHV_FAULT_POLICY", "SHV_GET_ACTIVE_LIST", "SHV_GET_CONFIG",
    "SHV_GET_PULSE_LOG", "SHV_GET_STATUS", "SHV_GET_TABLE_INFO", "SHV_HEAT_CHUNK",
    "SHV_HEAT_CLEAR", "SHV_HEAT_GET_INFO", "SHV_HEAT_SET_ENTRIES",
    "SHV_SET_ACTIVE_LIST", "SHV_SET_CONFIG", "SHV_SET_ENTRIES", "SHV_TRIGGER_DELAY",
    "STATE_DIR", "STATIC_DIR", "TELEMETRY_MODE_CACHED", "TPS_STATUS_TIMEOUT_S",
    "TYPE_NAMES", "TcpProtocolClient", "ThreadingHTTPServer", "UART_STATUS_NAMES",
    "DS3502_WIPER_MAX", "EM_I_FULL_MA", "_DEAD_LOCK", "_NOTES_LOCK", "_DIAG_CHIPS", "_DailySizeRotatingHandler",
    "_HV_DS_CH", "_HV_FULL_V", "_OCP_MA_PER_CODE", "_OCP_SENSE_RESISTOR_OHMS",
    "_ORDER_LOCK", "_SINGLE_0X3A_TRUSTED", "_TPS_IOUT_LIMIT_REG", "_setup_logging",
    "adc_get_burst", "adc_pulse_arm", "adc_pulse_diag", "adc_pulse_disarm",
    "adc_ready_arm", "adc_ready_disarm", "adc_ready_renew", "adc_ready_status",
    "adc_ring_peek", "adc_ring_start", "adc_ring_stop", "adc_ring_window",
    "adc_ring_window_data", "adc_spi_shot_arm", "adc_spi_shot_data", "annotations",
    "build_command_payload", "copy", "csv", "datetime", "enum", "fetch_bridge_info",
    "fetch_stm32_status", "fetch_wifi_diag", "mark_low_priority", "json", "log", "logging", "os", "parse_power_state",
    "power_state_name", "primary_local_ip", "pulse_events_get", "scan_for_bridge",
    "stm32_adc_window", "stm32_ads1115", "stm32_ds3502_get", "stm32_ds3502_set",
    "stm32_hv_clear_target", "stm32_hv_enable_set", "stm32_hv_get_target",
    "stm32_hv_set_target", "stm32_hv_status", "sync_get_burst_status",
    "sync_get_status", "sync_post_abort", "sync_post_burst", "sync_post_burst_stop",
    "sync_post_config", "sync_post_fire", "threading", "time",
"stm32_mams_cut", "stm32_cut_pulse",
    "CH_I2C_SCAN",
    "shutil",
]
