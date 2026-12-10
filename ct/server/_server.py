#!/usr/bin/env python3
"""
Web backend for the Multi-Source CT control GUI.

Manages TWO ESP32 bridges (one per power controller). Each bridge exposes the
RP2350B framed protocol on TCP :3333 and the STM32 transparent bridge on :80
(/stm32). A controller carries a filament-index `offset` (0 for filaments
0-47, 48 for 48-95) so a global filament index maps onto the right ESP32.

The protocol/transport layer is reused verbatim from the sibling WiFi GUI
(`../wifi_gui/net_protocol.py`); two independent `TcpProtocolClient`s run side
by side. Liveness for the badges: RP2350 = periodic PING through the bridge,
STM32 = the device's HTTP /stm32 status (age_ms).
"""

from __future__ import annotations

import collections
import concurrent.futures
import copy
import csv
import enum
import datetime
import hashlib
import json
import logging
import logging.handlers
import os
import gzip
import re
import urllib.error
import urllib.request
import shutil
import socket
import struct
import sys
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
    stm32_hv_guard,
    stm32_hv_status,
    stm32_ads1115,
    stm32_adc_window,
    stm32_hv_set_target,
    stm32_hv_get_target,
    stm32_hv_clear_target,
)

# ===========================================================================
# CONSTANTS
#
# Gathered here rather than left beside their first use, the way
# ct_simple_control.py does it. They were spread over ~2000 lines, which made
# two things harder than locality was worth: checking whether a wire opcode is
# already defined, and seeing at a glance which values are firmware limits
# rather than choices this file gets to make.
#
# ONLY THE ASSIGNMENTS MOVED. Explanatory comments stayed with the code they
# head — the dead-filament rules, the ACTIVE ladder guard, the logging
# rationale, the pushed-telemetry note. Dragging those here would have gathered
# constants at the cost of leaving every one of those sections unlabelled.
#
# MUTABLE MODULE STATE IS DELIBERATELY ABSENT. CONTROLLERS, MAPPING,
# DEAD_FIDS, LOADED_PLAN, FILAMENT_ORDER, MASTER, the caches and the locks all
# stay where they were: they are rebound at runtime, some depend on classes
# defined further down, and moving them would change initialisation order. A
# constants section that quietly contained state would be worse than none.
# ===========================================================================

# ── Rig geometry and filament indexing ─────────────────────────────────────
# How many filaments there are, how they map onto power slots, and the
# default alternating-12 grouping. FILAMENT_COUNT is the GLOBAL index space
# (FID); a client's own USER_INDEX numbering is a separate thing it owns.


# ── Paths on disk ──────────────────────────────────────────────────────────
# All resolved against this file, never the working directory: the backend is
# started from wherever, and a relative path would scatter state across the
# filesystem depending on how it was launched.

# Directories: all under the repository root, defined once in ct/paths.py.
from ct.paths import CALIB_DIR, CLIENT_LOG_DIR, LOG_DIR, RECORD_DIR, RUN_REPORT_DIR, STATE_DIR  # noqa: E402
from ct.paths import WEB_DIR as STATIC_DIR  # noqa: E402

# The backend's subsystems (ct/server/_*.py), moved out of this file verbatim.
# What stays here is what reads a global reassigned at runtime -- see those modules.
from ._common import *  # noqa: F401,F403,E402
from ._wire import *  # noqa: F401,F403,E402
from ._access import *  # noqa: F401,F403,E402
from ._link import *  # noqa: F401,F403,E402
from ._logfiles import *  # noqa: F401,F403,E402
from ._mapping import *  # noqa: F401,F403,E402
from ._monitor import *  # noqa: F401,F403,E402
from ._safety import LAST_HOT, UPDATE_LOCK, UPDATE_STATUS  # noqa: E402
from ct.failures import note_failure  # noqa: E402
from ct.units import MA_PER_A, MS_PER_S  # noqa: E402  (the one unit table)
from ct.protocol import ADC_READY_SAMPLES_DEFAULT, CH_STARTUP_OCP  # noqa: E402  (defined with the protocol)
from ._schedule import *  # noqa: F401,F403,E402
from ._reads import *  # noqa: F401,F403,E402
from ._recording import *  # noqa: F401,F403,E402
from ._safety import *  # noqa: F401,F403,E402
from . import _remote  # noqa: E402  (remote CTClient sessions; not star-imported)
from . import _spellman_watch as SW  # noqa: E402
from ._shared import *  # noqa: F401,F403,E402
# (RECORD_DIR: see ct/paths.py)

# ── Link timeouts ──────────────────────────────────────────────────────────


# ── Logging ────────────────────────────────────────────────────────────────


# ── Command frame pieces ───────────────────────────────────────────────────


# ── Wire opcodes — SHV schedule (0x70–0x82) ────────────────────────────────


# ── Wire opcodes — channel, HV and events ──────────────────────────────────


# ── Transfer sizing ────────────────────────────────────────────────────────
# Firmware limits, not tuning knobs: an oversized frame is dropped SILENTLY,
# so raising either of these makes a download stop part-way with nothing
# reporting an error.


# ── Firmware-pushed telemetry ──────────────────────────────────────────────


# ── Power states, and what the numbers mean ────────────────────────────────
# The ladder is STOP(1) → SLEEP(2) → STANDBY(3) → IDLE(4) → ACTIVE(5), with
# VOLTAGE(6) off to the side. The *_NAMES tables exist so a raw number never
# reaches a log line or an API reply on its own.
#
# The reasoning behind ENERGISING_STATES and the ACTIVE floor stays with the
# code that enforces them — see dead_fids()/ladder_blocks_active().


# ── HV setpoint scaling (DS3502 wipers) ────────────────────────────────────
# Full scale per rail and which DS3502 channel drives it. The focus rail's
# 495 V is not a typo for 1000: its divider clips well below nominal.


# ── TPS55289 OCP decode, and the diagnosis chip order ──────────────────────


# ── Lease and polling timing ───────────────────────────────────────────────


# ---------------------------------------------------------------------------
# Command frame builder — matches RP2350bFilamentController/docs/power_state_and_cc.md
# (the firmware protocol is ahead of the WiFi GUI's net_protocol, so we build
# these payloads here rather than via build_command_payload).
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Host translation / planning layer — firmware ACTIVE-LIST model.
#
# The GUI works in logical/global filament index 0-95. The RP2350 firmware
# (simple_hv_schedule) addresses boards by POWER SLOT: each controller has 64
# fixed slots, slot k = channel (k>>3) / position (k&7). The host downloads a
# 64-byte ACTIVE-FILAMENT LIST per controller via ShvSetActiveList (0x70):
# byte[k] = the global filament 0-95 driven by power slot k (0xFF = unused).
# decode_(filament) reverse-maps; a filament not mapped on this controller is
# counted-but-not-fired (it belongs to the other controller). Emission entries
# carry the GLOBAL filament 0-95 directly; the heating deltas carry the LOCAL
# (channel, position) the host derives from the same mapping. Which channels are
# polled = the separate channel mask (ChSetI2CEnableMask 0x34).
#
# FilamentMapping is the host-owned, editable source of truth (default =
# alternating groups of `group_size`). See gui_operations / firmware
# simple_hv_schedule.h.
# ---------------------------------------------------------------------------


# ── Shared numbers: one name per quantity (codegate magic-number) ───────────
# Wire layouts and unit conversions used below. Each constant says what it is,
# where the number comes from and its unit.

CHANNELS_PER_CONTROLLER = len(ALL_BOARDS_MASK)
"""Channels (CH1-8) on one RP2350 controller, and so the length of every
per-channel mask the protocol carries (one byte per channel).
source: RP2350b uart_protocol.md (masked replies, `u8 ..._mask[8]`); GEOMETRY
channels. unit: channels."""

POSITIONS_PER_CHANNEL = GEOMETRY["boards_per_channel"]
"""Sub-board positions (mux ports) on one channel: one bit per position in
every per-channel mask byte. source: RP2350b uart_protocol.md; GEOMETRY
boards_per_channel. unit: positions."""


from ct.protocol import BYTE_BITS as BITS_PER_BYTE  # noqa: E402  (one definition)

U32_MAX = (1 << 4 * BITS_PER_BYTE) - 1
"""Largest u32: the firmware's 'never' for an age counter.
source: RP2350b i2c-stats reply (uart_protocol_service.cpp handleChGetI2cStats_).
unit: ms."""

I16_RANGE = 0x10000
"""Span of a 16-bit field, to turn an unsigned read into a signed one.
source: two's complement. unit: counts."""

I16_SIGN_BIT = 0x8000
"""Smallest unsigned value that reads as negative in an int16, and (negated)
the 'not dated' value of the pulse-log dt fields.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG (-32768 = not dated).
unit: counts."""

DT_UNITS_PER_MS = 10.0
"""Pulse-log heat_*_dt counts per millisecond (the field is in 0.1 ms).
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: counts per ms."""

LINK_TIMEOUT_SHORT_S = 1.5
"""Reply wait for a short controller request (one cached or single read).
source: design choice. unit: s."""

LINK_TIMEOUT_LONG_S = 5.0
"""Reply wait for a controller request that may take a few seconds on the
link (a reset, a capability measurement). source: design choice. unit: s."""

HTTP_TIMEOUT_S = 5
"""Reply wait for one HTTP request to an ESP32 / local endpoint.
source: design choice. unit: s."""

# Reply layout of CH_GET_PRESENT (status, targeted[8], then 7 present masks).
PRESENT_MUX_OFF = 1 + CHANNELS_PER_CONTROLLER
"""Byte offset of mux_present_mask[8] in a CH_GET_PRESENT reply (after the
status byte and targeted_mask[8]). source: RP2350b uart_protocol.md
CH_GET_PRESENT. unit: bytes."""

PRESENT_TPS_OFF = PRESENT_MUX_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of tps_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_INA_OFF = PRESENT_TPS_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of ina_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_ENABLE_IO_OFF = PRESENT_INA_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of enable_io_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_FAULT_IO_OFF = PRESENT_ENABLE_IO_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of fault_io_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_ISO_IO_OFF = PRESENT_FAULT_IO_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of iso_io_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_HV_IO_OFF = PRESENT_ISO_IO_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of hv_io_present_mask[8] in a CH_GET_PRESENT reply.
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

PRESENT_END_OFF = PRESENT_HV_IO_OFF + CHANNELS_PER_CONTROLLER
"""Length of a full CH_GET_PRESENT reply (one past the last mask).
source: RP2350b uart_protocol.md CH_GET_PRESENT. unit: bytes."""

# Reply layout of CH_GET_BOARD_BITMAPS (status, targeted[8], 4 values, 4 valid).
BMP_ISO_EN_OFF = 1 + CHANNELS_PER_CONTROLLER
"""Byte offset of iso_enable_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_TPS_EN_OFF = BMP_ISO_EN_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of tps_enable_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_TPS_FAULT_OFF = BMP_TPS_EN_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of tps_fault_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_HV_OC_OFF = BMP_TPS_FAULT_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of hv_overcurrent_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_ISO_VALID_OFF = BMP_HV_OC_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of iso_valid_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_TPS_VALID_OFF = BMP_ISO_VALID_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of tps_valid_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_TPS_FAULT_VALID_OFF = BMP_TPS_VALID_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of tps_fault_valid_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

BMP_HV_OC_VALID_OFF = BMP_TPS_FAULT_VALID_OFF + CHANNELS_PER_CONTROLLER
"""Byte offset of hv_overcurrent_valid_mask[8] in a CH_GET_BOARD_BITMAPS reply.
source: RP2350b uart_protocol.md CH_GET_BOARD_BITMAPS. unit: bytes."""

ADOPTED_LOG_MAX_CHARS = 600
"""Longest list of adopted power states written to one log line.
source: design choice. unit: characters."""

# Reply layout of CH_GET_I2C_STATS (0x3F): status, channel, flags, then u32 counters.
I2C_STATS_REPLY_LEN = 54
"""Shortest CH_GET_I2C_STATS reply the decoder accepts.
source: RP2350b src/uart/uart_protocol_service.cpp handleChGetI2cStats_.
unit: bytes."""

I2CS_TIMEOUTS_OFF = 3
"""Offset of the timeout counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_NACKS_OFF = 7
"""Offset of the NAK counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_RECOVERIES_OFF = 11
"""Offset of the recovery counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_BUS_CLEARS_OFF = 15
"""Offset of the bus-clear counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_SDA_STUCK_OFF = 19
"""Offset of the SDA-stuck counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_RETRY_FAILS_OFF = 23
"""Offset of the retry-failure counter (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_LAST_TIMEOUT_ADDR_OFF = 31
"""Offset of the address (u8) of the last timed-out device in a
CH_GET_I2C_STATS reply. source: RP2350b uart_protocol_service.cpp
handleChGetI2cStats_. unit: bytes."""

I2CS_LAST_TIMEOUT_AGO_OFF = 34
"""Offset of the age of the last timeout (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_NAK_STREAK_OFF = 38
"""Offset of the current NAK streak (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_MAX_NAK_STREAK_OFF = 42
"""Offset of the longest NAK streak (u32) in a CH_GET_I2C_STATS reply.
source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_. unit: bytes."""

I2CS_LAST_OK_AGO_OFF = 46
"""Offset of the age of the last good transfer (u32) in a CH_GET_I2C_STATS
reply. source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_.
unit: bytes."""

I2CS_BAD_INA_READS_OFF = 50
"""Offset of the corrupted-INA219-read counter (u32) in a CH_GET_I2C_STATS
reply. source: RP2350b uart_protocol_service.cpp handleChGetI2cStats_.
unit: bytes."""

ORPHAN_ON_MV = 300
"""A directly read orphan board counts as ON above this bus voltage.
source: design choice (well above the TPS 0.8 V floor reading noise).
unit: mV."""

ORPHAN_ON_MA = 20
"""... or above this current. source: design choice. unit: mA."""

MONITOR_MIN_SLEEP_S = 0.02
"""Shortest sleep between two board-monitor ticks, so a slow tick cannot make
the loop spin. source: design choice. unit: s."""

CACHED_MODE_INVALID_BITS = 0xC0
"""Bits of the CH_GET_CACHED_CURRENTS mode byte that mark the sample as not a
live measurement (bit 7 = not live, bit 6 = no sample could be produced).
source: RP2350b firmware CH_GET_CACHED_CURRENTS mode byte (fw 57c605b).
unit: bit mask."""

PUSH_TAIL_SLACK_S = 0.05
"""A pushed-telemetry tail timer counts as 'newer' only if it ends more than
this after the one that fired. source: design choice. unit: s."""


SHV_TABLE_INFO_LEN = 7
"""Length of an SHV_GET_TABLE_INFO reply (status, u16 entryCount, u32 crc).
source: RP2350b uart_protocol.md. unit: bytes."""

SHV_HEAT_INFO_LEN = 5
"""Length of an SHV_HEAT_GET_INFO reply (status, u16 heatCount, u16 max).
source: RP2350b uart_protocol.md. unit: bytes."""

SHV_CFG_INTER_PULSE_MS = 3000
"""Default max wait for the next trigger while a schedule runs.
source: RP2350b simple_hv_schedule_design.md (Inter-pulse 3000 ms). unit: ms."""

SHV_CFG_MAX_ON_MS = 40
"""Default longest time one filament's MOSFET may stay on.
source: RP2350b firmware default for SHV_SET_CONFIG max_on_ms. unit: ms."""

SHV_CFG_TOTAL_MS = 60000
"""Default max wall-clock from first trigger to Complete.
source: RP2350b simple_hv_schedule_design.md (Total execution 60000 ms).
unit: ms."""

SHV_CONFIG_LEN = 12
"""Length of an SHV_GET_CONFIG reply (status, u32 inter, u16 maxOn, u32 total,
u8 edge). source: RP2350b uart_protocol.md SHV_SET_CONFIG. unit: bytes."""

SHV_CFG_MAX_ON_OFF = 5
"""Offset of max_on_ms in an SHV_GET_CONFIG reply.
source: RP2350b uart_protocol.md SHV_SET_CONFIG. unit: bytes."""

SHV_CFG_TOTAL_OFF = 7
"""Offset of total_ms in an SHV_GET_CONFIG reply.
source: RP2350b uart_protocol.md SHV_SET_CONFIG. unit: bytes."""

SHV_CFG_EDGE_OFF = 11
"""Offset of trigger_edge in an SHV_GET_CONFIG reply.
source: RP2350b uart_protocol.md SHV_SET_CONFIG. unit: bytes."""

PULSE_LOG_HDR_LEN = 6
"""Bytes before the first record of an SHV_GET_PULSE_LOG reply (status, u16
log_count, u16 start_index, u8 returned). source: RP2350b uart_protocol.md
SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_LOG_RETURNED_OFF = 5
"""Offset of the `returned` count in an SHV_GET_PULSE_LOG reply.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_BASE_LEN = 16
"""Pulse-log record size before fw 530b925 (no heating voltage).
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_VOLT_LEN = 20
"""Pulse-log record size with heat_bus_mv / heat_cmd_mv (fw 530b925+).
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_TIMING_LEN = 24
"""Pulse-log record size with heat_meas_dt / heat_bus_dt (feat/pulse-instant-heat).
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_DURATION_OFF = 8
"""Offset of duration_us in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_READ165_OFF = 10
"""Offset of read165 in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_HEAT_MEAS_OFF = 12
"""Offset of heat_meas_ma in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_HEAT_TARGET_OFF = 14
"""Offset of heat_target_ma in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_HEAT_BUS_OFF = 16
"""Offset of heat_bus_mv in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_HEAT_CMD_OFF = 18
"""Offset of heat_cmd_mv in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_MEAS_DT_OFF = 20
"""Offset of heat_meas_dt in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_REC_BUS_DT_OFF = 22
"""Offset of heat_bus_dt in a pulse-log record.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: bytes."""

PULSE_HEAT_SENTINEL_MIN = 0xFFF0
"""Pulse-log heating values at or above this are sentinels, not readings.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: mA or mV counts."""

PULSE_HEAT_NO_ANSWER = 0xFFFF
"""Heating sentinel: the board did not answer / is not present.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: counts."""

PULSE_HEAT_NO_LIVE_SAMPLE = 0xFFFD
"""Heating sentinel: no live sample (never measured, or older than the
firmware's 6 s freshness limit). source: RP2350b uart_protocol.md
SHV_GET_PULSE_LOG. unit: counts."""

PULSE_HEAT_STALE = 0xFFFE
"""Heating-voltage sentinel: the cached reading is older than 10 s.
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: counts."""

PULSE_HEAT_NOT_CURRENT_MODE = 0xFFFC
"""Heating sentinel: the board is not current-regulated (no setpoint), or for
a voltage the output is off. source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG.
unit: counts."""

PULSE_FLAG_FROM_CACHE = 0x10
"""Pulse-log flags bit 4: the heating reading is from the CC loop / guardian
cache, not the pulse watch. source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG.
unit: bit mask."""

PULSE_FLAG_TRIGGER_APPROX = 0x08
"""Pulse-log flags bit 3: the trigger stamp was lost, the dt is against the
accounting time. source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG.
unit: bit mask."""

PULSE_FLAG_SUPPRESSED_NOT_HOT = 0x20
"""Pulse-log flags bit 5: gated run, the filament was not hot, nothing emitted.
source: RP2350b uart_protocol.md (suppressed_not_hot, 0x20). unit: bit mask."""

PULSE_READ165_UNVERIFIED = 0xEE
"""read165 low byte meaning NO READING (flags bit 2 set).
source: RP2350b uart_protocol.md SHV_GET_PULSE_LOG. unit: counts."""

SHV_FAULT_POLICY_LEN = 15
"""Length of an SHV_FAULT_POLICY reply (status, board, mismatch, u32 count,
u64 slots). source: RP2350b uart_protocol.md SHV_FAULT_POLICY. unit: bytes."""

SHV_FAULT_SLOTS_OFF = 7
"""Offset of the faulted-slot bitmap (u64) in an SHV_FAULT_POLICY reply.
source: RP2350b uart_protocol.md SHV_FAULT_POLICY. unit: bytes."""

ATOMIC_WRITE_TRIES = 15
"""Rename attempts of _atomic_write while a sync client holds the file.
source: design choice (OneDrive on the rig). unit: attempts."""

ATOMIC_WRITE_WAIT_S = 0.2
"""Pause between two _atomic_write rename attempts.
source: design choice. unit: s."""

FINGERPRINT_CHARS = 12
"""Hex characters kept of a SHA-1 fingerprint (mapping, order).
source: design choice. unit: characters."""

SAFETY_EVENTS_SHOWN = 20
"""Newest safety events included in the safety status snapshot.
source: design choice. unit: events."""

U16_MAX = (1 << 2 * BITS_PER_BYTE) - 1
"""Largest u16: the range check of a 16-bit wire field (threshold_ma etc.).
source: u16 width. unit: counts."""

U64_BYTES = 8
"""Bytes of a u64 field in a reply. source: u64 width. unit: bytes."""


US_PER_MS = MS_PER_S
"""Microseconds per millisecond. source: SI. unit: us/ms."""


HZ_PER_KHZ = 1000
"""Hertz per kilohertz (integer, for // in log lines). source: SI. unit: Hz/kHz."""

from ct.units import S_PER_MIN  # noqa: E402  (one definition)

from ct.units import PERCENT  # noqa: E402  (one definition)
"""Percent per unit fraction. source: definition. unit: %."""

LONG_AGO_S = -1e9
"""Monotonic time of 'never': far enough before any real reading that the
test 'happened recently' is False. source: design choice. unit: s."""

POLL_PAUSE_S = 0.1
"""Pause between two polls of a condition in a short wait loop.
source: design choice. unit: s."""

SCAN_MASK_DEFAULT = 0x3F
"""Default host poll set: channels CH1-6 (bit c = channel c).
source: RP2350b include/project_config.h kI2CChannelEnableMaskDefault (this
controller populates 6 of 8 channels). unit: bit mask."""

LINK_TIMEOUT_MEDIUM_S = 2.5
"""Reply wait for a raw command from the console endpoint.
source: design choice. unit: s."""

LOCAL_HTTP_TIMEOUT_S = 1.5
"""Reply wait for an HTTP call to this backend's own port.
source: design choice. unit: s."""

WS_OPEN_TIMEOUT_S = 5
"""Wait for a WebSocket handshake to the Spellman / gauge relays.
source: design choice. unit: s."""

LEASE_TTL_S = 60
"""Lease time a backend-run job (heat-short, emission calibration, GUI shot)
takes; the job renews it while it runs. source: design choice. unit: s."""

BAKE_LEASE_TTL_S = 120
"""Lease time of the bake-out job. source: design choice. unit: s."""

MONITOR_YIELD_MARGIN_S = 5.0
"""Extra time the board monitor is held off beyond MONITOR_YIELD_S while a
schedule is downloaded. source: design choice. unit: s."""

SIM_POLL_S = 0.3
"""Pause before and between status polls of a started simulated pulse train.
source: design choice. unit: s."""

SIM_DEFAULT_PERIOD_US = 1000
"""Pulse spacing used when none is given (1 ms). source: design choice
(behaviour kept from before this was a constant). unit: us."""

PRESENCE_SCAN_PAUSE_S = 0.4
"""Pause after powering the boards to SLEEP before the presence scan.
source: design choice. unit: s."""

PRESENCE_SCAN_PASSES = 5
"""Presence reads unioned during one scan (a slow link drops some).
source: design choice. unit: reads."""

MSG_BOARDS_SHOWN = 6
"""Boards named in one refusal / summary message before '... and N more'.
source: design choice. unit: boards."""

MSG_FAILED_SHOWN = 8
"""Failed boards named in one error message. source: design choice.
unit: boards."""

MSG_PROBLEMS_SHOWN = 12
"""Problem lines in one summary message. source: design choice. unit: lines."""

REPLY_BYTES_SHOWN = 12
"""Reply bytes quoted in a log line. source: design choice. unit: bytes."""

SESSION_ID_CHARS = 12
"""Characters of a session id kept in the audit name. source: design choice.
unit: characters."""

CLIENT_ID_MAX_CHARS = 64
"""Longest client id taken from a request. source: design choice.
unit: characters."""

ERROR_TEXT_MAX_CHARS = 200
"""Longest error text stored in one job row. source: design choice.
unit: characters."""

ERROR_TEXT_LONG_MAX_CHARS = 300
"""Longest combined error text stored in one job row. source: design choice.
unit: characters."""

DEAD_REASON_LOG_CHARS = 80
"""Characters of a dead-filament reason echoed to the log.
source: design choice. unit: characters."""

# Replies of CH_SET_POWER_STATE (masked) and CH_GET_POWER_STATE.
PSTATE_APPLIED_OFF = 1 + CHANNELS_PER_CONTROLLER
"""Offset of the applied mask[8] in a masked CH_SET_POWER_STATE reply (after
status and targeted_mask[8]). source: RP2350b uart_protocol.md
CH_SET_POWER_STATE. unit: bytes."""

PSTATE_FAILED_OFF = PSTATE_APPLIED_OFF + CHANNELS_PER_CONTROLLER
"""Offset of the failed mask[8] in a masked CH_SET_POWER_STATE reply.
source: RP2350b uart_protocol.md CH_SET_POWER_STATE. unit: bytes."""

PSTATE_REPLY_LEN = PSTATE_FAILED_OFF + CHANNELS_PER_CONTROLLER
"""Length of a masked CH_SET_POWER_STATE reply that carries both masks.
source: RP2350b uart_protocol.md CH_SET_POWER_STATE. unit: bytes."""

POWER_STATE_REPLY_LEN = 5
"""Shortest CH_GET_POWER_STATE reply the GUI endpoint decodes.
source: RP2350b uart_protocol.md CH_GET_POWER_STATE. unit: bytes."""

# Reply of CH_GET_TPS_STATUS: status, then 8-byte masks.
TPS_ST_PRESENT_OFF = 1 + CHANNELS_PER_CONTROLLER
"""Offset of present_mask[8] in a CH_GET_TPS_STATUS reply (after status and
targeted_mask[8]). source: RP2350b uart_protocol.md CH_GET_TPS_STATUS.
unit: bytes."""

TPS_ST_ENABLED_OFF = TPS_ST_PRESENT_OFF + CHANNELS_PER_CONTROLLER
"""Offset of enabled_mask[8] in a CH_GET_TPS_STATUS reply.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_FAULT_OFF = TPS_ST_ENABLED_OFF + CHANNELS_PER_CONTROLLER
"""Offset of fault_active_mask[8] in a CH_GET_TPS_STATUS reply.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_VALID_OFF = TPS_ST_FAULT_OFF + 2 * CHANNELS_PER_CONTROLLER
"""Offset of valid_mask[8] in a CH_GET_TPS_STATUS reply (after the
hv_overcurrent_mask[8] that follows the fault mask).
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_VALID_END = TPS_ST_VALID_OFF + CHANNELS_PER_CONTROLLER
"""Length of a CH_GET_TPS_STATUS reply that includes valid_mask.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_STRUGGLING_OFF = TPS_ST_VALID_END
"""Offset of struggling_mask[8] in a CH_GET_TPS_STATUS reply.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_STRUGGLING_END = TPS_ST_STRUGGLING_OFF + CHANNELS_PER_CONTROLLER
"""Length of a CH_GET_TPS_STATUS reply that includes struggling_mask (57).
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_OE_OFF = TPS_ST_STRUGGLING_END
"""Offset of oe_mask[8] (TPS55289 MODE bit 7) in a CH_GET_TPS_STATUS reply.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_OE_VALID_OFF = TPS_ST_OE_OFF + CHANNELS_PER_CONTROLLER
"""Offset of oe_valid_mask[8] in a CH_GET_TPS_STATUS reply.
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

TPS_ST_OE_VALID_END = TPS_ST_OE_VALID_OFF + CHANNELS_PER_CONTROLLER
"""Length of a CH_GET_TPS_STATUS reply that includes oe_valid_mask (73).
source: RP2350b uart_protocol.md CH_GET_TPS_STATUS. unit: bytes."""

SHV_HEAT_ENTRY_BYTES = 8
"""Bytes of one heating-table entry (u16 triggerIndex, channel, position,
state, 0, u16 milliamps). source: RP2350b uart_protocol.md SHV_HEAT_SET_ENTRIES.
unit: bytes."""


CH_READ_TPS_REGISTER = 0x29
"""Opcode CH_READ_TPS_REGISTER. source: RP2350b uart_protocol.md. unit: opcode."""


HV_DIAG_165 = 0x7F
"""Opcode HV_DIAG_165 (raw 74HC165 read-back diagnostic).
source: RP2350b uart_protocol.md 17A.4. unit: opcode."""

HV_SET_FEEDBACK_OFF = 12
"""Offset of the 165 read-back feedback[8] in the reply of a grid set command.
source: RP2350b uart_protocol.md HV_SET_* replies. unit: bytes."""

HV_SET_REPLY_LEN = HV_SET_FEEDBACK_OFF + CHANNELS_PER_CONTROLLER
"""Length of a grid set reply that carries the feedback bytes.
source: RP2350b uart_protocol.md HV_SET_* replies. unit: bytes."""

TPS_REG_REPLY_LEN = 6
"""Shortest CH_READ_TPS_REGISTER reply carrying a 1-byte value.
source: RP2350b uart_protocol.md CH_READ_TPS_REGISTER. unit: bytes."""

TPS_REG_VALUE_OFF = 5
"""Offset of the register value (low byte) in a CH_READ_TPS_REGISTER reply.
source: RP2350b uart_protocol.md CH_READ_TPS_REGISTER. unit: bytes."""

TPS_IOUT_LIMIT_ENABLE = 0x80
"""IOUT_LIMIT register bit that enables the limit (kIoutLimitEnable).
source: RP2350b include/devices/tps55289_registers.h. unit: bit mask."""

TPS_IOUT_LIMIT_CODE_MASK = 0x7F
"""IOUT_LIMIT register bits that hold the limit code.
source: TPS55289 datasheet, IOUT_LIMIT register (7-bit code). unit: bit mask."""

STARTUP_OCP_REPLY_LEN = 5
"""Length of a CH_STARTUP_OCP reply (status, u16 startup, u16 steady).
source: RP2350b uart_protocol.md CH_STARTUP_OCP. unit: bytes."""

HVDIAG_R2_OFF = 5
"""Offset of r2 (repeat read) in an HV_DIAG_165 reply.
source: RP2350b uart_protocol.md 17A.4. unit: bytes."""

HVDIAG_R3_OFF = 6
"""Offset of r3 (after the final clearAll) in an HV_DIAG_165 reply.
source: RP2350b uart_protocol.md 17A.4. unit: bytes."""

HVDIAG_VG_OFF = 7
"""Offset of the appended Vg bytes in an HV_DIAG_165 reply (v3 boards).
source: RP2350b firmware HV_DIAG_165 reply tail. unit: bytes."""

HVDIAG_VG_END = HVDIAG_VG_OFF + 4
"""Length of an HV_DIAG_165 reply that carries the 4 Vg bytes.
source: RP2350b firmware HV_DIAG_165 reply tail. unit: bytes."""

HV_DIAG_TEST_BYTE = 0x55
"""Default 595 test pattern of the HV_DIAG_165 diagnostic (alternating bits).
source: design choice. unit: bit pattern."""

HV_DIAG_SETTLE_MS = 5
"""Default settle time per step of HV_DIAG_165. source: design choice.
unit: ms."""

HV_DIAG_SETTLE_MS_MAX = 100
"""Largest HV_DIAG_165 settle time (the firmware clamps to it).
source: RP2350b uart_protocol.md 17A.4. unit: ms."""

I2C_SCAN_BITMAP_OFF = 3
"""Offset of the 128-bit address bitmap in a CH_I2C_SCAN reply.
source: RP2350b firmware CH_I2C_SCAN (fw d34d343+). unit: bytes."""

I2C_ADDRESS_COUNT = 128
"""7-bit I2C addresses, 0-127. source: I2C specification. unit: addresses."""

I2C_SCAN_REPLY_LEN = I2C_SCAN_BITMAP_OFF + I2C_ADDRESS_COUNT // BITS_PER_BYTE
"""Length of a CH_I2C_SCAN reply (status, channel, port, 16-byte bitmap).
source: RP2350b firmware CH_I2C_SCAN (fw d34d343+). unit: bytes."""

BIT_IN_BYTE_MASK = 7
"""Mask that gives the bit index within a byte. source: byte width.
unit: bit mask."""

HV_SHIFT_HZ_MIN = 100
"""Lowest 165 read-back shift clock the firmware accepts.
source: RP2350b uart_protocol.md 17A.5. unit: Hz."""

HV_SHIFT_HZ_MAX = 2_000_000
"""Highest 165 read-back shift clock the firmware accepts.
source: RP2350b uart_protocol.md 17A.5. unit: Hz."""

SHIFT_HZ_REPLY_LEN = 5
"""Length of an HV_SET_SHIFT_HZ reply (status, u32 actual_hz).
source: RP2350b uart_protocol.md 17A.5. unit: bytes."""

SLEW_REPLY_LEN = 7
"""Length of a CH_SLEW_RATE reply (status, three u16).
source: RP2350b uart_protocol.md CH_SLEW_RATE. unit: bytes."""

SLEW_WARM_OFF = 5
"""Offset of warm_mV_per_s in a CH_SLEW_RATE reply.
source: RP2350b uart_protocol.md CH_SLEW_RATE. unit: bytes."""

SLEW_CEILING_REPLY_LEN = 5
"""Length of the output-voltage-cap reply (status, u16 mv, u16 ceiling_mv).
source: RP2350b firmware voltage-cap command. unit: bytes."""

SLEW_PCT_MIN = 10.0
"""Lowest slew percentage the backend sets. source: design choice.
unit: % of the ceiling."""

SLEW_PCT_MAX = 100.0
"""Highest slew percentage the backend sets (the ceiling itself).
source: RP2350b uart_protocol.md CH_SLEW_RATE (ceilings). unit: % of the
ceiling."""

I2C_HZ_REPLY_LEN = 10
"""Length of a CH_GET_I2C_HZ / CH_SET_I2C_HZ reply.
source: RP2350b uart_protocol.md 15.6. unit: bytes."""

I2C_HZ_VALUE_OFF = 2
"""Offset of the clock hz (u32) in a CH_GET_I2C_HZ reply.
source: RP2350b uart_protocol.md 15.6. unit: bytes."""

I2C_HZ_DEFAULT_OFF = 6
"""Offset of default_hz (u32) in a CH_GET_I2C_HZ reply.
source: RP2350b uart_protocol.md 15.6. unit: bytes."""

HVG_CFG_LEN = 11
"""Length of an HV_GUARD_CONFIG reply (status, u16 period_us, 8 x vg_trust).
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_CFG_TRUST_OFF = 3
"""Offset of vg_trust[8] in an HV_GUARD_CONFIG reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_SEQ_OFF = 5
"""Offset of seq (u32) in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_GLITCHES_OFF = 9
"""Offset of read_glitches (u32) in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_MAX_GAP_OFF = 13
"""Offset of max_gap_us (u32) in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_CORRECTIONS_OFF = 17
"""Offset of corrections[8] (u16 each) in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_VG_MISMATCH_OFF = 33
"""Offset of vg_write_mismatch[8] (u16 each) in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_N_OFF = 49
"""Offset of the event count n in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_EVENTS_OFF = 50
"""Offset of the first event in an HV_GUARD_STATUS reply.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_ST_MIN_LEN = 50
"""Shortest HV_GUARD_STATUS reply the decoder accepts.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_PAGE_EVENTS = 8
"""Most events one HV_GUARD_STATUS reply carries.
source: RP2350b uart_protocol.md 17A.1h (n <= 8). unit: events."""

HVG_MAX_BACKLOG = 32
"""Corrections behind the newest that one poll still reads (4 pages); more
and the poll skips to the newest. source: design choice. unit: events."""

HVG_EV_LEN = 28
"""Bytes of one HV_GUARD_STATUS event record.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_T_MS_OFF = 4
"""Offset of t_ms (u32) in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_CHANNEL_OFF = 8
"""Offset of channel in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_DESIRED_OFF = 9
"""Offset of desired in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_READ_BACK_OFF = 10
"""Offset of read_back in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_VG_OFF = 11
"""Offset of vg in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_STRAY_OFF = 12
"""Offset of stray in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_AFTER_OFF = 13
"""Offset of after in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_LAST_READ_CH_OFF = 14
"""Offset of last_read_channel in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_SINCE_WRITE_OFF = 16
"""Offset of since_write_us (u32) in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_SINCE_LATCH_OFF = 20
"""Offset of since_latch_us (u32) in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

HVG_EV_SINCE_READ_OFF = 24
"""Offset of since_read_us (u32) in an HV_GUARD_STATUS event.
source: RP2350b uart_protocol.md 17A.1h. unit: bytes."""

U32_NEVER_US = 4_000_000_000
"""An HV_GUARD_STATUS age above this is the firmware's 'never' (near u32 max).
source: RP2350b firmware (0xFFFFFFFF = never). unit: us."""


STM32_TRIP_MEAN_SCALE = 16.0
"""The STM32 guard reports trip means as x16 fixed point.
source: STM32G431ADC include/hv_guard.h (trip_mean_x16). unit: fixed-point steps per ADC count."""

HV_GUARD_RAIL_OFF_V = 5.0
"""Emission rail magnitude below which the rail counts as off, so the ADS
reading is the offset to learn. source: design choice. unit: V."""

HV_GUARD_OFFSET_KEEP = 31
"""Offset samples kept for the median ADS zero. source: design choice.
unit: samples."""

HV_GUARD_PRE_WINDOW_S = 10.0
"""History kept before a trip for the pre-trip emission current.
source: design choice. unit: s."""

SPELLMAN_PRE_WINDOW_S = 6.0
"""History kept before a trip for the pre-trip Spellman current.
source: design choice. unit: s."""

SPELLMAN_MA_HISTORY_KEEP = 500
"""Spellman current samples kept in memory. source: design choice.
unit: samples."""

VAC_OVER_RETRY_S = 10.0
"""A vacuum-over-limit SLEEP that was not confirmed is retried this often.
source: design choice. unit: s."""

SERIES_ENV_SLACK = 360
"""Envelope buckets allowed beyond the keep window before an hourly trim.
source: design choice (~once an hour at SERIES_ENV_S). unit: buckets."""

SERIES_HOUR_CACHE_MAX = 6
"""Hour files held in the in-memory cache. source: design choice.
unit: files."""

SERIES_BUCKETS_DEFAULT = 1000
"""Default number of buckets of a range query. source: design choice.
unit: buckets."""

SERIES_BUCKETS_MIN = 10
"""Fewest buckets of a range query. source: design choice. unit: buckets."""

SERIES_BUCKETS_MAX = 5000
"""Most buckets of a range query. source: design choice. unit: buckets."""

SERIES_MAX_POINTS_DEFAULT = 4000
"""Default most points returned per series. source: design choice.
unit: points."""

SERIES_POINTS_MIN = 10
"""Fewest points a series query may ask for. source: design choice.
unit: points."""

SERIES_POINTS_MAX = 50_000
"""Most points a series query may ask for. source: design choice.
unit: points."""

SERIES_STEM_DATE = slice(4, 14)
"""Where the YYYY-MM-DD date sits in an hourly series file stem.
source: series file naming (_series_path). unit: character slice."""

POWER_NAME_HOUR = slice(6, 19)
"""Where the YYYY-MM-DDTHH stamp sits in a power_*.csv file name.
source: power file naming (POWER_DIR). unit: character slice."""

GZIP_LEVEL = 6
"""gzip level for rotated power files. source: design choice (zlib default
trade-off). unit: level 1-9."""

LOG_STAMP_CHARS = 19
"""Characters of the 'YYYY-MM-DD HH:MM:SS' stamp that starts a backend.log
line. source: log format of _setup_logging. unit: characters."""

ISO_STAMP_CHARS = 29
"""Characters of an ISO-8601 stamp with microseconds and offset, as quoted in
JSON event lines. source: datetime.isoformat. unit: characters."""

INCIDENT_KINDS_NAME_CHARS = 80
"""Characters of the incident kinds kept in a capture directory name.
source: design choice. unit: characters."""

INCIDENT_POLL_S = 5.0
"""Idle wake interval of the incident writer. source: design choice. unit: s."""

PRESSURE_MIN_TORR = 1e-9
"""Lowest pressure a bake-out threshold may be set to.
source: design choice (below the gauge's range). unit: Torr."""

BAKE_MV_DEFAULT = 5000
"""Default voltage of one bake-out turn. source: design choice. unit: mV."""

BAKE_MV_MAX = 15000
"""Highest voltage a bake-out turn may use. source: design choice. unit: mV."""

BAKE_HOLD_S_DEFAULT = 5.0
"""Default hold time of one bake-out turn. source: design choice. unit: s."""

BAKE_HOLD_S_MAX = 60.0
"""Longest hold time of one bake-out turn. source: design choice. unit: s."""

BAKE_GAP_S_MAX = 30.0
"""Longest gap between two bake-out turns. source: design choice. unit: s."""

BAKE_IDLE_MA_DEFAULT = 1000
"""Default IDLE current the other filaments rest at during the bake-out.
source: design choice. unit: mA."""

BAKE_IDLE_MA_MIN = 100
"""Lowest IDLE current a bake-out may rest at. source: design choice.
unit: mA."""

BAKE_CYCLES_MAX = 100000
"""Most cycles a bake-out may be asked for (0 = until stopped).
source: design choice. unit: cycles."""

BAKE_GASSY_SHOWN = 5
"""Filaments listed as the gassiest in one cycle summary.
source: design choice. unit: filaments."""

BAKE_RECENT_SHOWN = 50
"""Newest turn rows included in a /api/bake answer. source: design choice.
unit: rows."""

ADC_BITS_DEFAULT = 12
"""ADC resolution assumed when the device omits the header.
source: STM32G431 ADC (12-bit). unit: bits."""

ADC_RATE_DEFAULT_SPS = 1000000
"""Default ADC sample rate asked of the sampler.
source: design choice (the sampler's nominal 1 MSPS). unit: samples/s."""


ADC_RING_PRE_DEFAULT = 256
"""Default samples kept before the trigger in a ring window.
source: design choice. unit: samples."""

ADC_RING_POST_DEFAULT = 2048
"""Default samples kept after the trigger in a ring window.
source: design choice. unit: samples."""

ADC_GP40_TIMEOUT_MS = 5000
"""Wait for an external edge on GP40 before the window read gives up.
source: design choice. unit: ms."""

ADC_WINDOW_TIMEOUT_MS = 1000
"""Wait for the fire edge before the window read gives up.
source: design choice. unit: ms."""

ADC_WINDOW_BUDGET_MIN_S = 6.0
"""Shortest HTTP wait for a window read. source: design choice. unit: s."""

ADC_ARM_THRESH_DEFAULT = 100
"""Default trigger threshold of the pulse arm. source: design choice.
unit: ADC counts."""

SPI_SHOT_BUDGET_MIN_S = 5.0
"""Shortest HTTP wait for an SPI shot. source: design choice. unit: s."""

BG_WINDOW_MAX = 1024
"""Largest background window. source: STM32 firmware raw-sample history.
unit: samples."""

BG_GAP_MAX = 3072
"""Largest gap between the background window and the pulse.
source: STM32 firmware raw-sample history. unit: samples."""

BG_HISTORY_SAMPLES = 4096
"""Raw-sample history per side: gap + window must fit in it.
source: STM32 firmware raw-sample history. unit: samples."""

CUT_PULSE_US_MAX = 10000
"""Longest PA2 wiring-test pulse. source: design choice. unit: us."""

WIPER_UNKNOWN = 999
"""Wiper value assumed when the DS3502 read has none (counts as above any
limit). source: design choice. unit: wiper counts."""

RECORDER_ACTIVE_MA_DEFAULT = 2900
"""active_mA the run recorder assumes when the request gives none.
source: design choice (the rig's daily firing current). unit: mA."""

SCHEDULE_ROWS_MAX = 8192
"""Most rows one staged schedule may hold. source: design choice. unit: rows."""

AUTO_LOCK_TIMEOUT_S = 30.0
"""Wait for the auto-connect lock. source: design choice. unit: s."""

UPDATE_RECHECK_MIN_S = 15.0
"""A GUI update check within this of the last one reuses its answer.
source: design choice. unit: s."""

UPDATE_DEADLINE_MIN_S = 60.0
"""Shortest window the update watcher waits for a quiet moment (and so the
shortest time to the next check). source: design choice. unit: s."""

UPDATE_POLL_S = 5.0
"""Wake interval of the update watcher. source: design choice. unit: s."""

BIND_ATTEMPTS = 40
"""Tries to bind the HTTP port after an in-place restart.
source: design choice. unit: attempts."""

BIND_RETRY_S = 0.25
"""Pause between two bind attempts. source: design choice. unit: s."""


MAPPING = FilamentMapping()
"""The filament mapping of this rig: global filament <-> (controller, channel, position) through each controller's active list. source: FilamentMapping, restored from the saved order state."""

SCAN_MASK = SCAN_MASK_DEFAULT
"""Host-side I²C POLL set: which of the 8 channels the boards matrix actually reads
INA219 V/I from. The firmware ignores its own enable mask (it always scans all 8
and only stores/echoes the value), so THIS host mask — set by the GUI's "channels
enabled" control — is the real lever for what gets polled. Bit c = channel c.
source: SCAN_MASK_DEFAULT (CH1-6, the historical channels_used default).
unit: bit mask."""


def _scan_channels() -> list:
    return [c for c in range(CHANNELS_PER_CONTROLLER) if SCAN_MASK & (1 << c)]


def filament_to_board(filament: int, channels=None):
    """logical 0-95 -> (controller{0,1}|None, channel, position, slot) via MAPPING
    (active-list model). `channels` is a legacy no-op kept for call compatibility."""
    b = MAPPING.board(int(filament))
    if b is None:
        return None, None, None, None
    c, ch, pos = b
    return c, ch, pos, ch * POSITIONS_PER_CHANNEL + pos


                                 # channels in one frame). 0x13 HV_GET_ALL_BYTES is a
                                 # CACHE COPY -- never use it to confirm a read-back.


def run_chip_health(link: "ControllerLink") -> dict:
    """Presence scan (CH_GET_PRESENT 0x25) + channel mask. Counts read from the
    RAW response (robust), and a non-Ok status surfaces as present_error."""
    # Report the HOST poll set (SCAN_MASK) — that's what board_snapshot actually
    # reads, so it's what the "channels enabled" checkboxes should reflect. The
    # firmware's own mask (read_channel_mask) is inert and kept only for diagnostics.
    out: dict[str, Any] = {"channel_mask": SCAN_MASK, "fw_channel_mask": read_channel_mask(link)}
    try:
        resp = link.client.send_request(CH_GET_PRESENT, bytes(ALL_BOARDS_MASK), timeout=3.0)
    except Exception as exc:
        out["present_error"] = str(exc)
        return out
    err = _status_err(resp, "CH_GET_PRESENT")
    if err:
        out["present_error"] = err
        return out
    raw = resp.get("raw") or []          # status, mask[8], then 7×present[8]
    pc = lambda sl: sum(bin(b & BYTE_MASK).count("1") for b in sl)
    s8 = lambda start: [int(raw[start + i]) & BYTE_MASK if start + i < len(raw) else 0 for i in range(CHANNELS_PER_CONTROLLER)]
    out["present_hex"] = resp.get("payload_hex")
    out["present_counts"] = {
        "mux": pc(raw[PRESENT_MUX_OFF:PRESENT_TPS_OFF]), "tps": pc(raw[PRESENT_TPS_OFF:PRESENT_INA_OFF]), "ina": pc(raw[PRESENT_INA_OFF:PRESENT_ENABLE_IO_OFF]),
        "enable_io": pc(raw[PRESENT_ENABLE_IO_OFF:PRESENT_FAULT_IO_OFF]), "fault_io": pc(raw[PRESENT_FAULT_IO_OFF:PRESENT_ISO_IO_OFF]),
        "iso_io": pc(raw[PRESENT_ISO_IO_OFF:PRESENT_HV_IO_OFF]), "hv_io": pc(raw[PRESENT_HV_IO_OFF:PRESENT_END_OFF]),
    }
    # Raw per-channel masks (8 bytes each, bit N = mux port N) for the chip-health
    # table — field names match the wifi_gui renderer so the JS ports verbatim.
    out["present_masks"] = {
        "mux_present_mask": s8(PRESENT_MUX_OFF), "tps_present_mask": s8(PRESENT_TPS_OFF), "ina_present_mask": s8(PRESENT_INA_OFF),
        "enable_io_present_mask": s8(PRESENT_ENABLE_IO_OFF), "fault_io_present_mask": s8(PRESENT_FAULT_IO_OFF),
        "iso_io_present_mask": s8(PRESENT_ISO_IO_OFF), "hv_io_present_mask": s8(PRESENT_HV_IO_OFF),
    }
    return out


def _read_bitmaps(link: "ControllerLink") -> dict | None:
    """CH_GET_BOARD_BITMAPS -> {(ch, mux): {field: value or None}}; None on failure."""
    # Scan channels only (CH1-6 by default): CH7/CH8 are never used.
    used = set(_scan_channels())
    mask = bytes(BYTE_MASK if c in used else 0 for c in range(CHANNELS_PER_CONTROLLER))
    resp = link.client.send_request(CH_GET_BOARD_BITMAPS, mask, timeout=3.0)
    if resp.get("status_code") != 0x00:
        return None
    raw = resp.get("raw") or []
    out: dict[tuple, dict] = {}

    def bit(start, ch, mux):
        return bool(raw[start + ch] & (1 << mux)) if len(raw) >= start + CHANNELS_PER_CONTROLLER else None
    for ch in range(CHANNELS_PER_CONTROLLER):
        for mux in range(POSITIONS_PER_CHANNEL):
            row = {}
            for name, vstart, validstart in (("iso_enabled", BMP_ISO_EN_OFF, BMP_ISO_VALID_OFF), ("tps_enabled", BMP_TPS_EN_OFF, BMP_TPS_VALID_OFF),
                                             ("tps_fault", BMP_TPS_FAULT_OFF, BMP_TPS_FAULT_VALID_OFF), ("hv_overcurrent", BMP_HV_OC_OFF, BMP_HV_OC_VALID_OFF)):
                valid = bit(validstart, ch, mux)
                row[name] = bit(vstart, ch, mux) if valid else None
            out[(ch, mux)] = row
    return out


def _adopt_firmware_power_states(c0: int, cache: dict, read_at: float) -> list:
    """Bring LAST_POWER_STATE in line with the power state the RP2350 itself
    reports per board (0x3D board cache). The firmware is the truth: after a
    backend restart LAST_POWER_STATE is empty while the boards are still where
    they were (a warm IDLE stays IDLE), and ACTIVE was refused as "power state
    unknown" until the ladder was walked again. A state is taken over only
    where this backend has nothing newer: an entry written after the read
    started (a command that just landed) is left alone. Adopting is not a
    command, but the dead-man clock starts now, so an adopted ACTIVE that
    nobody renews still falls back on time. Returns [(fid, state, was)]."""
    adopted = []
    dropped_idle_v = False
    with _SAFETY_LOCK:
        for (ch, mux), b in (cache or {}).items():
            st = b.get("power_state")
            if not b.get("known") or st is None or not (PowerState.STOP <= int(st) <= PowerState.VOLTAGE):
                continue
            fid = MAPPING.filament_for_board(c0, int(ch), int(mux))
            if fid is None:
                continue
            cur = LAST_POWER_STATE.get(int(fid))
            if cur is not None and (cur[0] == int(st) or cur[1] >= read_at):
                continue
            # A saved voltage IDLE stays one only while the firmware says VOLTAGE.
            idle_v = int(fid) in IDLE_VOLT_NOW
            if idle_v and int(st) != POWER_STATE_VOLTAGE:
                IDLE_VOLT_NOW.pop(int(fid), None)
                dropped_idle_v = True
            note_active_transition(int(fid), cur[0] if cur else None, int(st), read_at,
                                   old_idle_v=idle_v, new_idle_v=idle_v
                                   and int(st) == POWER_STATE_VOLTAGE)
            LAST_POWER_STATE[int(fid)] = (int(st), read_at)
            adopted.append((int(fid), int(st), cur[0] if cur else None))
    if dropped_idle_v and IDLE_V_HOOK[0]:
        IDLE_V_HOOK[0]()
    if adopted:
        safety_touch_filaments([f for f, _st, _was in adopted])
        new = [f for f, _st, was in adopted if was is None]
        if new:
            log.info("power state taken from controller %d's firmware for %d filament(s) "
                     "this backend had no record of: %s", c0 + 1, len(new),
                     ", ".join(f"{f}={power_state_name(st)}" for f, st, was in adopted
                               if was is None)[:ADOPTED_LOG_MAX_CHARS])
        for f, st, was in adopted:
            if was is not None:
                log.debug("power state of %d changed in firmware: %s -> %s", f,
                          power_state_name(was), power_state_name(st))
    return adopted


COLD_OUTPUT_MV = 800
"""Below this output the TPS has not come up at all: its own floor is 0.8 V.
source: TPS55289 output floor (RP2350 bc::kTpsMinOutputMv). unit: mV."""
COLD_OPEN_MA = 50
"""A board at least COLD_OUTPUT_MV up that still draws less than this is open.
source: design choice. unit: mA."""


def _board_reading_text(fid: int, board: dict | None) -> str:
    """"P1 CH2.1: 536 mV, 2 mA, TPS output enable OFF" -- the measured state
    of a filament's board, for an error a person will read. "" if unknown."""
    if not board:
        return ""
    c0 = filament_to_board(int(fid))[0]
    if not board.get("present"):
        return f"P{(c0 or 0) + 1} {board.get('label')}: board not present"
    mv, ma = board.get("bus_mV"), board.get("current_mA")
    parts = [f"{mv} mV" if mv is not None else "voltage unread",
             f"{ma} mA" if ma is not None else "current unread"]
    if board.get("oe") is False:
        parts.append("TPS output enable OFF")
    if board.get("tps_fault"):
        parts.append("TPS FAULT")
    if board.get("iso_enabled") is False:
        parts.append("isolated rail OFF")
    return f"P{(c0 or 0) + 1} {board.get('label')}: " + ", ".join(parts)


def _cold_board_cause(fid: int) -> tuple[dict | None, str]:
    """(board row, cause) for a filament the warm guard just refused, from the
    board monitor's latest readings (no request of its own).

    The firmware's own fault for a board that draws nothing is "open"
    (cc_mode 2) whether the filament is open or the output never rose -- on
    2026-10-08 filament 8 reported "open" with its output at 536 mV, i.e. the
    voltage was never applied. The bus voltage tells the two apart."""
    c0, ch, pos, _ = filament_to_board(int(fid))
    if c0 is None or ch is None:
        return None, ""
    try:
        rows, meta = monitor_board_rows(c0 + 1)
    except Exception as exc:
        note_failure("_cold_board_cause: monitor_board_rows", exc)
        return None, ""
    row = next((r for r in rows if r.get("channel") == ch and r.get("mux_port") == pos), None)
    if not row or not meta.get("fresh"):
        return row, ""
    keep = ("label", "present", "bus_mV", "current_mA", "oe", "tps_present",
            "tps_enabled", "tps_fault", "iso_enabled", "power_state")
    board = {k: row.get(k) for k in keep if k in row}
    mv, ma = row.get("bus_mV"), row.get("current_mA")
    where = f"P{c0 + 1} {row.get('label')}"
    if not row.get("present"):
        return board, f"its board ({where}) is not present"
    if mv is None:
        return board, ""
    extras = []
    if row.get("oe") is False:
        extras.append("TPS output enable OFF")
    if row.get("tps_fault"):
        extras.append("TPS FAULT")
    if row.get("iso_enabled") is False:
        extras.append("isolated rail OFF")
    tail = f" ({', '.join(extras)})" if extras else ""
    if mv < COLD_OUTPUT_MV:
        return board, (f"the output voltage never came up on {where}: {mv} mV "
                       f"(the TPS floor is {COLD_OUTPUT_MV} mV), {ma} mA{tail}")
    if ma is not None and ma < COLD_OPEN_MA:
        return board, (f"OPEN on {where}: the output is up ({mv} mV) but draws "
                       f"only {ma} mA -- open filament or connection{tail}")
    return board, ""


ORPHAN_READ_S = 2.0
"""ORPHANS: a board the firmware lists ABSENT while its output may be ON. Seen
2026-11-24 on P1 CH5.4: the firmware cache said "not present" (so no V/I and
no CC regulation), but a direct INA219 read gave 4.42 V / 1640 mA at IDLE
1200 mA -- a filament heated unregulated all night while the GUI showed it
as gone. Such a board is read DIRECTLY (one INA219 read each) every
ORPHAN_READ_S while idle, and served with its real V/I and "unregulated".
How often an orphan board is read directly, s. source: cheap (one I2C read
each), and a heating problem must not wait long to be seen."""
ORPHAN_STALE_S = 6.0
"""A direct reading of an orphan board is served this long.
source: design choice (three ORPHAN_READ_S reads). unit: s."""
ORPHAN_CONFIRM_S = 3.5
"""An orphan counts (ERROR log, "unregulated" in the GUI) only once its output
has read ON for this long, s -- three direct reads in a row. source: the
night of 2026-11-23/24 logged 16 orphans that were all ONE cache tick
(gone at the next read, 2 s later) at ~975 mA for a 1000 mA IDLE, i.e.
still regulated -- 7 of them at once on P2 right after a 96-filament IDLE
current change. The real case (P1 CH5.4) lasted hours."""


def _read_ina_one(link: "ControllerLink", ch: int, mux: int) -> dict | None:
    """One board's INA219 read now (I2C on the RP2350): {"present", "bus_mV",
    "current_mA"}, or None when the read failed."""
    mask = bytearray(CHANNELS_PER_CONTROLLER)
    mask[ch] = 1 << mux
    resp = link.request(CH_GET_INA219, bytes(mask) + bytes([0, 1]), flags=0, timeout=LINK_TIMEOUT_SHORT_S)
    entries = ((resp.get("decoded") if isinstance(resp, dict) else None) or {}).get("entries") or []
    e = next((x for x in entries if x.get("channel") == ch and x.get("mux_port") == mux), None)
    if e is None:
        return None
    return {"present": bool(e.get("present")), "bus_mV": e.get("bus_mV"),
            "current_mA": e.get("current_mA")}


def _orphan_candidates(cache: dict, bitmaps: dict, now: float) -> list:
    """Boards the firmware lists absent although their output may be on: a
    powering state, or the isolated rail reads enabled."""
    out = []
    for (ch, mux), b in cache.items():
        if not b.get("known") or b.get("present"):
            continue
        iso = (bitmaps.get((ch, mux)) or {}).get("iso_enabled")
        iso_on = bool(iso and iso[0] and (now - iso[1]) <= MONITOR_BITMAP_HOLD_S)
        try:
            powering = PowerState(int(b.get("power_state") or 0)) in ENERGISING_STATES
        except ValueError:
            powering = False
        if powering or iso_on:
            out.append((ch, mux))
    return out


DARK_CONFIRM_S = 5.0
"""A whole channel counts as DARK once every mapped board on it has read absent
(while not at STOP) or the firmware flags it dark, for this long.
2026-11-24 15:01 P2 CH5 went dark for 70 min with no log line at all (CH6 at
14:55 was only seen because a STANDBY failed).
source: design choice (one monitor round of margin). unit: s."""


def _channel_dark_update(cid: int, snap: dict, now: float) -> None:
    cache = snap.get("boards") or {}
    if not cache or now - snap.get("boards_at", 0.0) > MONITOR_STALE_S:
        return                                  # nothing fresh: unknown, keep state
    health = snap.get("health") or {}
    health_ok = bool(health) and (now - snap.get("health_at", 0.0)) <= MONITOR_HEALTH_STALE_S
    darks = dict(snap.get("dark") or {})
    for ch in _scan_channels():
        fitted = fitted_mask(cid, ch)
        if not fitted:
            continue
        slots = [cache.get((ch, m)) for m in range(POSITIONS_PER_CHANNEL) if fitted & (1 << m)]
        if any(b is None for b in slots):
            continue
        fw_dark = bool(health_ok and (health.get(ch) or {}).get("dark"))
        live = [b for b in slots if int(b.get("power_state") or 0) != int(PowerState.STOP)]
        gone = bool(live) and not any(b.get("present") for b in live)   # boards at STOP read absent
        st = darks.get(ch)
        if fw_dark or gone:
            st = st or {"since": now, "confirmed": False}
            if not st["confirmed"] and now - st["since"] >= DARK_CONFIRM_S:
                st["confirmed"] = True
                fids = [MAPPING.filament_for_board(cid - 1, ch, m) for m in range(POSITIONS_PER_CHANNEL) if fitted & (1 << m)]
                log.error("Power %d CH%d is DARK: none of its %d boards answers (%s) for %.0f s -- "
                          "filaments %s are not regulated or read. A reboot of this RP2350 usually "
                          "brings it back.", cid, ch + 1, len(slots),
                          "firmware flags the channel dark" if fw_dark else "all listed absent, not at STOP",
                          now - st["since"], fids)
                _safety_record("channel_dark", {"controller": cid, "channel": ch + 1,
                                                "filaments": fids, "firmware_flag": fw_dark})
                link = CONTROLLERS.get(cid)
                if link is not None:
                    threading.Thread(target=capture_i2c_evidence, daemon=True, name=f"dark-ev-{cid}",
                                     args=(cid, link, [ch], f"CH{ch + 1} went dark")).start()
            darks[ch] = st
        elif st:
            darks.pop(ch)
            if st.get("confirmed"):
                log.warning("Power %d CH%d: answering again after %.0f s dark", cid, ch + 1,
                            now - st["since"])
    snap["dark"] = darks


# ── I2C evidence for a dark channel (0x3F CH_GET_I2C_STATS, no I2C itself) ───
# Which of: a wedged PIO state machine (timeouts/recoveries climbing), a slave
# holding SDA (bus_clears/sda_stuck), or chips that stopped answering (nak
# streak growing, 0 timeouts -- cable/power/mux). 2026-11-24 P2 CH5/CH6 went
# dark and were reset before anyone read these; now they are read first.
I2C_STATS_CMD = 0x3F
"""Opcode CH_GET_I2C_STATS: the I2C bus counters of one channel, no I2C itself.
source: RP2350b include/uart/uart_protocol_types.h ChGetI2cStats. unit: opcode."""
DARK_EVIDENCE_REREAD_S = 5.0
"""A dark channel's I2C counters are re-read after this long, to see whether
they are still climbing. source: design choice. unit: s."""


def i2c_stats_read(link, channels) -> dict:
    """{"CH5": {...counters...}} per channel; a channel whose read failed maps
    to {"error": ...} -- never to zeros."""
    out = {}
    for ch in channels:
        try:
            resp = link.request(I2C_STATS_CMD, bytes([int(ch), 0]), flags=0, timeout=LINK_TIMEOUT_SHORT_S)
            raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
        except Exception as exc:
            out[f"CH{ch + 1}"] = {"error": f"{type(exc).__name__}: {exc}"}
            continue
        if len(raw) < I2C_STATS_REPLY_LEN or raw[0] != 0:
            out[f"CH{ch + 1}"] = {"error": f"reply {list(raw[:4])} ({len(raw)} bytes)"}
            continue
        u32 = lambda i: raw[i] | (raw[i + 1] << BITS_PER_BYTE) | (raw[i + 2] << 2 * BITS_PER_BYTE) | (raw[i + 3] << 3 * BITS_PER_BYTE)
        ago = lambda v: None if v == U32_MAX else v
        out[f"CH{ch + 1}"] = {
            "timeouts": u32(I2CS_TIMEOUTS_OFF), "nacks": u32(I2CS_NACKS_OFF), "recoveries": u32(I2CS_RECOVERIES_OFF), "bus_clears": u32(I2CS_BUS_CLEARS_OFF),
            "sda_stuck": u32(I2CS_SDA_STUCK_OFF), "retry_fails": u32(I2CS_RETRY_FAILS_OFF), "nak_streak": u32(I2CS_NAK_STREAK_OFF),
            "max_nak_streak": u32(I2CS_MAX_NAK_STREAK_OFF), "last_ok_ms_ago": ago(u32(I2CS_LAST_OK_AGO_OFF)), "bad_ina_reads": u32(I2CS_BAD_INA_READS_OFF),
            "last_timeout_ms_ago": ago(u32(I2CS_LAST_TIMEOUT_AGO_OFF)),
            "last_timeout_addr": f"0x{raw[I2CS_LAST_TIMEOUT_ADDR_OFF]:02X}" if u32(I2CS_TIMEOUTS_OFF) else None,
            "bus": "hw" if raw[2] else "pio"}
    return out


def _i2c_verdict(a: dict, b: dict | None) -> str:
    """One line from a first read `a` and a later read `b` of one channel."""
    if "error" in a:
        return f"stats unreadable ({a['error']})"
    if b is None or "error" in b:
        d = {k: 0 for k in ("timeouts", "recoveries", "bus_clears", "sda_stuck", "nacks")}
    else:
        d = {k: b[k] - a[k] for k in ("timeouts", "recoveries", "bus_clears", "sda_stuck", "nacks")}
    if d["sda_stuck"] or d["bus_clears"]:
        why = "SDA held low by a slave (bus clears / sda_stuck climbing) -- hardware on that bus"
    elif d["timeouts"] or d["recoveries"]:
        why = "transfers TIME OUT (state machine or bus wedged) -- a reboot may clear it"
    elif d["nacks"] and not d["timeouts"]:
        why = "everything NAKs, no timeouts -- the chips stopped answering (mux / cable / power)"
    else:
        why = "no new bus activity between the reads"
    return (f"{why}; deltas {d}; nak_streak {a['nak_streak']}, last OK "
            f"{a['last_ok_ms_ago']} ms ago, timeouts {a['timeouts']}, sda_stuck {a['sda_stuck']}")


def capture_i2c_evidence(cid: int, link, channels, why: str, reread_s: float = DARK_EVIDENCE_REREAD_S) -> dict:
    """Read 0x3F (and the board-health dark flags) for `channels`, again after
    `reread_s`, log one WARNING per channel and keep a safety record."""
    first = i2c_stats_read(link, channels)
    if reread_s > 0:
        time.sleep(reread_s)
    second = i2c_stats_read(link, channels) if reread_s > 0 else {}
    try:
        health = read_board_health(link, list(channels)) or {}
    except Exception as exc:
        note_failure("capture_i2c_evidence: read_board_health", exc)
        health = {}
    rec = {"controller": cid, "why": why, "first": first, "second": second,
           "dark": {f"CH{c + 1}": (health.get(c) or {}).get("dark") for c in channels}}
    for ch in channels:
        k = f"CH{ch + 1}"
        log.warning("Power %d %s I2C evidence (%s): %s", cid, k, why,
                    _i2c_verdict(first.get(k, {"error": "not read"}), second.get(k)))
    _safety_record("i2c_evidence", rec)
    return rec


# ── Remote RP2350 reset (ESP32 POST /rp2350/reset, fw 99c3426) ───────────────
# A full-chip reset through RUN, for a channel gone dark with nobody on site.
# The reset drops every board of that controller to STOP, so the power state of
# each filament is recorded first and walked back up the ladder (SLEEP ->
# STANDBY -> IDLE at its last IDLE current) once the RP2350 answers again --
# the machine must stay warm for the vacuum. ACTIVE is never restored (it comes
# back as IDLE). Refused with HV on (or unknown) or a schedule armed/running.
RP_RESET_ANSWER_S = 60.0
"""How long a remotely reset RP2350 has to answer again (its boot, the ESP32
re-bridging) before the job fails. source: design choice (a reset boots in
a few seconds; 60 s is generous). unit: s."""
_RP_RESET: dict = {}
"""cid -> job status (GET /api/rp2350-reset)"""


def _rp_reset_note(job: dict, msg: str, level=logging.INFO) -> None:
    job.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {msg}")
    log.log(level, "Power %s RP2350 reset: %s", job["controller"], msg)


def rp2350_reset_snapshot() -> dict:
    return {str(c): {k: v for k, v in j.items() if k != "plan"} for c, j in sorted(_RP_RESET.items())}


def rp2350_reset_start(cid: int, by: str, restore: bool = True) -> dict:
    link = CONTROLLERS.get(cid)
    if not link or not link.client.connected or not link.host:
        return {"ok": False, "error": f"Power {cid} is not connected"}
    if (_RP_RESET.get(cid) or {}).get("running"):
        return {"ok": False, "error": f"Power {cid}: a reset is already in progress"}
    if _hv_rails_known_off() is not True:
        return {"ok": False, "error": "emission or focus HV is on (or its state is unknown) -- "
                                      "turn HV off before resetting an RP2350"}
    try:
        st = shv_status_retry(link)
    except Exception as exc:
        note_failure("rp2350_reset_start: shv_status_retry", exc)
        st = None
    if st and st.get("state") in (1, 2):
        return {"ok": False, "error": f"Power {cid}: a schedule is armed or running -- disarm first"}
    # The IDLE current from this backend's last command, else the CC loop's own
    # target (0x3A): LAST_IDLE_MA is empty after a backend restart.
    try:
        fw_cur = read_cached_currents_by_board(link, range(CHANNELS_PER_CONTROLLER))
    except Exception as exc:
        note_failure("rp2350_reset_start: read_cached_currents_by_board", exc)
        fw_cur = {}
    plan = {}
    for ch in range(CHANNELS_PER_CONTROLLER):
        for pos in range(POSITIONS_PER_CHANNEL):
            fid = MAPPING.filament_for_board(cid - 1, ch, pos)
            if fid is None:
                continue
            cur = LAST_POWER_STATE.get(int(fid))
            tgt = (fw_cur.get((ch, pos)) or {}).get("target_mA") or None
            plan[int(fid)] = {"state": int(cur[0]) if cur else None,
                              "idle_ma": LAST_IDLE_MA.get(int(fid)) or tgt,
                              "idle_v": int(fid) in IDLE_VOLT_NOW}
    # Evidence first: after the reset the counters are gone.
    dark = channel_dark_confirmed(cid)
    try:
        evidence = capture_i2c_evidence(cid, link, dark or list(_scan_channels()),
                                        f"before an RP2350 reset by {by}",
                                        reread_s=DARK_EVIDENCE_REREAD_S if dark else 0)
    except Exception as exc:
        evidence = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        rq = urllib.request.Request(f"http://{link.host}/rp2350/reset", data=b"", method="POST")
        with urllib.request.urlopen(rq, timeout=HTTP_TIMEOUT_S) as r:
            esp = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        why = ("this ESP32 firmware has no /rp2350/reset (needs fw 99c3426 or later)"
               if exc.code == HTTPStatus.NOT_FOUND else f"ESP32 answered HTTP {exc.code}")
        return {"ok": False, "error": f"Power {cid}: {why}"}
    except Exception as exc:
        return {"ok": False, "error": f"Power {cid}: ESP32 {link.host} not reachable ({exc})"}
    if not esp.get("ok"):
        return {"ok": False, "error": f"Power {cid}: ESP32 refused: {esp.get('error') or esp}"}
    job = {"controller": cid, "by": by, "running": True, "restore": bool(restore),
           "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
           "phase": "reset", "plan": plan, "error": None, "evidence": evidence,
           "before": dict(collections.Counter(
               power_state_name(v["state"]) if v["state"] else "unknown" for v in plan.values()))}
    _RP_RESET[cid] = job
    _rp_reset_note(job, f"RUN pulsed by {by} (ESP32 reset #{esp.get('resets')}); boards before: "
                        f"{job['before']}", logging.WARNING)
    _safety_record("rp2350_reset", {"controller": cid, "by": by, "before": job["before"]})
    threading.Thread(target=_rp_reset_restore, args=(cid, link, job), daemon=True,
                     name=f"rp-reset-{cid}").start()
    return {"ok": True, "job": {k: v for k, v in job.items() if k != "plan"}}


def _rp_reset_restore(cid: int, link, job: dict) -> None:
    try:
        time.sleep(3.0)                         # boot + bring-up
        t_end = time.monotonic() + RP_RESET_ANSWER_S
        st = None
        while time.monotonic() < t_end and not _STOPPING.is_set():
            try:
                if link.client.connected:
                    st = shv_status_retry(link)
                    if st is not None:
                        break
            except Exception as exc:
                note_failure("_rp_reset_restore: shv_status_retry", exc)
            time.sleep(1.0)
        if st is None:
            job["phase"], job["error"] = "failed", f"the RP2350 did not answer within {RP_RESET_ANSWER_S:.0f} s"
            _rp_reset_note(job, job["error"], logging.ERROR)
            return
        _rp_reset_note(job, "RP2350 answers again")
        for name, fn in (("slew rates", lambda: _slew_check_one(link)),
                         ("voltage cap", lambda: _vcap_check_one(link)),
                         ("firmware HV guard", lambda: _hv_guard_fw_config_one(cid, link)),
                         ("I2C clocks", lambda: _i2c_hz_check_one(cid, link))):
            try:
                fn()
            except Exception as exc:
                _rp_reset_note(job, f"restoring {name} failed: {exc}", logging.WARNING)
        if not job["restore"]:
            job["phase"] = "done"
            _rp_reset_note(job, "done (heating NOT restored, as asked): every board is at STOP")
            return
        plan = job["plan"]
        job["phase"] = "restoring"
        time.sleep(2.0)                         # first board-cache pass
        steps = [(POWER_STATE_SLEEP, [f for f, v in plan.items() if (v["state"] or 0) >= POWER_STATE_SLEEP]),
                 (POWER_STATE_STANDBY, [f for f, v in plan.items() if (v["state"] or 0) >= POWER_STATE_STANDBY])]
        idle_c = [f for f, v in plan.items() if (v["state"] or 0) >= POWER_STATE_IDLE and not v["idle_v"]]
        idle_v = [f for f, v in plan.items() if (v["state"] or 0) >= POWER_STATE_IDLE and v["idle_v"]]
        failed = []
        for state, fids in steps:
            if not fids:
                continue
            if state >= POWER_STATE_STANDBY:
                vr = vacuum_heat_refusal(f"restoring {power_state_name(state)} after an RP2350 reset")
                if vr:
                    job["phase"], job["error"] = "failed", vr
                    _rp_reset_note(job, vr, logging.ERROR)
                    return
            r = prep_filaments(link, cid - 1, state, fids, allow_dead=True)
            failed += [int(f) for f in (r.get("failed") or [])]
            _rp_reset_note(job, f"{power_state_name(state)}: {r.get('applied')}/{len(fids)} applied")
        if idle_c:
            no_ma = [f for f in idle_c if not plan[f]["idle_ma"]]
            go = [f for f in idle_c if plan[f]["idle_ma"]]
            if no_ma:
                _rp_reset_note(job, f"no IDLE current known for {no_ma} -- left at STANDBY", logging.WARNING)
            if go:
                r = prep_filaments(link, cid - 1, POWER_STATE_IDLE, go,
                                   {f: int(plan[f]["idle_ma"]) for f in go}, allow_dead=True)
                failed += [int(f) for f in (r.get("failed") or [])]
                _rp_reset_note(job, f"IDLE: {r.get('applied')}/{len(go)} applied")
        if idle_v:
            r = prep_filaments(link, cid - 1, POWER_STATE_IDLE, idle_v, allow_dead=True, idle_v=True)
            failed += [int(f) for f in (r.get("failed") or [])]
            _rp_reset_note(job, f"voltage IDLE: {r.get('applied')}/{len(idle_v)} applied")
        job["failed"] = sorted(set(failed))
        job["phase"] = "done"
        _rp_reset_note(job, "heating restored" + (f"; FAILED {job['failed']}" if failed else ""),
                       logging.WARNING if failed else logging.INFO)
    except Exception as exc:
        job["phase"], job["error"] = "failed", f"{type(exc).__name__}: {exc}"
        _rp_reset_note(job, job["error"], logging.ERROR)
    finally:
        job["running"] = False


def channel_dark_confirmed(cid: int) -> list[int]:
    """0-based channels of Power `cid` the backend has confirmed dark."""
    with _BOARD_MON_LOCK:
        snap = _BOARD_MON.get(cid) or {}
    return sorted(ch for ch, st in (snap.get("dark") or {}).items() if st.get("confirmed"))


def _board_monitor_tick(cid: int, link: "ControllerLink", now: float, prev: dict) -> dict:
    snap = dict(prev) if prev else {"boards": {}, "boards_at": 0.0, "bitmaps": {},
                                    "bitmaps_at": 0.0, "status": None, "status_at": 0.0}

    def held() -> bool:
        # A schedule op (fire set-up: disarm, download, verify, arm) is using
        # this link: send nothing, so it does not queue behind a monitor read.
        # Checked before EVERY read, not just once per tick.
        return time.monotonic() < getattr(link, "monitor_hold_until", 0.0)
    if held():
        snap["held_until"] = link.monitor_hold_until
        return snap
    snap.pop("held_until", None)
    hint = getattr(link, "arm_hint_at", 0.0)
    owns = (now - hint) < MONITOR_ARM_HINT_S or bool(snap.get("run_owns"))
    # Status: every tick while idle (cheap, no I2C), 1 Hz while a run owns it.
    if not owns or (now - snap["status_at"]) >= MONITOR_RUN_STATUS_S:
        try:
            st = shv_status_retry(link)
        except Exception as exc:
            note_failure("_board_monitor_tick: shv_status_retry", exc)
            st = None
        if st is not None:
            snap["status"], snap["status_at"] = st, now
            owns = st.get("state") in (1, 2) or (now - hint) < MONITOR_ARM_HINT_S
    snap["run_owns"] = owns
    # Lost boards / dark channels: no I2C on the firmware side, so this one
    # runs during a schedule run too, at the same 1 Hz.
    if (now - snap.get("health_at", 0.0)) >= MONITOR_HEALTH_PERIOD_S and not held():
        try:
            health = read_board_health(link, _scan_channels())
        except Exception as exc:
            note_failure("_board_monitor_tick: read_board_health", exc)
            health = None
        if health is not None:
            snap["health"], snap["health_at"] = health, now
    if owns:
        # 1 Hz cache read (no I2C), then the push on top when it is on. No
        # bitmaps: that is I2C, and it belongs to the run.
        if (now - snap.get("run_cache_at", 0.0)) >= MONITOR_RUN_STATUS_S and not held():
            snap["run_cache_at"] = now
            read_at = time.monotonic()
            try:
                cache = read_board_cache(link, _scan_channels())
            except Exception as exc:
                note_failure("_board_monitor_tick: read_board_cache", exc)
                cache = None
            if cache is not None:
                snap["boards"], snap["boards_at"], snap["source"] = cache, now, "cache(run)"
                _adopt_firmware_power_states(cid - 1, cache, read_at)
        if cid in _LIVE_PUSH:
            pushed = _pushed_boards(link)
            if pushed:
                merged = dict(snap.get("boards") or {})
                for key, b in pushed.items():
                    old = merged.get(key)
                    # The push carries V/I only; keep the cache's TPS/state fields.
                    merged[key] = {**old, **{k: b[k] for k in ("present", "current_mA", "bus_mV")},
                                   "pushed": True} if old else b
                snap["boards"], snap["boards_at"], snap["source"] = merged, now, "cache+push(run)"
        return snap
    if held():
        return snap
    read_at = time.monotonic()
    cache = read_board_cache(link, _scan_channels())
    if cache is not None:
        snap["boards"], snap["boards_at"], snap["source"] = cache, now, "cache"
        _adopt_firmware_power_states(cid - 1, cache, read_at)
        if (now - snap.get("orphans_at", 0.0)) >= ORPHAN_READ_S and not held():
            snap["orphans_at"] = now
            orphans = dict(snap.get("orphans") or {})
            cands = _orphan_candidates(cache, snap.get("bitmaps") or {}, now)
            for key in list(orphans):
                if key not in cands:            # listed present again, or powered off
                    gone = orphans.pop(key)
                    if gone.get("confirmed"):
                        log.warning("Power %d CH%d.%d: no longer an unregulated orphan "
                                    "(listed present again or switched off)", cid, key[0] + 1, key[1] + 1)
            for ch, mux in cands:
                if held():
                    break
                try:
                    r = _read_ina_one(link, ch, mux)
                except Exception as exc:
                    note_failure("_board_monitor_tick: _read_ina_one", exc)
                    r = None
                if r is None:
                    continue
                on = bool(r["present"]) and ((r["bus_mV"] or 0) > ORPHAN_ON_MV or abs(r["current_mA"] or 0) > ORPHAN_ON_MA)
                prev_o = orphans.get((ch, mux)) or {}
                since = (prev_o.get("since") or now) if on and prev_o.get("on") else now
                was = bool(prev_o.get("confirmed"))
                confirmed = on and (was or (now - since) >= ORPHAN_CONFIRM_S)
                orphans[(ch, mux)] = {**r, "at": now, "on": on, "since": since, "confirmed": confirmed}
                if was and not on:
                    log.warning("Power %d CH%d.%d: no longer an unregulated orphan (output off)",
                                cid, ch + 1, mux + 1)
                if confirmed and not was:
                    log.error("Power %d CH%d.%d: the firmware lists this board ABSENT but its output "
                              "is ON (%s mV, %s mA, state %s) for %.0f s -- it is NOT regulated. Shown in the GUI "
                              "as unregulated; STOP it or re-command its state.", cid, ch + 1, mux + 1,
                              r["bus_mV"], r["current_mA"], cache[(ch, mux)].get("power_state"), now - since)
            snap["orphans"] = orphans
    if (now - snap["bitmaps_at"]) >= MONITOR_BITMAP_PERIOD_S and not held():
        try:
            bm = _read_bitmaps(link)
        except Exception as exc:
            note_failure("_board_monitor_tick: _read_bitmaps", exc)
            bm = None
        # Sticky per bit: a failed or invalid read keeps the last GOOD value for
        # MONITOR_BITMAP_HOLD_S, so one NAK on a noisy bus does not blink a dot.
        held = dict(snap.get("bitmaps") or {})
        for key, row in (bm or {}).items():
            cur = dict(held.get(key) or {})
            for name, v in row.items():
                if v is not None:
                    cur[name] = (v, now)
            held[key] = cur
        snap["bitmaps"], snap["bitmaps_at"] = held, now
    return snap


def _board_monitor_loop() -> None:
    mark_low_priority()     # its reads give way to every command (see _PriorityLock)
    while not _STOPPING.is_set():          # see _safety_loop
        t0 = time.monotonic()
        for cid, link in list(CONTROLLERS.items()):
            try:
                if not link.client.connected:
                    with _BOARD_MON_LOCK:
                        _BOARD_MON.pop(cid, None)
                    continue
                with _BOARD_MON_LOCK:
                    prev = _BOARD_MON.get(cid)
                prev_boards = (prev or {}).get("boards")
                snap = _board_monitor_tick(cid, link, time.monotonic(), prev)
                try:
                    _channel_dark_update(cid, snap, time.monotonic())
                except Exception as exc:
                    log.debug("dark-channel check Power %s: %s", cid, exc)
                with _BOARD_MON_LOCK:
                    _BOARD_MON[cid] = snap
                if snap.get("boards") is not None and snap.get("boards") is not prev_boards:
                    power_ring_add(cid, snap["boards"], snap.get("source"))
            except Exception as exc:
                log.debug("board monitor controller %s: %s", cid, exc)
        time.sleep(max(MONITOR_MIN_SLEEP_S, MONITOR_PERIOD_S - (time.monotonic() - t0)))


def board_snapshot(link: "ControllerLink", controller: int, channels=DEFAULT_CHANNELS,
                   vi_only: bool = False, cached: bool = False) -> list:
    """64-board snapshot for the boards matrix: present/tps/ina presence (0x25),
    iso/tps enable + fault (0x26), and INA219 V/I (0x24). Returns 64 board dicts.

    vi_only=True does ONLY the INA219 read (V/I + presence) and SKIPS the two heavy
    bitmap round-trips — the values that actually change frame-to-frame. The GUI
    merges these into its cache and does a full snapshot only occasionally, so the
    matrix numbers stay live at ~1 Hz even while the single-client link is busy
    with user commands. (The enable/fault/mux bitmaps change rarely.)

    cached=True (implies vi_only) swaps that live 0x24 INA219 read for the
    zero-I2C 0x3A cached-currents read (read_cached_currents_by_board) —
    it costs the RP2350 nothing (no bus I/O at all, live or otherwise), so
    it's the mode to poll at high frequency (10 Hz) or while a schedule is
    firing. Trade-off: the CC-loop cache only has current, not bus_mV or a
    presence flag, so only current_mA is updated per board; bus_mV/present/
    ina_present carry over from the last (non-cached) snapshot — same
    "only the volatile field moves" pattern vi_only already uses for the
    bitmap fields."""
    boards = {}
    for ch in range(CHANNELS_PER_CONTROLLER):
        for mux in range(POSITIONS_PER_CHANNEL):
            boards[(ch, mux)] = {
                "channel": ch, "mux_port": mux, "label": f"CH{ch + 1}.{mux + 1}",
                "present": False, "mux_present": False, "tps_present": False, "ina_present": False,
                "iso_enabled": False, "tps_enabled": False, "tps_fault": False,
                "hv_overcurrent": False, "bus_mV": 0, "current_mA": 0,
                # *_valid=False means that field's read failed (missing/faulty
                # chip, e.g. a board design with the HV-current chip removed) --
                # the corresponding value field is MEANINGLESS, not "confirmed
                # off". Only trust iso_enabled/etc. when its _valid twin is True.
                # See RP2350 uart_protocol.md 14.7 / firmware a0d71a3.
                "iso_enabled_valid": False, "tps_enabled_valid": False,
                "tps_fault_valid": False, "hv_overcurrent_valid": False,
                # False means this tick's current read didn't cover this board
                # (link timeout/contention, or a partial cached-read response) --
                # current_mA here is just the fresh dict's 0 default, NOT a
                # confirmed zero. The frontend must not treat it as real data;
                # see refreshBoards()'s merge, which only overwrites current_mA
                # when this is True (same "keep last value on no data" pattern
                # already used for bus_mV/present in the cached branch below).
                "current_mA_valid": False,
                # Same idea, for CH_GET_PRESENT: a failed/timed-out call on this
                # tick must not be allowed to blank the whole matrix's presence
                # (and with it the current_mA display, which both render
                # functions gate on `present`) -- the frontend keeps the last
                # known presence/bus_mV when this is False.
                "present_valid": False,
            }

    def apply_slice(raw, start, field):
        if len(raw) < start + CHANNELS_PER_CONTROLLER:
            return
        for ch in range(CHANNELS_PER_CONTROLLER):
            for mux in range(POSITIONS_PER_CHANNEL):
                if raw[start + ch] & (1 << mux):
                    boards[(ch, mux)][field] = True

    if not vi_only and not cached:
        try:
            resp = link.client.send_request(CH_GET_PRESENT, bytes(ALL_BOARDS_MASK), timeout=3.0)
            if resp.get("status_code") == 0x00:
                raw = resp.get("raw") or []     # status, mask[8], mux, tps, ina, ...
                # A board is "present" iff its per-board INA219 responds. muxPresent
                # is the per-CHANNEL TCA9548 (probeDevice(kAddrMux)) — it reads true
                # for all 8 ports when the channel's mux chip exists, so it does NOT
                # indicate a plugged-in daughter-board. (Matches the WiFi GUI.)
                apply_slice(raw, PRESENT_MUX_OFF, "mux_present")
                apply_slice(raw, PRESENT_TPS_OFF, "tps_present")
                apply_slice(raw, PRESENT_INA_OFF, "ina_present")
                apply_slice(raw, PRESENT_INA_OFF, "present")
                for b in boards.values():
                    b["present_valid"] = True
        except Exception as exc:
            print(f"board_snapshot: CH_GET_PRESENT failed: {exc}")
        try:
            resp = link.client.send_request(CH_GET_BOARD_BITMAPS, bytes(ALL_BOARDS_MASK), timeout=3.0)
            if resp.get("status_code") == 0x00:
                raw = resp.get("raw") or []     # status, targeted[8], iso_en, tps_en, tps_fault,
                                                 # hv_oc, iso_valid, tps_valid, tps_fault_valid,
                                                 # hv_overcurrent_valid (firmware a0d71a3+)
                apply_slice(raw, BMP_ISO_EN_OFF, "iso_enabled")
                apply_slice(raw, BMP_TPS_EN_OFF, "tps_enabled")
                apply_slice(raw, BMP_TPS_FAULT_OFF, "tps_fault")
                apply_slice(raw, BMP_HV_OC_OFF, "hv_overcurrent")
                # Validity masks are appended (older firmware's response is just
                # shorter here) -- apply_slice's len() guard already makes this a
                # no-op against pre-a0d71a3 firmware, so *_valid just stays False
                # (safe: the GUI treats that as "unknown", same as before this fix).
                apply_slice(raw, BMP_ISO_VALID_OFF, "iso_enabled_valid")
                apply_slice(raw, BMP_TPS_VALID_OFF, "tps_enabled_valid")
                apply_slice(raw, BMP_TPS_FAULT_VALID_OFF, "tps_fault_valid")
                apply_slice(raw, BMP_HV_OC_VALID_OFF, "hv_overcurrent_valid")
            else:
                print(f"board_snapshot: CH_GET_BOARD_BITMAPS status_code={resp.get('status_code')!r}")
        except Exception as exc:
            print(f"board_snapshot: CH_GET_BOARD_BITMAPS failed: {exc}")
    # Keyed directly by (channel, mux) over the host SCAN_MASK — NOT the
    # filament map. So enabling a channel in the "channels enabled" control
    # surfaces that channel's boards (e.g. CH7) immediately, independent of
    # which filaments are mapped there.
    if cached:
        # No I2C at all — only current_mA is available from the CC-loop
        # cache; leave bus_mV/present/ina_present at their defaults above
        # (the GUI's own merge keeps its last live values for those, same
        # as it already does for the bitmap fields on a vi_only tick).
        try:
            for (ch, mux), v in read_cached_currents_by_board(link, _scan_channels()).items():
                if (ch, mux) in boards:
                    boards[(ch, mux)]["current_mA"] = v["current_mA"]
                    # 0x80 of mode = "measuredMilliAmps is NOT a live measurement"
                    # (port not in Current mode, or CC-loop re-armed and hasn't
                    # measured yet) -- RP2350 firmware 57c605b. Below that fix,
                    # this field had no defined value outside Current mode and
                    # we were rendering it as a real reading anyway (root cause
                    # of the "current flickers to 0" report -- see cross-session
                    # thread with rp2350bfilamentcontroller-39). 0x40 = the sample
                    # could not be produced at all; also not a reading. Keep this
                    # in step with _cached_entry()'s mask.
                    boards[(ch, mux)]["current_mA_valid"] = not (v.get("mode", 0) & CACHED_MODE_INVALID_BITS)
        except Exception as exc:
            note_failure("board_snapshot: read_cached_currents_by_board(link, _scan_channels()).items", exc)
    else:
        try:
            for (ch, mux), v in read_ina_by_board(link, _scan_channels()).items():
                if (ch, mux) in boards:
                    boards[(ch, mux)].update(bus_mV=v["bus_mV"], current_mA=v["current_mA"],
                                             ina_present=v["present"], present=v["present"],
                                             current_mA_valid=True)
        except Exception as exc:
            note_failure("board_snapshot: read_ina_by_board(link, _scan_channels()).items", exc)
    return [boards[(ch, mux)] for ch in range(CHANNELS_PER_CONTROLLER) for mux in range(POSITIONS_PER_CHANNEL)]


def read_telemetry(link: "ControllerLink", controller: int, channels=None) -> dict:
    """Per-FILAMENT telemetry for the ring view: read every populated board's INA219
    and map local (channel, mux) → global filament 0-95 via the active-list MAPPING.
    Filament-bound by design (the ring is indexed by filament)."""
    out: dict[int, dict] = {}
    for (ch, mux), v in read_ina_by_board(link, MAPPING.channels_used(controller)).items():
        fil = MAPPING.filament_for_board(controller, ch, mux)
        if fil is None:
            continue
        out[fil] = {"index": fil, **v}
    return out


def read_cached_telemetry(link: "ControllerLink", controller: int) -> dict:
    """Per-FILAMENT CC-loop cached currents mapped to global filament 0-95. The
    run-safe sibling of read_telemetry (no I2C). `present` is inferred from the CC
    mode (a board the loop is regulating is present); bus_mV is unavailable here.

    BULK path (paged, all used channels in one sweep). For exactly one filament
    use read_cached_telemetry_one -- different firmware command, far cheaper."""
    out: dict[int, dict] = {}
    for (ch, mux), v in read_cached_currents_by_board(link, MAPPING.channels_used(controller)).items():
        fil = MAPPING.filament_for_board(controller, ch, mux)
        if fil is None:
            continue
        out[fil] = _cached_entry(fil, v.get("mode", 0),
                                 v.get("current_mA", 0), v.get("target_mA", 0))
    return out


def _single_read_is_trusted(link: "ControllerLink", controller: int) -> bool:
    """True if this firmware's SINGLE-board 0x3A flags an unreadable board.

    Firmware 5bff25c made a failed CcCurrentSample default to stale|unavailable,
    which fixed the single-board branch; before it, the paged branch flagged a
    failed read (0xC0) while the single branch returned mode 0 / 0 mA -- a board
    that isn't there, reported as present-and-idle. VERIFIED on hardware
    2026-09-16: the flashed firmware has the paged fix but not the single one, so
    this is a live difference, not a theoretical one.

    That matters because wait_for_current() polls the single path: on such a
    firmware, stop_one(verify=True) against an absent board reports "reached
    0.0 mA" for a reading that never happened. So probe once per controller and
    fall back to the (correct, slower) paged read when the single path can't be
    trusted, rather than assuming either firmware.

    The probe: find a board the PAGED read flags unavailable and ask for it
    singly. If the single read calls it valid, the firmware lacks the fix. No
    such board (everything readable) => nothing to distinguish, assume trusted
    and re-probe later rather than caching a guess."""
    cached = _SINGLE_0X3A_TRUSTED.get(controller)
    if cached is not None:
        return cached
    try:
        paged = read_cached_telemetry(link, controller)
    except Exception as exc:
        # Cannot probe now: the paged read (correct, slower) this time, and no
        # verdict cached. Was "trusted" -- the guess this probe exists to avoid.
        note_failure(f"0x3A single-read probe: paged read P{controller + 1}", exc)
        return False
    probe = next((f for f, v in paged.items() if v.get("current_mA") is None), None)
    if probe is None:
        return True                      # nothing unreadable to probe with; don't cache
    ft, flags, payload = build_payload("CH_GET_CACHED_CURRENTS",
                                       {"channel": 0, "mux_port": 0})
    cid0, ch, mux, _ = filament_to_board(int(probe))
    ft, flags, payload = build_payload("CH_GET_CACHED_CURRENTS",
                                       {"channel": ch, "mux_port": mux})
    try:
        resp = link.request(ft, payload, flags=flags, timeout=LINK_TIMEOUT_SHORT_S)
    except Exception as exc:
        note_failure(f"0x3A single-read probe: single read P{controller + 1}", exc)
        return False                     # not proven trusted: paged read; nothing cached
    dec = resp.get("decoded") if isinstance(resp, dict) else None
    if not isinstance(dec, dict) or "mode" not in dec:
        return True
    trusted = bool(dec.get("mode", 0) & CACHED_MODE_INVALID_BITS)   # flagged it too => fix present
    _SINGLE_0X3A_TRUSTED[controller] = trusted
    if not trusted:
        print(f"[0x3A] controller {controller + 1}: firmware does NOT flag failed "
              f"single-board reads (pre-5bff25c) — routing single reads through the "
              f"paged read so an unreadable board can't report as 0 mA")
    return trusted


def read_cached_telemetry_one(link: "ControllerLink", controller: int, fil: int) -> dict:
    """SINGLE-board sibling of read_cached_telemetry: one filament, one small
    FLAG_SINGLE frame (0x3A single form) instead of the paged all-board sweep.

    Returns {fil: entry} (same shape as the bulk read, so callers can merge the
    two interchangeably) or {} if the filament has no board on this controller,
    or the read failed. Use for a single-filament poll (wait_for_current); NEVER
    loop it over many boards -- that's what the bulk read exists for."""
    cid0, ch, mux, _ = filament_to_board(int(fil))
    if cid0 != controller or ch is None:
        return {}
    if not _single_read_is_trusted(link, controller):
        # Old firmware: the single read cannot say "I could not read this", so use
        # the paged read, which can. Costs the round-trips this path exists to
        # avoid -- correctness first; the speed returns when the RP2350 is flashed.
        return {int(fil): v for f, v in read_cached_telemetry(link, controller).items()
                if f == int(fil)}
    ft, flags, payload = build_payload("CH_GET_CACHED_CURRENTS",
                                       {"channel": ch, "mux_port": mux})
    try:
        resp = link.request(ft, payload, flags=flags, timeout=LINK_TIMEOUT_SHORT_S)
    except Exception as exc:
        note_failure("read_cached_telemetry_one: link.request", exc)
        return {}
    dec = resp.get("decoded") if isinstance(resp, dict) else None
    if not isinstance(dec, dict) or "mode" not in dec:
        return {}
    return {int(fil): _cached_entry(int(fil), dec.get("mode", 0),
                                    dec.get("measured_mA", 0), dec.get("target_mA", 0))}


_PUSH_SAW_RUN = False
"""push tore-down only after a run actually started"""
# scan_view holds the push for a whole view (move, heating waits and every
# burst): with it set, neither a finished sim burst nor the run-status poll
# tears the push down. _PUSH_FIRING is what scan_view says it is firing (FIDs).
_PUSH_HOLD = False
"""True while scan_view holds the telemetry push for a whole view (see the comment above)."""
_PUSH_FIRING: list = []
"""The filaments (FIDs) scan_view says it is firing; the push shows them as firing."""
_PUSH_VIEW: dict = {}
"""The view scan_view is firing: {"center": fid the detector faces, "filaments": [...]}"""
# The last pushed snapshot per controller, {cid: (monotonic, {fid: row})}: served
# by /api/telemetry right after the push stops, while the board monitor (paused
# during the run) has nothing fresh yet. Without it the GUI got EMPTY telemetry
# for ~3 s after every scan_view and froze on the last pushed frame.
_LAST_PUSH_ROWS: dict = {}
"""Last pushed snapshot per controller: {cid: (monotonic, {fid: row})}."""
LAST_PUSH_SERVE_S = 15.0
"""The last pushed snapshot is served this long after the push stops.
source: design choice (longer than the ~3 s the board monitor needs to refill).
unit: s."""
# After scan_view releases the push it keeps streaming this long, so the live
# view SEES the last filaments go back to IDLE instead of freezing on them hot.
PUSH_TAIL_S = 3.0
"""The push keeps streaming this long after scan_view releases it.
source: design choice (long enough to see the last filaments return to IDLE).
unit: s."""
_PUSH_TAIL_UNTIL = 0.0
"""Monotonic time until which the push tail keeps the stream on. unit: s."""


def _push_release_later(delay_s: float) -> None:
    global _PUSH_TAIL_UNTIL
    _PUSH_TAIL_UNTIL = time.monotonic() + delay_s

    def _off():
        if _PUSH_HOLD or time.monotonic() < _PUSH_TAIL_UNTIL - PUSH_TAIL_SLACK_S:
            return                                   # re-held, or a newer tail
        for c2, l2 in CONTROLLERS.items():
            if c2 in _LIVE_PUSH and l2.client.connected:
                set_scan_telemetry(l2, c2 - 1, False)
    t = threading.Timer(delay_s, _off)
    t.daemon = True
    t.start()


def set_scan_telemetry(link: "ControllerLink", controller: int, enable: bool) -> None:
    """Enable/disable the firmware's CACHED telemetry PUSH for the high-fps live
    view. Enable => push every used-channel board's cached current every 50 ms
    (mode 2, no I2C). Disable => telemetry_mode 0 stops the push."""
    try:
        used = set(MAPPING.channels_used(controller))
    except Exception as exc:
        note_failure(f"live push: channels used P{controller + 1}", exc)
        used = set(DEFAULT_CHANNELS)     # the rig's channel mask (CH7/8 never used)
    mask = [BYTE_MASK if c in used else 0 for c in range(CHANNELS_PER_CONTROLLER)]
    if enable:
        body = {"event_enable_bits": EVENT_TELEMETRY_ENABLE_BIT,
                "telemetry_period_ms": SCAN_TELEMETRY_PERIOD_MS,
                "telemetry_mode": TELEMETRY_MODE_CACHED, "board_mask": mask}
    else:
        body = {"event_enable_bits": 0, "telemetry_period_ms": 0,
                "telemetry_mode": 0, "board_mask": mask}
    try:
        ft, flags, payload = build_command_payload("SET_EVENT_CONFIG", body)
        link.client.send_request(ft, payload, flags=flags, timeout=LINK_TIMEOUT_SHORT_S)
    except Exception as exc:
        # Not applied: the record of which controllers push must not claim it was.
        note_failure(f"live push {'on' if enable else 'off'}: SET_EVENT_CONFIG P{controller + 1}", exc)
        return
    global _PUSH_SAW_RUN
    if enable:
        _LIVE_PUSH.add(controller + 1)
        _PUSH_SAW_RUN = False
    else:
        _LIVE_PUSH.discard(controller + 1)


def read_pushed_telemetry(link: "ControllerLink", controller: int) -> dict:
    """Per-FILAMENT snapshot assembled from the firmware-PUSHED EVENT_TELEMETRY
    frames already RECEIVED (no request). Pages stream in order, so applying every
    received page's entries (oldest->newest) leaves the newest value per board.

    CAUTION: an EVENT_TELEMETRY entry is (channel, port, bus_mV, current_mA) with NO
    validity flag -- unlike the 0x3A reads, whose mode byte carries stale/unavailable
    (see _cached_entry). So the firmware cannot currently tell us a pushed value is
    bad: a failed read arrives as 0 mA, and the cached branch can push a STALE current
    as if it were live. Treat pushed currents as ADVISORY (they drive the 20 fps live
    view only) -- never verify a command against them; use wait_for_current, which
    goes through 0x3A and does get the flags.

    TELEMETRY_INVALID_MIN below is the agreed-on sentinel range (see cross-session thread with
    rp2350bfilamentcontroller-39): a per-entry flag byte would change the entry stride,
    and a version skew there misparses the WHOLE page instead of one value, so 0xFFFF
    was chosen instead. Guarding for it now is a no-op until/unless that firmware side
    lands -- it costs nothing and means we don't have to move both ends together."""
    # Sentinel RANGE, not a single value: 0xFFF0..0xFFFF all mean "no valid
    # reading", with the low bits carrying the REASON (firmware 78fabb7,
    # uart_protocol.md 16.4):
    #   0xFFFF board absent (probed, no answer)   0xFFFE measurement too old
    #   0xFFFD unavailable (channel not ready)    0xFFFC not measured by this mode
    # 0xFFFC is the one to be careful with if this ever stops collapsing them:
    # in CACHED mode bus_mV is 0xFFFC on EVERY entry, because the CC cache holds
    # a current and nothing else. Reading that as "absent" would report every
    # board missing throughout a scan. Accepting the whole range here
    # first is what makes that extension safe -- firmware only ever emits
    # 0xFFFF today, so this is a no-op now, but once it starts emitting the
    # distinct values an `== 0xFFFF` check would MISS them and render 65534 mA
    # as a real current. Widening before they narrow, never the reverse.
    # Anything in this range is ~65 A, ~20x past what these boards can draw.
    # threshold: module constant TELEMETRY_INVALID_MIN
    board: dict[tuple, tuple] = {}
    try:
        events = link.client.events()
    except Exception as exc:
        note_failure("read_pushed_telemetry: link.client.events", exc)
        events = []
    for ev in events:
        if ev.get("type") != "EVENT_TELEMETRY":
            continue
        dec = ev.get("decoded") or {}
        for e in dec.get("entries", []):
            board[(e.get("channel"), e.get("mux_port"))] = (e.get("current_mA", 0), e.get("bus_mV", 0))
    out: dict[int, dict] = {}
    for (ch, mux), (ma, mv) in board.items():
        fil = MAPPING.filament_for_board(controller, ch, mux)
        if fil is None:
            continue
        # present was hardcoded True here: "a board that appeared in a pushed frame
        # exists". It doesn't follow -- the firmware pages EVERY masked board, including
        # ones it failed to read, so an absent board was being reported present with a
        # 0 mA reading. Fall back to the same None-means-no-reading convention the 0x3A
        # path uses, so a consumer can't tell the two paths apart.
        #
        # CONFLATION, on purpose: the sentinel cannot separate "absent" from "present
        # but stale" -- this entry shape has no flag field, which is the whole reason
        # for the sentinel. So `present` here means "confirmed present THIS sample",
        # not "plugged in", and a live board with one stale sample does dip it. That
        # only moves the status-line count; state is no longer inferred from an
        # untrusted sample (app.js pollTelemetry passes state:null for a null
        # current), so it can't flicker a board to STOP the way it used to.
        # bus_mV is 0xFFFF for EVERY board in cached telemetry mode (the CC cache
        # holds no voltage), so it is None throughout a scan by design, not a fault.
        valid = ma < TELEMETRY_INVALID_MIN
        out[fil] = {"index": fil, "present": valid,
                    "bus_mV": mv if mv < TELEMETRY_INVALID_MIN else None,
                    "current_mA": ma if valid else None, "pushed": True}
    return out

                       # didn't help — the bottleneck is RP2350 per-frame service
                       # latency, not frame count (it processes a bigger frame
                       # proportionally slower while busy with I2C).


def shv_op(link: "ControllerLink", body: dict) -> dict:
    """Dispatch one Simple-HV-schedule operation on a controller (ShV panel)."""
    op = body.get("op")
    if op not in ("status", "pulse_log"):
        link.hold_monitor()        # fire set-up: the monitor waits, see hold_monitor
    if op == "push_active_list":
        # push THIS controller's mapping (64-byte power->filament) to the board
        controller = int(body.get("controller", 1)) - 1
        return {"ok": _status_ok(link.request(SHV_SET_ACTIVE_LIST, MAPPING.active_list(controller)))}
    if op == "get_active_list":
        raw = link.request(SHV_GET_ACTIVE_LIST, b"").get("raw") or []
        if raw and raw[0] == 0 and len(raw) >= 1 + POWER_SLOTS:
            lst = list(raw[1:1 + POWER_SLOTS])
            return {"ok": True, "list": lst, "mapped": sum(1 for x in lst if x != NO_FILAMENT)}
        return {"ok": False}
    if op == "clear_table":
        return {"ok": _status_ok(link.request(SHV_CLEAR_TABLE, b""))}
    if op == "set_entries":
        entries = body.get("entries") or []
        ent = bytearray()
        resolved = []
        for e in entries:
            if "filament" in e:
                fil = int(e["filament"]) & BYTE_MASK
            else:
                # Board-coord entry: resolve (controller, channel, position) → global filament
                ctrl = int(e.get("controller", 1)) - 1
                slot = int(e.get("channel", 0)) * POSITIONS_PER_CHANNEL + int(e.get("position", 0))
                fil = MAPPING._board_to_fil.get((ctrl, slot), NO_FILAMENT)
            resolved.append(fil)
            ent += bytes([fil & BYTE_MASK, int(e["numPulses"]) & BYTE_MASK]) + _u16(int(e["width"]))
        ok = True
        for start in range(0, len(entries), SHV_EMIT_CHUNK):
            cnt = min(SHV_EMIT_CHUNK, len(entries) - start)
            payload = _u16(start) + bytes([cnt]) + bytes(ent[start * 4:(start + cnt) * 4])
            ok = _status_ok(link.request(SHV_SET_ENTRIES, payload)) and ok
        return {"ok": ok, "count": len(entries), "resolved": resolved}
    if op == "table_info":
        raw = link.request(SHV_GET_TABLE_INFO, b"").get("raw") or []
        if raw and raw[0] == 0 and len(raw) >= SHV_TABLE_INFO_LEN:
            return {"ok": True, "entryCount": _le(raw, 1, 2), "crc": _le(raw, 3, 4)}
        return {"ok": False}
    if op == "heat_info":
        raw = link.request(SHV_HEAT_GET_INFO, b"").get("raw") or []
        if raw and raw[0] == 0 and len(raw) >= SHV_HEAT_INFO_LEN:
            return {"ok": True, "heatCount": _le(raw, 1, 2), "maxHeatEntries": _le(raw, 3, 2)}
        return {"ok": False}
    if op == "set_config":
        payload = (_u32(int(body.get("interPulseMs", SHV_CFG_INTER_PULSE_MS))) + _u16(int(body.get("maxOnMs", SHV_CFG_MAX_ON_MS)))
                   + _u32(int(body.get("totalMs", SHV_CFG_TOTAL_MS))) + bytes([int(body.get("triggerEdge", 0)) & BYTE_MASK]))
        return {"ok": _status_ok(link.request(SHV_SET_CONFIG, payload))}
    if op == "get_config":
        raw = link.request(SHV_GET_CONFIG, b"").get("raw") or []
        if raw and raw[0] == 0 and len(raw) >= SHV_CONFIG_LEN:
            return {"ok": True, "interPulseMs": _le(raw, 1, 4), "maxOnMs": _le(raw, SHV_CFG_MAX_ON_OFF, 2),
                    "totalMs": _le(raw, SHV_CFG_TOTAL_OFF, 4), "triggerEdge": raw[SHV_CFG_EDGE_OFF]}
        return {"ok": False}
    if op == "arm":
        # Two boards on one schedule must agree on the trigger delay, or the
        # master frames the other board's pulses in the wrong place. Checked at
        # arm, not only at set, because an RP2350 reset zeroes it in between.
        why = trigger_delay_mismatch()
        if why:
            return {"ok": False, "error": f"arm refused: {why}",
                    "trigger_delay_mismatch": True}
        why = mams_cut_arm_check()
        if why:
            return {"ok": False, "error": f"arm refused: {why}", "mams_cut_mismatch": True}
        # A run in progress is active control of both the filaments and the
        # rails -- that is what a run IS -- so arming renews both timers.
        safety_touch_hv()
        safety_touch_filaments(list(LAST_POWER_STATE.keys()))
        resp = link.request(SHV_ARM, _u16(max(1, int(body.get("repeats", 1)))))
        raw = resp.get("raw") or []
        reject = raw[1] if len(raw) > 1 else None
        return {"ok": bool(raw) and raw[0] == 0 and reject == 0, "reject": reject}
    if op == "disarm":
        try:
            return {"ok": _status_ok(request_retry(link, SHV_DISARM, b"", ok=_status_ok))}
        except Exception as exc:
            return {"ok": False, "error": f"disarm got no OK after {len(RETRY_TIMEOUTS_S)} tries: {exc}"}
    if op == "status":
        return {"ok": True, "status": decode_shv_status(link.request(SHV_GET_STATUS, b""))}
    if op == "pulse_log":
        raw = link.request(SHV_GET_PULSE_LOG, _u16(int(body.get("start", 0)))).get("raw") or []
        recs = []
        if raw and raw[0] == 0 and len(raw) >= PULSE_LOG_HDR_LEN:
            n, off = raw[PULSE_LOG_RETURNED_OFF], PULSE_LOG_HDR_LEN
            # Record size from the reply itself: 16 bytes (current only), 20
            # (+ heating voltage), 24 (+ when the reading was taken). Fields
            # are only ever APPENDED, so a larger size decodes as the largest
            # layout known here. Old and new firmware share the bench during a
            # roll-out. A size that fits no layout is an error, not a guess --
            # forcing it to 16 misread every field after the first record.
            size = (len(raw) - PULSE_LOG_HDR_LEN) // n if n else PULSE_REC_BASE_LEN
            if n and (size < PULSE_REC_BASE_LEN or (len(raw) - PULSE_LOG_HDR_LEN) % n):
                return {"ok": False, "error": f"pulse log: {len(raw) - PULSE_LOG_HDR_LEN} bytes for {n} "
                                              f"records fits no record layout"}
            for _ in range(n):
                if off + size > len(raw):
                    break
                # The record is 12 bytes and only 10 were being decoded; the
                # last two hold the 165 READ-BACK, which is what makes a flagged
                # pulse judgeable at all.
                #
                # flags bits (RP2350 simple_hv_schedule.cpp, pioTick_ verify):
                #   0x01 ON read-back != the commanded byte
                #   0x02 OFF read-back was NON-ZERO -- THE HV DID NOT TURN OFF.
                #        This is the dangerous one and the only bit here that is
                #        about the pulse rather than about the verification.
                #   0x04 a read-back was UNAVAILABLE -- the pulse fired but the
                #        firmware has no evidence either way. Not a failure, and
                #        the firmware's own mismatch counter deliberately skips
                #        it.
                #
                # 0xEE is a SENTINEL the firmware writes when the ON read-back is
                # unavailable, not a bus sample -- its bits mean nothing. It only
                # ever appears with 0x04. Surfaced as None so it cannot be read
                # as a value, same reasoning as the 0xFFF0 telemetry sentinels.
                fl = raw[off + 1]
                rb = _le(raw, off + PULSE_REC_READ165_OFF, 2)
                # HEATING SNAPSHOT, taken by the firmware at the instant the
                # pulse fired (record grew 12 -> 16 bytes). This is the one
                # thing a host poll could never supply: the ACTIVE window is a
                # few triggers wide, and sampling it hard enough to align
                # perturbs the ramp being sampled.
                #
                # Sentinels, decoded to None with a REASON rather than passed
                # through as numbers -- 0 is a legal current and must never
                # stand for "unknown":
                #   0xFFFF  board did not answer / not present
                #   0xFFFD  no live sample: never measured, or older than the
                #           firmware's 6 s freshness limit
                #   0xFFFC  target only: board is not current-regulated, so
                #           there is no heating setpoint
                def _heat(v):
                    if v < PULSE_HEAT_SENTINEL_MIN:
                        return v, None
                    return None, {PULSE_HEAT_NO_ANSWER: "no_answer", PULSE_HEAT_NO_LIVE_SAMPLE: "no_live_sample",
                                  PULSE_HEAT_STALE: "stale",
                                  PULSE_HEAT_NOT_CURRENT_MODE: "not_current_mode"}.get(v, f"sentinel_0x{v:04X}")
                meas, meas_why = _heat(_le(raw, off + PULSE_REC_HEAT_MEAS_OFF, 2))
                tgt, tgt_why = _heat(_le(raw, off + PULSE_REC_HEAT_TARGET_OFF, 2))
                # Heating VOLTAGE at the same instant (20-byte records only):
                # bus = load voltage the CC loop last measured (cached, up to
                # ~2 s old when settled; 0xFFFE = older than 10 s), cmd = the
                # TPS setpoint at that instant. 0xFFFC = output off.
                def _volt(v):
                    val, why = _heat(v)
                    return val, ("output_off" if v == PULSE_HEAT_NOT_CURRENT_MODE else why)
                if size >= PULSE_REC_VOLT_LEN:
                    bus, bus_why = _volt(_le(raw, off + PULSE_REC_HEAT_BUS_OFF, 2))
                    cmd, cmd_why = _volt(_le(raw, off + PULSE_REC_HEAT_CMD_OFF, 2))
                else:
                    bus, bus_why = None, "firmware_no_voltage"
                    cmd, cmd_why = None, "firmware_no_voltage"
                # WHEN heat_meas / heat_bus were read, relative to this pulse's
                # trigger (24-byte records): int16 in 0.1 ms, negative = before
                # the trigger; -32768 = not dated. A "pulse watch" read of the
                # firing board lands within ~5 ms; a cached one can be 0.5-2 s
                # old. flags bit3: the trigger stamp was lost, so the dt is
                # against the firmware's accounting time instead.
                def _dt(v):
                    v = v - I16_RANGE if v >= I16_SIGN_BIT else v
                    return None if v == -I16_SIGN_BIT else v / DT_UNITS_PER_MS
                # flags bit4 (24-byte records): the reading is NOT from the pulse
                # watch -- it is the CC loop / guardian cache (or none). None on
                # older firmware, where the bit does not exist.
                if size >= PULSE_REC_TIMING_LEN:
                    meas_dt = _dt(_le(raw, off + PULSE_REC_MEAS_DT_OFF, 2)) if meas is not None else None
                    bus_dt = _dt(_le(raw, off + PULSE_REC_BUS_DT_OFF, 2)) if bus is not None else None
                    dt_why = None
                    from_cache = bool(fl & PULSE_FLAG_FROM_CACHE)
                else:
                    meas_dt = bus_dt = None
                    dt_why = "firmware_no_timing"
                    from_cache = None
                recs.append({"filament": raw[off], "flags": fl, "seq": _le(raw, off + 2, 2),
                             "tOnUs": _le(raw, off + 4, 4), "durationUs": _le(raw, off + PULSE_REC_DURATION_OFF, 2),
                             "read165": None if (fl & 0x04 and (rb & BYTE_MASK) == PULSE_READ165_UNVERIFIED) else rb,
                             "on_mismatch": bool(fl & 0x01),
                             "hv_stuck_on": bool(fl & 0x02),
                             "unverified": bool(fl & 0x04),
                             "heat_meas_mA": meas, "heat_meas_unavailable": meas_why,
                             "heat_target_mA": tgt, "heat_target_unavailable": tgt_why,
                             "heat_bus_mV": bus, "heat_bus_unavailable": bus_why,
                             "heat_cmd_mV": cmd, "heat_cmd_unavailable": cmd_why,
                             "heat_meas_dt_ms": meas_dt, "heat_bus_dt_ms": bus_dt,
                             "heat_dt_unavailable": dt_why,
                             "trigger_time_approx": bool(fl & PULSE_FLAG_TRIGGER_APPROX),
                             "heat_from_cache": from_cache,
                             # gated run: staged 0x00, the filament was not hot --
                             # the edge was used up and NOTHING was emitted
                             "suppressed_not_hot": bool(fl & PULSE_FLAG_SUPPRESSED_NOT_HOT)})
                off += size
            return {"ok": True, "total": _le(raw, 1, 2), "records": recs,
                    "record_bytes": size if n else None}
        return {"ok": False}
    if op == "capability":
        ch = int(body.get("channel", 0)) & BYTE_MASK
        pairs = body.get("pairs") or []
        payload = bytes([ch, len(pairs) & BYTE_MASK])
        for pr in pairs:
            payload += bytes([int(pr["bit"]) & BYTE_MASK]) + _u16(int(pr["width"]))
        resp = link.request(SHV_CAPABILITY, payload, timeout=LINK_TIMEOUT_LONG_S)
        raw = resp.get("raw") or []   # status, reject, channel, count, [bit, measuredUs]×count
        out = {"ok": _status_ok(resp)}
        if raw and raw[0] == 0 and len(raw) >= 4:
            out["reject"] = raw[1]
            results, off = [], 4
            for _ in range(raw[3]):
                if off + 3 > len(raw):
                    break
                results.append({"bit": raw[off], "measuredUs": _le(raw, off + 1, 2)})
                off += 3
            out["results"] = results
        return out
    if op == "fault_policy":
        # GET or SET the per-run fault policy (0=stop, 1=continue).
        # Two independent policies: board (CC/OCP fault) and mismatch (HC165 read-back).
        # Request body fields: board (optional int), mismatch (optional int).
        # Response: {ok, board, mismatch, mismatchCount, faultedSlots (list of slot ints)}
        payload = b""
        if "board" in body:
            payload = bytes([int(body["board"]) & 0x01])
        if "mismatch" in body:
            payload = (payload or bytes([0])) + bytes([int(body["mismatch"]) & 0x01])
        raw = link.request(SHV_FAULT_POLICY, payload).get("raw") or []
        # response: [status, board, mismatch, mismatch_count(4 LE), slots(8 LE)] = 15 bytes
        if raw and raw[0] == 0 and len(raw) >= SHV_FAULT_POLICY_LEN:
            slots64 = _le(raw, SHV_FAULT_SLOTS_OFF, U64_BYTES)
            faulted = [i for i in range(POWER_SLOTS) if (slots64 >> i) & 1]
            controller = int(body.get("controller", 1)) - 1
            faulted_filaments = [f for s in faulted
                                 for f in (MAPPING._board_to_fil.get((controller, s)),) if f is not None]
            return {"ok": True, "board": raw[1], "mismatch": raw[2],
                    "mismatchCount": _le(raw, 3, 4), "faultedSlots": faulted,
                    "faultedFilaments": faulted_filaments}
        return {"ok": False}
    if op == "trigger_delay":
        # GET or SET the SyncIn->fire trigger delay (µs), ALWAYS on every
        # connected controller -- the `controller` in the request is ignored on
        # purpose; see trigger_delay_all(). "applies" is False when the live
        # fire path can't honour the delay, so a set can't silently do nothing.
        return trigger_delay_all(int(body["delay_us"]) if "delay_us" in body else None)
    return {"ok": False, "error": "unknown op"}


DEAD_FIDS: dict[int, dict] = {}
"""fid -> {"reason": str, "by": str, "at": iso8601}. Provenance is not decoration:
an entry that can never expire and blocks energising needs to say why, or in
three months nobody knows why 55 is off and nobody dares clear it."""


def _dead_load() -> None:
    global DEAD_FIDS
    try:
        raw = json.loads(DEAD_STATE_PATH.read_text(encoding="utf-8"))
        entries = raw.get("dead") if isinstance(raw, dict) else None
        if isinstance(entries, dict):
            DEAD_FIDS = {int(k): dict(v) for k, v in entries.items()
                         if 0 <= int(k) < FILAMENT_COUNT}
            log.info("dead filaments: loaded %d from %s", len(DEAD_FIDS), DEAD_STATE_PATH.name)
    except FileNotFoundError:
        pass
    except Exception as e:
        # Do NOT start with an empty mask on a parse error: that would silently
        # re-enable every filament someone disabled. Refuse to start instead.
        raise SystemExit(f"dead filament state at {DEAD_STATE_PATH} is unreadable "
                         f"({e}). Fix or move the file; refusing to start with an "
                         f"empty mask, which would re-enable disabled filaments.")


def _atomic_write(path, text: str, tries: int = ATOMIC_WRITE_TRIES, wait_s: float = ATOMIC_WRITE_WAIT_S) -> None:
    """Write `text` to `path` through a temp file + rename, so a crash mid-write
    can never leave it truncated. The rename is retried: state/ lives under
    OneDrive on the rig, and while the sync client holds the file the rename
    fails with "Access is denied" (WinError 5, 2026-10-08 09:40). Raises if it
    still fails after tries x wait_s -- the caller must then treat the change
    as NOT made."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    for i in range(tries):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait_s)


_DEAD_NO_REASON_PREFIX = "(no reason recorded"
"""Text a dead entry's reason starts with when none was recorded."""


def _dead_reason_written(entry) -> bool:
    """True when a dead-list entry says WHY (not a script's placeholder)."""
    r = str((entry or {}).get("reason", "")).strip()
    return bool(r) and not r.startswith(_DEAD_NO_REASON_PREFIX)


def _dead_save() -> None:
    # atomic: a crash mid-write must not truncate the mask
    _atomic_write(DEAD_STATE_PATH,
                  json.dumps({"dead": {str(k): v for k, v in sorted(DEAD_FIDS.items())}}, indent=2))


FILAMENT_NOTES: dict[int, dict] = {}
"""── Filament notes ──────────────────────────────────────────────────────────
A free-text note per PHYSICAL filament (FID): what was seen, what was
swapped, why it is dead. Bookkeeping only -- nothing reads a note to decide
anything, so writing one needs no lease. fid -> {"note", "by", "at"}."""
NOTE_MAX_CHARS = 2000
"""Longest note accepted, in characters. source: a few sentences of history;
longer belongs in a document that the note can name."""
_NOTES_LOAD_ERROR: list = [None]
"""Set when the file exists but cannot be read: writes are then refused, so a
save never replaces notes this process could not load."""


def _notes_load() -> None:
    global FILAMENT_NOTES
    try:
        raw = json.loads(NOTES_STATE_PATH.read_text(encoding="utf-8"))
        entries = raw.get("notes") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            raise ValueError('no "notes" table')
        FILAMENT_NOTES = {int(k): dict(v) for k, v in entries.items()
                          if 0 <= int(k) < FILAMENT_COUNT and isinstance(v, dict)}
        _NOTES_LOAD_ERROR[0] = None
    except FileNotFoundError:
        _NOTES_LOAD_ERROR[0] = None
    except Exception as e:
        # Not a safety mask, so the backend still starts -- but read-only for
        # notes until the file is fixed (a save would erase what is in it).
        _NOTES_LOAD_ERROR[0] = f"{NOTES_STATE_PATH} is unreadable ({e}); fix or move it"
        log.error("filament notes: %s -- notes are read-only until then", _NOTES_LOAD_ERROR[0])


def _notes_save() -> None:
    _atomic_write(NOTES_STATE_PATH,
                  json.dumps({"notes": {str(k): v for k, v in sorted(FILAMENT_NOTES.items())}},
                             indent=2))   # ASCII (\\u escapes): _atomic_write uses the
                                          # platform encoding, cp1252 on the rig PC


def filament_note_set(fid, note, who: str) -> dict:
    """Set (or, with an empty note, delete) the note of one PHYSICAL filament."""
    try:
        f = int(fid)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"fid must be an integer 0..{FILAMENT_COUNT - 1}, got {fid!r}"}
    if not 0 <= f < FILAMENT_COUNT:
        return {"ok": False, "error": f"fid {f} outside 0..{FILAMENT_COUNT - 1}"}
    if note is not None and not isinstance(note, str):
        return {"ok": False, "error": f"note must be text, got {type(note).__name__}"}
    text = (note or "").strip()
    if len(text) > NOTE_MAX_CHARS:
        return {"ok": False, "error": f"note is {len(text)} characters; the limit is {NOTE_MAX_CHARS}"}
    with _NOTES_LOCK:
        if _NOTES_LOAD_ERROR[0]:
            return {"ok": False, "error": _NOTES_LOAD_ERROR[0]}
        before = FILAMENT_NOTES.get(f)
        if text:
            FILAMENT_NOTES[f] = {"note": text, "by": who,
                                 "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
        else:
            FILAMENT_NOTES.pop(f, None)
        try:
            _notes_save()
        except OSError as exc:
            if before is None:
                FILAMENT_NOTES.pop(f, None)
            else:
                FILAMENT_NOTES[f] = before
            return {"ok": False, "error": f"not saved: {exc}"}
        entry = FILAMENT_NOTES.get(f)
    log.info("filament %d note %s by %s", f, "set" if text else "cleared", who)
    return {"ok": True, "fid": f, "note": entry}


# PowerState values that put power ON the filament, so the ones a dead filament
# must be refused. STOP(1)/SLEEP(2) leave the output off; STANDBY(3) enables it
# at the firmware's 0.8 V floor, so it is NOT a no-power state and is included.
#
# STOP and SLEEP are deliberately ALWAYS allowed, even for a dead filament:
# refusing them would make it impossible to turn a faulty filament OFF, which
# inverts the whole point. Enforcement blocks energising, never de-energising.

# ── The ACTIVE ladder guard ──────────────────────────────────────────────────
# Jumping straight to ACTIVE (firing current) is NOT ALLOWED: it damages the
# filament, and a filament that fails inside the vacuum cannot be repaired.
# The ladder is STOP -> SLEEP -> STANDBY -> IDLE -> (settle) -> ACTIVE.
#
# Measured here 2026-09-17 on ch1.8, commanding ACTIVE 2900 mA from cold: 740 mV
# / 2067 mA of inrush, then the output COLLAPSED to 0 mV / 0 mA for ~10 s before
# the firmware's guardian revived it. That is the hazard, visible on a simulated
# load; on a real filament it is not something to find out empirically.
#
# Enforced here rather than left to callers for the same reason as the dead mask:
# the client that filters is not the only client. A bare curl or the GUI would
# otherwise put full firing current on a cold filament and this backend would
# carry it out.
# For messages. A refusal that says "currently at power state 3" makes the
# reader go look up what 3 is, which is the same bare-integer problem the SHV
# arm reject codes had -- and this one is on the path people hit while trying to
# heat a filament, so it should read without a lookup.
# RP2350 UartStatusCode, for turning a bare status byte into something a
# caller can act on. Unknown codes print as the number rather than a guess.


# ── filament order (USER_INDEX -> FID), held HERE so it outlives a script ────
# A client-side LENS, not something this backend applies: every endpoint here
# speaks FID and keeps doing so. It lives in the backend only so a second script
# sees the same numbering the first one set, instead of every run silently
# starting at identity.
#
# PERSISTED, like DEAD_FIDS (state/filament_order.json), so the numbering a
# script set survives a backend restart. It used to be forgotten on purpose,
# and the reason still stands: a permutation reloaded into a rig whose
# backplane has since been rewired sends every command to the wrong filament,
# and nothing announces it -- every index stays in range, every call succeeds.
# So the file also records the WIRING it was set against (the active lists,
# _mapping_fingerprint) and is restored only onto the same wiring; anything
# else starts at identity and says why in the log.
FILAMENT_ORDER: list[int] | None = None
"""None = identity"""
ORDER_SET_BY: str = ""
"""Who set the filament order now in force (client name, or 'restored from disk')."""
ORDER_SET_AT: float = 0.0
"""Monotonic time the order in force was set; 0.0 = restored or never set. unit: s."""
ORDER_SAVED_FP: str | None = None
"""wiring the current order was set against"""
# Bumped on every change of the order (reported as "rev"). The check itself
# uses order_token(), a fingerprint of the mapping: every POST sends the token
# its numbers were translated with, and one made under a different mapping is
# refused (see _order_stale). 2026-10-08: one CTClient
# set a new order while another kept its old snapshot, so a pre-heat and the
# shot that followed it went to NEIGHBOURING filaments (60 heated, 61 fired)
# for over an hour. The epoch alone only changes when the backend restarts.
ORDER_REV: int = 0
"""Revision counter of the order, reported as 'rev'; the staleness check uses order_token() instead. unit: revisions."""


def _mapping_fingerprint() -> str:
    """The wiring an order is valid for: every controller's active list (power
    slot -> filament). Changes whenever the mapping does."""
    h = hashlib.sha1()
    for c in range(FILAMENT_COUNT // FILAMENTS_PER_CONTROLLER):
        h.update(MAPPING.active_list(c))
    return h.hexdigest()[:FINGERPRINT_CHARS]


def _order_save() -> None:
    """Caller holds _ORDER_LOCK. Atomic, like _dead_save."""
    global ORDER_SAVED_FP
    ORDER_SAVED_FP = _mapping_fingerprint()
    _atomic_write(ORDER_STATE_PATH, json.dumps({
        "order": FILAMENT_ORDER, "set_by": ORDER_SET_BY,
        "saved_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "mapping_fingerprint": ORDER_SAVED_FP}, indent=2))


def _order_load() -> None:
    """Restore the saved order -- only onto the wiring it was set against.
    An unreadable file or another wiring starts at identity, loudly."""
    global FILAMENT_ORDER, ORDER_SET_BY, ORDER_SAVED_FP
    try:
        raw = json.loads(ORDER_STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except Exception as e:
        log.warning("filament order: %s is unreadable (%s) -- starting at identity",
                    ORDER_STATE_PATH.name, e)
        return
    order = raw.get("order") if isinstance(raw, dict) else None
    if order is None:
        return
    why = order_validate(order)
    if why:
        log.warning("filament order: saved order is not valid (%s) -- starting at identity", why)
        return
    fp = _mapping_fingerprint()
    if raw.get("mapping_fingerprint") != fp:
        log.warning("filament order: NOT restored -- it was set by %s at %s for a different "
                    "wiring (mapping %s, now %s). Starting at identity; set it again.",
                    raw.get("set_by") or "?", raw.get("saved_at") or "?",
                    raw.get("mapping_fingerprint"), fp)
        return
    FILAMENT_ORDER = [int(v) for v in order]
    ORDER_SAVED_FP = fp
    ORDER_SET_BY = f"{raw.get('set_by') or '?'} (restored from disk, saved {raw.get('saved_at')})"
    log.info("filament order restored from disk: set by %s at %s, %d entries differ from identity",
             raw.get("set_by") or "?", raw.get("saved_at") or "?",
             sum(1 for i, v in enumerate(FILAMENT_ORDER) if v != i))


def order_token() -> str:
    """A fingerprint of the mapping in force: two clients hold the same token
    exactly when every USER_INDEX names the same filament for both -- so a
    backend restart, or the same order set again, does not invalidate anyone,
    and any real change does."""
    order = list(FILAMENT_ORDER) if FILAMENT_ORDER else list(range(FILAMENT_COUNT))
    return hashlib.sha1(json.dumps(order).encode()).hexdigest()[:FINGERPRINT_CHARS]


def order_snapshot() -> dict:
    with _ORDER_LOCK:
        order = list(FILAMENT_ORDER) if FILAMENT_ORDER else list(range(FILAMENT_COUNT))
        return {"ok": True, "order": order, "identity": FILAMENT_ORDER is None,
                "epoch": ORDER_EPOCH, "set_by": ORDER_SET_BY,
                "rev": ORDER_REV, "token": order_token(),
                # The wiring changed since this order was set: it may now point
                # at other filaments. Set it again.
                "mapping_changed": (FILAMENT_ORDER is not None and ORDER_SAVED_FP is not None
                                    and ORDER_SAVED_FP != _mapping_fingerprint()),
                "set_at_s_ago": (round(time.monotonic() - ORDER_SET_AT, 1)
                                 if ORDER_SET_AT else None)}


# ── ACTIVE current floor ─────────────────────────────────────────────────────
# ACTIVE below the IDLE operating current is refused. The firmware clamps IDLE
# at 2 A but deliberately does NOT clamp ACTIVE, so this is the only guard on
# that direction, and the RP2350 side asked for it to live here.
#
# 1500 mA is the IDLE operating current this bench runs at, per the user. It is
# not a constant read out of the firmware -- there is none -- so if the idle
# operating point changes, change this with it.

# Schedules may not select Voltage mode: ShvHeatSetEntries rejects state 6 with
# BadArgument and refuses the whole batch. Caught here first so the caller is
# told WHICH entry is wrong instead of getting a batch-level reject. Direct
# board control (CH_SET_POWER_STATE via /api/cmd) may still use Voltage -- it is
# a bench/calibration mode, and only SCHEDULES are restricted.


_SAFETY_TOUCH_HV: float = 0.0
"""Monotonic time of the last HV command seen by the safety timers; 0.0 = none. unit: s."""


def safety_touch_hv(when: float | None = None) -> None:
    """Renew the dead-man timer for the HV grid MOSFETs. COMMANDS ONLY."""
    global _SAFETY_TOUCH_HV
    with _SAFETY_LOCK:
        _SAFETY_TOUCH_HV = when if when is not None else time.monotonic()


def note_grid_commanded(on: bool, fids=None, clear_all: bool = False) -> None:
    """Record grid MOSFETs commanded closed/open, and renew the timer.

    on=True: `fids` may now be closed. on=False: `fids` are open. clear_all:
    every MOSFET was cleared (SHV_DISARM)."""
    with _SAFETY_LOCK:
        if clear_all:
            _GRID_CLOSED.clear()
        elif on:
            _GRID_CLOSED.update(int(f) for f in fids or ())
        else:
            _GRID_CLOSED.difference_update(int(f) for f in fids or ())
    safety_touch_hv()


def safety_snapshot() -> dict:
    now = time.monotonic()
    with _SAFETY_LOCK:
        cfg = dict(_SAFETY)
        hv_age = (now - _SAFETY_TOUCH_HV) if _SAFETY_TOUCH_HV else None
        grid_closed = sorted(_GRID_CLOSED)
        events = list(_SAFETY_EVENTS[-SAFETY_EVENTS_SHOWN:])
        touch = dict(_SAFETY_TOUCH_FIL)
    active = {}
    for fid, (st, _when) in list(LAST_POWER_STATE.items()):
        if st != POWER_STATE_ACTIVE:
            continue
        t = touch.get(int(fid))
        # No touch recorded is NOT "just renewed" -- it means this backend has
        # never seen a command for it (e.g. it restarted while the filament was
        # already hot), which is precisely when the watchdog matters most.
        active[int(fid)] = {"idle_for_s": round(now - t, 1) if t else None,
                            "never_commanded": t is None}
    # The number stays for anything that was already reading it; the name goes
    # beside it so nothing downstream has to own a copy of the table.
    cfg["active_fallback_name"] = power_state_name(cfg["active_fallback"])
    with _SAFETY_LOCK:
        timed = {str(f): {"in_s": round(max(0.0, d - now), 1),
                          **({"then_idle_mv": int(ma)} if isinstance(ma, IdleMv)
                             else {"then_idle_ma": ma})}
                 for f, (d, ma) in sorted(ACTIVE_DEADLINES.items())}
    return {"ok": True, **cfg,
            "timed_active": timed,
            "active_filaments": active,
            "grid_closed": grid_closed,
            "hv_idle_for_s": round(hv_age, 1) if hv_age is not None else None,
            "hv_guard": hv_guard_snapshot(),
            "idle_v_over": idle_v_watch_snapshot(),
            "events": events}


def _safety_fallback_filaments(fids: list[int], state: int) -> None:
    """Walk these filaments back, grouped per controller like every other
    batch write here. Best effort and logged either way: a watchdog that
    raises is a watchdog that stops watching."""
    by_ctrl: dict[int, list[int]] = {}
    for f in fids:
        c0 = filament_to_board(f)[0]
        if c0 is not None:
            by_ctrl.setdefault(int(c0), []).append(int(f))
    for c0, group in by_ctrl.items():
        link = CONTROLLERS.get(c0 + 1)
        if not link or not link.client.connected:
            _safety_record("fallback_unreachable",
                           {"filaments": group, "controller": c0 + 1,
                            "error": "controller not connected — could not walk "
                                     "these back"})
            continue
        try:
            r = prep_filaments(link, c0, int(state), group, default_arg=0)
            _safety_record("fallback", {"filaments": group, "state": int(state),
                                        "applied": r.get("applied"),
                                        "failed": r.get("failed")})
        except Exception as exc:
            _safety_record("fallback_error", {"filaments": group, "error": str(exc)})


def _safety_loop() -> None:
    # Assigned below when a timer fires, so it has to be declared -- without
    # this the whole tick raises UnboundLocalError and the watchdog logs an
    # exception every second while watching nothing.
    global _SAFETY_TOUCH_HV
    # Latches so a held-off or unconfirmable state is recorded once, not every
    # tick -- an event log that repeats the same line 60 times a minute is one
    # nobody reads.
    _safety_held_for_run = False
    _safety_unknown_run = False
    _safety_grid_held_hv_off = False
    # Ends with the process's restart (_STOPPING): on Windows the old process
    # stays alive behind the new one, and a watchdog left running there acts
    # on the state it had -- 2026-10-27 it retried a timed VOLTAGE every second
    # against links it had already handed over ("controller not connected").
    while not _STOPPING.is_set():
        time.sleep(SAFETY_TICK_S)
        try:
            now = time.monotonic()
            with _SAFETY_LOCK:
                if not _SAFETY["enabled"]:
                    continue
                a_to = float(_SAFETY["active_timeout_s"])
                fallback = int(_SAFETY["active_fallback"])
                hv_to = float(_SAFETY["hv_timeout_s"])
                touch = dict(_SAFETY_TOUCH_FIL)
                hv_last = _SAFETY_TOUCH_HV
                hv_on = bool(_GRID_CLOSED)
            stale = []
            with _SAFETY_LOCK:
                timed_v = set(ACTIVE_DEADLINES)
            for fid, (st, _w) in list(LAST_POWER_STATE.items()):
                # A TIMED VOLTAGE is heating like ACTIVE (see _parse_timed_active)
                # and gets the same dead-man; an untimed one is a debug setting.
                if st != POWER_STATE_ACTIVE and not (st == POWER_STATE_VOLTAGE
                                                     and int(fid) in timed_v):
                    continue
                t = touch.get(int(fid))
                if t is None or (now - t) > a_to:
                    stale.append(int(fid))
            hv_stale = hv_on and (hv_last == 0.0 or (now - hv_last) > hv_to)
            if stale or hv_stale:
                running, unknown = _safety_schedule_running()
                if running:
                    # Renew both and say nothing: a run is the hardware being
                    # driven on purpose, and it ends on its own (the firmware
                    # enforces the plan's own totalMs).
                    with _SAFETY_LOCK:
                        for f in stale:
                            _SAFETY_TOUCH_FIL[f] = now
                        _SAFETY_TOUCH_HV = now
                    if not _safety_held_for_run:
                        _safety_record("held_for_run",
                                       {"filaments": stale, "hv": bool(hv_stale),
                                        "note": "a schedule is running — a run is "
                                                "active control, so the timers are "
                                                "renewed rather than fired"})
                        _safety_held_for_run = True
                    continue
                if unknown is not None:
                    # Could not confirm no run is in progress. Do NOT act
                    # blind: writing power states into a live run is the worse
                    # of the two failures, and a link too sick to answer this
                    # is a link the fallback could not be written over anyway.
                    # Recorded once, retried next tick.
                    if not _safety_unknown_run:
                        _safety_record("deferred_unknown_run",
                                       {"error": unknown,
                                        "note": "cannot confirm no schedule is "
                                                "running — not touching the "
                                                "hardware until it answers"})
                        _safety_unknown_run = True
                    continue
                _safety_held_for_run = False
                _safety_unknown_run = False
            if stale:
                # Clear the touch first so a controller that cannot be reached
                # does not make this fire again every tick.
                with _SAFETY_LOCK:
                    for f in stale:
                        _SAFETY_TOUCH_FIL[f] = now
                _safety_fallback_filaments(stale, fallback)
            if hv_stale:
                with _SAFETY_LOCK:
                    _SAFETY_TOUCH_HV = now
                rails = _hv_rails_known_off()
                if rails is True:
                    # Both HV rails confirmed OFF: a closed grid switch has
                    # nothing behind it, and it is what a manual switch test
                    # looks like. Held (the clock above restarts, so this asks
                    # again in hv_timeout_s), not opened. Unknown rails, or
                    # either rail on, open as before.
                    if not _safety_grid_held_hv_off:
                        _safety_record("grid_held_hv_off",
                                       {"note": "grid switch(es) closed with no command, but "
                                                "emission and focus are both OFF -- left as set; "
                                                "the dead-man opens them once HV is on"})
                        _safety_grid_held_hv_off = True
                else:
                    _safety_grid_held_hv_off = False
                    _safety_open_grid()
        except Exception as exc:          # never let the watchdog die
            log.exception("safety-watchdog tick failed: %s", exc)


# ── Timed ACTIVE: return to IDLE after active_s ─────────────────────────────
# ACTIVE commands may carry active_s (and optionally then_idle_ma). The clock is
# kept HERE, not in the client, so a script that dies or is interrupted still
# has its filaments brought back to IDLE on time. Independent of the dead-man
# watchdog above: that one still drops an ACTIVE nobody renews to SLEEP after
# active_timeout_s, whichever comes first.
ACTIVE_S_MAX = 3600.0
"""Longest timed ACTIVE accepted.
source: design choice. unit: s."""
TPS_MIN_OUTPUT_MV = 800
"""The TPS55289 output floor.
source: RP2350 bc::kTpsMinOutputMv (TPS55289 datasheet, 0.8 V minimum). unit: mV."""
ACTIVE_DEADLINE_TICK_S = 0.1
"""How often the timed-ACTIVE deadlines are checked.
source: design choice. unit: s."""
ACTIVE_DEADLINE_RETRY_S = 1.0
"""deferred (run in progress) or failed -> retry after"""


def _parse_timed_active(body: dict, state: int, filaments,
                        allow_voltage: bool = False) -> tuple[dict | None, str | None]:
    """(timed, error) from a state request's active_s / then_idle_ma.

    A TIMED VOLTAGE(6) is the voltage-mode stand-in for a timed ACTIVE (heat
    to a known output voltage, no CC loop -- 2026-10-14): same clock, same
    return to IDLE, and the caller applies the same IDLE-first ladder guard
    and dead-man watch. Single-filament requests only (allow_voltage).

    timed = {"active_s": s, "idle_ma": {fid: mA}} or None when not requested.
    then_idle_ma omitted: each filament returns to the IDLE current it was last
    commanded to -- and if that is not known the request is REFUSED, never
    defaulted: a timed ACTIVE with nowhere to go back to is not done.
    """
    raw_s, raw_ma = body.get("active_s"), body.get("then_idle_ma")
    raw_mv, raw_v = body.get("then_idle_mv"), body.get("then_idle_voltage")
    if raw_s is None:
        for k, v in (("then_idle_ma", raw_ma), ("then_idle_mv", raw_mv),
                     ("then_idle_voltage", raw_v)):
            if v is not None and v is not False:
                return None, f"{k} needs active_s (it is what a TIMED ACTIVE returns to)"
        return None, None
    if sum(v is not None and v is not False for v in (raw_ma, raw_mv, raw_v)) > 1:
        return None, ("give one of then_idle_ma (CC IDLE), then_idle_mv or "
                      "then_idle_voltage (voltage IDLE), not several")
    if int(state) == POWER_STATE_VOLTAGE and not allow_voltage:
        return None, ("a timed VOLTAGE(6) is single-filament only -- use "
                      "/api/filament-state per filament")
    if int(state) not in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE):
        return None, (f"active_s only applies to ACTIVE(5) or VOLTAGE(6), "
                      f"not {power_state_name(int(state))}")
    try:
        active_s = float(raw_s)
    except (TypeError, ValueError):
        return None, f"active_s must be a number of seconds, got {raw_s!r}"
    if not (0.0 < active_s <= ACTIVE_S_MAX):
        return None, f"active_s {active_s:g} out of range (0, {ACTIVE_S_MAX:g}] s"
    if filaments is None:
        return None, "a timed ACTIVE needs an explicit filament list"
    fids = [int(f) for f in filaments]
    if raw_ma is not None:
        try:
            ma = int(raw_ma)
        except (TypeError, ValueError):
            return None, f"then_idle_ma must be a number of mA, got {raw_ma!r}"
        if not (0 < ma <= IDLE_CEILING_MA):
            return None, f"then_idle_ma {ma} out of range 1..{IDLE_CEILING_MA} mA"
        return {"active_s": active_s, "idle_ma": {f: ma for f in fids}}, None
    if raw_mv is not None:
        try:
            mv = int(raw_mv)
        except (TypeError, ValueError):
            return None, f"then_idle_mv must be a number of mV, got {raw_mv!r}"
        if not (TPS_MIN_OUTPUT_MV <= mv <= IDLE_V_CEILING_MV):
            return None, (f"then_idle_mv {mv} out of range {TPS_MIN_OUTPUT_MV}.."
                          f"{IDLE_V_CEILING_MV} mV (the voltage IDLE ceiling)")
        return {"active_s": active_s, "idle_ma": {f: IdleMv(mv) for f in fids}}, None
    if raw_v:
        target, err = idle_target_from(body)
        if err:
            return None, err
        if target is not None:
            # back to CC IDLE at the target; its voltage is taken there and it is
            # switched to voltage IDLE (see IDLE_V_PENDING)
            idle_v_pending_add(fids, target, after_s=active_s)
            return {"active_s": active_s, "idle_ma": {f: target for f in fids}}, None
        back, err = idle_mv_for(fids)
        if err:
            return None, err
        return {"active_s": active_s, "idle_ma": back}, None
    with _SAFETY_LOCK:
        known = {f: LAST_IDLE.get(f) or LAST_IDLE_MA.get(f) for f in fids}
    missing = [f for f, v in known.items() if not v]
    if missing:
        return None, (f"no IDLE current known for filament(s) {missing} (nor an IDLE "
                      f"voltage) -- pass then_idle_ma (CC IDLE) or then_idle_voltage "
                      f"(voltage IDLE): what to return to after active_s")
    return {"active_s": active_s, "idle_ma": known}, None


# ── Voltage IDLE at a target CURRENT ─────────────────────────────────────────
# A voltage IDLE asked for at a current (idle_target_ma; scan_view passes its
# idle_ma): the filament first goes to CC IDLE at that current; once the
# current holds there (IDLE_V_SETTLE_S, voltage within IDLE_V_SETTLE_SPREAD_MV)
# the voltage it reads is the one, and it is switched to voltage IDLE at
# exactly that voltage -- also written to the IDLE voltage table. 2026-12-09:
# the table (learned once, at 1000 mA) was used as is and 27 filaments sat at
# 913-949 mA after a scan asked for 1200.
# "Holds" = the CC loop has settled, not "equals the target": the firmware CC
# IDLE sits 1-2.5 % under it (1168-1191 mA at 1200, 2026-12-09), and a 1.5 %
# window left 26 of 27 filaments waiting at CC IDLE.
IDLE_V_SETTLE_S = 3.0
"""The CC IDLE has settled once it held this long ... source: design choice. unit: s."""
IDLE_V_SETTLE_TOL_FRAC = 0.05
"""... within this fraction of the target current ... source: firmware CC IDLE
sits 1-2.5 % under the target (2026-12-09); a 1.5 % window left 26 of 27
waiting. unit: fraction."""
IDLE_V_SETTLE_SPREAD_MA = 10
"""... the last three currents this close together ... source: design choice. unit: mA."""
IDLE_V_SETTLE_SPREAD_MV = 20
"""... and the last three voltages this close together. source: design choice. unit: mV."""
IDLE_V_PENDING_MAX_S = 120.0
"""Not settled by then: the filament stays at its CC IDLE. source: design choice. unit: s."""
IDLE_V_PENDING: dict[int, dict] = {}
"""fid -> {"target", "expires", "ok_since", "mvs"} of each filament waiting
at CC IDLE for its voltage to be taken."""


def idle_target_from(body: dict) -> tuple[int | None, str | None]:
    """The voltage IDLE target current from a request (idle_target_ma), if any."""
    raw = body.get("idle_target_ma")
    if raw is None:
        return None, None
    try:
        ma = int(round(float(raw)))
    except (TypeError, ValueError):
        return None, f"idle_target_ma must be a number of mA, got {raw!r}"
    if not (1 <= ma <= IDLE_CEILING_MA):
        return None, f"idle_target_ma {ma} out of range 1..{IDLE_CEILING_MA} mA"
    return ma, None


def idle_v_pending_add(fids, target: int, after_s: float = 0.0) -> None:
    exp = time.monotonic() + float(after_s) + IDLE_V_PENDING_MAX_S
    with _SAFETY_LOCK:
        for f in fids:
            IDLE_V_PENDING[int(f)] = {"target": int(target), "expires": exp,
                                      "ok_since": None, "mvs": []}


def _idle_v_settle_tick(now: float) -> None:
    with _SAFETY_LOCK:
        pend = {f: dict(p) for f, p in IDLE_V_PENDING.items()}
    if not pend:
        return
    reads = _idle_v_readings()
    changed = False
    for f, p in pend.items():
        target = p["target"]
        with _SAFETY_LOCK:
            st = (LAST_POWER_STATE.get(f) or (None, 0))[0]
            at_cc = (st == POWER_STATE_IDLE and f not in IDLE_VOLT_NOW
                     and LAST_IDLE_MA.get(f) == target)
        if now > p["expires"]:
            rd = reads.get(f)
            if at_cc:
                log.warning("filament %d stays at CC IDLE %d mA: the current never held there "
                            "long enough to take its voltage (last read %s)", f, target,
                            f"{rd[0]} mV / {rd[1]} mA" if rd else "none")
            else:
                # Not at CC IDLE at all (12-09: 79/80 were at STOP from an HV
                # guard trip and this said "stays at CC IDLE").
                log.warning("filament %d: voltage IDLE at %d mA given up -- it is not at CC IDLE %d mA "
                            "but in state %s (last read %s)", f, target, target,
                            POWER_STATE_NAMES.get(st, st) if isinstance(st, int) else st,
                            f"{rd[0]} mV / {rd[1]} mA" if rd else "none")
            with _SAFETY_LOCK:
                IDLE_V_PENDING.pop(f, None)
            continue
        rd = reads.get(f)
        if not at_cc or rd is None:
            continue                         # still heating, or no fresh read yet
        mv, ma, c0 = rd
        if ma is None or abs(ma - target) > IDLE_V_SETTLE_TOL_FRAC * target:
            with _SAFETY_LOCK:
                if f in IDLE_V_PENDING:
                    IDLE_V_PENDING[f].update(ok_since=None, mvs=[])
            continue
        with _SAFETY_LOCK:
            q = IDLE_V_PENDING.get(f)
            if q is None:
                continue
            if q["ok_since"] is None:
                q.update(ok_since=now, mvs=[], mas=[])
            q["mvs"] = (q["mvs"] + [int(mv)])[-3:]
            q["mas"] = (q.get("mas", []) + [int(ma)])[-3:]
            ready = (now - q["ok_since"] >= IDLE_V_SETTLE_S and len(q["mvs"]) >= 3
                     and max(q["mvs"]) - min(q["mvs"]) <= IDLE_V_SETTLE_SPREAD_MV
                     and max(q["mas"]) - min(q["mas"]) <= IDLE_V_SETTLE_SPREAD_MA)
            take = sorted(q["mvs"])[1] if ready else None
        if not ready:
            continue
        if not (TPS_MIN_OUTPUT_MV <= take <= IDLE_V_CEILING_MV):
            log.warning("filament %d: %d mV at CC IDLE %d mA is outside the voltage IDLE range "
                        "-- it stays at CC IDLE", f, take, target)
            with _SAFETY_LOCK:
                IDLE_V_PENDING.pop(f, None)
            continue
        link = CONTROLLERS.get(c0 + 1)
        err = None
        if not (link and link.client.connected):
            err = "controller not connected"
        else:
            try:
                r = prep_filaments(link, c0, POWER_STATE_IDLE, [f], currents={f: take}, idle_v=True)
                if f not in (r.get("landed") or []):
                    err = r.get("error") or f"not applied (failed {r.get('failed')})"
            except Exception as exc:
                err = str(exc)
        if err:
            log.warning("filament %d: voltage IDLE %d mV (read at CC IDLE %d mA) not applied: %s "
                        "-- still at CC IDLE, tried again", f, take, target, err)
            with _SAFETY_LOCK:
                if f in IDLE_V_PENDING:
                    IDLE_V_PENDING[f].update(ok_since=None, mvs=[])
            continue
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        with _SAFETY_LOCK:
            IDLE_V_PENDING.pop(f, None)
            IDLE_MV_TABLE[f] = {"mV": int(take), "mA": int(ma), "at_mA": int(target),
                                "learned": stamp}
        changed = True
        log.info("filament %d: CC IDLE %d mA held (%d mA), its voltage %d mV taken -> voltage "
                 "IDLE %d mV", f, target, ma, take, take)
    if changed:
        err = _idle_mv_save()
        if err:
            log.warning("IDLE voltage table not saved: %s", err)


def idle_mv_for(fids) -> tuple[dict | None, str | None]:
    """({fid: IdleMv}, None) from the IDLE voltage table, or (None, why) naming
    every filament that has none -- never a guessed voltage."""
    with _SAFETY_LOCK:
        got = {int(f): (IDLE_MV_TABLE.get(int(f)) or {}).get("mV") for f in fids}
    missing = sorted(f for f, v in got.items() if not v)
    if missing:
        return None, (f"no IDLE voltage known for filament(s) {missing} -- learn it at "
                      f"their CC IDLE (POST /api/idle-voltage {{\"learn\": true}}) or set it")
    return {f: IdleMv(int(v)) for f, v in got.items()}, None


def _active_deadline_loop() -> None:
    """Walk filaments whose timed ACTIVE has run out back to IDLE. Held while a
    schedule is armed or running (the run owns the heating, as for the
    dead-man watchdog) and retried after a failed write; recorded either way."""
    deferred_logged = False
    while not _STOPPING.is_set():          # see _safety_loop
        time.sleep(ACTIVE_DEADLINE_TICK_S)
        try:
            now = time.monotonic()
            with _SAFETY_LOCK:
                due = {f: v for f, v in ACTIVE_DEADLINES.items() if v[0] <= now}
            if not due:
                continue
            # No longer ACTIVE (or no board): nothing to walk back.
            gone = [f for f in due
                    if not is_hot(f) or filament_to_board(f)[0] is None]
            if gone:
                with _SAFETY_LOCK:
                    for f in gone:
                        ACTIVE_DEADLINES.pop(f, None)
                for f in gone:
                    due.pop(f, None)
                if not due:
                    continue
            running, unknown = _safety_schedule_running()
            if running or unknown is not None:
                with _SAFETY_LOCK:
                    for f, (_d, ma) in due.items():
                        if f in ACTIVE_DEADLINES:
                            ACTIVE_DEADLINES[f] = (now + ACTIVE_DEADLINE_RETRY_S, ma)
                if not deferred_logged:
                    _safety_record("timed_active_deferred",
                                   {"filaments": sorted(due),
                                    "reason": unknown or "a schedule is armed/running — "
                                              "returning to IDLE when it ends"})
                    deferred_logged = True
                continue
            deferred_logged = False
            # Per controller and IDLE mode: a CC IDLE (mA) and a voltage IDLE
            # (IdleMv) are different frames.
            by_ctrl: dict[tuple, dict[int, int]] = {}
            for f, (_d, ma) in due.items():
                by_ctrl.setdefault((int(filament_to_board(f)[0]), isinstance(ma, IdleMv)),
                                   {})[f] = ma
            for (c0, idle_v), group in by_ctrl.items():
                link = CONTROLLERS.get(c0 + 1)
                landed, err = [], None
                if link and link.client.connected:
                    try:
                        r = prep_filaments(link, c0, POWER_STATE_IDLE, list(group),
                                           currents={f: int(v) for f, v in group.items()},
                                           default_arg=0, idle_v=idle_v)
                        landed = [int(f) for f in (r.get("landed") or [])]
                    except Exception as exc:
                        err = str(exc)
                else:
                    err = "controller not connected"
                left = [f for f in group if f not in landed]
                with _SAFETY_LOCK:
                    for f in left:
                        if f in ACTIVE_DEADLINES:
                            ACTIVE_DEADLINES[f] = (now + ACTIVE_DEADLINE_RETRY_S, group[f])
                _safety_record("timed_active_to_idle" if not left else "timed_active_to_idle_failed",
                               {"controller": c0 + 1, "to_idle": {str(f): int(group[f]) for f in landed},
                                "idle_mode": "voltage" if idle_v else "current",
                                "retrying": left, **({"error": err} if err else {})})
        except Exception as exc:          # never let it die
            log.exception("timed-active tick failed: %s", exc)


# ── Voltage IDLE overshoot watch ────────────────────────────────────────────
# A filament the backend holds at voltage IDLE must sit at its IDLE voltage.
# 2026-11-02 three did not and nothing noticed: P2 CH5.7 at 7.2 V / 2.3 A for
# ~3 min, P1 CH2.5 at 5.8 V, P1 CH2.4 at 3.4 V -- all recorded as IDLE (cause in
# the firmware, not found yet: boards on flaky channels, after a lost/recover
# or a neighbour's heating). This watch is the net under it: fresh readings
# held over the target -> the voltage IDLE is sent again; one that will not
# come down -> SLEEP. From the board monitor's cache, no I2C of its own.
IDLE_V_OVER_MV = 700
"""A voltage-IDLE filament is over its IDLE voltage when it reads more than
this above the target.
source: design choice (2026-11-02 overshoots were 0.7-4.4 V). unit: mV."""
IDLE_V_OVER_HOLD_S = 3.0
"""... on every fresh reading for this long"""
# ... AND the current says so. A real overshoot pushes the current up with the
# voltage (I = V/R); a false bus-voltage read leaves it where it was. 2026-11-02
# evening: filament 28 read 3404 mV against 2364 at an unchanged 1191 mA (the
# +1 V bit pattern the firmware's vmtrace holds as false) -- the watch would
# have re-sent, and after three, sent a healthy filament to SLEEP. Over = the
# current at least this much above what it draws at its IDLE voltage (the
# learned mA, else IDLE_V_OVER_REF_MA).
IDLE_V_OVER_MA_FRAC = 1.15
"""... AND its current is at least this multiple of the current it draws at
its IDLE voltage.
source: design choice (2026-11-02: false bus-voltage reads left the current unchanged). unit: ratio."""
IDLE_V_OVER_REF_MA = 1200
"""Reference current when a filament has no learned mA at its IDLE voltage.
source: the rig's CC IDLE current on 2026-11-02 (1200 mA). unit: mA."""
IDLE_V_FRESH_MS = 3000
"""A reading older than this does not count toward an overshoot.
source: design choice. unit: ms."""
IDLE_V_FIX_MAX = 3
"""corrections within IDLE_V_FIX_WINDOW_S ..."""
IDLE_V_FIX_WINDOW_S = 60.0
"""Corrections within this window count together; three of them and the
filament goes to SLEEP.
source: design choice. unit: s."""
IDLE_V_WATCH_TICK_S = 1.0
"""How often the voltage-IDLE overshoot watch looks at the cache.
source: design choice. unit: s."""
_IDLE_V_OVER: dict[int, dict] = {}
"""fid -> {"since", "mv", "ma", "target"}"""
_IDLE_V_FIXES: dict[int, list] = {}
"""fid -> [monotonic of each correction]"""
_IDLE_V_GAVE_UP: set = set()
"""sent to SLEEP: never re-sent IDLE, only SLEEP again"""


def _idle_v_readings() -> dict:
    """{fid: (bus_mV, current_mA, controller0)} -- fresh monitor readings only."""
    out = {}
    for cid in list(CONTROLLERS):
        try:
            rows, meta = monitor_board_rows(cid)
        except Exception as exc:
            note_failure("_idle_v_readings: monitor_board_rows", exc)
            continue
        if not meta.get("fresh"):
            continue
        for r in rows:
            age = r.get("age_ms")
            if r.get("bus_mV") is None or age is None or age > IDLE_V_FRESH_MS:
                continue
            f = MAPPING.filament_for_board(cid - 1, r["channel"], r["mux_port"])
            if f is not None:
                out[int(f)] = (int(r["bus_mV"]), r.get("current_mA"), cid - 1)
    return out


def _idle_v_watch_tick(now: float) -> None:
    with _SAFETY_LOCK:
        held = dict(IDLE_VOLT_NOW)
    for f in list(_IDLE_V_OVER) + list(_IDLE_V_GAVE_UP):
        if f not in held:
            _IDLE_V_OVER.pop(f, None)      # no longer a voltage IDLE: not ours
            _IDLE_V_GAVE_UP.discard(f)
    if not held:
        return
    reads = _idle_v_readings()
    for f, target in held.items():
        rd = reads.get(f)
        if rd is None:
            continue                        # no fresh reading: neither over nor cleared
        mv, ma, c0 = rd
        ref_ma = (IDLE_MV_TABLE.get(f) or {}).get("mA") or IDLE_V_OVER_REF_MA
        if mv <= target + IDLE_V_OVER_MV or ma is None or ma < ref_ma * IDLE_V_OVER_MA_FRAC:
            _IDLE_V_OVER.pop(f, None)
            _IDLE_V_GAVE_UP.discard(f)
            continue
        o = _IDLE_V_OVER.setdefault(f, {"since": now})
        o.update(mv=mv, ma=ma, target=target)
        if now - o["since"] < IDLE_V_OVER_HOLD_S:
            continue
        fixes = [t for t in _IDLE_V_FIXES.get(f, []) if now - t <= IDLE_V_FIX_WINDOW_S]
        link = CONTROLLERS.get(c0 + 1)
        if len(fixes) >= IDLE_V_FIX_MAX or f in _IDLE_V_GAVE_UP:
            # Given up on IDLE: SLEEP, and again while it still reads high --
            # never back to an IDLE that would raise a board out of control.
            again = f in _IDLE_V_GAVE_UP
            _safety_record("idle_v_overshoot_sleep",
                           {"filament": f, "target_mv": target, "measured_mv": mv,
                            "measured_ma": ma, "corrections": len(fixes), "again": again,
                            "message": (f"filament {f} still reads {mv} mV / {ma} mA after it "
                                        f"was sent to SLEEP -- SLEEP again" if again else
                                        f"filament {f} at voltage IDLE {target} mV reads {mv} mV / "
                                        f"{ma} mA after {len(fixes)} corrections in "
                                        f"{IDLE_V_FIX_WINDOW_S:.0f} s -- sent to SLEEP")})
            log.error("voltage IDLE overshoot: filament %d at %d mV (target %d) will not come "
                      "down -- SLEEP", f, mv, target)
            _safety_fallback_filaments([f], POWER_STATE_SLEEP)
            _IDLE_V_GAVE_UP.add(f)
            _IDLE_V_FIXES.pop(f, None)
            o["since"] = now
            continue
        ok, err = False, None
        if link and link.client.connected:
            try:
                r = prep_filaments(link, c0, POWER_STATE_IDLE, [f], currents={f: target},
                                   idle_v=True)
                ok = f in (r.get("landed") or [])
                if not ok:
                    err = r.get("error") or f"not applied (failed {r.get('failed')})"
            except Exception as exc:
                err = str(exc)
        else:
            err = "controller not connected"
        fixes.append(now)
        _IDLE_V_FIXES[f] = fixes
        o["since"] = now                    # the next correction waits a full hold again
        _safety_record("idle_v_overshoot",
                       {"filament": f, "target_mv": target, "measured_mv": mv, "measured_ma": ma,
                        "resent": ok, **({"error": err} if err else {}),
                        "message": f"filament {f} at voltage IDLE {target} mV read {mv} mV / "
                                   f"{ma} mA for {IDLE_V_OVER_HOLD_S:.0f} s -- voltage IDLE "
                                   f"sent again ({'landed' if ok else 'FAILED: ' + str(err)})"})
        log.warning("voltage IDLE overshoot: filament %d at %d mV / %s mA (target %d) -- "
                    "re-sent (%s)", f, mv, ma, target, "ok" if ok else err)


def idle_v_watch_snapshot() -> dict:
    now = time.monotonic()
    return {str(f): {"target_mv": o.get("target"), "measured_mv": o.get("mv"),
                     "measured_ma": o.get("ma"), "for_s": round(now - o["since"], 1)}
            for f, o in sorted(_IDLE_V_OVER.items())}


def _idle_v_watch_loop() -> None:
    while not _STOPPING.is_set():
        time.sleep(IDLE_V_WATCH_TICK_S)
        try:
            _idle_v_watch_tick(time.monotonic())
        except Exception as exc:          # never let it die
            log.exception("voltage IDLE watch tick failed: %s", exc)
        try:
            _idle_v_settle_tick(time.monotonic())
        except Exception as exc:
            log.exception("voltage IDLE from CC IDLE tick failed: %s", exc)


def _annotate_board_rows(cid: int, rows: list) -> None:
    """Add what the board grid needs to tell a DEAD filament from one that is
    simply not started: fid, dead (+ reason, from DEAD_FIDS) and power_state
    -- the firmware's own report (0x3D) when the monitor has it, else this
    backend's last commanded state (power_state_src says which; None = unknown,
    never guessed as STOP)."""
    with _DEAD_LOCK:
        dead = {f: dict(v) for f, v in DEAD_FIDS.items()}
    for r in rows:
        fid = MAPPING.filament_for_board(cid - 1, r["channel"], r["mux_port"])
        r["fid"] = fid
        r["gate_stuck"] = gate_stuck_at(cid, r["channel"], r["mux_port"])
        d = dead.get(fid) if fid is not None else None
        r["dead"] = d is not None
        r["dead_reason"] = (d or {}).get("reason")
        st, src = r.get("power_state"), "firmware" if r.get("power_state") else None
        if not st and fid is not None and fid in LAST_POWER_STATE:
            st, src = LAST_POWER_STATE[fid][0], "backend"
        r["power_state"] = int(st) if st else None
        r["power_state_name"] = POWER_STATE_NAMES.get(int(st)) if st else None
        r["power_state_src"] = src
        # The firmware says VOLTAGE for a voltage IDLE; this backend knows which.
        r["idle_voltage"] = bool(fid is not None and st == POWER_STATE_VOLTAGE
                                 and fid in IDLE_VOLT_NOW)
        if r["idle_voltage"]:
            r["power_state_name"] = "IDLE(V)"


def _raw_cmd_targets(cid: int, body: dict) -> list[tuple[int, int, int | None]]:
    """(channel, mux, fid) every board a raw /api/cmd or /api/power-cmd body
    addresses: target=single -> one board, else the board_mask bits."""
    out = []
    # /api/cmd's single-board form has no "target" at all: a channel and no
    # board_mask (build_payload). Read as an empty mask, it skipped the dead
    # and ladder checks entirely (found 2026-10-30).
    single = body.get("target") == "single" or (
        body.get("target") is None and body.get("board_mask") is None and "channel" in body)
    if single:
        ch, mux = int(body.get("channel", 0)), int(body.get("mux_port", 0))
        out.append((ch, mux))
    else:
        mask = body.get("board_mask") or [0] * CHANNELS_PER_CONTROLLER
        for ch in range(min(CHANNELS_PER_CONTROLLER, len(mask))):
            for mux in range(POSITIONS_PER_CHANNEL):
                if int(mask[ch]) & (1 << mux):
                    out.append((ch, mux))
    return [(ch, mux, MAPPING.filament_for_board(cid - 1, ch, mux)) for ch, mux in out]


def _raw_power_guard(cid: int, command: str, body: dict) -> tuple[dict | None, list, int | None]:
    """The raw proxies (/api/cmd, /api/power-cmd) used to forward a power
    command as-is, so the GUI's debug/batch buttons and tests could power a
    DEAD filament or jump STOP->ACTIVE -- the very things /api/filament-state
    refuses. Same rules here, never a silent partial: a single board, or a
    ladder block, refuses the WHOLE command (naming each board and why). A
    DEAD board in a board_mask is taken OUT of the mask and the rest is sent
    (2026-10-30: the GUI's select-all always included dead #90, so every batch
    VOLTAGE was refused); the body gets "_dead_skipped" for the reply.
    Returns (refusal | None, fids, state)."""
    command = command.upper()
    energising = False
    state = None
    if command == "CH_SET_POWER_STATE":
        try:
            state = int(body.get("state", 0))
        except (TypeError, ValueError):
            return ({"ok": False, "error": f"state must be an integer 1..6, got {body.get('state')!r}"},
                    [], None)
        energising = state in ENERGISING_STATES
    elif command == "CH_SET_TPS_ENABLE":
        energising = bool(body.get("enable"))
    elif command == "CH_SET_TPS_VOLTAGE":
        energising = True
    else:
        return None, [], None
    targets = _raw_cmd_targets(cid, body)
    fids = [f for _ch, _m, f in targets if f is not None]
    blocked = []
    if energising and body.get("allow_dead"):
        # Explicitly asked for (the GUI's "include dead filaments" tests).
        # The ladder below still applies; only the dead mask is waived.
        forced = [f for _ch, _m, f in targets if f in dead_fids()]
        if forced:
            log.warning("%s on DEAD filament(s) %s -- allow_dead set (controller %d)",
                        command, forced, cid)
    elif energising:
        with _DEAD_LOCK:
            dead = {f: dict(v) for f, v in DEAD_FIDS.items()}
        hit = [(ch, mux, f) for ch, mux, f in targets if f in dead]
        if hit and body.get("board_mask") is not None and body.get("target") != "single":
            mask = [int(x) & BYTE_MASK for x in list(body["board_mask"])[:CHANNELS_PER_CONTROLLER]]
            mask += [0] * (CHANNELS_PER_CONTROLLER - len(mask))
            for ch, mux, _f in hit:
                mask[ch] &= ~(1 << mux) & BYTE_MASK
            if not any(mask):
                blocked.append("every selected board is marked dead")
            else:
                body["board_mask"] = mask
                body["_dead_skipped"] = [f"Power {cid} CH{ch + 1}.{mux + 1} (filament {f})"
                                         for ch, mux, f in hit]
                log.info("%s: dead %s left out of the batch (controller %d)", command,
                         [f for _c, _m, f in hit], cid)
                targets = [t for t in targets if t[2] not in dead]
                fids = [f for _ch, _m, f in targets if f is not None]
        else:
            for ch, mux, f in hit:
                why = dead[f].get("reason")
                blocked.append(f"Power {cid} CH{ch + 1}.{mux + 1} (filament {f}) is marked dead"
                               + (f": {why}" if why else ""))
    if state == POWER_STATE_ACTIVE:
        for ch, mux, f in targets:
            if f is None:
                continue
            why = ladder_blocks_active(f)
            if why:
                blocked.append(f"Power {cid} CH{ch + 1}.{mux + 1} (filament {f}) may not go "
                               f"to ACTIVE: {why}")
    if blocked:
        what = POWER_STATE_NAMES.get(state, f"state {state}") if state else command
        return ({"ok": False, "refused": True, "blocked": blocked,
                 "error": f"{what} refused — nothing was sent. " + "; ".join(blocked[:MSG_BOARDS_SHOWN])
                          + (f"; and {len(blocked) - MSG_BOARDS_SHOWN} more" if len(blocked) > MSG_BOARDS_SHOWN else "")},
                fids, state)
    if state in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE):   # last: see /api/filament-state
        vr = heat_refusal(f"raw {command} to {power_state_name(state)}")
        if vr:
            return {"ok": False, "refused": True, "error": vr}, fids, state
    elif state in (POWER_STATE_STANDBY, POWER_STATE_IDLE):
        vr = vacuum_heat_refusal(f"raw {command} to {power_state_name(state)}")
        if vr:
            return {"ok": False, "refused": True, "error": vr}, fids, state
    return None, fids, state


def _power_reply(cid: int, command: str, body: dict, resp, fids: list) -> tuple[dict, list]:
    """What a raw power command really did, from the FIRMWARE's reply: ok only
    when it says OK; a board_mask reply ([status, mask8, applied8, failed8,
    state, mV16]) names every board that did not apply. Returns (fields for the
    HTTP reply, the fids that DID apply). 2026-10-30: /api/cmd answered ok:true
    to a batch VOLTAGE whose CH3 boards all failed (firmware BUS_ERROR), the GUI
    said 'VOLTAGE -> 47 boards', and none of them was recorded at VOLTAGE."""
    raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
    ok = bool(raw) and raw[0] == 0
    out: dict = {"ok": ok}
    applied = list(fids) if ok else []
    if (command.upper() == "CH_SET_POWER_STATE" and body.get("board_mask") is not None
            and len(raw) >= PSTATE_REPLY_LEN):
        applied, failed = [], []
        for ch in range(CHANNELS_PER_CONTROLLER):
            for mux in range(POSITIONS_PER_CHANNEL):
                f = MAPPING.filament_for_board(cid - 1, ch, mux)
                if (raw[PSTATE_APPLIED_OFF + ch] >> mux) & 1 and f is not None:
                    applied.append(f)
                if (raw[PSTATE_FAILED_OFF + ch] >> mux) & 1:
                    failed.append(f"Power {cid} CH{ch + 1}.{mux + 1}"
                                  + (f" (filament {f})" if f is not None else ""))
        out["applied"] = len(applied)
        if failed:
            out["failed"] = failed
            out["error"] = (f"{len(failed)} board(s) did not apply it (firmware "
                            f"{resp.get('status') or raw[0]}): " + ", ".join(failed[:MSG_FAILED_SHOWN])
                            + (f" and {len(failed) - MSG_FAILED_SHOWN} more" if len(failed) > MSG_FAILED_SHOWN else "")
                            + f"; {len(applied)} applied")
    elif not ok:
        out["error"] = (f"the firmware did not apply it ({resp.get('status') or 'no status'})"
                        if isinstance(resp, dict) else "no reply")
    return out, applied


def _board_word(fid: int) -> str:
    """'Power 1 CH2.1 (filament 8)' -- how an operator finds the board."""
    c0, ch, pos, _ = filament_to_board(int(fid))
    if c0 is None or ch is None:
        return f"an unmapped slot (filament {fid})"
    return f"Power {c0 + 1} CH{ch + 1}.{pos + 1} (filament {fid})"


def _why_not_applied(fid: int, rows_by_cid: dict) -> str:
    """Best explanation for a filament the firmware did not apply, from the
    board monitor's cached health (no request). Says 'reason unknown' rather
    than guess when the monitor has nothing."""
    c0, ch, pos, _ = filament_to_board(int(fid))
    if c0 is None or ch is None:
        return "it has no board slot in the mapping"
    cid = c0 + 1
    link = CONTROLLERS.get(cid)
    if not link or not link.client.connected:
        return f"Power {cid} is not connected"
    if cid not in rows_by_cid:
        try:
            rows_by_cid[cid] = {(r["channel"], r["mux_port"]): r for r in monitor_board_rows(cid)[0]}
        except Exception as exc:
            note_failure("_why_not_applied: monitor_board_rows", exc)
            rows_by_cid[cid] = {}
    r = rows_by_cid[cid].get((ch, pos))
    if not r or not r.get("present_valid"):
        return "the firmware did not apply it (board status unknown)"
    if r.get("channel_dark"):
        return f"the whole CH{ch + 1} is dark (its I²C mux is not answering)"
    if r.get("lost"):
        secs = (r.get("lost_for_ms") or 0) / MS_PER_S
        return f"the board is lost (not answering for {secs:.0f} s; the firmware keeps retrying)"
    if not r.get("present"):
        return "no board answers in that slot (absent or unplugged)"
    if r.get("tps_fault"):
        return "the board's TPS55289 reports a fault"
    return "the firmware did not apply it (the board is present; reason not reported)"


def _prep_summary(state: int, requested, out: dict, results: dict) -> str:
    """One readable paragraph for a batch power command: what landed, and for
    every filament that did not, WHERE it is and WHY. The structured lists
    (failed/excluded/ladder_blocked/...) stay alongside for programs."""
    name = POWER_STATE_NAMES.get(int(state), f"state {state}")
    rows: dict = {}
    parts: list[str] = []
    lines: list[str] = []
    for f in out.get("failed") or []:
        lines.append(f"{_board_word(f)}: {_why_not_applied(f, rows)}")
    for f in out.get("excluded") or []:
        lines.append(f"{_board_word(f)}: not sent — {_why_not_applied(f, rows)}")
    reasons = {k: v for r in results.values() for k, v in (r.get("ladder_reasons") or {}).items()}
    for f in out.get("ladder_blocked") or []:
        lines.append(f"{_board_word(f)}: refused — {reasons.get(str(f), 'blocked by the power ladder')}")
    for f in sorted({int(x) for r in results.values() for x in (r.get("unslotted") or [])}):
        lines.append(f"{_board_word(f)}: not sent — it has no power slot")
    for cid, r in sorted(results.items()):
        if r.get("error"):
            lines.append(f"Power {cid}: {r['error']}")
    dead = sorted({int(x) for r in results.values() for x in (r.get("dead_skipped") or [])})
    applied = int(out.get("applied") or 0)
    total = applied + len(out.get("failed") or [])
    parts.append(f"{name}: {applied} of {total} applied" if total else f"{name}: nothing applied")
    if lines:
        shown = lines[:MSG_PROBLEMS_SHOWN]
        parts.append(f"{len(lines)} problem(s): " + "; ".join(shown)
                     + (f"; and {len(lines) - MSG_PROBLEMS_SHOWN} more" if len(lines) > MSG_PROBLEMS_SHOWN else ""))
    if dead:
        parts.append(f"{len(dead)} marked dead, left off on purpose: "
                     + ", ".join(_board_word(f) for f in dead[:MSG_BOARDS_SHOWN])
                     + (" …" if len(dead) > MSG_BOARDS_SHOWN else ""))
    stopped = sorted({int(x) for r in results.values() for x in (r.get("dead_stopped") or [])})
    if stopped:
        parts.append(f"{len(stopped)} dead filament(s) sent to STOP instead of SLEEP")
    return ". ".join(parts) + "."


def dead_fids() -> set[int]:
    with _DEAD_LOCK:
        return set(DEAD_FIDS)


def split_dead(fids) -> tuple[list[int], list[int]]:
    """Partition an iterable of FIDs into (alive, dead), preserving order."""
    d = dead_fids()
    alive, dead = [], []
    for f in fids:
        (dead if int(f) in d else alive).append(int(f))
    return alive, dead


_dead_load()
_notes_load()
_order_load()


def _hv_lut_path(chan: str) -> Path:
    """Stable per-master, per-channel HV wiper→voltage LUT file. The HV/DS3502
    board lives on the MASTER controller, so the LUT is keyed by master id +
    channel; changing the master selects a different LUT."""
    ch = "focus" if str(chan).startswith("f") else "emission"
    return CALIB_DIR / f"hv_lut_p{MASTER}_{ch}.json"


# Hardware full-scale: DS3502 wiper 127 → these output levels.


def _lut_wiper_for_v(chan: str, mag_v: float) -> tuple[int, float, str]:
    """Interpolate target magnitude → (wiper, expect_v_signed, method).

    Reads the calibrated LUT from disk when available; falls back to a linear
    approximation using the hardware full-scale constant.  Same algorithm as
    the GUI's lutWiperForV() / lutSetV() in tests.js.
    """
    fp = _hv_lut_path(chan)
    lut = None
    if fp.is_file():
        try:
            lut = json.loads(fp.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            lut = None
    if lut and isinstance(lut.get("points"), list) and len(lut["points"]) >= 2:
        pts_raw = sorted(
            [{"w": int(p["wiper"]), "m": abs(float(p["v"]))} for p in lut["points"]],
            key=lambda p: p["w"],
        )
        mono: list[dict] = []
        max_seen = -1.0
        for p in pts_raw:
            if p["m"] >= max_seen:
                mono.append(p)
                max_seen = p["m"]
        sign = -1.0 if float(lut["points"][0]["v"]) < 0 else 1.0
        T = abs(mag_v)
        if T < mono[0]["m"]:
            return mono[0]["w"], sign * mono[0]["m"], "lut(clamped)"
        if T == mono[0]["m"]:
            return mono[0]["w"], sign * mono[0]["m"], "lut"
        if T > mono[-1]["m"]:
            return mono[-1]["w"], sign * mono[-1]["m"], "lut(clamped)"
        for i in range(len(mono) - 1):
            a, b = mono[i], mono[i + 1]
            if a["m"] <= T <= b["m"]:
                f = 0.0 if b["m"] == a["m"] else (T - a["m"]) / (b["m"] - a["m"])
                w = round(a["w"] + f * (b["w"] - a["w"]))
                return w, sign * T, "lut"
    full = _HV_FULL_V.get(chan, _HV_FULL_V["emission"])
    w = max(0, min(DS3502_WIPER_MAX, round(abs(mag_v) / full * DS3502_WIPER_MAX)))
    # expect_v from the wiper actually written, not the request -- they differ
    # when the request was out of range.
    return w, -(w / DS3502_WIPER_MAX * full), ("linear(no-lut,clamped)" if abs(mag_v) > full
                                  else "linear(no-lut)")


MASTER = 1
"""The MASTER controller carries the STM32 HV board; all STM32/ADC commands route
to it regardless of the per-target selection. Default Power 1; set via /api/master."""

STAGED_SCHEDULE: list = []
"""last schedule uploaded from the GUI"""

# ---------------------------------------------------------------------------
# Shared access — several programs, one bridge
# ---------------------------------------------------------------------------
# The ESP32 bridge is SINGLE-CLIENT: tcp_bridge.cpp accepts one socket on :3333
# and hard-rejects every other connect, so only one process can ever own a
# controller. This backend is that process — it owns both sockets, serializes
# every frame on the link's request lock and routes responses by seq — so any
# number of programs can share the hardware by speaking HTTP to this API
# instead of grabbing :3333 for themselves (that is why the server binds all
# interfaces and answers CORS: see main() and _json()).
#
# Reads are always free. Writes interleave frame-by-frame and are free too. A
# program that needs a stretch of UNINTERRUPTED time (a schedule download, a
# calibration sweep, an armed run) takes the cooperative LEASE below: while it
# is held only the holder may write, everyone else gets 409 + who holds it.
# The lease always expires on its own, so a client that crashes mid-run can
# never wedge the bench.


# ── Bulk TPS status (CH_GET_TPS_STATUS, mask form) ──────────────────────────

def read_tps_status(link: "ControllerLink", cid: int) -> dict:
    """One bulk CH_GET_TPS_STATUS on one controller, unpacked per filament.

    Returns {"ok", "filaments": {fid: {"present", "en", "fault", "struggling",
    "oe"}}, "oe_supported"}. Only boards the firmware actually READ appear
    (its valid mask): a board missing here was not read, which is not the same
    as "all clear". `oe` is None where the MODE register was not read, and for
    every board on firmware older than the OE read (57-byte reply) -- absent,
    never False, because False would claim the output is off.

    Byte layout: status@0, targeted@1, present@9, en@17, fault@25, hv@33,
    valid@41, struggling@49, oe@57, oe_valid@65 (8 bytes each)."""
    ft, flags, payload = build_payload("CH_GET_TPS_STATUS", {"board_mask": list(ALL_BOARDS_MASK)})
    # 8 s, not the 2 s /api/tps-struggling uses: this reads every board (probe,
    # EN, fault, MODE) and was measured at 139 ms on controller 1 but 0.4-1.5 s
    # -- once 13.6 s, just after connecting -- on controller 2's jitterier link.
    # Only a verify calls it, never a poll, so a long wait blocks nothing.
    resp = link.client.send_request(ft, payload, flags=flags, timeout=TPS_STATUS_TIMEOUT_S)
    raw = resp.get("raw") if isinstance(resp, dict) else None
    if not raw or raw[0] != 0 or len(raw) < TPS_ST_VALID_END:
        return {"ok": False, "error": f"bad CH_GET_TPS_STATUS reply ({len(raw or [])} bytes)",
                "filaments": {}}
    def bit(off, ch, pos):
        return off + CHANNELS_PER_CONTROLLER <= len(raw) and bool(raw[off + ch] & (1 << pos))
    has_valid = len(raw) >= TPS_ST_VALID_END
    has_struggling = len(raw) >= TPS_ST_STRUGGLING_END
    has_oe = len(raw) >= TPS_ST_OE_VALID_END
    out = {}
    for ch in range(CHANNELS_PER_CONTROLLER):
        for pos in range(POSITIONS_PER_CHANNEL):
            if not bit(1, ch, pos):                       # not targeted
                continue
            if has_valid and not bit(TPS_ST_VALID_OFF, ch, pos):        # not read
                continue
            f = MAPPING.filament_for_board(cid - 1, ch, pos)
            if f is None:
                continue
            out[int(f)] = {
                "present": bit(TPS_ST_PRESENT_OFF, ch, pos), "en": bit(TPS_ST_ENABLED_OFF, ch, pos),
                "fault": bit(TPS_ST_FAULT_OFF, ch, pos),
                "struggling": bit(TPS_ST_STRUGGLING_OFF, ch, pos) if has_struggling else None,
                "oe": (bit(TPS_ST_OE_OFF, ch, pos) if (has_oe and bit(TPS_ST_OE_VALID_OFF, ch, pos)) else None),
            }
    return {"ok": True, "filaments": out, "oe_supported": has_oe}


# ── Audit log: one line per state-changing request ─────────────────────────
# backend.log used to record almost nothing a person did: 84 shots, a MOSFET
# test and a switch test on 2026-09-23 left 14 lines, none of them a command.
# Every POST that CHANGES something now leaves one line -- who, what, and
# whether it worked -- including writes the lease refused. Reads that happen to
# be POSTs, and the renew heartbeats, are skipped: logged, they would bury the
# commands exactly as the per-retry reconnect warnings did.


# ---------------------------------------------------------------------------
# Measurement recorder. Records the STM32 per-pulse measurements (polled from
# /pulse_events) to rec_<ts>_pulses.csv for the whole session. start() arms
# the STM32 detector directly (adc_pulse_arm, same as the GUI's Per-pulse
# "Stream" button) rather than the ADC ring — the ring puts the STM32 in
# SPI-shot mode (sink=1), which stops it emitting per-pulse events at all
# (sync_on_falling/rising_edge only calls pulse_detector_edge_rise/fall in
# detector mode, sink=0), so a ring-based recorder would silently write an
# empty pulse .csv. There is no longer a raw-ADC-waveform (.bin) recording
# mode for the same reason.
# ---------------------------------------------------------------------------


def _sim_period_us(interval_ms: float) -> int:
    """The train's spacing in whole us; 0 (no spacing given) is 1 ms, as before."""
    return int(round(interval_ms * US_PER_MS)) if interval_ms > 0 else SIM_DEFAULT_PERIOD_US


def _sim_finish() -> None:
    """End of a simulated train, whether it ran or never started."""
    with _SIM_LOCK:
        _SIM_STATE["running"] = False
        _SIM_STATE["ended_at"] = time.monotonic()   # the HV guard waits out the last pulse
    # Stop the telemetry push and finalize the power-state report -- unless
    # a scan_view holds it for the rest of its view.
    for c2, l2 in CONTROLLERS.items():
        if c2 in _LIVE_PUSH and l2.client.connected and not _PUSH_HOLD \
                and time.monotonic() >= _PUSH_TAIL_UNTIL:
            set_scan_telemetry(l2, c2 - 1, False)
    RUN_RECORDER.stop()


def _start_scan_sim(host: str, count: int, interval_ms: float) -> dict:
    """Start the HARDWARE-timed trigger train: ONE call arms the ESP32's
    gptimer, which clocks every pulse at the real spacing. Done in the request,
    so a refused train (spacing too short for the pulse width, old firmware that
    cannot make this spacing, a train already running) comes back to the caller
    as the error -- it used to be dropped into _SIM_STATE and the caller only
    saw its shot time out. (The old HTTP-per-pulse loop ran ~4.6x too slow: 47
    ms/pulse instead of the real ~10 ms, which tripped TotalTimeout.)"""
    period_us = _sim_period_us(interval_ms)
    # How long the ESP32 took to START the train: the part of a simulated
    # trigger's timing nobody controls (HTTP, shares the ESP32's loop).
    t0 = time.monotonic()
    try:
        r = sync_post_burst(host, count, period_us, timeout=3.0)
    except Exception as exc:
        r = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    with _SIM_LOCK:
        _SIM_STATE["start_ms"] = round((time.monotonic() - t0) * MS_PER_S, 1)
        _SIM_STATE["start_ok"] = bool(r.get("ok"))
        _SIM_STATE["period_us"] = period_us
        _SIM_STATE["start_error"] = None if r.get("ok") else (r.get("error") or f"HTTP {r.get('status')}")
        _SIM_STATE["started_at"] = time.monotonic()   # the HV guard: this run is sim-driven
    if r.get("ok"):
        _tail_on_train_start(time.monotonic())
    return r


def _run_scan_sim(host: str, count: int, interval_ms: float, controller: int) -> None:
    """Poll a started train until it has fired or is stopped. The host does NOT
    pace pulses -- it only polls progress."""
    try:
        time.sleep(SIM_POLL_S)   # let the train start before the first status poll
        while True:
            with _SIM_LOCK:
                if _SIM_STATE["stop"]:
                    try:
                        sync_post_burst_stop(host, timeout=LINK_TIMEOUT_SHORT_S)
                    except Exception as exc:
                        note_failure("_run_scan_sim: sync_post_burst_stop", exc)
                    break
            st = {}
            try:
                st = sync_get_burst_status(host, timeout=LINK_TIMEOUT_SHORT_S)
            except Exception as exc:
                note_failure("_run_scan_sim: sync_get_burst_status", exc)
            with _SIM_LOCK:
                _SIM_STATE["fired"] = int(st.get("fired", _SIM_STATE.get("fired", 0)))
            if not st.get("running", False):
                break   # train finished (all pulses fired) or was stopped
            time.sleep(SIM_POLL_S)
    finally:
        _sim_finish()


def download_to_controller(link: "ControllerLink", controller: int, plan: dict,
                           channels=None, window: int | None = None) -> dict:
    # PIPELINED download: build the whole ordered frame list, then fire it with a
    # sliding window so the ~per-frame round-trip latencies overlap instead of
    # serializing. Order only matters within emit/heat (CLEAR must precede its
    # SET_ENTRIES); the firmware processes the UART stream in order, so one ordered
    # pipeline is safe. A non-OK / timed-out frame is counted as a failure and the
    # overall ok is False — the GUI's Verify (CRC) is the backstop.
    t_all = time.monotonic()
    link.hold_monitor(MONITOR_YIELD_S + MONITOR_YIELD_MARGIN_S)   # renewed per frame below
    reqs: list = []      # (frame_type, payload, flags) in send order
    labels: list = []
    cur_fil: list = []   # filament index for each req slot (None for non-current frames)

    reqs.append((SHV_SET_ACTIVE_LIST, MAPPING.active_list(controller), 0)); labels.append("active_list"); cur_fil.append(None)
    reqs.append((CH_SET_I2C_ENABLE_MASK, bytes([MAPPING.channel_mask(controller) & BYTE_MASK]), 0)); labels.append("mask"); cur_fil.append(None)

    # Per-filament currents — the ~48 frames/controller that DOMINATE the download.
    # Skip any whose (idle, active) matches what we last downloaded to this controller
    # (cache invalidated on connect / mapping change). `want` is the full intended set
    # so the cache can be refreshed to firmware truth on a successful download.
    with _DL_LOCK:
        cached = dict(_DL_CURRENTS_CACHE.get(controller, {}))
    want: dict[int, tuple] = {}
    cur_n = 0
    cur_skipped = 0
    for fil, cur in (plan.get("currents") or {}).items():
        f = int(fil)
        ctrl, ch, pos, _ = filament_to_board(f)
        if ctrl != controller:
            continue
        val = (int(cur.get("idle_mA", 0)), int(cur.get("active_mA", 0)))
        want[f] = val
        if cached.get(f) == val:      # firmware already has this value → skip the frame
            cur_skipped += 1
            continue
        cur_n += 1
        reqs.append((CH_FILAMENT_CURRENTS,
                     bytes([ch, pos]) + _u16(val[0]) + _u16(val[1]),
                     FLAG_SINGLE))
        labels.append("currents"); cur_fil.append(f)

    cfg = plan.get("config") or {}
    # gated (scan_view, fw 5c77778+) is a 12th byte, sent only when asked for:
    # older firmware refuses a 12-byte config. 11 bytes = ungated.
    reqs.append((SHV_SET_CONFIG,
                 _u32(int(cfg.get("interPulseMs", SHV_CFG_INTER_PULSE_MS))) + _u16(int(cfg.get("maxOnMs", SHV_CFG_MAX_ON_MS)))
                 + _u32(int(cfg.get("totalMs", SHV_CFG_TOTAL_MS))) + bytes([int(cfg.get("triggerEdge", 0)) & BYTE_MASK])
                 + (b"\x01" if cfg.get("gated") else b""), 0))
    labels.append("config"); cur_fil.append(None)

    # emission table — full global list (entry carries global filament 0-95)
    reqs.append((SHV_CLEAR_TABLE, b"", 0)); labels.append("emit_clear"); cur_fil.append(None)
    emit = plan.get("emission") or []
    # Dead filaments never make it into the table. Filtered (not rejected) to
    # match every other batch path, but NAMED in the result: a schedule is a
    # committed artifact and an entry quietly vanishing from it is how you end
    # up believing a filament was scanned when it never fired.
    emit_dead = sorted({int(e["filament"]) for e in emit if int(e["filament"]) in dead_fids()})
    if emit_dead:
        emit = [e for e in emit if int(e["filament"]) not in dead_fids()]
        log.warning("download_to_controller: dropped dead filaments %s from the "
                    "emission table (controller=%d)", emit_dead, controller)
    ent = bytearray()
    for e in emit:
        ent += bytes([int(e["filament"]) & BYTE_MASK, int(e["numPulses"]) & BYTE_MASK]) + _u16(int(e["widthUs"]))
    n = len(emit)
    emit_frames = 0
    for start in range(0, n, SHV_EMIT_CHUNK):
        count = min(SHV_EMIT_CHUNK, n - start)
        emit_frames += 1
        reqs.append((SHV_SET_ENTRIES, _u16(start) + bytes([count]) + bytes(ent[start * 4:(start + count) * 4]), 0))
        labels.append("emit"); cur_fil.append(None)

    # heating deltas — only THIS controller's filaments (local ch, pos)
    reqs.append((SHV_HEAT_CLEAR, b"", 0)); labels.append("heat_clear"); cur_fil.append(None)
    # Dead filaments out of the HEATING table too, not just the emission table.
    # Dropping them from emission alone means a dead filament never gets HV but
    # the schedule still drives it to ACTIVE mid-run -- and "must not be
    # energised" is the whole definition of dead. The asymmetry was invisible
    # because the emission filter is the one you notice.
    heat_dead = sorted({int(h["filament"]) for h in (plan.get("heating") or [])
                        if int(h["filament"]) in dead_fids()})
    if heat_dead:
        log.warning("download_to_controller: dropped dead filaments %s from the "
                    "heating table (controller=%d)", heat_dead, controller)
    heat = [h for h in (plan.get("heating") or [])
            if int(h["filament"]) not in dead_fids()
            and filament_to_board(int(h["filament"]))[0] == controller]
    heat.sort(key=lambda h: int(h["triggerIndex"]))
    hent = bytearray()
    for h in heat:
        _, ch, pos, _ = filament_to_board(int(h["filament"]))
        hent += (_u16(int(h["triggerIndex"])) + bytes([ch, pos, int(h["state"]) & BYTE_MASK, 0])
                 + _u16(int(h.get("milliamps", 0))))
    hn = len(heat)
    for start in range(0, hn, SHV_HEAT_CHUNK):
        count = min(SHV_HEAT_CHUNK, hn - start)
        reqs.append((SHV_HEAT_SET_ENTRIES, _u16(start) + bytes([count]) + bytes(hent[start * SHV_HEAT_ENTRY_BYTES:(start + count) * SHV_HEAT_ENTRY_BYTES]), 0))
        labels.append("heat"); cur_fil.append(None)

    total = len(reqs)

    def _on_prog(d):
        with _DL_LOCK:
            _DL_PROGRESS[controller] = {"phase": "pipelined", "done": d, "total": total}

    _on_prog(0)
    # Pause the background PING for this link while we own the bridge exclusively.
    # The PING competes for _request_lock every 1 s and stalls download frames for
    # up to 0.6 s each time it fires — pausing eliminates that dead time.
    link.set_poll_paused(True)
    # Pipeline depth: a deep window (8) overwhelms the ESP32 bridge's buffering on a
    # slow/variable link — frames execute on the RP2350 but their ACKs come back after
    # the per-frame deadline, so the pipeline false-fails them and serial-retries at 3 s
    # each (minutes). A shallower window lets the bridge return ACKs in time; a longer
    # per-frame timeout tolerates a late-but-valid ACK. Env-tunable to measure.
    _win = max(1, int(os.environ.get("CT_DL_WINDOW", "8")))
    _tmo = max(0.5, float(os.environ.get("CT_DL_TIMEOUT", "2.5")))
    if os.environ.get("CT_DL_PIPELINE"):
        # Legacy 8-in-flight pipeline. Measured ~50x SLOWER than serial on this bridge
        # (responses stall to ~1.2 s/frame vs ~20 ms serial). Kept behind an env flag only.
        results = _pipeline_reliable(link, reqs, window=_win, timeout=_tmo, on_progress=_on_prog)
    else:
        # Serial send: each frame round-trips in ~20 ms (with the interrupt RX ring the
        # RP2350 answers immediately), so a full ~14 KB schedule downloads in ~2 s and is
        # reliable (Verify/CRC confirms). One retry per frame covers a rare transient.
        #
        # window > 1: the first pass keeps `window` frames in flight. Any frame
        # not confirmed there sends everything from the FIRST such frame on
        # again, serially -- not just the failed ones, because a re-sent CLEAR
        # would wipe the entries already written after it.
        win = max(1, int(DOWNLOAD_WINDOW if window is None else window))
        results = []
        start = 0
        if win > 1:
            first = link.client.send_pipeline(reqs, window=win,
                                              timeout=DOWNLOAD_FRAME_TIMEOUTS_S[0],
                                              on_progress=_on_prog)
            bad = [i for i, r in enumerate(first) if not (isinstance(r, dict) and _status_ok(r))]
            start = bad[0] if bad else len(reqs)
            results = list(first[:start])
            pipeline_resent = len(reqs) - start
        for i, (ft, payload, flags) in enumerate(reqs[start:], start):
            link.hold_monitor()
            r = None
            # Every download frame is idempotent (writes a table slot / config
            # value). Three tries, each longer. The first is SHORT on purpose:
            # a normal reply takes 20-200 ms, and a reply that has not come in
            # 1 s has been LOST on the way back (2026-10-07: requests reached
            # the RP2350 intact, its loop never stalled past 220 ms, yet
            # replies never arrived) -- waiting 3 s for it made every lost
            # reply a 4-5 s upload. Now a lost reply costs ~1 s.
            for _tmo in DOWNLOAD_FRAME_TIMEOUTS_S:
                try:
                    r = link.client.send_request(ft, payload, flags=flags, timeout=_tmo)
                    if _status_ok(r):
                        break
                except Exception as exc:
                    r = {"ok": False, "error": str(exc)}
            results.append(r)
            _on_prog(i + 1)
    oks = [_status_ok(r) if isinstance(r, dict) else False for r in results]
    fails = [labels[i] for i, x in enumerate(oks) if not x]
    ok = not fails

    # Refresh the currents cache to firmware truth. On full success the firmware
    # holds `want` (sent + skipped). On partial failure, only evict the filaments
    # whose current frames actually failed — the rest are still good in firmware.
    failed_fils = {cur_fil[i] for i, x in enumerate(oks) if not x and cur_fil[i] is not None}
    with _DL_LOCK:
        merged = dict(_DL_CURRENTS_CACHE.get(controller, {}))
        merged.update(want)                          # promote sent+skipped to cache truth
        for f in failed_fils:
            merged.pop(f, None)                      # evict only the frames that failed
        _DL_CURRENTS_CACHE[controller] = merged

    link.set_poll_paused(False)
    total_ms = round((time.monotonic() - t_all) * MS_PER_S)
    with _DL_LOCK:
        _DL_PROGRESS[controller] = {"phase": "done", "done": total, "total": total}
    per_frame = total_ms / max(1, total)
    if win > 1:
        timing_extra = {"window": win, "resent": pipeline_resent}
    else:
        timing_extra = {"window": 1}
    print(f"[download] P{controller + 1}: {total_ms} ms, {total} frames "
          f"({per_frame:.0f} ms/frame) | currents {cur_n}f (+{cur_skipped} cached) · emit {emit_frames}f · heat {hn // SHV_HEAT_CHUNK + 1}f"
          + (f" · {len(fails)} FAILED: {fails[:MSG_BOARDS_SHOWN]}" if fails else ""), flush=True)

    # Record what is now in this controller's table, so /api/arm can re-check it
    # against the dead mask as it stands AT ARM TIME, not at download time.
    # Only on success: a failed download leaves the table in an unknown state, and
    # claiming to know its contents would be worse than admitting we do not.
    if ok:
        LOADED_EMIT_FIDS[controller] = {int(e["filament"]) for e in emit}
        LOADED_PLAN[controller] = copy.deepcopy(plan)
    else:
        LOADED_EMIT_FIDS.pop(controller, None)
        LOADED_PLAN.pop(controller, None)
    # The CRC belongs to the table we just wrote, and we have not read it yet --
    # drop any previous one rather than let a stale CRC vouch for new content.
    LOADED_CRC.pop(controller, None)
    out = {"controller": controller, "ok": ok, "emit": n, "heat": hn,
           "frames": total, "curSent": cur_n, "curCached": cur_skipped,
           "fails": len(fails), "failLabels": fails[:MSG_PROBLEMS_SHOWN],
           "timing": {"total": total_ms, **timing_extra}}
    if not ok:
        # Why, per failed frame (the firmware's error or "no answer"), so a
        # failed download reads as more than "failed".
        why = []
        for i, x in enumerate(oks):
            if x:
                continue
            r = results[i] if isinstance(results[i], dict) else {}
            why.append(f"{labels[i]}: {r.get('error') or ('status ' + str(r.get('status_code'))) if r else 'no answer'}")
        out["error"] = (f"Power {controller + 1}: {len(fails)} of {total} frames not accepted "
                        f"({'; '.join(why[:4])}{' …' if len(why) > 4 else ''}) after {total_ms / MS_PER_S:.1f} s "
                        f"-- the schedule on this controller is NOT the one sent")
    dropped = sorted(set(emit_dead) | set(heat_dead))
    if dropped:
        out["dead_skipped"] = dropped
    return out


# ---------------------------------------------------------------------------
# CT-scan prep ladder. Walk every filament a controller owns down a rest state
# (Stop→Sleep→Standby→Idle), then pre-heat the schedule's cold-start band to
# Active. ChSetPowerState (0x35) is single-board, so this loops the controller's
# populated boards. `state` is the PowerState (1..6); arg = mA for Idle/Active.
# ---------------------------------------------------------------------------
def prep_filaments(link: "ControllerLink", controller: int, state: int,
                   filaments=None, currents=None, default_arg: int = 0,
                   channels=DEFAULT_CHANNELS, allow_dead: bool = False,
                   idle_v: bool = False) -> dict:
    """Apply CH_SET_POWER_STATE to a set of this controller's filaments. `filaments`
    is a FID 0-95 list (only this controller's are touched); None = every
    populated board the controller owns. `currents` maps FID→mA for the
    Idle/Active arg (falls back to default_arg).

    idle_v (state IDLE only): IDLE in voltage mode -- each filament's IDLE
    voltage (`currents` as mV, else the IDLE voltage table), sent as the
    firmware's VOLTAGE(6) and recorded as a voltage IDLE. A filament with no
    IDLE voltage, or one over IDLE_V_CEILING_MV, is refused and named.

    Dead filaments are dropped here and returned in "dead_skipped". This is the
    enforcement point for the whole batch path BECAUSE it is where `None`
    expands to every populated board -- filtering in the endpoint instead would
    cover an explicit list and silently miss the broadcast case, which is the
    one that touches everything.
    """
    currents = currents or {}
    if filaments is None:
        fils = MAPPING.filaments(controller)
        not_this_controller: list[int] = []
    else:
        requested = [int(f) for f in filaments]
        fils = [f for f in requested if filament_to_board(f)[0] == controller]
        # Filaments this call was asked for but that MAPPING says belong to a
        # DIFFERENT controller (or no controller at all) -- expected/normal
        # when the caller is broadcasting one filaments= list across every
        # connected controller (the top-level /api/filament-prep handler does
        # exactly that), so this alone isn't an error. It only becomes one if
        # NO controller ends up claiming a requested filament -- the top-level
        # handler reconciles that across all `results`, see "excluded" there.
        not_this_controller = [f for f in requested if f not in fils]
    # Dead filaments out, AFTER the None expansion above so the broadcast case
    # is covered too. Only for states that energise: a dead filament must still
    # be STOPpable (see ENERGISING_STATES).
    dead_skipped: list[int] = []
    # allow_dead: the caller explicitly asked to power dead filaments too (the
    # GUI's "include dead filaments" test option -- re-checking whether a
    # filament marked dead really is). Never a default; logged every time.
    if allow_dead:
        forced = [f for f in fils if int(f) in dead_fids()]
        if forced and state in ENERGISING_STATES | {POWER_STATE_SLEEP}:
            log.warning("prep_filaments: allow_dead -- powering DEAD filaments %s "
                        "(state=%s, controller=%d)", forced, power_state_name(int(state)),
                        controller)
    elif state in ENERGISING_STATES:
        fils, dead_skipped = split_dead(fils)
        if dead_skipped:
            log.warning("prep_filaments: refused to energise dead filaments %s "
                        "(state=%d, controller=%d)", dead_skipped, state, controller)
    # DEAD_SLEEP_IS_STOP. SLEEP is not heating, but it is not off either: it
    # turns the board's isolated 12 V rail and the TPS EN pin ON. So it is not
    # in ENERGISING_STATES and a dead filament used to pass -- sleep_all(), and
    # the dead-man watchdog's ACTIVE->SLEEP fallback, powered the rail of every
    # filament the operator had marked "do not use". Skipping it is no better:
    # a dead filament left at ACTIVE would stay there. STOP is the one state
    # that is both lower and fully off, so a dead filament asked for SLEEP gets
    # STOP, and is named in dead_stopped.
    dead_stopped: dict = {}
    if int(state) == POWER_STATE_SLEEP and not allow_dead:
        fils, dead_sleep = split_dead(fils)
        if dead_sleep:
            dead_stopped = prep_filaments(link, controller, int(POWER_STATE_STOP),
                                          dead_sleep, channels=channels)
    # ACTIVE only from IDLE — see the ladder guard. Filtered, not rejected, so a
    # batch ladder that legitimately walks most boards up is not blocked by one
    # straggler; the blocked ones are NAMED so it cannot pass silently.
    # A LIST of FIDs, like dead_skipped and failed -- not a dict keyed by a
    # stringified index. JSON turns dict keys into strings, and every other
    # filament-list field here is a plain int list that the client re-keys from
    # FID to its own numbering; a dict would have skipped that translation and
    # reported FIDs to a script using a swap. Reasons go alongside, for humans.
    ladder_blocked: list[int] = []
    ladder_reasons: dict[str, str] = {}
    # ACTIVE floor applies to the batch path too. `currents` can carry a
    # per-filament override, so check the value each filament would actually
    # get, not just the batch default -- otherwise one override slips under it.
    if int(state) == POWER_STATE_ACTIVE:
        under = []
        for f in fils:
            ma = int(currents.get(f, currents.get(str(f), default_arg)) or 0)
            if ma < ACTIVE_FLOOR_MA:
                under.append(int(f))
                ladder_reasons[str(int(f))] = (f"ACTIVE {ma} mA is below the "
                                               f"{ACTIVE_FLOOR_MA} mA floor")
        if under:
            log.warning("prep_filaments: refused ACTIVE below %d mA for %s",
                        ACTIVE_FLOOR_MA, under)
            ladder_blocked.extend(under)
            fils = [f for f in fils if int(f) not in set(under)]
    # IDLE ceiling, the mirror of the floor above and filtered the same way.
    # Refused rather than passed through because the RP2350 CLAMPS this one
    # silently (kIdleMaxMilliamps): the batch would report these filaments as
    # applied, they would run at IDLE_CEILING_MA, and any wait for the current
    # that was asked for would never finish with nothing saying why. Per
    # filament, since `currents` can carry an override that the batch default
    # does not show.
    idle_v = bool(idle_v) and int(state) == POWER_STATE_IDLE
    if idle_v:
        # mV per filament: an explicit one, else the table. Never a default:
        # a voltage nobody chose for this filament is not an IDLE.
        mvs: dict[int, int] = {}
        for f in fils:
            v = currents.get(f, currents.get(str(f)))
            if v is None:
                v = (IDLE_MV_TABLE.get(int(f)) or {}).get("mV")
            if not v:
                ladder_reasons[str(int(f))] = ("no IDLE voltage known -- learn it at its CC "
                                               "IDLE (POST /api/idle-voltage {\"learn\": true}) "
                                               "or set it")
            elif not (TPS_MIN_OUTPUT_MV <= int(v) <= IDLE_V_CEILING_MV):
                ladder_reasons[str(int(f))] = (f"IDLE {int(v)} mV out of range "
                                               f"{TPS_MIN_OUTPUT_MV}..{IDLE_V_CEILING_MV} mV "
                                               f"(the voltage IDLE ceiling)")
            else:
                mvs[int(f)] = int(v)
                continue
            ladder_blocked.append(int(f))
        if ladder_blocked:
            log.warning("prep_filaments: refused voltage IDLE for %s", ladder_blocked)
        fils = [f for f in fils if int(f) in mvs]
        currents = mvs
    if int(state) == POWER_STATE_IDLE and not idle_v:
        over = []
        for f in fils:
            ma = int(currents.get(f, currents.get(str(f), default_arg)) or 0)
            if ma > IDLE_CEILING_MA:
                over.append(int(f))
                ladder_reasons[str(int(f))] = (
                    f"IDLE {ma} mA is above the {IDLE_CEILING_MA} mA ceiling — "
                    f"the RP2350 would clamp it silently and report success")
        if over:
            log.warning("prep_filaments: refused IDLE above %d mA for %s",
                        IDLE_CEILING_MA, over)
            ladder_blocked.extend(over)
            fils = [f for f in fils if int(f) not in set(over)]
    if int(state) == POWER_STATE_ACTIVE:
        # ONE paged bulk 0x3A for every board, not a per-filament loop -- see
        # read_cached_telemetry's docstring.
        arrivals: dict[int, str | None] = {}
        arrivals_known = False
        bulk: dict = {}
        try:
            bulk = read_cached_telemetry(link, controller) or {}
            arrivals = {int(k): (v or {}).get("arrival") for k, v in bulk.items()}
            arrivals_known = bool(bulk)
        except Exception as exc:
            note_failure("prep_filaments: read_cached_telemetry", exc)
        allowed = []
        for f in fils:
            ent = bulk.get(int(f)) or bulk.get(str(f)) or {}
            why = ladder_blocks_active(
                f, arrivals.get(int(f)), arrivals_known and int(f) in arrivals,
                ent.get("current_mA"), ent.get("target_mA"))
            if why is None:
                allowed.append(f)
            else:
                ladder_blocked.append(int(f))
                ladder_reasons[str(int(f))] = why
        fils = allowed
        if ladder_blocked:
            log.warning("prep_filaments: refused ACTIVE for %s (not at IDLE) "
                        "controller=%d", ladder_blocked, controller)
    # BATCHED, not per-filament. A per-filament flood (~48 CH_SET_POWER_STATE frames
    # back-to-back) overwhelmed the RP2350's UART+I2C and tripped its 2 s watchdog
    # ("Stop all" -> RP2350 reset). Instead send ONE MASKED frame per (channel,
    # current) group: an 8-bit TCA9554 mask for that channel. STOP/SLEEP write the
    # channel's iso/EN registers once for the whole mask (setPowerStateMasked), and
    # each frame touches <=8 boards so no single command blocks the loop long enough
    # to reset. Grouped by current so Idle/Active with per-filament targets still
    # batch per channel where the target matches. Response layout (per handler):
    # [status, mask[8], applied[8], failed[8], state, ...] -> applied[] at raw[9:17].
    # unslotted: filament_to_board() matched this controller but has no channel
    # (past slot 63, or a skipped channel) -- a real, reportable exclusion, not
    # a "belongs elsewhere" case like not_this_controller above.
    unslotted: list[int] = []
    if not fils:
        # ok only if nothing was refused: every filament blocked by a guard is
        # a request that did NOT happen, not an empty success.
        return _with_dead_stopped(
            {"controller": controller, "ok": not ladder_blocked, "applied": 0, "failed": [],
             "state": int(state), "touched": [], "not_this_controller": not_this_controller,
             "unslotted": unslotted, "dead_skipped": dead_skipped,
             "ladder_blocked": ladder_blocked, "ladder_reasons": ladder_reasons},
            dead_stopped)
    # One frame per argument (current, or mV for VOLTAGE), covering every
    # channel: the firmware runs a multi-channel STANDBY/IDLE/ACTIVE/VOLTAGE
    # mask on all eight I2C buses concurrently (RP2350 setPowerStateBroadcast),
    # so a frame per channel would serialise exactly what it parallelises.
    # STOP/SLEEP are expander writes, batched per channel in the firmware.
    groups: dict = {}   # arg -> bytearray(8) channel masks
    members: dict = {}  # arg -> [filament]
    for f in fils:
        _, ch, pos, _ = filament_to_board(f)
        if ch is None:            # unslotted/overflow filament (past slot 63, or a
            unslotted.append(f)   # skipped channel) -> has no power slot to address
            continue
        v = currents.get(str(f), currents.get(f, default_arg))
        arg = int(v if v is not None else default_arg)   # tolerate an explicit null
        m = groups.setdefault(arg, bytearray(CHANNELS_PER_CONTROLLER))
        m[ch] = (m[ch] | (1 << pos)) & BYTE_MASK
        members.setdefault(arg, []).append(f)
    reqs, keys = [], []
    wire_state = POWER_STATE_VOLTAGE if idle_v else int(state)
    for arg, m in groups.items():
        reqs.append((CH_SET_POWER_STATE, bytes(m) + bytes([int(wire_state) & BYTE_MASK]) + _u16(arg), 0))
        keys.append(arg)
    # Few frames (<=8, one per channel) and each is ~instant on the RP2350, so send
    # them serially via the reliable single-request path. _pipeline_reliable's
    # pipeline phase was spending ~5 s PER frame here (a 0.2 s op became 30 s) --
    # its per-frame deadlines mistime against the RP2350's interleaved heartbeat/
    # telemetry stream. The single-request path drains those cleanly.
    results = []
    for ft, payload, flags in reqs:
        try:
            results.append(link.client.send_request(ft, payload, flags=flags, timeout=3.0))
        except Exception as exc:
            results.append({"ok": False, "error": str(exc)})
    applied, failed = 0, []
    landed: list[int] = []
    landed_args: dict[int, int] = {}
    for key, r in zip(keys, results):
        raw = r.get("raw") if isinstance(r, dict) else None
        for f in members[key]:
            _, fch, fpos, _ = filament_to_board(f)
            appl = raw[PSTATE_APPLIED_OFF + fch] if (raw and len(raw) >= PSTATE_APPLIED_OFF + fch + 1) else 0
            if appl & (1 << fpos):
                applied += 1
                landed.append(int(f))
                landed_args[int(f)] = int(key)
            else:
                failed.append(int(f))
    # Record only what the firmware CONFIRMED it applied. Recording the intent
    # would let a failed write leave the backend believing a filament is at
    # IDLE, which is exactly the belief the ACTIVE guard depends on.
    note_power_state(landed, wire_state, landed_args, idle_v=idle_v)
    # A filament the guards refused (ladder_blocked) was asked for and not
    # done, the same as a failed one. It used to leave ok True: an
    # idle_all(default_ma=2500) refused every filament at the 2000 mA ceiling
    # and came back ok:true, applied 0 -- a request that did nothing, reported
    # as done.
    return _with_dead_stopped(
        {"controller": controller,
         "ok": not failed and not unslotted and not ladder_blocked, "applied": applied,
         "total": len(fils), "failed": failed, "state": int(state),
         **({"idle_voltage": True, "idle_mv": {str(f): landed_args[f] for f in landed}}
            if idle_v else {}),
         "landed": landed, "touched": fils, "not_this_controller": not_this_controller,
         "unslotted": unslotted, "dead_skipped": dead_skipped,
         "ladder_blocked": ladder_blocked, "ladder_reasons": ladder_reasons},
        dead_stopped)


# ── Heat-short test job (CTClient.heat_short_test, run for the GUI) ─────────
# One filament heated at a time with both rails up, watching focus for a short
# to emission (see CTClient.heat_short_test). It takes minutes, so the GUI
# starts it here and polls; a script can call ct.heat_short_test() directly.
HEAT_SHORT_CLIENT = "heat-short-test"
"""Client name the heat-short job holds the lease under."""
_HEAT_SHORT_LOCK = threading.Lock()
"""Guards _HEAT_SHORT."""
_HEAT_SHORT: dict[str, Any] = {"running": False, "rows": [], "result": None,
                                "error": None, "params": None, "started": None,
                                "finished": None, "abort": False}
"""State of the heat-short job: running, rows, result, error, params, times, abort."""
_HEAT_SHORT_KEYS = ("filaments", "heat_ma", "heat_s", "emission_v", "limit_ma",
                    "focus_v", "recover_s", "stop_on_short")
"""Parameter names the heat-short job accepts from the GUI."""


def heat_short_start(body: dict) -> dict:
    """Start the heat-short test in a backend thread. Refused while one runs."""
    kw = {k: body[k] for k in _HEAT_SHORT_KEYS if body.get(k) is not None}
    with _HEAT_SHORT_LOCK:
        if _HEAT_SHORT["running"]:
            return {"ok": False, "error": "a heat-short test is already running"}
        _HEAT_SHORT.update(running=True, rows=[], result=None, error=None, params=kw,
                           started=time.strftime("%Y-%m-%d %H:%M:%S"), finished=None,
                           abort=False)

    def _run():
        from ct.client._client import CTClient
        result, err = None, None
        try:
            port = int(os.environ.get("CT_GUI_PORT", "8770"))
            ct = CTClient("127.0.0.1", port=port, client_id=HEAT_SHORT_CLIENT, _local=True)

            def _progress(f, row):
                with _HEAT_SHORT_LOCK:
                    _HEAT_SHORT["rows"].append({"filament": int(f), **row})

            with ct.lease(ttl=LEASE_TTL_S, note="heat-short test"):
                result = ct.heat_short_test(progress=_progress,
                                            abort=lambda: _HEAT_SHORT["abort"], **kw)
            try:
                CALIB_DIR.mkdir(exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
                (CALIB_DIR / f"heat_short_test_{ts}.json").write_text(
                    json.dumps(result, indent=2, default=str), encoding="utf-8")
            except Exception as exc:
                log.warning("heat-short test: result not saved: %s", exc)
            shorts = [f for f, r in (result.get("results") or {}).items()
                      if r.get("verdict") == "short"]
            log.warning("heat-short test done: %s short(s) %s; problems: %s",
                        len(shorts), shorts, "; ".join(result.get("problems") or []) or "none")
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log.exception("heat-short test failed")
        with _HEAT_SHORT_LOCK:
            _HEAT_SHORT.update(running=False, result=result, error=err,
                               finished=time.strftime("%Y-%m-%d %H:%M:%S"))

    threading.Thread(target=_run, name="heat-short-test", daemon=True).start()
    return {"ok": True, "started": _HEAT_SHORT["started"], "params": kw}


def heat_short_status() -> dict:
    with _HEAT_SHORT_LOCK:
        return {"ok": True, **copy.deepcopy({k: v for k, v in _HEAT_SHORT.items()})}


# ── Bake-out job ─────────────────────────────────────────────────────────────
# After the tube was opened: every filament rests at its CC IDLE and takes a
# turn at a fixed voltage for a few seconds, around the ring, round and round,
# so at most ONE filament is above IDLE and the gas comes out one filament at
# a time. The vacuum sets the pace: a turn waits while the pressure is above
# pause_above (until it is under resume_below), and a turn is cut short above
# cut_above -- the vacuum latch (over the limit: everything to SLEEP) stays
# the last line and should never be reached. Runs here, in the backend, so it
# needs no process, terminal or open browser anywhere: started, watched and
# stopped through /api/bake (GUI card, or ct.bake_start / bake_stop). Each turn
# is a TIMED voltage hold, so the backend puts the filament back to IDLE when
# the hold runs out even if this thread is gone. Emission and focus are never
# touched. CSV per run in logs/bake/.
BAKE_CLIENT = "bake-out"
"""Client name the bake-out job holds the lease under."""
BAKE_LOG_DIR = LOG_DIR / "bake"
"""Directory of the per-run bake-out CSV files."""
BAKE_RECENT_ROWS = 200
"""Turn rows kept for /api/bake (the CSV has all of them).
source: design choice. unit: rows."""
BAKE_CYCLES_KEPT = 50
"""Cycle summaries kept for /api/bake.
source: design choice. unit: cycles."""
BAKE_POLL_S = 0.5
"""Vacuum poll during a turn and while waiting, s. source: the gauge sends ~1/s."""
# Default thresholds as fractions of the vacuum limit (user 2026-11-23).
BAKE_PAUSE_FRAC = 0.5
"""Default pause_above threshold as a fraction of the vacuum limit.
source: user 2026-11-23 (bake-out after opening; the latch must never be the
pacing mechanism). unit: fraction of the limit."""
BAKE_RESUME_FRAC = 0.4
"""Default resume_below threshold as a fraction of the vacuum limit.
source: user 2026-11-23. unit: fraction of the limit."""
BAKE_CUT_FRAC = 0.8
"""Default cut_above threshold as a fraction of the vacuum limit.
source: user 2026-11-23. unit: fraction of the limit."""
_BAKE_LOCK = threading.Lock()
"""Guards _BAKE."""
_BAKE: dict[str, Any] = {"running": False, "stop": False, "params": None, "started": None,
                         "finished": None, "by": None, "cycle": 0, "turns": 0,
                         "current": None, "waiting": None, "recent": [], "cycles": [],
                         "error": None, "stopped_by": None, "log": None}
"""State of the bake-out job: running, stop, params, cycle and turn counters, recent rows, cycles."""


class _BakeStop(Exception):
    """A stop request (or a latched trip) ended the bake-out."""


def _bake_params(body: dict) -> tuple[dict | None, str | None]:
    """Validated parameters, or the reason they are refused. Nothing is
    clamped: a value out of range is an error, never silently changed."""
    def num(key, default, lo, hi, kind=float):
        v = body.get(key, default)
        try:
            v = kind(v)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number, got {body.get(key)!r}")
        if not lo <= v <= hi:
            raise ValueError(f"{key}={v} outside {lo}..{hi}")
        return v

    def fids(key):
        v = body.get(key)
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError(f"{key} must be a list of filament numbers")
        out = [int(x) for x in v]
        bad = [x for x in out if not 0 <= x < FILAMENT_COUNT]
        if bad:
            raise ValueError(f"{key}: {bad} outside 0..{FILAMENT_COUNT - 1}")
        return out
    try:
        limit = vacuum_limit()
        p = {"mv": num("mv", BAKE_MV_DEFAULT, TPS_MIN_OUTPUT_MV, BAKE_MV_MAX, int),
             "hold_s": num("hold_s", BAKE_HOLD_S_DEFAULT, 1.0, BAKE_HOLD_S_MAX),
             "gap_s": num("gap_s", 0.5, 0.0, BAKE_GAP_S_MAX),
             "idle_ma": num("idle_ma", BAKE_IDLE_MA_DEFAULT, BAKE_IDLE_MA_MIN, IDLE_CEILING_MA, int),
             "cycles": num("cycles", 0, 0, BAKE_CYCLES_MAX, int),
             "skip": fids("skip") or [], "only": fids("only"),
             "pause_above": num("pause_above", BAKE_PAUSE_FRAC * limit, PRESSURE_MIN_TORR, limit),
             "resume_below": num("resume_below", BAKE_RESUME_FRAC * limit, PRESSURE_MIN_TORR, limit),
             "cut_above": num("cut_above", BAKE_CUT_FRAC * limit, PRESSURE_MIN_TORR, limit)}
    except ValueError as exc:
        return None, str(exc)
    if not p["resume_below"] < p["pause_above"] < p["cut_above"] < limit:
        return None, (f"need resume_below < pause_above < cut_above < the vacuum limit "
                      f"{limit:.1e}; got {p['resume_below']:.2e} / {p['pause_above']:.2e} / "
                      f"{p['cut_above']:.2e}")
    return p, None


def _bake_tripped() -> str | None:
    t = _HV_GUARD.get("tripped")
    if t:
        return f"HV guard tripped ({t.get('source')}, {t.get('at')})"
    if _VAC_LATCH[0]:
        return "vacuum latch set"
    return None


def _bake_wait_vacuum(p: dict) -> None:
    """Return once the pressure is under pause_above; when it is not, wait
    until it is under resume_below. A stop request or a trip raises."""
    v = vacuum_snapshot()["pressure_torr"]
    if v is not None and v < p["pause_above"]:
        return
    with _BAKE_LOCK:
        _BAKE["waiting"] = {"since": time.strftime("%H:%M:%S"), "pressure_torr": v,
                            "resume_below": p["resume_below"]}
    try:
        while True:
            if _BAKE["stop"]:
                raise _BakeStop("stop requested")
            why = _bake_tripped()
            if why:
                raise _BakeStop(why + " -- clearing it is a person's decision")
            v = vacuum_snapshot()["pressure_torr"]
            with _BAKE_LOCK:
                _BAKE["waiting"]["pressure_torr"] = v
            if v is not None and v < p["resume_below"]:
                return
            _STOPPING.wait(2.0)
            if _STOPPING.is_set():
                raise _BakeStop("backend stopping")
    finally:
        with _BAKE_LOCK:
            _BAKE["waiting"] = None


def _bake_turn(ct, f: int, fid: int, p: dict) -> dict:
    """One filament: p["mv"] for p["hold_s"] (cut short by the vacuum or a
    stop), then back to IDLE -- always, whatever happened."""
    v0 = vacuum_snapshot()["pressure_torr"]
    row = {"time": time.strftime("%H:%M:%S"), "fid": fid, "ok": False, "arrived_s": None,
           "mA": None, "vac_before": v0, "vac_peak": v0, "rise": None, "cut_short": False,
           "error": ""}
    with _BAKE_LOCK:
        _BAKE["current"] = fid
    t0 = time.monotonic()
    r = {}
    try:
        r = ct.voltage_one(f, p["mv"], active_s=p["hold_s"], then_idle_ma=p["idle_ma"],
                           timeout_s=max(3.0, p["hold_s"]))
        h = r.get("heating") or {}
        row["arrived_s"], row["mA"] = h.get("elapsed_s"), h.get("measured_ma")
        if not r.get("ok"):
            row["error"] = str(r.get("error") or h.get("error") or "refused")[:ERROR_TEXT_MAX_CHARS]
        else:
            while time.monotonic() - t0 < p["hold_s"] and not _BAKE["stop"]:
                v = vacuum_snapshot()["pressure_torr"]
                if v is not None:
                    row["vac_peak"] = max(row["vac_peak"] or 0.0, v)
                    if v >= p["cut_above"]:
                        row["cut_short"] = True
                        break
                if _bake_tripped():
                    break
                time.sleep(BAKE_POLL_S)
    finally:
        back = ct.idle_one(f, p["idle_ma"])        # explicit: ends the hold now
        if not back.get("ok"):
            row["error"] = (row["error"] + " | back to IDLE: " + str(back.get("error")))[:ERROR_TEXT_LONG_MAX_CHARS]
        with _BAKE_LOCK:
            _BAKE["current"] = None
    row["ok"] = bool(r.get("ok")) and bool(back.get("ok"))
    if row["vac_before"] is not None and row["vac_peak"] is not None:
        row["rise"] = row["vac_peak"] - row["vac_before"]
    return row


def bake_start(body: dict, who: str) -> dict:
    """Start the bake-out in a backend thread. Refused while it or another job
    runs, while someone else holds the lease, while a schedule runs, while a
    trip is latched, or without a vacuum reading."""
    p, err = _bake_params(body)
    if err:
        return {"ok": False, "error": err}
    if _HEAT_SHORT["running"]:
        return {"ok": False, "error": "the heat-short test is running"}
    if _EMISSION_CAL["running"]:
        return {"ok": False, "error": "the emission calibration is running"}
    held = _lease_blocking(BAKE_CLIENT)
    if held:
        return {"ok": False, "error": f"the write lease is held by {held['owner']}"
                                      + (f" ({held['note']})" if held.get("note") else "")}
    running, why = _safety_schedule_running()
    if running:
        return {"ok": False, "error": f"a schedule is running ({why or 'armed'})"}
    why = _bake_tripped()
    if why:
        return {"ok": False, "error": why + " -- clear it first"}
    if vacuum_snapshot()["pressure_torr"] is None:
        return {"ok": False, "error": "no vacuum reading -- the bake-out is paced by it"}
    with _BAKE_LOCK:
        if _BAKE["running"]:
            return {"ok": False, "error": "a bake-out is already running"}
        BAKE_LOG_DIR.mkdir(parents=True, exist_ok=True)
        logf = BAKE_LOG_DIR / time.strftime("bake_%Y%m%d_%H%M%S.csv")
        _BAKE.update(running=True, stop=False, params=p, by=who,
                     started=time.strftime("%Y-%m-%d %H:%M:%S"), finished=None, cycle=0,
                     turns=0, current=None, waiting=None, recent=[], cycles=[], error=None,
                     stopped_by=None, log=str(logf))
    log.warning("bake-out started by %s: %s", who, p)

    def _run():
        from ct.client._client import CTClient
        cols = ["time", "cycle", "fid", "ok", "arrived_s", "mA", "vac_before", "vac_peak",
                "rise", "cut_short", "error"]
        err, stopped = None, None
        try:
            port = int(os.environ.get("CT_GUI_PORT", "8770"))
            ct = CTClient("127.0.0.1", port=port, client_id=BAKE_CLIENT, _local=True)
            with open(logf, "w", newline="", encoding="utf-8") as fh, \
                    ct.lease(ttl=BAKE_LEASE_TTL_S, note="bake-out, one filament at a time"):
                w = csv.DictWriter(fh, fieldnames=cols)
                w.writeheader()
                order = ct.filament_order            # this client's number -> FID (sparse)
                ring = [(i, int(order.get(i, i))) for i in range(FILAMENT_COUNT)]
                ring = [(i, fid) for i, fid in ring if fid not in set(p["skip"])
                        and (p["only"] is None or fid in set(p["only"]))]
                if not ring:
                    raise _BakeStop("no filament left (all skipped or not in only)")
                cycle = 0
                while p["cycles"] == 0 or cycle < p["cycles"]:
                    cycle += 1
                    with _BAKE_LOCK:
                        _BAKE["cycle"] = cycle
                    rows = []
                    for i, fid in ring:
                        if fid in dead_fids():           # the live mask, every turn
                            continue
                        if _BAKE["stop"]:
                            raise _BakeStop("stop requested")
                        _bake_wait_vacuum(p)
                        row = _bake_turn(ct, i, fid, p)
                        row["cycle"] = cycle
                        w.writerow(row)
                        fh.flush()
                        rows.append(row)
                        with _BAKE_LOCK:
                            _BAKE["turns"] += 1
                            _BAKE["recent"].append(row)
                            del _BAKE["recent"][:-BAKE_RECENT_ROWS]
                        why = _bake_tripped()
                        if why:
                            raise _BakeStop(why + " -- clearing it is a person's decision")
                        _STOPPING.wait(p["gap_s"])
                    gassy = sorted((r for r in rows if r["rise"] is not None),
                                   key=lambda r: -r["rise"])[:BAKE_GASSY_SHOWN]
                    peaks = [r["vac_peak"] for r in rows if r["vac_peak"] is not None]
                    summary = {"cycle": cycle, "finished": time.strftime("%H:%M:%S"),
                               "turns": len(rows), "ok": sum(1 for r in rows if r["ok"]),
                               "cut_short": [r["fid"] for r in rows if r["cut_short"]],
                               "failed": [r["fid"] for r in rows if not r["ok"]],
                               "vac_peak": max(peaks) if peaks else None,
                               "gassiest": [{"fid": r["fid"], "rise": r["rise"]} for r in gassy]}
                    with _BAKE_LOCK:
                        _BAKE["cycles"].append(summary)
                        del _BAKE["cycles"][:-BAKE_CYCLES_KEPT]
                    log.info("bake-out cycle %d: %d/%d ok, peak %s Torr, gassiest %s",
                             cycle, summary["ok"], summary["turns"], summary["vac_peak"],
                             summary["gassiest"])
        except _BakeStop as exc:
            stopped = str(exc)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log.exception("bake-out failed")
        with _BAKE_LOCK:
            _BAKE.update(running=False, current=None, waiting=None, error=err,
                         stopped_by=stopped or ("finished" if not err else None),
                         finished=time.strftime("%Y-%m-%d %H:%M:%S"))
        log.warning("bake-out ended: %s", err or stopped or "finished")

    threading.Thread(target=_run, name="bake-out", daemon=True).start()
    return {"ok": True, "params": p, "log": str(logf)}


def bake_stop(who: str) -> dict:
    """Ask the bake-out to stop: the current turn ends at once and that
    filament goes back to IDLE. Never refused."""
    with _BAKE_LOCK:
        running = _BAKE["running"]
        _BAKE["stop"] = True
    if running:
        log.warning("bake-out stop requested by %s", who)
    return {"ok": True, "running": running}


def bake_status() -> dict:
    with _BAKE_LOCK:
        out = copy.deepcopy({k: v for k, v in _BAKE.items() if k != "recent"})
        out["recent"] = copy.deepcopy(_BAKE["recent"][-BAKE_RECENT_SHOWN:])
    v = vacuum_snapshot()
    out["vacuum"] = {"pressure_torr": v["pressure_torr"], "limit_torr": v["limit_torr"]}
    return {"ok": True, **out}


# ── Emission calibration job (CTClient.emission_calibration, run for the GUI) ─
# Same shape as the heat-short job: minutes to hours, so the GUI starts it here
# and polls; a closed browser does not stop it. A script can call
# ct.emission_calibration() directly.
EMISSION_CAL_CLIENT = "emission-calibration"
"""Client name the emission-calibration job holds the lease under."""
_EMISSION_CAL_LOCK = threading.Lock()
"""Guards _EMISSION_CAL."""
_EMISSION_CAL: dict[str, Any] = {"running": False, "shots": [], "done": [],
                                 "current": None, "result": None, "error": None,
                                 "params": None, "started": None, "finished": None,
                                 "abort": False}
"""State of the emission-calibration job: running, shots, done, current, result, error."""
_EMISSION_CAL_KEYS = ("filaments", "first", "last", "start_ma", "end_ma", "pulses",
                      "pulse_gap_ms", "pulse_interval_ms", "width_us", "emission_v", "limit_ma", "focus_on",
                      "focus_v", "idle_ma")
"""Parameter names the emission-calibration job accepts from the GUI."""


def emission_cal_start(body: dict) -> dict:
    """Start the emission calibration in a backend thread. Refused while one runs."""
    kw = {k: body[k] for k in _EMISSION_CAL_KEYS if body.get(k) is not None}
    # The only refusals: another job. Any other starting condition (rail on or
    # off, filaments at any state) the calibration sets up itself.
    if _HEAT_SHORT["running"]:
        return {"ok": False, "error": "the heat-short test is running"}
    held = _lease_blocking(EMISSION_CAL_CLIENT)
    if held:
        return {"ok": False, "error": f"the write lease is held by {held['owner']}"
                                      + (f" ({held['note']})" if held.get("note") else "")}
    running, why = _safety_schedule_running()
    if running:
        return {"ok": False, "error": "a schedule is armed or running -- disarm it first"}
    with _EMISSION_CAL_LOCK:
        if _EMISSION_CAL["running"]:
            return {"ok": False, "error": "an emission calibration is already running"}
        _EMISSION_CAL.update(running=True, shots=[], done=[], current=None, result=None,
                             error=None, params=kw, finished=None, abort=False,
                             started=time.strftime("%Y-%m-%d %H:%M:%S"))

    def _run():
        from ct.client._client import CTClient
        result, err = None, None
        try:
            port = int(os.environ.get("CT_GUI_PORT", "8770"))
            ct = CTClient("127.0.0.1", port=port, client_id=EMISSION_CAL_CLIENT, _local=True)

            def _progress(f, points, row):
                # Once per filament, after its ramp: every pulse as (its own
                # heating current, its emission) -- that IS the curve.
                with _EMISSION_CAL_LOCK:
                    _EMISSION_CAL["shots"].extend(
                        {"filament": int(f), "heat_mA": p.get("heat_mA"),
                         "emission_ma": p.get("emission_ma"), "usable": p.get("usable")}
                        for p in (points or []))
                    if row is not None:
                        _EMISSION_CAL["done"].append(
                            {"filament": int(f), "end": row.get("end"),
                             "error": row.get("error"), "stop_reason": row.get("stop_reason"),
                             "active_s": row.get("active_s"), "fired": row.get("fired"),
                             "start_settled_ma": row.get("start_settled_ma"),
                             "n_points": len(row.get("points") or [])})

            with ct.lease(ttl=LEASE_TTL_S, note="emission calibration"):
                result = ct.emission_calibration(progress=_progress,
                                                 abort=lambda: _EMISSION_CAL["abort"], **kw)
            # Every pulse is already on disk (saved) and in "shots"; keep the
            # status small.
            for r in (result.get("results") or {}).values():
                r["n_points"] = len(r.pop("points", None) or [])
            log.warning("emission calibration done: %s filament(s), saved %s; problems: %s",
                        len(result.get("results") or {}),
                        (result.get("saved") or {}).get("json"),
                        "; ".join(result.get("problems") or []) or "none")
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log.exception("emission calibration failed")
        with _EMISSION_CAL_LOCK:
            _EMISSION_CAL.update(running=False, result=result, error=err, current=None,
                                 finished=time.strftime("%Y-%m-%d %H:%M:%S"))

    threading.Thread(target=_run, name="emission-calibration", daemon=True).start()
    return {"ok": True, "started": _EMISSION_CAL["started"], "params": kw}


def emission_cal_status() -> dict:
    with _EMISSION_CAL_LOCK:
        return {"ok": True, **copy.deepcopy({k: v for k, v in _EMISSION_CAL.items()})}


# ---- GUI single shot: ct.fire_single_pulse() run by the backend ----------------
# The Emission & Schedule card's shot panel. The GUI names the filament by its
# PHYSICAL index (FID, as everywhere in the GUI); the library takes the user
# order in force, so it is translated here. Heated (active_ma or active_mv),
# measured, simulated trigger -- the same call a script makes, so the GUI shows
# exactly what fire_single_pulse returns. Under the lease, like the other
# backend-run jobs: refused while another client holds it.
# ── Per-filament performance table (scan_view, 2026-10-26) ──────────────────
# What each filament actually did in VOLTAGE heating: how long it took to
# ARRIVE (raw, settle excluded, so a different settle_ms can reuse it), the
# heating V/I at its pulses, failures. scan_view's k="auto" raises each
# filament by ITS OWN arrival time from here instead of one rig-wide guess.
# Persistent (STATE_DIR), keyed by physical filament (FID).
FILAMENT_PERF_PATH = STATE_DIR / "filament_perf.json"
"""File of the per-filament performance table (arrival times, V/I at pulses, failures), keyed by FID."""
FILAMENT_PERF_KEEP = 30
"""Samples kept per filament in the performance table.
source: design choice. unit: samples."""
_PERF_LOCK = threading.Lock()
"""Guards FILAMENT_PERF and its file."""


def _perf_load() -> dict:
    try:
        with open(FILAMENT_PERF_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("filament_perf.json unreadable (%s) -- starting empty", exc)
        return {}


FILAMENT_PERF: dict = _perf_load()
"""The per-filament performance table, loaded from FILAMENT_PERF_PATH."""


def _perf_summary(fid: int, ent: dict) -> dict:
    smp = ent.get("samples") or []
    arr = sorted(x["arrive_raw_s"] for x in smp if x.get("arrive_raw_s") is not None)
    ohm = sorted(x["heat_mV"] / x["heat_mA"] for x in smp
                 if x.get("heat_mV") and x.get("heat_mA"))
    med = lambda v: v[len(v) // 2] if v else None  # noqa: E731
    last = smp[-1] if smp else {}
    return {"filament": fid, "n": len(smp), "fired": ent.get("fired", 0),
            "failed": ent.get("failed", 0), "last_error": ent.get("last_error"),
            "last_mv": last.get("mv"), "last_t": last.get("t"),
            "arrive_raw_med_s": None if not arr else round(med(arr), 3),
            "arrive_raw_max_s": None if not arr else round(arr[-1], 3),
            "ohm_med": None if not ohm else round(med(ohm), 3),
            "samples": smp}


def filament_perf_get(fids=None) -> dict:
    with _PERF_LOCK:
        keys = [str(int(f)) for f in fids] if fids else list(FILAMENT_PERF)
        return {"ok": True, "filaments": {k: _perf_summary(int(k), FILAMENT_PERF[k])
                                          for k in keys if k in FILAMENT_PERF}}


def _perf_save() -> str | None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = FILAMENT_PERF_PATH.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(FILAMENT_PERF, fh)
        os.replace(tmp, FILAMENT_PERF_PATH)
        return None
    except Exception as exc:
        return f"not saved: {exc}"


def filament_perf_clear(which) -> dict:
    with _PERF_LOCK:
        if which == "all":
            n = len(FILAMENT_PERF)
            FILAMENT_PERF.clear()
        else:
            keys = [str(int(f)) for f in which]
            n = sum(1 for k in keys if FILAMENT_PERF.pop(k, None) is not None)
        err = _perf_save()
    log.info("filament_perf: cleared %s (%d filaments)", which, n)
    return {"ok": err is None, "cleared": n, **({"error": err} if err else {})}


def filament_perf_record(records) -> dict:
    """records: [{filament (FID), mv, settle_ms, arrive_s?, heat_mV?, heat_mA?,
    waited_s?, error?}] -- one per filament per view. A record with "error"
    counts a failure and stores no sample."""
    added = 0
    with _PERF_LOCK:
        for r in records or []:
            try:
                fid = int(r["filament"])
            except (KeyError, TypeError, ValueError):
                continue
            ent = FILAMENT_PERF.setdefault(str(fid), {"samples": [], "fired": 0, "failed": 0})
            if r.get("error"):
                ent["failed"] = int(ent.get("failed", 0)) + 1
                ent["last_error"] = {"t": time.strftime("%Y-%m-%d %H:%M:%S"),
                                     "mv": r.get("mv"), "error": str(r["error"])[:ERROR_TEXT_LONG_MAX_CHARS]}
                continue
            arr = r.get("arrive_s")
            settle = float(r.get("settle_ms") or 0) / MS_PER_S
            ent["samples"].append({
                "t": time.strftime("%Y-%m-%d %H:%M:%S"), "mv": r.get("mv"),
                "settle_ms": r.get("settle_ms"),
                "arrive_raw_s": None if arr is None else round(max(0.0, float(arr) - settle), 3),
                "heat_mV": r.get("heat_mV"), "heat_mA": r.get("heat_mA"),
                "waited_s": r.get("waited_s")})
            ent["samples"] = ent["samples"][-FILAMENT_PERF_KEEP:]
            ent["fired"] = int(ent.get("fired", 0)) + 1
            added += 1
        err = _perf_save()
    if err:
        return {"ok": False, "added": added, "error": err}
    return {"ok": True, "added": added}


GUI_SHOT_CLIENT = "gui-single-shot"
"""Client name the GUI single-shot job holds the lease under."""
_SHOT_LOCK = threading.Lock()
"""Guards _SHOT."""
_SHOT: dict = {"running": False, "params": None, "result": None, "error": None,
               "started": None, "finished": None}
"""State of the GUI single-shot job: running, params, result, error, times."""
_SHOT_KEYS = ("num_pulses", "width_us", "pulse_interval_ms", "active_ma", "active_mv",
              "idle_ma", "heat_timeout_s", "settle_ms")
"""Parameter names the GUI single-shot job accepts."""


def shot_start(body: dict) -> dict:
    try:
        fid = int(body["filament"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "filament (physical index 0-95) is required"}
    kw = {k: body[k] for k in _SHOT_KEYS if body.get(k) is not None}
    if (kw.get("active_ma") is None) == (kw.get("active_mv") is None):
        return {"ok": False, "error": "give a heating current (active_ma) OR a voltage (active_mv)"}
    running, _why = _safety_schedule_running()
    if running:
        return {"ok": False, "error": "a schedule is armed or running -- disarm it first"}
    with _SHOT_LOCK:
        if _SHOT["running"]:
            return {"ok": False, "error": "a shot is already running"}
        _SHOT.update(running=True, params={"filament": fid, **kw}, result=None, error=None,
                     started=time.strftime("%Y-%m-%d %H:%M:%S"), finished=None)

    def _run():
        from ct.client._client import CTClient
        result, err = None, None
        try:
            port = int(os.environ.get("CT_GUI_PORT", "8770"))
            ct = CTClient("127.0.0.1", port=port, client_id=GUI_SHOT_CLIENT, _local=True)
            user = ct._user_index_of(fid)
            with ct.lease(ttl=LEASE_TTL_S, note=f"GUI single shot, filament {fid}"):
                r = ct.fire_single_pulse(user, trigger="sim", measure=True, **kw)
            # JSON-clean copy (Result is a dict subclass; numbers / None only).
            result = json.loads(json.dumps(dict(r), default=str))
            result["user_filament"] = user
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log.warning("GUI single shot on filament %s failed: %s", fid, err)
        with _SHOT_LOCK:
            _SHOT.update(running=False, result=result, error=err,
                         finished=time.strftime("%Y-%m-%d %H:%M:%S"))

    threading.Thread(target=_run, daemon=True, name="gui-shot").start()
    return {"ok": True, "started": True}


def shot_status() -> dict:
    with _SHOT_LOCK:
        return {"ok": True, **copy.deepcopy(_SHOT)}


# Per-pulse events WITH the library's conversion (pulse_events_ma): emission
# mA with the diode path removed, net current, charge, path_conducted, empty
# envelopes. The GUI used to convert raw ADC counts itself, in a second copy of
# the formula, without the diode path. Only converted when there ARE events:
# the conversion reads the ADS1115 reference and the emission rail.
_PULSE_MA_CT = None
"""Cached CTClient used to convert pulse events to mA (None until first use)."""
_PULSE_MA_LOCK = threading.Lock()
"""Guards _PULSE_MA_CT."""


def pulse_events_ma_get(since: int) -> dict:
    global _PULSE_MA_CT
    from ct.client._client import CTClient
    with _PULSE_MA_LOCK:
        if _PULSE_MA_CT is None:
            port = int(os.environ.get("CT_GUI_PORT", "8770"))
            _PULSE_MA_CT = CTClient("127.0.0.1", port=port, client_id="gui-pulse-ma",
                                    _local=True, keepalive=False)
        ct = _PULSE_MA_CT
    try:
        raw = ct.pulse_events(since)
        if not raw.get("ok") or not raw.get("events"):
            return json.loads(json.dumps(dict(raw), default=str))
        return json.loads(json.dumps(dict(ct.pulse_events_ma(since)), default=str))
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


GATE_STUCK_DIAG_MAX_V = 100.0
"""A diagnostic emission ON may pass a STUCK gate (hv-enable allow_gate_stuck)
only at or below this rail, |V| -- the MOSFET test runs at 40-70 V.
source: MOSFET test voltages (40-70 V) plus margin; design choice. unit: V."""


def hv_preflight_switches(reason: str, allow_gate_stuck: bool = False) -> dict:
    """Before a rail goes ON: every grid switch on every connected controller
    must READ open (real 165 read + the firmware's desired byte). Any that is
    closed is forced open and confirmed (force_grid_off); if that cannot be
    confirmed the rail must not come on.

    2026-10-07 10:16: after P1 was power-cycled three of its switches (CH1.1,
    CH1.2, CH5.1) read CLOSED while the firmware's desired byte was 0 -- most
    likely the 595s powered up after the RP2350 had cleared them. Emission came
    on, three unrelated sub-boards conducted (+6 mA) and focus could not rise.
    Whatever closed them, they are opened here, before HV, and it is logged.

    A controller running a schedule is skipped (the PIO owns the shift chain;
    closed switches are its job), and so is a disconnected one -- both are
    listed under "unchecked" rather than passed silently."""
    opened, unchecked, problems = {}, [], []
    for cid, link in sorted(CONTROLLERS.items()):
        if not link or not link.client.connected:
            unchecked.append(f"Power {cid}: not connected")
            continue
        try:
            st = shv_status_retry(link)
            if st and st.get("state") in (1, 2):
                unchecked.append(f"Power {cid}: schedule {'running' if st.get('state') == 2 else 'armed'}")
                continue
            got = _hv_bytes(link)
        except Exception as exc:
            problems.append(f"Power {cid}: switch state unreadable ({exc})")
            continue
        if got is None:
            problems.append(f"Power {cid}: switch state unreadable")
            continue
        desired, feedback = got
        # Only channels that carry boards: an unused one (CH7/CH8 here) has
        # floating 165 inputs and reads 0xFF -- after the 2026-10-08 power-up
        # P2 CH8 did, and every emission ON was refused for switches that do
        # not exist.
        used = used_channel_mask(cid)
        closed = {ch: desired[ch] | feedback[ch] for ch in range(CHANNELS_PER_CONTROLLER)
                  if (used >> ch) & 1 and desired[ch] | feedback[ch]}
        ignored = {ch: feedback[ch] for ch in range(CHANNELS_PER_CONTROLLER)
                   if not (used >> ch) & 1 and feedback[ch]}
        if ignored:
            log.info("HV preflight %s: Power %d unused channel(s) %s read %s -- no boards "
                     "there, ignored", reason, cid, sorted(c + 1 for c in ignored),
                     [ignored[c] for c in sorted(ignored)])
        if not closed:
            continue
        log.warning("HV preflight %s: Power %d switch(es) %s CLOSED (desired %s, read-back %s) "
                    "-- opening before the rail comes on", reason, cid, _masks_text(closed),
                    desired, feedback)
        r = force_grid_off(link, cid, closed, reason=f"HV preflight {reason}")
        if r.get("ok"):
            _note_forced_open(cid, closed)
            opened[str(cid)] = _masks_text(closed)
        else:
            problems.append(r.get("error") or f"Power {cid}: could not open {_masks_text(closed)}")
    with _DEAD_LOCK:
        dead = set(DEAD_FIDS)
    for g in gate_stuck_list():
        # A DEAD filament's gate does not block HV (user, 2026-12-08): its
        # sub-board is usually pulled, and an empty slot always reads Vg ON (no
        # pull-down, on purpose). Its 595 is still checked above, and the HV
        # guard still judges by current.
        if g["filament"] in dead:
            log.warning("HV preflight %s: Power %d %s (filament %s) gate reads ON, but it is on the "
                        "dead list -- not blocking", reason, g["controller"], g["switch"], g["filament"])
            continue
        if allow_gate_stuck:
            log.warning("HV preflight %s: Power %d %s (filament %s) gate is STUCK ON -- passed for a "
                        "low-voltage diagnostic", reason, g["controller"], g["switch"], g["filament"])
            continue
        problems.append(f"Power {g['controller']} {g['switch']} (filament {g['filament']}): MOSFET gate "
                        f"reads ON on both Vg sources with nothing commanded since {g['since']}")
    out = {"ok": not problems, "opened": opened, "unchecked": unchecked}
    if problems:
        out["error"] = ("HV NOT turned on: grid switch(es) closed or unreadable before the "
                        "rail came on -- " + "; ".join(problems))
        log.error("HV preflight %s refused: %s", reason, out["error"])
    return out


def _grid_sweep_period() -> float:
    try:
        return max(0.5, float(os.environ.get("CT_GRID_SWEEP_S", "1.0")))
    except ValueError:
        return 1.0


GRID_SWEEP_S = _grid_sweep_period()
"""How often every grid switch is really read back (both 165s), s. Was 5.0;
1.0 since 2026-11-24 (user: shorter). Cost measured that day: one 0x14 is
~10 ms on the link (36 ms incl. HTTP over Tailscale), a sweep = status +
0x14 + 0x13 per controller, so ~5 % of each link at 1 s. A controller that
is armed/running is skipped. CT_GRID_SWEEP_S overrides (floor 0.5 s)."""


def grid_sweep_once() -> list[dict]:
    """One pass of the stray-switch sweep: on every connected controller that
    is not running a schedule, read the 165s for real and force OPEN any switch
    that reads closed while the firmware's desired byte says open. Returns one
    record per controller where something was found.

    2026-10-27 11:37-11:53: with nothing commanding the grid, the emission
    baseline stepped by whole diode-path currents (+2, +6, +4 mA) and back, and
    the HV preflight then found P1 CH4.1 closed with desired 0. Switches change
    state on their own, and only the preflight (at rail ON) was looking -- so
    one stayed closed for minutes. This looks every GRID_SWEEP_S.

    A run owns the shift chain (and the firmware returns its cache then), so an
    armed/running controller is skipped. A run armed between the status read
    and the force can still be disarmed by force_grid_off's escalation: that
    costs one shot, never a closed switch."""
    found = []
    for cid, link in sorted(CONTROLLERS.items()):
        if not link or not link.client.connected:
            continue
        try:
            st = shv_status_retry(link)
            if st and st.get("state") in (1, 2):
                continue
            got = _hv_bytes(link)
        except Exception as exc:
            note_failure("grid_sweep_once: shv_status_retry", exc)
            continue                    # unreadable now: the next sweep tries again
        if got is None:
            continue
        desired, feedback = got
        # an unused channel floats to 0xFF: _grid_strays only looks at used ones
        stray, ev = _grid_strays(cid, link, desired, feedback)
        _vg_stuck_update(cid, link, ev, time.monotonic())
        # A gate already marked STUCK ON (595 off, both Vg sources on): forcing
        # it again every sweep changes nothing and would only repeat the log.
        stray = {ch: m & ~sum(1 << pos for pos in range(POSITIONS_PER_CHANNEL)
                              if gate_stuck_at(cid, ch, pos) and not ev[ch]["readback"] & (1 << pos))
                 for ch, m in stray.items()}
        stray = {ch: m for ch, m in stray.items() if m}
        if not stray:
            continue
        fids = [MAPPING.filament_for_board(cid - 1, ch, pos)
                for ch, m in sorted(stray.items()) for pos in range(POSITIONS_PER_CHANNEL) if m & (1 << pos)]
        log.warning("grid sweep: Power %d switch(es) %s CLOSED with no command [%s] (desired %s, "
                    "read-back %s, filaments %s) -- forcing open", cid, _masks_text(stray),
                    _strays_text(cid, ev), desired, feedback, fids)
        r = force_grid_off(link, cid, stray, reason="grid sweep: closed with no command")
        if r.get("ok"):
            _note_forced_open(cid, stray)
        rec = {"controller": cid, "switches": _masks_text(stray), "filaments": fids,
               "desired": desired, "read_back": feedback, "opened": bool(r.get("ok")),
               "sources": _strays_text(cid, ev),
               "vg": {ch: e["vg"] for ch, e in ev.items()},
               "tca": {ch: e["tca"] for ch, e in ev.items() if "tca" in e}}
        if not r.get("ok"):
            rec["error"] = r.get("error")
        _safety_record("grid_stray_closed", rec)
        found.append(rec)
    return found


def _grid_strays(cid: int, link, desired: list, feedback: list) -> tuple[dict, dict]:
    """Switches CLOSED with no command, from BOTH 165s.

    Returns (act, evidence). act = {ch: mask} to force open: the 595 read-back
    (first 165) OR the MOSFET Vg feedback (second 165, trusted controllers
    only -- see vg_trusted) says ON while desired says off. Opening is
    harmless, so either source is enough to act. evidence is for the log:
    per channel the two masks, and where they disagree the TCA9554 re-check
    (the third source, slow I2C, read only then). Still evidence, not the
    verdict: the HV guard judges by current."""
    used = used_channel_mask(cid)
    vg = hv_vg_of(link, cid)
    act, ev = {}, {}
    for ch in range(CHANNELS_PER_CONTROLLER):
        if not (used >> ch) & 1:
            continue
        rb = feedback[ch] & ~desired[ch] & BYTE_MASK
        # Vg only where a sub-board is mapped. MOS_VG_FB_n has NO pull-down on
        # purpose (user 2026-11-24): a missing or dead sub-board must read ON
        # (unknown = closed), never a false "off" -- the pull-down that matters
        # is on the gate drive (595 -> 33R -> 10k to GND, R11-R18). So an empty
        # slot reads ON too, and is left out here; a MAPPED board that reads Vg
        # ON with nothing commanded is reported, which is the point.
        fitted = vg_mask(cid, ch)              # fitted, minus the Vg-ignore list
        g = (vg[ch] & ~desired[ch] & fitted & BYTE_MASK) if vg is not None else 0
        if not (rb | g):
            continue
        act[ch] = rb | g
        e = {"readback": rb, "vg": None if vg is None else vg[ch], "vg_on": g}
        if vg is not None and (g or rb != g):
            e["tca"] = tca_vg_channel(link, ch)      # the third source
        ev[ch] = e
    return act, ev


# ── A MOSFET gate that stays ON with nothing commanded (Vg + TCA9554) ────────
# With the HV off there is no current to judge by, so the gate feedback is the
# only evidence; with the HV on the HV guard (current) stays the judge. A
# switch counts as STUCK when BOTH Vg sources (second 165 + TCA9554 U13) read
# it ON with nothing commanded, in sweeps VG_STUCK_CONFIRM_S apart -- across a
# force-open in between, so a 595 that flipped and was reopened does not count.
# Then: one ERROR, HV ON refused by the preflight, flagged in the GUI. Neither
# source alone, and a Vg the TCA does not confirm, is only logged. It clears by
# itself once Vg reads off. A rail already on is not turned off by this.
VG_STUCK_CONFIRM_S = 8.0
"""Sweeps this far apart must both see a switch stuck ON before it counts as
STUCK. source: design choice (a flipped and reopened 595 must not count). unit: s."""
_VG_STUCK: dict = {}
"""(cid, ch, pos) -> {"since", "confirmed", "fid", "at"}"""

# ── Vg-ignore list: switches whose Vg feedback a person ruled wrong ──────────
# Physical (controller, CHc.p), never FID. Each entry needs a reason; nothing
# clears one automatically. The 595 read-back, the firmware guard's 595 check
# and the current-based HV guard still cover the switch -- only its Vg (second
# 165 + TCA9554) stops counting. 2026-11-24: P1 CH1.2 Vg read ON from the 16:11
# power cycle on while the low-voltage MOSFET test showed it switching normally.
VG_IGNORE_PATH = STATE_DIR / "vg_ignore.json"
"""File of the Vg-ignore list (switches whose Vg feedback a person ruled wrong)."""
_VG_IGNORE_LOCK = threading.Lock()
"""Guards VG_IGNORE and its file."""
VG_IGNORE: dict = {}
""""P1 CH1.2" -> {"controller", "channel", "position", "reason", "by", "at"}"""


def _vg_ignore_load() -> None:
    try:
        data = json.loads(VG_IGNORE_PATH.read_text(encoding="utf-8"))
        VG_IGNORE.update({k: dict(v) for k, v in (data.get("ignore") or {}).items()})
        if VG_IGNORE:
            log.warning("Vg-ignore list: %s", "; ".join(f"{k} ({v.get('reason')})" for k, v in VG_IGNORE.items()))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log.error("Vg-ignore list %s unreadable (%s) -- every fitted Vg counts", VG_IGNORE_PATH, exc)


_vg_ignore_load()


def vg_ignored_mask(cid: int, ch: int) -> int:
    with _VG_IGNORE_LOCK:
        return sum(1 << int(v["position"]) for v in VG_IGNORE.values()
                   if int(v["controller"]) == int(cid) and int(v["channel"]) == int(ch)) & BYTE_MASK


def vg_ignore_snapshot() -> dict:
    with _VG_IGNORE_LOCK:
        return {k: dict(v) for k, v in sorted(VG_IGNORE.items())}


def vg_ignore_set(op: str, controller, switch, reason: str, by: str) -> dict:
    """op add|remove; switch "CH1.2" (1-based). add needs a reason."""
    m = re.fullmatch(r"\s*CH([1-8])\.([1-8])\s*", str(switch or ""), re.I)
    try:
        cid = int(controller)
    except (TypeError, ValueError):
        cid = 0
    if op not in ("add", "remove") or not m or cid not in (1, 2):
        return {"ok": False, "error": "body: {op: add|remove, controller: 1|2, switch: 'CH1.2', reason}"}
    ch, pos = int(m.group(1)) - 1, int(m.group(2)) - 1
    key = f"P{cid} CH{ch + 1}.{pos + 1}"
    reason = str(reason or "").strip()
    if op == "add" and not reason:
        return {"ok": False, "error": "reason is required -- say why this Vg is not believed"}
    with _VG_IGNORE_LOCK:
        if op == "add":
            VG_IGNORE[key] = {"controller": cid, "channel": ch, "position": pos, "reason": reason,
                              "fid": MAPPING.filament_for_board(cid - 1, ch, pos), "by": by,
                              "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
        else:
            VG_IGNORE.pop(key, None)
        text = json.dumps({"ignore": VG_IGNORE}, indent=1, sort_keys=True)
    _atomic_write(VG_IGNORE_PATH, text)
    if op == "add":
        gone = _VG_STUCK.pop((cid, ch, pos), None)
        log.warning("Vg of %s IGNORED by %s: %s%s", key, by, reason,
                    " -- its STUCK ON mark is cleared" if gone and gone.get("confirmed") else "")
    else:
        log.warning("Vg of %s counts again (removed from the ignore list by %s)", key, by)
    _safety_record("vg_ignore", {"op": op, "switch": key, "reason": reason, "by": by})
    return {"ok": True, "ignore": vg_ignore_snapshot()}


def _vg_stuck_update(cid: int, link, ev: dict, now: float) -> None:
    if hv_vg_of(link, cid) is None:
        return                                  # no Vg this time: unknown, keep state
    both = set()
    for ch, e in ev.items():
        tca = e.get("tca")
        if tca is None:
            continue
        for pos in range(POSITIONS_PER_CHANNEL):
            if e.get("vg_on", 0) & tca & (1 << pos):
                both.add((cid, ch, pos))
    for key in [k for k in _VG_STUCK if k[0] == cid and k not in both]:
        gone = _VG_STUCK.pop(key)
        if gone.get("confirmed"):
            log.warning("Power %d CH%d.%d (filament %s): MOSFET gate reads OFF again -- the stuck-ON "
                        "mark is cleared, HV ON allowed again", cid, key[1] + 1, key[2] + 1, gone.get("fid"))
    for key in both:
        st = _VG_STUCK.setdefault(key, {"since": now, "confirmed": False,
                                        "fid": MAPPING.filament_for_board(cid - 1, key[1], key[2])})
        st["at"] = now
        if not st["confirmed"] and now - st["since"] >= VG_STUCK_CONFIRM_S:
            st["confirmed"] = True
            st["since_iso"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            log.error("Power %d CH%d.%d (filament %s): MOSFET gate reads ON on BOTH Vg sources (second "
                      "165 + TCA9554) with nothing commanded, for %.0f s and across a force-open -- marked "
                      "STUCK ON; emission/focus ON is refused until it reads off", cid, key[1] + 1,
                      key[2] + 1, st["fid"], now - st["since"])
            _safety_record("grid_gate_stuck_on", {"controller": cid, "switch": f"CH{key[1] + 1}.{key[2] + 1}",
                                                  "filament": st["fid"], "seconds": round(now - st["since"], 1)})


def gate_stuck_list() -> list[dict]:
    return [{"controller": k[0], "switch": f"CH{k[1] + 1}.{k[2] + 1}", "filament": v.get("fid"),
             "since": v.get("since_iso")} for k, v in sorted(_VG_STUCK.items()) if v.get("confirmed")]


def gate_stuck_at(cid: int, ch: int, pos: int) -> bool:
    return bool((_VG_STUCK.get((cid, ch, pos)) or {}).get("confirmed"))


def _strays_text(cid: int, ev: dict) -> str:
    """'CH5.1 595+Vg, CH5.2 595 only (Vg off, TCA off)' -- what each source said."""
    out = []
    for ch, e in sorted(ev.items()):
        vg, tca = e.get("vg"), e.get("tca")
        for pos in range(POSITIONS_PER_CHANNEL):
            bit = 1 << pos
            rb = bool(e["readback"] & bit)
            if vg is None:
                if rb:
                    out.append(f"CH{ch + 1}.{pos + 1} 595 (no Vg)")
                continue
            g = bool(vg & bit)
            if not (rb or g):
                continue
            t = "" if tca is None and "tca" not in e else \
                (", TCA ?" if tca is None else f", TCA {'ON' if tca & bit else 'off'}")
            out.append(f"CH{ch + 1}.{pos + 1} " + ("595+Vg" if rb and g else
                       f"595 only (Vg off{t})" if rb else f"Vg ONLY (595 off{t})"))
    return ", ".join(out)


# ── HV guard: a grid switch that will not turn off -> HV off, latched ────────
# 2026-10-27 12:18: FID 20's grid MOSFET was blown. Its own OFF read-back was 0
# -- the 165 reads the 595, upstream of the gate -- so neither the per-pulse
# verify nor the grid sweep could see it, and the emission supply carried
# filament 20's current for 70 s after the shot. The emission current itself
# is the only thing that sees every way a switch stays on, so it is watched
# between pulses: a sustained rise first gets every switch forced open (a 595
# that flipped by itself, as at 11:37-11:53, is fixed by that); if the current
# does not come down with every switch confirmed open, a MOSFET is conducting
# that nothing can turn off, and the rails go off and stay off until a person
# clears the latch.
#
# The baseline is NOT learned: it is what the loads on the emission rail draw
# (the user, 2026-10-29). Every channel board carries 4 x 51k + 1N4007 + a
# green LED (NCD0805G1) from the rail; every sub-board whose MOSFET conducts
# adds 100k + 1N4007 + a red LED (NCD0805R1). So at rail voltage V
#     expected = offset + boards * (|V| - 2.9) / 204k
#     one switch on = (|V| - 2.35) / 100k            (1.95 mA at 197.8 V)
# Measured 2026-10-29: 197.8 V -> 11.60 mA (model 11.56), 17.2 V -> 0.88
# (0.94), 4.8 V -> 0.23 (0.21); focus on or off makes no difference. A
# learned baseline cannot see a switch that was already on when the rail came
# up -- it learns the fault (08:31 / 08:39 on 2026-10-27) -- and the STM32's
# learned baseline wandered by 115 counts (~2 switches) over the morning.
HV_GUARD_TICK_S = 1.0
"""Period of the HV guard loop.
source: design choice (1 Hz emission data). unit: s."""
HV_LOAD_BOARDS = int(os.environ.get("CT_HV_LOAD_BOARDS", "12"))
"""channel boards on the rail"""
HV_BOARD_LOAD_OHM = 4 * 51e3
"""Resistance one channel board hangs on the emission rail: 4 x 51 k.
source: channel board schematic (4 x 51k + 1N4007 + green LED), user 2026-10-29.
unit: ohm."""
HV_SWITCH_LOAD_OHM = 100e3
"""Resistance one conducting sub-board switch adds: 100 k.
source: sub-board schematic (100k + 1N4007 + red LED), user 2026-10-29.
unit: ohm."""
HV_BOARD_DROP_V = 2.9
"""Fixed drop of the board branch: 1N4007 0.6 V + green LED 2.3 V.
source: meter diode range, 2026-10-29. unit: V."""
HV_SWITCH_DROP_V = 2.35
"""Fixed drop of the switch branch: 1N4007 0.6 V + red LED 1.75 V.
source: meter diode range, 2026-10-29. unit: V."""
HV_ADS_OFFSET_MA = 0.10
"""What the ADS reads with the rail off (learned while off); the model's offset.
source: measurement 2026-10-29. unit: mA."""
HV_GUARD_SWITCH_FRAC = 0.5
"""over the model by half a switch -> a switch is on"""
HV_GUARD_LOW_FRAC = 0.5
"""under it by half a board -> a board load is missing (warning)"""
HV_GUARD_HOLD_S = 2.0
"""sustained this long between pulses -> act (3 readings at 1 Hz)"""
# After every switch is confirmed open: fresh reads back to back (each is one
# STM32 single-shot scan of the ADS1115 through the ESP32, 0.1-0.35 s measured
# 2026-10-27). Back under -> cleared at once; HIGH_N fresh reads still over ->
# the HV goes off, never later than RECHECK_MAX_S. It used to sleep 1.5 s and
# read once -- too slow for a switch that is conducting.
HV_GUARD_RECHECK_MAX_S = 0.8
"""The re-check after the switches are forced open ends the HV at the latest
this long after it started.
source: design choice (a conducting switch must not wait; one STM32 scan is
0.1-0.35 s, measured 2026-10-27). unit: s."""
HV_GUARD_RECHECK_HIGH_N = 2
"""Fresh reads still over the limit that make the re-check cut the HV.
source: design choice. unit: reads."""
HV_GUARD_BASE_WINDOW_S = 120.0
"""Quiet readings kept this long (the slow turn-off check).
source: design choice. unit: s."""
HV_GUARD_AFTER_TRAIN_S = 1.5
"""A sim train's last pulse is not "between pulses" for this long.
source: design choice. unit: s."""
HV_GUARD_SIM_RECENT_S = 30.0
"""A sim started this recently means the run is sim-driven.
source: design choice. unit: s."""
HV_GUARD_RAIL_ON_V = -50.0
"""The emission rail counts as on below this (it is negative).
source: design choice (the rig runs at -197.8 V). unit: V."""
HV_GUARD_HOT_RECENT_S = 300.0
"""Suspects: filaments hot within this long.
source: design choice. unit: s."""
HV_GUARD_STOP_RECENT_S = 15.0
"""On a latched trip, filaments hot within this long go to STOP.
source: design choice. unit: s."""
                                # (60 s took FID 16, a minute cold and innocent, 2026-10-27 15:21)

_HV_GUARD = {"enabled": os.environ.get("CT_HV_GUARD", "1") != "0", "tripped": None,
             "trips": 0}
"""every time the guard takes the HV down, opens the grid or checks;"""
                           # a client compares it before/after a shot (fire_single_pulse)


def _hvg_count() -> None:
    with _HV_GUARD_LOCK:
        _HV_GUARD["trips"] += 1
_HV_GUARD_LOCK = threading.Lock()
"""Guards _HV_GUARD."""
_HVG_HIST: list = []
"""quiet (t, mA, focus_v) samples, oldest first"""
_HVG_HIGH_SINCE: list = [None]
"""monotonic start of the current rise, or None"""
_HVG_OFFSET: list = []
"""ADS mA with the rail off (the model's offset)"""
_HVG_LOW = {"since": None, "warned": False}
"""State of the low-current check: when it started and whether it warned."""
_HVG_LAST_MODEL: dict = {}
"""the last rail-on comparison, for the snapshot"""


def pulse_frontend() -> dict:
    """The STM32 pulse-current front end's board constants (see pulse_ma())."""
    from ct.client._client import CTClient
    return {"r_sense_ohm": float(os.environ.get("CT_PULSE_R_SENSE_OHM", "4.7")),
            "adc_vref_v": float(os.environ.get("CT_PULSE_ADC_VREF_V", "3.3")),
            "amc_gain": CTClient._PULSE_AMC3301_GAIN}


def hv_load_model(emiss_v: float) -> dict:
    """What the rail's loads draw at emiss_v (see the block comment above)."""
    av = abs(float(emiss_v))
    off = (sorted(_HVG_OFFSET)[len(_HVG_OFFSET) // 2] if _HVG_OFFSET else HV_ADS_OFFSET_MA)
    board = max(0.0, av - HV_BOARD_DROP_V) / HV_BOARD_LOAD_OHM * MA_PER_A
    switch = max(0.0, av - HV_SWITCH_DROP_V) / HV_SWITCH_LOAD_OHM * MA_PER_A
    return {"expected_ma": off + HV_LOAD_BOARDS * board, "switch_ma": switch,
            "board_ma": board, "offset_ma": off, "boards": HV_LOAD_BOARDS}


def hv_load_excess(r: dict) -> dict:
    """An ADS read against the model: excess mA and how many switches it is."""
    m = hv_load_model(r["emiss_v"])
    ex = float(r["emiss_i_ma"]) - m["expected_ma"]
    return {**{k: round(x, 3) if isinstance(x, float) else x for k, x in m.items()},
            "measured_ma": round(float(r["emiss_i_ma"]), 3), "emiss_v": r["emiss_v"],
            "excess_ma": round(ex, 3),
            "switches_on": round(ex / m["switch_ma"], 1) if m["switch_ma"] > 0 else None,
            "limit_ma": round(m["expected_ma"] + HV_GUARD_SWITCH_FRAC * m["switch_ma"], 3)}


def _hv_guard_quiet(now: float) -> bool:
    """Nothing should be pulsing: no sim train (or its tail), no grid switch
    the host commanded closed, and no run on EXTERNAL triggers. A sim-driven
    run pulses only while its train runs, so its armed wait (the heating
    before the trigger, seconds per shot) is quiet -- treating every armed
    controller as busy left no 2 s gap in a scripted series, and the 08:31 /
    08:39 rises (2026-10-27) went unseen in a replay."""
    with _SIM_LOCK:
        if _SIM_STATE.get("running") or now - _SIM_STATE.get("ended_at", 0.0) < HV_GUARD_AFTER_TRAIN_S:
            return False
        sim_driven = now - _SIM_STATE.get("started_at", LONG_AGO_S) < HV_GUARD_SIM_RECENT_S
    with _SAFETY_LOCK:
        if _GRID_CLOSED:
            return False
    if sim_driven:
        return True
    now_m = time.monotonic()
    for cid, link in CONTROLLERS.items():
        if not link or not link.client.connected:
            continue
        snap = board_monitor_snapshot(cid) or {}
        if snap.get("run_owns"):
            return False
        # An arm whose status the monitor has not read yet is a run: right
        # after the arm the monitor is held, then its status read queues
        # behind the run's own commands, and run_owns stayed False through
        # the first rows' pulses (12-09 13:46 / 13:48 / 14:37 trips).
        hint = getattr(link, "arm_hint_at", 0.0)
        if hint > float(snap.get("status_at") or 0.0) and now_m - hint < HV_GUARD_ARM_UNREAD_S:
            return False
    return True


HV_GUARD_ARM_UNREAD_S = 30.0
"""An arm the board monitor has not yet seen a status for counts as a run for
at most this long. source: 2026-12-09 13:46/13:48/14:37 trips came within
seconds of an arm; a run's first status read is < 1 s. unit: s."""


def _run_firing_check() -> dict:
    """Ask every connected RP2350 NOW whether its schedule is armed/running
    (fresh ShvGetStatus, not the monitor's snapshot). {"firing": [cid...],
    "states": {cid: state | "unreadable: ..."}, "filament": {cid: the global
    filament that run is on}}. Both controllers in parallel."""
    states, fils, lock = {}, {}, threading.Lock()

    def _one(cid, link):
        fil = None
        try:
            st = decode_shv_status(request_retry(link, SHV_GET_STATUS, b"",
                                                 timeouts=HV_GUARD_RUN_CHECK_TIMEOUTS_S))
            v = st.get("state")
            fi = st.get("filamentIndex")
            fil = int(fi) if isinstance(fi, int) and fi != NO_FILAMENT else None
        except Exception as exc:
            v = f"unreadable: {exc}"
        with lock:
            states[cid] = v
            if v in (1, 2) and fil is not None:
                fils[cid] = fil
    threads = [threading.Thread(target=_one, args=(cid, link), daemon=True)
               for cid, link in sorted(CONTROLLERS.items()) if link and link.client.connected]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=sum(HV_GUARD_RUN_CHECK_TIMEOUTS_S) + 1.0)
    return {"firing": sorted(c for c, v in states.items() if v in (1, 2)), "states": states,
            "filament": fils}


HV_GUARD_RUN_CHECK_TIMEOUTS_S = (1.0, 1.5)
"""Reply timeouts of the two tries of the fresh ShvGetStatus run check before
a Spellman over-current trip. source: design choice (link RTT ~20-200 ms). unit: s."""


def _hv_guard_read() -> dict | None:
    link = CONTROLLERS.get(MASTER)
    if not link or not link.client.connected or not link.host:
        return None
    host = link.host
    try:
        r = shared_read(("stm32-ads1115", host), SHARED_TTL_STM32_S, lambda: stm32_ads1115(host))
    except Exception as exc:
        note_failure("_hv_guard_read: shared_read", exc)
        return None
    series_from_ads(r)
    if not isinstance(r, dict) or not r.get("ok") or r.get("emiss_i_ma") is None:
        return None
    return r


def _hv_guard_read_fresh() -> dict | None:
    """One NEW ADS read (not the shared cache): the decision after the
    force-open must be made on a conversion taken after it."""
    link = CONTROLLERS.get(MASTER)
    if not link or not link.client.connected or not link.host:
        return None
    try:
        r = stm32_ads1115(link.host)
    except Exception as exc:
        note_failure("_hv_guard_read_fresh: stm32_ads1115", exc)
        return None
    if not isinstance(r, dict) or not r.get("ok") or r.get("emiss_i_ma") is None:
        return None
    return r


# The STM32's own guard (fw 1f6ab81+): it drives both HV enable pins low in
# milliseconds and reports it in hv_status. The host does the rest -- open
# every grid switch, put the hot filaments to STOP, latch, say who.
STM32_FLAG_HV_GUARD = 1 << 5
"""STM32 hv_status flag: its own guard disabled both HV enable pins.
source: STM32G431ADC include/proto.h (hv_status flags bit 5, fw 1f6ab81+). unit: bit mask."""
STM32_TRIP_EMISSION_STUCK = 8
"""STM32 guard trip reason: the emission current is stuck high.
source: STM32G431ADC include/safety.h SAFETY_TRIP_EMISSION_STUCK. unit: trip code."""
STM32_MA_PER_COUNT = 0.042
"""Emission mA per STM32 ADC count, for the message only.
source: STM32G431ADC include/hv_guard.h (~0.042 mA/count, rig front end, 2026-10-27 pulse data). unit: mA per count."""


def _hv_guard_stm32_flags() -> dict | None:
    link = CONTROLLERS.get(MASTER)
    if not link or not link.client.connected or not link.host:
        return None
    host = link.host
    try:
        r = shared_read(("stm32-hv-status", host), SHARED_TTL_STM32_S, lambda: stm32_hv_status(host))
    except Exception as exc:
        note_failure("_hv_guard_stm32_flags: shared_read", exc)
        return None
    if isinstance(r, dict) and r.get("ok") and not (r.get("flags", 0) & STM32_FLAG_HV_GUARD):
        _HVG_RAILS.update(emission=bool(r.get("emission_on")), focus=bool(r.get("focus_on")))
    return r if isinstance(r, dict) and r.get("ok") else None


def _hv_rails_known_off() -> bool | None:
    """True only when the master STM32 says emission AND focus are both off,
    right now (shared 0.1 s cache). False = a rail is on. None = unknown (no
    master, STM32 offline, read failed) -- callers must treat None as ON."""
    link = CONTROLLERS.get(MASTER)
    if not link or not link.client.connected or not link.host:
        return None
    if link.stm32_offline_reason():
        return None
    host = link.host
    try:
        r = shared_read(("stm32-hv-status", host), SHARED_TTL_STM32_S, lambda: stm32_hv_status(host))
    except Exception as exc:
        note_failure("_hv_rails_known_off: shared_read", exc)
        return None
    if not (isinstance(r, dict) and r.get("ok")) or "emission_on" not in r or "focus_on" not in r:
        return None
    return not r["emission_on"] and not r["focus_on"]


_HVG_RAILS = {"emission": False, "focus": False}
"""last rail state seen BEFORE a trip"""
HV_GUARD_RECOVER_MAX = 3
"""auto-recoveries within ..."""
HV_GUARD_RECOVER_WINDOW_S = 600.0
"""Auto-recoveries counted within this window; the next one latches.
source: design choice. unit: s."""
_HVG_RECOVERIES: list = []
"""monotonic times of auto-recoveries"""


def _hv_guard_strays() -> dict:
    """{cid: {ch: mask}} of switches the 165 reads CLOSED while the firmware's
    desired byte says open -- a 595 that flipped by itself. Read before the
    force-open, which would hide them. Unreadable controllers are left out."""
    out = {}
    for cid, link in sorted(CONTROLLERS.items()):
        if not link or not link.client.connected:
            continue
        try:
            got = _hv_bytes(link)
        except Exception as exc:
            note_failure("_hv_guard_strays: _hv_bytes", exc)
            got = None
        if got is None:
            continue
        desired, feedback = got
        stray, ev = _grid_strays(cid, link, desired, feedback)
        if stray:
            out[cid] = stray
            _HVG_STRAY_SOURCES[cid] = _strays_text(cid, ev)
    return out


_HVG_STRAY_SOURCES: dict = {}
"""cid -> what each 165 / the TCA said at the last trip read"""


def _hv_guard_force_open_all() -> dict:
    """Every controller at once: one at a time cost a whole force-off per
    controller."""
    opened = {}

    def _open(cid, link):
        fr = force_grid_off(link, cid, None, reason="HV guard")
        if fr.get("ok"):
            _note_forced_open(cid, None)
        opened[str(cid)] = bool(fr.get("ok"))
    threads = [threading.Thread(target=_open, args=(cid, link), daemon=True)
               for cid, link in sorted(CONTROLLERS.items()) if link and link.client.connected]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=FORCE_OFF_DEADLINE_S + 2.0)
    return opened


def _hv_guard_stop_hot(now: float, recent_s: float = None) -> list[int]:
    """No heat, no thermionic electrons: filaments hot now or within
    recent_s (default HV_GUARD_STOP_RECENT_S) go to STOP (the user,
    2026-10-27)."""
    recent_s = HV_GUARD_STOP_RECENT_S if recent_s is None else recent_s
    with _SAFETY_LOCK:
        hot_now = {int(f) for f, (st, _w) in LAST_POWER_STATE.items()
                   if is_hot(f, st)}
        recent = {f for f, t in LAST_HOT.items() if now - t <= recent_s}
    stop = sorted(hot_now | recent)
    if stop:
        _safety_fallback_filaments(stop, POWER_STATE_STOP)
    return stop


_HVG_LAST_EMISS_V = [None]
"""emission V (ADS) of the last tick with the rail on"""
HV_GUARD_RAIL_BACK_FRAC = 0.95
"""The rail counts as back at this fraction of its pre-trip voltage.
source: design choice. unit: fraction of the pre-trip |V|."""
HV_GUARD_RAIL_BACK_S = 5.0
"""The rail has this long to come back, or the check cannot be made.
source: design choice. unit: s."""
HV_GUARD_VERIFY_READS = 3
"""STM32 window means compared with the trip baseline"""
HV_GUARD_VERIFY_GAP_S = 0.2
"""Pause between two reads while waiting for the rail to come back.
source: design choice. unit: s."""


def _hv_guard_wait_rail(host: str, pre_v: float | None) -> float | None:
    """Wait until the emission rail is back near its pre-trip voltage (fresh
    ADS reads). Returns the voltage, or None if it never got there."""
    if pre_v is None:
        return None
    t0 = time.monotonic()
    while time.monotonic() - t0 < HV_GUARD_RAIL_BACK_S:
        try:
            r = stm32_ads1115(host)
        except Exception as exc:
            note_failure("_hv_guard_wait_rail: stm32_ads1115", exc)
            r = None
        v = (r or {}).get("emiss_v")
        if isinstance(v, (int, float)) and abs(v) >= HV_GUARD_RAIL_BACK_FRAC * abs(pre_v):
            return float(v)
        time.sleep(POLL_PAUSE_S)
    return None


def _hv_guard_verify_ads() -> list:
    """Fresh ADS reads once the rail is back, each against the load model.
    Not the STM32's window means: its learned baseline wandered by ~2
    switches over a morning (2026-10-29)."""
    out = []
    for _ in range(HV_GUARD_VERIFY_READS):
        time.sleep(HV_GUARD_VERIFY_GAP_S)
        r = _hv_guard_read_fresh()
        if r is not None and (r.get("emiss_v") or 0.0) <= HV_GUARD_RAIL_ON_V:
            out.append(hv_load_excess(r))
    return out


def _hv_guard_after_stm32_trip(now: float) -> dict:
    """See _hv_guard_after_stm32_trip_. The heat block is always lifted, also
    if that raises: a stuck _HVG_CHECKING would refuse every ACTIVE forever."""
    _hvg_count()
    try:
        return _hv_guard_after_stm32_trip_(now)
    finally:
        _HVG_CHECKING[0] = False


def _hv_guard_after_stm32_trip_(now: float) -> dict:
    """The STM32 already took the HV down (milliseconds). Decide by CURRENT
    whether forcing the switches open fixed it -- not by the 165: the 595s
    flip by themselves and the 165 read-back is not reliable either (the
    user, 2026-10-27). The 165 is still read and logged, for the record.

    1. every grid switch forced open (zeros + /SRCLR: works on a flipped 595
       whatever the 165 says);
    2. the STM32 latch cleared, the rails put back as they were (preflight);
    3. once the emission rail is back, fresh ADS reads within half a switch
       of what the loads draw (hv_load_model) -> it was a flip, or an arc,
       and it is fixed: WARNING, no heat touched, no latch;
       still over -> a MOSFET is conducting that nothing can open: HV off
       again, filaments hot within 15 s to STOP, latched.
    The check cannot be made (rail does not come back, ADS unreadable):
    latched. There is no latch by count: every trip is checked by current;
    more than HV_GUARD_RECOVER_MAX flips in HV_GUARD_RECOVER_WINDOW_S only
    adds a warning about the 595s. A trip that came with a Spellman arc is
    the arc's and is not counted as a flip."""
    suspects = _hv_guard_suspects(now)
    rails_before = dict(_HVG_RAILS)
    pre_v = _HVG_LAST_EMISS_V[0]
    link = CONTROLLERS.get(MASTER)
    host = link.host if link else None
    g = {}
    try:
        g = stm32_hv_guard(host) if host else {}
    except Exception as exc:
        g = {"ok": False, "error": str(exc)}
    base_x16 = int(g.get("trip_base_x16") or 0)
    rise_ma = ((int(g.get("trip_mean_x16") or 0) - base_x16) / STM32_TRIP_MEAN_SCALE * STM32_MA_PER_COUNT
               if g.get("ok") and base_x16 else None)
    # Which filament a run was on at the trip, asked before the force-open
    # (which disarms it). 12-09 13:52/13:54/14:14: every one came in the
    # middle of P2 CH2.4's train -- the current between ITS pulses -- and
    # was reported as "a 595 that flipped by itself".
    try:
        run = _run_firing_check()
    except Exception as exc:
        run = {"firing": [], "states": {}, "filament": {}, "error": str(exc)}
    _HVG_STRAY_SOURCES.clear()
    strays = _hv_guard_strays()                     # logged only (the 165 is not trusted)
    opened = _hv_guard_force_open_all()
    stray_txt = "; ".join(f"Power {cid} {_masks_text(m)} [{_HVG_STRAY_SOURCES.get(cid, '')}]"
                          for cid, m in sorted(strays.items()))
    rec = {"source": "stm32", "stm32_guard": g,
           "rise_ma_approx": None if rise_ma is None else round(rise_ma, 2),
           "suspects": suspects, "forced_open": opened, "read_back_165": stray_txt or "all open",
           "rails_before": rails_before, "run_at_trip": run}

    arc_from = now - HV_GUARD_TICK_S - STM32_TRIP_ARC_WINDOW_S
    arc = _SPELL_WATCH.arc_near(arc_from, now) or _HVG_SPELL_ARC[0]
    _HVG_SPELL_ARC[0] = None
    rec["arc"] = arc
    _HVG_RECOVERIES[:] = [t for t in _HVG_RECOVERIES if now - t <= HV_GUARD_RECOVER_WINDOW_S]
    why_not = None
    # No latch by COUNT (the user, 2026-10-29: only a MOSFET that stays on,
    # and Spellman current high for long, need a person). 12:51:12 latched
    # unchecked on a 4th trip in 10 min; every trip is now checked by current
    # and only "still over with every switch open" latches. Frequent flips
    # are a warning about the 595s, not a latch.
    if not rails_before.get("emission"):
        # HV already off (a latch left over from before a restart, 12:54:06
        # 2026-10-29): nothing conducts, nothing to check, nothing to latch.
        # The STM32 latch is cleared and the HV stays OFF; whoever turns it
        # on next is watched by the load model like any other time.
        try:
            rec["stm32_clear"] = stm32_hv_guard(host, "clear") if host else {"ok": False}
        except Exception as exc:
            rec["stm32_clear"] = {"ok": False, "error": str(exc)}
        rec["message"] = ("HV guard: an STM32 trip with the emission rail already off -- nothing to "
                          "check; the STM32 latch is cleared, the HV stays off (turn it on as usual; the "
                          "load model watches it from then on).")
        log.warning("%s", rec["message"])
        _safety_record("hv_guard_cleared_rail_off", rec)
        return {"action": "cleared", **rec}
    if not all(opened.values()):
        why_not = "a force-open was not confirmed"

    verdict = None
    if why_not is None:
        # No heating while the HV is back on to measure (the user, 2026-10-27):
        # everything at ACTIVE/VOLTAGE to IDLE first, new heating refused.
        _HVG_CHECKING[0] = True
        to_idle, no_idle = drop_hot_to_idle(now)
        still_hot = _wait_not_hot()
        rec.update(cooled_to_idle=to_idle, cooled_to_sleep=no_idle)
        if still_hot:
            why_not = f"filament(s) {still_hot} did not leave ACTIVE/VOLTAGE"
    if why_not is None:
        clr = {}
        try:
            clr = stm32_hv_guard(host, "clear")
        except Exception as exc:
            clr = {"ok": False, "error": str(exc)}
        rec["stm32_clear"] = clr
        restored = (_hv_guard_restore_rails(host, rails_before, "HV guard check")
                    if clr.get("ok") else {})
        rec["restored"] = restored
        if restored.get("emission") is True:
            v_back = _hv_guard_wait_rail(host, pre_v)
            rec["rail_back_v"] = v_back
            xs = _hv_guard_verify_ads() if v_back is not None else []
            if xs:
                x = sorted(xs, key=lambda e: e["excess_ma"])[len(xs) // 2]
                rec["after_model"] = x
                rec["after_over_baseline_ma"] = x["excess_ma"]
                verdict = "fixed" if x["excess_ma"] <= HV_GUARD_SWITCH_FRAC * x["switch_ma"] else "stuck"
            else:
                why_not = ("the emission rail did not come back to "
                           f"{HV_GUARD_RAIL_BACK_FRAC:.0%} of {pre_v} V" if v_back is None
                           else "the ADS could not be read")
        else:
            why_not = f"the HV could not be put back ({restored or clr.get('error')})"

    _HVG_CHECKING[0] = False
    if verdict == "fixed":
        arc = arc or _SPELL_WATCH.arc_near(arc_from, time.monotonic())   # its reading may come late
        rec["arc"] = arc
        x = rec["after_model"]
        back = (f"with the HV back the current is what the loads draw ({x['measured_ma']:.2f} mA, "
                f"{x['excess_ma']:+.2f} mA against the model)")
        if arc:
            what = (f"{arc.get('kv_before')} -> {arc.get('min_kv')} kV, peak {arc.get('peak_ma')} mA"
                    if arc.get("min_kv") is not None else f"{arc.get('kind')}: {arc.get('alarms')}")
            rec["message"] = (f"HV guard: the STM32 tripped on a Spellman arc ({what}); every switch was "
                              f"forced open and {back}. Recovered by itself; not counted as a switch "
                              f"fault (165 read-back at the trip: {rec['read_back_165']}). Heating that "
                              f"was hot went to IDLE for the check.")
        elif run.get("filament"):
            # Both controllers report the run's playhead: the same filament
            # twice (19:10:14 2026-12-09 "FID 79, FID 79", counted 2).
            seen_f, fired = set(), []
            for c, f in sorted(run["filament"].items()):
                if f not in seen_f:
                    seen_f.add(f)
                    fired.append((c, f))
            _HVG_IN_RUN_TRIPS[:] = [(t, f) for t, f in _HVG_IN_RUN_TRIPS
                                    if now - t <= HV_GUARD_IN_RUN_WINDOW_S]
            for _c, f in fired:
                _HVG_IN_RUN_TRIPS.append((now, f))
            names = []
            for c, f in fired:
                b = filament_to_board(f)
                where = (f"P{b[0] + 1} CH{b[1] + 1}.{b[2] + 1}" if b[0] is not None else "?")
                n_f = sum(1 for _t, g in _HVG_IN_RUN_TRIPS if g == f)
                names.append(f"FID {f} ({where}, {n_f} such trip(s) in "
                             f"{HV_GUARD_IN_RUN_WINDOW_S / SECONDS_PER_HOUR:.0f} h)")
            rec["in_run_filaments"] = [f for _c, f in fired]
            rup = "" if rise_ma is None else f" ~{rise_ma:.1f} mA"
            rec["message"] = (f"HV guard: during the run, while it was firing {', '.join(names)}, the "
                              f"current between pulses rose{rup} over its baseline; every switch was "
                              f"forced open and {back}. So nothing stays on by itself: the current was "
                              f"there only while that board was being pulsed -- its switch not fully "
                              f"off between pulses, or its emission (check that sub-board's gate "
                              f"drive). 165 read-back at the trip: {rec['read_back_165']}. Filaments "
                              f"that were hot went to IDLE for the check.")
        else:
            _HVG_RECOVERIES.append(now)
            n = len(_HVG_RECOVERIES)
            rec["flips_10min"] = n
            rec["message"] = (f"HV guard: the current was over its baseline with no pulse; every switch "
                              f"was forced open and {back} -- a 595 that flipped "
                              f"by itself (165 read-back at the trip: {rec['read_back_165']}). "
                              f"{n} such recovery(ies) in {HV_GUARD_RECOVER_WINDOW_S / S_PER_MIN:.0f} min"
                              + (f" -- the 595s flip often: check the channel boards / their supply "
                                 f"(filaments that were hot went to IDLE each time)." if n >= HV_GUARD_RECOVER_MAX
                                 else "."))
        _HVG_HIST.clear()
        log.warning("%s", rec["message"])
        _safety_record("hv_guard_recovered", rec)
        return {"action": "recovered", **rec}

    # Stuck, or not checkable: HV off (again), stop the heat, latch.
    off = {}
    for ch in ("emission", "focus"):
        try:
            off[ch] = bool((stm32_hv_enable_set(host, ch, False) if host else {}).get("ok"))
        except Exception as exc:
            note_failure("_hv_guard_after_stm32_trip_: bool", exc)
            off[ch] = False
    try:
        stop = _hv_guard_stop_hot(now)
    except Exception as exc:
        stop, rec["stop_error"] = [], str(exc)
    rec.update(hv_off=off, heating_stopped=stop)
    cause = (f"with every switch forced open and the HV back, the current stayed "
             f"{rec.get('after_over_baseline_ma', 0):+.2f} mA over what the loads draw (~"
             f"{(rec.get('after_model') or {}).get('switches_on')} switch(es)) -- a grid switch is "
             f"conducting that cannot be turned off" if verdict == "stuck"
             else f"and it could not be checked ({why_not})")
    rec["message"] = (f"HV OFF by the HV guard: the emission current between pulses stayed "
                      f"{'' if rise_ma is None else f'~{rise_ma:.1f} mA '}over its baseline {cause} "
                      f"(recently hot filaments, most recent first: {suspects}; 165 read-back at the "
                      f"trip: {rec['read_back_165']}). Heating set to STOP for "
                      f"{stop or 'none (no filament was hot)'}; HV ON is refused until the latch is "
                      f"cleared (POST /api/hv-guard {{\"clear\": true}}, which clears the STM32's too).")
    with _HV_GUARD_LOCK:
        _HV_GUARD["tripped"] = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                                **rec}
    _HVG_HIST.clear()
    log.error("HV guard TRIPPED (STM32): %s", rec["message"])
    _safety_record("hv_guard_tripped", rec)
    return {"action": "tripped", **rec}


_HVG_IN_RUN_TRIPS: list = []
"""(monotonic t, filament) of each STM32 trip that came while a run was firing
that filament, kept HV_GUARD_IN_RUN_WINDOW_S; the trip message counts them."""
HV_GUARD_IN_RUN_WINDOW_S = 3600.0
"""How far back a trip message counts a filament's earlier in-run trips.
source: design choice (one hour). unit: s."""


HV_GUARD_ARC_RIDE_WINDOW_S = 3.0
"""An STM32 trip this soon after a small Spellman arc ENDED is that arc's, and
is ridden through. source: 2026-12-09 17:23 the trip came 0.3-1 s after the kV
was back; x3 margin. unit: s."""


def _hv_guard_restore_rails(host: str, rails_before: dict, why: str) -> dict:
    """Put back each rail (emission, focus) that was on before an STM32 trip:
    the switch preflight first (it refuses while a switch reads on), then the
    STM32 enable. {channel: True | "not restored: <why>"} for each rail that
    was on. Used by the full trip check and by the small-arc ride-through."""
    restored = {}
    for ch in ("emission", "focus"):
        if not rails_before.get(ch):
            continue
        pre = hv_preflight_switches(f"before {ch} ON ({why})")
        if not pre.get("ok"):
            restored[ch] = f"not restored: {pre.get('error')}"
            continue
        try:
            restored[ch] = bool(stm32_hv_enable_set(host, ch, True).get("ok"))
        except Exception as exc:
            restored[ch] = f"not restored: {exc}"
    return restored


def _hv_guard_arc_ride_through(now: float) -> dict | None:
    """The STM32 cut the HV on a SMALL Spellman arc -- one the kV came back
    from (the user, 2026-12-09: "ignore it; stop only when the kV is not back
    after 5 s and not climbing"). 17:23:51 60.2 -> 0.44 kV, back in 0.52 s,
    stopped a scan_view because the full check forces every switch open.

    So: the STM32 latch cleared and the rails that were on put back at once
    (preflight skips a controller whose run is armed); switches, heating and
    the run are left alone, and the guard's trip count does not move (a run
    stops on that). The pulses fired while the HV was down carry no current.
    A switch left on would still be seen: the STM32 guard relearns from the
    rail coming back, and between runs the load-model watch compares the
    current with what the loads draw. None = not a small arc (or the latch
    would not clear): the full check runs."""
    arc = _SPELL_WATCH.arc_ended_within(now, HV_GUARD_ARC_RIDE_WINDOW_S + HV_GUARD_TICK_S)
    if arc is None:
        return None
    link = CONTROLLERS.get(MASTER)
    host = link.host if link else None
    if not host:
        return None
    rails_before = dict(_HVG_RAILS)
    try:
        clr = stm32_hv_guard(host, "clear")
    except Exception as exc:
        clr = {"ok": False, "error": str(exc)}
    if not clr.get("ok"):
        return None
    _hvg_count_arc()
    restored = _hv_guard_restore_rails(host, rails_before, "after a small Spellman arc")
    what = (f"{arc.get('kv_before')} -> {arc.get('min_kv')} kV, back in {arc.get('recovered_s')} s, "
            f"peak {arc.get('peak_ma')} mA")
    rec = {"source": "stm32", "arc": arc, "rails_before": rails_before, "stm32_clear": clr,
           "restored": restored}
    bad = {ch: v for ch, v in restored.items() if v is not True}
    if bad:
        rec["message"] = (f"HV guard: the STM32 cut the HV on a small Spellman arc ({what}); its latch "
                          f"was cleared but the rails could not be put back: {bad}. HV ON is refused "
                          f"until the latch is cleared (POST /api/hv-guard {{\"clear\": true}}).")
        _hv_guard_latch(rec)
        log.error("HV guard TRIPPED: %s", rec["message"])
        _safety_record("hv_guard_tripped", rec)
        return {"action": "tripped", **rec}
    rec["message"] = (f"HV guard: small Spellman arc ({what}) -- the STM32 cut the HV for it; latch "
                      f"cleared and {', '.join(restored) or 'no rail'} put back at once. Switches, "
                      f"heating and any run left alone (pulses while the HV was down carry no "
                      f"current). Only an arc the kV does not come back from within "
                      f"{SW.BIG_ARC_S:g} s, and is not climbing, stops things.")
    log.warning("%s", rec["message"])
    _safety_record("hv_guard_arc_ride_through", rec)
    return {"action": "rode_through", **rec}


_HVG_ARC_RIDES: list = []
"""Monotonic times of the small-arc ride-throughs, newest last (the last
HVG_ARC_RIDES_KEEP)."""
HVG_ARC_RIDES_KEEP = 200
"""Ride-through times kept. source: design choice (a day of arcs). unit: entries."""


def _hvg_count_arc() -> None:
    _HVG_ARC_RIDES.append(time.monotonic())
    del _HVG_ARC_RIDES[:-HVG_ARC_RIDES_KEEP]


def _hv_guard_suspects(now: float) -> list[int]:
    """Filaments hot right now first, then the recently hot, most recent first."""
    with _SAFETY_LOCK:
        hot_now = sorted(int(f) for f, (st, _w) in LAST_POWER_STATE.items()
                         if is_hot(f, st))
        hot = sorted(((t, f) for f, t in LAST_HOT.items() if now - t <= HV_GUARD_HOT_RECENT_S),
                     reverse=True)
    return hot_now + [f for _, f in hot if f not in hot_now]


def hv_guard_tick(now: float | None = None) -> dict | None:
    """One look at the emission current (and the Spellman's verdicts). Returns
    what it did (cleared / tripped / recovered / warning) or None. See the
    block comment above."""
    now = time.monotonic() if now is None else now
    sp = _spellman_tick(now)
    if sp:
        return sp
    # Before the latched early return: over the limit (or no reading) the
    # heating must go to SLEEP whatever latched the guard first.
    vt = _vacuum_tick(now)
    if vt:
        return vt
    if _HV_GUARD["tripped"]:
        if _HV_GUARD["tripped"].get("auto_recover"):
            return _spellman_try_recover(now)
        return None
    st = _hv_guard_stm32_flags()
    # The flag, not the reason: the reason is first-wins until the STM32 resets,
    # so after a cleared latch it still says 8 and would re-trip at once.
    if st is not None and st.get("flags", 0) & STM32_FLAG_HV_GUARD:
        if _SPELL_WATCH.snapshot(now)["arc_open"]:
            # A Spellman arc is still open (< SW.BIG_ARC_S): its outcome first.
            # 12:24:22 2026-10-29 the HV was put back 1 s after an arc, and a
            # big arc followed 1 s later. Big -> the Spellman trip takes it.
            return None
        rt = _hv_guard_arc_ride_through(now)
        if rt:
            return rt
        return _hv_guard_after_stm32_trip(now)
    if not _HV_GUARD["enabled"]:
        return None
    r = _hv_guard_read()
    if r is None or (r.get("emiss_v") or 0.0) > HV_GUARD_RAIL_ON_V:
        if r is not None and abs(r.get("emiss_v") or 0.0) < HV_GUARD_RAIL_OFF_V and -0.5 < r["emiss_i_ma"] < 0.5:
            _HVG_OFFSET.append(float(r["emiss_i_ma"]))     # rail off: the ADS's zero
            del _HVG_OFFSET[:-HV_GUARD_OFFSET_KEEP]
        _HVG_HIST.clear()               # rail off / unreadable
        _HVG_HIGH_SINCE[0] = None
        _HVG_LOW.update(since=None, warned=False)
        _TAIL["armed"] = False
        return None
    _HVG_LAST_EMISS_V[0] = float(r["emiss_v"])   # what "the rail is back" means after a trip
    tw = _tail_tick(now, float(r["emiss_i_ma"]))
    if tw:
        return tw
    if not _hv_guard_quiet(now):
        _HVG_HIGH_SINCE[0] = None       # a pulse is not a switch left on
        _HVG_LOW["since"] = None
        return None
    ma, focus = float(r["emiss_i_ma"]), float(r.get("focus_v") or 0.0)
    _HVG_HIST.append((now, ma, focus))
    while _HVG_HIST and now - _HVG_HIST[0][0] > HV_GUARD_BASE_WINDOW_S:
        _HVG_HIST.pop(0)
    x = hv_load_excess(r)
    _HVG_LAST_MODEL.clear()
    _HVG_LAST_MODEL.update(x, at=now)
    lw = _hv_guard_low_check(x, now)
    if lw:
        return lw
    if x["excess_ma"] <= HV_GUARD_SWITCH_FRAC * x["switch_ma"]:
        _HVG_HIGH_SINCE[0] = None
        return None
    if _HVG_HIGH_SINCE[0] is None:
        _HVG_HIGH_SINCE[0] = now
    if now - _HVG_HIGH_SINCE[0] < HV_GUARD_HOLD_S:
        return None
    _HVG_HIGH_SINCE[0] = None
    return _hv_guard_act(x, focus, now)


def _hv_guard_low_check(x: dict, now: float) -> dict | None:
    """Under the model by half a board for HOLD_S: a board's load is missing
    (unplugged, open) or the model is off. Warned once per rail-on: it is
    not dangerous, but it eats into the margin a stuck switch is seen by."""
    if x["excess_ma"] >= -HV_GUARD_LOW_FRAC * x["board_ma"]:
        _HVG_LOW["since"] = None
        return None
    if _HVG_LOW["since"] is None:
        _HVG_LOW["since"] = now
    if _HVG_LOW["warned"] or now - _HVG_LOW["since"] < HV_GUARD_HOLD_S:
        return None
    _HVG_LOW["warned"] = True
    boards = round(-x["excess_ma"] / x["board_ma"], 1) if x["board_ma"] else None
    rec = {**x, "message": (f"emission load low: {x['measured_ma']:.2f} mA at {x['emiss_v']} V, the "
                            f"{x['boards']} channel boards should draw {x['expected_ma']:.2f} mA -- about "
                            f"{boards} board load(s) missing (unplugged board / open load), or "
                            f"CT_HV_LOAD_BOARDS is wrong. A stuck switch is still seen, with less margin.")}
    log.warning("HV guard: %s", rec["message"])
    _safety_record("emission_load_low", rec)
    return {"action": "warning", **rec}


def _hv_guard_act(x: dict, focus: float, now: float) -> dict:
    """The current is over what the loads draw by half a switch or more:
    force every switch open, re-read, and judge against the same model."""
    suspects = _hv_guard_suspects(now)
    _hvg_count()
    log.warning("HV guard: emission %.2f mA between pulses, the loads draw %.2f mA at %s V "
                "(+%.2f mA = ~%s switch(es) on) -- forcing every grid switch open (recently hot: %s)",
                x["measured_ma"], x["expected_ma"], x["emiss_v"], x["excess_ma"], x["switches_on"], suspects)
    opened = _hv_guard_force_open_all()
    t0 = time.monotonic()
    reads, highs, x2 = [], 0, None
    while True:
        r2 = _hv_guard_read_fresh()
        if r2 is not None and (r2.get("emiss_v") or 0.0) <= HV_GUARD_RAIL_ON_V:
            x2 = hv_load_excess(r2)
            reads.append(x2["measured_ma"])
            if x2["excess_ma"] <= HV_GUARD_SWITCH_FRAC * x2["switch_ma"]:
                break
            highs += 1
            if highs >= HV_GUARD_RECHECK_HIGH_N:
                break
        if time.monotonic() - t0 >= HV_GUARD_RECHECK_MAX_S:
            break
    rec = {"model": x, "emission_ma": x["measured_ma"], "expected_ma": x["expected_ma"],
           "after_force_open_ma": None if x2 is None else x2["measured_ma"],
           "after_force_open_reads": reads, "after_model": x2,
           "recheck_ms": round((time.monotonic() - t0) * MS_PER_S),
           "focus_v": focus, "suspects": suspects, "forced_open": opened}
    if x2 is not None and x2["excess_ma"] <= HV_GUARD_SWITCH_FRAC * x2["switch_ma"]:
        _safety_record("hv_guard_cleared_by_force_open", rec)
        return {"action": "cleared", **rec}
    # Still over (or unreadable) with every switch forced open: something is
    # conducting that the 595s cannot turn off. Rails off, latched.
    off = _hv_rails_off()
    rec["hv_off"] = off
    try:
        stop = _hv_guard_stop_hot(now)
    except Exception as exc:
        stop, rec["stop_error"] = [], str(exc)
    rec["heating_stopped"] = stop
    was = ("unreadable" if x2 is None else
           f"{x2['measured_ma']:.2f} mA against the {x2['expected_ma']:.2f} mA the loads draw at "
           f"{x2['emiss_v']} V (~{x2['switches_on']} switch(es) on)")
    rec["message"] = (f"HV OFF: emission was still {was} with every grid switch "
                      f"forced open -- a grid MOSFET is "
                      f"conducting that cannot be turned off (recently hot filaments, most recent "
                      f"first: {suspects}). Emission and focus switched off; heating set to STOP "
                      f"for {stop or 'none (no filament was hot)'}; turning HV on is "
                      f"refused until the latch is cleared (POST /api/hv-guard {{\"clear\": true}}).")
    _hv_guard_latch(rec)
    log.error("HV guard TRIPPED: %s", rec["message"])
    _safety_record("hv_guard_tripped", rec)
    return {"action": "tripped", **rec}


def _hv_rails_off() -> dict:
    """Emission and focus off at the STM32, 3 tries each."""
    link = CONTROLLERS.get(MASTER)
    host = link.host if link else None
    off = {}
    for ch in ("emission", "focus"):
        res = None
        for _ in range(3):
            try:
                res = stm32_hv_enable_set(host, ch, False) if host else {"ok": False, "error": "no master"}
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            if res.get("ok"):
                break
        off[ch] = bool(res and res.get("ok"))
    return off


def _hv_guard_latch(rec: dict) -> None:
    _hvg_count()
    with _HV_GUARD_LOCK:
        _HV_GUARD["tripped"] = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                                **rec}
    _HVG_HIST.clear()


# ── Spellman: arcs and over-current (see _spellman_watch) ────────────────────
# The watch sees every reading as it arrives (the WebSocket thread); what it
# decides is acted on here, in the guard loop, which it wakes at once.
SPELLMAN_GUARD_STATE_PATH = STATE_DIR / "hv_guard.json"
"""File of the saved HV-guard (Spellman) latch state."""
ARC_LOG_PATH = LOG_DIR / "arcs.jsonl"
"""JSON-lines log of Spellman arcs."""
STM32_TRIP_ARC_WINDOW_S = 3.0
"""an STM32 trip this close after an arc is the arc's"""


def _spellman_trip_sigma_load() -> float:
    try:
        v = float(json.loads(SPELLMAN_GUARD_STATE_PATH.read_text(encoding="utf-8")).get("spellman_trip_sigma"))
        if SW.TRIP_SIGMA_RANGE[0] <= v <= SW.TRIP_SIGMA_RANGE[1]:
            return v
    except FileNotFoundError:
        pass                              # never set from the GUI: the default
    except Exception as exc:
        note_failure(f"Spellman trip sigma: {SPELLMAN_GUARD_STATE_PATH.name} unreadable, default used", exc)
    return float(os.environ.get("CT_SPELLMAN_TRIP_SIGMA", SW.TRIP_SIGMA_DEFAULT))


_SPELL_WATCH = SW.SpellmanWatch(trip_sigma=_spellman_trip_sigma_load())
"""The Spellman arc / over-current watch, fed by every reading."""
_SPELL_ACTIONS: collections.deque = collections.deque()
"""big_arc / over_current, for the loop"""
_HVG_WAKE = threading.Event()
"""Wakes the HV guard loop at once (a Spellman verdict)."""


def spellman_set_trip_sigma(value, who: str = "?") -> dict:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"spellman_trip_sigma must be a number (k in mean + k sigma), got {value!r}"}
    lo, hi = SW.TRIP_SIGMA_RANGE
    if not (lo <= v <= hi):
        return {"ok": False, "error": f"spellman_trip_sigma {v} out of range {lo:g}..{hi:g} -- nothing changed"}
    old, _SPELL_WATCH.trip_sigma = _SPELL_WATCH.trip_sigma, v
    try:
        STATE_DIR.mkdir(exist_ok=True)
        SPELLMAN_GUARD_STATE_PATH.write_text(json.dumps({"spellman_trip_sigma": v, "set_by": who}), encoding="utf-8")
    except OSError as exc:
        log.warning("spellman_trip_sigma not saved (%s)", exc)
    log.warning("Spellman over-current threshold mean + %g sigma -> + %g sigma (by %s)", old, v, who)
    return {"ok": True, "spellman_trip_sigma": v, "was": old}


def _spellman_events(events: list, now: float) -> None:
    """From the WebSocket thread: record arcs; queue what must be acted on."""
    for ev in events:
        ev = dict(ev, at=datetime.datetime.now().astimezone().isoformat(timespec="milliseconds"),
                  age_s=round(now - ev["t"], 2))
        if ev["kind"] in ("arc", "big_arc", "hv_off", "status", "system_fault"):
            with _SAFETY_LOCK:
                ev["hot"] = sorted(int(f) for f, (st, _w) in LAST_POWER_STATE.items()
                                   if is_hot(f, st))
            with _SIM_LOCK:
                ev["sim_running"] = bool(_SIM_STATE.get("running"))
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(ARC_LOG_PATH, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({k: v for k, v in ev.items() if k != "t"}) + "\n")
            except OSError:
                pass
            if ev["kind"] == "status":
                log.info("Spellman status: set %s, cleared %s (HV on %s, %s kV)", ev["set"], ev["cleared"],
                         ev["hv_on"], ev["kv"])
            elif ev["kind"] == "hv_off":
                log.warning("Spellman HV switched off (HV On bit 0, no fault): %.1f -> %.1f kV -- no trip",
                            ev["kv_before"], ev["min_kv"])
            elif ev["kind"] == "arc":
                log.info("Spellman arc: %.1f kV -> %.1f kV, peak %.3f mA, back in %s s%s (via %s)",
                         ev["kv_before"], ev["min_kv"], ev["peak_ma"], ev.get("recovered_s"),
                         f", settled at {ev['settled_kv']} kV" if "settled_kv" in ev else "", ev["via"])
        if ev["kind"] in ("big_arc", "over_current", "system_fault"):
            _SPELL_ACTIONS.append(ev)
            _HVG_WAKE.set()


def _spellman_tick(now: float) -> dict | None:
    """Act on what the watch decided (a big arc / over-current): HV off,
    every switch open, heating down, latched."""
    _spellman_events(_SPELL_WATCH.poll(now), now)
    out = None
    while _SPELL_ACTIONS:
        ev = _SPELL_ACTIONS.popleft()
        if _HV_GUARD["tripped"] or not _HV_GUARD["enabled"]:
            _safety_record("spellman_" + ev["kind"], {**ev, "acted": False,
                                                      "why_not": "already tripped" if _HV_GUARD["tripped"]
                                                      else "HV guard disabled"})
            continue
        if ev["kind"] == "over_current":
            # Judge before acting (the user, 2026-12-09): a run that is firing
            # explains the current -- its rows' pulses run together into more
            # than HOLD_S of readings over the threshold. Ask the RP2350s now.
            chk = _run_firing_check()
            ev["run_check"] = chk["states"]
            if chk["firing"]:
                _SPELL_WATCH.over_dismiss()
                rec = {**ev, "acted": False, "firing": chk["firing"]}
                log.info("Spellman %.3f mA over %.3f mA for %s s: Power %s is firing a run (states %s) "
                         "-- the run's pulses, not a fault; no trip",
                         ev["ma"], ev["threshold_ma"], ev["over_s"],
                         ", ".join(str(c) for c in chk["firing"]), chk["states"])
                _safety_record("spellman_over_current_in_run", rec)
                continue
        out = _spellman_trip(ev, now)
    return out


SPELLMAN_AUTO_RECOVER = ("big_arc", "system_fault")
"""What needs a person (the user, 2026-10-29): a MOSFET that stays on, and
Spellman current high for a long time. Arcs -- big ones and a System
Fault included -- are normal transients: the HV comes down, and goes back
on by itself once the Spellman has been stable for SW.STABLE_S."""


def _spellman_trip(ev: dict, now: float) -> dict:
    rails_before = dict(_HVG_RAILS)
    opened = _hv_guard_force_open_all()
    off = _hv_rails_off()
    rec = {"source": "spellman_" + ev["kind"], "spellman": ev, "forced_open": opened, "hv_off": off,
           "suspects": _hv_guard_suspects(now), "rails_before": rails_before,
           "auto_recover": ev["kind"] in SPELLMAN_AUTO_RECOVER}
    back = (f"Emission and focus go back on by themselves once the Spellman is stable "
            f"{SW.STABLE_S:g} s (no arc, no alarm, HV on, kV steady); heating stays at IDLE.")
    if ev["kind"] == "system_fault":
        to_idle, no_idle = drop_hot_to_idle(now)
        rec.update(to_idle=to_idle, to_sleep_no_idle_known=no_idle)
        rec["message"] = (f"HV OFF: the Spellman reports SYSTEM FAULT (alarms: {', '.join(ev['alarms'])}; "
                          f"HV On bit {ev['hv_on']}, {ev['kv']} kV). Every grid switch opened, emission and "
                          f"focus off, heating back to IDLE for {to_idle or 'none'}"
                          f"{f', SLEEP for {no_idle}' if no_idle else ''}. {back}")
    elif ev["kind"] == "big_arc":
        # IDLE, not STOP: IDLE keeps the vacuum (the rig's rule).
        to_idle, no_idle = drop_hot_to_idle(now)
        rec.update(to_idle=to_idle, to_sleep_no_idle_known=no_idle)
        rec["message"] = (f"HV OFF: big arc on the Spellman -- {ev['kv_before']:.1f} kV fell to "
                          f"{ev['min_kv']:.1f} kV and is still at {ev.get('kv_now')} kV after "
                          f"{ev.get('down_s')} s (peak {ev['peak_ma']:.3f} mA"
                          f"{', status ' + '/'.join(ev['status']) if ev['status'] else ''}). Every grid "
                          f"switch opened, emission and focus off, heating back to IDLE for "
                          f"{to_idle or 'none'}{f', SLEEP for {no_idle}' if no_idle else ''}. {back}")
    else:
        # IDLE, not STOP (the user, 2026-12-09): the HV is off and latched, so
        # an IDLE filament has nothing to emit into, and IDLE keeps the vacuum.
        # STOP also raced the run's own "back to IDLE" requests -- whichever
        # came last won, and 79/80/82 were left at STOP while 82/84/85 came
        # back (12-09 13:48:46, 14:37:53).
        try:
            to_idle, no_idle = drop_hot_to_idle(now)
        except Exception as exc:
            to_idle, no_idle, rec["idle_error"] = [], [], str(exc)
        rec.update(to_idle=to_idle, to_sleep_no_idle_known=no_idle)
        rec["message"] = (f"HV OFF: Spellman current {ev['ma']:.3f} mA stayed over its "
                          f"{ev['baseline_ma']:.3f} mA baseline past {ev['threshold_ma']:.3f} mA (+{ev['k']:g} sigma, "
                          f"sigma {ev['sigma_ma']:.3f} mA) for "
                          f"{ev['over_s']} s with no pulse and no run firing ({ev.get('run_check')}) -- "
                          f"something is emitting (a grid switch on, recently hot filaments, most recent "
                          f"first: {rec['suspects']}). Every grid switch opened, emission and focus off, "
                          f"heating back to IDLE for {to_idle or 'none'}"
                          f"{f', SLEEP for {no_idle} (no IDLE current known)' if no_idle else ''}; "
                          f"HV ON is refused until the latch is cleared (POST /api/hv-guard {{\"clear\": true}}).")
    _hv_guard_latch(rec)
    (log.warning if rec["auto_recover"] else log.error)("HV guard TRIPPED (Spellman %s): %s",
                                                       ev["kind"], rec["message"])
    _safety_record("hv_guard_tripped", rec)
    return {"action": "tripped", **rec}


_HVG_SPELL_ARC = [None]
"""the arc a Spellman auto-recovery was for (the STM32 check uses it)"""


def _spellman_try_recover(now: float) -> dict | None:
    """Tripped by a big arc / System Fault: once the Spellman is stable, the
    rails that were on go back on (preflight first), latch cleared."""
    t = _HV_GUARD["tripped"] or {}
    why = _SPELL_WATCH.stable(now)
    if why is None:
        why = vacuum_refusal("HV ON after a Spellman arc")
    t["waiting_for"] = why
    if why is not None:
        return None
    rails = t.get("rails_before") or {}
    st = _hv_guard_stm32_flags()
    rec = {"source": t.get("source"), "tripped_at": t.get("at"), "rails_before": rails}
    with _HV_GUARD_LOCK:
        _HV_GUARD["tripped"] = None
    if st is not None and st.get("flags", 0) & STM32_FLAG_HV_GUARD:
        # The STM32 tripped on the same arc: its own check puts the rails back
        # and judges by current (next tick); it must know this was an arc.
        _HVG_RAILS.update(emission=bool(rails.get("emission")), focus=bool(rails.get("focus")))
        _HVG_SPELL_ARC[0] = t.get("spellman")
        rec["restored"] = "by the STM32 guard check (it tripped too)"
    else:
        link = CONTROLLERS.get(MASTER)
        host = link.host if link else None
        restored = {}
        for ch in ("emission", "focus"):
            if not rails.get(ch):
                continue
            pre = hv_preflight_switches(f"before {ch} ON (Spellman recovered)")
            if not pre.get("ok"):
                restored[ch] = f"not restored: {pre.get('error')}"
                continue
            try:
                restored[ch] = bool(stm32_hv_enable_set(host, ch, True).get("ok")) if host else False
            except Exception as exc:
                restored[ch] = f"not restored: {exc}"
        rec["restored"] = restored
    rec["message"] = (f"HV guard: the Spellman is stable again ({SW.STABLE_S:g} s, no arc / alarm) after "
                      f"the {t.get('source')} trip at {t.get('at')} -- latch cleared, rails put back "
                      f"as they were: {rec['restored']}. Heating was left at IDLE.")
    log.warning("%s", rec["message"])
    _safety_record("hv_guard_auto_recovered", rec)
    return {"action": "recovered", **rec}


def hv_guard_snapshot() -> dict:
    now = time.monotonic()
    m = dict(_HVG_LAST_MODEL)
    if m:
        m["age_s"] = round(now - m.pop("at"), 1)
    return {"ok": True, "enabled": _HV_GUARD["enabled"],
            "tripped": _HV_GUARD["tripped"] or _VAC_LATCH[0], "vacuum_latch": _VAC_LATCH[0],
            "trips": _HV_GUARD["trips"],
            "vacuum": vacuum_snapshot(), "hv_supply": hv_supply_snapshot(),
            "radiation": radiation_snapshot(),
            "load_model": m or None, "spellman": _SPELL_WATCH.snapshot(now),
            "switch_frac": HV_GUARD_SWITCH_FRAC, "hold_s": HV_GUARD_HOLD_S}


def _hv_guard_loop() -> None:
    while not _STOPPING.is_set():          # see _safety_loop
        _HVG_WAKE.wait(HV_GUARD_TICK_S)    # a Spellman verdict wakes it at once
        _HVG_WAKE.clear()
        try:
            hv_guard_tick()
        except Exception as exc:          # never let the guard die
            log.exception("HV guard failed: %s", exc)


# ── Time series for the GUI trend plot ─────────────────────────────────────────
# Every reading as it arrives (no fixed rate: a Spellman broadcast, a pressure
# point, an ADS read -- whatever pace they come at), wall-clock stamped, kept
# SERIES_KEEP_S. /api/series hands out what is newer than ?since=.
SERIES_KEEP_S = 3600.0
"""How much of the time series /api/series hands out and the start-up reads back.
source: design choice (the plot's default window). unit: s."""
SERIES_MAX_POINTS = 200_000
"""Points kept in memory per series, whatever the rate.
source: design choice. unit: points."""
# fo_v (focus rail) and sp_st (Spellman GetStatus bits as an int, bit k = the
# k-th of its 17 bits) only for the record and incident evidence: the 11-01
# over-current was a focus-rail sag the plot did not have.
# rssi1 / rssi2: each bridge ESP32's WiFi RSSI (dBm), one reading per
# WIFI_DIAG_PERIOD_S. The user, 2026-11-30: "when did P1's signal get worse?"
# could not be answered -- it was only ever held in memory.
# http1 / http2: each bridge ESP32's HTTP answer time (ms); rtt1 / rtt2: the
# RP2350's PING answer time through it (ms). A failed request records nothing.
SERIES_NAMES = ("sp_kv", "sp_ma", "vac", "em_v", "em_i", "gmc_cpm", "gmc_usvh", "fo_v", "sp_st",
                "rssi1", "rssi2", "http1", "http2", "rtt1", "rtt2")
"""Names of the recorded series (Spellman kV/mA/status, vacuum, emission, GMC, focus, WiFi RSSI, HTTP and RTT times)."""
_SERIES_LOCK = threading.Lock()
"""Guards _SERIES."""
_SERIES = {n: collections.deque(maxlen=SERIES_MAX_POINTS) for n in SERIES_NAMES}
"""In-memory series: name -> deque of (t, value)."""
_SERIES_LAST_ADS = [None]
"""the shared ADS result last recorded (no duplicates)"""
# The plot zooms and pans over SERIES_RANGE_KEEP_S (the user, 2026-11-11: 24 h,
# not 1 h). Zoomed out, it is drawn from a min/max envelope per SERIES_ENV_S
# (kept in memory, cheap); zoomed in on an older stretch, from the raw hour
# files on disk -- every reading, spikes kept either way (see series_range).
SERIES_RANGE_KEEP_S = 24 * 3600.0
"""How far back the plot can zoom and pan.
source: user 2026-11-11 (24 h, not 1 h). unit: s."""
SERIES_ENV_S = 10
"""Width of one min/max envelope bucket kept in memory.
source: design choice. unit: s."""
_SERIES_ENV = {n: {} for n in SERIES_NAMES}
"""bucket -> [t_lo, lo, t_hi, hi]"""


def _series_env_add(env: dict, t: float, v: float) -> None:
    k = int(t // SERIES_ENV_S)
    e = env.get(k)
    if e is None:
        env[k] = [t, v, t, v]
        return
    if v < e[1]:
        e[0], e[1] = t, v
    if v > e[3]:
        e[2], e[3] = t, v


def series_add(name: str, value: float, t: float | None = None) -> None:
    t = time.time() if t is None else t
    with _SERIES_LOCK:
        d = _SERIES[name]
        d.append((t, value))
        while d and t - d[0][0] > SERIES_KEEP_S:
            d.popleft()
        env = _SERIES_ENV[name]
        _series_env_add(env, t, value)
        if len(env) > SERIES_RANGE_KEEP_S / SERIES_ENV_S + SERIES_ENV_SLACK:   # ~once an hour
            cut = int((t - SERIES_RANGE_KEEP_S) // SERIES_ENV_S)
            for k in [k for k in env if k < cut]:
                del env[k]
        _SERIES_PENDING.append((t, name, value))


# Every reading also goes to disk (the user, 2026-10-29: a restart lost the
# plot, and nothing was on disk at all). Full rate for a week (the user,
# 2026-11-02: 6 h had already thrown away the 11-01 over-current), older hours
# as a per-minute summary:
#   logs/series/raw_<YYYY-MM-DD>T<HH>.csv     unix_t,name,value   (~13 rows/s)
#   logs/series/summary_<YYYY-MM-DD>.csv      minute,name,n,min,max,mean
# The last SERIES_KEEP_S is read back at start-up.
SERIES_DIR = LOG_DIR / "series"
"""Directory of the raw hour files and per-day summaries of the series."""
SERIES_FLUSH_S = 2.0
"""Pending series rows are written to disk this often.
source: design choice. unit: s."""
SERIES_RAW_KEEP_H = float(os.environ.get("CT_SERIES_RAW_HOURS", str(7 * 24)))
"""Hours of raw series files kept before they are compacted to per-minute rows.
source: user 2026-11-02 (a week at full rate); CT_SERIES_RAW_HOURS overrides. unit: h."""
SERIES_COMPACT_S = 600.0
"""Compaction of old raw hours runs this often.
source: design choice. unit: s."""
_SERIES_PENDING: list = []
"""Series rows not yet written to disk."""


def _series_path(t: float) -> Path:
    return SERIES_DIR / f"raw_{datetime.datetime.fromtimestamp(t).strftime('%Y-%m-%dT%H')}.csv"


def series_flush() -> int:
    with _SERIES_LOCK:
        rows, _SERIES_PENDING[:] = list(_SERIES_PENDING), []
    if not rows:
        return 0
    try:
        SERIES_DIR.mkdir(parents=True, exist_ok=True)
        by_file: dict = {}
        for t, n, v in rows:
            by_file.setdefault(_series_path(t), []).append(f"{t:.3f},{n},{v:.6g}\n")
        for path, lines in by_file.items():
            with open(path, "a", encoding="ascii") as fh:
                fh.writelines(lines)
    except OSError as exc:
        log.warning("series not written (%s) -- the plot still has them in memory", exc)
    return len(rows)


def _series_rows(path: Path):
    try:
        fh = open(path, encoding="ascii", errors="ignore")
    except OSError:
        return
    with fh:
        for line in fh:
            parts = line.rstrip("\n").split(",")
            if len(parts) != 3 or parts[1] not in _SERIES:
                continue
            try:
                yield float(parts[0]), parts[1], float(parts[2])
            except ValueError:
                continue


def series_load(now: float | None = None) -> int:
    """The last SERIES_KEEP_S from disk into the plot (start-up)."""
    now = time.time() if now is None else now
    since, n = now - SERIES_KEEP_S, 0
    paths = sorted({_series_path(since + k * SECONDS_PER_HOUR) for k in range(int(SERIES_KEEP_S // SECONDS_PER_HOUR) + 1)}
                   | {_series_path(now)})
    for path in paths:
        rows = [(t, nm, v) for t, nm, v in _series_rows(path) if since <= t <= now]
        with _SERIES_LOCK:
            for t, nm, v in rows:
                _SERIES[nm].append((t, v))
        n += len(rows)
    return n


def series_env_fill(now: float | None = None) -> int:
    """The envelope for the last SERIES_RANGE_KEEP_S from the raw hour files
    (start-up, in the background). min/max are idempotent, so a reading that
    also arrived live is not counted twice."""
    now = time.time() if now is None else now
    since, n = now - SERIES_RANGE_KEEP_S, 0
    for k in range(int(SERIES_RANGE_KEEP_S // SECONDS_PER_HOUR) + 2):
        path = _series_path(since + k * SECONDS_PER_HOUR)
        if not path.exists():
            continue
        rows = [(t, nm, v) for t, nm, v in _series_rows(path) if t >= since]
        with _SERIES_LOCK:
            for t, nm, v in rows:
                _series_env_add(_SERIES_ENV[nm], t, v)
        n += len(rows)
    return n


_SERIES_HOUR_LOCK = threading.Lock()
"""Guards _SERIES_HOUR_CACHE."""
_SERIES_HOUR_CACHE: collections.OrderedDict = collections.OrderedDict()
"""Parsed hour files by path, least recently used first."""


def _series_hour(path: Path) -> dict:
    """{name: [(t, v), ...] sorted} of one raw hour file, the last few cached
    (a finished hour never changes; the current one is re-read when it grew)."""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (st.st_mtime, st.st_size)
    with _SERIES_HOUR_LOCK:
        c = _SERIES_HOUR_CACHE.get(path)
        if c and c[0] == key:
            _SERIES_HOUR_CACHE.move_to_end(path)
            return c[1]
    d: dict = {}
    for t, nm, v in _series_rows(path):
        d.setdefault(nm, []).append((t, v))
    for lst in d.values():
        lst.sort()
    with _SERIES_HOUR_LOCK:
        _SERIES_HOUR_CACHE[path] = (key, d)
        while len(_SERIES_HOUR_CACHE) > SERIES_HOUR_CACHE_MAX:
            _SERIES_HOUR_CACHE.popitem(last=False)
    return d


def _series_reduce(pts: list, t0: float, w: float) -> list:
    """Per bucket of w s: its lowest and highest reading, in time order -- a
    one-sample spike survives any zoom level."""
    out: list = []
    cur, lo, hi = None, None, None

    def flush():
        if lo is None:
            return
        if lo[0] == hi[0]:
            out.append(lo)
        else:
            out.extend((lo, hi) if lo[0] < hi[0] else (hi, lo))
    for t, v in pts:
        k = int((t - t0) // w)
        if k != cur:
            flush()
            cur, lo, hi = k, (t, v), (t, v)
        else:
            if v < lo[1]:
                lo = (t, v)
            if v > hi[1]:
                hi = (t, v)
    flush()
    return out


def series_range(names, t0: float, t1: float, buckets: int = SERIES_BUCKETS_DEFAULT) -> dict:
    """{name: [[t, v], ...]} between t0 and t1 (epoch s, at most the last
    SERIES_RANGE_KEEP_S), at most ~2 points per bucket: raw readings (memory,
    then disk) when a bucket is shorter than SERIES_ENV_S, else the envelope."""
    now = time.time()
    t1 = min(float(t1), now)
    t0 = max(float(t0), now - SERIES_RANGE_KEEP_S)
    buckets = max(SERIES_BUCKETS_MIN, min(int(buckets), SERIES_BUCKETS_MAX))
    out = {}
    w = (t1 - t0) / buckets if t1 > t0 else 0.0
    for n in names:
        if n not in _SERIES or w <= 0:
            continue
        if w >= SERIES_ENV_S:
            pts = []
            with _SERIES_LOCK:
                env = _SERIES_ENV[n]
                for k in range(int(t0 // SERIES_ENV_S), int(t1 // SERIES_ENV_S) + 1):
                    e = env.get(k)
                    if e:
                        pts.extend(((e[0], e[1]), (e[2], e[3])) if e[0] <= e[2]
                                   else ((e[2], e[3]), (e[0], e[1])))
            pts = [p for p in pts if t0 <= p[0] <= t1]
        else:
            with _SERIES_LOCK:
                d = _SERIES[n]
                mem_from = d[0][0] if d else now
                mem = [p for p in d if t0 <= p[0] <= t1]
            pts = []
            if t0 < mem_from:
                hours = sorted({_series_path(t0 + k * SECONDS_PER_HOUR)
                                for k in range(int((min(t1, mem_from) - t0) // SECONDS_PER_HOUR) + 1)}
                               | {_series_path(min(t1, mem_from))})
                for path in hours:
                    pts += [p for p in _series_hour(path).get(n, ())
                            if t0 <= p[0] <= t1 and p[0] < mem_from]
            pts += mem
        if len(pts) > 2 * buckets:
            pts = _series_reduce(pts, t0, w)
        out[n] = [[round(t, 3), v] for t, v in pts]
    return {"ok": True, "now": round(now, 3), "from": round(t0, 3), "to": round(t1, 3),
            "bucket_s": w, "keep_s": SERIES_RANGE_KEEP_S, "series": out,
            "vacuum_limit_torr": vacuum_limit()}


def series_compact(now: float | None = None) -> list:
    """Raw hours older than SERIES_RAW_KEEP_H -> per-minute summary rows, then
    deleted. Returns the files it compacted."""
    now = time.time() if now is None else now
    done = []
    if not SERIES_DIR.is_dir():
        return done
    cut = now - SERIES_RAW_KEEP_H * SECONDS_PER_HOUR
    for path in sorted(SERIES_DIR.glob("raw_*.csv")):
        try:
            hour = datetime.datetime.strptime(path.stem[4:], "%Y-%m-%dT%H").timestamp()
        except ValueError:
            continue
        if hour + SECONDS_PER_HOUR > cut:
            continue
        agg: dict = {}
        for t, nm, v in _series_rows(path):
            m = int(t // S_PER_MIN) * S_PER_MIN
            a = agg.get((m, nm))
            agg[(m, nm)] = [1, v, v, v] if a is None else [a[0] + 1, min(a[1], v), max(a[2], v), a[3] + v]
        try:
            out = SERIES_DIR / f"summary_{path.stem[SERIES_STEM_DATE]}.csv"
            new = not out.exists()
            with open(out, "a", encoding="ascii") as fh:
                if new:
                    fh.write("minute,name,n,min,max,mean\n")
                for (m, nm), (k, lo, hi, tot) in sorted(agg.items()):
                    stamp = datetime.datetime.fromtimestamp(m).strftime("%Y-%m-%dT%H:%M")
                    fh.write(f"{stamp},{nm},{k},{lo:.6g},{hi:.6g},{tot / k:.6g}\n")
            path.unlink()
            done.append(path.name)
        except OSError as exc:
            log.warning("series %s not compacted: %s", path.name, exc)
    return done


def _series_flush_loop() -> None:
    last_compact = 0.0
    while not _STOPPING.wait(SERIES_FLUSH_S):
        series_from_wifi()
        series_flush()
        power_flush()
        if time.monotonic() - last_compact >= SERIES_COMPACT_S:
            last_compact = time.monotonic()
            try:
                series_compact()
                power_compact()
            except Exception as exc:
                log.warning("series compaction failed: %s", exc)
    series_flush()
    power_flush()


_SERIES_LAST_LINK: dict = {}
"""(name) -> marker of the reading last recorded"""


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def series_from_wifi() -> None:
    """Record each bridge's newest link readings once: RSSI (rssi<cid>), ESP32
    HTTP answer time (http<cid>), RP2350 PING answer time (rtt<cid>). A failed
    read records nothing -- a gap, never a made-up value."""
    now_wall, now_mono = time.time(), time.monotonic()
    for cid, c in list(CONTROLLERS.items()):
        w = getattr(c, "wifi", None) or {}
        at, v = w.get("at"), w.get("rssi")
        if f"rssi{cid}" in _SERIES and at is not None and at != _SERIES_LAST_LINK.get(f"rssi{cid}"):
            _SERIES_LAST_LINK[f"rssi{cid}"] = at
            if _num(v):
                series_add(f"rssi{cid}", float(v), float(at))
        hist = getattr(c, "_http_hist", None)
        if f"http{cid}" in _SERIES and hist:
            last = _SERIES_LAST_LINK.get(f"http{cid}", 0.0)
            for tm, ms in list(hist):
                if tm > last:
                    _SERIES_LAST_LINK[f"http{cid}"] = tm
                    if _num(ms):
                        series_add(f"http{cid}", round(float(ms), 1), now_wall - (now_mono - tm))
        rp_last, rtt = getattr(c, "rp_last", 0.0), getattr(c, "rp_rtt_ms", None)
        if f"rtt{cid}" in _SERIES and rp_last and rp_last != _SERIES_LAST_LINK.get(f"rtt{cid}"):
            _SERIES_LAST_LINK[f"rtt{cid}"] = rp_last
            if _num(rtt):
                series_add(f"rtt{cid}", round(float(rtt), 1), float(rp_last))


def series_from_ads(r) -> None:
    """Record an ADS read once, however many callers share it."""
    if not isinstance(r, dict) or not r.get("ok") or r is _SERIES_LAST_ADS[0]:
        return
    _SERIES_LAST_ADS[0] = r
    t = time.time()
    if isinstance(r.get("emiss_v"), (int, float)):
        series_add("em_v", float(r["emiss_v"]), t)
    if isinstance(r.get("emiss_i_ma"), (int, float)):
        series_add("em_i", float(r["emiss_i_ma"]), t)
    if isinstance(r.get("focus_v"), (int, float)):
        series_add("fo_v", float(r["focus_v"]), t)


def series_get(names, since: float = 0.0, max_points: int = SERIES_MAX_POINTS_DEFAULT) -> dict:
    """{name: [[t, v], ...]} newer than `since`, each thinned to max_points by
    taking every k-th point (the first load of an hour of 10 Hz data)."""
    out = {}
    with _SERIES_LOCK:
        for n in names:
            if n not in _SERIES:
                continue
            pts = [p for p in _SERIES[n] if p[0] > since]
            if len(pts) > max_points:
                k = -(-len(pts) // max_points)
                pts = pts[::k] + ([pts[-1]] if (len(pts) - 1) % k else [])
            out[n] = [[round(t, 3), v] for t, v in pts]
    return {"ok": True, "now": round(time.time(), 3), "keep_s": SERIES_KEEP_S, "series": out,
            "vacuum_limit_torr": vacuum_limit()}


# ── Incident evidence: full resolution, kept for good ─────────────────────────
# The 2026-11-01 16:59 Spellman over-current could only be pieced together
# from control2's Spellman session log and the client call log: the raw series
# had been compacted to per-minute rows after 6 h, and the heating side was not
# on disk at all. The user: an important incident keeps its evidence at the
# highest resolution, never limited by the 6 h.
#
# An incident (INCIDENT_KINDS, through _safety_record, or a Spellman big arc /
# system fault) opens a capture: INCIDENT_PRE_S before it to INCIDENT_POST_S
# after it. Another incident inside that window joins the same capture (and
# moves its end). When the window has passed, one directory is written under
# logs/incidents/ and nothing ever deletes it:
#   incident.jsonl   the triggering events, one per line
#   series.csv       unix_t,name,value -- every Spellman / vacuum / ADS / GMC
#                    reading as received (no thinning)
#   power.csv        every board-monitor reading: unix_t,controller,channel,
#                    mux,fid,power_state,current_mA,bus_mV,age_ms,source
#   arcs.jsonl, backend.log, client.jsonl   the lines of those logs in the window
INCIDENT_DIR = LOG_DIR / "incidents"
"""Directory the incident captures are written under; nothing deletes them."""
INCIDENT_PRE_S = 900.0
"""An incident capture starts this long before the incident.
source: design choice. unit: s."""
INCIDENT_POST_S = 120.0
"""An incident capture ends this long after the incident.
source: design choice. unit: s."""
INCIDENT_MAX_S = 1800.0
"""A run of incidents is cut into captures this long.
source: design choice. unit: s."""
# Only the big ones (the user, 2026-11-02: "只记大事故") -- what needs a person:
# a LATCHED HV-guard trip (stuck grid switch, Spellman over-current, vacuum;
# not the arcs / system faults that recover by themselves), a stray-closed
# switch that could not be opened, and hot filaments the safety fallback could
# not walk back. Everything else is in the week of raw data anyway.
INCIDENT_KINDS = frozenset({"hv_guard_tripped", "grid_stray_closed", "fallback_error",
                            "fallback_unreachable", "spellman_over_current", "vacuum_sleep"})
"""Safety event kinds that open an incident capture (the big ones, user 2026-11-02)."""


def incident_is_major(kind: str, event: dict | None) -> bool:
    ev = event or {}
    if kind not in INCIDENT_KINDS:
        return False
    if kind == "hv_guard_tripped":
        return not ev.get("auto_recover")
    if kind == "grid_stray_closed":
        return not ev.get("opened")
    return True
POWER_RING_S = INCIDENT_PRE_S + INCIDENT_POST_S + 60.0
"""Board readings are kept in memory this long for incident captures.
source: INCIDENT_PRE_S + INCIDENT_POST_S + 60 s margin. unit: s."""
_POWER_RING_LOCK = threading.Lock()
"""Guards the power ring."""
_POWER_RING: collections.deque = collections.deque()
"""(unix_t, cid, source, packed boards)"""
_POWER_PENDING: list = []
"""the same, not yet on disk (see power_flush)"""
# One board = 10 bytes (15 min of 2 controllers at 4 Hz is ~5 MB, not ~60 MB of
# tuples): channel, mux, power_state, current_mA, bus_mV, age_ms; an absent value
# is its sentinel and comes back as None, never 0.
_POWER_REC = struct.Struct("<BBbhHH")
"""Packed record of one board reading: channel, mux, power_state, current_mA,
bus_mV, age_ms. source: struct format of the power ring. unit: 9 bytes per board
(struct.calcsize), not the 10 the comment above says."""
_PR_NONE_PS = -128
"""Power-state value that stands for 'no reading' in a packed record. unit: power state."""
_PR_NONE_MA = -32768
"""Current value that stands for 'no reading' in a packed record. unit: mA."""
_PR_NONE_U16 = 0xFFFF
"""u16 value that stands for 'no reading' in a packed record. unit: counts."""
_INCIDENT_LOCK = threading.Lock()
"""Guards the open incident capture."""
_INCIDENT_OPEN: dict = {}
"""the capture still collecting: start, end, events"""
_INCIDENT_WAKE = threading.Event()
"""Wakes the incident writer."""


def power_ring_add(cid: int, boards: dict, source, t: float | None = None) -> None:
    """One board-monitor reading (all boards of one controller) into the ring."""
    t = time.time() if t is None else t

    def val(v, none, lo, hi):
        return none if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi else v
    packed = b"".join(
        _POWER_REC.pack(int(k[0]) & BYTE_MASK, int(k[1]) & BYTE_MASK,
                        val(b.get("power_state"), _PR_NONE_PS, _PR_NONE_PS + 1, -_PR_NONE_PS - 1),
                        val(b.get("current_mA"), _PR_NONE_MA, _PR_NONE_MA + 1, -_PR_NONE_MA - 1),
                        val(b.get("bus_mV"), _PR_NONE_U16, 0, _PR_NONE_U16 - 1),
                        val(b.get("age_ms"), _PR_NONE_U16, 0, _PR_NONE_U16 - 1))
        for k, b in sorted(boards.items()) if b.get("present"))
    with _POWER_RING_LOCK:
        _POWER_RING.append((t, int(cid), source, packed))
        _POWER_PENDING.append((t, int(cid), source, packed))
        while _POWER_RING and t - _POWER_RING[0][0] > POWER_RING_S:
            _POWER_RING.popleft()


POWER_CSV_HEADER = "unix_t,controller,channel,mux,fid,power_state,current_mA,bus_mV,age_ms,source\n"
"""Header line of an hourly power CSV."""


def _power_lines(readings):
    """CSV lines of packed board-monitor readings. An absent value is an empty
    field, never 0."""
    blank = lambda v: "" if v is None else v   # noqa: E731
    fids: dict = {}
    for t, cid, src, packed in readings:
        for ch, mux, ps, ma, mv, age in _POWER_REC.iter_unpack(packed):
            key = (cid, ch, mux)
            if key not in fids:
                try:
                    fids[key] = MAPPING.filament_for_board(cid - 1, ch, mux)
                except Exception as exc:
                    note_failure("_power_lines: MAPPING.filament_for_board", exc)
                    fids[key] = None
            yield (f"{t:.3f},{cid},{ch},{mux},{blank(fids[key])},{'' if ps == _PR_NONE_PS else ps},"
                   f"{'' if ma == _PR_NONE_MA else ma},{'' if mv == _PR_NONE_U16 else mv},"
                   f"{'' if age == _PR_NONE_U16 else age},{src or ''}\n")


# Every board-monitor reading also goes to disk, like the series (the user,
# 2026-11-02: every measurement at full resolution): one CSV per hour in
# logs/power/, gzipped once the hour is over (~10x smaller), deleted after
# POWER_KEEP_H. Incident captures keep their own copy for good.
POWER_DIR = LOG_DIR / "power"
"""Directory of the hourly power CSV files."""
POWER_KEEP_H = float(os.environ.get("CT_POWER_KEEP_HOURS", str(7 * 24)))
"""Hours of power files kept before they are deleted; CT_POWER_KEEP_HOURS overrides.
source: user 2026-11-02 (a week of full-resolution data). unit: h."""


def _power_path(t: float) -> Path:
    return POWER_DIR / f"power_{datetime.datetime.fromtimestamp(t).strftime('%Y-%m-%dT%H')}.csv"


def power_flush() -> int:
    with _POWER_RING_LOCK:
        todo, _POWER_PENDING[:] = list(_POWER_PENDING), []
    if not todo:
        return 0
    try:
        POWER_DIR.mkdir(parents=True, exist_ok=True)
        by_file: dict = {}
        for r in todo:
            by_file.setdefault(_power_path(r[0]), []).append(r)
        for path, rs in by_file.items():
            new = not path.exists()
            with open(path, "a", encoding="ascii") as fh:
                if new:
                    fh.write(POWER_CSV_HEADER)
                fh.writelines(_power_lines(rs))
    except OSError as exc:
        log.warning("power readings not written (%s)", exc)
    return len(todo)


def power_compact(now: float | None = None) -> dict:
    """Finished hours -> .csv.gz; files older than POWER_KEEP_H deleted."""
    now = time.time() if now is None else now
    done = {"gzipped": [], "deleted": []}
    if not POWER_DIR.is_dir():
        return done
    for path in sorted(POWER_DIR.glob("power_*.csv*")):
        try:
            hour = datetime.datetime.strptime(path.name[POWER_NAME_HOUR], "%Y-%m-%dT%H").timestamp()
        except ValueError:
            continue
        try:
            if hour + SECONDS_PER_HOUR < now - POWER_KEEP_H * SECONDS_PER_HOUR:
                path.unlink()
                done["deleted"].append(path.name)
            elif path.suffix == ".csv" and hour + SECONDS_PER_HOUR + S_PER_MIN < now:
                gz = path.with_suffix(".csv.gz")
                with open(path, "rb") as src, gzip.open(gz, "wb", compresslevel=GZIP_LEVEL) as dst:
                    shutil.copyfileobj(src, dst)
                path.unlink()
                done["gzipped"].append(gz.name)
        except OSError as exc:
            log.warning("power file %s not compacted: %s", path.name, exc)
    return done


def incident_note(kind: str, event: dict | None = None, t: float | None = None) -> bool:
    """An incident happened: open (or extend) the evidence capture. True if it
    is a big one (incident_is_major) -- only those are kept."""
    if not incident_is_major(kind, event):
        return False
    t = time.time() if t is None else t
    with _INCIDENT_LOCK:
        cap = _INCIDENT_OPEN
        if cap and t - cap["start"] < INCIDENT_MAX_S:
            cap["end"] = max(cap["end"], t + INCIDENT_POST_S)
        else:
            if cap:                         # too long: close it now, start a new one
                cap["end"] = min(cap["end"], t)
                _INCIDENT_DONE.append(dict(cap))
            cap.clear()
            cap.update(start=t - INCIDENT_PRE_S, first=t, end=t + INCIDENT_POST_S, events=[])
        cap["events"].append({**(event or {}), "kind": kind, "unix_t": round(t, 3)})
    _INCIDENT_WAKE.set()
    log.warning("incident %s: evidence from %s to %s will be kept in %s", kind,
                datetime.datetime.fromtimestamp(t - INCIDENT_PRE_S).strftime("%H:%M:%S"),
                datetime.datetime.fromtimestamp(_INCIDENT_OPEN["end"]).strftime("%H:%M:%S"),
                INCIDENT_DIR)
    return True


_INCIDENT_DONE: list = []
"""captures whose window has passed, to write"""


def _lines_in_window(paths, start: float, end: float, stamp):
    """Lines of these text files whose time (stamp(line) -> unix t or None) is
    in [start, end]. A line with no time of its own (a traceback) goes with the
    line before it."""
    for path in paths:
        try:
            if path.stat().st_mtime < start:
                continue
            fh = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            keep = False
            for line in fh:
                t = stamp(line)
                if t is not None:
                    if t > end:
                        break
                    keep = t >= start
                if keep:
                    yield line


def _stamp_backend(line: str):
    try:
        return datetime.datetime.strptime(line[:LOG_STAMP_CHARS], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


def _stamp_json(key: str):
    probe = f'"{key}": "'

    def stamp(line: str):
        i = line.find(probe)
        if i < 0:
            return None
        try:
            return datetime.datetime.fromisoformat(line[i + len(probe): i + len(probe) + ISO_STAMP_CHARS].split('"')[0]).timestamp()
        except ValueError:
            return None
    return stamp


def incident_write(cap: dict) -> Path | None:
    """Write one capture's directory. Every part is tried on its own: a log
    that cannot be read never costs the series."""
    start, end = cap["start"], cap["end"]
    first = cap.get("first", start + INCIDENT_PRE_S)
    kinds = sorted({e["kind"] for e in cap["events"]})
    name = datetime.datetime.fromtimestamp(first).strftime("%Y-%m-%dT%H%M%S") + "_" + "+".join(kinds)[:INCIDENT_KINDS_NAME_CHARS]
    out = INCIDENT_DIR / name
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.error("incident evidence NOT kept (%s): %s", out, exc)
        return None

    def part(fname, write):
        try:
            with open(out / fname, "w", encoding="utf-8", newline="") as fh:
                write(fh)
        except Exception as exc:
            log.warning("incident %s: %s not written: %s", name, fname, exc)

    def w_events(fh):
        for e in cap["events"]:
            fh.write(json.dumps(e, default=str) + "\n")

    def w_series(fh):
        with _SERIES_LOCK:
            rows = sorted((t, n, v) for n, d in _SERIES.items() for t, v in d if start <= t <= end)
        fh.write("unix_t,name,value\n")
        fh.writelines(f"{t:.3f},{n},{v:.6g}\n" for t, n, v in rows)

    def w_power(fh):
        with _POWER_RING_LOCK:
            ring = [r for r in _POWER_RING if start <= r[0] <= end]
        fh.write(POWER_CSV_HEADER)
        fh.writelines(_power_lines(ring))

    def w_lines(paths, stamp):
        return lambda fh: fh.writelines(_lines_in_window(paths, start, end, stamp))

    by_age = lambda ps: sorted(ps, key=lambda p: p.stat().st_mtime)   # noqa: E731
    part("incident.jsonl", w_events)
    part("series.csv", w_series)
    part("power.csv", w_power)
    part("arcs.jsonl", w_lines([ARC_LOG_PATH], _stamp_json("at")))
    part("backend.log", w_lines(by_age(LOG_DIR.glob("backend.log*")), _stamp_backend))
    part("client.jsonl", w_lines(by_age(CLIENT_LOG_DIR.glob("ct_client_*.jsonl")), _stamp_json("t")))
    log.warning("incident evidence kept: %s (%s .. %s)", out,
                datetime.datetime.fromtimestamp(start).strftime("%H:%M:%S"),
                datetime.datetime.fromtimestamp(end).strftime("%H:%M:%S"))
    return out


def incident_flush(now: float | None = None, force: bool = False) -> list:
    """Write every capture whose window has passed (all of them with force:
    shutdown). Returns the directories written."""
    now = time.time() if now is None else now
    with _INCIDENT_LOCK:
        if _INCIDENT_OPEN and (force or now >= _INCIDENT_OPEN["end"]):
            _INCIDENT_DONE.append(dict(_INCIDENT_OPEN))
            _INCIDENT_OPEN.clear()
        todo, _INCIDENT_DONE[:] = list(_INCIDENT_DONE), []
    series_flush()
    return [p for p in (incident_write(c) for c in todo) if p]


def _incident_loop() -> None:
    while not _STOPPING.is_set():
        _INCIDENT_WAKE.wait(INCIDENT_POLL_S)
        _INCIDENT_WAKE.clear()
        try:
            incident_flush()
        except Exception as exc:
            log.exception("incident evidence writer failed: %s", exc)
    incident_flush(force=True)


INCIDENT_HOOK[0] = incident_note


# ── Spellman HV supply + vacuum, READ-ONLY (control2's spellman_backend) ──────
# spellman_control_v6/spellman_backend.py on control2 (WebSocket :8770) polls
# the Spellman itself (~1.3 s: GetStatus, GetkVMonitor, GetmAMonitor) and the
# Lesker gauge through raspberrypi5:8769 (pressure_point, 2 s), and BROADCASTS
# all of it to every client. This only listens: nothing is ever sent to it --
# other programs drive that supply (the user, 2026-10-27).
# CT_SPELLMAN_WS names it. Unset: on control2 itself (this backend then cannot
# be on 8770 -- the Spellman backend has it) the local one is tried first,
# then control2 over the LAN.
SPELLMAN_WS_URL = os.environ.get("CT_SPELLMAN_WS", "ws://control2:8770")
"""WebSocket URL of the Spellman backend this one listens to (CT_SPELLMAN_WS overrides)."""
SPELLMAN_WS_CANDIDATES = ([os.environ["CT_SPELLMAN_WS"]] if os.environ.get("CT_SPELLMAN_WS") else
                          (["ws://127.0.0.1:8770"] if os.environ.get("CT_GUI_PORT", "8770") != "8770" else [])
                          + ["ws://control2:8770"])
"""WebSocket URLs tried in order to reach the Spellman backend."""
SPELLMAN_RECONNECT_S = 5.0
"""Wait before a relay WebSocket reconnects.
source: design choice. unit: s."""
SPELLMAN_STALE_S = 10.0
"""A Spellman or vacuum reading older than this counts as no reading.
source: design choice (~5 gauge readings). unit: s."""
VACUUM_LIMIT_DEFAULT_TORR = float(os.environ.get("CT_VACUUM_LIMIT_TORR", "2.5e-5"))
"""Default vacuum limit; over it all heating goes to SLEEP. CT_VACUUM_LIMIT_TORR overrides.
source: design choice (default of CT_VACUUM_LIMIT_TORR). unit: Torr."""
VACUUM_LIMIT_RANGE = (1e-9, 1e-2)
"""Accepted range of the vacuum limit; anything outside is a typo, refused.
source: design choice. unit: Torr."""
VACUUM_STATE_PATH = STATE_DIR / "vacuum.json"
"""File of the saved vacuum limit."""


def _vacuum_limit_load() -> float:
    """The limit set from the GUI / API survives a restart; else the default."""
    try:
        v = float(json.loads(VACUUM_STATE_PATH.read_text(encoding="utf-8")).get("limit_torr"))
        if VACUUM_LIMIT_RANGE[0] <= v <= VACUUM_LIMIT_RANGE[1]:
            return v
    except FileNotFoundError:
        pass                              # never set from the GUI: the default
    except Exception as exc:
        note_failure(f"vacuum limit: {VACUUM_STATE_PATH.name} unreadable, default used", exc)
    return VACUUM_LIMIT_DEFAULT_TORR


_VAC_CFG = {"limit": _vacuum_limit_load()}
"""The vacuum limit now in force: {'limit': Torr}."""


def vacuum_limit() -> float:
    return _VAC_CFG["limit"]


def vacuum_set_limit(value, who: str = "?") -> dict:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"limit_torr must be a number in Torr, got {value!r}"}
    lo, hi = VACUUM_LIMIT_RANGE
    if not (lo <= v <= hi):
        return {"ok": False, "error": f"limit_torr {v:.2e} out of range {lo:.0e}..{hi:.0e} Torr -- nothing changed"}
    old = _VAC_CFG["limit"]
    _VAC_CFG["limit"] = v
    try:
        STATE_DIR.mkdir(exist_ok=True)
        VACUUM_STATE_PATH.write_text(json.dumps({"limit_torr": v, "set_by": who,
                                                 "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}), encoding="utf-8")
        saved = True
    except OSError as exc:
        saved = False
        log.warning("vacuum limit not saved (%s) -- it holds until the backend restarts", exc)
    log.warning("vacuum limit %.2e -> %.2e Torr (by %s)", old, v, who)
    return {"ok": True, "limit_torr": v, "was": old, "saved": saved}
VACUUM_INTERLOCK = os.environ.get("CT_VACUUM_INTERLOCK", "1") != "0"
"""True when the vacuum interlock is active (CT_VACUUM_INTERLOCK=0 turns it off)."""
VACUUM_TRIP_READINGS = 2
"""consecutive fresh readings over the limit -> trip"""
# No reading at all for this long trips the same way (the user, 2026-11-11:
# a gauge that vanished must not leave HV and heating on; "丢数据就立刻保护"
# unless debug mode is on). 10 s = the reading counts as missing at all
# (SPELLMAN_STALE_S, ~5 gauge readings). Counted from the last reading, or
# from start-up. Debug mode (or the old timed bypass) holds it.
VACUUM_MISSING_TRIP_S = float(os.environ.get("CT_VACUUM_MISSING_TRIP_S", "10"))
"""No vacuum reading for this long trips the interlock; CT_VACUUM_MISSING_TRIP_S overrides.
source: user 2026-11-11 (a vanished gauge must not leave HV and heating on).
unit: s."""
_VAC_T0 = time.monotonic()
"""Monotonic start time, the reference when no reading ever arrived. unit: s."""
# DEBUG: while the gauge relay is down for work (2026-10-30, raspberrypi5 being
# debugged), a person may let "no reading" pass for a while -- from the GUI or
# POST /api/vacuum {"bypass_missing_s": s}, no restart. Never a reading OVER the
# limit: only the missing one. Ends by itself; 0 ends it now. Not saved.
VACUUM_BYPASS_MAX_S = 4 * 3600.0
"""Longest a 'no reading' bypass may last.
source: design choice (2026-10-30 gauge relay debugging). unit: s."""
_VAC_BYPASS: dict = {"until": None, "by": None}
"""The timed bypass of the 'no reading' trip: {'until', 'by'}."""


def vacuum_bypass_left() -> float | None:
    """Seconds the missing-reading bypass still runs, or None."""
    u = _VAC_BYPASS["until"]
    if u is None:
        return None
    left = u - time.monotonic()
    if left <= 0:
        _VAC_BYPASS.update(until=None)
        log.warning("vacuum debug bypass ended (time up) -- no reading refuses again")
        return None
    return left


VACUUM_DEBUG_PATH = STATE_DIR / "vacuum_debug.json"
"""Vacuum debug mode (the user, 2026-11-11: a checkbox in the GUI). On: a
MISSING reading is ignored -- no refusal, no trip. Off: no reading for
VACUUM_MISSING_TRIP_S trips at once, like over-pressure. A reading over the
limit trips either way. Saved: a restart keeps what a person chose."""


def _vacuum_debug_load() -> dict | None:
    try:
        v = json.loads(VACUUM_DEBUG_PATH.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) and v.get("on") else None
    except (OSError, ValueError):
        return None


_VAC_DEBUG = [_vacuum_debug_load()]
"""[bool] vacuum debug mode: holds the 'no reading' trip."""


def vacuum_set_debug(on, who: str) -> dict:
    on = bool(on)
    _VAC_DEBUG[0] = ({"on": True, "by": who,
                      "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
                     if on else None)
    try:
        VACUUM_DEBUG_PATH.parent.mkdir(parents=True, exist_ok=True)
        VACUUM_DEBUG_PATH.write_text(json.dumps(_VAC_DEBUG[0] or {}), encoding="utf-8")
        saved = True
    except OSError as exc:
        saved = False
        log.warning("vacuum debug mode not saved (%s)", exc)
    log.warning("vacuum debug mode %s by %s%s", "ON" if on else "OFF", who,
                ": a missing reading is ignored (no refusal, no trip)" if on
                else ": a missing reading trips at once")
    return {"ok": True, "debug": on, "saved": saved}


def vacuum_set_bypass(seconds, who: str) -> dict:
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return {"ok": False, "error": "bypass_missing_s must be a number of seconds"}
    if not 0 <= s <= VACUUM_BYPASS_MAX_S:
        return {"ok": False, "error": f"bypass_missing_s must be 0..{VACUUM_BYPASS_MAX_S:.0f}"}
    if s == 0:
        _VAC_BYPASS.update(until=None, by=None)
        log.warning("vacuum debug bypass ended by %s", who)
    else:
        _VAC_BYPASS.update(until=time.monotonic() + s, by=who)
        log.warning("vacuum debug bypass ON for %.0f s by %s: no reading no longer refuses "
                    "HV ON / ACTIVE / VOLTAGE (a reading over the limit still does)", s, who)
    return {"ok": True, "bypass_missing_s": vacuum_bypass_left(), "by": _VAC_BYPASS["by"]}

_SPELL_LOCK = threading.Lock()
"""Guards _SPELL."""
_SPELL: dict = {"connected": False, "error": None, "last_msg": None,
                "kv": None, "kv_at": None, "ma": None, "ma_at": None,
                "status_bits": None, "status_at": None,
                "pressure_torr": None, "pressure_at": None, "pressure_raw": None,
                "lesker": None,
                # Where the current pressure came from: "gauge" = the Lesker
                # gauge's own WebSocket on raspberrypi5:8769 (read directly),
                # "spellman" = spellman_backend's relay of that same gauge.
                "pressure_src": None,
                "lesker_ws_at": None, "lesker_ws_connected": False,
                "lesker_ws_error": None, "lesker_ws_status": None,
                # GMC-300S Geiger counter: its own WebSocket on raspberrypi5:8771
                # (combined_backend's GMCBackend, 2026-10-30) -- cpm_update every
                # ~1 s. spellman_backend's gmc_point (counter on a control2 COM
                # port) is read too, should it ever come from there.
                "gmc_cpm": None, "gmc_usvh": None, "gmc_delta_cpm": None, "gmc_at": None,
                "gmc": None, "gmc_connected": False, "gmc_error": None}
"""Latest Spellman and vacuum readings and connection state."""
_SPELL_MA_HIST: list = []
"""(monotonic, mA) of the last ~10 min, for the tail check"""
_VAC_OVER = {"n": 0, "last_at": None,   # consecutive NEW readings over the limit
             "slept": False}             # heating already put to SLEEP for this excursion
"""Over-limit bookkeeping: consecutive new readings over the limit, whether SLEEP was sent."""


def _spellman_number(v):
    """spellman_response data: a number, or [] when its parse failed. Never a
    made-up 0 for the [] case."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, list) and len(v) == 1 and isinstance(v[0], (int, float)):
        return float(v[0])
    return None


def _spellman_on_message(m: dict, now: float) -> None:
    t = m.get("type")
    with _SPELL_LOCK:
        _SPELL["last_msg"] = now
        if t == "spellman_response":
            cmd, data = m.get("cmd"), m.get("data")
            if cmd == "GetkVMonitor":
                v = _spellman_number(data)
                if v is not None:
                    _SPELL["kv"], _SPELL["kv_at"] = v, now
                    series_add("sp_kv", v)
            elif cmd == "GetmAMonitor":
                v = _spellman_number(data)
                if v is not None:
                    _SPELL["ma"], _SPELL["ma_at"] = v, now
                    _SPELL_MA_HIST.append((now, v))
                    del _SPELL_MA_HIST[:-SPELLMAN_MA_HISTORY_KEEP]
                    series_add("sp_ma", v)
            elif cmd == "GetStatus" and isinstance(data, list) and data:
                _SPELL["status_bits"], _SPELL["status_at"] = list(data), now
                series_add("sp_st", float(sum(1 << k for k, b in enumerate(data) if b)))
        elif t == "conditioning_point" and isinstance(m.get("data"), dict):
            d = m["data"]
            if isinstance(d.get("measured_kv"), (int, float)):
                _SPELL["kv"], _SPELL["kv_at"] = float(d["measured_kv"]), now
                series_add("sp_kv", float(d["measured_kv"]))
            if isinstance(d.get("measured_mA"), (int, float)):
                _SPELL["ma"], _SPELL["ma_at"] = float(d["measured_mA"]), now
                _SPELL_MA_HIST.append((now, float(d["measured_mA"])))
                del _SPELL_MA_HIST[:-SPELLMAN_MA_HISTORY_KEEP]
                series_add("sp_ma", float(d["measured_mA"]))
        elif t == "pressure_point" and isinstance(m.get("data"), dict):
            p = m["data"].get("pressure_torr")
            # The relay of the gauge this backend also reads directly: taken
            # only while the direct feed is silent, else every reading would
            # count twice towards VACUUM_TRIP_READINGS.
            direct = _SPELL["lesker_ws_at"]
            if direct is not None and now - direct <= SPELLMAN_STALE_S:
                p = None
            if isinstance(p, (int, float)) and not isinstance(p, bool):
                _SPELL["pressure_src"] = "spellman"
                _SPELL["pressure_torr"], _SPELL["pressure_at"] = float(p), now
                _SPELL["pressure_raw"] = m["data"].get("raw")
                series_add("vac", float(p))
        elif t == "lesker_status":
            _SPELL["lesker"] = m.get("data")
        elif t == "gmc_point" and isinstance(m.get("data"), dict):
            d = m["data"]
            cpm, usvh = d.get("cpm"), d.get("usvh")
            num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)  # noqa: E731
            if num(cpm):
                _SPELL["gmc_cpm"], _SPELL["gmc_at"] = float(cpm), now
                _SPELL["gmc_delta_cpm"] = float(d["delta_cpm"]) if num(d.get("delta_cpm")) else None
                # usvh only alongside its own cpm: never an old dose next to a new count
                _SPELL["gmc_usvh"] = float(usvh) if num(usvh) else None
                series_add("gmc_cpm", float(cpm))
                if num(usvh):
                    series_add("gmc_usvh", float(usvh))
        # spellman_backend's gmc_status is NOT taken: it describes a counter on
        # a control2 COM port that is not there (connected: false, COM4) and
        # would overwrite the Pi counter's real state.
    _spellman_watch_feed(m, now)


def _spellman_watch_feed(m: dict, now: float) -> None:
    """Every reading to the arc / over-current watch, outside _SPELL_LOCK."""
    t, evs = m.get("type"), []
    if t == "spellman_response":
        cmd, data = m.get("cmd"), m.get("data")
        v = _spellman_number(data)
        if cmd == "GetkVMonitor" and v is not None:
            evs = _SPELL_WATCH.feed_kv(now, v)
        elif cmd == "GetmAMonitor" and v is not None:
            evs = _SPELL_WATCH.feed_ma(now, v, _hv_guard_quiet(now))
        elif cmd == "GetStatus" and isinstance(data, list):
            evs = _SPELL_WATCH.feed_status(now, data)
    elif t == "conditioning_point" and isinstance(m.get("data"), dict):
        d = m["data"]
        if d.get("arc"):
            evs += _SPELL_WATCH.feed_arc_flag(now)
        if isinstance(d.get("measured_kv"), (int, float)):
            evs += _SPELL_WATCH.feed_kv(now, float(d["measured_kv"]))
        if isinstance(d.get("measured_mA"), (int, float)):
            evs += _SPELL_WATCH.feed_ma(now, float(d["measured_mA"]), _hv_guard_quiet(now))
    if evs:
        _spellman_events(evs, now)
    if (_HV_GUARD["tripped"] or {}).get("auto_recover"):
        _HVG_WAKE.set()             # waiting to come back: judge every reading, not once a second


def _spellman_loop() -> None:
    try:
        from websockets.sync.client import connect as ws_connect
    except ImportError:
        with _SPELL_LOCK:
            _SPELL["error"] = "the websockets package is not installed (pip install websockets) -- no Spellman / vacuum readings"
        log.warning("Spellman/vacuum reader off: %s", _SPELL["error"])
        return
    global SPELLMAN_WS_URL
    k = 0
    while not _STOPPING.is_set():
        url = SPELLMAN_WS_CANDIDATES[k % len(SPELLMAN_WS_CANDIDATES)]
        k += 1
        try:
            with ws_connect(url, open_timeout=WS_OPEN_TIMEOUT_S, close_timeout=1, max_size=None) as ws:
                SPELLMAN_WS_URL = url            # what the snapshots report as the source
                k = SPELLMAN_WS_CANDIDATES.index(url)   # stay on the one that answered
                with _SPELL_LOCK:
                    _SPELL["connected"], _SPELL["error"] = True, None
                log.info("Spellman/vacuum reader connected to %s (read-only)", url)
                while not _STOPPING.is_set():
                    try:
                        raw = ws.recv(timeout=SPELLMAN_STALE_S)
                    except TimeoutError:
                        continue          # silence: the readings go stale on their own
                    try:
                        m = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(m, dict):
                        _spellman_on_message(m, time.monotonic())
        except Exception as exc:
            with _SPELL_LOCK:
                was = _SPELL["connected"]
                _SPELL["connected"], _SPELL["error"] = False, f"{url}: {type(exc).__name__}: {exc}"
            if was:
                log.warning("Spellman/vacuum reader lost %s: %s", url, exc)
        if k % len(SPELLMAN_WS_CANDIDATES) == 0:   # every candidate tried: wait before the next round
            _STOPPING.wait(SPELLMAN_RECONNECT_S)


def _age(at, now):
    return None if at is None else round(now - at, 1)


def hv_supply_snapshot() -> dict:
    now = time.monotonic()
    with _SPELL_LOCK:
        s = dict(_SPELL)
    fresh = lambda at: at is not None and now - at <= SPELLMAN_STALE_S
    return {"ok": True, "source": SPELLMAN_WS_URL, "read_only": True,
            "connected": s["connected"], "error": s["error"],
            "kv": s["kv"] if fresh(s["kv_at"]) else None, "kv_age_s": _age(s["kv_at"], now),
            "ma": s["ma"] if fresh(s["ma_at"]) else None, "ma_age_s": _age(s["ma_at"], now),
            "status_bits": s["status_bits"] if fresh(s["status_at"]) else None,
            "status_age_s": _age(s["status_at"], now)}


GMC_WS_URL = os.environ.get("CT_GMC_WS", "ws://raspberrypi5:8771")
"""WebSocket URL of the GMC radiation counter relay (CT_GMC_WS overrides)."""


def _gmc_on_message(m: dict, now: float) -> None:
    """combined_backend's GMCBackend: {"type": "cpm_update", "cpm", "usvh",
    "factor", "version", "timestamp"} / {"type": "status", "data": "..."}."""
    t = m.get("type")
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)  # noqa: E731
    with _SPELL_LOCK:
        if t == "cpm_update" and num(m.get("cpm")):
            cpm, usvh = float(m["cpm"]), m.get("usvh")
            prev = _SPELL["gmc_cpm"] if _SPELL["gmc_at"] is not None else None
            _SPELL["gmc_delta_cpm"] = None if prev is None else cpm - prev
            _SPELL["gmc_cpm"], _SPELL["gmc_at"] = cpm, now
            _SPELL["gmc_usvh"] = float(usvh) if num(usvh) else None
            _SPELL["gmc"] = {**(_SPELL["gmc"] or {}), "connected": True,
                             "version": m.get("version"), "factor": m.get("factor")}
        elif t == "status":
            st = str(m.get("data") or "")
            _SPELL["gmc"] = {**(_SPELL["gmc"] or {}), "status": st,
                             "connected": st.startswith("Connected")}
    if t == "cpm_update" and num(m.get("cpm")):
        series_add("gmc_cpm", float(m["cpm"]))
        if num(m.get("usvh")):
            series_add("gmc_usvh", float(m["usvh"]))


def _gmc_loop() -> None:
    """Read-only: never sends (no connect_port / set_factor) -- the counter is
    combined_backend's."""
    try:
        from websockets.sync.client import connect as ws_connect
    except ImportError:
        return
    while not _STOPPING.is_set():
        try:
            with ws_connect(GMC_WS_URL, open_timeout=WS_OPEN_TIMEOUT_S, close_timeout=1, max_size=None) as ws:
                with _SPELL_LOCK:
                    _SPELL["gmc_connected"], _SPELL["gmc_error"] = True, None
                log.info("Geiger counter reader connected to %s (read-only)", GMC_WS_URL)
                while not _STOPPING.is_set():
                    try:
                        raw = ws.recv(timeout=SPELLMAN_STALE_S)
                    except TimeoutError:
                        continue
                    try:
                        m = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(m, dict):
                        _gmc_on_message(m, time.monotonic())
        except Exception as exc:
            with _SPELL_LOCK:
                was = _SPELL["gmc_connected"]
                _SPELL["gmc_connected"] = False
                _SPELL["gmc_error"] = f"{GMC_WS_URL}: {type(exc).__name__}: {exc}"
            if was:
                log.warning("Geiger counter reader lost %s: %s", GMC_WS_URL, exc)
        _STOPPING.wait(SPELLMAN_RECONNECT_S)


LESKER_WS_URL = os.environ.get("CT_LESKER_WS", "ws://raspberrypi5:8769")
"""── Lesker vacuum gauge, READ-ONLY, straight from its own WebSocket ──────────
raspberrypi5:8769 broadcasts {"type": "pressure_update", "pressure_torr",
"is_range", "timestamp"} about once a second to every client, with nothing
sent to it (measured 2026-11-23). It is the gauge's source: spellman_backend
only relays it, so reading through that alone made the vacuum interlock
depend on a program it does not need -- 2026-11-23 spellman_backend stopped
(with the VS Code it ran in) and this backend had no vacuum while every page
reading the Pi still did. Never sends (no connect_port): the gauge's port is
the Pi backend's business."""


def _lesker_on_message(m: dict, now: float) -> None:
    t = m.get("type")
    with _SPELL_LOCK:
        if t == "pressure_update":
            p = m.get("pressure_torr")
            _SPELL["lesker_ws_at"] = now
            if m.get("is_range"):
                # over range: no number, which the interlock treats as no reading
                _SPELL["pressure_raw"] = str(m.get("raw") or "VAC=RANGE")
                return
            if not isinstance(p, (int, float)) or isinstance(p, bool):
                return
            _SPELL["pressure_torr"], _SPELL["pressure_at"] = float(p), now
            _SPELL["pressure_raw"] = str(m.get("raw") or f"VAC={p}")
            _SPELL["pressure_src"] = "gauge"
        elif t in ("status", "error"):
            _SPELL["lesker_ws_status"] = str(m.get("data") or "")
            return
        else:
            return
    series_add("vac", float(p))


def _lesker_loop() -> None:
    try:
        from websockets.sync.client import connect as ws_connect
    except ImportError:
        return
    while not _STOPPING.is_set():
        try:
            with ws_connect(LESKER_WS_URL, open_timeout=WS_OPEN_TIMEOUT_S, close_timeout=1, max_size=None) as ws:
                with _SPELL_LOCK:
                    _SPELL["lesker_ws_connected"], _SPELL["lesker_ws_error"] = True, None
                log.info("vacuum gauge reader connected to %s (read-only)", LESKER_WS_URL)
                while not _STOPPING.is_set():
                    try:
                        raw = ws.recv(timeout=SPELLMAN_STALE_S)
                    except TimeoutError:
                        continue
                    try:
                        m = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(m, dict):
                        _lesker_on_message(m, time.monotonic())
        except Exception as exc:
            with _SPELL_LOCK:
                was = _SPELL["lesker_ws_connected"]
                _SPELL["lesker_ws_connected"] = False
                _SPELL["lesker_ws_error"] = f"{LESKER_WS_URL}: {type(exc).__name__}: {exc}"
            if was:
                log.warning("vacuum gauge reader lost %s: %s", LESKER_WS_URL, exc)
        _STOPPING.wait(SPELLMAN_RECONNECT_S)


def radiation_snapshot() -> dict:
    """The Geiger counter (GMC-300S on control2), read-only. cpm / usvh are
    None -- never a stale number -- once no reading came for SPELLMAN_STALE_S."""
    now = time.monotonic()
    with _SPELL_LOCK:
        cpm, usvh, dcpm, at, st, conn, err = (_SPELL["gmc_cpm"], _SPELL["gmc_usvh"],
                                              _SPELL["gmc_delta_cpm"], _SPELL["gmc_at"],
                                              _SPELL["gmc"], _SPELL["gmc_connected"],
                                              _SPELL["gmc_error"])
    fresh = at is not None and now - at <= SPELLMAN_STALE_S
    return {"ok": True, "source": GMC_WS_URL, "connected": conn, "error": err,
            "counter": st, "cpm": cpm if fresh else None, "usvh": usvh if fresh else None,
            "delta_cpm": dcpm if fresh else None, "age_s": _age(at, now)}


def vacuum_snapshot() -> dict:
    now = time.monotonic()
    with _SPELL_LOCK:
        p, at, raw, les, conn, err = (_SPELL["pressure_torr"], _SPELL["pressure_at"], _SPELL["pressure_raw"],
                                      _SPELL["lesker"], _SPELL["connected"], _SPELL["error"])
        src, g_conn, g_err, g_st = (_SPELL["pressure_src"], _SPELL["lesker_ws_connected"],
                                    _SPELL["lesker_ws_error"], _SPELL["lesker_ws_status"])
    fresh = at is not None and now - at <= SPELLMAN_STALE_S
    # source/connected/error describe the feed the reading comes from: the
    # gauge directly when it delivers, else spellman_backend's relay.
    use_gauge = src == "gauge" or (src is None and g_conn)
    return {"ok": True, "source": LESKER_WS_URL if use_gauge else SPELLMAN_WS_URL,
            "connected": bool(g_conn or conn),
            "error": None if fresh else ("; ".join(e for e in (g_err, err) if e) or None),
            "feeds": {"gauge": {"url": LESKER_WS_URL, "connected": g_conn, "error": g_err,
                                "status": g_st},
                      "spellman": {"url": SPELLMAN_WS_URL, "connected": conn, "error": err}},
            "pressure_torr": p if fresh else None, "age_s": _age(at, now), "raw": raw if fresh else None,
            "limit_torr": vacuum_limit(), "interlock": VACUUM_INTERLOCK,
            "within_limit": (p <= vacuum_limit()) if fresh else None, "lesker": les,
            "bypass_missing_s": vacuum_bypass_left(), "bypass_by": _VAC_BYPASS["by"],
            "debug": bool(_VAC_DEBUG[0]), "debug_by": (_VAC_DEBUG[0] or {}).get("by"),
            "missing_trip_s": VACUUM_MISSING_TRIP_S}


def vacuum_refusal(action: str) -> str | None:
    """Why `action` (HV ON, heating to ACTIVE/VOLTAGE) may not happen now, or
    None. No fresh reading counts as NOT OK: an unknown vacuum is not a good
    one. CT_VACUUM_INTERLOCK=0 turns this off."""
    if _VAC_LATCH[0]:
        return vacuum_heat_refusal(action)
    if not VACUUM_INTERLOCK:
        return None
    v = vacuum_snapshot()
    if v["pressure_torr"] is None and (v["debug"] or v["bypass_missing_s"]):
        return None          # debug bypass: a person let "no reading" pass for now
    if v["pressure_torr"] is None:
        since = "ever" if v["age_s"] is None else "%.0f s" % v["age_s"]
        why = " (%s)" % v["error"] if v["error"] else ""
        return (f"vacuum interlock: no pressure reading for {since} from {SPELLMAN_WS_URL}{why} "
                f"-- refusing {action}. "
                f"Start control2's spellman_backend (it relays the Lesker gauge), or, to "
                f"debug without it, let a missing reading pass for a while: the GUI's "
                f"vacuum 'debug' checkbox / POST /api/vacuum {{\"debug\": true}}")
    if v["pressure_torr"] > vacuum_limit():
        return (f"vacuum interlock: {v['pressure_torr']:.2e} Torr is over the {vacuum_limit():.1e} "
                f"Torr limit -- refusing {action}")
    return None


def drop_hot_to_idle(now: float) -> tuple[list, list]:
    """Every filament at ACTIVE/VOLTAGE back to its IDLE current now (the
    timed-ACTIVE loop does the write), SLEEP if no IDLE current is known.
    IDLE, not lower: IDLE keeps the vacuum (the rig's rule)."""
    with _SAFETY_LOCK:
        hot = sorted(int(f) for f, (st, _w) in LAST_POWER_STATE.items() if is_hot(f, st))
        to_idle, no_idle = [], []
        for f in hot:
            ma = (ACTIVE_DEADLINES.get(f) or (None, LAST_IDLE.get(f) or LAST_IDLE_MA.get(f)))[1]
            if ma:
                # The timed-ACTIVE loop takes it to IDLE now (its own mode).
                ACTIVE_DEADLINES[f] = (now, ma if isinstance(ma, IdleMv) else int(ma))
                to_idle.append(f)
            else:
                no_idle.append(f)
    if no_idle:
        _safety_fallback_filaments(no_idle, POWER_STATE_SLEEP)   # no IDLE current known
    return to_idle, no_idle


def _wait_not_hot(timeout_s: float = 3.0) -> list:
    """Until no filament reads ACTIVE/VOLTAGE (the deadline loop runs at
    10 Hz); returns the ones still hot when it gave up."""
    t0 = time.monotonic()
    while True:
        with _SAFETY_LOCK:
            hot = sorted(int(f) for f, (st, _w) in LAST_POWER_STATE.items()
                         if is_hot(f, st))
        if not hot or time.monotonic() - t0 >= timeout_s:
            return hot
        time.sleep(POLL_PAUSE_S)


_HVG_CHECKING = [False]
"""While the HV guard has the rails back on to measure (1-3 s), nothing may be
heated to ACTIVE/VOLTAGE (the user, 2026-10-27): the heat gates refuse."""


def heat_refusal(action: str) -> str | None:
    """Why heating to ACTIVE/VOLTAGE may not happen now, or None: the vacuum
    interlock, or an HV guard check in progress."""
    if _HVG_CHECKING[0]:
        return (f"HV guard check in progress (the HV is back on for 1-3 s to measure whether "
                f"a grid switch still conducts) -- refusing {action}; try again in a few seconds")
    t = _HV_GUARD["tripped"]
    if t:
        # The HV is off: a shot now measures nothing, and a tuner reads that
        # 0 mA as "heat more" (2026-10-29: 13:17-14:51, ten filaments raised,
        # #86 to 9563 mV, past the 9.5 V cap).
        how = ("it comes back by itself once the Spellman is stable" if t.get("auto_recover")
               else "a person must clear the latch (POST /api/hv-guard {\"clear\": true})")
        return (f"HV guard tripped ({t.get('source')}, {t.get('at')}) -- the HV is off, so "
                f"refusing {action}; {how}")
    return vacuum_heat_refusal(action) if _VAC_LATCH[0] else vacuum_refusal(action)


VACUUM_LATCH_PATH = STATE_DIR / "vacuum_latch.json"
"""Over the limit latches the heating off until a PERSON clears it -- a vacuum
that recovers does not bring the heating back by itself (the user,
2026-11-11: "气压需要手动恢复，不能自动恢复"). Saved, so a backend restart
does not clear it either. Cleared with the HV guard latch (POST /api/hv-guard
{"clear": true}), and only while a fresh reading is within the limit."""


def _vacuum_latch_load():
    try:
        v = json.loads(VACUUM_LATCH_PATH.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) and v else None
    except (OSError, ValueError):
        return None


_VAC_LATCH = [_vacuum_latch_load()]
"""[latch] the saved vacuum-trip latch; None when clear."""


def _vacuum_latch_save() -> None:
    try:
        VACUUM_LATCH_PATH.parent.mkdir(parents=True, exist_ok=True)
        VACUUM_LATCH_PATH.write_text(json.dumps(_VAC_LATCH[0] or {}), encoding="utf-8")
    except OSError as exc:
        log.warning("vacuum latch not saved (%s) -- it holds until the backend restarts", exc)


def _vacuum_why(p: float | None, missing_s: float | None = None) -> str:
    if p is None:
        return f"no vacuum reading for {missing_s or 0:.0f} s (vacuum debug mode off)"
    return f"vacuum {p:.2e} Torr over the {vacuum_limit():.1e} Torr limit"


def vacuum_latch_set(p: float | None, missing_s: float | None = None) -> None:
    if _VAC_LATCH[0]:
        return
    _VAC_LATCH[0] = {"source": "vacuum", "pressure_torr": p, "limit_torr": vacuum_limit(),
                     "missing_s": missing_s,
                     "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                     "message": (f"{_vacuum_why(p, missing_s)}: heating to SLEEP and latched -- "
                                 f"no heating (IDLE included) until a person clears it (Clear HV "
                                 f"guard latch), once a fresh reading is within the limit")}
    _vacuum_latch_save()


def vacuum_latch_clear(who: str = "?") -> str | None:
    """Clear the vacuum latch; None when cleared (or none), else why not."""
    if not _VAC_LATCH[0]:
        return None
    v = vacuum_snapshot()
    if v["pressure_torr"] is None and not v["debug"]:
        return ("vacuum latch kept: no fresh pressure reading to show the vacuum has recovered "
                "(vacuum debug mode lets a person clear it without one)")
    if v["pressure_torr"] is not None and v["pressure_torr"] > vacuum_limit():
        return (f"vacuum latch kept: {v['pressure_torr']:.2e} Torr is still over the "
                f"{vacuum_limit():.1e} Torr limit")
    log.warning("vacuum latch cleared by %s (latched %s: %s)", who,
                _VAC_LATCH[0].get("at"), _VAC_LATCH[0].get("message"))
    _VAC_LATCH[0] = None
    _vacuum_latch_save()
    return None


def vacuum_heat_refusal(action: str) -> str | None:
    """Why heating at all (STANDBY/IDLE too) may not happen now, or None: the
    vacuum latch, or a FRESH reading over the limit. A missing reading does
    not refuse IDLE -- IDLE is what keeps the vacuum when the gauge relay is
    merely down."""
    if _VAC_LATCH[0]:
        pt = _VAC_LATCH[0].get("pressure_torr")
        return (f"vacuum latch ({_VAC_LATCH[0].get('at')}, "
                f"{'%.2e Torr' % pt if pt is not None else 'no reading'}): heating stays off until a "
                f"person clears it (POST /api/hv-guard {{\"clear\": true}}) -- refusing {action}")
    if not VACUUM_INTERLOCK:
        return None
    p = vacuum_snapshot()["pressure_torr"]
    if p is not None and p > vacuum_limit():
        return (f"vacuum interlock: {p:.2e} Torr is over the {vacuum_limit():.1e} Torr limit "
                f"-- heating is off (SLEEP) until it recovers; refusing {action}")
    return None


def vacuum_sleep_all(now: float) -> tuple[list, dict]:
    """Every filament not known to be at STOP/SLEEP to SLEEP now -- unknown ones
    too. Over the vacuum limit nothing is heated, IDLE included (the user,
    2026-11-11: "超过气压后自动停止加热进入sleep"). Timed ACTIVEs are dropped
    first so the deadline loop does not bring them back to IDLE."""
    fids, whole = [], []
    for cid in sorted(CONTROLLERS):
        try:
            fids += [int(f) for f in MAPPING.filaments(cid - 1)]
        except Exception as exc:
            # Its filaments are not known: SLEEP the whole controller below
            # rather than leave it heated over the vacuum limit (it was skipped).
            note_failure(f"vacuum SLEEP: filament list P{cid}", exc)
            whole.append(cid)
    for cid in whole:
        link = CONTROLLERS.get(cid)
        if link and link.client.connected:
            try:
                prep_filaments(link, cid - 1, POWER_STATE_SLEEP, None)
            except Exception as exc:
                note_failure(f"vacuum SLEEP: whole controller P{cid}", exc)
    with _SAFETY_LOCK:
        for f in fids:
            ACTIVE_DEADLINES.pop(f, None)
        off = (POWER_STATE_STOP, POWER_STATE_SLEEP)
        todo = sorted(f for f in fids
                      if (LAST_POWER_STATE.get(f) or (None, 0))[0] not in off)
    dead = dead_fids()                       # prep_filaments STOPs those itself
    todo = [f for f in todo if f not in dead]
    if todo:
        _safety_fallback_filaments(todo, POWER_STATE_SLEEP)
    with _SAFETY_LOCK:
        still = sorted(f for f in todo
                       if (LAST_POWER_STATE.get(f) or (None, 0))[0] != POWER_STATE_SLEEP)
    return todo, {"not_confirmed": still}


def _vacuum_trip(p: float | None, now: float, missing_s: float | None = None) -> dict:
    """Pressure over the limit (or no reading for VACUUM_MISSING_TRIP_S) with
    HV possibly on: rails off, every filament to SLEEP (heating off), latched
    like the HV guard."""
    link = CONTROLLERS.get(MASTER)
    off = {}
    for ch in ("emission", "focus"):
        try:
            off[ch] = bool((stm32_hv_enable_set(link.host, ch, False) if link and link.host else {}).get("ok"))
        except Exception as exc:
            note_failure("_vacuum_trip: bool", exc)
            off[ch] = False
    vacuum_latch_set(p, missing_s)
    to_sleep, info = vacuum_sleep_all(now)
    _VAC_OVER["slept"] = not info["not_confirmed"]     # else the next readings retry
    _hvg_count()
    nc = info["not_confirmed"]
    rec = {"source": "vacuum", "pressure_torr": p, "limit_torr": vacuum_limit(), "hv_off": off,
           "missing_s": missing_s, "to_sleep": to_sleep, "sleep_not_confirmed": nc,
           "message": (f"HV OFF + heating SLEEP: {_vacuum_why(p, missing_s)} "
                       f"-- emission and focus switched off, {len(to_sleep)} filament(s) "
                       f"to SLEEP{f' (NOT confirmed at SLEEP: {nc})' if nc else ''}; "
                       f"heating (IDLE too) and HV ON are refused until a person clears the latch "
                       f"(POST /api/hv-guard {{\"clear\": true}}) with the vacuum back within the "
                       f"limit; IDLE is then brought back by hand")}
    with _HV_GUARD_LOCK:
        _HV_GUARD["tripped"] = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **rec}
    log.error("HV guard TRIPPED (vacuum): %s", rec["message"])
    _safety_record("hv_guard_tripped", rec)
    return {"action": "tripped", **rec}


def _vacuum_tick(now: float) -> dict | None:
    if not VACUUM_INTERLOCK:
        return None
    v = vacuum_snapshot()
    p = v["pressure_torr"]
    missing_s = None
    if p is None:
        _VAC_OVER["n"] = 0
        if v["debug"] or v["bypass_missing_s"]:
            return None                     # debug mode: a missing reading is ignored
        # From the last reading, or from start-up when there was none yet.
        with _SPELL_LOCK:
            at = _SPELL["pressure_at"]
        missing_s = now - max(at if at is not None else _VAC_T0, _VAC_T0)
        if missing_s < VACUUM_MISSING_TRIP_S:
            return None
        if _VAC_OVER["slept"] and (_HV_GUARD["tripped"] or _VAC_LATCH[0]):
            return None
        if now - _VAC_OVER.get("tried_at", LONG_AGO_S) < VAC_OVER_RETRY_S:
            return None                     # a SLEEP not confirmed: retry every 10 s, not every tick
        _VAC_OVER["tried_at"] = now
    elif p <= vacuum_limit():
        _VAC_OVER["n"] = 0
        _VAC_OVER["slept"] = False          # recovered: the next excursion sleeps again
        return None
    else:
        if _VAC_OVER["slept"] and (_HV_GUARD["tripped"] or _VAC_LATCH[0]):
            return None
        with _SPELL_LOCK:
            at = _SPELL["pressure_at"]
        if at == _VAC_OVER["last_at"]:
            return None                     # the gauge sends every 2 s; ticks are 1 s
        _VAC_OVER["last_at"] = at
        _VAC_OVER["n"] += 1
        if _VAC_OVER["n"] < VACUUM_TRIP_READINGS:
            return None
        _VAC_OVER["n"] = 0
    if not _HV_GUARD["tripped"] or _HV_GUARD["tripped"].get("auto_recover"):
        return _vacuum_trip(p, now, missing_s)   # an arc's auto-recovery must not put HV back
    # Latched already (another source, or a vacuum trip cleared by hand while
    # still over): the HV is off, but the heating must still go to SLEEP.
    vacuum_latch_set(p, missing_s)
    to_sleep, info = vacuum_sleep_all(now)
    _VAC_OVER["slept"] = not info["not_confirmed"]
    rec = {"source": "vacuum", "pressure_torr": p, "limit_torr": vacuum_limit(),
           "missing_s": missing_s, "to_sleep": to_sleep, "sleep_not_confirmed": info["not_confirmed"],
           "message": (f"{_vacuum_why(p, missing_s)} (HV guard already latched) -- "
                       f"{len(to_sleep)} filament(s) to SLEEP")}
    log.error("vacuum over limit: %s", rec["message"])
    _safety_record("vacuum_sleep", rec)
    return {"action": "slept", **rec}


# Slow turn-off early warning. 2026-10-27, FID 20 (P2 CH2.1): before the
# isolator failed outright, the current took seconds to fall after its shots
# (seen on the Spellman). In the 1 Hz emission data it is the only filament
# with a tail: +2.43 mA 1-5 s after its 09:02 shot, three hours before the
# 12:18 failure (+4.3 mA); every other filament ~0. So after every sim train
# the emission (and the Spellman mA, when it reads) 1-5 s after the train is
# compared with just before it.
TAIL_WARN_MA = 0.5
"""Slow turn-off warning: emission current 1-5 s after a train this much above
the level just before it.
source: design choice (FID 20 showed +2.43 mA; other filaments ~0). unit: mA."""
TAIL_FROM_S = 1.0
"""The tail window starts this long after the train.
source: design choice. unit: s."""
TAIL_TO_S = 5.0
"""The tail window ends this long after the train.
source: design choice. unit: s."""
_TAIL: dict = {"armed": False}
"""State of the slow turn-off check for the last sim train."""


def _tail_on_train_start(now: float) -> None:
    """Called when a sim train starts: the baseline and who is firing."""
    with _SAFETY_LOCK:
        firing = sorted(int(f) for f, (st, _w) in LAST_POWER_STATE.items()
                        if is_hot(f, st))
    pre = [m for t, m, _f in _HVG_HIST if now - t <= HV_GUARD_PRE_WINDOW_S]
    with _SPELL_LOCK:
        spre = [m for t, m in _SPELL_MA_HIST if now - SPELLMAN_PRE_WINDOW_S <= t <= now]
    _TAIL.clear()
    _TAIL.update(armed=bool(pre), start=now, base=min(pre) if pre else None,
                 spell_base=min(spre) if spre else None, filaments=firing, reads=[])


def _tail_tick(now: float, ma: float | None) -> dict | None:
    """Collect 1-5 s after the train; warn once if the tail is over."""
    if not _TAIL.get("armed"):
        return None
    with _SIM_LOCK:
        ended, running, started = (_SIM_STATE.get("ended_at", 0.0), _SIM_STATE.get("running"),
                                   _SIM_STATE.get("started_at", 0.0))
    if running or ended < _TAIL["start"]:
        return None                          # this train still running
    if started > _TAIL["start"]:
        return _tail_judge(ended)            # the next train began: judge what we have
    if now - ended < TAIL_FROM_S:
        return None
    if ma is not None and now - ended <= TAIL_TO_S:
        _TAIL["reads"].append(ma)
    if now - ended > TAIL_TO_S:
        return _tail_judge(ended)
    return None


def _tail_judge(ended: float) -> dict | None:
    reads, base = _TAIL.get("reads") or [], _TAIL.get("base")
    _TAIL["armed"] = False
    if len(reads) < 2 or base is None:
        return None
    reads.sort()
    tail = reads[len(reads) // 2] - base
    spell_tail = None
    with _SPELL_LOCK:
        spost = [m for t, m in _SPELL_MA_HIST if ended + TAIL_FROM_S <= t <= ended + TAIL_TO_S]
    if spost and _TAIL.get("spell_base") is not None:
        spost.sort()
        spell_tail = spost[len(spost) // 2] - _TAIL["spell_base"]
    if tail < TAIL_WARN_MA:
        return None
    rec = {"filaments": _TAIL.get("filaments"), "tail_ma": round(tail, 2),
           "baseline_ma": round(base, 2), "reads": [round(r, 2) for r in reads],
           "spellman_tail_ma": None if spell_tail is None else round(spell_tail, 3),
           "message": (f"slow turn-off: emission stayed {tail:+.2f} mA over its pre-shot "
                       f"{base:.2f} mA for {TAIL_FROM_S:.0f}-{TAIL_TO_S:.0f} s after the train "
                       f"(filaments fired: {_TAIL.get('filaments')}) -- the early sign FID 20 gave "
                       f"3 h before its grid switch stuck on (2026-10-27). Check that sub-board.")}
    log.warning("HV guard: %s", rec["message"])
    _safety_record("slow_turn_off_warning", rec)
    return {"action": "warning", **rec}


# ── Firmware HV guard (RP2350 0x86 / 0x87, fw 2026-11-24) ───────────────────
# The firmware re-reads both 165s every few ms while idle and rewrites a switch
# that is ON with nothing commanded (uart_protocol.md 17A.1h). The backend tells
# it which slots carry a real Vg (vg_trusted + fitted slots) and pulls its
# correction log into this log. Older firmware: not supported, said once.
HV_GUARD_FW_CONFIG = 0x86
"""Opcode HV_GUARD_CONFIG (get / set the firmware guard's period and Vg trust).
source: RP2350b uart_protocol.md 17A.1h. unit: opcode."""
HV_GUARD_FW_STATUS = 0x87
"""Opcode HV_GUARD_STATUS (the firmware guard's counters and correction log).
source: RP2350b uart_protocol.md 17A.1h. unit: opcode."""
HV_GUARD_FW_PERIOD_US = 5000
"""Period the backend sets for the firmware guard's 165 re-reads.
source: RP2350b uart_protocol.md 17A.1h (default 5000). unit: us."""
HV_GUARD_FW_POLL_S = 5.0
"""How often the backend pulls the firmware guard's log.
source: design choice. unit: s."""
HV_GUARD_FW_REPEAT_S = 60.0
"""The same correction again is logged once per this long, with a count.
source: design choice. unit: s."""
_HVG_FW: dict = {}
"""cid -> {"since": seq, "status": last summary, "unsupported": bool}"""
_HVG_FW_SEEN: dict = {}
"""(cid, ch, stray, still_on) -> {"t": monotonic, "n": suppressed}"""


def _hv_guard_fw_want(cid: int) -> list[int]:
    """Vg trust per channel. A switch whose gate is confirmed STUCK ON is left
    out: the 595 already reads OFF there, so a rewrite cannot help and the
    firmware would redo it every period (2026-11-24: P1 CH1.2, 1.78 M rewrites
    in 2.7 h, log rotated every 23 min). The backend sweep keeps watching it
    and the trust comes back once the stuck mark clears."""
    if not vg_trusted(cid):
        return [0] * CHANNELS_PER_CONTROLLER
    return [vg_mask(cid, ch) & ~sum(1 << p for p in range(POSITIONS_PER_CHANNEL) if gate_stuck_at(cid, ch, p)) & BYTE_MASK
            for ch in range(CHANNELS_PER_CONTROLLER)]


def _hv_guard_fw_config_one(cid: int, link) -> dict | None:
    """GET the firmware guard config; SET it when it differs from the wanted
    one (an RP2350 reset restores period 5000 and NO Vg trust). None = this
    firmware has no guard."""
    st = _HVG_FW.setdefault(cid, {"since": 0})
    resp = link.request(HV_GUARD_FW_CONFIG, b"", flags=0, timeout=2.0)
    raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
    if not raw:
        return None                             # no reply: try again next time
    if len(raw) < HVG_CFG_LEN or raw[0] != 0x00:
        if not st.get("unsupported"):
            log.info("%s: RP2350 firmware has no HV guard (0x86 -> status %s) -- the backend "
                     "sweep only", link.name, raw[0])
        st["unsupported"] = True
        return None
    if st.pop("unsupported", None):
        st["since"] = 0                         # new firmware: its log starts at 1
    have = {"period_us": raw[1] | (raw[2] << BITS_PER_BYTE), "vg_trust": list(raw[HVG_CFG_TRUST_OFF:HVG_CFG_LEN])}
    want = {"period_us": HV_GUARD_FW_PERIOD_US, "vg_trust": _hv_guard_fw_want(cid)}
    if have != want:
        payload = bytes([want["period_us"] & BYTE_MASK, want["period_us"] >> BITS_PER_BYTE]) + bytes(want["vg_trust"])
        r = link.request(HV_GUARD_FW_CONFIG, payload, flags=0, timeout=2.0)
        rr = (r.get("raw") if isinstance(r, dict) else None) or []
        ok = len(rr) >= HVG_CFG_LEN and rr[0] == 0 and list(rr[HVG_CFG_TRUST_OFF:HVG_CFG_LEN]) == want["vg_trust"]
        log.warning("%s: firmware HV guard was %s -- set to period %d us, Vg trusted %s -> %s",
                    link.name, have, want["period_us"],
                    [f"CH{c + 1}:{m:#04x}" for c, m in enumerate(want["vg_trust"]) if m] or "nowhere",
                    "ok" if ok else f"reply {rr[:REPLY_BYTES_SHOWN]}")
        have = want if ok else have
    st["config"] = have
    return have


def _hv_guard_fw_poll_one(cid: int, link) -> None:
    """Pull new correction events and log them (one WARNING each)."""
    st = _HVG_FW.setdefault(cid, {"since": 0})
    if st.get("unsupported"):
        return
    for _ in range(4):                          # at most 4 pages (32 events) a poll
        since = int(st.get("since", 0))
        resp = link.request(HV_GUARD_FW_STATUS, since.to_bytes(4, "little"), flags=0, timeout=2.0)
        raw = bytes((resp.get("raw") if isinstance(resp, dict) else None) or [])
        if len(raw) < HVG_ST_MIN_LEN or raw[0] != 0x00:
            return
        u32 = lambda o: int.from_bytes(raw[o:o + 4], "little")
        u16 = lambda o: int.from_bytes(raw[o:o + 2], "little")
        seq = u32(HVG_ST_SEQ_OFF)
        if seq < since:                         # the RP2350 was reset: its log restarted
            st["since"] = 0
            continue
        st["status"] = {"scans": u32(1), "seq": seq, "read_glitches": u32(HVG_ST_GLITCHES_OFF),
                        "max_gap_us": u32(HVG_ST_MAX_GAP_OFF),
                        "corrections": [u16(HVG_ST_CORRECTIONS_OFF + 2 * c) for c in range(CHANNELS_PER_CONTROLLER)],
                        "vg_write_mismatch": [u16(HVG_ST_VG_MISMATCH_OFF + 2 * c) for c in range(CHANNELS_PER_CONTROLLER)]}
        if seq - since > HVG_MAX_BACKLOG:                    # more than one poll can fetch: skip to the newest
            log.warning("Power %d: firmware guard made %d corrections since the last poll -- only "
                        "the newest are read", cid, seq - since)
            st["since"] = seq - HVG_PAGE_EVENTS
            continue
        n, off = raw[HVG_ST_N_OFF], HVG_ST_EVENTS_OFF
        for _i in range(n):
            if off + HVG_EV_LEN > len(raw):
                break
            e = raw[off:off + HVG_EV_LEN]
            off += HVG_EV_LEN
            ev = {"seq": int.from_bytes(e[0:4], "little"), "t_ms": int.from_bytes(e[HVG_EV_T_MS_OFF:HVG_EV_CHANNEL_OFF], "little"),
                  "channel": e[HVG_EV_CHANNEL_OFF], "desired": e[HVG_EV_DESIRED_OFF], "read_back": e[HVG_EV_READ_BACK_OFF], "vg": e[HVG_EV_VG_OFF], "stray": e[HVG_EV_STRAY_OFF],
                  "after": e[HVG_EV_AFTER_OFF], "last_read_ch": e[HVG_EV_LAST_READ_CH_OFF],
                  "since_write_us": int.from_bytes(e[HVG_EV_SINCE_WRITE_OFF:HVG_EV_SINCE_LATCH_OFF], "little"),
                  "since_latch_us": int.from_bytes(e[HVG_EV_SINCE_LATCH_OFF:HVG_EV_SINCE_READ_OFF], "little"),
                  "since_read_us": int.from_bytes(e[HVG_EV_SINCE_READ_OFF:HVG_EV_LEN], "little")}
            st["since"] = max(int(st.get("since", 0)), ev["seq"])
            ch = ev["channel"]
            sw = {ch: ev["stray"]}
            fids = [MAPPING.filament_for_board(cid - 1, ch, p) for p in range(POSITIONS_PER_CHANNEL) if ev["stray"] & (1 << p)]
            ms = lambda us: "never" if us > U32_NEVER_US else f"{us / US_PER_MS:.1f} ms"
            key = (cid, ch, ev["stray"], bool(ev["after"]))
            seen = _HVG_FW_SEEN.get(key)
            now = time.monotonic()
            if seen and now - seen["t"] < HV_GUARD_FW_REPEAT_S:
                seen["n"] += 1
                continue
            again = f" (+{seen['n']} identical in the last {now - seen['t']:.0f} s)" if seen and seen["n"] else ""
            _HVG_FW_SEEN[key] = {"t": now, "n": 0}
            log.warning("Power %d %s: firmware guard found the switch ON with nothing commanded and "
                        "rewrote it -> %s (595 %#04x, Vg %#04x, desired %#04x; filaments %s). Last on "
                        "this channel: write %s, latch %s ago; last 165 read %s ago on CH%s" + again,
                        cid, _masks_text(sw), "fixed" if not ev["after"] else
                        f"STILL ON {_masks_text({ch: ev['after']})}", ev["read_back"], ev["vg"],
                        ev["desired"], fids, ms(ev["since_write_us"]), ms(ev["since_latch_us"]),
                        ms(ev["since_read_us"]),
                        ev["last_read_ch"] + 1 if ev["last_read_ch"] < CHANNELS_PER_CONTROLLER else "?")
            _safety_record("grid_guard_corrected", {"controller": cid, "switches": _masks_text(sw),
                                                    "filaments": fids, **ev})
        if n < HVG_PAGE_EVENTS or st["since"] >= seq:
            return


def hv_guard_fw_snapshot() -> dict:
    return {str(c): {k: v for k, v in s.items() if k != "since"} for c, s in sorted(_HVG_FW.items())}


def _grid_sweep_loop() -> None:
    last_fw = 0.0
    while not _STOPPING.is_set():          # see _safety_loop
        time.sleep(GRID_SWEEP_S)
        try:
            grid_sweep_once()
        except Exception as exc:          # never let the sweep die
            log.exception("grid sweep failed: %s", exc)
        if time.monotonic() - last_fw >= HV_GUARD_FW_POLL_S:
            last_fw = time.monotonic()
            for cid, link in sorted(CONTROLLERS.items()):
                if _STOPPING.is_set() or not link or not link.client.connected:
                    continue
                try:
                    fw = _HVG_FW.get(cid, {})
                    if not fw.get("unsupported") and (
                            "config" not in fw
                            or fw["config"].get("vg_trust") != _hv_guard_fw_want(cid)):
                        _hv_guard_fw_config_one(cid, link)   # also when a stuck mark set/cleared
                    _hv_guard_fw_poll_one(cid, link)
                except Exception as exc:
                    log.debug("firmware HV guard poll on Power %d: %s", cid, exc)


def hv_write_off_masks(command: str, body: dict) -> dict[int, int] | None:
    """Switches a raw HV write could have left in an unknown state, or None if
    `command` does not write the HV grid. Used when the write did not come back
    OK: every bit it touched is then forced OPEN -- an ON that timed out may
    still land later, and an OFF that timed out may never have landed."""
    if command == "HV_SET_BIT":
        return {int(body["channel"]): 1 << int(body["bit"])}
    if command == "HV_SET_CHANNEL_BYTE":
        return {int(body["channel"]): BYTE_MASK}
    if command == "HV_SET_MULTI_CHANNEL":
        chmask = int(body.get("channel_mask", 0)) & BYTE_MASK
        return {c: BYTE_MASK for c in range(CHANNELS_PER_CONTROLLER) if chmask & (1 << c)}
    return None


def _note_raw_grid(controller: int, command: str, body: dict) -> None:
    """Tell the dead-man watchdog what a raw HV write closed and opened, so a
    switch closed by hand (/api/cmd, /api/power-cmd) is timed like one closed
    by /api/hv-grid. A board with no filament mapped is tracked under its own
    negative key, -(1 + controller*64 + channel*8 + position): unmapped is not
    a reason to leave a closed switch untimed."""
    if command == "HV_SET_BIT":
        bytes_by_ch = None
        bits = {(int(body["channel"]), int(body["bit"])): bool(body.get("value"))}
    else:
        if command == "HV_SET_CHANNEL_BYTE":
            bytes_by_ch = {int(body["channel"]): int(body["value"]) & BYTE_MASK}
        else:
            chmask = int(body.get("channel_mask", 0)) & BYTE_MASK
            values = list(body.get("values") or [0] * CHANNELS_PER_CONTROLLER)
            bytes_by_ch = {c: int(values[c]) & BYTE_MASK for c in range(CHANNELS_PER_CONTROLLER) if chmask & (1 << c)}
        bits = {(c, b): bool(v & (1 << b)) for c, v in bytes_by_ch.items() for b in range(POSITIONS_PER_CHANNEL)}
    closed, opened = [], []
    for (ch, pos), on in bits.items():
        fid = MAPPING.filament_for_board(controller - 1, ch, pos)   # mapping is 0-based
        key = int(fid) if fid is not None else -(1 + controller * POWER_SLOTS + ch * POSITIONS_PER_CHANNEL + pos)
        (closed if on else opened).append(key)
    if opened:
        note_grid_commanded(False, opened)
    if closed:
        note_grid_commanded(True, closed)


def _note_forced_open(controller: int, masks: dict[int, int] | None) -> None:
    """force_grid_off confirmed these open (None = every switch on the
    controller): drop them from the watchdog's closed set."""
    masks = masks or {c: BYTE_MASK for c in range(CHANNELS_PER_CONTROLLER)}
    keys = []
    for ch, m in masks.items():
        for pos in range(POSITIONS_PER_CHANNEL):
            if m & (1 << pos):
                fid = MAPPING.filament_for_board(controller - 1, ch, pos)   # mapping is 0-based
                keys.append(int(fid) if fid is not None else -(1 + controller * POWER_SLOTS + ch * POSITIONS_PER_CHANNEL + pos))
    note_grid_commanded(False, keys)


def hv_raw_write(link: "ControllerLink", controller: int, command: str, body: dict,
                 builder, timeout: float) -> dict:
    """A raw HV grid write (/api/cmd, /api/power-cmd) that never leaves a switch
    in an unknown state. Not OK (timeout, refused, bad status) -> every switch it
    touched is forced OPEN and confirmed (force_grid_off). An OFF that came back
    OK but whose own read-back still shows the bit closed -> forced too."""
    masks = hv_write_off_masks(command, body)
    resp, err = None, None
    try:
        ft, flags, payload = builder(command, body)
        resp = link.request(ft, payload, flags=flags, timeout=timeout)
        if not _status_ok(resp):
            err = "the controller refused it"
    except Exception as exc:
        err = str(exc)
    if err is None and command == "HV_SET_BIT" and not body.get("value"):
        raw = resp.get("raw") or b""
        bit = 1 << int(body["bit"])
        if len(raw) >= 4 and (raw[2] | raw[3]) & bit:
            err = "its read-back still shows the switch closed"
    if err is None:
        _note_raw_grid(controller, command, body)
        return {"ok": True, "response": resp}
    forced = force_grid_off(link, controller, masks,
                            reason=f"{command} {body.get('channel', '')}/{body.get('bit', '')} "
                                   f"value={body.get('value', '')}: {err}")
    out = {"ok": False, "response": resp, "forced_off": forced}
    if forced.get("ok"):
        _note_forced_open(controller, masks)
        out["error"] = (f"{command} did not complete ({err}); the switch(es) it touched, "
                        f"{_masks_text(masks)}, were forced OPEN and confirmed open")
    else:
        out["error"] = f"{command} did not complete ({err}). " + forced["error"]
    return out


def hv_grid_set(link: "ControllerLink", controller: int, filaments,
                on: bool, force: bool) -> dict:
    """Set the ISO HV-grid switch bit for a batch of filaments (this
    controller's only). `filaments`=None -> every populated board.

    Reads the current per-channel desired byte first so untouched bits in
    the same channel byte are preserved, then writes back via
    HvSetMultiChannel (0x15) — one frame per touched channel, not one per
    filament. `force`=True uses writeMode=2 (bypasses firmware fault/verify
    checks) — same semantics as the GUI's Force checkbox."""
    # Exclusion bookkeeping, mirroring prep_filaments: a requested filament that
    # never reaches the wire must be NAMED, not dropped. This path used to return
    # ok:True having sent nothing -- so hv_grid_set(f, on=False) on an unmapped or
    # offline filament reported success while the grid switch stayed ON. On an HV
    # path a success-shaped no-op is the dangerous direction.
    not_this_controller: list[int] = []
    if filaments is None:
        fils = MAPPING.filaments(controller)
    else:
        fils = []
        for f in filaments:
            f = int(f)
            if filament_to_board(f)[0] == controller:
                fils.append(f)
            else:
                not_this_controller.append(f)
    # Dead filaments out before any bit is set -- but only when turning the grid
    # ON. Turning it OFF must always be allowed: refusing that would leave a
    # faulty filament's HV switch closed with no way to open it, which is the
    # exact opposite of what marking it dead is for. Same rule as
    # ENERGISING_STATES on the power-state path.
    dead_skipped: list[int] = []
    if on:
        fils, dead_skipped = split_dead(fils)
        if dead_skipped:
            log.warning("hv_grid_set: refused to route HV to dead filaments %s "
                        "(controller=%d)", dead_skipped, controller)
    by_ch: dict[int, list[int]] = {}
    unslotted: list[int] = []
    touched: list[int] = []
    for f in fils:
        _, ch, pos, _ = filament_to_board(f)
        if ch is None:                    # unslotted/overflow -> no board to address
            unslotted.append(f)
            continue
        by_ch.setdefault(ch, []).append(pos)
        touched.append(f)
    if not by_ch:
        return {"controller": controller, "ok": not unslotted, "applied": [], "failed": [],
                "touched": [], "not_this_controller": not_this_controller,
                "unslotted": unslotted, "dead_skipped": dead_skipped}
    ft, flags, payload = build_payload("HV_GET_ALL_BYTES", {})
    cur = link.client.send_request(ft, payload, flags=flags, timeout=2.0)
    cur_raw = cur.get("raw") if isinstance(cur, dict) else None
    desired = list(cur_raw[1:1 + CHANNELS_PER_CONTROLLER]) if (cur_raw and len(cur_raw) >= 1 + CHANNELS_PER_CONTROLLER) else [0] * CHANNELS_PER_CONTROLLER
    values = list(desired)
    chmask = 0
    for ch, positions in by_ch.items():
        byte = desired[ch]
        for pos in positions:
            byte = (byte | (1 << pos)) if on else (byte & ~(1 << pos) & BYTE_MASK)
        values[ch] = byte
        chmask |= (1 << ch)
    ft, flags, payload = build_payload("HV_SET_MULTI_CHANNEL", {
        "channel_mask": chmask, "values": values, "force": force,
    })
    try:
        resp = link.client.send_request(ft, payload, flags=flags, timeout=3.0)
    except Exception as exc:
        # Unknown outcome: the frame may still land (an ON closing switches
        # later) or never land (an OFF leaving them closed). Either way every
        # switch on the touched channels is forced OPEN and confirmed.
        forced = force_grid_off(link, controller, {ch: BYTE_MASK for ch in by_ch},
                                reason=f"hv-grid {'on' if on else 'off'} {touched}: {exc}")
        return {"controller": controller, "ok": False, "applied": [], "failed": touched,
                "touched": touched, "not_this_controller": not_this_controller,
                "unslotted": unslotted, "dead_skipped": dead_skipped, "forced_off": forced,
                "error": f"HV grid write did not complete ({exc}); "
                         + ("the touched channels were forced OPEN and confirmed open"
                            if forced.get("ok") else forced["error"])}
    raw = resp.get("raw") if isinstance(resp, dict) else None
    # Response: status, appliedMask, verifiedMask, failedMask, desired[8], feedback[8]
    # (firmware handleHvSetMultiChannel_). appliedMask is per-CHANNEL, so on its own
    # it can only say "this channel's byte was written" -- it cannot tell you whether
    # YOUR bit within that byte actually landed. feedback[] is the 74HC165 READ-BACK,
    # i.e. what is physically on the hardware now, and it is per-bit. Comparing the
    # intended bit against feedback is the strongest confirmation this interface
    # offers and is stronger than any status byte -- especially with force=True,
    # which bypasses the firmware's own verify step entirely.
    applied_mask = raw[1] if raw and len(raw) >= 2 else 0
    feedback = list(raw[HV_SET_FEEDBACK_OFF:HV_SET_REPLY_LEN]) if raw and len(raw) >= HV_SET_REPLY_LEN else None
    applied, failed, suspect = [], [], []
    for f in touched:
        _, ch, pos, _ = filament_to_board(f)
        if not (applied_mask & (1 << ch)):
            failed.append(f)
            continue
        if feedback is not None and bool(feedback[ch] & (1 << pos)) != bool(on):
            suspect.append(f)      # disagrees on THIS read -- confirm before failing it
            continue
        applied.append(f)

    # CONFIRM BEFORE ACCUSING. With force=True (writeMode>=2, the GUI's default)
    # the firmware returns a SINGLE UNCONFIRMED 165 sample: hvSetChannelByte does
    # one hvFeedback_.readChannel() and returns immediately, skipping the mismatch
    # re-read that writeMode 0/1 get. HvController::verify()'s confirm-and-reread
    # (and its rereads/unstable counters) is a DIFFERENT path this traffic never
    # enters -- so those counters stay flat here and prove nothing.
    #
    # The 165 read is the weak link on this hardware (one shared MISO through a
    # 151, long cable, first bit sampled with no clock edge of its own), so a lone
    # disagreement is more likely a bad SAMPLE than a bit that didn't land.
    # Re-read once and only fail bits that disagree BOTH times; a bit that flips
    # between the two reads is reported as `unstable` -- that is the marginal
    # read-back signal, and it is not the same claim as "the write failed".
    # The confirming read MUST be 0x14 HV_REFRESH_FEEDBACK, never 0x13
    # HV_GET_ALL_BYTES. 0x13 does not touch the hardware -- hvGetAllBytes() just
    # copies hvState_.channels[].feedback out of the cache, so re-reading with it
    # compares a value against ITSELF: `unstable` could never fire and every
    # suspicion would be "confirmed" on the strength of nothing. That failure is
    # invisible in testing (clean runs stay clean; it only shows up as
    # over-confident mismatches you have no reason to distrust). 0x14 with
    # mask=0xFF really re-reads all 8 channels and returns them in one frame.
    mismatched, unstable = [], []
    if suspect:
        fb2 = None
        # 0x14 ALSO silently returns cache while the PIO owns the shift pins
        # (hvRefreshFeedback: a bit-bang read would move S0/S1/S2 out from under
        # the PIO and break the pulses -- correct, but undetectable in the
        # response). During an armed/running schedule the "fresh" read is
        # therefore the same no-op as 0x13, so don't attempt it: an unconfirmable
        # suspicion is UNKNOWN, not proven-failed.
        try:
            st = shv_status_retry(link)
            pio_busy = bool(st) and st.get("state") == 2
        except Exception as exc:
            note_failure("hv_grid_set: shv_status_retry", exc)
            pio_busy = True          # can't establish it's safe -> assume it isn't
        if not pio_busy:
            try:
                again = link.request(HV_REFRESH_FEEDBACK, bytes([BYTE_MASK]), flags=0, timeout=2.0)
                araw = again.get("raw") if isinstance(again, dict) else None
                if araw and len(araw) >= 1 + CHANNELS_PER_CONTROLLER and araw[0] == 0x00:
                    fb2 = list(araw[1:1 + CHANNELS_PER_CONTROLLER])
            except Exception as exc:
                note_failure("hv_grid_set: link.request", exc)
                fb2 = None
        for f in suspect:
            _, ch, pos, _ = filament_to_board(f)
            if fb2 is None:
                # Could not obtain a trustworthy second read. Report UNKNOWN
                # rather than asserting the write failed -- claiming a failure we
                # did not establish is the same over-claim as claiming success.
                unstable.append(f)
            elif bool(fb2[ch] & (1 << pos)) != bool(on):
                mismatched.append(f)          # both reads agree: the bit did not land
            else:
                unstable.append(f)            # reads disagree with each other
    # `unstable` counts against ok: the bit's state is UNKNOWN, and "unknown"
    # must not read as "did what you asked" -- that is the same failure-as-a-
    # legal-value mistake this whole audit was about, and an HV grid bit is the
    # last place to make it. It stays a SEPARATE field from mismatched/failed so
    # a caller can tell "we could not confirm" from "it definitely did not land"
    # and decide its own tolerance.
    out = {"controller": controller,
           "ok": not failed and not mismatched and not unstable and not unslotted,
           "applied": applied, "failed": failed,
           "touched": touched, "not_this_controller": not_this_controller,
           "unslotted": unslotted}
    if mismatched:
        out["mismatched"] = mismatched
        out["error"] = (f"grid read-back disagrees for {mismatched} on BOTH reads — the "
                        f"channel write was accepted but the 165 feedback does not show "
                        f"the requested state")
    if unstable:
        # Deliberately does NOT fail the call: two reads that disagree with each
        # other say the READ is marginal, not that the write didn't land. Claiming
        # a failure here would be the same "value where an absence belongs" mistake
        # in the opposite direction.
        out["unstable"] = unstable
        out["warning"] = (f"165 read-back unstable for {unstable} — two reads disagreed "
                          f"with each other; treat the state of these bits as unknown, "
                          f"not as failed")
    if feedback is None:
        # Don't silently claim verification we didn't do.
        out["verified"] = False
    if dead_skipped:
        out["dead_skipped"] = dead_skipped
    if not on and not out["ok"]:
        # An OFF that is not confirmed is not an OFF: force those switches open.
        bad = set(failed) | set(mismatched) | set(unstable)
        masks: dict[int, int] = {}
        for f in bad:
            _, ch, pos, _ = filament_to_board(f)
            masks[ch] = masks.get(ch, 0) | (1 << pos)
        if masks:
            forced = force_grid_off(link, controller, masks,
                                    reason=f"hv-grid off not confirmed for {sorted(bad)}")
            out["forced_off"] = forced
            if forced.get("ok"):
                out["ok"] = True
                out.pop("error", None)
                out.pop("warning", None)
                out["note"] = f"filaments {sorted(bad)} needed a forced OFF; now confirmed open"
            else:
                out["error"] = forced["error"]
    return out


def set_ocp_threshold_batch(link: "ControllerLink", controller: int, filaments,
                            threshold_ma: int) -> dict:
    """Set the per-board TPS55289 IOUT_LIMIT (steady-state OCP threshold) for
    a batch of filaments. CH_SET_TPS_OCP_THRESHOLD (0x28) is single-board
    only in firmware — no masked/batch form exists like CH_SET_POWER_STATE
    — so this loops one frame per filament, same pattern as prep_filaments.
    `filaments`=None -> every populated board this controller owns."""
    # Same exclusion bookkeeping as prep_filaments / hv_grid_set. This matters
    # more here than almost anywhere else: OCP is a PROTECTION setting, so a
    # silently-skipped board means a script believes it lowered a trip point on
    # a board it never addressed.
    not_this_controller: list[int] = []
    if filaments is None:
        fils = MAPPING.filaments(controller)
    else:
        fils = []
        for f in filaments:
            f = int(f)
            if filament_to_board(f)[0] == controller:
                fils.append(f)
            else:
                not_this_controller.append(f)
    applied, failed, unslotted, touched = [], [], [], []
    for f in fils:
        _, ch, pos, _ = filament_to_board(f)
        if ch is None:
            unslotted.append(f)
            continue
        touched.append(f)
        ft, flags, payload = build_payload("CH_SET_TPS_OCP_THRESHOLD", {
            "channel": ch, "mux_port": pos, "threshold_mA": threshold_ma,
        })
        try:
            resp = link.client.send_request(ft, payload, flags=flags, timeout=2.0)
            (applied if _status_ok(resp) else failed).append(f)
        except Exception as exc:
            note_failure("set_ocp_threshold_batch: link.client.send_request", exc)
            failed.append(f)
    return {"controller": controller, "ok": not failed and not unslotted,
            "applied": applied, "failed": failed, "touched": touched,
            "not_this_controller": not_this_controller, "unslotted": unslotted}


class CtHandler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    # CORS preflight — other programs (and pages served from another origin)
    # call this API directly; the bridge itself is already open on the LAN.
    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    # --- GET ----------------------------------------------------------------
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/"):
            _note_client(self._client(), self.client_address[0], path)
        if path == "/api/geometry":
            self._json(GEOMETRY)
        elif path == "/api/scan":
            # Discover ESP32 bridges on the LAN: do_scan() probes every host with
            # TCP :3333 open, and for each hit also checks whether the RP2350
            # controller behind it answers a protocol frame. No hardware write.
            self._json({"results": do_scan()})
        elif path == "/api/lock":
            # Who (if anyone) currently holds the exclusive-write lease.
            self._json({"ok": True, "lock": _lease_snapshot(), "you": self._client()})
        elif path == "/api/loaded-schedule":
            # What the backend believes is in each controller's table, so a new
            # script run can decide whether it needs to download. A HINT: the
            # caller still confirms against the live CRC before trusting it.
            self._json({"ok": True, "space": "fid",
                        "loaded": {str(cid + 1): {"plan": LOADED_PLAN.get(cid),
                                                  "crc": LOADED_CRC.get(cid),
                                                  "emit_fids": sorted(LOADED_EMIT_FIDS.get(cid, ()))}
                                   for cid in sorted(set(LOADED_PLAN) | set(LOADED_EMIT_FIDS))}})

        elif path == "/api/tps-status":
            # Every connected controller's bulk TPS status, per filament (FID):
            # present, EN pin, fault, struggling, and the output enable -- what
            # tells STOP / SLEEP / powered apart. One bulk read per controller.
            out: dict[str, Any] = {"ok": True, "controllers": {}}
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                try:
                    out["controllers"][str(cid)] = read_tps_status(link, cid)
                except Exception as exc:
                    out["controllers"][str(cid)] = {"ok": False, "error": str(exc),
                                                    "filaments": {}}
            if not out["controllers"]:
                out = {"ok": False, "error": "no controller connected", "controllers": {}}
            elif not all(c.get("ok") for c in out["controllers"].values()):
                out["ok"] = False
            self._json(out)
        elif path == "/api/tps-struggling":
            # Which filaments the firmware cannot get STARTED: struggling is set
            # after 3 consecutive failed revives of a collapsed output and
            # cleared the instant it comes back. This is the ONLY signal that
            # catches a SHORT -- a shorted board never sets the CC mode's fault
            # bits (those need feedbackMv >= 2000, which a short cannot reach)
            # and its arrival bits stay "ramping" forever. Verified on a shorted
            # CH2.8: struggling bit set ~6.5 s after commanding IDLE while
            # mode stayed 1 and current stayed at 1 mA.
            out: dict[str, Any] = {"ok": True, "struggling": {}}
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                try:
                    ft, flags, payload = build_payload(
                        "CH_GET_TPS_STATUS", {"board_mask": list(ALL_BOARDS_MASK)})
                    resp = link.client.send_request(ft, payload, flags=flags, timeout=2.0)
                    raw = resp.get("raw") if isinstance(resp, dict) else None
                    if not raw or len(raw) < TPS_ST_STRUGGLING_END:
                        # Short reply = older firmware without the mask. Absent,
                        # not "nothing is struggling": reporting an empty list
                        # would read as a clean bench.
                        out["struggling"][str(cid)] = None
                        continue
                    mask = raw[TPS_ST_STRUGGLING_OFF:TPS_ST_STRUGGLING_END]
                    fids = []
                    for ch in range(CHANNELS_PER_CONTROLLER):
                        for pos in range(POSITIONS_PER_CHANNEL):
                            if mask[ch] & (1 << pos):
                                f = MAPPING.filament_for_board(cid - 1, ch, pos)
                                if f is not None:
                                    fids.append(int(f))
                    out["struggling"][str(cid)] = sorted(fids)
                except Exception as exc:
                    out["struggling"][str(cid)] = None
                    out.setdefault("errors", {})[str(cid)] = str(exc)
            self._json(out)

        elif path == "/api/filament-notes":
            # Free-text note per PHYSICAL filament (FID), with who/when.
            with _NOTES_LOCK:
                notes = {str(k): dict(v) for k, v in sorted(FILAMENT_NOTES.items())}
            self._json({"ok": True, "space": "fid", "notes": notes, "max_chars": NOTE_MAX_CHARS,
                        "read_only": _NOTES_LOAD_ERROR[0], "path": str(NOTES_STATE_PATH)})
        elif path == "/api/vg-ignore":
            self._json({"ok": True, "ignore": vg_ignore_snapshot(), "path": str(VG_IGNORE_PATH)})
        elif path == "/api/rp2350-reset":
            self._json({"ok": True, "jobs": rp2350_reset_snapshot()})
        elif path == "/api/dead-fids":
            # Filaments that must not be energised, in FID space, with the
            # provenance of each decision. See the DEAD_FIDS comment.
            with _DEAD_LOCK:
                entries = {str(k): dict(v) for k, v in sorted(DEAD_FIDS.items())}
            self._json({"ok": True, "space": "fid", "count": len(entries),
                        "dead": entries, "path": str(DEAD_STATE_PATH)})

        elif path == "/api/filament-order":
            # The USER_INDEX -> FID lens, so a new script inherits the numbering
            # the last one set. See FILAMENT_ORDER -- this is not applied here,
            # it is only remembered here, and it is NOT persisted across a
            # backend restart on purpose.
            self._json(order_snapshot())

        elif path == "/api/thermal-history":
            # How long each filament has been de-energised, so a measurement
            # that is only meaningful on a COLD filament can check its own
            # precondition instead of assuming it. A filament that was just run
            # is still hot, and its resistance reads high for minutes after the
            # power comes off -- see the client's measure_filament_resistance()
            # / sweep_filament_impedance().
            #
            # Derived from LAST_POWER_STATE, which is what this backend last
            # COMMANDED, so it carries that field's limits exactly: a filament
            # with no entry is UNKNOWN, not cold (nothing has been commanded
            # since connect, or a reconnect cleared it), and heat put in by
            # something other than this backend is invisible here.
            now = time.monotonic()
            out = {}
            for fid, (state, when) in sorted(LAST_POWER_STATE.items()):
                energised = state in ENERGISING_STATES
                out[str(fid)] = {
                    "state": state, "energising": energised,
                    "since_command_s": round(now - when, 1),
                    # None while still energised: it is not cooling yet, and a 0
                    # here would read as "just went cold" rather than "still on".
                    "cold_for_s": None if energised else round(now - when, 1),
                }
            self._json({"ok": True, "space": "fid", "filaments": out,
                        "note": "absent filament = unknown history, not cold"})

        elif path == "/api/clients":
            # Everyone that has called this API recently — so a program can see
            # it is not alone on the bench before it starts driving hardware.
            with _ACCESS_LOCK:
                clients = sorted(_CLIENTS.values(), key=lambda r: r["last_seen"], reverse=True)
                clients = [dict(r, idle_s=round(time.time() - r["last_seen"], 1)) for r in clients]
            self._json({"ok": True, "you": self._client(), "clients": clients,
                        "lock": _lease_snapshot()})
        elif path == "/api/safety":
            self._json(safety_snapshot())
        elif path == "/api/series":
            q = self._query()
            names = [n for n in (q.get("names") or ",".join(SERIES_NAMES)).split(",") if n]
            try:
                since = float(q.get("since") or 0)
                maxp = max(SERIES_POINTS_MIN, min(int(q.get("max_points") or SERIES_MAX_POINTS_DEFAULT), SERIES_POINTS_MAX))
            except ValueError:
                return self._json({"ok": False, "error": "since must be a number (epoch s), max_points an integer"})
            if q.get("from") is not None:
                try:
                    t0, t1 = float(q["from"]), float(q.get("to") or time.time())
                    nb = int(q.get("buckets") or SERIES_BUCKETS_DEFAULT)
                except ValueError:
                    return self._json({"ok": False, "error": "from/to must be epoch s, buckets an integer"})
                return self._json(series_range(names, t0, t1, nb))
            self._json(series_get(names, since, maxp))
        elif path == "/api/hv-supply":
            self._json(hv_supply_snapshot())
        elif path == "/api/vacuum":
            self._json(vacuum_snapshot())
        elif path == "/api/radiation":
            self._json(radiation_snapshot())
        elif path == "/api/idle-voltage":
            self._json(idle_voltage_snapshot())
        elif path == "/api/hv-guard":
            snap = hv_guard_snapshot()
            snap["gate_stuck"] = gate_stuck_list()
            snap["vg_ignored"] = vg_ignore_snapshot()
            snap["firmware_guard"] = hv_guard_fw_snapshot()
            link = CONTROLLERS.get(MASTER)
            try:
                snap["stm32"] = stm32_hv_guard(link.host) if link and link.host else None
            except Exception as exc:
                snap["stm32"] = {"ok": False, "error": str(exc)}
            self._json(snap)
        elif path == "/api/remote/sessions":
            self._json({"ok": True, "sessions": _remote.sessions()})
        elif path == "/api/status":
            # Session snapshot: each controller's cached connection state
            # (ControllerLink.status(), no live hardware read), the current
            # MASTER (STM32-routing) selection, and the write-lease holder.
            self._json({"controllers": {str(k): c.status() for k, c in CONTROLLERS.items()},
                        "master": MASTER, "lock": _lease_snapshot(), "you": self._client()})
        elif path == "/api/mapping":
            # Read the HOST-owned filament<->power mapping (FilamentMapping.as_dict()).
            # No hardware access — this is the host's own view; it only reaches the
            # firmware's active-list table via POST /api/mapping {upload: true}.
            self._json({"ok": True, "mapping": MAPPING.as_dict()})
        elif path == "/api/telemetry" and _LIVE_PUSH:
            # PUSH mode (during a scan): the firmware streams cached currents every
            # ~50 ms; we assemble the snapshot from RECEIVED events with NO request,
            # so the frontend can poll this at ~20 fps. Geometry/firing come from the
            # separate /api/run-status poll. Synthetic run state keeps the live view fast.
            rows: dict[int, dict] = {}
            for cid in list(_LIVE_PUSH):
                link = CONTROLLERS.get(cid)
                if link and link.client.connected:
                    got = read_pushed_telemetry(link, cid - 1)
                    rows.update(got)
                    if got:
                        _LAST_PUSH_ROWS[cid] = (time.monotonic(), dict(got))
            RUN_RECORDER.observe(rows.values())
            self._json({"telemetry": list(rows.values()), "firing": list(_PUSH_FIRING),
                        "view": dict(_PUSH_VIEW),
                        # 0-based controllers whose rows can appear here: the
                        # ring blanks every filament of the others (no link =
                        # no reading -- never its last value)
                        "connected": [c - 1 for c, l in CONTROLLERS.items() if l.client.connected],
                        "run": {str(c): {"state": 2} for c in _LIVE_PUSH}})
        elif path == "/api/telemetry":
            # Real per-filament telemetry for the ring: batch INA219 (V/I) per
            # connected controller, merged by the board map. Plus the live firing
            # filament from ShvGetStatus (no batch power-state read exists).
            #
            # ?live=1 forces the LIVE INA219 sweep (read_telemetry) instead of the
            # CC-loop cached read. The cached read is the default because it needs
            # ~1 round-trip instead of ~4-5 and is safe to poll mid-run, but it
            # carries NO bus voltage (the CC cache holds a current and nothing
            # else) -- so bus_mV is 0/cached there and the only way to get a real
            # voltage is this sweep. Making cached the default silently broke
            # read_filament_voltage(), which returned None for every filament
            # because every entry came back cached:True; read_telemetry() was left
            # with no callers at all. Still refused while a run is firing, where
            # the I2C sweep would stall pulses -- that case falls back to cached
            # and is flagged, rather than pretending a voltage exists.
            want_live = self._query().get("live") in ("1", "true", "yes")
            rows: dict[int, dict] = {}
            firing = []
            run_state = {}
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                # Served from the board monitor -- the one reader shared with the
                # boards matrix -- so this endpoint sends nothing of its own.
                snap = board_monitor_snapshot(cid) or {}
                st = snap.get("status")
                running = bool(st) and st.get("state") == 2
                if st:
                    run_state[str(cid)] = st
                    fi = st.get("filamentIndex")
                    if running and fi is not None and fi != NO_FILAMENT and fi < FILAMENT_COUNT:
                        firing.append(fi)   # firmware filamentIndex IS the global filament
                if want_live and not snap.get("run_owns"):
                    # Scripts asking for a live INA voltage (read_filament_voltage).
                    try:
                        rows.update(read_telemetry(link, cid - 1))
                    except Exception as exc:
                        note_failure("do_GET: rows.update", exc)
                    continue
                board_rows, meta = monitor_board_rows(cid)
                if not meta["fresh"]:
                    # Just after a push: its last snapshot, marked as such,
                    # until the monitor catches up (no reading = no row still).
                    last = _LAST_PUSH_ROWS.get(cid)
                    if last and time.monotonic() - last[0] <= LAST_PUSH_SERVE_S:
                        for fil, r in last[1].items():
                            rows[fil] = {**r, "cached": True, "from_last_push": True,
                                         "age_ms": int((time.monotonic() - last[0]) * MS_PER_S)}
                    continue      # no reading is no row -- never a row of zeros
                _annotate_board_rows(cid, board_rows)
                for b in board_rows:
                    fil = b["fid"]
                    if fil is None:
                        continue
                    rows[fil] = {"index": fil, "present": b["present"],
                                 "bus_mV": b["bus_mV"], "current_mA": b["current_mA"],
                                 "age_ms": b["age_ms"], "cached": True,
                                 # the firmware's reported state -- the ring
                                 # colours by this, it no longer guesses from mA
                                 "power_state": b["power_state"],
                                 "power_state_src": b["power_state_src"],
                                 "dead": b["dead"], "dead_reason": b["dead_reason"],
                                 "lost": bool(b.get("lost")),
                                 "channel_dark": bool(b.get("channel_dark")),
                                 # listed absent, output read ON directly
                                 "unregulated": bool(b.get("unregulated")),
                                 "gate_stuck": bool(b.get("gate_stuck"))}
            # Feed the run recorder so an end-of-run report can confirm each active
            # filament actually reached its target current. Auto start on the first
            # running poll (if a sim didn't already start it with the scheduled set)
            # and auto finalize when the run ends.
            running_now = any(s and s.get("state") == 2 for s in run_state.values())
            if running_now:
                if not RUN_RECORDER.active:
                    RUN_RECORDER.start()
                RUN_RECORDER.observe(rows.values())
            elif RUN_RECORDER.active:
                RUN_RECORDER.stop()
            self._json({"telemetry": list(rows.values()), "firing": firing, "run": run_state,
                        "connected": [c - 1 for c, l in CONTROLLERS.items() if l.client.connected]})
        elif path == "/api/board-snapshot":
            # 64-board matrix for the selected controller (?controller=N).
            # ?vi=1 → lightweight V/I-only refresh (skips the two bitmap reads); the
            # GUI merges it into its cache for a live ~1 Hz numbers update.
            # ?cached=1 → same merge, but current_mA comes from the zero-I2C 0x3A
            # CC-loop cache instead of a live 0x24 INA219 read — costs the RP2350
            # nothing, safe to poll fast (10 Hz) or while a schedule is firing.
            q = self.path.split("?", 1)
            cid = 1
            vi_only = False
            cached = False
            if len(q) > 1:
                for kv in q[1].split("&"):
                    if kv.startswith("controller="):
                        cid = int(kv.split("=", 1)[1] or 1)
                    elif kv.startswith("vi="):
                        vi_only = kv.split("=", 1)[1] in ("1", "true", "yes")
                    elif kv.startswith("cached="):
                        cached = kv.split("=", 1)[1] in ("1", "true", "yes")
            live = "live=1" in (q[1] if len(q) > 1 else "")
            link = CONTROLLERS.get(cid)
            if not link or not link.client.connected:
                self._json({"ok": False, "error": "controller not connected", "boards": []})
            elif live:
                # Debug only: the old direct read (live I2C), idle only -- the
                # firmware answers Busy to its I2C queries during a run.
                try:
                    self._json({"ok": True, "live": True,
                                "boards": board_snapshot(link, cid - 1)})
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc), "boards": []})
            else:
                # From the board monitor -- the same data the ring shows, with no
                # request of its own (see MONITOR_*). vi_only/cached are accepted
                # for old callers and change nothing: every field is cached now.
                rows, meta = monitor_board_rows(cid)
                _annotate_board_rows(cid, rows)
                if meta["fresh"]:
                    self._json({"ok": True, "boards": rows, **meta})
                else:
                    self._json({"ok": False, "error": "the board monitor has no fresh data",
                                "boards": rows, **meta})
        elif path == "/api/present-filaments":
            # Which GLOBAL filament indices have a physically-present board, across
            # all connected controllers. The GUI uses this to one-click disable the
            # absent ones so the schedule fits the bench (arm rejects absent boards).
            present = []
            iso_errors: dict[str, str] = {}
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                # INA219 is powered by the isolated-12V rail, so a board reads
                # ABSENT unless iso is on first. The firmware's real presence scan
                # (runPresenceScan_ = forceEnableAllIso then scan) is serial-only,
                # so replicate it over the bridge: Sleep every board position
                # (setPowerState bundles iso on, no output current) → wait for INA
                # power-up → then read. Leaves boards at Sleep (iso on, low power).
                try:
                    prep_filaments(link, cid - 1, 2, None)   # state 2 = Sleep → iso on
                except Exception as exc:
                    # Without iso power the INA219s cannot answer, so EVERY board
                    # reads absent. Reporting that as "0 present" states a fact
                    # the scan never established.
                    iso_errors[str(cid)] = str(exc)
                time.sleep(PRESENCE_SCAN_PAUSE_S)
                # presence (CH_GET_PRESENT) still flakes on a slow link → union a
                # few reads; stop early once two passes agree on a non-empty set.
                pres, prev = set(), None
                for _ in range(PRESENCE_SCAN_PASSES):
                    try:
                        now = {(b["channel"], b["mux_port"]) for b in board_snapshot(link, cid - 1) if b.get("present")}
                    except Exception as exc:
                        note_failure("do_GET: board_snapshot", exc)
                        now = set()
                    pres |= now
                    if pres and now == prev:
                        break
                    prev = now
                for fil in range(FILAMENT_COUNT):
                    c, ch, pos, *_ = filament_to_board(fil)
                    if c == cid - 1 and (ch, pos) in pres:
                        present.append(fil)
            present = sorted(set(present))
            # If iso power could not be applied, "0 present" is not a finding --
            # the INA219s simply had no supply to answer from. Say which
            # controllers that happened on rather than letting the count stand
            # as a measurement.
            self._json({"ok": not iso_errors, "present": present,
                        "count": len(present),
                        "iso_enable_errors": iso_errors or None,
                        "error": (f"could not power the presence rail on controller(s) "
                                  f"{sorted(iso_errors)} — a board reads ABSENT without "
                                  f"it, so this count is not a presence result"
                                  if iso_errors else None),
                        "note": "boards left at Sleep (iso on) after the scan"})
        elif path == "/api/tests/heat-short":
            self._json(heat_short_status())
        elif path == "/api/bake":
            self._json(bake_status())
        elif path == "/api/tests/emission-cal":
            self._json(emission_cal_status())
        elif path == "/api/hv-snapshot":
            # Raw per-channel ISO-grid bitmap for one controller (?controller=1|2,
            # via _target_link — not MASTER). HV_GET_ALL_BYTES (0x13) returns two
            # 8-byte arrays, one byte per channel (bit = board position 0-7):
            # desired = last-commanded 74HC595 relay state; feedback = what the
            # 74HC165 readback chain actually measured. Unresolved byte-array form
            # — see /api/hv-grid-status for the per-filament breakdown.
            link = self._target_link()
            if not link or not link.client.connected:
                self._json({"ok": False, "error": "controller not connected"})
            else:
                def _fetch_hv_snapshot(link=link):
                    try:
                        dec = link.request(HV_GET_ALL_BYTES, b"", flags=0, timeout=2.0).get("decoded") or {}
                        return {"ok": True, "desired": dec.get("desired", [0] * CHANNELS_PER_CONTROLLER),
                                "feedback": dec.get("feedback", [0] * CHANNELS_PER_CONTROLLER)}
                    except Exception as exc:
                        return {"ok": False, "error": str(exc)}
                self._json(shared_read(("hv-snapshot", id(link)), SHARED_TTL_HV_SNAPSHOT_S,
                                       _fetch_hv_snapshot))
        elif path == "/api/adc/burst":
            # ESP32-local ADC (GP10, adc_sampler-driven) burst read via the
            # bridge's own /adc/burst — a DIFFERENT ADC path from
            # /api/adc/spi-shot's STM32 SPI capture, and unused in the current
            # wiring (the STM32 path is the only ADC actually in the signal
            # chain), but still functional. ?n=sample count. Routed to MASTER.
            host, err = self._master_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                n = int(self._query().get("n", "2048"))
                r = adc_get_burst(host, n)
                if not r.get("ok"):
                    self._json({"ok": False, "error": r.get("error", "burst failed")})
                else:
                    raw = r["bytes"]
                    samples = [raw[i] | (raw[i + 1] << BITS_PER_BYTE) for i in range(0, len(raw) - 1, 2)]
                    hdr = r.get("headers", {})
                    self._json({"ok": True, "samples": samples,
                                "rate_hz": int(hdr.get("X-ADC-Rate-Hz", hdr.get("x-adc-rate-hz", 0)) or 0),
                                "bits": int(hdr.get("X-ADC-Bits", hdr.get("x-adc-bits", ADC_BITS_DEFAULT)) or ADC_BITS_DEFAULT)})
        elif path == "/api/adc/spi-shot":
            # Emission-current waveform: fire a bounded STM32 ADC shot over SPI
            # into PSRAM, download it, unpack (12-bit packed), return samples.
            # This is the ONLY ADC in the system — the ESP32 GP10 /adc/burst path
            # is unused. The shot also drives the STM32 pulse_detector, so
            # /api/pulse-events fills from the same capture.
            host, err = self._master_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                q = self._query()
                n = max(1, int(q.get("n", "2048")))
                rate = max(1, int(q.get("rate", "1000000")))
                budget = max(SPI_SHOT_BUDGET_MIN_S, n / rate + 4.0)   # capture (n/fs) + download margin
                arm = adc_spi_shot_arm(host, n, rate, timeout=budget)
                if not arm.get("ok"):
                    self._json({"ok": False, "error": arm.get("error", "shot arm failed")})
                else:
                    data = adc_spi_shot_data(host, timeout=budget)
                    if not data.get("ok"):
                        self._json({"ok": False, "error": data.get("error", "shot download failed")})
                    else:
                        raw = data["bytes"]
                        hdr = {k.lower(): v for k, v in data.get("headers", {}).items()}
                        nhdr = int(hdr.get("x-spi-shot-samples", arm.get("n_samples", n)) or n)
                        bits = int(hdr.get("x-spi-shot-bits", ADC_BITS_DEFAULT) or ADC_BITS_DEFAULT)
                        samples = _unpack_spi_shot(raw, nhdr, bits)
                        self._json({"ok": True, "samples": samples, "rate_hz": rate,
                                    "n": len(samples), "capture_us": arm.get("capture_us", 0)})
        elif path == "/api/adc/ring-peek":
            # Live rolling waveform: newest N samples from the continuous ring
            # (u16 LE, plain). The ring streams continuously, so /api/pulse-events
            # fills from the same stream while it runs.
            host, err = self._master_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                n = max(1, int(self._query().get("n", "2048")))
                r = adc_ring_peek(host, n)
                if not r.get("ok"):
                    self._json({"ok": False, "error": r.get("error", "ring peek failed")})
                else:
                    raw = r["bytes"]
                    hdr = {k.lower(): v for k, v in r.get("headers", {}).items()}
                    samples = [raw[i] | (raw[i + 1] << BITS_PER_BYTE) for i in range(0, len(raw) - 1, 2)]
                    self._json({"ok": True, "samples": samples,
                                "rate_hz": int(hdr.get("x-ring-rate-hz", 0) or 0),
                                "n": len(samples),
                                "last_us": int(hdr.get("x-ring-last-us", 0) or 0),
                                "total": int(hdr.get("x-ring-total", 0) or 0),
                                "gaps": int(hdr.get("x-ring-gaps", 0) or 0)})
        elif path == "/api/pulse-events-ma":
            # /api/pulse-events converted by the library (pulse_events_ma):
            # emission_ma (diode path removed), plateau_net_ma, bg_ma,
            # emission_mams, path_conducted, empty_envelope. ?since= cursor.
            self._json(pulse_events_ma_get(int(self._query().get("since", "0"))))
        elif path == "/api/shot":
            self._json(shot_status())
        elif path == "/api/pulse-events":
            # Poll new STM32-detected pulse events (from whichever capture last
            # armed the pulse_detector — a ring, pulse-arm, or spi-shot) with
            # id > ?since=. since is the host's paging cursor; the response's
            # last_id should be passed back on the next call for the delta only.
            host, err = self._master_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                self._json(pulse_events_get(host, int(self._query().get("since", "0"))))
        elif path == "/api/ringpulse/events":
            # Poll buffered RING_PULSE_EVENT frames the ESP32 pushes over the
            # separate framed esp_cmd TCP socket (port 3334) once Mode-2
            # fire-correlated capture is armed (POST /api/ringpulse/arm).
            # since is the eid paging cursor; response merges ESPCMD.status()
            # (connected/buffered/last_eid) alongside the event list.
            since = int(self._query().get("since", "0"))
            self._json({"ok": True, "events": ESPCMD.events_since(since), **ESPCMD.status()})
        elif path == "/api/record/status":
            # Status of the host-side recorder (MeasurementRecorder): running
            # flag, sample/packet/drop counters, and the .bin/.csv file names
            # for the run started by POST /api/record/start.
            self._json({"ok": True, **RECORDER.status()})
        elif path == "/api/record/download":
            # Serve a recorded pulses .csv from RECORD_DIR.
            name = os.path.basename(self._query().get("file", ""))
            fpath = RECORD_DIR / name
            if not name or not fpath.is_file():
                self._json({"ok": False, "error": "no such recording"}, HTTPStatus.NOT_FOUND)
            else:
                data = fpath.read_bytes()
                ctype = "text/csv" if name.endswith(".csv") else "application/octet-stream"
                self.send_response(HTTPStatus.OK)
                self._cors_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f"attachment; filename={name}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        elif path == "/api/stm32/ads1115":
            # Proxy to the ESP32 bridge's own STM32 sub-endpoint `/stm32/ads1115`
            # (see config_portal.cpp) — reads all 4 ADS1115 channels (raw codes,
            # mV, and engineering units) over the STM32's I2C bus. Routed to
            # whichever controller is MASTER (STM32 hangs off one power only).
            host, err = self._master_stm32_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                r = shared_read(("stm32-ads1115", host), SHARED_TTL_STM32_S, lambda: stm32_ads1115(host))
                series_from_ads(r)
                # The pulse-current front end of THIS rig's HV board, so the GUI
                # converts counts with the same shunt / ADC reference as the
                # Python side (CT_PULSE_R_SENSE_OHM / CT_PULSE_ADC_VREF_V).
                if isinstance(r, dict):
                    r = dict(r, pulse_frontend=pulse_frontend())
                self._json(r)
        elif path == "/api/stm32/adc-window":
            # Proxy to `/stm32/adc_window?n=` — a pulse-INDEPENDENT windowed
            # summary (min/max/mean/rms/std/pp) over the next n high-speed ADC
            # samples (1000 = 1 ms @ 1 MSPS). Requires the STM32 high-speed ADC
            # already streaming (arm a ring/pulse/spi-shot first) — this is
            # ground truth read straight off the STM32, not from any host cache.
            host, err = self._master_stm32_host()
            n = int(self._query().get("n", "1000"))
            if err:
                self._json({"ok": False, "error": err})
            else:
                self._json(_adc_window_autoarm(host, n))
        elif path == "/api/stm32/mams-cut":
            # The STM32's mAms CUT: threshold (LSB*samples, 0 = off), cuts since
            # its boot, samples from the rise to the last cut. Read-only here;
            # POST sets it. The client converts to/from mA*ms.
            host, err = self._master_stm32_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                r = stm32_mams_cut(host)
                r["backend_keep_threshold"] = MAMS_CUT_WANT["threshold"]
                self._json(r)
        elif path == "/api/stm32/hv-status":
            # Proxy to `/stm32/hv_status` — the ACTUAL HV enable GPIO levels
            # (emission_on/focus_on read from the pin, not the commanded state)
            # plus ads1115_alert and amc3301_diag fault flags. This pin-level
            # read is what the GUI's Emission/Focus On/Off tiles display.
            host, err = self._master_stm32_host()
            if err:
                self._json({"ok": False, "error": err})
            else:
                self._json(shared_read(("stm32-hv-status", host), SHARED_TTL_STM32_S,
                                       lambda: stm32_hv_status(host)))
        elif path == "/api/stm32/ds3502":
            # Proxy to `/stm32/ds3502?ch=` — reads back one DS3502 digital-pot
            # wiper (0-127) over I2C. ch selects the pot: 'ev'=emission voltage,
            # 'ei'=emission current, 'fv'=focus voltage (or numeric 0|1|2).
            host, err = self._master_stm32_host()
            self._json({"ok": False, "error": err} if err else stm32_ds3502_get(host, self._query().get("ch", "ev")))
        elif path == "/api/sync/status":
            # Read the ESP32 bridge's own SyncIn/SyncOut hardware-trigger
            # config/state for ONE controller (?controller=1|2, via
            # _target_host — NOT MASTER, since each ESP32 has its own
            # SyncIn/SyncOut GPIO wiring independent of which one hosts the STM32).
            host, err = self._target_host()
            self._json({"ok": False, "error": err} if err else sync_get_status(host))
        elif path == "/api/stm32/hv-target":
            # Proxy to `/stm32/hv_get_target?chan=` — reads the STM32's
            # closed-loop HV state for a channel (target ADC counts, last_adc,
            # active, at_target). The loop itself is started by POST
            # /api/stm32/hv-set-target; noted elsewhere as unreliable versus
            # the host-side LUT+direct-wiper approach POST /api/hv/set-v uses.
            host, err = self._master_stm32_host()
            self._json({"ok": False, "error": err} if err else stm32_hv_get_target(host, self._query().get("chan", "emission")))
        elif path == "/api/hv-lut":
            # Host-side HV setpoint LUT: wiper→measured-V samples from a Calibrate
            # sweep. Read by the GUI to map a target voltage to a DS3502 wiper
            # (replaces the unstable firmware closed loop). 404-as-ok={ok:false}.
            chan = self._query().get("chan", "emission")
            fp = _hv_lut_path(chan)
            if fp.is_file():
                try:
                    self._json({"ok": True, **json.loads(fp.read_text(encoding="utf-8"))})
                except (ValueError, OSError) as exc:
                    self._json({"ok": False, "error": f"LUT read failed: {exc}"})
            else:
                self._json({"ok": False, "error": "no LUT — calibrate first"})
        elif path == "/api/hv-grid-status":
            # Per-filament ISO HV-grid switch state (desired + measured feedback
            # bit) for one controller (?controller=1|2, default 1) — the readback
            # counterpart to POST /api/hv-grid.
            link = self._target_link()
            if not link or not link.client.connected:
                return self._json({"ok": False, "error": "controller not connected"})
            cid = int(self._query().get("controller", "1") or 1)
            # feedback is a REAL 165 read (_hv_bytes), not HV_GET_ALL_BYTES:
            # that is the firmware's cache, and on 2026-10-27 it said every
            # switch was open while P1 CH4.1 was closed. While a run owns the
            # shift chain the firmware can only answer from its cache, so the
            # reply says which one it is.
            try:
                st = shv_status_retry(link)
                got = _hv_bytes(link)
            except Exception as exc:
                return self._json({"ok": False, "error": f"switch read-back failed: {exc}"})
            if got is None:
                return self._json({"ok": False, "error": "switch read-back failed"})
            desired, feedback = got
            in_run = bool(st and st.get("state") in (1, 2))
            out = {}
            for f in MAPPING.filaments(cid - 1):
                _, ch, pos, _ = filament_to_board(f)
                if ch is None:
                    continue
                out[str(f)] = {"desired": bool(desired[ch] & (1 << pos)),
                               "feedback": bool(feedback[ch] & (1 << pos))}
            self._json({"ok": True, "controller": cid, "filaments": out,
                        "feedback_from": "cache (a run owns the shift chain)" if in_run
                        else "165 read-back"})
        elif path == "/api/filament-status":
            # Single-board heating status: the RP2350's own last-commanded
            # PowerState + fault kind for ONE filament (CH_GET_POWER_STATE,
            # 0x36, single-board). Distinct from /api/filament-currents
            # (measured mA, cached, no I2C) — this is state+fault, direct I2C.
            filament = int(self._query().get("filament", -1))
            cid0, ch, pos, _ = filament_to_board(filament)
            if cid0 is None or ch is None:
                return self._json({"ok": False, "error": f"filament {filament} has no board"})
            cid = cid0 + 1
            link = CONTROLLERS.get(cid)
            if not link or not link.client.connected:
                return self._json({"ok": False, "error": f"controller {cid} not connected"})
            ft, flags, payload = build_payload("CH_GET_POWER_STATE", {"channel": ch, "mux_port": pos})
            try:
                resp = link.client.send_request(ft, payload, flags=flags, timeout=2.0)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)})
            raw = resp.get("raw") if isinstance(resp, dict) else None
            if not raw or len(raw) < POWER_STATE_REPLY_LEN:
                return self._json({"ok": False, "error": "bad response"})
            ok = raw[0] == 0
            self._json({"ok": ok, "filament": filament, "controller": cid,
                        "channel": ch, "mux_port": pos,
                        "state": raw[3] if ok else None,
                        "fault": raw[4] if ok else None})
        elif path == "/api/ocp-threshold":
            # Read back ONE filament's configured TPS55289 IOUT_LIMIT (steady-
            # state OCP trip current, mA), ?filament=N. CH_SET_TPS_OCP_THRESHOLD
            # (0x28) is SET-ONLY -- no matching "get" opcode -- so this reads the
            # raw register directly (CH_READ_TPS_REGISTER 0x29, reg=0x02) and
            # decodes it the SAME way the firmware's own SET path encodes it
            # (tps55289.cpp setOcpThresholdAmps/Millivolts): mA -> mV (=
            # mA * kOcpSenseResistorOhms) -> code (= round(mV / 0.5 mV LSB)),
            # register = kIoutLimitEnable(0x80) | (code & 0x7F). Single-board
            # I2C read: fine as a one-off, do NOT loop this to poll many boards.
            filament = int(self._query().get("filament", -1))
            cid0, ch, pos, _ = filament_to_board(filament)
            if cid0 is None or ch is None:
                return self._json({"ok": False, "error": f"filament {filament} has no board"})
            cid = cid0 + 1
            link = CONTROLLERS.get(cid)
            if not link or not link.client.connected:
                return self._json({"ok": False, "error": f"controller {cid} not connected"})
            payload = bytes([ch & BYTE_MASK, pos & BYTE_MASK, _TPS_IOUT_LIMIT_REG, 1])
            try:
                resp = link.client.send_request(CH_READ_TPS_REGISTER, payload, flags=0, timeout=2.0)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)})
            raw = resp.get("raw") if isinstance(resp, dict) else None
            if not raw or len(raw) < TPS_REG_REPLY_LEN or raw[0] != 0x00:
                return self._json({"ok": False, "error": "bad response",
                                   "filament": filament, "controller": cid})
            regval = raw[TPS_REG_VALUE_OFF] & BYTE_MASK   # width_bytes=1 -> value's low byte is the register
            enabled = bool(regval & TPS_IOUT_LIMIT_ENABLE)
            code = regval & TPS_IOUT_LIMIT_CODE_MASK
            threshold_ma = round(code * _OCP_MA_PER_CODE) if enabled else 0
            self._json({"ok": True, "filament": filament, "controller": cid,
                        "channel": ch, "mux_port": pos,
                        "enabled": enabled, "threshold_ma": threshold_ma})
        elif path == "/api/ocp-startup":
            # Read the global per-controller two-stage OCP floor (?controller=1|2).
            cid = int(self._query().get("controller", "1") or 1)
            link = CONTROLLERS.get(cid)
            if not link or not link.client.connected:
                return self._json({"ok": False, "error": f"controller {cid} not connected"})
            try:
                resp = link.client.send_request(CH_STARTUP_OCP, b"", flags=0, timeout=2.0)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)})
            raw = resp.get("raw") if isinstance(resp, dict) else None
            ok = bool(raw) and raw[0] == 0 and len(raw) >= STARTUP_OCP_REPLY_LEN
            self._json({"ok": ok, "controller": cid,
                        "startup_ma": _le(raw, 1, 2) if ok else None,
                        "steady_ma": _le(raw, 3, 2) if ok else None})
        elif path == "/api/download-progress":
            # Live download progress (the GUI polls this while /api/download blocks).
            with _DL_LOCK:
                prog = {str(c + 1): dict(v) for c, v in _DL_PROGRESS.items()}
            self._json({"ok": True, "controllers": prog})
        elif path == "/api/sync/simulate-status":
            # Scan-simulation fire progress (the GUI polls this while it runs).
            with _SIM_LOCK:
                self._json({"ok": True, **_SIM_STATE})
        elif path == "/api/run-report":
            # Power-state verification: live tracking while a run is active, and the
            # finalized report (per filament: peak current vs active target) after.
            self._json({"ok": True, **RUN_RECORDER.status()})
        elif path == "/api/cached-currents":
            # ONE paged bulk read (0x3A, no I2C) of CC-loop cached currents per
            # controller — the gentle way to read all boards. NEVER poll single-board.
            out = {}
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                try:
                    boards = read_cached_currents_by_board(link, MAPPING.channels_used(cid - 1))
                    out[str(cid)] = [{"channel": c, "mux": m, **v} for (c, m), v in sorted(boards.items())]
                except Exception as exc:
                    out[str(cid)] = {"error": str(exc)}
            self._json({"ok": True, "controllers": out})
        elif path == "/api/filament-currents":
            # Same bulk, run-safe (NO I2C) cached-currents read as above, but
            # keyed by GLOBAL filament index (0-95) across BOTH connected
            # controllers merged into one dict — matches ct_simple_control's
            # filament-index-first API. Confirms idle_one/active_one actually
            # landed at the commanded target; safe to poll even mid-run.
            #
            # ?filament=N (optional) switches to the SINGLE-board firmware command
            # (0x3A FLAG_SINGLE) — a different command, not a filtered bulk read:
            # one small frame, only the owning controller touched. Same response
            # shape either way, so a caller can use one code path for both. Omit
            # it (or ask for several) and you get the paged bulk sweep.
            q = self._query()
            one = q.get("filament")
            out = {}
            if one is not None and str(one).strip() != "":
                fil = int(one)
                cid0, _ch, _mux, _ = filament_to_board(fil)
                if cid0 is None:
                    return self._json({"ok": False, "filaments": {},
                                       "error": f"filament {fil} has no board"})
                link = CONTROLLERS.get(cid0 + 1)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "filaments": {},
                                       "error": f"controller {cid0 + 1} not connected"})
                out = read_cached_telemetry_one(link, cid0, fil)
                return self._json({"ok": bool(out), "filaments": out,
                                   "single": True,
                                   **({} if out else {"error": "read failed"})})
            for cid, link in CONTROLLERS.items():
                if not link.client.connected:
                    continue
                try:
                    out.update(read_cached_telemetry(link, cid - 1))
                except Exception as exc:
                    note_failure("do_GET: out.update", exc)
            self._json({"ok": True, "filaments": out})
        elif path == "/api/logs":
            # Log files on THIS (the backend's) machine -- see list_log_files().
            self._json({"ok": True, "log_dir": str(LOG_DIR), "files": list_log_files()})
        elif path == "/api/logs/read":
            # ?path=<as listed>&tail=<lines>&grep=<substring> -- see read_log_file().
            from urllib.parse import unquote_plus
            q = {k: unquote_plus(v) for k, v in self._query().items()}
            try:
                tail = int(q.get("tail") or LOG_READ_DEFAULT_TAIL)
            except ValueError:
                return self._json({"ok": False, "error": "tail must be an integer"})
            self._json(read_log_file(q.get("path", "backend.log"), tail, q.get("grep") or None))
        elif path == "/api/filament-perf":
            q = self._query()
            fids = [int(x) for x in (q.get("filaments") or "").split(",") if x.strip().isdigit()]
            self._json(filament_perf_get(fids or None))
        elif path == "/api/defaults":
            # Rig operating defaults (ct/defaults.py) -- the GUI's only source
            # for them, so a change there (or CT_IDLE_MA) reaches it unedited.
            from ct import defaults as ct_defaults
            self._json({"ok": True, **ct_defaults.as_dict()})
        elif path == "/api/version":
            # The commit this backend was started from (ct_update.version()),
            # so a client can tell it is talking to older or newer code, plus
            # the periodic GitHub check ("update", see _update_watch_loop).
            with UPDATE_LOCK:
                upd = dict(UPDATE_STATUS)
            # rig_env: the CT_* settings state/rig_env.toml applied at start-up
            # (ct/rig_env.py) -- what this process actually runs with.
            from ct import rig_env as _rig_env
            self._json({"ok": True, **BACKEND_VERSION, "update": upd,
                        "rig_env": dict(_rig_env.APPLIED)})
        elif path == "/api/run-status":
            # Poll ShvGetStatus (0x79) from each connected controller. totalPulsesDone
            # is the shared global playhead; filamentIndex is the live firing filament.
            # Shared (SHARED_TTL_RUN_STATUS_S): every GUI tab runs this poll while
            # a schedule runs, and a run is exactly when the link must stay quiet.
            def _fetch_run_status():
                out = {}
                for k, c in CONTROLLERS.items():
                    if not c.client.connected:
                        out[str(k)] = {"connected": False}
                        continue
                    # RP2350 heartbeat age — a periodic message from the RP2350; if it
                    # stops the RP2350 is dead/hung even though the ESP32 TCP link is up.
                    rp_age = None if c.rp_last == 0 else (time.time() - c.rp_last) * MS_PER_S
                    try:
                        st = shv_status_retry(c)
                        out[str(k)] = {"connected": True, "status": st, "rp_age_ms": rp_age}
                    except Exception as exc:
                        out[str(k)] = {"connected": True, "error": str(exc), "rp_age_ms": rp_age}
                # Universal push teardown: tear the push down once the run has actually
                # STARTED (state 2 seen) and then stopped — guards the Armed-but-not-yet-
                # firing window right after enable. pollRunStatus polls this throughout.
                global _PUSH_SAW_RUN
                if _LIVE_PUSH:
                    any_running = any((v.get("status") or {}).get("state") == 2 for v in out.values())
                    if any_running:
                        _PUSH_SAW_RUN = True
                    elif _PUSH_SAW_RUN and not _PUSH_HOLD and time.monotonic() >= _PUSH_TAIL_UNTIL:
                        for c2 in list(_LIVE_PUSH):
                            l2 = CONTROLLERS.get(c2)
                            if l2 and l2.client.connected:
                                set_scan_telemetry(l2, c2 - 1, False)
                        _PUSH_SAW_RUN = False
                return out
            out = shared_read(("run-status",), SHARED_TTL_RUN_STATUS_S, _fetch_run_status)
            self._json({"controllers": out})
        else:
            self._serve_static(path)

    # --- POST ---------------------------------------------------------------
    def do_POST(self) -> None:
        # Every POST goes through the audit line in the finally -- including
        # the ones refused by the lease and the ones that raise, which are the
        # ones a post-mortem most needs. _read_json/_json note the request and
        # the reply on self; see audit_post().
        self._audit_body = None
        self._audit_resp = None
        self._audit_client = None
        self._audit_note = None
        try:
            self._do_post()
        finally:
            # A command changes what the shared reads would return: drop them,
            # so the next read -- this client's or anyone's -- is fresh.
            shared_invalidate()
            with _Suppress():
                audit_post(self.path.split("?", 1)[0], self._audit_client,
                           self._audit_body, self._audit_resp, self._audit_note)

    _ORDER_CHECK_EXEMPT = ("/api/filament-order", "/api/lock", "/api/safety")
    """Paths whose bodies carry no filament numbers, or that must always get
    through: the order itself, the lease, keepalives, remote-session plumbing."""

    def _order_stale(self, path: str, body: dict) -> dict | None:
        """The refusal for a POST made under an older filament order, else None.

        A client sends X-CT-Order = the token of the order it translated its
        filament numbers with. If the order has changed since, those numbers
        may name other filaments -- so the command is refused, and the reply
        carries the order now in force for the client to adopt. Commands that
        only turn things OFF, and reads, still pass: refusing a SLEEP would be
        worse than sending it to a stale number. No header (the GUI, curl): no
        check."""
        token = self.headers.get("X-CT-Order")
        if not token or path in self._ORDER_CHECK_EXEMPT or path.startswith("/api/remote"):
            return None
        if token == order_token() or is_deenergising_post(path, body) or is_read_post(path, body):
            return None
        with _ORDER_LOCK:
            by, at = ORDER_SET_BY, ORDER_SET_AT
        ago = f"{time.monotonic() - at:.0f} s ago" if at else "at start-up"
        log.warning("refused %s: sent under filament order %s, now %s (changed by %s %s)",
                    path, token, order_token(), by or "?", ago)
        return {"ok": False, "order_stale": True,
                "error": f"refused: the filament order changed ({by or '?'}, {ago}) after "
                         f"this client read it, so its filament numbers may name other "
                         f"filaments. The new order has been adopted; issue the command "
                         f"again if it is still what you mean.",
                "order": order_snapshot()}

    def _do_post(self) -> None:
        global SCAN_MASK   # read (diagnosis branch) + written (channel-mask branch)
        path = self.path.split("?", 1)[0]
        body = self._read_json()
        client = self._client(body)
        self._audit_client = client
        sess = self.headers.get("X-CT-Session")
        set_request_owner(f"{client}#{str(sess)[:SESSION_ID_CHARS]}" if sess else client)
        _note_client(client, self.client_address[0], path)
        held = self._lease_guard(path, body, client)
        if held is not None:
            return self._json(
                {"ok": False, "error": f"another client holds the write lease: {held['owner']}"
                                       + (f" ({held['note']})" if held["note"] else ""),
                 "lock": held},
                HTTPStatus.CONFLICT)
        stale = self._order_stale(path, body)
        if stale is not None:
            return self._json(stale, HTTPStatus.CONFLICT)
        try:
            if path == "/api/lock":
                # Cooperative exclusive-write lease. {action: acquire|renew|release|
                # status, ttl, note, steal} — acquire and renew are the same call.
                action = str(body.get("action", "acquire")).lower()
                if action in ("acquire", "renew", "lock", "release", "unlock") and client.startswith("anon@"):
                    # Two unnamed programs on the SAME machine would share the
                    # address-derived identity — one could then renew or release
                    # the other's lease, or slip a write past it. Holding the
                    # lease therefore requires saying who you are.
                    return self._json(
                        {"ok": False, "error": "identify yourself to use the lease: send an "
                                               "X-CT-Client header or a \"client\" field",
                         "you": client, "lock": _lease_snapshot()},
                        HTTPStatus.BAD_REQUEST)
                if action in ("acquire", "renew", "lock"):
                    ok = _lease_acquire(client, body.get("ttl", LOCK_TTL_DEFAULT_S),
                                        body.get("note", ""), steal=bool(body.get("steal")))
                    self._json({"ok": ok, "lock": _lease_snapshot(), "you": client,
                                **({} if ok else {"error": "held by another client"})},
                               HTTPStatus.OK if ok else HTTPStatus.CONFLICT)
                elif action not in ("status", "release", "unlock"):
                    # Unknown actions used to fall through to the status branch
                    # and come back ok=True, so a typo'd "relese" reported
                    # success while the lease stayed held.
                    return self._json(
                        {"ok": False, "you": client, "lock": _lease_snapshot(),
                         "error": f"unknown lock action {action!r}; expected "
                                  f"acquire | renew | release | status"},
                        HTTPStatus.BAD_REQUEST)
                elif action in ("release", "unlock"):
                    ok = _lease_release(client, force=bool(body.get("steal")))
                    self._json({"ok": ok, "lock": _lease_snapshot(), "you": client,
                                **({} if ok else {"error": "held by another client"})})
                else:
                    self._json({"ok": True, "lock": _lease_snapshot(), "you": client})
            elif path == "/api/raw":
                # Generic frame passthrough: full RP2350B protocol access for
                # programs that need a command this backend has no builder for.
                # {controller, type: 0x79|"0x79", payload: "hex"|[bytes], flags, timeout}
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.OK)
                if not link.client.connected:
                    return self._json({"ok": False, "error": f"{link.name} not connected"}, HTTPStatus.OK)
                try:
                    ftype = _coerce_int(body.get("type", body.get("frame_type")))
                    payload = _coerce_bytes(body.get("payload"))
                    resp = link.client.send_request(
                        ftype, payload, flags=_coerce_int(body.get("flags"), 0),
                        timeout=float(body.get("timeout", 2.0)))
                    self._json({"ok": True, "type": ftype, "name": TYPE_NAMES.get(ftype),
                                "response": resp})
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
            elif path == "/api/connect":
                # Open the framed TCP session (port 3333) to one controller's
                # ESP32 bridge. body: {controller, host}. Drops the local
                # currents cache first — a reconnect may be to a freshly
                # reflashed board with an empty firmware table, so the next
                # download must re-send CH_FILAMENT_CURRENTS unconditionally.
                # The bridge accepts only ONE TCP client at a time; if another
                # client already holds the slot this reports that instead of
                # a silent offline state.
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.BAD_REQUEST)
                host = str(body.get("host", "")).strip()
                if not host:
                    return self._json({"ok": False, "error": "no host"}, HTTPStatus.BAD_REQUEST)
                # One bridge, one slot. Refused HERE, by name, rather than left to
                # the bridge's single-client rule, whose refusal reads as a busy
                # bridge and does not say which slot already has it.
                for other_id, other in CONTROLLERS.items():
                    if (other_id != cid and other.client.connected
                            and str(getattr(other, "host", "") or "").strip() == host):
                        return self._json({"ok": False, "error":
                                           f"{host} is already connected as Power {other_id} "
                                           f"— one bridge cannot be both controllers"},
                                          HTTPStatus.OK)
                # A (re)connect may be a freshly reflashed controller with an empty
                # table — drop its currents cache so the next download re-sends them.
                invalidate_currents_cache(cid - 1)
                _AUTO_MANUAL.add(cid)           # the user chose this connection
                _AUTO_OWNED.discard(cid)
                link.connect(host)
                if not link.client.connected:
                    # Port opened but the session dropped — the bridge is single-
                    # client. Tell the user instead of a silent offline state.
                    busy = False
                    try:
                        info = fetch_bridge_info(host)
                        busy = bool(info and info.get("tcp_client_busy"))
                    except Exception as exc:
                        note_failure("_do_post: fetch_bridge_info", exc)
                    err = ("bridge slot already owned by another client — disconnect it first"
                           if busy else "bridge accepted then closed the connection")
                    return self._json({"ok": False, "error": err, "status": link.status()}, HTTPStatus.OK)
                self._json({"ok": True, "status": link.status()})
            elif path == "/api/update-check":
                # The GUI's "Check for updates": ask GitHub now (not in up to
                # UPDATE_CHECK_S), and wake the auto-update loop so a newer
                # version waits for a quiet rig from now on.
                st = update_check_now()
                _UPDATE_WAKE.set()
                with UPDATE_LOCK:
                    waiting = UPDATE_STATUS.get("auto_waiting")
                self._json({"ok": bool(st.get("ok")), **BACKEND_VERSION, "update": st,
                            "busy": _rig_busy(), "auto_waiting": waiting})
            elif path == "/api/restart":
                # Restart this backend in place (and, on the way up, the same
                # GitHub update check a manual start does). The controller
                # connections are REMEMBERED and re-opened by the new process.
                # Refused while a schedule is armed or running, or while another
                # client holds the lease -- a restart drops every connection
                # for a few seconds and must never land inside someone's run.
                who = self._client(body)
                lease = _lease_snapshot()
                if lease["held"] and lease["owner"] != who:
                    return self._json({"ok": False, "error": f"refused: {lease['owner']} holds the "
                                       f"lease ({lease['note'] or 'no note'})"}, HTTPStatus.OK)
                busy = [cid for cid in CONTROLLERS
                        if (board_monitor_snapshot(cid) or {}).get("run_owns")]
                if busy:
                    return self._json({"ok": False, "error": f"refused: a schedule is armed or "
                                       f"running on controller(s) {busy}"}, HTTPStatus.OK)
                keep = {cid: link.host for cid, link in CONTROLLERS.items()
                        if link.client.connected and getattr(link, "host", None)}
                log.warning("restart requested by %s -- reconnecting %s after", who, keep or "nothing")
                self._json({"ok": True, "restarting": True, "reconnect": keep})
                threading.Thread(target=_restart_self, args=(keep,), name="restart", daemon=True).start()
            elif path == "/api/disconnect":
                # Close the framed TCP session to one controller (body:
                # {controller}). Host-side only — no frame is sent to the RP2350;
                # the bridge notices the socket drop on its own.
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.BAD_REQUEST)
                link.disconnect()
                _AUTO_MANUAL.add(cid)           # the user took this slot over
                _AUTO_OWNED.discard(cid)
                self._json({"ok": True, "status": link.status()})
            elif path == "/api/remote/open":
                # Remote CTClient: open a session -- see ct/server/_remote.py.
                self._json(_remote.open_session(body))
            elif path == "/api/remote/call":
                self._json(_remote.call(body))
            elif path == "/api/remote/callback":
                self._json(_remote.callback_result(body))
            elif path == "/api/remote/ping":
                self._json(_remote.ping(body))
            elif path == "/api/remote/cancel":
                self._json(_remote.cancel(body))
            elif path == "/api/remote/close":
                self._json(_remote.close(body))
            elif path == "/api/auto-connect":
                # Scan the LAN and connect bridges into empty slots, STM32 board
                # as Power 1 (see auto_connect). The GUI's Scan button.
                self._json(auto_connect(explicit=True))
            elif path == "/api/master":
                # Choose which controller carries the STM32 (all STM32/ADC commands
                # route here). Default Power 1.
                global MASTER
                # Explicit, not defaulted to the CURRENT master: a caller who
                # sent the wrong field name (say {"master": 7}) fell through to
                # "no change" and got ok=True, i.e. the request was ignored and
                # reported as success.
                if "controller" not in body and "master" not in body:
                    return self._json(
                        {"ok": False, "master": MASTER,
                         "error": "no controller given; send {\"controller\": 1|2}"},
                        HTTPStatus.BAD_REQUEST)
                cid = int(body.get("controller", body.get("master")))
                if cid not in CONTROLLERS:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.BAD_REQUEST)
                MASTER = cid
                self._json({"ok": True, "master": MASTER})
            elif path == "/api/mapping":
                # Edit the host filament->power mapping (active-list model). Either
                # set the alternating-group size, or a full per-filament assignment
                # (list[96] of 0/1/null). Optionally upload to connected controllers.
                global MAPPING
                # Remapping moves filaments between controllers/slots (ch,pos), so the
                # currents cache (keyed by filament) is no longer firmware truth — clear it.
                invalidate_currents_cache()
                if "assignment" in body:
                    MAPPING.set_assignment(body["assignment"], body.get("group_size"))
                elif "group_size" in body:
                    MAPPING.set_default(int(body["group_size"]))
                # Skip broken channel(s): {"skip_channels": {"1":[4], "2":[]}} or a flat
                # list applied to both controllers. 0-indexed channels (ch5 -> 4).
                if "skip_channels" in body:
                    sk = body["skip_channels"]
                    if isinstance(sk, dict):
                        for cid_s, chans in sk.items():
                            MAPPING.set_skip_channels(int(cid_s) - 1, chans or [])
                    else:
                        for c in (0, 1):
                            MAPPING.set_skip_channels(c, sk or [])
                uploaded = {}
                if body.get("upload"):
                    for cid, link in CONTROLLERS.items():
                        if not link.client.connected:
                            continue
                        try:
                            a = _status_ok(link.request(SHV_SET_ACTIVE_LIST, MAPPING.active_list(cid - 1), flags=0))
                            m = _status_ok(link.request(CH_SET_I2C_ENABLE_MASK, bytes([MAPPING.channel_mask(cid - 1) & BYTE_MASK]), flags=0))
                            uploaded[str(cid)] = {"ok": a and m}
                        except Exception as exc:
                            uploaded[str(cid)] = {"ok": False, "error": str(exc)}
                self._json({"ok": True, "mapping": MAPPING.as_dict(), "uploaded": uploaded})
            elif path == "/api/cmd":
                # Proxy a single RP2350B protocol command to one controller.
                # body: {controller, command, channel, mux_port, target, ...}
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.OK)
                if not link.client.connected:
                    return self._json({"ok": False, "error": f"{link.name} not connected"}, HTTPStatus.OK)
                command = body.get("command", "")
                refusal, fids, pstate = _raw_power_guard(cid, command, body)
                if refusal:
                    log.warning("/api/cmd %s refused: %s", command, refusal["error"])
                    return self._json(refusal, HTTPStatus.OK)
                if hv_write_off_masks(command, body) is not None:
                    return self._json(hv_raw_write(link, cid, command, body, build_payload, 2.0))
                try:
                    frame_type, flags, payload = build_payload(command, body)
                    resp = link.client.send_request(frame_type, payload, flags=flags, timeout=2.0)
                    if command == "CH_SLEW_RATE" and body.get("below_mV_per_s") is not None:
                        _slew_note_set(resp)     # the rig's slew is now what was set
                    if command == "CH_VOLTAGE_CAP" and body.get("millivolts") is not None:
                        _vcap_note_set(resp)     # the rig's cap is now what was set
                    if command == "CH_SET_I2C_HZ":
                        _i2c_hz_note_set(cid, body, resp)   # kept, re-applied after a reset
                    out = {"ok": True, "response": resp}
                    if command.upper() in ("CH_SET_POWER_STATE", "CH_SET_TPS_ENABLE",
                                           "CH_SET_TPS_VOLTAGE"):
                        verdict, done = _power_reply(cid, command, body, resp, fids)
                        out.update(verdict)
                        if pstate and done:
                            # Track it like /api/filament-state does, so the ladder
                            # and the ACTIVE dead-man see GUI/debug commands too --
                            # every board that DID apply, also from a partial batch.
                            note_power_state(done, pstate, {f: int(body.get("arg", 0)) for f in done})
                    if body.get("_dead_skipped"):
                        out["dead_skipped"] = body["_dead_skipped"]
                        out["warning"] = "left out (marked dead): " + ", ".join(body["_dead_skipped"])
                    self._json(out)
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
            elif path == "/api/download":
                # Download the bound schedule + config to every connected controller.
                plan = body.get("plan") or {}
                if not plan.get("emission"):
                    return self._json(
                        {"ok": False, "results": [],
                         "error": "plan has no emission rows — nothing would be "
                                  "downloaded, and a download of nothing is not a "
                                  "successful download"},
                        HTTPStatus.BAD_REQUEST)
                # Refuse the WHOLE download, not just the bad entries: a schedule
                # is a committed artifact, and silently dropping or altering a
                # heating delta changes what will actually run while the operator
                # believes they downloaded what they built.
                bad = check_heating_plan(plan.get("heating"))
                if bad:
                    return self._json({"ok": False, "error":
                                       "heating plan refused: " + "; ".join(bad[:MSG_FAILED_SHOWN]),
                                       "problems": bad}, HTTPStatus.OK)
                channels = body.get("channels") or DEFAULT_CHANNELS
                # Download to each connected controller SEQUENTIALLY. Parallel transfers
                # to both bridges contend on the host's single WiFi uplink and drop each
                # other's frames (one loads, the other gets wiped to 0 — observed flapping).
                # Serializing costs ~2× wall-clock but each controller's ~108 UART
                # round-trips complete cleanly, which is what actually matters here.
                links = [(cid, link) for cid, link in CONTROLLERS.items() if link.client.connected]
                with _DL_LOCK:
                    _DL_PROGRESS.clear()   # fresh progress for the GUI poller
                window = body.get("window")
                parallel = bool(body.get("parallel", DOWNLOAD_PARALLEL))

                def _one(cid, link):
                    try:
                        return download_to_controller(link, cid - 1, plan, channels, window=window)
                    except Exception as exc:
                        link.set_poll_paused(False)   # ensure poll resumes even on exception
                        return {"controller": cid - 1, "ok": False, "error": str(exc)}
                if parallel and len(links) > 1:
                    # Separate bridges, separate links: nothing shared but WiFi.
                    with concurrent.futures.ThreadPoolExecutor(len(links)) as pool:
                        results = list(pool.map(lambda cl: _one(*cl), links))
                else:
                    results = [_one(cid, link) for cid, link in links]
                if not results:
                    return self._json({"ok": False, "error": "no controller connected"}, HTTPStatus.OK)
                ok_all = all(r.get("ok") for r in results)
                out = {"ok": ok_all, "results": results}
                if not ok_all:
                    out["error"] = "download failed: " + "; ".join(
                        r.get("error") or f"Power {int(r.get('controller', -1)) + 1}: failed"
                        for r in results if not r.get("ok"))
                self._json(out)
            elif path == "/api/verify-schedule":
                # Read the emission/heat tables back out of each controller and
                # compare counts to the loaded plan — confirms the download landed.
                plan = body.get("plan") or {}
                if not plan.get("emission"):
                    # 0 == 0 matches, so an empty plan "verified" — immediately
                    # before arming. Nothing to check is not checked.
                    return self._json(
                        {"ok": False, "results": {},
                         "error": "plan has no emission rows — nothing to verify, "
                                  "which is not the same as verified"},
                        HTTPStatus.BAD_REQUEST)
                emit_expected = len(plan.get("emission") or [])
                results = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        controller = cid - 1
                        link.hold_monitor()
                        ti = link.request(SHV_GET_TABLE_INFO, b"", flags=0).get("raw") or []
                        hi = link.request(SHV_HEAT_GET_INFO, b"", flags=0).get("raw") or []
                        emit = _le(ti, 1, 2) if ti and ti[0] == 0 and len(ti) >= SHV_TABLE_INFO_LEN else None
                        crc = _le(ti, 3, 4) if ti and ti[0] == 0 and len(ti) >= SHV_TABLE_INFO_LEN else None
                        heat = _le(hi, 1, 2) if hi and hi[0] == 0 and len(hi) >= SHV_HEAT_INFO_LEN else None
                        heat_expected = sum(1 for h in (plan.get("heating") or [])
                                            if filament_to_board(int(h["filament"]))[0] == controller)
                        results[str(cid)] = {
                            "ok": emit is not None and heat is not None,
                            "emit": emit, "crc": crc, "heat": heat,
                            "emitExpected": emit_expected, "heatExpected": heat_expected,
                            "match": emit == emit_expected and heat == heat_expected,
                        }
                        # Remember the CRC only when the table actually matches
                        # this plan: caching it on a mismatch would later let a
                        # reuse check "confirm" a table that was never right.
                        if crc is not None and results[str(cid)]["match"]:
                            LOADED_CRC[controller] = int(crc)
                        else:
                            LOADED_CRC.pop(controller, None)
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": str(exc)}
                if not results:
                    return self._json({"ok": False, "error": "no controller connected"}, HTTPStatus.OK)
                self._json({"ok": all(r.get("match") for r in results.values()), "results": results})
            elif path == "/api/arm":
                # body {repeats, controllers?}: `controllers` limits the arm to
                # those boards (fire_single_pulse: the target plus the master
                # that frames it) -- still master last, still all-or-nothing,
                # and the trigger delay checked ONCE for the lot.
                want = body.get("controllers")
                for _l in CONTROLLERS.values():
                    if _l.client.connected:
                        _l.hold_monitor()
                why = trigger_delay_mismatch()
                if why:
                    return self._json({"ok": False, "error": f"arm refused: {why}",
                                       "trigger_delay_mismatch": True}, HTTPStatus.OK)
                why = mams_cut_arm_check()
                if why:
                    return self._json({"ok": False, "error": f"arm refused: {why}",
                                       "mams_cut_mismatch": True}, HTTPStatus.OK)
                # Arm the bound Simple-HV schedule on EVERY connected controller
                # (SHV_ARM, 0x77). body: {repeats}. Firmware validates the
                # loaded table (active-list coverage vs. board presence) before
                # arming and returns a nonzero reject code on failure — e.g. a
                # scheduled filament whose board isn't present rejects with
                # IsoOff. repeats sets how many times the bound sequence plays
                # per trigger cycle.
                repeats = int(body.get("repeats", 1))
                payload = _u16(max(1, repeats))
                # A filament marked dead AFTER the table was downloaded would
                # still fire: download-time filtering cannot see a decision made
                # later, and nothing else re-validates the loaded table. Refuse
                # the arm outright rather than filter -- there is no way to
                # remove one entry from a table that is already in firmware RAM,
                # so the only honest options are "refuse" and "fire it anyway".
                stale = {cid: sorted(fids & dead_fids())
                         for cid, fids in LOADED_EMIT_FIDS.items() if fids & dead_fids()}
                if stale:
                    log.warning("arm refused: loaded table contains dead filaments %s", stale)
                    return self._json(
                        {"ok": False, "error": "loaded schedule contains filaments marked dead "
                                               "since it was downloaded — re-download first",
                         "dead_in_table": {str(k + 1): v for k, v in stale.items()}},
                        HTTPStatus.OK)
                # Master LAST. The master forwards the trigger to the other
                # board only while it is itself armed (RP2350 9705e60), so with
                # the others armed first no edge reaches them before the master
                # is counting too -- an edge that lands in between is dropped by
                # both, not by one. Armed the other way round, or all at once in
                # dict order, a trigger between two arms leaves the boards a
                # whole entry apart for the run.
                order = sorted((cid for cid, link in CONTROLLERS.items() if link.client.connected
                                and (want is None or cid in {int(c) for c in want})),
                               key=lambda cid: cid == MASTER)
                if want is not None:
                    missing = sorted({int(c) for c in want} - set(order))
                    if missing:
                        return self._json({"ok": False, "order": order, "results": {},
                                           "error": f"arm refused: controller(s) {missing} not "
                                                    f"connected — nothing was armed"}, HTTPStatus.OK)
                # A run is active control of the filaments and the rails, same
                # as the per-board arm in shv_op: renew both dead-man timers.
                safety_touch_hv()
                safety_touch_filaments(list(LAST_POWER_STATE.keys()))
                results = {}
                for cid in order:
                    link = CONTROLLERS[cid]
                    try:
                        resp = link.request(SHV_ARM, payload, flags=0)
                        raw = resp.get("raw") if isinstance(resp, dict) else None
                        reject = raw[1] if raw and len(raw) > 1 else None
                        results[str(cid)] = {"ok": bool(raw) and raw[0] == 0 and reject == 0, "reject": reject}
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": str(exc)}
                    if not results[str(cid)]["ok"]:
                        break
                ok = bool(results) and all(r.get("ok") for r in results.values())
                if results and not ok:
                    # Half a rig armed runs half a schedule. Stop at the first
                    # failure (the master, last, is then never armed) and put
                    # back down every board that did arm.
                    for cid in order:
                        if results.get(str(cid), {}).get("ok"):
                            try:
                                results[str(cid)]["disarmed"] = _status_ok(
                                    request_retry(CONTROLLERS[cid], SHV_DISARM, b"", ok=_status_ok))
                            except Exception as exc:
                                results[str(cid)]["disarmed"] = False
                                results[str(cid)]["disarm_error"] = str(exc)
                        elif str(cid) not in results:
                            results[str(cid)] = {"ok": False, "skipped": "an earlier board failed to arm"}
                out = {"ok": ok, "order": order, "results": results}
                if not ok:
                    # One readable reason per board -- this used to come back
                    # with no "error" at all, logged as "FAILED: failed".
                    from ct.client._decode import DecodeMixin
                    names = DecodeMixin._SHV_REJECT_NAMES
                    why = []
                    for cid in order:
                        r = results.get(str(cid)) or {}
                        if r.get("ok"):
                            continue
                        code = r.get("reject")
                        if code is not None:
                            why.append(f"Power {cid}: arm rejected — "
                                       + names.get(code, f"reject code {code}"))
                        elif r.get("skipped"):
                            why.append(f"Power {cid}: not armed ({r['skipped']})")
                        else:
                            why.append(f"Power {cid}: {r.get('error') or 'no answer'}")
                    out["error"] = ("arm failed, nothing left armed: " if results else "arm failed: ") \
                        + ("; ".join(why) or "no controller connected")
                self._json(out)
            elif path == "/api/bake":
                # Bake-out: {action: "start", mv?, hold_s?, gap_s?, idle_ma?, cycles?,
                # skip?, only?, pause_above?, resume_below?, cut_above?} or
                # {action: "stop"} (never refused: ends the current turn at once).
                if body.get("action") == "stop":
                    return self._json(bake_stop(self._client()))
                if body.get("action") != "start":
                    return self._json({"ok": False, "error": 'action must be "start" or "stop"'})
                self._json(bake_start(body, self._client()))
            elif path == "/api/tests/heat-short":
                # Heat-short test: body {action: "start", filaments?, heat_ma?,
                # heat_s?, emission_v?, limit_ma?, focus_v?, recover_s?,
                # stop_on_short?} or {action: "abort"} (stops after the
                # filament being heated; rails off, filaments STOPped).
                if body.get("action") == "abort":
                    with _HEAT_SHORT_LOCK:
                        running = _HEAT_SHORT["running"]
                        _HEAT_SHORT["abort"] = True
                    return self._json({"ok": True, "running": running})
                self._json(heat_short_start(body))
            elif path == "/api/shot":
                # GUI single shot: body {filament (physical), active_ma | active_mv,
                # idle_ma?, num_pulses?, width_us?, pulse_interval_ms?,
                # heat_timeout_s?, settle_ms?}. Runs fire_single_pulse in
                # the backend; GET /api/shot for the result.
                self._json(shot_start(body))
            elif path == "/api/tests/emission-cal":
                # Emission calibration: body {action: "start", filaments? |
                # first?/last?, start_ma?, end_ma?, pulses?, pulse_gap_ms?,
                # width_us?, emission_v?, limit_ma?, focus_on?, focus_v?,
                # idle_ma?} or {action: "abort"} (stops after the current
                # filament; rails off, curves saved).
                if body.get("action") == "abort":
                    with _EMISSION_CAL_LOCK:
                        running = _EMISSION_CAL["running"]
                        _EMISSION_CAL["abort"] = True
                    return self._json({"ok": True, "running": running})
                self._json(emission_cal_start(body))
            elif path == "/api/hv-all-off":
                # Open EVERY HV grid switch and confirm it from the 165 read-back
                # (force_grid_off). body {controllers?}. Every bench test ends
                # with this, whatever happened inside it.
                want = body.get("controllers")
                targets = [(cid, link) for cid, link in CONTROLLERS.items()
                           if link.client.connected
                           and (want is None or cid in {int(c) for c in want})]
                results = {}

                def _off_one(cid, link):
                    results[str(cid)] = force_grid_off(link, cid, None,
                                                       reason=str(body.get("reason") or ""))
                    if results[str(cid)].get("ok"):
                        _note_forced_open(cid, None)
                threads = [threading.Thread(target=_off_one, args=t, daemon=True) for t in targets]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                missing = sorted({int(c) for c in want} - set(CONTROLLERS)) if want else []
                down = [cid for cid, link in CONTROLLERS.items()
                        if (want is None or cid in {int(c) for c in want}) and not link.client.connected]
                ok_all = bool(results) and all(r.get("ok") for r in results.values()) and not down
                out = {"ok": ok_all, "results": results}
                if not ok_all:
                    why = [r["error"] for r in results.values() if not r.get("ok")]
                    why += [f"Power {c}: not connected -- its switches could not be opened" for c in down]
                    why += [f"Power {c}: no such controller" for c in missing]
                    out["error"] = "; ".join(why) or "no controller connected"
                self._json(out)
            elif path == "/api/disarm":
                # Disarm the schedule engine on every connected controller
                # (SHV_DISARM, 0x78) — the firmware clears the ENTIRE HV ISO
                # relay bank instantly via ctrl_->clearAll() (74HC595 /SRCLR
                # pin), independent of whatever per-channel state
                # HV_SET_BIT/HV_SET_MULTI_CHANNEL last commanded.
                # body {controllers?}: only those boards. Each board is its own
                # link, so they are disarmed IN PARALLEL -- one slow board no
                # longer delays the others.
                want = body.get("controllers")
                targets = [(cid, link) for cid, link in CONTROLLERS.items()
                           if link.client.connected
                           and (want is None or cid in {int(c) for c in want})]
                results = {}

                def _disarm_one(cid, link):
                    link.hold_monitor()
                    try:
                        # Disarming twice is harmless; giving up on a slow
                        # reply left "disarm failed" with the board idle.
                        results[str(cid)] = {"ok": _status_ok(
                            request_retry(link, SHV_DISARM, b"", ok=_status_ok))}
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": f"no OK after "
                                             f"{len(RETRY_TIMEOUTS_S)} tries: {exc}"}
                threads = [threading.Thread(target=_disarm_one, args=t, daemon=True) for t in targets]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                connected = {cid for cid, link in CONTROLLERS.items() if link.client.connected}
                if (results and all(r.get("ok") for r in results.values())
                        and {cid for cid, _ in targets} == connected):
                    note_grid_commanded(False, clear_all=True)
                ok_all = all(r.get("ok") for r in results.values()) if results else False
                out = {"ok": ok_all, "results": results}
                if not results:
                    out["error"] = "no controller connected" + (f" among {sorted(want)}" if want else "")
                elif not ok_all:
                    out["error"] = "disarm failed -- the schedule may still be ARMED on: " + "; ".join(
                        f"Power {c}: {r.get('error') or 'refused'}"
                        for c, r in sorted(results.items()) if not r.get("ok"))
                self._json(out)
            elif path == "/api/idle-voltage":
                # Per-filament IDLE voltage (voltage-mode IDLE). {"learn": true,
                # "filaments": [FID...] | absent = all}: from each filament's own
                # voltage at its CC IDLE. {"set": {FID: mV | null}}: by hand.
                if body.get("learn"):
                    fl = body.get("filaments")
                    r = idle_voltage_learn(None if fl is None else [int(f) for f in fl])
                elif isinstance(body.get("set"), dict):
                    r = idle_voltage_set(body["set"])
                else:
                    return self._json({"ok": False, "error": "give learn: true (+ filaments) "
                                                             "or set: {filament: mV}"},
                                      HTTPStatus.OK)
                self._json({**r, **{k: v for k, v in idle_voltage_snapshot().items()
                                    if k != "ok"}})
            elif path == "/api/vacuum":
                # {"limit_torr": x}: the interlock's limit, saved (survives a
                # restart). {"bypass_missing_s": s}: debug, let NO reading pass
                # for s seconds (0 ends it). The reading itself is control2's.
                if "debug" in body:
                    r = vacuum_set_debug(body["debug"], self._client(body))
                    return self._json({**r, "vacuum": vacuum_snapshot()})
                if "bypass_missing_s" in body:
                    r = vacuum_set_bypass(body["bypass_missing_s"], self._client(body))
                    return self._json({**r, "vacuum": vacuum_snapshot()} if r.get("ok") else r)
                if "limit_torr" not in body:
                    return self._json({"ok": False, "error": "give limit_torr (Torr) or "
                                                             "bypass_missing_s"}, HTTPStatus.OK)
                r = vacuum_set_limit(body["limit_torr"], self._client(body))
                self._json({**r, "vacuum": vacuum_snapshot()} if r.get("ok") else r)
            elif path == "/api/hv-guard":
                # {"clear": true}: a person has dealt with the switch that would
                # not turn off -- HV may come on again. {"enabled": bool}: switch
                # the guard (it starts enabled; CT_HV_GUARD=0 at start-up).
                # {"spellman_trip_sigma": k}: the Spellman over-current threshold
                # (mean + k sigma of its quiet readings, held > 1 s), kept across restarts.
                if "spellman_trip_sigma" in body:
                    r = spellman_set_trip_sigma(body["spellman_trip_sigma"], self._client(body))
                    if not r.get("ok"):
                        return self._json(r, HTTPStatus.OK)
                stm32_clear = None
                if body.get("clear"):
                    link = CONTROLLERS.get(MASTER)
                    if link and link.host:
                        try:
                            stm32_clear = stm32_hv_guard(link.host, "clear")
                        except Exception as exc:
                            stm32_clear = {"ok": False, "error": str(exc)}
                with _HV_GUARD_LOCK:
                    if body.get("clear"):
                        was = _HV_GUARD["tripped"]
                        _HV_GUARD["tripped"] = None
                        if was:
                            log.warning("HV guard latch cleared by %s (tripped %s, suspects %s)",
                                        self._client(body), was.get("at"), was.get("suspects"))
                    if "enabled" in body:
                        _HV_GUARD["enabled"] = bool(body["enabled"])
                        log.warning("HV guard %s by %s", "enabled" if _HV_GUARD["enabled"]
                                    else "DISABLED", self._client(body))
                vac_kept = vacuum_latch_clear(self._client(body)) if body.get("clear") else None
                _HVG_HIST.clear()
                _HVG_HIGH_SINCE[0] = None
                _SPELL_WATCH.reset_over()
                snap = hv_guard_snapshot()
                if stm32_clear is not None:
                    snap["stm32_clear"] = stm32_clear
                if vac_kept:
                    snap.update(ok=False, error=vac_kept)
                self._json(snap)
            elif path == "/api/safety":
                # Dead-man watchdog: read the state, or change the rules.
                # POST with any of enabled / active_timeout_s /
                # active_fallback / hv_timeout_s to change them; POST {} or GET
                # just reads. "keepalive": true renews without commanding
                # anything, for a caller legitimately holding a state while it
                # does its own work.
                changed = {}
                if body.get("keepalive"):
                    fids = body.get("filaments")
                    # No list = THIS client's own filaments only (POWER_OWNER),
                    # never everyone's: a monitor's keepalive must not hold up
                    # a crashed client's ACTIVE filament.
                    safety_touch_filaments([int(f) for f in fids] if fids
                                           else owned_filaments(request_owner() or ""))
                    safety_touch_hv()
                    changed["keepalive"] = True
                bad = []
                with _SAFETY_LOCK:
                    if "enabled" in body:
                        _SAFETY["enabled"] = bool(body["enabled"])
                        changed["enabled"] = _SAFETY["enabled"]
                    for key in ("active_timeout_s", "hv_timeout_s"):
                        if key in body:
                            try:
                                v = float(body[key])
                            except (TypeError, ValueError):
                                bad.append(f"{key} must be a number, got {body[key]!r}")
                                continue
                            if v <= 0:
                                bad.append(f"{key} must be positive, got {v} — "
                                           f"use enabled:false to switch the "
                                           f"watchdog off, so that turning it "
                                           f"off is a visible decision")
                                continue
                            _SAFETY[key] = v
                            changed[key] = v
                    if "active_fallback" in body:
                        # A NAME or a number. "sleep" is self-checking in a
                        # config file and a log line; 2 is not, and this field
                        # decides what an unattended filament gets dropped to.
                        st, why = parse_power_state(body["active_fallback"])
                        if st is None:
                            bad.append(f"active_fallback: {why}")
                        elif st.energising:
                            # The fallback must REMOVE power. Allowing an
                            # energising state here would make the watchdog fire
                            # from one hazard into another, which is worse than
                            # not firing at all.
                            bad.append(
                                f"active_fallback {st} is not a de-energising "
                                f"state — the watchdog may only fall back to "
                                f"{PowerState.STOP} or {PowerState.SLEEP}")
                        else:
                            _SAFETY["active_fallback"] = int(st)
                            changed["active_fallback"] = st.name
                if bad:
                    # Snapshot FIRST: it carries its own "ok": True, and
                    # spreading it after the refusal overwrote it -- the reply
                    # said ok=True and carried the reason it had refused.
                    return self._json({**safety_snapshot(), "ok": False,
                                       "error": "; ".join(bad),
                                       "changed": changed}, HTTPStatus.OK)
                self._json({**safety_snapshot(), "changed": changed})
            elif path == "/api/filament-state":
                # TRUE single-board CH_SET_POWER_STATE (0x35, FLAG_SINGLE) — one
                # filament, one frame, no masking/grouping machinery. This is the
                # RP2350's own single-board wire format, distinct from the batched
                # board_mask form /api/filament-prep uses even for a 1-filament
                # call. Use this for isolated single-filament control.
                filament = int(body.get("filament", -1))
                # Parsed defensively: a non-numeric state used to escape as
                # int()'s own "invalid literal for int() with base 10: 'idle'",
                # which names a Python builtin rather than the field or its
                # legal values.
                try:
                    state = int(body.get("state", 0))
                except (TypeError, ValueError):
                    return self._json(
                        {"ok": False, "error": f"state must be an integer 1..6 "
                                               f"({', '.join(f'{v}={n}' for v, n in sorted(POWER_STATE_NAMES.items()))}), "
                                               f"got {body.get('state')!r}"},
                        HTTPStatus.BAD_REQUEST)
                if state < PowerState.STOP or state > PowerState.VOLTAGE:
                    return self._json(
                        {"ok": False, "error": f"state {state} out of range 1..6 "
                                               f"({', '.join(f'{v}={n}' for v, n in sorted(POWER_STATE_NAMES.items()))})"},
                        HTTPStatus.BAD_REQUEST)
                arg = int(body.get("arg", 0))
                # IDLE in voltage mode: {"state": 4, "voltage": true, "arg": mV or
                # 0 = this filament's IDLE voltage from the table}. Sent as the
                # firmware's VOLTAGE(6), recorded as an IDLE (see IDLE_VOLT_NOW).
                idle_v = state == POWER_STATE_IDLE and bool(body.get("voltage"))
                target, err = idle_target_from(body) if idle_v else (None, None)
                if err:
                    return self._json({"ok": False, "filament": filament, "error": err},
                                      HTTPStatus.OK)
                if idle_v and target is not None and arg <= 0:
                    # voltage IDLE at a current: CC IDLE at it first, its voltage is
                    # taken once it holds, then voltage IDLE (see IDLE_V_PENDING)
                    idle_v, arg = False, int(target)
                    idle_v_pending_add([filament], target)
                if idle_v:
                    if arg <= 0:
                        got, err = idle_mv_for([filament])
                        if err:
                            return self._json({"ok": False, "filament": filament, "error": err},
                                              HTTPStatus.OK)
                        arg = int(got[filament])
                    if not (TPS_MIN_OUTPUT_MV <= arg <= IDLE_V_CEILING_MV):
                        return self._json({"ok": False, "filament": filament, "error":
                                           f"voltage IDLE {arg} mV out of range "
                                           f"{TPS_MIN_OUTPUT_MV}..{IDLE_V_CEILING_MV} mV "
                                           f"(the voltage IDLE ceiling)"}, HTTPStatus.OK)
                # Enforcement, not just bookkeeping: ct_simple_control filters its
                # own dead mask before calling, but the GUI, a curl, or anyone
                # else's script does not -- and this backend would happily carry
                # the command out. Shape matches the client's contract
                # ({"ok": False, "dead": True}) so both layers look the same.
                if state in ENERGISING_STATES and filament in dead_fids():
                    with _DEAD_LOCK:
                        why = dict(DEAD_FIDS.get(filament) or {})
                    return self._json({"ok": False, "dead": True, "filament": filament,
                                       "error": f"filament {filament} is marked dead", "marked": why},
                                      HTTPStatus.OK)
                # SLEEP on a dead filament becomes STOP -- see DEAD_SLEEP_IS_STOP.
                dead_stopped = state == POWER_STATE_SLEEP and filament in dead_fids()
                if dead_stopped:
                    state, arg = int(POWER_STATE_STOP), 0
                # ACTIVE only from IDLE — see the ladder guard. Refused, not
                # filtered: a single-filament call has nothing to fall back to.
                if state == POWER_STATE_ACTIVE and arg < ACTIVE_FLOOR_MA:
                    return self._json({"ok": False, "below_active_floor": True,
                                       "filament": filament, "error":
                                       f"ACTIVE {arg} mA is below the "
                                       f"{ACTIVE_FLOOR_MA} mA floor (the idle "
                                       f"operating current) — promoting to ACTIVE "
                                       f"must not lower the current"},
                                      HTTPStatus.OK)
                # The mirror of the floor above, and the reason it is a refusal
                # rather than a clamp: the firmware already clamps this one
                # SILENTLY, so passing it through returns ok for a current that
                # will never be reached.
                if state == POWER_STATE_IDLE and not idle_v and arg > IDLE_CEILING_MA:
                    return self._json({"ok": False, "above_idle_ceiling": True,
                                       "filament": filament,
                                       "idle_ceiling_mA": IDLE_CEILING_MA, "error":
                                       f"IDLE {arg} mA is above the "
                                       f"{IDLE_CEILING_MA} mA ceiling — the RP2350 "
                                       f"would silently clamp it to "
                                       f"{IDLE_CEILING_MA} and report success, so a "
                                       f"wait for {arg} mA would never finish. Ask "
                                       f"for {IDLE_CEILING_MA} or less, or use "
                                       f"ACTIVE if you need more"},
                                      HTTPStatus.OK)
                timed, err = _parse_timed_active(body, state, [filament], allow_voltage=True)
                if err:
                    return self._json({"ok": False, "filament": filament, "error": err},
                                      HTTPStatus.OK)
                # Timed VOLTAGE = heating without the CC loop. The firmware
                # clamps an over-cap voltage SILENTLY, so ask for more than the
                # rig's cap is refused here, like an over-ceiling IDLE.
                heat_v = state == POWER_STATE_VOLTAGE and timed is not None
                if heat_v and not (TPS_MIN_OUTPUT_MV <= arg <= VCAP_WANT["mv"]):
                    return self._json({"ok": False, "filament": filament, "error":
                                       f"VOLTAGE {arg} mV out of range "
                                       f"{TPS_MIN_OUTPUT_MV}..{VCAP_WANT['mv']} mV (the "
                                       f"rig's voltage cap) -- the firmware would clamp "
                                       f"it silently"}, HTTPStatus.OK)
                if state == POWER_STATE_ACTIVE or heat_v:
                    # One cheap single-board 0x3A (the CC cache, no I2C) so the
                    # guard tests where the filament IS, not only what it was told.
                    arr, arr_known, cur_ma, tgt_ma = None, False, None, None
                    _c0, _ch, _p, _ = filament_to_board(filament)
                    _lk = CONTROLLERS.get((_c0 + 1) if _c0 is not None else 0)
                    if _lk and _lk.client.connected:
                        try:
                            ent = read_cached_telemetry_one(_lk, _c0, filament).get(filament)
                            if ent and "arrival" in ent:
                                arr, arr_known = ent.get("arrival"), True
                                cur_ma, tgt_ma = ent.get("current_mA"), ent.get("target_mA")
                        except Exception as exc:
                            note_failure("_do_post: read_cached_telemetry_one(_lk, _c0, filament).get", exc)   # unreadable -> fall back to the state-only check
                    why = ladder_blocks_active(filament, arr, arr_known, cur_ma, tgt_ma)
                    if why:
                        # Every refusal carries the board's measured voltage and
                        # current, so whoever reads it can judge for themselves:
                        # refusing alone left filament 8 (2026-10-08) looking like
                        # a slow warm-up when its output had never come up. When
                        # the reading points at a cause, that is named too.
                        board, cause = _cold_board_cause(filament)
                        reading = _board_reading_text(filament, board)
                        if cause and why.startswith("not warm yet"):
                            why = f"{cause} -- {why}"
                        elif reading:
                            why = f"{why} [measured {reading}]"
                        what = "ACTIVE" if state == POWER_STATE_ACTIVE else "timed VOLTAGE"
                        log.warning("filament-state: refused %s for %d — %s", what, filament, why)
                        out = {"ok": False, "ladder_blocked": True, "filament": filament,
                               "error": f"filament {filament} may not go to {what}: {why}"}
                        if board:
                            out["board"] = board
                        return self._json(out, HTTPStatus.OK)
                cid0, ch, pos, _ = filament_to_board(filament)
                if cid0 is None or ch is None:
                    return self._json({"ok": False, "error": f"filament {filament} has no board"}, HTTPStatus.OK)
                cid = cid0 + 1
                link = CONTROLLERS.get(cid)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": f"controller {cid} not connected"}, HTTPStatus.OK)
                # FAIL CLOSED. This asks "is a schedule firing right now?"
                # before changing one filament's power state. Swallowing the
                # error meant a guard that could not run was a guard that
                # passed -- the one case where the answer matters most is
                # exactly when the link is sick enough to fail the read.
                try:
                    st = shv_status_retry(link)
                except Exception as exc:
                    return self._json(
                        {"ok": False, "error": f"cannot confirm controller {cid} is "
                                               f"not running a schedule ({exc}); "
                                               f"refusing rather than assuming idle"},
                        HTTPStatus.OK)
                if st and st.get("state") == 2:
                    # SOFTWARE SCAN PATCH (scan_view, 2026-10-26): a running
                    # schedule's OWN filaments may be raised to VOLTAGE / dropped
                    # to IDLE mid-run, when the caller says so (in_run) -- that
                    # is how the host pre-heats the next filaments with arrival
                    # feedback. Everything else still waits for the disarm, and
                    # every guard above (dead, ladder, cap, timed) already ran.
                    own = any(filament in fids for fids in LOADED_EMIT_FIDS.values())
                    if not (body.get("in_run") and own
                            and state in (POWER_STATE_IDLE, POWER_STATE_VOLTAGE)):
                        return self._json({"ok": False, "error": "running — disarm first"
                                           + (" (in_run covers only IDLE/VOLTAGE on the "
                                              "running schedule's own filaments)"
                                              if body.get("in_run") else "")}, HTTPStatus.OK)
                # Last, after every request-level check above (dead, floor,
                # ceiling, cap, ladder, run): the vacuum is the state of the
                # machine, not of this request, and those refusals say more.
                vr = None
                if state in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE):
                    vr = heat_refusal(f"heating filament {filament} to {power_state_name(state)}")
                elif state in (POWER_STATE_STANDBY, POWER_STATE_IDLE):
                    vr = vacuum_heat_refusal(f"filament {filament} to {power_state_name(state)}")
                if vr:
                    return self._json({"ok": False, "error": vr, "vacuum": vacuum_snapshot()},
                                      HTTPStatus.OK)
                wire_state = POWER_STATE_VOLTAGE if idle_v else state
                ft, flags, payload = build_payload("CH_SET_POWER_STATE", {
                    "channel": ch, "mux_port": pos, "state": wire_state, "arg": arg,
                })
                try:
                    resp = link.client.send_request(ft, payload, flags=flags, timeout=3.0)
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
                raw = resp.get("raw") if isinstance(resp, dict) else None
                applied = bool(raw and len(raw) >= 4 and raw[3] == 1)
                if applied:
                    note_power_state([filament], wire_state, {filament: arg}, idle_v=idle_v)
                out = {"ok": _status_ok(resp) and applied, "filament": filament,
                       "controller": cid, "channel": ch, "mux_port": pos,
                       "state": state, "arg": arg}
                if idle_v:
                    out["idle_voltage"], out["idle_mv"] = True, arg
                if not out["ok"]:
                    # Without this the result had no error at all and the audit
                    # line read just "failed" (filament 11 -> IDLE, 2026-10-28).
                    # The reply does not say WHICH step failed; ccstat on that
                    # RP2350's USB console does (1 rail/EN, 2 output enable,
                    # 3 REF target, 4 refused).
                    st_txt = resp.get("status") if isinstance(resp, dict) else None
                    out["error"] = (f"P{cid} CH{ch + 1}.{pos + 1} did not apply "
                                    f"{power_state_name(state)} (firmware status {st_txt}, "
                                    f"raw {raw}): an I2C step of the transition failed -- "
                                    f"ccstat on that RP2350 names the step")
                if applied and timed:
                    set_active_deadlines([filament], timed["active_s"], timed["idle_ma"])
                    out["active_s"] = timed["active_s"]
                    back = timed["idle_ma"][filament]
                    out["then_idle_mv" if isinstance(back, IdleMv) else "then_idle_ma"] = int(back)
                if dead_stopped:
                    out["dead_stopped"] = True
                    out["note"] = (f"filament {filament} is marked dead: STOPped "
                                   f"instead of SLEEP, which would power its rail")
                self._json(out)
            elif path == "/api/filament-prep":
                # CT-scan prep ladder — apply one PowerState to a batch of
                # filaments across BOTH connected controllers. Refused while a
                # schedule is running (would fight the executor's heating).
                # Parsed defensively: a non-numeric state used to escape as
                # int()'s own "invalid literal for int() with base 10: 'idle'",
                # which names a Python builtin rather than the field or its
                # legal values.
                try:
                    state = int(body.get("state", 0))
                except (TypeError, ValueError):
                    return self._json(
                        {"ok": False, "error": f"state must be an integer 1..6 "
                                               f"({', '.join(f'{v}={n}' for v, n in sorted(POWER_STATE_NAMES.items()))}), "
                                               f"got {body.get('state')!r}"},
                        HTTPStatus.BAD_REQUEST)
                if state < PowerState.STOP or state > PowerState.VOLTAGE:
                    return self._json(
                        {"ok": False, "error": f"state {state} out of range 1..6 "
                                               f"({', '.join(f'{v}={n}' for v, n in sorted(POWER_STATE_NAMES.items()))})"},
                        HTTPStatus.BAD_REQUEST)
                filaments = body.get("filaments")   # None = all populated boards
                currents = body.get("currents") or {}
                default_arg = int(body.get("arg", 0))
                channels = body.get("channels") or DEFAULT_CHANNELS
                timed, err = _parse_timed_active(body, state, filaments)
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                vr = None
                if state in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE):
                    vr = heat_refusal(f"heating to {power_state_name(state)}")
                elif state in (POWER_STATE_STANDBY, POWER_STATE_IDLE):
                    vr = vacuum_heat_refusal(f"heating to {power_state_name(state)}")
                if vr:
                    return self._json({"ok": False, "error": vr, "vacuum": vacuum_snapshot()},
                                      HTTPStatus.OK)
                results = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        st = shv_status_retry(link)
                        if st and st.get("state") == 2:
                            results[str(cid)] = {"ok": False, "error": "running — disarm first"}
                            continue
                        results[str(cid)] = prep_filaments(link, cid - 1, state, filaments,
                                                           currents, default_arg, channels,
                                                           allow_dead=bool(body.get("allow_dead")),
                                                           idle_v=bool(body.get("voltage")))
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": str(exc)}
                if not results:
                    return self._json({"ok": False, "error": "no controller connected"}, HTTPStatus.OK)
                failed = [int(f) for r in results.values() for f in (r.get("failed") or [])]
                applied = sum(int(r.get("applied") or 0) for r in results.values())
                # Reconcile the ORIGINAL request against what every connected
                # controller actually claimed (prep_filaments()'s "touched"). A
                # filament can legitimately be "not_this_controller" for controller
                # A while being claimed by controller B -- that's normal, not an
                # error. It's only a real, reportable exclusion if NO connected
                # controller ends up touching it: its home controller isn't
                # connected, or MAPPING has no slot for it at all. Silently
                # shrinking "total"/"applied" with no trace of this was the actual
                # bug being fixed here -- a caller could request N filaments, have
                # fewer than N actually attempted, and still see ok:true with no
                # indication anything was skipped.
                # A dead filament its controller skipped ON PURPOSE was handled,
                # not lost: counting it as excluded failed every "all" batch
                # that included one, blaming "no board answers".
                touched = {int(f) for r in results.values()
                           for f in (r.get("touched") or []) + (r.get("dead_stopped") or [])
                           + (r.get("dead_skipped") or [])}
                excluded = ([int(f) for f in filaments if int(f) not in touched]
                            if filaments is not None else [])
                blocked = sorted(int(f) for r in results.values()
                                 for f in (r.get("ladder_blocked") or []))
                out = {"ok": all(r.get("ok") for r in results.values()) and not excluded,
                       "results": results, "failed": failed, "applied": applied,
                       "excluded": excluded}
                if timed:
                    landed = [int(f) for r in results.values() for f in (r.get("landed") or [])]
                    set_active_deadlines(landed, timed["active_s"], timed["idle_ma"])
                    out["active_s"] = timed["active_s"]
                    backs = {f: timed["idle_ma"][f] for f in landed}
                    out["then_idle_ma"] = {str(f): int(b) for f, b in backs.items()
                                           if not isinstance(b, IdleMv)}
                    mv_backs = {str(f): int(b) for f, b in backs.items() if isinstance(b, IdleMv)}
                    if mv_backs:
                        out["then_idle_mv"] = mv_backs
                if blocked:
                    out["ladder_blocked"] = blocked
                # One readable sentence for people (the lists stay for programs);
                # a failed batch carries it as `error`, so nothing reads just
                # "failed" any more.
                summary = _prep_summary(state, filaments, out, results)
                out["error" if not out["ok"] else "summary"] = summary
                self._json(out)
            elif path == "/api/ocp-threshold":
                # Per-board TPS55289 IOUT_LIMIT (steady-state OCP threshold, mA)
                # for a batch of filaments across BOTH connected controllers.
                # body: {filaments: [...]|None, threshold_ma: int}. No native
                # batch opcode exists — loops one frame per filament.
                try:
                    threshold_ma = int(body.get("threshold_ma"))
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "threshold_ma required"}, HTTPStatus.OK)
                # Range-check here rather than letting struct raise: an
                # out-of-range value surfaced as "int too big to convert",
                # which names a Python detail instead of the actual limit, and
                # arrived buried in a per-controller results entry.
                if not (0 <= threshold_ma <= U16_MAX):
                    return self._json(
                        {"ok": False, "error": f"threshold_ma {threshold_ma} out of "
                                               f"range 0..65535 (TPS55289 IOUT_LIMIT "
                                               f"is a 16-bit field); nothing written"},
                        HTTPStatus.BAD_REQUEST)
                filaments = body.get("filaments")   # None = all populated boards
                results = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        results[str(cid)] = set_ocp_threshold_batch(link, cid - 1, filaments, threshold_ma)
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": str(exc)}
                if not results:
                    return self._json({"ok": False, "error": "no controller connected"}, HTTPStatus.OK)
                failed = [int(f) for r in results.values() for f in (r.get("failed") or [])]
                applied = [int(f) for r in results.values() for f in (r.get("applied") or [])]
                # See /api/hv-grid for why this reconciliation exists. OCP is a
                # protection setting, so "asked for, never written, reported ok"
                # is the worst of the three places this pattern appeared.
                excluded = []
                if filaments is not None:
                    touched = {int(f) for r in results.values() for f in (r.get("touched") or [])}
                    excluded = [int(f) for f in filaments if int(f) not in touched]
                self._json({"ok": all(r.get("ok") for r in results.values()) and not excluded,
                            "results": results, "failed": failed, "applied": applied,
                            "excluded": excluded})
            elif path == "/api/ocp-startup":
                # Global per-controller two-stage OCP floor (CH_STARTUP_OCP,
                # 0x37) — NOT per-board. STARTUP rides the cold inrush on
                # turn-on; STEADY applies ~2 s later for close-in protection.
                # body: {controller, startup_ma, steady_ma (optional)}.
                cid = int(body.get("controller", MASTER))
                link = CONTROLLERS.get(cid)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": f"controller {cid} not connected"}, HTTPStatus.OK)
                try:
                    startup_ma = int(body.get("startup_ma"))
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "startup_ma required"}, HTTPStatus.OK)
                # Range-checked before packing: _u16 on a negative raised
                # struct's own "can't convert negative int to unsigned", which
                # names the packer rather than the field or its limit.
                steady_ma = int(body["steady_ma"]) if "steady_ma" in body else None
                out_of_range = {n: v for n, v in (("startup_ma", startup_ma),
                                                  ("steady_ma", steady_ma))
                                if v is not None and not (0 <= v <= U16_MAX)}
                if out_of_range:
                    return self._json(
                        {"ok": False, "error": f"out of range 0..65535: "
                                               f"{out_of_range}; nothing written"},
                        HTTPStatus.BAD_REQUEST)
                # CH_STARTUP_OCP (0x37) wire format: [] get, [mA16] set startup
                # only, [mA16,mA16] set both — build_payload only covers the
                # 2-byte set form, so build the frame directly here.
                payload = _u16(startup_ma)
                if steady_ma is not None:
                    payload += _u16(steady_ma)
                try:
                    resp = link.client.send_request(CH_STARTUP_OCP, payload, flags=0, timeout=2.0)
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
                raw = resp.get("raw") if isinstance(resp, dict) else None
                ok = bool(raw) and raw[0] == 0 and len(raw) >= STARTUP_OCP_REPLY_LEN
                self._json({"ok": ok, "controller": cid,
                            "startup_ma": _le(raw, 1, 2) if ok else None,
                            "steady_ma": _le(raw, 3, 2) if ok else None})
            elif path == "/api/hv-grid":
                # ISO HV-grid switch toggle for a batch of filaments (or every
                # populated board) across BOTH connected controllers. body:
                # {filaments: [...]|None, on: bool, force: bool=true}.
                # force=true bypasses firmware fault/verify checks — same
                # semantics as the GUI's Force checkbox; use when the switch
                # feedback is unreliable or the filament is known-shorted.
                # Dead filaments are enforced in hv_grid_set() itself, not left
                # to callers: clients that filter (ct_simple_control) just never
                # reach it, and clients that do not (the GUI, a curl) are stopped
                # there rather than energising a filament someone disabled.
                on = bool(body.get("on"))
                force = bool(body.get("force", True))
                filaments = body.get("filaments")   # None = all populated boards
                # An index outside 0..95 was landing in "not_this_controller",
                # i.e. reported as belonging to the OTHER power rather than as
                # not existing -- and the top-level error came back empty, so
                # the caller saw ok=False with nothing to read.
                if filaments is not None:
                    oor = [f for f in filaments if not (0 <= int(f) < FILAMENT_COUNT)]
                    if oor:
                        return self._json(
                            {"ok": False, "results": {}, "excluded": oor,
                             "error": f"filament(s) {oor} outside 0..{FILAMENT_COUNT - 1}"},
                            HTTPStatus.BAD_REQUEST)
                results = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        results[str(cid)] = hv_grid_set(link, cid - 1, filaments, on, force)
                    except Exception as exc:
                        results[str(cid)] = {"ok": False, "error": str(exc)}
                if not results:
                    return self._json({"ok": False, "error": "no controller connected"}, HTTPStatus.OK)
                applied = [f for r in results.values() for f in (r.get("applied") or [])]
                failed = [f for r in results.values() for f in (r.get("failed") or [])]
                mismatched = [f for r in results.values() for f in (r.get("mismatched") or [])]
                # Reconcile what was ASKED FOR against what any controller actually
                # touched -- same treatment /api/filament-prep already has. Without
                # it a filament belonging to a DISCONNECTED controller is dropped by
                # every loop iteration and the call returns ok:True having done
                # nothing. On an HV-off request that reads as "grid is clear" when
                # it isn't. Only meaningful when the caller named filaments; None
                # means "every populated board", which excludes nothing by
                # definition.
                # Dead filaments skipped on purpose (grid ON) were handled, not
                # lost -- the same rule as /api/filament-prep.
                excluded = []
                if filaments is not None:
                    touched = {int(f) for r in results.values()
                               for f in (r.get("touched") or []) + (r.get("dead_skipped") or [])}
                    excluded = [int(f) for f in filaments if int(f) not in touched]
                out = {"ok": all(r.get("ok") for r in results.values()) and not excluded,
                       "results": results, "applied": applied, "failed": failed,
                       "excluded": excluded}
                if mismatched:
                    out["mismatched"] = mismatched
                if not out["ok"]:
                    # One readable sentence, as for filament-prep.
                    rows: dict = {}
                    probs = ([f"{_board_word(f)}: {_why_not_applied(f, rows)}" for f in failed]
                             + [f"{_board_word(f)}: switch did not read back as commanded"
                                for f in mismatched]
                             + [f"{_board_word(f)}: not sent — {_why_not_applied(f, rows)}"
                                for f in excluded]
                             + [f"Power {c}: {r['error']}" for c, r in sorted(results.items())
                                if r.get("error")])
                    out["error"] = (f"HV grid {'ON' if on else 'OFF'}: {len(applied)} applied. "
                                    f"{len(probs)} problem(s): " + "; ".join(probs[:MSG_PROBLEMS_SHOWN])
                                    + (f"; and {len(probs) - MSG_PROBLEMS_SHOWN} more" if len(probs) > MSG_PROBLEMS_SHOWN else "")
                                    + ".")
                # Dead-man timer. A close that failed or did not verify may
                # still have closed, so it counts as closed; an open counts
                # only where it applied.
                if on:
                    note_grid_commanded(True, applied + failed + mismatched)
                else:
                    note_grid_commanded(False, [f for f in applied if f not in mismatched])
                self._json(out)
            elif path == "/api/calibration/save":
                # Persist an emission-current calibration to the host disk (JSON +
                # flat CSV). body: {name, params, curves:{filament:[{heatA,mA,peak}]}}.
                data = body.get("data") or body
                name = "".join(c for c in str(body.get("name", "emission_calibration")) if c.isalnum() or c in "._-") or "calibration"
                CALIB_DIR.mkdir(exist_ok=True)
                ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
                base = CALIB_DIR / f"{name}_{ts}"
                base.with_suffix(".json").write_text(json.dumps(data, indent=2), encoding="utf-8")
                curves = data.get("curves") or {}
                cols: list[str] = []        # union of point fields, in first-seen order
                for curve in curves.values():
                    for pt in curve:
                        for k in pt:
                            if k not in cols:
                                cols.append(k)
                # Written through csv.writer, NOT by joining on commas: a point
                # field may legitimately contain a comma (a free-text note, a
                # list), and hand-joining silently splits that value across
                # columns -- every later row field shifts by one, so the file
                # still parses and every number in it is attributed to the wrong
                # column. Quoting is the difference between a corrupt file and
                # one that says what it means.
                with base.with_suffix(".csv").open("w", newline="") as fh:
                    w = csv.writer(fh)
                    w.writerow(["filament"] + cols)
                    for fil, curve in sorted(curves.items(), key=lambda kv: int(kv[0])):
                        for pt in curve:
                            # A JSON null -> EMPTY cell, not the string "None".
                            # The GUI sends mA null for a point it could not
                            # measure (no pulse event, or an event with
                            # background_n 0, so the current would have been ~32
                            # mA of pure offset); "None" in a numeric column
                            # parses as garbage or, worse, gets cleaned to 0
                            # downstream, which is the fabricated reading this
                            # null exists to avoid.
                            w.writerow([fil] + ["" if pt.get(k) is None else pt.get(k)
                                                for k in cols])
                self._json({"ok": True, "json": str(base.with_suffix(".json")),
                            "csv": str(base.with_suffix(".csv")), "filaments": len(data.get("curves") or {})})
            elif path == "/api/present":
                # I2C presence scan per connected controller (read-only, safe any time).
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        out[str(cid)] = run_chip_health(link)
                    except Exception as exc:
                        out[str(cid)] = {"present_error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/selftest":
                # TCA9554 toggle self-test — drives pins, so refuse while a
                # schedule is running on that controller.
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        st = shv_status_retry(link)
                        if st and st.get("state") == 2:
                            out[str(cid)] = {"selftest_error": "controller is running a schedule — disarm first"}
                            continue
                        res = run_chip_health(link)
                        res.update(run_self_test(link))
                        out[str(cid)] = res
                    except Exception as exc:
                        out[str(cid)] = {"selftest_error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/diagnosis":
                # Deep I2C diagnosis per connected controller (read-only, ~300 ms).
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        res = {"channel_mask": SCAN_MASK, "fw_channel_mask": read_channel_mask(link)}
                        res.update(run_diagnosis(link))
                        out[str(cid)] = res
                    except Exception as exc:
                        out[str(cid)] = {"error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/tca9554-read":
                # Full per-channel TCA9554 register dump per controller (0x61).
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        out[str(cid)] = run_tca9554_read(link)
                    except Exception as exc:
                        out[str(cid)] = {"tca9554_error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/filament-order":
                # {"order": [96 ints]} to set, {"order": null} to clear back to
                # identity. Validated here too -- every other client reads this
                # back, so a non-permutation stored here corrupts all of them.
                global FILAMENT_ORDER, ORDER_SET_BY, ORDER_SET_AT, ORDER_REV
                order = body.get("order")
                why = None if order is None else order_validate(order)
                if why:
                    self._json({"ok": False, "error": f"bad order: {why}"})
                else:
                    new_order = (None if order is None
                                 or list(map(int, order)) == list(range(FILAMENT_COUNT))
                                 else [int(v) for v in order])
                    with _ORDER_LOCK:
                        before = (FILAMENT_ORDER, ORDER_SET_BY, ORDER_SET_AT)
                        FILAMENT_ORDER = new_order
                        ORDER_SET_BY = self._client()
                        ORDER_SET_AT = time.monotonic()
                        try:
                            _order_save()
                            err = None
                        except OSError as exc:
                            # Not saved -> not set. Applying it in memory while
                            # telling the caller it failed is what left two
                            # clients on different orders.
                            FILAMENT_ORDER, ORDER_SET_BY, ORDER_SET_AT = before
                            err = exc
                        if err is None and FILAMENT_ORDER != before[0]:
                            ORDER_REV += 1
                    if err is not None:
                        log.warning("filament order NOT changed (could not save it): %s", err)
                        self._json({"ok": False, "error": f"filament order not changed: could "
                                                          f"not save it ({err}); the order in "
                                                          f"force is unchanged",
                                    "order": order_snapshot()})
                    else:
                        if order is None:
                            log.info("filament order cleared to identity by %s", self._client())
                        else:
                            swapped = sum(1 for i, v in enumerate(order) if int(v) != i)
                            log.info("filament order set by %s (%d entries differ from identity)",
                                     self._client(), swapped)
                        self._json(order_snapshot())
            elif path == "/api/filament-notes":
                # body: {fid, note}; an empty note deletes it. No hardware.
                self._json(filament_note_set(body.get("fid"), body.get("note"), self._client()))
            elif path == "/api/rp2350-reset":
                # body: {controller: 1|2, restore: true}. Full-chip reset via the ESP32's
                # RUN pin, then the heating walked back up (see rp2350_reset_start).
                try:
                    cid = int(body.get("controller"))
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "controller must be 1 or 2"}, HTTPStatus.OK)
                self._json(rp2350_reset_start(cid, self._client(body), bool(body.get("restore", True))))
            elif path == "/api/vg-ignore":
                # body: {op: add|remove, controller, switch: "CH1.2", reason}. No hardware.
                self._json(vg_ignore_set(str(body.get("op", "add")).lower(), body.get("controller"),
                                         body.get("switch"), body.get("reason"), self._client()))
            elif path == "/api/dead-fids":
                # Mark filaments as must-not-energise, or clear them. FID space.
                # body: {op: "set"|"add"|"remove", fids: [...], reason: str}
                #
                # Clearing is deliberately as explicit as marking: nothing in this
                # backend ever clears an entry on its own (see DEAD_FIDS), so the
                # only way a filament comes back is a person saying so here.
                op = str(body.get("op", "add")).lower()
                if op not in ("set", "add", "remove"):
                    return self._json({"ok": False, "error": "op must be set|add|remove"},
                                      HTTPStatus.OK)
                raw_fids = body.get("fids")
                if not isinstance(raw_fids, list):
                    return self._json({"ok": False, "error": "fids must be a list"},
                                      HTTPStatus.OK)
                try:
                    fids = [int(f) for f in raw_fids]
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "fids must be integers"},
                                      HTTPStatus.OK)
                bad = [f for f in fids if not 0 <= f < FILAMENT_COUNT]
                if bad:
                    # Reject the whole call rather than applying the valid part: a
                    # half-applied safety mask is worse than a refused one, because
                    # the caller believes all of it landed.
                    return self._json({"ok": False, "error": f"fids outside 0..{FILAMENT_COUNT - 1}: {bad}"},
                                      HTTPStatus.OK)
                reason = str(body.get("reason", "")).strip()
                if op in ("set", "add") and not reason:
                    return self._json({"ok": False, "error":
                                       "reason is required when marking a filament dead "
                                       "-- an entry nothing can clear automatically has to "
                                       "say why, or nobody will dare clear it later"},
                                      HTTPStatus.OK)
                entry = {"reason": reason, "by": self._client(),
                         "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
                with _DEAD_LOCK:
                    before = set(DEAD_FIDS)
                    if op == "set":
                        # Replace the SET of dead filaments, not their history: a
                        # filament already dead keeps the reason/by/at it was
                        # marked with. Scripts call set_dead() at every start-up,
                        # and this used to stamp their boilerplate reason over
                        # every entry -- 2026-10-06 every reason read "heat-short
                        # survey ..." and the original ones were gone.
                        kept = {f: DEAD_FIDS[f] for f in fids if f in DEAD_FIDS}
                        # A "set" never drops an entry that carries a written
                        # reason: those are taken off only by an explicit
                        # op "remove". 2026-12-02 a script's set at start-up
                        # dropped 18/19 (grid shorted to focus, marked with a
                        # reason on 11-30) three times, and the run then fired
                        # them -- every one an HV-guard trip.
                        protected = {f: e for f, e in DEAD_FIDS.items()
                                     if f not in set(fids) and _dead_reason_written(e)}
                        DEAD_FIDS.clear()
                        for f in fids:
                            DEAD_FIDS[f] = kept.get(f) or dict(entry)
                        DEAD_FIDS.update(protected)
                    elif op == "add":
                        for f in fids:
                            DEAD_FIDS.setdefault(f, dict(entry))   # keep the ORIGINAL provenance
                    else:
                        for f in fids:
                            DEAD_FIDS.pop(f, None)
                    after = set(DEAD_FIDS)
                    _dead_save()
                added, removed = sorted(after - before), sorted(before - after)
                kept_out = sorted(protected) if op == "set" else []
                if added or removed:
                    log.warning("dead filaments changed by %s: +%s -%s (reason=%r) -> now %s",
                                self._client(), added, removed, reason, sorted(after))
                if kept_out:
                    log.warning("dead filaments: %s's set left out %s, KEPT -- they carry a written "
                                "reason and only op \"remove\" takes them off (%s)", self._client(),
                                kept_out, "; ".join(f"{f}: {DEAD_FIDS[f].get('reason', '')[:DEAD_REASON_LOG_CHARS]}"
                                                    for f in kept_out))
                out = {"ok": True, "space": "fid", "added": added,
                       "removed": removed, "dead": sorted(after)}
                if kept_out:
                    out["kept"] = kept_out
                    out["warning"] = (f"{kept_out} not in this set but KEPT dead: they carry a written "
                                      f"reason; only op 'remove' takes them off")
                return self._json(out, HTTPStatus.OK)

            elif path == "/api/channel-mask":
                # Set the channel enable mask. The HOST poll set (SCAN_MASK) is the
                # real lever — board_snapshot reads INA219 V/I only for these
                # channels, so this is what makes the matrix poll (or stop polling) a
                # channel. We ALSO push it to the firmware (0x34) for completeness,
                # but the firmware ignores its own mask (always scans all 8), so that
                # part is cosmetic.
                # Refuse rather than & 0xFF: a mask of 999 became 0xE7, i.e. a
                # DIFFERENT set of channels than asked for, reported as success.
                raw_mask = int(body.get("mask", SCAN_MASK_DEFAULT))
                if not (0 <= raw_mask <= BYTE_MASK):
                    return self._json(
                        {"ok": False, "error": f"mask {raw_mask} out of range "
                                               f"0..255 (one bit per channel)"},
                        HTTPStatus.BAD_REQUEST)
                mask = raw_mask
                SCAN_MASK = mask
                only = body.get("controller")
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected or (only and int(only) != cid):
                        continue
                    try:
                        resp = link.request(CH_SET_I2C_ENABLE_MASK, bytes([mask]), flags=0)
                        dec = resp.get("decoded") if isinstance(resp, dict) else None
                        out[str(cid)] = {"ok": _status_ok(resp), "mask": (dec or {}).get("mask", mask)}
                    except Exception as exc:
                        out[str(cid)] = {"ok": False, "error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/mux-reset":
                # Pulse TCA9548A reset + re-detect. Power-cutting (outputs drop low).
                out = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        resp = link.request(CH_RESET_MUX, ALL_BOARDS_MASK, flags=0, timeout=LINK_TIMEOUT_LONG_S)
                        out[str(cid)] = {"ok": _status_ok(resp)}
                    except Exception as exc:
                        out[str(cid)] = {"ok": False, "error": str(exc)}
                self._json({"ok": bool(out), "controllers": out})
            elif path == "/api/trigger":
                count = int(body.get("count", 1))
                if count < 1:
                    return self._json(
                        {"ok": False, "error": f"count={count} must be >= 1; nothing "
                                               f"was fired"},
                        HTTPStatus.BAD_REQUEST)
                # /sync/fire. host defaults to the first connected controller.
                count = max(1, int(body.get("count", 1)))
                host = body.get("host")
                if not host:
                    for link in CONTROLLERS.values():
                        if link.client.connected and link.host:
                            host = link.host
                            break
                if not host:
                    return self._json({"ok": False, "error": "no host"}, HTTPStatus.OK)
                fired = 0
                last = {}
                for _ in range(count):
                    last = sync_post_fire(host)
                    if not last.get("ok"):
                        break
                    fired += 1
                self._json({"ok": fired == count, "fired": fired, "last": last})
            elif path == "/api/poll-pause":
                # Pause/resume a controller's background PING for the duration of an
                # exclusive bench op (HV toggle test). body: {controller, paused}.
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.OK)
                link.set_poll_paused(bool(body.get("paused")))
                self._json({"ok": True, "paused": bool(body.get("paused"))})
            elif path == "/api/power-cmd":
                # Direct power-plane command to ONE controller, built via the
                # WiFi GUI's build_command_payload (board/HV/TPS/INA opcodes,
                # single or multi-board). body: {controller, command, ...}.
                cid = int(body.get("controller", 0))
                link = CONTROLLERS.get(cid)
                if not link:
                    return self._json({"ok": False, "error": "bad controller"}, HTTPStatus.OK)
                if not link.client.connected:
                    return self._json({"ok": False, "error": f"{link.name} not connected"}, HTTPStatus.OK)
                refusal, fids, pstate = _raw_power_guard(cid, str(body.get("command", "")), body)
                if refusal:
                    log.warning("/api/power-cmd %s refused: %s", body.get("command"), refusal["error"])
                    return self._json(refusal, HTTPStatus.OK)
                if hv_write_off_masks(str(body.get("command", "")), body) is not None:
                    return self._json(hv_raw_write(link, cid, str(body.get("command", "")), body,
                                                   build_command_payload, LINK_TIMEOUT_MEDIUM_S))
                try:
                    ft, flags, payload = build_command_payload(str(body.get("command", "")), body)
                    resp = link.client.send_request(ft, payload, flags=flags, timeout=LINK_TIMEOUT_MEDIUM_S)
                    verdict, done = _power_reply(cid, str(body.get("command", "")), body, resp, fids)
                    if pstate and done:
                        note_power_state(done, pstate, {f: int(body.get("arg", 0)) for f in done})
                    out = {"response": resp, **verdict}
                    if body.get("_dead_skipped"):
                        out["dead_skipped"] = body["_dead_skipped"]
                        out["warning"] = "left out (marked dead): " + ", ".join(body["_dead_skipped"])
                    self._json(out)
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
            elif path == "/api/adc/ring-start":
                # Arm the STM32 for CONTINUOUS ADC capture and start the
                # ESP32's core-1 task draining DATA_READY blocks into a PSRAM
                # ring (adc_spi.cpp ring_*). The same stream also feeds the
                # STM32 pulse_detector, so /api/pulse-events fills while this
                # runs. body: {rate (Hz, default 1 MSPS)}. Routed to MASTER.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(adc_ring_start(host, int(body.get("rate", ADC_RATE_DEFAULT_SPS))))
            elif path == "/api/adc/ring-stop":
                # Stop the continuous ring capture started by ring-start
                # (also halts the pulse_detector feed it was driving).
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(adc_ring_stop(host))
            elif path == "/api/adc/pulse-arm":
                # Arm the STM32 ADC for pulse-detect ONLY (EVT_PULSE pushed
                # over UART) — no continuous SPI transfer to the ESP32, so it
                # doesn't load WiFi the way ring-start does. Use for per-pulse
                # measurement/calibration where only /api/pulse-events matters.
                # body: {rate (Hz, default 1 MSPS)}. Shares the arm with
                # Record measurement (detector_arm) — see its comment.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(detector_arm(host, int(body.get("rate", ADC_RATE_DEFAULT_SPS)), "stream"))
            elif path == "/api/adc/ready-arm":
                # Arm the pulse-envelope RELAY (and the STM32 detector inside it).
                # Distinct from /api/adc/pulse-arm, which arms only the detector:
                # without the relay, PA4 never moves and nothing gets measured.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                # ONE symmetric pair, in SAMPLES, applied to BOTH sides of the
                # envelope: settle for bg_gap, then average bg_window —
                #   <- gap -><- win ->| envelope |<- win -><- gap ->
                # (the pre-side mean is the one SUBTRACTED from the charge).
                # There is no separate post_bg_gap/post_bg_n any more; a caller
                # still sending those is sending nothing, so say so rather than
                # arming with the defaults and reporting success.
                stale = [k for k in ("post_bg_gap", "post_bg_n") if k in body]
                if stale:
                    return self._json({"ok": False, "error":
                        f"{', '.join(stale)} no longer exist — the background is one symmetric "
                        "pair applied to both sides. Send bg_gap / bg_window."}, HTTPStatus.OK)
                bgg = body.get("bg_gap")
                bgw = body.get("bg_window")
                ttl = body.get("ttl_ms")
                bgg = None if bgg is None else int(bgg)
                bgw = None if bgw is None else int(bgw)
                # Refuse out-of-range, never clamp — the ESP32 and the STM32 both
                # refuse too, and a silently clamped window would average a
                # different number of samples than the one that gets recorded as
                # the request. Checked here as well so the refusal names the
                # limit instead of arriving as a bare device 400.
                # Ranges are the STM32's raw-sample history: window 1..1024,
                # gap 0..3072, and gap+window <= 4096 per side.
                if bgw is not None and not (1 <= bgw <= BG_WINDOW_MAX):
                    return self._json({"ok": False, "error":
                        f"bg_window {bgw} out of range (1..1024 samples)"}, HTTPStatus.OK)
                if bgg is not None and not (0 <= bgg <= BG_GAP_MAX):
                    return self._json({"ok": False, "error":
                        f"bg_gap {bgg} out of range (0..3072 samples)"}, HTTPStatus.OK)
                if bgw is not None and bgg is not None and bgg + bgw > BG_HISTORY_SAMPLES:
                    return self._json({"ok": False, "error":
                        f"bg_gap + bg_window = {bgg + bgw} exceeds the STM32's 4096-sample "
                        "history; one of them has to come down"}, HTTPStatus.OK)
                self._json(adc_ready_arm(host, int(body.get("rate", ADC_RATE_DEFAULT_SPS)),
                                         int(body.get("n_samples", ADC_READY_SAMPLES_DEFAULT)),
                                         bgg, bgw,
                                         None if ttl is None else int(ttl)))
            elif path == "/api/recover":
                # Clear state left behind by an operation that did not finish:
                # a killed script, a backend that exited before its cleanup, a
                # Ctrl-C. Those leave the pulse-envelope relay armed, the STM32
                # CS claimed, or a schedule armed — and every later run then
                # fails with "already armed" or an arm reject that looks like a
                # hardware problem.
                #
                # Reports what it FOUND as well as what it cleared: "nothing was
                # stuck" and "something was stuck and I fixed it" must not look
                # the same, or a recurring leak stays invisible.
                #
                # Deliberately does NOT de-energise filaments by default. Those
                # are the one piece of state where clearing could interrupt
                # somebody's legitimate run, and heat is not what gets a later
                # run stuck. Pass {"stop_heating": true} to include it; either
                # way the energised filaments are reported.
                host, err = self._master_host()
                found: dict[str, Any] = {}
                cleared: list[str] = []
                if not err:
                    try:
                        st = adc_ready_status(host)
                        found["ready_relay"] = st
                        if st.get("armed"):
                            adc_ready_disarm(host)
                            cleared.append("ready_relay (was armed)")
                    except Exception as exc:
                        found["ready_relay"] = {"error": str(exc)}
                else:
                    found["ready_relay"] = {"error": err}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        sh = shv_status_retry(link)
                        found[f"schedule_{cid}"] = ({"state": sh.get("state"),
                                                     "unsafeSlots": sh.get("unsafeSlots")}
                                                    if sh else None)
                        # state 1 = armed, 2 = running. Disarming a RUNNING
                        # schedule is the one thing here that stops work in
                        # progress, so it is reported distinctly.
                        if sh and sh.get("state") in (1, 2):
                            request_retry(link, SHV_DISARM, b"", ok=_status_ok)
                            cleared.append(f"schedule on controller {cid} "
                                           f"(was {'running' if sh.get('state') == 2 else 'armed'})")
                    except Exception as exc:
                        found[f"schedule_{cid}"] = {"error": str(exc)}
                # Energised filaments: always reported, only stopped on request.
                hot: list[int] = []
                unreadable: dict[str, str] = {}
                for cid, link in CONTROLLERS.items():
                    if not link.client.connected:
                        continue
                    try:
                        for fil, ent in (read_cached_telemetry(link, cid - 1) or {}).items():
                            if (ent or {}).get("present"):
                                hot.append(int(fil))
                    except Exception as exc:
                        # Unread is not "nothing energised": it was reported as
                        # an empty list, and a STOP request then stopped nothing.
                        note_failure(f"emergency stop: energised filaments P{cid}", exc)
                        unreadable[str(cid)] = f"{type(exc).__name__}: {exc}"
                found["energised_filaments"] = sorted(hot)
                found["energised_unreadable"] = unreadable or None
                if (hot or unreadable) and bool(body.get("stop_heating")):
                    # A failed emergency STOP must never be silent: this is the
                    # call someone makes BECAUSE something is already wrong, and
                    # reporting the filaments it found while hiding that it could
                    # not stop them is the worst combination available here.
                    stop_errors = {}
                    for cid, link in CONTROLLERS.items():
                        if link.client.connected:
                            try:
                                prep_filaments(link, cid - 1, 1, None)   # STOP
                            except Exception as exc:
                                stop_errors[str(cid)] = str(exc)
                    found["stop_heating_errors"] = stop_errors or None
                    found["stop_heating_ok"] = not stop_errors
                    if stop_errors:
                        found["error"] = (f"STOP failed on controller(s) "
                                          f"{sorted(stop_errors)} — filaments may "
                                          f"still be energised")
                    cleared.append(f"stopped {len(hot)} energised filament(s)")
                if cleared:
                    log.warning("recover by %s: cleared %s", self._client(), cleared)
                self._json({"ok": True, "found": found, "cleared": cleared,
                            "was_stuck": bool(cleared)})

            elif path == "/api/adc/ready-status":
                # Armed / edges relayed. A POST only because everything in this
                # chain is; it reads nothing but ESP32 state. Needed because an
                # arm refused as "already armed" records no owner, so this is
                # the only way to see what is holding it.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(adc_ready_status(host))
            elif path == "/api/adc/ready-renew":
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(adc_ready_renew(host))
            elif path == "/api/adc/ready-disarm":
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(adc_ready_disarm(host))
            elif path == "/api/adc/pulse-disarm":
                # Release Stream's claim on the shared detector arm — see
                # detector_disarm: only actually disarms if Record isn't
                # also using it right now.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(detector_disarm(host, "stream"))
            elif path == "/api/adc/ring-window":
                # Continuous → trigger → retrieve: arm a trigger-aligned window
                # on the running ring (optionally firing SyncOut), download it,
                # and return the samples + the trigger index (pre).
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                pre = max(0, int(body.get("pre", ADC_RING_PRE_DEFAULT)))
                post = max(1, int(body.get("post", ADC_RING_POST_DEFAULT)))
                src = str(body.get("src", "fire"))   # fire (ESP32 GP37) | gp40 (external) | now
                # gp40 blocks for an external edge, so give it (and the HTTP call) longer.
                tmo_ms = int(body.get("timeout_ms", ADC_GP40_TIMEOUT_MS if src == "gp40" else ADC_WINDOW_TIMEOUT_MS))
                w = adc_ring_window(host, pre, post, src, tmo_ms,
                                    timeout=max(ADC_WINDOW_BUDGET_MIN_S, tmo_ms / MS_PER_S + 3.0))
                if not w.get("ok"):
                    return self._json({"ok": False, "error": w.get("error", "window failed")}, HTTPStatus.OK)
                data = adc_ring_window_data(host)
                if not data.get("ok"):
                    return self._json({"ok": False, "error": data.get("error", "window download failed")}, HTTPStatus.OK)
                raw = data["bytes"]
                hdr = {k.lower(): v for k, v in data.get("headers", {}).items()}
                samples = [raw[i] | (raw[i + 1] << BITS_PER_BYTE) for i in range(0, len(raw) - 1, 2)]
                self._json({"ok": True, "samples": samples, "n": len(samples),
                            "pre": int(hdr.get("x-win-pre", w.get("pre", 0)) or 0),
                            "rate_hz": int(hdr.get("x-win-rate-hz", w.get("rate_hz", 0)) or 0),
                            "seq": int(hdr.get("x-win-seq", 0) or 0),
                            "trigger_us": int(w.get("trigger_us", 0) or 0)})
            elif path == "/api/ringpulse/arm":
                # Mode-2 fire-correlated per-pulse: ensure the ring runs, connect
                # the framed esp_cmd client (3334), then RING_PULSE_ARM.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                rs = adc_ring_start(host, max(1, int(body.get("rate", ADC_RATE_DEFAULT_SPS))))
                if not rs.get("ok"):
                    return self._json({"ok": False, "error": f"ring: {rs.get('error') or rs.get('message')}"}, HTTPStatus.OK)
                if not ESPCMD.connect(host):
                    return self._json({"ok": False, "error": f"esp_cmd 3334: {ESPCMD.status().get('error')}"}, HTTPStatus.OK)
                r = ESPCMD.arm(int(body.get("pre", ADC_RING_PRE_DEFAULT)), int(body.get("post", ADC_RING_POST_DEFAULT)),
                               int(body.get("thresh", ADC_ARM_THRESH_DEFAULT)), int(body.get("report", 1)))
                self._json(r if r.get("ok") else {"ok": False, "error": f"arm status {r.get('status')}"})
            elif path == "/api/ringpulse/disarm":
                # Disarm the ESP32's Mode-2 fire-correlated per-pulse capture
                # (RING_PULSE_DISARM over the framed esp_cmd socket, port 3334)
                # that /api/ringpulse/arm armed.
                self._json(ESPCMD.disarm())
            elif path == "/api/record/start":
                # Start the host-side recorder (MeasurementRecorder): arms the
                # STM32 detector (adc_pulse_arm, same as Per-pulse "Stream")
                # and polls /api/pulse-events into a .csv. body: {rate (Hz)}.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                rate = max(1, int(body.get("rate", ADC_RATE_DEFAULT_SPS)))
                self._json(RECORDER.start(host, rate))
            elif path == "/api/record/stop":
                # Stop the recorder — disarms the detector and joins the
                # pulse-event poller from record/start; response carries the
                # final pulse count and file name (fetch via GET /api/record/download).
                self._json(RECORDER.stop())
            elif path == "/api/stm32/ds3502-set":
                # Proxy to `/stm32/ds3502` POST — writes one DS3502 digital-pot
                # wiper (0-127) directly over I2C. body: {ch, wiper}. Raw/manual
                # set; /api/hv/set-v and /api/hv/set-i wrap this with LUT/linear
                # conversion from a physical unit (volts/mA) instead.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                _ch, _w = str(body.get("ch", "ev")), int(body.get("wiper", 0))
                r = stm32_ds3502_set(host, _ch, _w)
                if r.get("ok") and _ch in ("ei", "1"):
                    ei_limit_remember(host, _w, self._client(body))
                self._json(r)
            elif path == "/api/hv/set-v":
                # LUT-based voltage set: chan=emission|focus, volts=magnitude.
                # Loads the calibrated wiper→V LUT, interpolates, writes DS3502.
                # Falls back to linear approximation when no LUT is available.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                raw_chan = str(body.get("chan", "emission"))
                chan = "focus" if raw_chan.startswith("f") else "emission"
                try:
                    mag_v = abs(float(body.get("volts", 0)))
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "invalid volts"}, HTTPStatus.OK)
                wiper, expect_v, method = _lut_wiper_for_v(chan, mag_v)
                r = stm32_ds3502_set(host, _HV_DS_CH[chan], wiper)
                ok = r.get("ok", False)
                out: dict = {"ok": ok, "chan": chan, "wiper": wiper,
                             "expect_v": round(expect_v, 1), "method": method}
                # Out of range: clamped, written anyway, and SAID so -- the
                # project's rule for every clamp.
                if "clamped" in method:
                    out.update(clamped=True, requested_v=round(mag_v, 1),
                               warning=f"{chan} {mag_v:g} V is outside the settable "
                                       f"range; set to {abs(expect_v):.1f} V")
                if not ok:
                    out["error"] = r.get("error") or "DS3502 write failed"
                    # Carry the REASON through, don't flatten it into a generic
                    # failure. "no_device" means the pot is absent -- a caller
                    # must not retry that, and must not read it as "the write
                    # failed", which is what it looked like before this.
                    if r.get("reason"):
                        out["reason"] = r["reason"]
                self._json(out)
            elif path == "/api/hv/set-i":
                # Linear emission-current set: ma=target mA (0–85.7).
                # DS3502 "ei" wiper is linearly proportional to current reference.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                try:
                    ma = abs(float(body.get("ma", 0)))
                except (TypeError, ValueError):
                    return self._json({"ok": False, "error": "invalid ma"}, HTTPStatus.OK)
                wiper = max(0, min(DS3502_WIPER_MAX, round(ma / EM_I_FULL_MA * DS3502_WIPER_MAX)))
                r = stm32_ds3502_set(host, "ei", wiper)
                ok = r.get("ok", False)
                if ok:
                    ei_limit_remember(host, wiper, self._client(body))
                out2: dict = {"ok": ok, "wiper": wiper,
                              "expect_ma": round(wiper / DS3502_WIPER_MAX * EM_I_FULL_MA, 2)}
                # Out of range: clamped to full scale, written anyway, and
                # reported -- never silently.
                if ma > EM_I_FULL_MA:
                    out2.update(clamped=True, requested_ma=round(ma, 2),
                                max_ma=EM_I_FULL_MA,
                                warning=f"emission current {ma:g} mA exceeds the "
                                        f"{EM_I_FULL_MA} mA maximum; set to "
                                        f"{EM_I_FULL_MA} mA")
                if not ok:
                    out2["error"] = r.get("error") or "DS3502 write failed"
                    if r.get("reason"):
                        out2["reason"] = r["reason"]     # see set-v above
                self._json(out2)
            elif path == "/api/stm32/hv-enable":
                # Proxy to `/stm32/hv_enable` — toggles the HV enable GPIO for
                # one channel directly (body: {ch: 'emission'|'focus', on}).
                # Direct pin control, independent of the closed-loop target
                # machinery below.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                _hv_ch, _hv_on = str(body.get("ch", "emission")), bool(body.get("on"))
                preflight = None
                if _hv_on:
                    # ON needs the STM32; OFF always goes out (see _master_stm32_host).
                    _, off_err = self._master_stm32_host()
                    if off_err:
                        return self._json({"ok": False, "error": off_err}, HTTPStatus.OK)
                    vr = vacuum_refusal(f"{_hv_ch} ON")
                    if vr:
                        return self._json({"ok": False, "error": vr, "vacuum": vacuum_snapshot()},
                                          HTTPStatus.OK)
                tripped = _HV_GUARD.get("tripped")
                if _hv_on and tripped:
                    return self._json({"ok": False, "hv_guard": tripped,
                                       "error": "HV guard tripped -- refusing HV ON. "
                                                + tripped.get("message", "")}, HTTPStatus.OK)
                _diag = bool(body.get("allow_gate_stuck")) and _hv_on
                if _diag:
                    # Low-voltage diagnostic of a stuck gate (the MOSFET test): emission
                    # only, and only with the wiper at or below GATE_STUCK_DIAG_MAX_V.
                    w_max = _lut_wiper_for_v("emission", GATE_STUCK_DIAG_MAX_V)[0]
                    w = stm32_ds3502_get(host, "ev") if _hv_ch == "emission" else {}
                    if _hv_ch != "emission" or not w.get("ok") or int(w.get("wiper", WIPER_UNKNOWN)) > w_max:
                        return self._json({"ok": False, "error": (
                            f"allow_gate_stuck is for an emission ON at <= {GATE_STUCK_DIAG_MAX_V:.0f} V "
                            f"only (ch {_hv_ch}, ev wiper {w.get('wiper')}, max {w_max})")}, HTTPStatus.OK)
                if _hv_on:
                    preflight = hv_preflight_switches(f"before {_hv_ch} ON (by {self._client(body)})",
                                                      allow_gate_stuck=_diag)
                    if not preflight["ok"]:
                        return self._json({"ok": False, "error": preflight["error"],
                                           "preflight": preflight}, HTTPStatus.OK)
                # Not watched by the dead-man timer: the rails are only ever
                # turned off by a person (see SAFETY_HV_TIMEOUT_S).
                out = stm32_hv_enable_set(host, _hv_ch, _hv_on)
                # Record the rail as commanded at once: the status poll only
                # updates _HVG_RAILS when it happens to run before a trip, and
                # 2026-11-24 12:38 focus tripped the STM32 guard within 1 s of
                # ON four times -- each recovery saw focus "off" and restored
                # emission only.
                if isinstance(out, dict) and out.get("ok") and _hv_ch in _HVG_RAILS:
                    _HVG_RAILS[_hv_ch] = bool(_hv_on)
                if preflight and (preflight.get("opened") or preflight.get("unchecked")):
                    out = {**out, "preflight": preflight}
                self._json(out)
            elif path == "/api/stm32/hv-set-target":
                # Proxy to `/stm32/hv_set_target` — starts the STM32's closed
                # HV loop for one channel: it steps the DS3502 wiper by
                # max_step per iteration until the ADS1115 reading is within
                # tol counts of target. body: {chan, target (ADC counts), tol,
                # max_step}. Noted elsewhere as unreliable versus the
                # host-side LUT+direct-wiper approach POST /api/hv/set-v uses.
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(stm32_hv_set_target(host, str(body.get("chan", "emission")),
                                               int(body.get("target", 0)), int(body.get("tol", 4)),
                                               int(body.get("max_step", 1))))
            elif path == "/api/stm32/mams-cut":
                # body: {threshold: LSB*samples >= 0}; 0 turns the cut off. Setting
                # a cut is an STM32 command (gated on it being online); the client's
                # mams_cut(mams) does the mA*ms conversion.
                try:
                    thr = int(body["threshold"])
                except (KeyError, TypeError, ValueError):
                    return self._json({"ok": False, "error": "threshold (int, LSB*samples, 0 = off) "
                                       "required"}, HTTPStatus.BAD_REQUEST)
                if thr < 0:
                    return self._json({"ok": False, "error": "threshold must be >= 0"},
                                      HTTPStatus.BAD_REQUEST)
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                r = stm32_mams_cut(host, thr)
                if r.get("ok") and r.get("threshold") == thr:
                    _mams_cut_remember(thr)
                r["backend_keep_threshold"] = MAMS_CUT_WANT["threshold"]
                self._json(r)
            elif path == "/api/stm32/cut-pulse":
                # body: {us: 1..10000} -- PA2 high that long now (wiring test, no HV).
                us = int(body.get("us", 0) or 0)
                if not (1 <= us <= CUT_PULSE_US_MAX):
                    return self._json({"ok": False, "error": "us must be 1..10000"},
                                      HTTPStatus.BAD_REQUEST)
                host, err = self._master_stm32_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(stm32_cut_pulse(host, us))
            elif path == "/api/stm32/hv-clear-target":
                # Proxy to `/stm32/hv_clear_target` — stops the closed HV loop
                # for a channel (body: {chan}); the wiper is left wherever it
                # last stepped to, not reset.
                host, err = self._master_host()
                if err:
                    return self._json({"ok": False, "error": err}, HTTPStatus.OK)
                self._json(stm32_hv_clear_target(host, str(body.get("chan", "emission"))))
            elif path == "/api/hv-lut/save":
                # Persist a HV setpoint LUT (wiper→measured-V) from a Calibrate
                # sweep. body: {chan, points:[{wiper,v}], max_mag}. Writes a stable
                # file (load reads this) plus a dated archive copy.
                chan = "focus" if str(body.get("chan", "")).startswith("f") else "emission"
                pts = body.get("points") or []
                points = [{"wiper": int(p.get("wiper", 0)), "v": float(p.get("v", 0))}
                          for p in pts if isinstance(p, dict)]
                if len(points) < 2:
                    return self._json({"ok": False, "error": "need >=2 LUT points"}, HTTPStatus.OK)
                ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                rec = {"chan": chan, "master": MASTER, "ts": ts, "points": points,
                       "max_mag": float(body.get("max_mag", 0)) or round(max(abs(p["v"]) for p in points), 1)}
                CALIB_DIR.mkdir(exist_ok=True)
                fp = _hv_lut_path(chan)
                fp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
                stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
                (CALIB_DIR / f"hv_lut_p{MASTER}_{chan}_{stamp}.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
                self._json({"ok": True, "path": str(fp), **rec})
            elif path in ("/api/sync/config", "/api/sync/fire", "/api/sync/abort"):
                # Three ESP32-hardware-trigger sub-endpoints for ONE controller
                # (body: {controller, ...}), each proxied to its own bridge —
                # each ESP32 has its own SyncIn/SyncOut GPIO wiring:
                #   sync/config -> POST /sync/config: sets SyncOut edge/width_us,
                #     SyncIn ready_active polarity, ext_trig_edge (fields passed
                #     through as strings, whichever keys are present in body).
                #   sync/fire   -> POST /sync/fire: manually pulses SyncOut once
                #     (bench test / single-shot, distinct from the paced
                #     background train POST /api/sync/simulate drives).
                #   sync/abort  -> POST /sync/abort: cancels any pending
                #     sync-triggered capture/wait on that ESP32.
                link = CONTROLLERS.get(int(body.get("controller", 0)))
                if not link or not link.host:
                    return self._json({"ok": False, "error": "controller not connected"}, HTTPStatus.OK)
                if path == "/api/sync/fire":
                    self._json(sync_post_fire(link.host))
                elif path == "/api/sync/abort":
                    self._json(sync_post_abort(link.host))
                else:
                    fields = {k: str(body[k]) for k in ("sync_out_edge", "sync_out_width_us", "ready_active", "ext_trig_edge") if k in body}
                    self._json(sync_post_config(link.host, fields))
            elif path == "/api/sync/simulate":
                # SIMULATE SCAN: paced, background sync-pulse train over the whole
                # scan. count = the schedule's total triggers; duration_s spreads
                # them over the real scan time (interval_ms = duration_s/count).
                # Fire the head-of-chain controller (default MASTER); the RP2350
                # chain propagates it to the other power.
                cid = int(body.get("controller", MASTER))
                link = CONTROLLERS.get(cid)
                if not link or not link.host:
                    return self._json({"ok": False, "error": "controller not connected"}, HTTPStatus.OK)
                count = int(body.get("count", 1))
                if count < 1:
                    return self._json(
                        {"ok": False, "error": f"count={count} must be >= 1; nothing "
                                               f"was fired. max(1, ...) used to turn a "
                                               f"miscomputed count into one real trigger."},
                        HTTPStatus.BAD_REQUEST)
                if "interval_ms" in body:
                    interval_ms = max(0.0, float(body["interval_ms"]))
                else:
                    dur = max(0.0, float(body.get("duration_s", 0)))
                    interval_ms = (dur * MS_PER_S / count) if (dur > 0 and count > 0) else 0.0
                with _SIM_LOCK:
                    if _SIM_STATE["running"]:
                        return self._json({"ok": False, "error": "simulation already running"}, HTTPStatus.OK)
                    # Claim it ATOMICALLY here (not inside the thread) so two near-
                    # simultaneous starts can't both pass the guard and double-fire.
                    _SIM_STATE.update(running=True, fired=0, count=count, stop=False, controller=cid,
                                      start_ms=None, start_ok=None, start_error=None,
                                      period_us=None)
                # Arm the run recorder with the scheduled filament set so the report
                # can flag any that were scheduled but never reached ACTIVE.
                RUN_RECORDER.start(expect=body.get("expect"),
                                   active_mA=int(body.get("active_mA", RECORDER_ACTIVE_MA_DEFAULT)))
                # Turn on the firmware's CACHED telemetry PUSH (~20 fps, no I2C) on
                # every connected controller so the live view streams during the scan.
                for c2, l2 in CONTROLLERS.items():
                    if l2.client.connected:
                        set_scan_telemetry(l2, c2 - 1, True)
                r = _start_scan_sim(link.host, count, interval_ms)
                if not r.get("ok"):
                    _sim_finish()
                    return self._json({"ok": False, "error": "simulated trigger train refused by the "
                                       f"ESP32: {_SIM_STATE.get('start_error')} -- nothing was fired"},
                                      HTTPStatus.OK)
                threading.Thread(target=_run_scan_sim, args=(link.host, count, interval_ms, cid),
                                 daemon=True).start()
                self._json({"ok": True, "count": count, "interval_ms": interval_ms,
                            "period_us": _sim_period_us(interval_ms), "controller": cid})
            elif path == "/api/live-push":
                # scan_view: {"on": bool} holds/releases the 20 fps telemetry
                # push for a whole view; {"firing": [fid, ...]} says what it is
                # firing right now (served in /api/telemetry's push snapshot).
                global _PUSH_HOLD, _PUSH_FIRING, _PUSH_VIEW
                if isinstance(body.get("view"), dict):
                    _PUSH_VIEW = {"center": body["view"].get("center"),
                                  "filaments": list(body["view"].get("filaments") or [])}
                if "firing" in body:
                    _PUSH_FIRING = [int(x) for x in (body.get("firing") or [])]
                if "on" in body:
                    on = bool(body["on"])
                    _PUSH_HOLD = on
                    if on:
                        for c2, l2 in CONTROLLERS.items():
                            if l2.client.connected:
                                set_scan_telemetry(l2, c2 - 1, True)
                    else:
                        _PUSH_FIRING = []
                        _push_release_later(PUSH_TAIL_S)
                self._json({"ok": True, "hold": _PUSH_HOLD, "firing": _PUSH_FIRING})
            elif path == "/api/filament-perf":
                # Bookkeeping, not hardware: any client may record (see _access).
                # {"clear": "all" | [fid, ...]} drops history (e.g. samples taken
                # by a since-fixed measurement bug).
                if body.get("clear") is not None:
                    self._json(filament_perf_clear(body["clear"]))
                else:
                    self._json(filament_perf_record(body.get("records")))
            elif path == "/api/sync/simulate-stop":
                # Signal the background scan-simulation thread (started by
                # POST /api/sync/simulate) to stop after its current
                # iteration — sets _SIM_STATE.stop; the thread checks this
                # flag between paced sync/fire calls, it does not abort mid-pulse.
                with _SIM_LOCK:
                    _SIM_STATE["stop"] = True
                self._json({"ok": True})
            elif path == "/api/shv":
                # Single entry point for every Simple-HV-schedule engine
                # opcode (SHV_* 0x70-0x82: active-list push/read, table
                # clear/set/info, config set/get, arm/disarm, status, pulse
                # log, capability timing test, heat-table clear/set/info,
                # fault policy, trigger delay) on ONE controller. body:
                # {controller, op, ...op-specific fields} — see shv_op() for
                # the exact wire format and response shape per op.
                if body.get("op") == "trigger_delay":
                    # Rig-wide by design (trigger_delay_all): it must not depend
                    # on which controller the caller happened to name, or on
                    # that one being connected.
                    return self._json(trigger_delay_all(
                        int(body["delay_us"]) if "delay_us" in body else None))
                link = CONTROLLERS.get(int(body.get("controller", 0)))
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": "controller not connected"}, HTTPStatus.OK)
                self._json(shv_op(link, body))
            elif path == "/api/hv-diag165":
                # Raw 165 readback diagnostic (HvDiag165 0x7F).
                # body: {controller, channel, test_byte, settle_ms}
                # response: {ok, channel, test_byte, r0, r1, r2, r3, status}
                cid = int(body.get("controller", 1))
                link = CONTROLLERS.get(cid)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": "controller not connected"}, HTTPStatus.OK)
                channel = int(body.get("channel", 0))
                test_byte = int(body.get("test_byte", HV_DIAG_TEST_BYTE))
                settle_ms = int(body.get("settle_ms", HV_DIAG_SETTLE_MS))
                settle_ms = max(0, min(settle_ms, HV_DIAG_SETTLE_MS_MAX))
                payload = bytes([channel & BYTE_MASK, test_byte & BYTE_MASK, settle_ms & BYTE_MASK])
                raw = link.request(HV_DIAG_165, payload, flags=0, timeout=2.0 + settle_ms * 4 / MS_PER_S).get("raw") or []
                if not raw or raw[0] != 0x00:
                    status_byte = raw[0] if raw else BYTE_MASK
                    # A bare status byte is not an error message: the caller
                    # gets ok=False and no way to know what went wrong short of
                    # reading the firmware's status table.
                    return self._json(
                        {"ok": False, "status": status_byte, "raw": raw,
                         "error": f"ChReadHvDiag165 rejected with status "
                                  f"{status_byte} "
                                  f"({UART_STATUS_NAMES.get(status_byte, 'unknown')})"
                                  f" — check the channel is 0..7"},
                        HTTPStatus.OK)
                self._json({"ok": True, "status": 0,
                            "channel": raw[1] if len(raw) > 1 else channel,
                            "test_byte": raw[2] if len(raw) > 2 else test_byte,
                            "r0": raw[3] if len(raw) > 3 else None,
                            "r1": raw[4] if len(raw) > 4 else None,
                            "r2": raw[HVDIAG_R2_OFF] if len(raw) > HVDIAG_R2_OFF else None,
                            "r3": raw[HVDIAG_R3_OFF] if len(raw) > HVDIAG_R3_OFF else None,
                            # v3 firmware appends the second 165 (MOSFET Vg
                            # feedback) of each read; None = older firmware.
                            "vg": list(raw[HVDIAG_VG_OFF:HVDIAG_VG_END]) if len(raw) >= HVDIAG_VG_END else None})
            elif path == "/api/i2c-scan":
                # Raw I2C address sweep (CH_I2C_SCAN 0x67) -- the remote twin of
                # the RP2350 console 'i2cscan'. body: {controller, channel 0-7,
                # ports: [0..8]} (0 = main bus, 1-8 = behind that mux port).
                cid = int(body.get("controller", 1))
                link = CONTROLLERS.get(cid)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": f"controller {cid} not connected"}, HTTPStatus.OK)
                channel = int(body.get("channel", 0))
                ports = [int(p) for p in (body.get("ports") or [0])]
                if not (0 <= channel < CHANNELS_PER_CONTROLLER) or any(not (0 <= p <= POSITIONS_PER_CHANNEL) for p in ports):
                    return self._json({"ok": False, "error": "channel 0-7, ports 0-8"}, HTTPStatus.BAD_REQUEST)
                out = {}
                for port in ports:
                    raw = link.request(CH_I2C_SCAN, bytes([channel, port]), flags=0, timeout=3.0).get("raw") or []
                    if len(raw) < I2C_SCAN_REPLY_LEN or raw[0] != 0x00:
                        st = raw[0] if raw else None
                        out[str(port)] = {"error": "no reply" if st is None else
                                          f"status {st} ({UART_STATUS_NAMES.get(st, 'unknown')})"}
                        continue
                    bm = raw[I2C_SCAN_BITMAP_OFF:I2C_SCAN_REPLY_LEN]
                    out[str(port)] = {"addrs": [a for a in range(I2C_ADDRESS_COUNT) if bm[a >> 3] & (1 << (a & BIT_IN_BYTE_MASK))]}
                self._json({"ok": all("addrs" in v for v in out.values()),
                            "controller": cid, "channel": channel, "ports": out})
            elif path == "/api/hv-shift-hz":
                # SET-only (HvSetShiftHz 0x80): the 165-readback bit-bang SCK
                # frequency, for signal-integrity testing on long cables.
                # There is no separate "get" request — the firmware always
                # requires a 4-byte set and echoes back the ACTUAL frequency
                # in effect (clamped 100 Hz-2 MHz), which may differ slightly
                # from what was requested. Survives until next reboot.
                # body: {controller, hz}
                cid = int(body.get("controller", MASTER))
                link = CONTROLLERS.get(cid)
                if not link or not link.client.connected:
                    return self._json({"ok": False, "error": f"controller {cid} not connected"}, HTTPStatus.OK)
                try:
                    hz = int(body["hz"])
                except (KeyError, TypeError, ValueError):
                    return self._json({"ok": False, "error": "hz required"}, HTTPStatus.OK)
                if not (HV_SHIFT_HZ_MIN <= int(hz) <= HV_SHIFT_HZ_MAX):
                    # The firmware CLAMPS to 100 Hz..2 MHz and echoes what it
                    # actually installed; asking for 99999999 came back ok=True
                    # at 2 MHz with nothing saying the request was not honoured.
                    return self._json(
                        {"ok": False, "error": f"hz {hz} out of range 100..2000000 "
                                               f"(the firmware clamps silently, so "
                                               f"this is refused instead)"},
                        HTTPStatus.BAD_REQUEST)
                try:
                    resp = link.client.send_request(HV_SET_SHIFT_HZ, _u32(hz), flags=0, timeout=2.0)
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)
                raw = resp.get("raw") if isinstance(resp, dict) else None
                ok = bool(raw) and raw[0] == 0 and len(raw) >= SHIFT_HZ_REPLY_LEN
                self._json({"ok": ok, "controller": cid,
                            "actualHz": _le(raw, 1, 4) if ok else None})
            elif path == "/api/schedule":
                # Stage the scan schedule. For now we just validate + retain it;
                # streaming it to the RP2350B schedule table (0x70-0x7B) lands
                # once a controller is connected.
                rows = body.get("rows", [])
                if not rows:
                    return self._json(
                        {"ok": False, "error": "no rows to stage; staging an empty "
                                               "schedule and reporting success hides "
                                               "the empty build"},
                        HTTPStatus.BAD_REQUEST)
                if len(rows) > SCHEDULE_ROWS_MAX:
                    return self._json({"ok": False, "error": "exceeds 8192 rows"}, HTTPStatus.OK)
                global STAGED_SCHEDULE
                STAGED_SCHEDULE = rows
                self._json({"ok": True, "rows": len(rows)})
            else:
                self._json({"ok": False, "error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # connect failures (refused/timeout) land here
            self._json({"ok": False, "error": str(exc)}, HTTPStatus.OK)

    # --- helpers ------------------------------------------------------------
    def _client(self, body: dict[str, Any] | None = None) -> str:
        """Who is calling. Programs identify themselves with an `X-CT-Client`
        header (or a `client` field in the body) so the lease can tell them
        apart; anything anonymous is identified by its address, which is enough
        for /api/clients and for a lease taken by an ad-hoc script."""
        cid = self.headers.get("X-CT-Client") or (body or {}).get("client")
        cid = str(cid).strip() if cid else ""
        return cid[:CLIENT_ID_MAX_CHARS] if cid else f"anon@{self.client_address[0]}"

    def _lease_guard(self, path: str, body: dict[str, Any], client: str):
        """None when this POST may proceed, else the blocking lease snapshot.
        Only WRITES are gated: every read (is_read_post) passes, as does
        anything that never touches the link (_UNGATED_POSTS)."""
        if path in _UNGATED_POSTS or is_read_post(path, body):
            return None
        held = _lease_blocking(client)
        if held is not None and is_deenergising_post(path, body):
            # Let through, and say so in the audit line: the holder's run was
            # interrupted by someone else, and that must be findable.
            self._audit_note = f"de-energising: let through the lease held by {held['owner']}"
            return None
        return held

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-CT-Client")
        self.send_header("Access-Control-Max-Age", "600")

    def _query(self) -> dict[str, str]:
        q = self.path.split("?", 1)
        out: dict[str, str] = {}
        if len(q) > 1:
            for kv in q[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    out[k] = v
        return out

    def _target_link(self):
        return CONTROLLERS.get(int(self._query().get("controller", "1") or 1))

    def _target_host(self):
        link = self._target_link()
        if not link or not link.client.connected or not link.host:
            return None, "controller not connected"
        return link.host, None

    def _master_link(self):
        return CONTROLLERS.get(MASTER)

    def _master_host(self):
        link = self._master_link()
        if not link or not link.client.connected or not link.host:
            return None, f"master (Power {MASTER}) not connected"
        return link.host, None

    def _master_stm32_host(self):
        """_master_host() for a request the STM32 must ANSWER (ADS reads, HV
        sets, HV ON, detector arms): refused at once when the master's STM32 is
        offline, instead of a 1.5 s timeout-and-retry per call (2026-11-18, the
        rig's STM32 silent 4.8 days; a script read the ADS before every shot).
        Never used for an OFF / disarm: those always go out."""
        host, err = self._master_host()
        if err:
            return host, err
        why = self._master_link().stm32_offline_reason()
        if why:
            return None, f"STM32 offline: {why} -- nothing sent (fire with measure=False)"
        return host, None

    def _read_json(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(n) if n else b""
            body = json.loads(raw or b"{}")
        except (ValueError, json.JSONDecodeError):
            body = {}
        self._audit_body = body
        return body

    def _json(self, obj, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._audit_resp = obj
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.end_headers()
        with _Suppress():
            self.wfile.write(data)

    def _serve_static(self, path: str) -> None:
        if path == "/":
            path = "/index.html"
        file_path = (STATIC_DIR / path.lstrip("/")).resolve()
        if not str(file_path).startswith(str(STATIC_DIR)) or not file_path.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
        }.get(file_path.suffix, "text/plain")
        data = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        with _Suppress():
            self.wfile.write(data)


_HTTP_SERVER: dict = {}
"""{"server": ..., "restart": {cid: host} once one is requested}"""


def _restart_self(keep: dict) -> None:
    """/api/restart's worker: the reply has gone out, so ask the MAIN thread
    to restart. It is done there, not here: stopping serve_forever from this
    thread let main() fall through to its normal exit, and the process ended
    before this thread could relaunch it (2026-09-25)."""
    time.sleep(0.5)
    _HTTP_SERVER["restart"] = dict(keep)
    srv = _HTTP_SERVER.get("server")
    if srv is not None:
        srv.shutdown()          # serve_forever returns in main(), which restarts


def _do_restart(keep: dict, server) -> None:
    """In the main thread, after serve_forever returned: let go of the port and
    the bridges (each accepts ONE client), then run again in this window. The
    new process re-opens `keep` and runs the update check first."""
    os.environ["CT_RECONNECT"] = ",".join(f"{cid}={host}" for cid, host in keep.items())
    os.environ.pop("CT_UPDATED", None)
    os.environ["CT_RESTARTED_FROM"] = str(os.getpid())
    try:
        server.server_close()
    except Exception as exc:
        note_failure("_do_restart: server.server_close", exc)
    # Before letting go of the bridges: nothing in THIS process may take them
    # back (on Windows it stays alive, waiting for the new one). The lock waits
    # out an auto-connect scan already in flight.
    _STOPPING.set()
    series_flush()                      # the plot's last seconds, for the new process
    if _AUTO_LOCK.acquire(timeout=AUTO_LOCK_TIMEOUT_S):
        _AUTO_LOCK.release()
    for link in CONTROLLERS.values():
        try:
            link.disconnect()
        except Exception as exc:
            note_failure("_do_restart: link.disconnect", exc)
    log.warning("=== backend restarting (in place, same window) ===")
    print(f"[ct] backend restarting in this window (pid {os.getpid()}) ...", flush=True)
    logging.shutdown()
    from ct import update as ct_update
    ct_update.restart_in_place()


# ── Voltage-ramp slew rates kept at the rig's setting ────────────────────────
# The RP2350 starts with its own defaults after every reset (fw 5051982+:
# the rig's 1000/4000/4000 mV/s; older firmware 400/1000/2800), so a value set
# once does not stay set. The backend keeps the rig's slew -- SLEW_RIG below
# (below 2 V = the cold start 1000, above/warm 80 % of the ceiling), or
# CT_SLEW_PCT % of every ceiling if that is set, or whatever was last
# SET through /api/cmd CH_SLEW_RATE -- and every SLEW_KEEP_PERIOD_S writes it
# back to any controller that reads differently. A controller that is armed or
# running is skipped (no ramp change mid-run). CT_SLEW_KEEP=0 turns it off.
SLEW_CEILINGS = {"below_mV_per_s": 2000, "above_mV_per_s": 5000, "warm_mV_per_s": 5000}
"""The firmware's slew-rate ceilings (below 2 V, above 2 V, warm restart).
source: RP2350b uart_protocol.md CH_SLEW_RATE (ceilings 2000 / 5000 / 5000).
unit: mV/s."""
SLEW_RIG = {"below_mV_per_s": 1000, "above_mV_per_s": 4000, "warm_mV_per_s": 4000}
"""The rig's slew setting kept after every RP2350 reset.
source: rig setting (fw 5051982+ defaults 1000/4000/4000). unit: mV/s."""
SLEW_KEEP_PERIOD_S = 30.0
"""How often the slew keeper writes the rig setting back to a controller that
reads differently. source: design choice. unit: s."""
_SLEW_KEYS = ("below_mV_per_s", "above_mV_per_s", "warm_mV_per_s")
"""Field names of a CH_SLEW_RATE reply, in wire order."""


def _slew_default_want() -> dict:
    if not os.environ.get("CT_SLEW_PCT"):
        return dict(SLEW_RIG)
    try:
        pct = float(os.environ["CT_SLEW_PCT"])
    except ValueError:
        return dict(SLEW_RIG)
    pct = min(SLEW_PCT_MAX, max(SLEW_PCT_MIN, pct))
    return {k: int(SLEW_CEILINGS[k] * pct / PERCENT) for k in _SLEW_KEYS}


SLEW_WANT: dict = _slew_default_want()
"""The slew rates the backend keeps in force: the rig setting, CT_SLEW_PCT, or the last SET."""


def _slew_decode(resp) -> dict | None:
    raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
    if len(raw) < SLEW_REPLY_LEN or raw[0] != 0:
        return None
    le = lambda o: raw[o] | (raw[o + 1] << BITS_PER_BYTE)
    return {"below_mV_per_s": le(1), "above_mV_per_s": le(3), "warm_mV_per_s": le(SLEW_WARM_OFF)}


def _slew_note_set(resp) -> None:
    got = _slew_decode(resp)
    if got:
        SLEW_WANT.update(got)
        log.info("slew rates set to %s — kept on every controller from now on", got)


def _slew_check_one(link) -> dict:
    """Read one controller's slew; write the rig's if it differs. {before, after}."""
    ft, flags, payload = build_payload("CH_SLEW_RATE", {})
    cur = _slew_decode(link.client.send_request(ft, payload, flags=flags, timeout=2.0))
    if cur is None or cur == SLEW_WANT:
        return {"before": cur, "after": cur}
    ft, flags, payload = build_payload("CH_SLEW_RATE", dict(SLEW_WANT))
    after = _slew_decode(link.client.send_request(ft, payload, flags=flags, timeout=2.0))
    return {"before": cur, "after": after}


VCAP_WANT: dict = {"mv": int(os.environ.get("CT_VCAP_MV", "9500"))}
"""── Output-voltage cap kept at the rig's setting ────────────────────────────
The RP2350 boots with kDefaultVoltageCapMv (11 V from fw 260966c, 13 V
before); the rig runs its own cap
(CT_VCAP_MV, default 9500 -- 2026-10-27, the user's choice; 11000 from
2026-10-13), or whatever was
last SET through /api/cmd CH_VOLTAGE_CAP. Re-written by the slew keeper's tick
to any controller that reads differently (an RP2350 reset restores the
firmware default)."""


def _vcap_decode(resp) -> dict | None:
    raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
    if len(raw) < SLEW_CEILING_REPLY_LEN or raw[0] != 0:
        return None
    return {"mv": raw[1] | (raw[2] << BITS_PER_BYTE), "ceiling_mv": raw[3] | (raw[4] << BITS_PER_BYTE)}


def _vcap_note_set(resp) -> None:
    got = _vcap_decode(resp)
    if got:
        VCAP_WANT["mv"] = got["mv"]
        log.info("voltage cap set to %s mV — kept on every controller from now on", got["mv"])


def _vcap_check_one(link) -> dict:
    """Read one controller's voltage cap; write the rig's if it differs."""
    ft, flags, payload = build_payload("CH_VOLTAGE_CAP", {})
    cur = _vcap_decode(link.client.send_request(ft, payload, flags=flags, timeout=2.0))
    if cur is None or cur["mv"] == VCAP_WANT["mv"]:
        return {"before": cur and cur["mv"], "after": cur and cur["mv"]}
    ft, flags, payload = build_payload("CH_VOLTAGE_CAP", {"millivolts": VCAP_WANT["mv"]})
    after = _vcap_decode(link.client.send_request(ft, payload, flags=flags, timeout=2.0))
    return {"before": cur["mv"], "after": after and after["mv"]}


# ── Per-filament IDLE voltage (voltage-mode IDLE) ──────────────────────────
# What each filament's voltage IDLE holds, in mV. Learned from the filament's
# own load voltage at its CC IDLE (1200 mA on 2026-11-02: 2.1-2.9 V), or set by
# hand; saved, so it survives a restart. FID keys. See IDLE_MV_TABLE.
IDLE_MV_STATE_PATH = STATE_DIR / "idle_voltage.json"
"""File of the per-filament IDLE voltages."""
IDLE_LEARN_SAMPLES = 6
"""Monitor reads taken per IDLE-voltage learn.
source: design choice. unit: reads."""
IDLE_LEARN_GAP_S = 0.5
"""... this far apart"""
IDLE_LEARN_MIN_GOOD = 4
"""in-band reads needed to learn a filament"""


def _idle_mv_load() -> None:
    try:
        d = json.loads(IDLE_MV_STATE_PATH.read_text(encoding="utf-8"))
        got = {int(f): dict(v) for f, v in (d.get("filaments") or {}).items()
               if isinstance(v, dict) and v.get("mV")}
        now_v = {int(f): int(mv) for f, mv in (d.get("at_voltage_idle") or {}).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return
    with _SAFETY_LOCK:
        IDLE_MV_TABLE.clear()
        IDLE_MV_TABLE.update(got)
        # Which were at voltage IDLE when the last backend stopped. Only a
        # claim until the firmware confirms VOLTAGE (_adopt_firmware_power_states
        # drops one it reports in any other state).
        IDLE_VOLT_NOW.clear()
        IDLE_VOLT_NOW.update(now_v)


def _idle_mv_save() -> str | None:
    with _SAFETY_LOCK:
        d = {str(f): v for f, v in sorted(IDLE_MV_TABLE.items())}
        now_v = {str(f): mv for f, mv in sorted(IDLE_VOLT_NOW.items())}
    try:
        STATE_DIR.mkdir(exist_ok=True)
        with _IDLE_MV_SAVE_LOCK:
            tmp = IDLE_MV_STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"filaments": d, "at_voltage_idle": now_v}, indent=1), encoding="utf-8")
            os.replace(tmp, IDLE_MV_STATE_PATH)
        return None
    except OSError as exc:
        log.warning("IDLE voltages not saved (%s) -- they hold until the backend restarts", exc)
        return str(exc)


_IDLE_MV_SAVE_LOCK = threading.Lock()
"""Guards the IDLE-voltage file."""
_idle_mv_load()
IDLE_V_HOOK[0] = _idle_mv_save


def idle_voltage_snapshot() -> dict:
    with _SAFETY_LOCK:
        table = {str(f): dict(v) for f, v in sorted(IDLE_MV_TABLE.items())}
        now_v = {str(f): mv for f, mv in sorted(IDLE_VOLT_NOW.items())}
    return {"ok": True, "filaments": table, "at_voltage_idle": now_v,
            "ceiling_mV": IDLE_V_CEILING_MV}


def idle_voltage_learn(fids=None) -> dict:
    """Learn each filament's IDLE voltage from its own load voltage while it
    holds its CC IDLE: IDLE_LEARN_SAMPLES monitor reads, kept only where the
    firmware says IDLE, this backend commanded that CC IDLE, and the current is
    within IDLE_WARM_TOL_MA (or _FRAC) of the target; the median voltage of at
    least IDLE_LEARN_MIN_GOOD such reads. Everything else is named with why."""
    want = None if fids is None else {int(f) for f in fids}
    samples: dict[int, list] = {}
    for k in range(IDLE_LEARN_SAMPLES):
        if k:
            time.sleep(IDLE_LEARN_GAP_S)
        for cid, link in CONTROLLERS.items():
            if not link.client.connected:
                continue
            rows, meta = monitor_board_rows(cid)
            if not meta.get("fresh"):
                continue
            for r in rows:
                f = MAPPING.filament_for_board(cid - 1, r["channel"], r["mux_port"])
                if f is None or (want is not None and int(f) not in want):
                    continue
                samples.setdefault(int(f), []).append(
                    (r.get("power_state"), r.get("bus_mV"), r.get("current_mA")))
    learned, skipped = {}, {}
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    # The IDLE current each one regulates to: what this backend commanded, or
    # -- after a backend restart, when it has commanded nothing yet -- the
    # firmware's own CC target (one bulk 0x3A per controller, no I2C).
    fw_target: dict[int, int] = {}
    for cid, link in CONTROLLERS.items():
        if link.client.connected:
            try:
                for ff, ent in (read_cached_telemetry(link, cid - 1) or {}).items():
                    if ent.get("cc_mode") == 1 and ent.get("target_mA"):
                        fw_target[int(ff)] = int(ent["target_mA"])
            except Exception as exc:
                note_failure("idle_voltage_learn: (read_cached_telemetry(link, cid - 1) or {}).items", exc)
    for f in sorted(want if want is not None else samples):
        with _SAFETY_LOCK:
            st = (LAST_POWER_STATE.get(f) or (None, 0))[0]
            target = LAST_IDLE_MA.get(f) if st == POWER_STATE_IDLE else None
        if f in dead_fids():
            skipped[str(f)] = "marked dead"
            continue
        if st is not None and st != POWER_STATE_IDLE:
            skipped[str(f)] = f"not at a CC IDLE (at {power_state_name(st)})"
            continue
        target = target or fw_target.get(f)
        if not target:
            skipped[str(f)] = "no CC IDLE target known (not regulating a current)"
            continue
        tol = max(IDLE_WARM_TOL_MA, IDLE_WARM_TOL_FRAC * float(target))
        good = [(mv, ma) for ps, mv, ma in samples.get(f, [])
                if ps == POWER_STATE_IDLE and mv and ma is not None
                and abs(float(ma) - float(target)) <= tol]
        if len(good) < IDLE_LEARN_MIN_GOOD:
            seen = [(mv, ma) for _ps, mv, ma in samples.get(f, [])][-3:]
            skipped[str(f)] = (f"only {len(good)} of {IDLE_LEARN_SAMPLES} reads at IDLE within "
                               f"{tol:.0f} mA of {target} mA (last reads mV/mA: {seen})")
            continue
        mvs = sorted(int(mv) for mv, _ in good)
        mv = mvs[len(mvs) // 2]
        if not (TPS_MIN_OUTPUT_MV <= mv <= IDLE_V_CEILING_MV):
            skipped[str(f)] = f"{mv} mV is outside {TPS_MIN_OUTPUT_MV}..{IDLE_V_CEILING_MV} mV"
            continue
        ent = {"mV": mv, "mA": round(sum(float(a) for _, a in good) / len(good)),
               "at_mA": int(target), "learned": stamp,
               "spread_mV": mvs[-1] - mvs[0]}
        learned[str(f)] = ent
    with _SAFETY_LOCK:
        for f, ent in learned.items():
            IDLE_MV_TABLE[int(f)] = ent
    err = _idle_mv_save() if learned else None
    out = {"ok": bool(learned) and not err, "learned": learned, "skipped": skipped}
    if err:
        out["error"] = f"learned but not saved: {err}"
    elif not learned:
        out["error"] = "nothing learned -- every filament asked for was skipped (see skipped)"
    return out


def idle_voltage_set(values: dict) -> dict:
    """{fid: mV} by hand (None removes the filament's entry)."""
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    bad = {}
    for f, v in values.items():
        if v is None:
            continue
        try:
            mv = int(v)
        except (TypeError, ValueError):
            bad[str(f)] = f"not a number of mV: {v!r}"
            continue
        if not (TPS_MIN_OUTPUT_MV <= mv <= IDLE_V_CEILING_MV):
            bad[str(f)] = f"{mv} mV out of range {TPS_MIN_OUTPUT_MV}..{IDLE_V_CEILING_MV}"
    if bad:
        return {"ok": False, "error": "nothing set: " + "; ".join(f"{f}: {w}" for f, w in bad.items())}
    with _SAFETY_LOCK:
        for f, v in values.items():
            if v is None:
                IDLE_MV_TABLE.pop(int(f), None)
            else:
                IDLE_MV_TABLE[int(f)] = {"mV": int(v), "set": stamp}
    err = _idle_mv_save()
    return {"ok": not err, **({"error": f"set but not saved: {err}"} if err else {})}


# ── Per-channel I2C clock kept at the rig's setting ─────────────────────────
# CH_SET_I2C_HZ (fw 0x66) is not saved on the RP2350: a reset is back at
# 400 kHz on every channel. What was last SET through /api/cmd is kept here,
# per controller and channel (saved), and re-written by the slew keeper's tick
# to a controller that reads differently. 2026-10-30: P2 CH3's marginal bus.
I2C_HZ_STATE_PATH = STATE_DIR / "i2c_hz.json"
"""File of the per-channel I2C clock setting."""
I2C_HZ_DEFAULT = 400000
"""The RP2350's default I2C clock, which every channel starts at.
source: RP2350b uart_protocol.md 15.6 (default_hz 400000). unit: Hz."""


def _i2c_hz_load() -> dict:
    try:
        d = json.loads(I2C_HZ_STATE_PATH.read_text(encoding="utf-8"))
        return {str(c): {str(ch): int(hz) for ch, hz in v.items()} for c, v in d.get("want", {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


I2C_HZ_WANT: dict = _i2c_hz_load()
"""{"2": {"2": 100000}} -- controller, 0-based channel"""
_I2C_HZ_UNSUPPORTED: set = set()
"""links whose firmware answered UNSUPPORTED"""


def _i2c_hz_decode(resp) -> dict | None:
    raw = (resp.get("raw") if isinstance(resp, dict) else None) or []
    if len(raw) < I2C_HZ_REPLY_LEN or raw[0] != 0:
        return None
    return {"channel": raw[1], "hz": int.from_bytes(bytes(raw[I2C_HZ_VALUE_OFF:I2C_HZ_DEFAULT_OFF]), "little"),
            "default_hz": int.from_bytes(bytes(raw[I2C_HZ_DEFAULT_OFF:I2C_HZ_REPLY_LEN]), "little")}


def _i2c_hz_note_set(cid: int, body: dict, resp) -> None:
    got = _i2c_hz_decode(resp)
    if not got:
        return
    want = I2C_HZ_WANT.setdefault(str(cid), {})
    if got["hz"] == got["default_hz"]:
        want.pop(str(got["channel"]), None)
    else:
        want[str(got["channel"])] = got["hz"]
    try:
        STATE_DIR.mkdir(exist_ok=True)
        I2C_HZ_STATE_PATH.write_text(json.dumps({"want": I2C_HZ_WANT}), encoding="utf-8")
    except OSError as exc:
        log.warning("I2C clock setting not saved (%s) -- it holds until the backend restarts", exc)
    log.warning("Power %d CH%d I2C clock set to %d kHz -- kept from now on (re-applied after "
                "an RP2350 reset)", cid, got["channel"] + 1, got["hz"] // HZ_PER_KHZ)


def _i2c_hz_check_one(cid: int, link) -> list:
    """Re-write every kept channel clock that reads differently. [(ch, before, after)]."""
    out = []
    if link in _I2C_HZ_UNSUPPORTED:
        return out
    for ch_s, hz in sorted((I2C_HZ_WANT.get(str(cid)) or {}).items()):
        ft, flags, payload = build_payload("CH_GET_I2C_HZ", {"channel": int(ch_s)})
        resp = link.client.send_request(ft, payload, flags=flags, timeout=2.0)
        cur = _i2c_hz_decode(resp)
        if cur is None:
            if isinstance(resp, dict) and "UNSUPPORTED" in str(resp.get("status", "")).upper():
                _I2C_HZ_UNSUPPORTED.add(link)
                log.warning("%s: firmware has no per-channel I2C clock (0x65) -- the kept "
                            "setting is not applied", link.name)
            return out
        if cur["hz"] == hz:
            continue
        ft, flags, payload = build_payload("CH_SET_I2C_HZ", {"channel": int(ch_s), "hz": hz})
        after = _i2c_hz_decode(link.client.send_request(ft, payload, flags=flags, timeout=2.0))
        out.append((int(ch_s), cur["hz"], after and after["hz"]))
    return out


MAMS_CUT_STATE_PATH = STATE_DIR / "mams_cut.json"
"""The mAms CUT threshold lives in STM32 RAM. The ESP32 puts it back after an
STM32 reset (it remembers the last one set), but when BOTH restart -- a power
cycle -- nothing on the controller remembers it, and every pulse after that
runs uncut with nothing saying so. The backend keeps the wanted threshold on
disk (set through /api/stm32/mams-cut) and restores it, like the trigger delay."""


def _mams_cut_load() -> int:
    try:
        v = json.loads(MAMS_CUT_STATE_PATH.read_text(encoding="utf-8")).get("threshold")
        return int(v) if v is not None and int(v) > 0 else 0
    except (OSError, ValueError, AttributeError, TypeError):
        return 0


MAMS_CUT_WANT: dict = {"threshold": _mams_cut_load()}
"""The mAms CUT threshold the backend puts back after an STM32 reset: {'threshold': ...}."""


def _mams_cut_remember(thr: int) -> None:
    MAMS_CUT_WANT["threshold"] = int(thr)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        MAMS_CUT_STATE_PATH.write_text(json.dumps({"threshold": int(thr)}), encoding="utf-8")
    except OSError as exc:
        log.warning("mAms cut setting not saved (%s) -- it holds until the backend restarts", exc)


def _restore_mams_cut() -> dict | None:
    """Put the wanted mAms cut back on the master's STM32 when it reads 0 (a
    restart cleared it). Only that signature: a different non-zero value was
    set some other way on purpose and is left alone. Returns the set result,
    or None when nothing was done."""
    want = MAMS_CUT_WANT.get("threshold") or 0
    link = CONTROLLERS.get(MASTER)
    if want <= 0 or not link or not link.client.connected or not link.host:
        return None
    if link.stm32_offline_reason():
        return None
    cur = stm32_mams_cut(link.host)
    if not cur.get("ok") or cur.get("threshold") != 0:
        return None
    r = stm32_mams_cut(link.host, want)
    log.warning("mAms cut: the master's STM32 read threshold 0 (it restarted, and the ESP32 "
                "did not restore it) -- re-applied %d -> %s", want,
                "ok" if r.get("ok") and r.get("threshold") == want else (r.get("error") or r))
    return r


def mams_cut_arm_check() -> str | None:
    """Why arming now would fire pulses the user asked to have cut, or None.
    Only when a cut is wanted (mams_cut was set through the backend): the
    master's STM32 must be online and hold the threshold -- a 0 (restart) is
    put back first. Anything else refuses the arm: a pulse that silently runs
    its full width is exactly what the cut is there to prevent."""
    want = MAMS_CUT_WANT.get("threshold") or 0
    if want <= 0:
        return None
    link = CONTROLLERS.get(MASTER)
    if not link or not link.client.connected or not link.host:
        return None                       # no master: the arm is refused elsewhere
    why = link.stm32_offline_reason()
    if why:
        return (f"a mAms cut is set but the master's STM32 is offline ({why}) -- nothing "
                "would cut the pulses; mams_cut(None) to fire uncut")
    _restore_mams_cut()
    cur = stm32_mams_cut(link.host)
    if not cur.get("ok"):
        return f"a mAms cut is set but the STM32 did not report it ({cur.get('error') or cur})"
    if cur.get("threshold") != want:
        return (f"the STM32's mAms cut threshold is {cur.get('threshold')}, not the {want} set "
                "through the backend -- set mams_cut() again")
    return None


def _slew_keeper_loop() -> None:
    while True:
        time.sleep(SLEW_KEEP_PERIOD_S)
        if os.environ.get("CT_SLEW_KEEP") == "0":
            return
        for cid, link in sorted(CONTROLLERS.items()):
            if not link.client.connected:
                continue
            try:
                st = shv_status_retry(link)
                if st and st.get("state") in (1, 2):
                    continue                     # armed/running: no ramp change mid-run
                r = _slew_check_one(link)
                if r["before"] is not None and r["before"] != r["after"]:
                    log.warning("%s: slew rates were %s (an RP2350 reset restores its "
                                "defaults) — set to the rig's %s -> %s", link.name,
                                r["before"], SLEW_WANT,
                                "ok" if r["after"] == SLEW_WANT else f"read back {r['after']}")
                v = _vcap_check_one(link)
                if v["before"] is not None and v["before"] != v["after"]:
                    log.warning("%s: voltage cap was %s mV (an RP2350 reset restores "
                                "its firmware default) — set to the rig's %s mV -> %s", link.name,
                                v["before"], VCAP_WANT["mv"],
                                "ok" if v["after"] == VCAP_WANT["mv"] else f"read back {v['after']}")
                _hv_guard_fw_config_one(cid, link)
                for ch, before, after in _i2c_hz_check_one(cid, link):
                    want = I2C_HZ_WANT[str(cid)][str(ch)]
                    log.warning("%s: CH%d I2C clock was %d kHz (an RP2350 reset restores 400) "
                                "-- set to the rig's %d kHz -> %s", link.name, ch + 1, before // HZ_PER_KHZ,
                                want // HZ_PER_KHZ, "ok" if after == want else f"read back {after}")
            except Exception as exc:
                log.debug("slew keeper on %s: %s", getattr(link, "name", cid), exc)
        # The trigger delay, rig-wide (one value for every controller): an RP2350
        # reset zeroes it. Restored here, like the slew rates and the voltage cap,
        # instead of only at the next arm -- until then every read said 0 us.
        # Not while any controller is armed or running.
        try:
            live = [l for l in CONTROLLERS.values() if l.client.connected]
            if live and TRIGGER_DELAY_WANT.get("us") and \
                    all((shv_status_retry(l) or {}).get("state") not in (1, 2) for l in live):
                _restore_trigger_delay(trigger_delay_all())
        except Exception as exc:
            log.debug("trigger-delay keeper: %s", exc)
        try:
            _restore_mams_cut()
        except Exception as exc:
            log.debug("mAms-cut keeper: %s", exc)


# ── Automatic discovery and connection ───────────────────────────────────────
# Nobody types an IP. The backend scans the LAN for bridges, connects the one
# whose ESP32 has seen an STM32 as Power 1 (the master -- that board's
# filaments are Power 1's by the mapping convention) and the other as Power 2,
# and keeps filling empty slots in the background. Rules:
#   * a slot is EMPTY when it has no host at all (a dropped bridge keeps its
#     host and is reconnected by its own link, not by this);
#   * a bridge another client already holds (tcp_client_busy) is never taken;
#   * a slot the user disconnected or connected by hand is left to the user
#     until the next explicit auto-connect (POST /api/auto-connect, Scan);
#   * Power 1 / Power 2 are rearranged only when every connected slot was
#     connected by this code -- never a connection the user made.
# CT_NO_AUTO_CONNECT=1 turns the background loop off.
AUTO_CONNECT_MIN_S = 30.0
"""First retry interval while a slot is empty.
source: design choice. unit: s."""
AUTO_CONNECT_MAX_S = 300.0
"""The retry interval backs off to this when nothing new is found.
source: design choice. unit: s."""
# A slot whose bridge has been unreachable this long is STALE: if a scan finds
# exactly one free bridge for its role, that one replaces it. 2026-10-30 the P1
# ESP32 was swapped; the slot kept retrying the old board's address for 20 min
# and only a backend restart freed it for the new one (.157 -> .203).
AUTO_REPLACE_DOWN_S = 60.0
"""A slot whose bridge was unreachable this long is stale and may be replaced.
source: 2026-10-30 ESP32 swap (the slot kept retrying the old address for 20 min). unit: s."""
_AUTO_LOCK = threading.Lock()
"""Guards the auto-connect scan."""
# Set once a restart has begun. On Windows the old process does not exit: it
# WAITS for the new one (restart_in_place), and its daemon threads keep running
# -- 2026-10-12 its auto-connect loop took both bridges straight back after
# _do_restart let go of them, and the new backend (each bridge takes ONE
# client) never got a controller.
_STOPPING = threading.Event()
"""Set once a restart has begun, so no background loop takes bridges back."""
_AUTO_MANUAL: set[int] = set()
"""slots the user disconnected/connected by hand"""
_AUTO_OWNED: set[int] = set()
"""slots this code connected"""


def scan_bridges() -> list[dict]:
    """Bridges on the LAN, one row per device (deduplicated by AP SSID), with
    whether its ESP32 has seen an STM32 and whether another client holds it.
    Read-only: HTTP status pages and a TCP port probe, no session opened."""
    rows, seen = [], set()
    for rec in scan_for_bridge(probe_controller=False):
        bridge = rec.get("bridge", {})
        if not bridge.get("port_open"):
            continue
        host = rec.get("host")
        ident = bridge.get("name") or host
        if ident in seen:
            continue
        seen.add(ident)
        try:
            stm = bool(fetch_stm32_status(host, timeout=1.0).get("ever_seen"))
        except Exception as exc:
            note_failure("scan_bridges: bool", exc)
            stm = False
        rows.append({"host": host, "name": bridge.get("name"), "has_stm32": stm,
                     "busy": bool(bridge.get("tcp_client_busy"))})
    # STM32 first: it is the master, Power 1.
    rows.sort(key=lambda r: (not r["has_stm32"], r["host"] or ""))
    return rows


def _slot_free(cid: int) -> bool:
    link = CONTROLLERS.get(cid)
    return bool(link) and not link.host


def _slot_stale(cid: int) -> bool:
    """Has a host, but its bridge has been down for AUTO_REPLACE_DOWN_S."""
    link = CONTROLLERS.get(cid)
    since = getattr(link, "down_since", None) if link else None
    return (bool(link) and bool(link.host) and not link.client.connected
            and since is not None and time.monotonic() - since >= AUTO_REPLACE_DOWN_S)


def auto_connect(explicit: bool = False) -> dict:
    """Scan and connect bridges into empty slots (see the rules above).
    explicit=True (the user asked) also re-enables slots the user had taken
    over by hand. Returns what was found and done."""
    global MASTER
    if not _AUTO_LOCK.acquire(blocking=explicit):
        return {"ok": False, "error": "an automatic scan is already running"}
    try:
        if _STOPPING.is_set():
            return {"ok": False, "error": "the backend is restarting"}
        if explicit:
            _AUTO_MANUAL.clear()
        found = scan_bridges()
        mine = {str(l.host).strip() for l in CONTROLLERS.values() if l.host}
        free_bridges = [b for b in found if b["host"] not in mine and not b["busy"]]
        slots = [c for c in sorted(CONTROLLERS) if _slot_free(c) and c not in _AUTO_MANUAL]
        done: dict[str, str] = {}
        failed: dict[str, str] = {}

        def put(cid: int, bridge: dict) -> bool:
            link = CONTROLLERS[cid]
            invalidate_currents_cache(cid - 1)
            try:
                link.connect(bridge["host"])
            except Exception as exc:
                failed[str(cid)] = f"{bridge['host']}: {exc}"
            if link.client.connected:
                _AUTO_OWNED.add(cid)
                done[str(cid)] = bridge["host"]
                return True
            link.disconnect()           # leave the slot free for the next try
            failed.setdefault(str(cid), f"{bridge['host']}: did not connect")
            return False

        # The STM32 bridge goes to Power 1 when that slot is free; the rest
        # fill the remaining free slots in order.
        queue = list(free_bridges)
        for cid in list(slots):
            if not queue:
                break
            if cid == 1:
                pick = next((b for b in queue if b["has_stm32"]), None) or queue[0]
            else:
                pick = next((b for b in queue if not b["has_stm32"]), None) or queue[0]
            queue.remove(pick)
            put(cid, pick)

        # A stale slot (its board gone for AUTO_REPLACE_DOWN_S -- swapped, or
        # back with a new DHCP address) takes a new bridge of ITS role: Power 1
        # the STM32 one, Power 2 one without. Only when exactly one fits: two
        # candidates is a guess, and a guess here drives the wrong hardware.
        for cid in sorted(CONTROLLERS):
            if cid in _AUTO_MANUAL or not _slot_stale(cid):
                continue
            fit = [b for b in queue if b["has_stm32"] == (cid == 1)]
            if len(fit) != 1:
                if fit:
                    failed[str(cid)] = (f"{CONTROLLERS[cid].host} down; {len(fit)} candidate "
                                        f"bridges -- not guessing, use Scan")
                continue
            old = CONTROLLERS[cid].host
            CONTROLLERS[cid].disconnect()
            queue.remove(fit[0])
            if put(cid, fit[0]):
                log.warning("auto-connect: Power %d's bridge %s gone for %.0f s -- replaced by "
                            "%s (%s)", cid, old, AUTO_REPLACE_DOWN_S, fit[0]["host"],
                            fit[0].get("name"))

        # Power 1 must be the STM32 board. If the code (not the user) ended up
        # with it in slot 2, swap the two.
        stm_hosts = {b["host"] for b in found if b["has_stm32"]}
        l1, l2 = CONTROLLERS.get(1), CONTROLLERS.get(2)
        if (l1 and l2 and l2.host in stm_hosts and l1.host not in stm_hosts
                and 2 in _AUTO_OWNED and (not l1.host or 1 in _AUTO_OWNED)):
            h1, h2 = l1.host, l2.host
            log.warning("auto-connect: the STM32 bridge %s is on Power 2 — swapping "
                        "so it is Power 1", h2)
            l2.disconnect()
            if h1:
                l1.disconnect()
            for cid, h in ((1, h2), (2, h1)):
                if h:
                    put(cid, {"host": h})
        if 1 in _AUTO_OWNED and CONTROLLERS[1].host in stm_hosts:
            MASTER = 1
        if done:
            log.info("auto-connect: %s", ", ".join(f"Power {c} -> {h}" for c, h in done.items()))
        return {"ok": True, "found": found, "connected": done, "failed": failed,
                "status": {str(k): c.status() for k, c in CONTROLLERS.items()},
                "master": MASTER}
    finally:
        _AUTO_LOCK.release()


def _auto_connect_loop() -> None:
    wait = 0.0
    while True:
        time.sleep(max(1.0, wait))
        if os.environ.get("CT_NO_AUTO_CONNECT") or _STOPPING.is_set():
            return
        try:
            if not any((_slot_free(c) or _slot_stale(c)) and c not in _AUTO_MANUAL
                       for c in CONTROLLERS):
                wait = AUTO_CONNECT_MIN_S       # nothing to do; check again later
                continue
            if _lease_snapshot().get("held"):
                # Somebody is driving the bench: a controller appearing in the
                # middle of their run would be swept into its batch commands.
                wait = AUTO_CONNECT_MIN_S
                continue
            r = auto_connect()
            wait = (AUTO_CONNECT_MIN_S if r.get("connected")
                    else min(AUTO_CONNECT_MAX_S, max(AUTO_CONNECT_MIN_S, wait * 2)))
        except Exception as exc:          # never let it die
            log.exception("auto-connect tick failed: %s", exc)
            wait = AUTO_CONNECT_MAX_S


def _reconnect_from_env() -> None:
    """After an in-place restart, re-open the connections the old process had."""
    spec = os.environ.pop("CT_RECONNECT", "")
    for part in filter(None, spec.split(",")):
        try:
            cid_s, host = part.split("=", 1)
            link = CONTROLLERS.get(int(cid_s))
            if link is None:
                continue
            if link.client.connected and str(link.host).strip() == host.strip():
                # auto-connect got there first; connecting again would drop a
                # working link (the bridge takes one client) and fail.
                log.info("restart: %s already connected to %s", link.name, host)
                continue
            link.connect(host)
            log.info("restart: reconnected %s to %s -> %s", link.name, host,
                     "ok" if link.client.connected else "FAILED")
        except Exception as exc:
            log.warning("restart: could not reconnect %r: %s", part, exc)


# ── Periodic "is there a newer version on GitHub?" check ─────────────────────
# Start-up already updates; a backend that runs for days would otherwise never
# notice a fix was published. This only LOOKS (one small GitHub API call every
# UPDATE_CHECK_S, well under the 60/h anonymous limit) -- applying is still a
# restart, which the GUI offers and /api/restart guards (no run, no lease).
UPDATE_CHECK_S = float(os.environ.get("CT_UPDATE_CHECK_S", "420"))
"""Interval of the GitHub update check; CT_UPDATE_CHECK_S overrides.
source: design choice (well under the 60/h anonymous API limit). unit: s."""
UPDATE_FIRST_CHECK_S = 60.0
"""Delay before the first update check after start-up.
source: design choice. unit: s."""
_UPDATE_WAKE = threading.Event()
""""check now" from the GUI: the loop acts on it at once"""
_UPDATE_CHECKED_AT = [0.0]
"""monotonic time of the last check (any source)"""


def update_check_now() -> dict:
    """One GitHub check, stored in UPDATE_STATUS; returns it. Used by the
    periodic loop and by the GUI's "Check for updates" (POST /api/update-check)."""
    from ct import update as ct_update
    try:
        st = ct_update.remote_check(BACKEND_VERSION.get("commit"))
        st["error"] = None
    except Exception as exc:          # offline, rate-limited, GitHub down
        st = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    st["checked"] = True
    st["auto"] = AUTO_UPDATE
    st["checked_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with UPDATE_LOCK:
        prev = dict(UPDATE_STATUS)
        # A failed check keeps the last answer (an update seen an hour ago
        # is still there) and only adds the error.
        if not st.get("ok") and prev.get("ok"):
            st = {**prev, "error": st["error"], "checked_at": st["checked_at"]}
        UPDATE_STATUS.clear()
        UPDATE_STATUS.update(st)
    _UPDATE_CHECKED_AT[0] = time.monotonic()
    return dict(st)


# Auto-update: an update found on GitHub is APPLIED (restart in place, which
# updates on the way up) as soon as the rig is quiet -- no GUI button. Quiet =
# nothing a restart (a few seconds without the backend) could cut:
#   no lease held, no schedule armed/running, no remote call in progress or
#   with-block open, no backend test job running, the grid commanded open, and
#   no filament / HV COMMAND for AUTO_UPDATE_QUIET_S. Reads (combined_backend's
#   emission poll, the GUI) never count: they do not touch the safety timers.
# CT_AUTO_UPDATE=0 turns it off (the check then only announces, as before).
AUTO_UPDATE = os.environ.get("CT_AUTO_UPDATE", "1") != "0"
"""True when an update found on GitHub is applied as soon as the rig is quiet (CT_AUTO_UPDATE=0 turns it off)."""
AUTO_UPDATE_QUIET_S = float(os.environ.get("CT_AUTO_UPDATE_QUIET_S", "300"))
"""No filament / HV command for this long counts as quiet; CT_AUTO_UPDATE_QUIET_S overrides.
source: design choice. unit: s."""
AUTO_UPDATE_POLL_S = 20.0
"""While waiting for a quiet moment the rig is checked this often.
source: design choice. unit: s."""


def _rig_busy() -> list[str]:
    """Why a restart now would cut someone's work; [] = quiet."""
    why: list[str] = []
    lease = _lease_snapshot()
    if lease.get("held"):
        why.append(f"lease held by {lease.get('owner')}")
    busy = [cid for cid in CONTROLLERS if (board_monitor_snapshot(cid) or {}).get("run_owns")]
    if busy:
        why.append(f"schedule armed/running on {busy}")
    why += _remote.activity()
    for name, state in (("heat-short test", _HEAT_SHORT), ("emission calibration", _EMISSION_CAL),
                        ("bake-out", _BAKE)):
        if state.get("running"):
            why.append(f"{name} running")
    if _GRID_CLOSED:
        why.append(f"grid commanded closed on {sorted(_GRID_CLOSED)[:MSG_BOARDS_SHOWN]}")
    now = time.monotonic()
    with _SAFETY_LOCK:
        last_fil = max(_SAFETY_TOUCH_FIL.values(), default=0.0)
    last = max(last_fil, _SAFETY_TOUCH_HV)
    if last and now - last < AUTO_UPDATE_QUIET_S:
        why.append(f"filament/HV command {now - last:.0f} s ago "
                   f"(quiet needs {AUTO_UPDATE_QUIET_S:.0f} s)")
    return why


def _auto_update_restart(latest: str) -> None:
    """Restart in place onto `latest`. The new process updates first; if it
    comes up still behind `latest`, CT_AUTOUPDATE_TRIED stops it trying again
    for the same version (no restart loop)."""
    keep = {cid: link.host for cid, link in CONTROLLERS.items()
            if link.client.connected and getattr(link, "host", None)}
    os.environ["CT_AUTOUPDATE_TRIED"] = str(latest)
    log.warning("auto-update: rig quiet, restarting to apply %s (running %s) -- reconnecting %s",
                latest, BACKEND_VERSION.get("commit"), keep or "nothing")
    _restart_self(keep)


# ── Emission current limit kept across STM32 restarts ────────────────────────
# An STM32 restart returns the three DS3502 wipers to 0. ev (emission V) and fv
# (focus V) at 0 are safe and stay there. ei (the emission CURRENT LIMIT) at 0
# is not "safe", it is a trap: the next emission ON is clamped to a few volts
# and every grid switch looks dead. 2026-12-09 12:15 P1's STM32 restarted, ei
# went 44 -> 0, emission came on stuck at 43.7 V and a repaired board looked
# broken until ei was set by hand. So the last ei anybody set is remembered
# (on disk) and written back after a restart, then read back. Only ei: this
# never raises a voltage.
EI_LIMIT_PATH = STATE_DIR / "ei_limit.json"
"""Where the emission current limit the user last set is kept, to be put back
after an STM32 restart (the STM32 boots with its own default)."""
_EI_LOCK = threading.Lock()
"""Guards reads and writes of EI_LIMIT_PATH."""
EI_RESTORE_TRY_S = 30.0
"""After an STM32 restart, keep trying to put the limit back this long (it is
still booting at the first poll). source: design choice. unit: s."""
EI_RESTORE_POLL_S = 2.0
"""Between those tries. source: design choice. unit: s."""


def _ei_load() -> dict:
    try:
        d = json.loads(EI_LIMIT_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log.warning("emission current limit: %s unreadable (%s) -- not restored after "
                    "an STM32 restart until it is set again", EI_LIMIT_PATH.name, exc)
        return {}


def ei_limit_remember(host: str, wiper: int, by: str | None) -> None:
    """The ei wiper just written to the STM32 at `host`: kept for a restart."""
    with _EI_LOCK:
        d = _ei_load()
        d[str(host)] = {"wiper": int(wiper), "by": by,
                        "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
        try:
            _atomic_write(EI_LIMIT_PATH, json.dumps(d, indent=2))
        except Exception as exc:
            log.warning("emission current limit ei=%d not saved (%s): an STM32 restart "
                        "will leave it at 0", wiper, exc)


def _ei_restore_after_reset(link) -> None:
    host = link.host
    with _EI_LOCK:
        want = _ei_load().get(str(host))
    if not host or not isinstance(want, dict) or not isinstance(want.get("wiper"), int):
        return
    w = want["wiper"]
    deadline = time.monotonic() + EI_RESTORE_TRY_S
    last = None
    while time.monotonic() < deadline and not _STOPPING.is_set():
        try:
            got = stm32_ds3502_get(host, "ei")
            if got.get("ok") and got.get("wiper") == w:
                log.warning("%s: emission current limit put back after the STM32 restart: "
                            "ei=%d (%.1f mA, last set by %s at %s), read back", link.name, w,
                            w / DS3502_WIPER_MAX * EM_I_FULL_MA, want.get("by") or "?", want.get("at") or "?")
                return
            r = stm32_ds3502_set(host, "ei", w)
            last = r.get("error") if not r.get("ok") else f"read back {got.get('wiper')!r}"
        except Exception as exc:
            last = str(exc)
        time.sleep(EI_RESTORE_POLL_S)
    log.error("%s: emission current limit NOT put back after the STM32 restart (wanted "
              "ei=%d: %s) -- emission will be clamped; set the current limit by hand",
              link.name, w, last)


ControllerLink.stm_reset_hooks.append(_ei_restore_after_reset)


# ── HTTP self-check ──────────────────────────────────────────────────────────
# 2026-12-09 07:52 control2's disk was full (a 173 GB Windows Search index),
# Windows ran short of virtual memory, and one request thread never started:
# the main thread waited in Thread.start() forever, so the port took no more
# connections, while every other thread (HV guard, monitors, logs) went on.
# The rig had no API -- and no way to turn HV off from the GUI -- for two
# hours. Nothing inside the process noticed. This thread asks the server for
# /api/version like any client; when it has had no answer for HTTP_STALL_S it
# writes every thread's stack to backend.log and restarts in place, exactly as
# /api/restart would (the controllers are reconnected by the new process).
HTTP_CHECK_S = 15.0
"""Between HTTP self-checks. source: design choice. unit: s."""
HTTP_CHECK_TIMEOUT_S = 5.0
"""One self-check's reply timeout. source: design choice (a healthy reply is < 0.1 s). unit: s."""
HTTP_STALL_S = 60.0
"""No answer from its own port this long: the backend restarts in place.
source: 2026-12-09 07:52 the port was dead for two hours; 4 missed checks. unit: s."""


def _thread_stacks() -> str:
    import traceback
    names = {t.ident: t.name for t in threading.enumerate()}
    return "\n".join(f"--- thread {names.get(ident, '?')} ({ident})\n"
                     + "".join(traceback.format_stack(frame))
                     for ident, frame in sys._current_frames().items())


def _http_self_check_loop(port: int) -> None:
    url = f"http://127.0.0.1:{port}/api/version"
    last_ok = time.monotonic()
    while not _STOPPING.wait(HTTP_CHECK_S):
        try:
            with urllib.request.urlopen(url, timeout=HTTP_CHECK_TIMEOUT_S) as r:
                r.read()
            last_ok = time.monotonic()
            continue
        except Exception as exc:
            silent = time.monotonic() - last_ok
            log.warning("HTTP self-check: no answer from this backend's own port (%s); "
                        "%.0f s without one", exc, silent)
        if silent < HTTP_STALL_S or _STOPPING.is_set():
            continue
        server = _HTTP_SERVER.get("server")
        keep = {cid: link.host for cid, link in CONTROLLERS.items()
                if link.client.connected and getattr(link, "host", None)}
        log.error("HTTP self-check: the server has taken no request for %.0f s -- restarting "
                  "in place (reconnecting %s). Every thread's stack:\n%s",
                  silent, keep or "nothing", _thread_stacks())
        print(f"[ct] backend HTTP stopped answering for {silent:.0f} s -- restarting", flush=True)
        _do_restart(keep, server)          # does not return
        return


def _update_watch_loop() -> None:
    _UPDATE_WAKE.wait(UPDATE_FIRST_CHECK_S)
    announced = None
    gave_up = None
    while not _STOPPING.is_set():
        _UPDATE_WAKE.clear()
        if time.monotonic() - _UPDATE_CHECKED_AT[0] < UPDATE_RECHECK_MIN_S:      # the GUI just checked
            with UPDATE_LOCK:
                st = dict(UPDATE_STATUS)
        else:
            st = update_check_now()
        latest = st.get("latest")
        if st.get("available") and latest != announced:
            announced = latest
            log.warning("update available on GitHub: %s (running %s) -- %s", latest,
                        st.get("current"),
                        "applied automatically once the rig is quiet" if AUTO_UPDATE
                        else "restart the backend to apply it (CT_AUTO_UPDATE=0)")
        deadline = time.monotonic() + max(UPDATE_DEADLINE_MIN_S, UPDATE_CHECK_S)
        if (AUTO_UPDATE and st.get("available") and latest
                and os.environ.get("CT_AUTOUPDATE_TRIED") == str(latest)):
            if gave_up != latest:
                gave_up = latest
                log.warning("auto-update: already restarted once for %s and still not on it "
                            "-- not retrying; see the start-up update messages", latest)
        elif AUTO_UPDATE and st.get("available") and latest:
            # Wait for a quiet moment until the next check.
            reported = None
            while not _STOPPING.is_set() and time.monotonic() < deadline:
                why = _rig_busy()
                with UPDATE_LOCK:
                    UPDATE_STATUS["auto_waiting"] = why
                if not why:
                    _auto_update_restart(latest)
                    return
                if why[0].split(" ")[0] != reported:
                    reported = why[0].split(" ")[0]
                    log.info("auto-update to %s waiting: %s", latest, "; ".join(why))
                time.sleep(AUTO_UPDATE_POLL_S)
        while not _STOPPING.is_set() and time.monotonic() < deadline:
            if _UPDATE_WAKE.wait(UPDATE_POLL_S):
                break


class _CtHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that never SHARES its port. On Windows the stock
    SO_REUSEADDR can let a second program bind a port another one listens on
    (when that one also set SO_REUSEADDR), and connections then land on
    either; otherwise it fails with a puzzling WinError 10013. control2
    already serves its Spellman backend on 8770 (2026-10-27). Here the bind
    is exclusive (SO_EXCLUSIVEADDRUSE): a taken port always fails, and the
    start-up error says to set CT_GUI_PORT. Elsewhere unchanged (on
    Linux/macOS SO_REUSEADDR does not share a listening port)."""
    if sys.platform == "win32":
        allow_reuse_address = False

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


def _backend_already_running(port: int) -> str | None:
    """A description of the backend already answering on this port, or None.
    Only a real /api/version answer counts; a refused connection (nothing
    there, or a restart's old socket being released) is None."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=LOCAL_HTTP_TIMEOUT_S) as r:
            v = json.loads(r.read().decode("utf-8", "replace"))
    except OSError:
        return None                       # refused / timed out: nothing there (the normal case)
    except Exception as exc:
        note_failure("start-up: is a backend already on this port", exc)
        return None
    return f"version {v.get('commit') or 'unknown'}" if isinstance(v, dict) and v.get("ok") else None


def main() -> None:
    # Bind all interfaces by default: this process owns the single-client bridge
    # sockets, so every other program on the bench reaches the hardware through
    # this API. Set CT_GUI_HOST=127.0.0.1 to keep it to this machine.
    # Self-update from GitHub before binding the port (see ct_update.py): a
    # clone that is behind fast-forwards and the backend restarts on the new
    # code. Start-up only -- a running backend is never restarted by this.
    host = os.environ.get("CT_GUI_HOST", "0.0.0.0")
    port = int(os.environ.get("CT_GUI_PORT", "8770"))
    # ONE backend per port, checked BEFORE anything else. 2026-10-05 11:06 two
    # were started a second apart: the second updated the files on disk under
    # the first, restarted, and found the port taken -- after it had already
    # logged "backend start" and run its watchdog and monitor threads. The
    # running backend was then old code with new files beside it.
    other = _backend_already_running(port)
    if other:
        print(f"[ct] another backend is already running on port {port} ({other}) -- "
              f"not starting, and not updating its files. Stop it first, or use the "
              f"GUI's Update / /api/restart to restart it.", file=sys.stderr, flush=True)
        raise SystemExit(1)
    from ct import update as ct_update
    ct_update.check_and_update()
    BACKEND_VERSION.update(ct_update.version())
    # Inside the backend a CTClient is always the real, in-process one: a
    # remote proxy here would only call back into this same process.
    os.environ["CT_CLIENT_LOCAL"] = "1"
    _setup_logging()
    from ct import rig_env as _rig_env
    if _rig_env.APPLIED:
        log.info("rig settings from %s: %s", _rig_env.RIG_ENV_PATH,
                 ", ".join(f"{k}={v}" for k, v in sorted(_rig_env.APPLIED.items())))
    # The update ran before logging existed: repeat what it said, so a failed
    # update is in backend.log and not only in update.log and the console.
    for level, msg in ct_update.RUN_MESSAGES:
        (log.warning if level == "warning" else log.info)("update: %s", msg)
    # The port BEFORE any thread or "start" line: a backend that cannot serve
    # must not run a watchdog or a monitor, or log that it started.
    # After an in-place restart the port may still be in TIME_WAIT or being
    # released, so the bind is retried briefly instead of failing at once.
    for attempt in range(BIND_ATTEMPTS):
        try:
            server = _CtHTTPServer((host, port), CtHandler)
            break
        except OSError as exc:
            if attempt == BIND_ATTEMPTS - 1:
                log.error("backend NOT started: port %d is in use by another program (%s) -- on "
                          "control2 that is the Spellman backend's 8770: start this one with "
                          "CT_GUI_PORT=<free port> and point the clients at it", port, exc)
                print(f"[ct] backend NOT started: port {port} is in use by another program ({exc}). "
                      f"Set CT_GUI_PORT to a free port.", flush=True)
                raise
            time.sleep(BIND_RETRY_S)
    log.info("=== backend start — listening on http://%s:%d (%s) ===", host, port,
             BACKEND_VERSION.get("commit") or "unknown version")
    if not os.environ.get("CT_NO_AUTO_UPDATE"):
        threading.Thread(target=_update_watch_loop, name="update_watch", daemon=True).start()
    # The dead-man watchdog starts with the server and outlives every client.
    # Daemon: it must never hold the process open, and it has no state worth
    # draining on the way out.
    threading.Thread(target=_safety_loop, name="safety_watchdog", daemon=True).start()
    # Grid switches that close with no command (see grid_sweep_once).
    threading.Thread(target=_grid_sweep_loop, name="grid_sweep", daemon=True).start()
    # A grid switch that will not turn off at all (see hv_guard_tick).
    threading.Thread(target=_hv_guard_loop, name="hv_guard", daemon=True).start()
    # Spellman V/I + vacuum from control2, read-only (see _spellman_loop).
    try:
        log.info("trend plot: %d points of the last %.0f min read back from %s",
                 series_load(), SERIES_KEEP_S / S_PER_MIN, SERIES_DIR)
    except Exception as exc:
        log.warning("trend plot history not read back: %s", exc)
    threading.Thread(target=lambda: log.info("trend plot: %d readings of the last %.0f h read "
                                             "into the zoom envelope", series_env_fill(),
                                             SERIES_RANGE_KEEP_S / SECONDS_PER_HOUR),
                     name="series_env_fill", daemon=True).start()
    threading.Thread(target=_series_flush_loop, name="series_writer", daemon=True).start()
    # Incident evidence at full resolution, kept for good (see incident_note).
    threading.Thread(target=_incident_loop, name="incident_writer", daemon=True).start()
    threading.Thread(target=_spellman_loop, name="spellman_reader", daemon=True).start()
    threading.Thread(target=_gmc_loop, name="gmc_reader", daemon=True).start()
    threading.Thread(target=_lesker_loop, name="vacuum_gauge_reader", daemon=True).start()
    # One reader per controller for the ring and the matrix (see MONITOR_*).
    threading.Thread(target=_board_monitor_loop, name="board_monitor", daemon=True).start()
    # Timed ACTIVE (active_s): returns filaments to IDLE when their time is up.
    threading.Thread(target=_active_deadline_loop, name="timed_active", daemon=True).start()
    # Voltage IDLE overshoot: a filament held at voltage IDLE but reading far above it.
    threading.Thread(target=_idle_v_watch_loop, name="idle_v_watch", daemon=True).start()
    log.info("safety watchdog: ACTIVE -> %s after %.0fs, grid MOSFETs opened after %.0fs "
             "without an HV grid command (rails never touched; commands renew, reads do not)",
             power_state_name(SAFETY_ACTIVE_FALLBACK), SAFETY_ACTIVE_TIMEOUT_S,
             SAFETY_HV_TIMEOUT_S)
    _HTTP_SERVER["server"] = server
    threading.Thread(target=_http_self_check_loop, args=(port,), name="http_self_check",
                     daemon=True).start()
    if os.environ.pop("CT_RESTARTED_FROM", None):
        print(f"[ct] backend RESTARTED -- now pid {os.getpid()}, running in this window", flush=True)
    threading.Thread(target=_reconnect_from_env, name="reconnect", daemon=True).start()
    if os.environ.get("CT_SLEW_KEEP") != "0":
        threading.Thread(target=_slew_keeper_loop, name="slew_keeper", daemon=True).start()
        log.info("slew rates kept at %s mV/s on every controller (CT_SLEW_PCT, "
                 "CT_SLEW_KEEP=0 to turn off)", SLEW_WANT)
    # Find and connect the controllers -- after the restart reconnect above has
    # had a moment, so it does not race it for the same bridges.
    if not os.environ.get("CT_NO_AUTO_CONNECT"):
        threading.Thread(target=lambda: (time.sleep(3.0), _auto_connect_loop()),
                         name="auto_connect", daemon=True).start()
    print(f"CT GUI server listening on http://{host}:{port}  (log: {LOG_DIR}/backend.log)")
    if host == "0.0.0.0":
        lan = primary_local_ip()
        print(f"  open http://127.0.0.1:{port}" + (f" · shared API on http://{lan}:{port}" if lan else ""))
    try:
        server.serve_forever()
        if "restart" in _HTTP_SERVER:
            _do_restart(_HTTP_SERVER["restart"], server)   # does not return
    except KeyboardInterrupt:
        pass
    finally:
        for c in CONTROLLERS.values():
            c.disconnect()
        # A clean stop is itself worth recording: it is what tells you, later,
        # that a gap in the log was an operator stopping the service and not a
        # crash.
        log.info("=== backend stop ===")


if __name__ == "__main__":
    main()
