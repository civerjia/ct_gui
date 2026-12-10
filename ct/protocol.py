#!/usr/bin/env python3
"""
UART protocol transport and frame codec for the RP2350B filament controller,
reached over TCP via the ESP32-S3 Pico bridge.

This module is the WiFi-GUI counterpart of the UART GUI's `uart_protocol.py`.
The frame codec, decoder branches, and `build_command_payload` are byte-for-byte
the same — the ESP32 bridge is a transparent byte pipe (see the bridge project's
`architecture.md`). Only the transport layer is different: `socket` instead of
`pyserial`.

If you add a new UART command or event in the firmware, keep this file and the
UART GUI's `uart_protocol.py` in sync. The two files deliberately do not share
a Python package — the GUIs are meant to be independently copy-deployable onto a
bench laptop without dragging each other's transport deps along.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass
from html import unescape
from queue import Empty, Queue
from typing import Any
from ct.failures import note_failure  # noqa: E402


RP2350_SOF0 = 0xA5
"""First start-of-frame byte of the RP2350 UART frame. source: RP2350 uart_protocol.md (0xA5 for every MCU family). unit: byte."""
RP2350_SOF1 = 0x5A
"""Second start-of-frame byte: 0x5A = RP2350 (ESP32 native 0x5C, STM32 0x5B -- each family its own). source: RP2350 uart_protocol.md. unit: byte."""
VERSION = 0x01
"""Protocol version byte (VER) of every frame we send. source: RP2350 uart_protocol.md section 6 (VER, "initially 0x01"). unit: version number."""
RP2350_MAX_PAYLOAD = 512
"""Largest payload of one RP2350 frame (firmware kUartMaxPayloadLength). source: RP2350 uart_protocol.md. unit: bytes."""
TPS_OCP_SENSE_RESISTOR_OHMS = 0.015
"""Current-sense resistor of a TPS55289 board's output-current limit. source: RP2350 include/devices/tps55289_board_constants.h kOcpSenseResistorOhms. unit: ohm."""

FLAG_ACK_REQUIRED = 1 << 0
"""FLAGS bit 0: the request wants a response frame. source: RP2350 uart_protocol.md section 8.2. unit: bit mask."""
FLAG_IS_RESPONSE = 1 << 1
"""FLAGS bit 1: the frame is a controller response. source: RP2350 uart_protocol.md section 8.2. unit: bit mask."""
FLAG_IS_ERROR = 1 << 2
"""FLAGS bit 2: the response is an error response. source: RP2350 uart_protocol.md section 8.2. unit: bit mask."""
FLAG_IS_EVENT = 1 << 3
"""FLAGS bit 3: the frame is an unsolicited event packet. source: RP2350 uart_protocol.md section 8.2. unit: bit mask."""
FLAG_TARGET_IS_SINGLE_BOARD = 1 << 4
"""FLAGS bit 4: the request uses the compact single-board form. source: RP2350 uart_protocol.md section 8.2. unit: bit mask."""

BYTE_MASK = 0xFF
"""Mask of one byte: wire fields are truncated to it with `&`. source: RP2350 uart_protocol.md section 6 (every header field is whole bytes). unit: bit mask."""
U16_MASK = 0xFFFF
"""Mask of an unsigned 16-bit wire field. source: RP2350 uart_protocol.md section 6 (LEN, CRC are 16 bit). unit: bit mask."""
U32_MASK = 0xFFFFFFFF
"""Mask of an unsigned 32-bit wire field. source: RP2350 uart_protocol.md (u32 payload fields). unit: bit mask."""
BYTE_BITS = 8
"""Bits in one byte. source: definition of the byte. unit: bits."""
BOARD_MASK_BYTES = 8
"""Bytes of a per-channel board mask: one byte per channel, bit = mux port, 8 channels. source: RP2350 uart_protocol.md section 9.1. unit: bytes."""
CRC16_POLY = 0x1021
"""CRC-16/CCITT-FALSE polynomial. source: RP2350 uart_protocol.md section 7. unit: bit mask."""
CRC16_INIT = 0xFFFF
"""CRC-16/CCITT-FALSE initial value. source: RP2350 uart_protocol.md section 7. unit: bit mask."""
CRC16_TOP_BIT = 0x8000
"""Most significant bit of the 16-bit CRC register (shifted out each step). source: CRC-16 definition, RP2350 uart_protocol.md section 7. unit: bit mask."""
FRAME_SOF_LEN = 2
"""Start-of-frame bytes (SOF0, SOF1) in front of the header. source: RP2350 uart_protocol.md section 6. unit: bytes."""
FRAME_CRC_LEN = 2
"""CRC field at the end of a frame. source: RP2350 uart_protocol.md section 6. unit: bytes."""
FRAME_HEADER = struct.Struct("<BBBBH")
"""Frame header after the SOF bytes: VER, TYPE, FLAGS, SEQ (u8 each), LEN (u16 little endian). source: RP2350 uart_protocol.md section 6. unit: bytes (6)."""
FRAME_PREFIX_LEN = FRAME_SOF_LEN + FRAME_HEADER.size
"""SOF bytes plus header: the payload starts this far into a frame. source: RP2350 uart_protocol.md section 6. unit: bytes."""
BRIDGE_PORT = 3333
"""TCP port of the ESP32 bridge that relays the RP2350 UART frames. source: ESP32 include/config.h kTcpPort. unit: TCP port."""
MS_PER_S = 1000.0
"""Milliseconds per second. source: SI. unit: ms/s."""
US_PER_S = 1_000_000
"""Microseconds per second. source: SI. unit: us/s."""


TYPE_NAMES = {
    0x01: "PING",
    0x02: "GET_INFO",
    0x03: "GET_STATUS",
    0x04: "CLEAR_FAULTS",
    0x05: "ENTER_SAFE_STATE",
    0x06: "SET_EVENT_CONFIG",
    0x07: "GET_EVENT_CONFIG",
    0x10: "HV_SET_BIT",
    0x11: "HV_SET_CHANNEL_BYTE",
    0x12: "HV_GET_CHANNEL_BYTE",
    0x13: "HV_GET_ALL_BYTES",
    0x14: "HV_REFRESH_FEEDBACK",
    0x15: "HV_SET_MULTI_CHANNEL",
    0x16: "HV_PULSE",
    0x20: "CH_SET_ISO_ENABLE",
    0x21: "CH_SET_TPS_ENABLE",
    0x22: "CH_SET_TPS_VOLTAGE",
    0x23: "CH_GET_TPS_STATUS",
    0x24: "CH_GET_INA219",
    0x3A: "CH_GET_CACHED_CURRENTS",
    0x3B: "CH_VOLTAGE_CAP",
    0x83: "CH_ARRIVAL_SETTLE",
    0x84: "SHV_ROW",            # gated run: release / skip the next row (fw 5c77778+)
    0x85: "CH_GET_HOT",         # which boards are hot / heating interrupted (fw 5c77778+)
    0x3D: "CH_GET_BOARD_CACHE",
    0x3E: "CH_GET_BOARD_HEALTH",
    0x3F: "CH_GET_I2C_STATS",
    0x25: "CH_GET_PRESENT",
    0x26: "CH_GET_BOARD_BITMAPS",
    0x27: "CH_GET_TPS_STATUS_PAGE",
    0x28: "CH_SET_TPS_OCP_THRESHOLD",
    0x29: "CH_READ_TPS_REGISTER",
    0x2A: "CH_WRITE_TPS_REGISTER",
    0x2B: "CH_READ_INA219_REGISTER",
    0x2C: "CH_WRITE_INA219_REGISTER",
    0x2D: "CH_SET_INA219_PGA",
    0x2E: "CH_GET_DIAGNOSIS",
    0x5F: "CH_RESET_MUX",
    0x60: "CH_TCA9554_SELF_TEST",
    0x62: "PIN_REPORT",
    0x64: "SYS_BOOT_INFO",
    0x65: "CH_GET_I2C_HZ",
    0x66: "CH_SET_I2C_HZ",
    0x63: "PIN_PROBE",
    0x61: "CH_READ_TCA9554",
    0x2F: "CH_GET_I2C_ENABLE_MASK",
    0x34: "CH_SET_I2C_ENABLE_MASK",
    0x30: "RUN_SCAN",
    0x31: "RUN_SELF_TEST",
    0x32: "RUN_HV_SELF_TEST",
    0x33: "RUN_I2C_SELF_TEST",
    0x40: "EVENT_FAULT",
    0x41: "EVENT_STATE_CHANGE",
    0x42: "EVENT_TEST_RESULT",
    0x43: "EVENT_TELEMETRY",
    0x44: "EVENT_SCHEDULE_STATE",
    0x45: "EVENT_SCHEDULE_COMPLETE",
    0x46: "EVENT_SCHEDULE_ERROR",
    0x47: "EVENT_HEARTBEAT",
    0x50: "HV_SCHED_GET_CAPS",
    0x51: "HV_SCHED_GET_ENTRY",
    0x52: "HV_SCHED_SET_ENTRY",
    0x53: "HV_SCHED_GET_ENABLE_MATRIX",
    0x54: "HV_SCHED_SET_ENABLE_MATRIX",
    0x55: "HV_SCHED_SET_ENABLE_BIT",
    0x56: "HV_SCHED_CLEAR",
    0x57: "HV_SCHED_GET_STATUS",
    0x58: "HV_SCHED_ARM",
    0x59: "HV_SCHED_START",
    0x5A: "HV_SCHED_STOP",
    0x5B: "HV_SCHED_DISARM",
    0x5C: "HV_SCHED_GET_EVENT_LOG",
    0x5D: "HV_SCHED_CLEAR_EVENT_LOG",
    0x5E: "HV_SCHED_CLEAR_ERRORS",
}
"""Frame TYPE code to command/event name. source: RP2350 uart_protocol.md section 11 (packet types) and sections 12-17A. unit: name by type code."""


STATUS_NAMES = {
    0x00: "OK",
    0x01: "BAD_FRAME",
    0x02: "BAD_CRC",
    0x03: "BAD_VERSION",
    0x04: "UNKNOWN_TYPE",
    0x05: "BAD_LENGTH",
    0x06: "BAD_ARGUMENT",
    0x07: "INVALID_CHANNEL",
    0x08: "INVALID_BIT",
    0x09: "INVALID_MUX_PORT",
    0x0A: "NOT_READY",
    0x0B: "BUS_ERROR",
    0x0C: "VERIFY_FAIL",
    0x0D: "FAULT_ACTIVE",
    0x0E: "UNSUPPORTED",
    0x0F: "BUSY",
    0x10: "INTERNAL_ERROR",
    0x11: "STATE_CONFLICT",
}
"""Response status byte to name. source: RP2350 uart_protocol.md section 10 (status codes). unit: name by status code."""


SCHEDULE_STATE_NAMES = {
    0: "Idle",
    1: "Armed",
    2: "Running",
    3: "Complete",
    4: "Fault",
}
"""HV schedule state code to name. source: RP2350 uart_protocol.md section 17.8 (HV_SCHED_GET_STATUS). unit: name by state code."""


SCHEDULE_REJECT_REASONS = {
    0: "None",
    1: "TpsDisabled",
    2: "TpsFault",
    3: "IsoOff",
    4: "InvalidEntry",
    5: "PulseBelowMin",
}
"""HV_SCHED_ARM reject reason code to name. source: RP2350 uart_protocol.md section 17.9 (HV_SCHED_ARM). unit: name by reason code."""


SCHEDULE_VERIFY_MODES = {
    0: "POST_ONLY",
    1: "PRE_POST",
    2: "PRE_POST_LEVEL",
    3: "NONE",
}
"""HV schedule entry verify mode to name. source: RP2350 uart_protocol.md section 17.2 (HV_SCHED_GET_ENTRY). unit: name by mode code."""


def decode_u16(payload: bytes, offset: int) -> int:
    return payload[offset] | (payload[offset + 1] << BYTE_BITS)


def decode_u32(payload: bytes, offset: int) -> int:
    return (
        payload[offset]
        | (payload[offset + 1] << BYTE_BITS)
        | (payload[offset + 2] << (2 * BYTE_BITS))
        | (payload[offset + 3] << (3 * BYTE_BITS))
    )


def status_name(code: int | None) -> str | None:
    return STATUS_NAMES.get(code, None) if code is not None else None


def u16(value: int) -> bytes:
    return int(value).to_bytes(2, "little", signed=False)


def u32(value: int) -> bytes:
    return int(value).to_bytes(4, "little", signed=False)


def parse_mask(mask_value: Any) -> bytes:
    if isinstance(mask_value, (bytes, bytearray)) and len(mask_value) == BOARD_MASK_BYTES:
        return bytes(mask_value)
    if isinstance(mask_value, list) and len(mask_value) == BOARD_MASK_BYTES:
        return bytes(int(v) & BYTE_MASK for v in mask_value)
    if isinstance(mask_value, str):
        parts = [part.strip() for part in mask_value.replace(",", " ").split() if part.strip()]
        if len(parts) != BOARD_MASK_BYTES:
            raise ValueError("board mask string must contain 8 bytes")
        return bytes(int(part, 0) & BYTE_MASK for part in parts)
    raise ValueError("board mask must be an 8-byte list or string")


def all_boards_mask() -> list[int]:
    return [BYTE_MASK] * BOARD_MASK_BYTES


def single_board_mask(channel: int, mux_port: int) -> list[int]:
    mask = [0] * BOARD_MASK_BYTES
    mask[channel] = 1 << mux_port
    return mask


def popcount8(value: int) -> int:
    value &= BYTE_MASK
    count = 0
    while value:
        count += value & 1
        value >>= 1
    return count


def count_mask_bits(mask: list[int]) -> int:
    return sum(popcount8(v) for v in mask)


def crc16_ccitt_false(data: bytes) -> int:
    crc = CRC16_INIT
    for byte in data:
        crc ^= byte << BYTE_BITS
        for _ in range(BYTE_BITS):
            if crc & CRC16_TOP_BIT:
                crc = ((crc << 1) ^ CRC16_POLY) & U16_MASK
            else:
                crc = (crc << 1) & U16_MASK
    return crc


@dataclass
class Frame:
    version: int
    type: int
    flags: int
    seq: int
    payload: bytes

    def encode(self) -> bytes:
        header = FRAME_HEADER.pack(
            self.version, self.type, self.flags, self.seq, len(self.payload) & U16_MASK
        )
        crc = crc16_ccitt_false(header + self.payload)
        return (bytes([RP2350_SOF0, RP2350_SOF1]) + header + self.payload
                + crc.to_bytes(FRAME_CRC_LEN, "little"))


class FrameParser:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[Frame]:
        self.buffer.extend(data)
        frames: list[Frame] = []
        while True:
            if len(self.buffer) < FRAME_PREFIX_LEN:
                return frames
            sof = self.buffer.find(bytes([RP2350_SOF0, RP2350_SOF1]))
            if sof < 0:
                self.buffer.clear()
                return frames
            if sof > 0:
                del self.buffer[:sof]
            if len(self.buffer) < FRAME_PREFIX_LEN:
                return frames
            version, ftype, flags, seq, length = FRAME_HEADER.unpack_from(
                self.buffer, FRAME_SOF_LEN)
            if length > RP2350_MAX_PAYLOAD:
                del self.buffer[:FRAME_SOF_LEN]
                continue
            total = FRAME_PREFIX_LEN + length + FRAME_CRC_LEN
            if len(self.buffer) < total:
                return frames
            payload = bytes(self.buffer[FRAME_PREFIX_LEN : FRAME_PREFIX_LEN + length])
            expected = int.from_bytes(self.buffer[FRAME_PREFIX_LEN + length : total], "little")
            actual = crc16_ccitt_false(bytes(self.buffer[FRAME_SOF_LEN : FRAME_PREFIX_LEN + length]))
            if actual == expected:
                frames.append(Frame(version, ftype, flags, seq, payload))
                del self.buffer[:total]
            else:
                del self.buffer[:FRAME_SOF_LEN]


LOW_PRIORITY_ATTR = "ct_low_priority"
"""Thread attribute that marks a background thread whose requests yield to every other request. source: design choice (see mark_low_priority). unit: attribute name."""


def mark_low_priority() -> None:
    """Call at the top of a BACKGROUND thread's loop (board monitor, PING):
    its requests then give way to every other request on the link."""
    setattr(threading.current_thread(), LOW_PRIORITY_ATTR, True)


class _PriorityLock:
    """The per-link request lock, with two priorities. Every request on a
    controller is serialized on one socket; a fire's set-up used to queue
    behind the board monitor's periodic reads, which a busy RP2350 can be
    slow to answer. Now a request from a thread marked low priority
    (mark_low_priority) waits whenever ANY normal request is waiting, so a
    core command goes next. It cannot preempt a request already on the wire --
    nothing can; that one finishes first. Normal requests keep FIFO-ish order
    among themselves. Context manager, like the Lock it replaces."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._held = False
        self._normal_waiting = 0

    def __enter__(self):
        low = bool(getattr(threading.current_thread(), LOW_PRIORITY_ATTR, False))
        with self._cv:
            if not low:
                self._normal_waiting += 1
            try:
                while self._held or (low and self._normal_waiting > 0):
                    self._cv.wait()
                self._held = True
            finally:
                if not low:
                    self._normal_waiting -= 1
        return self

    def __exit__(self, *exc):
        with self._cv:
            self._held = False
            self._cv.notify_all()
        return False


RESYNC_AFTER_TIMEOUTS = 2
"""Timeouts in a row on one link before the RP2350 parser resync is sent. source: design choice (2026-10-07 incident, see consecutive_timeouts). unit: timeouts."""
RESYNC_FILL = 520
"""Zero bytes sent to resync the RP2350 parser: its largest payload (512) + 2 CRC + slack. source: RP2350 uart_protocol.md section 6 (LEN up to 512) and section 19 (parser rules). unit: bytes."""
LINK_HOLD_S = 0.25
"""How long one request may hold its link while waiting for its reply. A normal reply takes 20-200 ms; after this the request waits on WITHOUT the link, so one lost reply no longer stalls every other request behind it. source: design choice (measured 20-200 ms replies, 2026-10-07 queue waits). unit: s."""
TIMINGS_KEPT = 400
"""Per-request timing rows a link client keeps for timing_summary(). source: design choice. unit: rows."""
FRAME_LOG_KEPT = 200
"""Decoded tx/rx frames and events a link client keeps for the GUI log. source: design choice. unit: frames."""
CONNECT_TIMEOUT_S = 4.0
"""TCP connect timeout to a bridge. source: design choice. unit: s."""
READ_POLL_TIMEOUT_S = 0.05
"""Socket read timeout of the reader loop (mirrors the serial client's 50 ms read timeout). source: design choice. unit: s."""
THREAD_JOIN_TIMEOUT_S = 0.2
"""How long disconnect() waits for the reader thread. source: design choice. unit: s."""
REQUEST_TIMEOUT_S = 1.0
"""Default time to wait for one request's response. source: design choice (uart_protocol.md section 18 recommends 100-2000 ms per command class). unit: s."""
TIMING_WINDOW_S = 60.0
"""Default window of timing_summary(). source: design choice. unit: s."""
PERCENTILE_P95 = 0.95
"""Quantile of the 95th percentile in timing_summary(). source: definition of the 95th percentile. unit: fraction."""
SLOWEST_TYPES_SHOWN = 5
"""Frame types listed as slowest in timing_summary(). source: design choice. unit: types."""
PIPELINE_WINDOW = 8
"""Default number of frames in flight in send_pipeline(). source: design choice (measured, ct-gui-send-pipeline-slow-link). unit: frames."""
PIPELINE_TIMEOUT_S = 2.5
"""Default per-frame timeout in send_pipeline(). source: design choice. unit: s."""
SOCKET_RECV_BYTES = 4096
"""Bytes read from a bridge socket per recv(). source: design choice. unit: bytes."""


CHANNEL_COUNT = 8
"""Channels of an RP2350 controller (channel 0..7), also bits per board-mask byte (mux port 0..7). source: RP2350 uart_protocol.md section 9.1. unit: channels."""


def _plane_end(planes: int) -> int:
    """Payload offset just past `planes` board-mask planes that follow the status byte."""
    return 1 + planes * BOARD_MASK_BYTES


def _mask_planes(payload: bytes, labels: list[str]) -> dict[str, list[int]]:
    """Split the board-mask planes that follow the status byte into {label: [8 bytes]}."""
    return {
        label: list(payload[_plane_end(i) : _plane_end(i + 1)])
        for i, label in enumerate(labels)
    }


_PRESENT_SINGLE = struct.Struct("<xBB7?")
"""CH_GET_PRESENT single-board reply: status, channel, mux port, 7 presence flags. source: RP2350 uart_protocol.md section 14.6. unit: bytes (10)."""
_PRESENT_FLAG_LABELS = ("mux_present", "tps_present", "ina_present", "enable_io_present",
                        "fault_io_present", "iso_io_present", "hv_io_present")
"""Names of the 7 presence flags of CH_GET_PRESENT in wire order. source: RP2350 uart_protocol.md section 14.6. unit: names."""
_PRESENT_MASK_LABELS = ["targeted_mask", "mux_present_mask", "tps_present_mask", "ina_present_mask",
                        "enable_io_present_mask", "fault_io_present_mask", "iso_io_present_mask",
                        "hv_io_present_mask"]
"""Names of the 8 board-mask planes of the multi-board CH_GET_PRESENT reply. source: RP2350 uart_protocol.md section 14.6. unit: names."""
_TCA_SELF_TEST_LABELS = ["targeted_mask", "enable_toggle_mask", "iso_toggle_mask",
                         "fault_live_mask", "hv_live_mask"]
"""Names of the board-mask planes of CH_TCA9554_SELF_TEST (outputs_tested byte follows). source: RP2350 src/uart/uart_protocol_service.cpp handleChTca9554SelfTest_. unit: names."""
_TCA_CHIP = struct.Struct("<BBBBB")
"""One TCA9554 record of CH_READ_TCA9554: config, input, output, polarity, okMask. source: RP2350 src/uart/uart_protocol_service.cpp handleChReadTca9554_. unit: bytes (5)."""
_TCA_CHIP_NAMES = ("enable", "fault", "iso", "hv")
"""TCA9554 chips of one channel in CH_READ_TCA9554 wire order. source: RP2350 src/uart/uart_protocol_service.cpp handleChReadTca9554_ (kChips). unit: names."""
_TCA_CHANNEL_BYTES = len(_TCA_CHIP_NAMES) * _TCA_CHIP.size
"""Bytes of one channel in CH_READ_TCA9554: 4 chips x 5 bytes. source: RP2350 src/uart/uart_protocol_service.cpp handleChReadTca9554_. unit: bytes."""
_DIAG_CHIP_LABELS = ("mux", "tps", "ina", "enable_io", "fault_io", "iso_io", "hv_io")
"""Chips probed by CH_GET_DIAGNOSIS in wire order. source: RP2350 src/uart/uart_protocol_service.cpp handleChGetDiagnosis_. unit: names."""
_DIAG_PLANES = ("addr", "reg", "op")
"""Probe stages of CH_GET_DIAGNOSIS: address ACK, register read, operational. source: RP2350 src/uart/uart_protocol_service.cpp handleChGetDiagnosis_. unit: names."""
_DIAG_MASK_SUFFIXES = ("_addr_mask", "_reg_mask", "_op_mask")
"""Name suffixes of the multi-board CH_GET_DIAGNOSIS planes, one per probe stage. source: RP2350 src/uart/uart_protocol_service.cpp handleChGetDiagnosis_. unit: names."""
_DIAG_SINGLE = struct.Struct(f"<xBB{len(_DIAG_PLANES) * len(_DIAG_CHIP_LABELS)}?")
"""CH_GET_DIAGNOSIS single-board reply: status, channel, mux port, 3 stages x 7 chip flags. source: RP2350 src/uart/uart_protocol_service.cpp handleChGetDiagnosis_. unit: bytes (24)."""
_BITMAP_LABELS = ["targeted_mask", "iso_enable_mask", "tps_enable_mask", "tps_fault_mask",
                  "hv_overcurrent_mask"]
"""Names of the board-mask planes of CH_GET_BOARD_BITMAPS. source: RP2350 uart_protocol.md section 14.7. unit: names."""
_INA_SINGLE = struct.Struct("<xBB?HH")
"""CH_GET_INA219 single-board reply: status, channel, mux port, present, bus mV (u16), current mA (u16). source: RP2350 uart_protocol.md section 14.5. unit: bytes (8)."""
_INA_ENTRY = struct.Struct("<BB?HH")
"""One entry of the paged CH_GET_INA219 reply: channel, mux port, present, bus mV, current mA. source: RP2350 uart_protocol.md section 14.5. unit: bytes (7)."""
_CACHED_SINGLE_HEAD = struct.Struct("<xBBBh")
"""CH_GET_CACHED_CURRENTS single-board reply up to the measured current: status, channel, mux, mode, measured mA (s16); the target mA (u16) follows when present. source: RP2350 uart_protocol.md section 17A.1. unit: bytes (6)."""
_CACHED_ENTRY = struct.Struct("<BBBhH")
"""One entry of the paged CH_GET_CACHED_CURRENTS reply: channel, mux, mode, measured mA (s16), target mA (u16). source: RP2350 uart_protocol.md section 17A.1. unit: bytes (7)."""
_TPS_SINGLE = struct.Struct("<xBB????")
"""CH_GET_TPS_STATUS single-board reply: status, channel, mux, present, enabled, fault active, HV overcurrent active. source: RP2350 uart_protocol.md section 14.4. unit: bytes (7)."""
_TPS_ENTRY = struct.Struct("<BB????BBH")
"""One entry of CH_GET_TPS_STATUS_PAGE: channel, mux, present, enabled, fault, hv overcurrent, raw status, operating mode, requested mV (u16). source: RP2350 uart_protocol.md section 14.4a. unit: bytes (10)."""
_TPS_REG = struct.Struct("<xBBBBH")
"""CH_READ/WRITE_TPS_REGISTER reply: status, channel, mux, register, width in bytes, value (u16). source: RP2350 uart_protocol.md sections 14.4c, 14.4d. unit: bytes (7)."""
_INA_REG = struct.Struct("<xBBBH")
"""CH_READ/WRITE_INA219_REGISTER reply: status, channel, mux, register, value (u16). source: RP2350 uart_protocol.md sections 14.5a, 14.5b. unit: bytes (6)."""
_PGA_SINGLE = struct.Struct("<xBB?B")
"""CH_SET_INA219_PGA single-board reply: status, channel, mux, applied, pga code. source: RP2350 uart_protocol.md section 14.5c. unit: bytes (5)."""
_PGA_MASK_LABELS = ["targeted_mask", "applied_mask", "failed_mask"]
"""Names of the board-mask planes of the multi-board CH_SET_INA219_PGA reply (pga code byte follows). source: RP2350 uart_protocol.md section 14.5c. unit: names."""
_HV_BYTES_LABELS = ["desired", "feedback"]
"""Names of the two 8-byte planes of HV_GET_ALL_BYTES (desired, feedback). source: RP2350 uart_protocol.md section 13.4. unit: names."""
_HV_PULSE_LABELS = ["applied_mask", "on_error_mask", "off_error_mask"]
"""Names of the board-mask planes of the HV_PULSE reply (measured width u32 follows). source: RP2350 uart_protocol.md section 13.7. unit: names."""
_SCHED_CAPS = struct.Struct("<xBBBH6HIB")
"""HV_SCHED_GET_CAPS reply: status, max entries, entry size, event record size, event log depth, 3 min verified pulse us, 3 latch latency us (u16 each), max run duration us (u32), feature bits. source: RP2350 uart_protocol.md section 17.1. unit: bytes (23)."""
_SCHED_ENTRY = struct.Struct("<xBBIIIHHB3B?")
"""HV_SCHED_GET_ENTRY reply: status, channel, bit, start delay us, on us, off us (u32), repeat, tolerance us (u16), verify mode, 3 reserved bytes, enabled. source: RP2350 uart_protocol.md section 17.2. unit: bytes (24)."""
_SCHED_STATUS = struct.Struct("<xBI8s8s8sHI")
"""HV_SCHED_GET_STATUS reply: status, state, t since start us (u32), active / on-error / off-error masks (8 bytes each), event log fill (u16), next sequence (u32). source: RP2350 uart_protocol.md section 17.8. unit: bytes (36)."""
_SCHED_START = struct.Struct("<xI8s8s")
"""HV_SCHED_START reply: status, start time us since boot (u32), active mask, rejected mask (8 bytes each). source: RP2350 uart_protocol.md section 17.10. unit: bytes (21)."""
_SCHED_STOP_LABELS = ["active_mask_after", "on_error_mask", "off_error_mask"]
"""Names of the board-mask planes of the HV_SCHED_STOP reply. source: RP2350 uart_protocol.md section 17.11. unit: names."""
_EVENT_LOG_HEAD = struct.Struct("<xIH")
"""HV_SCHED_GET_EVENT_LOG reply head: status, next sequence (u32), returned entries (u16). source: RP2350 uart_protocol.md section 17.13. unit: bytes (7)."""
_EVENT_LOG_ENTRY = struct.Struct("<IIIBBBBBBxx")
"""One HV schedule event record: seq, t_pre us, t_post us (u32), channel, bit, edge dir, pre bit, post bit, flags, 2 pad bytes. source: RP2350 uart_protocol.md section 17.13. unit: bytes (20)."""
_SCHED_CLEAR_LABELS = ["cleared_mask", "on_error_mask_after", "off_error_mask_after"]
"""Names of the board-mask planes of the HV_SCHED_CLEAR_ERRORS reply. source: RP2350 uart_protocol.md section 17.15. unit: names."""
_EVT_SCHED_STATE = struct.Struct("<BBIB")
"""EVENT_SCHEDULE_STATE payload: old state, new state, t since boot ms (u32), trigger. source: RP2350 uart_protocol.md section 16.5. unit: bytes (7)."""
_EVT_SCHED_COMPLETE = struct.Struct("<I8s8s")
"""EVENT_SCHEDULE_COMPLETE payload: t since start us (u32), completed mask, error mask (8 bytes each). source: RP2350 uart_protocol.md section 16.6. unit: bytes (20)."""
_EVT_SCHED_ERROR = struct.Struct("<BBBII")
"""EVENT_SCHEDULE_ERROR payload: channel, bit, kind, t since start us (u32), seq (u32). source: RP2350 uart_protocol.md section 16.7. unit: bytes (11)."""
_EVT_TELEMETRY_HEAD = struct.Struct("<B8sBBB8sB")
"""EVENT_TELEMETRY head: mode, board mask (8), cycle id, total entries, page start, HV feedback (8), returned entries. source: RP2350 uart_protocol.md section 16.4. unit: bytes (21)."""
_EVT_TELEMETRY_ENTRY = struct.Struct("<BBHH")
"""One EVENT_TELEMETRY entry: channel, mux, bus mV (u16), current mA (u16). source: RP2350 uart_protocol.md section 16.4. unit: bytes (6)."""
_EVT_HEARTBEAT = struct.Struct("<IBBB")
"""EVENT_HEARTBEAT payload: device uptime ms (u32), app state, fault bits, schedule state. source: RP2350 uart_protocol.md section 16.7a. unit: bytes (7)."""


class TcpProtocolClient:
    """
    TCP-transport equivalent of the UART GUI's `SerialProtocolClient`. The
    public surface (connect / disconnect / send_request / state / history /
    events / latest) is kept identical so the backend helpers port over
    line-for-line.
    """

    def __init__(self) -> None:
        self._socket: socket.socket | None = None
        self._host: str | None = None
        self._port: int | None = None
        self._lock = threading.Lock()
        self._request_lock = _PriorityLock()
        # Per-request timing, split in two: how long the request QUEUED for the
        # link (every request on one controller shares _request_lock -- the
        # board monitor, the PING, a schedule op) and how long the controller
        # took to ANSWER once it was sent. A slow fire is one or the other, and
        # they need opposite fixes. (monotonic t, type, wait_ms, rtt_ms, ok)
        self.timings: deque = deque(maxlen=TIMINGS_KEPT)
        # Parser resync. The RP2350's frame parser has no inter-byte timeout:
        # a frame that lost bytes in transit leaves it reading the NEXT frames
        # as payload (up to 512 bytes) before the CRC fails, and on a quiet
        # link that is tens of seconds of silence with the RP2350 alive
        # (2026-10-07 08:42, Power 1: ~60 s, no reset). After this many
        # timeouts in a row, RESYNC_FILL zero bytes are written: they finish
        # any half-read frame (bad CRC -> reset), and in the hunting state
        # they are console bytes that the console drops as overlong garbage.
        self.consecutive_timeouts = 0
        self.resync_flushes = 0
        self._pending: dict[tuple[int, int], Queue[Frame]] = {}
        self._seq = 1
        self._reader_thread: threading.Thread | None = None
        self._running = False
        self._parser = FrameParser()
        self._history: deque[dict[str, Any]] = deque(maxlen=FRAME_LOG_KEPT)
        self._events: deque[dict[str, Any]] = deque(maxlen=FRAME_LOG_KEPT)
        self._latest: dict[str, Any] = {
            "info": None,
            "status": None,
            "hv": None,
            "last_event": None,
            "schedule_status": None,
            "schedule_caps": None,
        }
        self._transport_error: str | None = None
        # Independent of TCP state: True once we have seen ANY framed RX from
        # the RP2350B since the current connect() — a valid response or an
        # unsolicited event. The bridge itself never produces frames, so this
        # is a pure controller-liveness signal.
        self._controller_responsive: bool = False
        self._last_controller_rx_ts: float | None = None

    def connect(self, host: str, port: int = BRIDGE_PORT, connect_timeout: float = CONNECT_TIMEOUT_S) -> None:
        self.disconnect()
        self._parser = FrameParser()
        self._transport_error = None
        self._controller_responsive = False
        self._last_controller_rx_ts = None
        sock = socket.create_connection((host, int(port)), timeout=connect_timeout)
        # Short read timeout gives the reader loop a regular chance to notice
        # disconnect/shutdown requests without blocking indefinitely. Mirrors
        # the serial client's 50 ms read timeout.
        sock.settimeout(READ_POLL_TIMEOUT_S)
        # Small writes should leave promptly — framing is complete per send.
        with suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._socket = sock
        self._host = host
        self._port = int(port)
        self._running = True
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()

    def disconnect(self) -> None:
        self._running = False
        sock = self._socket
        self._socket = None
        if sock is not None:
            with suppress(OSError):           # already closed / never connected
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()
        self._pending.clear()
        thread = self._reader_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            with suppress(RuntimeError):      # join() raises only that
                thread.join(timeout=THREAD_JOIN_TIMEOUT_S)
        self._reader_thread = None
        self._host = None
        self._port = None

    @property
    def connected(self) -> bool:
        return self._socket is not None and self._running

    def events(self) -> list:
        """Snapshot of recently RECEIVED unsolicited event frames (decoded). Used to
        consume firmware-PUSHED telemetry without issuing a request."""
        return list(self._events)

    def state(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "host": self._host if self.connected else None,
            "port": self._port if self.connected else None,
            "history": list(self._history),
            "events": list(self._events),
            "latest": self._latest,
            "transport_error": self._transport_error,
            "controller_responsive": self._controller_responsive,
            "last_controller_rx_ts": self._last_controller_rx_ts,
        }

    def send_request(
        self,
        frame_type: int,
        payload: bytes = b"",
        flags: int = 0,
        timeout: float = REQUEST_TIMEOUT_S,
    ) -> dict[str, Any]:
        sock = self._socket
        if not self.connected or sock is None:
            raise RuntimeError("Bridge is not connected")
        t_queue = time.monotonic()
        lock = self._request_lock
        lock.__enter__()
        held = True
        try:
            t_sent = time.monotonic()
            with self._lock:
                seq = self._seq & BYTE_MASK
                self._seq = (self._seq + 1) & BYTE_MASK
                full_flags = FLAG_ACK_REQUIRED | (flags & FLAG_TARGET_IS_SINGLE_BOARD)
                frame = Frame(VERSION, frame_type, full_flags, seq, payload)
                queue: Queue[Frame] = Queue(maxsize=1)
                key = (seq, frame_type)
                self._pending[key] = queue
                try:
                    sock.sendall(frame.encode())
                except OSError as exc:
                    self._pending.pop(key, None)
                    self._transport_error = str(exc)
                    raise RuntimeError(f"TCP send failed: {exc}") from exc
                self._append_history("tx", frame)
            # Hold the link only while a reply is still LIKELY. A normal one
            # takes 20-200 ms; past LINK_HOLD_S this request keeps waiting for
            # its own reply (matched by seq), but stops holding everyone else
            # off the link -- a lost reply used to block every other request on
            # this controller for the whole timeout (2026-10-07: queue waits of
            # 3.6 s behind replies that never came).
            try:
                response = queue.get(timeout=min(timeout, LINK_HOLD_S))
            except Empty:
                response = None
            if response is None:
                lock.__exit__(None, None, None)
                held = False
                try:
                    response = queue.get(timeout=max(0.0, timeout - (time.monotonic() - t_sent)))
                except Empty as exc:
                    self._pending.pop(key, None)
                    self.timings.append((t_sent, frame_type, (t_sent - t_queue) * MS_PER_S,
                                         (time.monotonic() - t_sent) * MS_PER_S, False))
                    self.consecutive_timeouts += 1
                    if self.consecutive_timeouts >= RESYNC_AFTER_TIMEOUTS:
                        self._resync_flush()
                    raise TimeoutError(
                        f"Timed out waiting for response to {TYPE_NAMES.get(frame_type, hex(frame_type))}"
                    ) from exc
            self.timings.append((t_sent, frame_type, (t_sent - t_queue) * MS_PER_S,
                                 (time.monotonic() - t_sent) * MS_PER_S, True))
            self.consecutive_timeouts = 0
            decoded = self._decode_frame(response)
            self._update_latest(decoded)
            return decoded
        finally:
            if held:
                lock.__exit__(None, None, None)

    def _resync_flush(self) -> None:
        """Write RESYNC_FILL zero bytes to put the RP2350's frame parser back to
        hunting for a start-of-frame (see consecutive_timeouts). Never raises:
        it runs on a request's failure path."""
        sock = self._socket
        if sock is None:
            return
        try:
            with self._lock:
                sock.sendall(bytes(RESYNC_FILL))
            self.resync_flushes += 1
            self.consecutive_timeouts = 0
            logging.getLogger("ct_gui").warning(
                "link %s: %d timeouts in a row -- sent %d zero bytes to resync the "
                "RP2350 frame parser (flush #%d)", self._host, RESYNC_AFTER_TIMEOUTS,
                RESYNC_FILL, self.resync_flushes)
        except OSError:
            pass

    def timing_summary(self, window_s: float = TIMING_WINDOW_S) -> dict:
        """Request timing over the last `window_s`: queue wait and answer time,
        median / 95th percentile / max, plus timeouts, and the slowest frame
        types by answer time. None fields when nothing was sent."""
        cut = time.monotonic() - window_s
        rows = [t for t in list(self.timings) if t[0] >= cut]
        ok_rtts = [r[3] for r in rows if r[4]]

        def pct(vals, q):
            if not vals:
                return None
            v = sorted(vals)
            return round(v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))], 1)
        waits = [r[2] for r in rows]
        rtts = [r[3] for r in rows if r[4]]
        by_type: dict = {}
        for r in rows:
            by_type.setdefault(r[1], []).append(r[3])
        slow = sorted(((TYPE_NAMES.get(t, hex(t)), round(max(v), 1), len(v))
                       for t, v in by_type.items()), key=lambda x: -x[1])[:SLOWEST_TYPES_SHOWN]
        return {"window_s": window_s, "requests": len(rows),
                "timeouts": sum(1 for r in rows if not r[4]),
                "resync_flushes": self.resync_flushes,
                "wait_ms": {"p50": pct(waits, 0.5), "p95": pct(waits, PERCENTILE_P95),
                            "max": round(max(waits), 1) if waits else None},
                "answer_ms": {"avg": round(sum(ok_rtts) / len(ok_rtts), 1) if ok_rtts else None,
                              "p50": pct(rtts, 0.5), "p95": pct(rtts, PERCENTILE_P95),
                              "max": round(max(rtts), 1) if rtts else None},
                "slowest_types": [{"type": n, "max_ms": m, "count": c} for n, m, c in slow]}

    def send_pipeline(self, requests, window: int = PIPELINE_WINDOW, timeout: float = PIPELINE_TIMEOUT_S,
                      on_progress=None):
        """Send many ACK'd frames with up to `window` in flight at once, so the
        per-frame round-trip latencies overlap instead of serializing. `requests`
        is a list of (frame_type, payload, flags); returns decoded responses in
        request order. A per-frame timeout/transport error becomes
        {'ok': False, 'error': ...} in that slot (the batch is not aborted).
        on_progress(done) is called as each response lands."""
        sock = self._socket
        if not self.connected or sock is None:
            raise RuntimeError("Bridge is not connected")
        n = len(requests)
        results: list = [None] * n
        inflight: list = []   # (index, key, queue) in send order
        done = 0
        with self._request_lock:   # exclusive for the whole batch (no PING interleave)
            nxt = 0
            while nxt < n or inflight:
                while len(inflight) < max(1, window) and nxt < n:
                    ft, payload, flags = requests[nxt]
                    with self._lock:
                        seq = self._seq & BYTE_MASK
                        self._seq = (self._seq + 1) & BYTE_MASK
                        full_flags = FLAG_ACK_REQUIRED | (flags & FLAG_TARGET_IS_SINGLE_BOARD)
                        frame = Frame(VERSION, ft, full_flags, seq, payload)
                        q: Queue[Frame] = Queue(maxsize=1)
                        key = (seq, ft)
                        self._pending[key] = q
                        try:
                            sock.sendall(frame.encode())
                        except OSError as exc:
                            self._pending.pop(key, None)
                            self._transport_error = str(exc)
                            raise RuntimeError(f"TCP send failed: {exc}") from exc
                        self._append_history("tx", frame)
                    inflight.append((nxt, key, q))
                    nxt += 1
                idx, key, q = inflight.pop(0)
                try:
                    resp = q.get(timeout=timeout)
                    results[idx] = self._decode_frame(resp)
                except Empty:
                    self._pending.pop(key, None)
                    results[idx] = {"ok": False, "error": "timeout"}
                done += 1
                if on_progress is not None:
                    on_progress(done)
        return results

    def _reader_loop(self) -> None:
        while self._running:
            sock = self._socket
            if sock is None:
                return
            try:
                data = sock.recv(SOCKET_RECV_BYTES)
            except socket.timeout:
                continue
            except (OSError, ConnectionError) as exc:
                self._transport_error = str(exc)
                self._running = False
                if self._socket is sock:
                    with suppress(OSError):   # the connection is already broken
                        sock.close()
                    self._socket = None
                self._pending.clear()
                return
            if not data:
                # Orderly peer shutdown — bridge closed the socket.
                self._transport_error = "bridge closed the connection"
                self._running = False
                if self._socket is sock:
                    with suppress(OSError):   # the connection is already broken
                        sock.close()
                    self._socket = None
                self._pending.clear()
                return
            for frame in self._parser.feed(data):
                self._append_history("rx", frame)
                self._controller_responsive = True
                self._last_controller_rx_ts = time.time()
                if frame.flags & FLAG_IS_EVENT:
                    event = self._decode_frame(frame)
                    self._events.append(event)
                    self._latest["last_event"] = event
                    continue
                key = (frame.seq, frame.type)
                queue = self._pending.pop(key, None)
                if queue is not None:
                    queue.put(frame)

    def _append_history(self, direction: str, frame: Frame) -> None:
        self._history.append(
            {
                "ts": time.time(),
                "dir": direction,
                "type": TYPE_NAMES.get(frame.type, hex(frame.type)),
                "flags": frame.flags,
                "seq": frame.seq,
                "payload_hex": frame.payload.hex(" "),
            }
        )

    def _decode_frame(self, frame: Frame) -> dict[str, Any]:
        payload = frame.payload
        is_event = bool(frame.flags & FLAG_IS_EVENT)
        # Event packets have no status byte — their payload starts with event data.
        # Only response frames carry a leading status byte.
        status = (payload[0] if payload else None) if not is_event else None
        decoded: dict[str, Any] = {
            "type": TYPE_NAMES.get(frame.type, hex(frame.type)),
            "seq": frame.seq,
            "flags": frame.flags,
            "status": STATUS_NAMES.get(status, None) if status is not None else None,
            "status_code": status,
            "payload_hex": payload.hex(" "),
            "raw": list(payload),
        }
        ok = status == 0x00
        single = bool(frame.flags & FLAG_TARGET_IS_SINGLE_BOARD)
        type_name = decoded["type"]

        if type_name in {"CH_GET_PRESENT", "CH_RESET_MUX"} and ok:
            if single and len(payload) >= _PRESENT_SINGLE.size:
                ch, mux, *present = _PRESENT_SINGLE.unpack_from(payload)
                decoded["decoded"] = {
                    "channel": ch,
                    "mux_port": mux,
                    **dict(zip(_PRESENT_FLAG_LABELS, present)),
                }
            elif len(payload) >= _plane_end(len(_PRESENT_MASK_LABELS)):
                decoded["decoded"] = _mask_planes(payload, _PRESENT_MASK_LABELS)
        elif type_name in {"CH_GET_I2C_ENABLE_MASK", "CH_SET_I2C_ENABLE_MASK"} and ok and len(payload) >= 2:
            decoded["decoded"] = {"mask": payload[1]}
        elif type_name == "CH_TCA9554_SELF_TEST" and ok and len(payload) >= _plane_end(len(_TCA_SELF_TEST_LABELS)) + 1:
            # status(1) + targeted(8) + enable_toggle(8) + iso_toggle(8)
            #   + fault_live(8) + hv_live(8) + outputs_tested(1).
            # Each plane: byte=channel, bit=muxPort. outputs_tested: bit=channel.
            out = _mask_planes(payload, _TCA_SELF_TEST_LABELS)
            out["outputs_tested_mask"] = payload[_plane_end(len(_TCA_SELF_TEST_LABELS))]
            decoded["decoded"] = out
        elif type_name == "CH_READ_TCA9554" and ok and len(payload) >= _plane_end(1) + CHANNEL_COUNT * _TCA_CHANNEL_BYTES:
            # status(1) + targeted(8) + per channel[8]: 4 chips x 5 bytes
            #   {config, input, output, polarity, okMask}. Chip order fixed:
            #   enable, fault, iso, hv. okMask bits: 1=config 2=input 4=output 8=pol.
            channels = []
            for ch in range(CHANNEL_COUNT):
                base = _plane_end(1) + ch * _TCA_CHANNEL_BYTES
                chips = {}
                for i, name in enumerate(_TCA_CHIP_NAMES):
                    config, inp, output, polarity, chip_ok = _TCA_CHIP.unpack_from(
                        payload, base + i * _TCA_CHIP.size)
                    chips[name] = {
                        "config": config,
                        "input": inp,
                        "output": output,
                        "polarity": polarity,
                        "ok": chip_ok,
                    }
                channels.append({"channel": ch, "chips": chips})
            decoded["decoded"] = {
                "targeted_mask": _mask_planes(payload, ["targeted_mask"])["targeted_mask"],
                "channels": channels,
            }
        elif type_name == "CH_GET_DIAGNOSIS" and ok:
            # Single-board: status + ch + muxPort + 7 addr + 7 reg + 7 op = 24 bytes.
            # Multi-board:  status + targeted(8) + 7x8 addr + 7x8 reg + 7x8 op = 177 bytes.
            if single and len(payload) >= _DIAG_SINGLE.size:
                ch, mux, *flags = _DIAG_SINGLE.unpack_from(payload)
                n_chips = len(_DIAG_CHIP_LABELS)
                decoded["decoded"] = {
                    "channel": ch,
                    "mux_port": mux,
                    **{
                        plane: dict(zip(_DIAG_CHIP_LABELS, flags[i * n_chips : (i + 1) * n_chips]))
                        for i, plane in enumerate(_DIAG_PLANES)
                    },
                }
            elif len(payload) >= _plane_end(1 + len(_DIAG_PLANES) * len(_DIAG_CHIP_LABELS)):
                labels = ["targeted_mask"] + [
                    f"{chip}{suffix}"
                    for suffix in _DIAG_MASK_SUFFIXES
                    for chip in _DIAG_CHIP_LABELS
                ]
                decoded["decoded"] = _mask_planes(payload, labels)
        elif type_name == "CH_GET_BOARD_BITMAPS" and ok and len(payload) >= _plane_end(len(_BITMAP_LABELS)):
            decoded["decoded"] = _mask_planes(payload, _BITMAP_LABELS)
        elif type_name == "CH_GET_INA219" and ok:
            if single and len(payload) >= _INA_SINGLE.size:
                ch, mux, present, bus_mv, current_ma = _INA_SINGLE.unpack_from(payload)
                decoded["decoded"] = {
                    "channel": ch,
                    "mux_port": mux,
                    "present": present,
                    "bus_mV": bus_mv,
                    "current_mA": current_ma,
                }
            elif len(payload) >= 4:
                total = payload[1]
                page_start = payload[2]
                count = payload[3]
                entries = []
                offset = 4
                for _ in range(count):
                    if offset + _INA_ENTRY.size > len(payload):
                        break
                    ch, mux, present, bus_mv, current_ma = _INA_ENTRY.unpack_from(payload, offset)
                    entries.append(
                        {
                            "channel": ch,
                            "mux_port": mux,
                            "present": present,
                            "bus_mV": bus_mv,
                            "current_mA": current_ma,
                        }
                    )
                    offset += _INA_ENTRY.size
                decoded["decoded"] = {
                    "total_matching_entries": total,
                    "page_start": page_start,
                    "returned_entries": count,
                    "entries": entries,
                }
        elif type_name == "CH_GET_CACHED_CURRENTS" and ok:
            # CC-loop cached currents (no I2C). entry = ch,mux,mode(u8),
            # measured_mA(int16), target_mA(u16) = 7 bytes.
            if single and len(payload) >= _CACHED_SINGLE_HEAD.size + 1:
                ch, mux, mode, measured = _CACHED_SINGLE_HEAD.unpack_from(payload)
                decoded["decoded"] = {
                    "channel": ch,
                    "mux_port": mux,
                    "mode": mode,
                    "measured_mA": measured,
                    "target_mA": (
                        decode_u16(payload, _CACHED_SINGLE_HEAD.size)
                        if len(payload) >= _CACHED_SINGLE_HEAD.size + 2 else 0
                    ),
                }
            elif len(payload) >= 4:
                total = payload[1]
                page_start = payload[2]
                count = payload[3]
                entries = []
                offset = 4
                # entry = ch(1)+mux(1)+mode(1)+measured(2)+target(2) = 7 bytes
                for _ in range(count):
                    if offset + _CACHED_ENTRY.size > len(payload):
                        break
                    ch, mux, mode, measured, target = _CACHED_ENTRY.unpack_from(payload, offset)
                    entries.append({
                        "channel": ch,
                        "mux_port": mux,
                        "mode": mode,
                        "measured_mA": measured,
                        "target_mA": target,
                    })
                    offset += _CACHED_ENTRY.size
                decoded["decoded"] = {
                    "total_matching_entries": total,
                    "page_start": page_start,
                    "returned_entries": count,
                    "entries": entries,
                }
        elif type_name == "CH_GET_TPS_STATUS" and ok and single and len(payload) >= _TPS_SINGLE.size:
            ch, mux, present, enabled, fault_active, hv_oc = _TPS_SINGLE.unpack_from(payload)
            decoded["decoded"] = {
                "channel": ch,
                "mux_port": mux,
                "present": present,
                "enabled": enabled,
                "fault_active": fault_active,
                "hv_overcurrent_active": hv_oc,
            }
        elif type_name == "CH_GET_TPS_STATUS_PAGE" and ok and len(payload) >= 4:
            total = payload[1]
            page_start = payload[2]
            count = payload[3]
            entries = []
            offset = 4
            for _ in range(count):
                if offset + _TPS_ENTRY.size > len(payload):
                    break
                (ch, mux, present, enabled, fault_active, hv_oc,
                 raw_status, operating_mode, requested_mv) = _TPS_ENTRY.unpack_from(payload, offset)
                entries.append(
                    {
                        "channel": ch,
                        "mux_port": mux,
                        "present": present,
                        "enabled": enabled,
                        "fault_active": fault_active,
                        "hv_overcurrent_active": hv_oc,
                        "raw_status": raw_status,
                        "operating_mode": operating_mode,
                        "requested_mV": requested_mv,
                    }
                )
                offset += _TPS_ENTRY.size
            decoded["decoded"] = {
                "total_matching_entries": total,
                "page_start": page_start,
                "returned_entries": count,
                "entries": entries,
            }
        elif type_name in {"CH_READ_TPS_REGISTER", "CH_WRITE_TPS_REGISTER"} and ok and len(payload) >= _TPS_REG.size:
            ch, mux, reg, width, value = _TPS_REG.unpack_from(payload)
            decoded["decoded"] = {
                "channel": ch,
                "mux_port": mux,
                "reg": reg,
                "width_bytes": width,
                "value": value,
            }
        elif type_name in {"CH_READ_INA219_REGISTER", "CH_WRITE_INA219_REGISTER"} and ok and len(payload) >= _INA_REG.size:
            ch, mux, reg, value = _INA_REG.unpack_from(payload)
            decoded["decoded"] = {
                "channel": ch,
                "mux_port": mux,
                "reg": reg,
                "value": value,
            }
        elif type_name == "CH_SET_INA219_PGA" and ok:
            if single and len(payload) >= _PGA_SINGLE.size:
                ch, mux, applied, pga_code = _PGA_SINGLE.unpack_from(payload)
                decoded["decoded"] = {
                    "channel": ch,
                    "mux_port": mux,
                    "applied": applied,
                    "pga_code": pga_code,
                }
            elif len(payload) >= _plane_end(len(_PGA_MASK_LABELS)) + 1:
                decoded["decoded"] = {
                    **_mask_planes(payload, _PGA_MASK_LABELS),
                    "pga_code": payload[_plane_end(len(_PGA_MASK_LABELS))],
                }
        elif type_name == "HV_GET_ALL_BYTES" and ok and len(payload) >= _plane_end(len(_HV_BYTES_LABELS)):
            decoded["decoded"] = _mask_planes(payload, _HV_BYTES_LABELS)
        elif type_name == "HV_PULSE" and ok and len(payload) >= _plane_end(len(_HV_PULSE_LABELS)) + 4:
            decoded["decoded"] = {
                **_mask_planes(payload, _HV_PULSE_LABELS),
                "measured_width_us": decode_u32(payload, _plane_end(len(_HV_PULSE_LABELS))),
            }
        elif type_name == "HV_SCHED_GET_CAPS" and ok and len(payload) >= _SCHED_CAPS.size:
            (max_entries, entry_size, record_size, log_depth,
             min_post_only, min_pre_post, min_pre_post_level,
             latch_post_only, latch_pre_post, latch_pre_post_level,
             max_run_us, feature_bits) = _SCHED_CAPS.unpack_from(payload)
            decoded["decoded"] = {
                "max_entries": max_entries,
                "entry_size_bytes": entry_size,
                "event_record_size_bytes": record_size,
                "event_log_depth": log_depth,
                "min_verified_pulse_us_post_only": min_post_only,
                "min_verified_pulse_us_pre_post": min_pre_post,
                "min_verified_pulse_us_pre_post_level": min_pre_post_level,
                "latch_latency_post_only_us": latch_post_only,
                "latch_latency_pre_post_us": latch_pre_post,
                "latch_latency_pre_post_level_us": latch_pre_post_level,
                "max_run_duration_us": max_run_us,
                "feature_bits": feature_bits,
            }
        elif type_name == "HV_SCHED_GET_ENTRY" and ok and len(payload) >= _SCHED_ENTRY.size:
            (ch, bit, start_delay, on_dur, off_dur, repeat, tolerance,
             verify_mode, *reserved, enabled) = _SCHED_ENTRY.unpack_from(payload)
            decoded["decoded"] = {
                "channel": ch,
                "bit": bit,
                "start_delay_us": start_delay,
                "on_duration_us": on_dur,
                "off_duration_us": off_dur,
                "repeat_count": repeat,
                "duration_tolerance_us": tolerance,
                "verify_mode": verify_mode,
                "verify_mode_name": SCHEDULE_VERIFY_MODES.get(verify_mode, "unknown"),
                "reserved": reserved,
                "enabled": enabled,
            }
        elif type_name == "HV_SCHED_SET_ENTRY" and ok and len(payload) >= 3:
            decoded["decoded"] = {
                "channel": payload[1],
                "bit": payload[2],
            }
        elif type_name == "HV_SCHED_GET_ENABLE_MATRIX" and ok and len(payload) >= _plane_end(1):
            decoded["decoded"] = _mask_planes(payload, ["enable"])
        elif type_name == "HV_SCHED_SET_ENABLE_BIT" and ok and len(payload) >= 4:
            decoded["decoded"] = {
                "channel": payload[1],
                "bit": payload[2],
                "enabled": bool(payload[3]),
            }
        elif type_name == "HV_SCHED_GET_STATUS" and ok and len(payload) >= _SCHED_STATUS.size:
            (state_code, t_since_start, active, on_err, off_err,
             log_fill, seq_next) = _SCHED_STATUS.unpack_from(payload)
            decoded["decoded"] = {
                "state": state_code,
                "state_name": SCHEDULE_STATE_NAMES.get(state_code, "unknown"),
                "t_since_start_us": t_since_start,
                "active_mask": list(active),
                "on_error_mask": list(on_err),
                "off_error_mask": list(off_err),
                "event_log_fill": log_fill,
                "event_log_seq_next": seq_next,
            }
        elif type_name == "HV_SCHED_ARM" and len(payload) >= 4:
            decoded["decoded"] = {
                "reject_channel": payload[1],
                "reject_bit": payload[2],
                "reject_reason": payload[3],
                "reject_reason_name": SCHEDULE_REJECT_REASONS.get(payload[3], "unknown"),
            }
        elif type_name == "HV_SCHED_START" and ok and len(payload) >= _SCHED_START.size:
            t_start, active, rejected = _SCHED_START.unpack_from(payload)
            decoded["decoded"] = {
                "t_start_us_since_boot": t_start,
                "active_mask": list(active),
                "rejected_mask": list(rejected),
            }
        elif type_name == "HV_SCHED_STOP" and ok and len(payload) >= _plane_end(len(_SCHED_STOP_LABELS)):
            decoded["decoded"] = _mask_planes(payload, _SCHED_STOP_LABELS)
        elif type_name == "HV_SCHED_GET_EVENT_LOG" and ok and len(payload) >= _EVENT_LOG_HEAD.size:
            seq_next, returned = _EVENT_LOG_HEAD.unpack_from(payload)
            entries = []
            offset = _EVENT_LOG_HEAD.size
            for _ in range(returned):
                if offset + _EVENT_LOG_ENTRY.size > len(payload):
                    break
                (seq, t_pre, t_post, ch, bit, edge_dir,
                 pre_bit, post_bit, flags) = _EVENT_LOG_ENTRY.unpack_from(payload, offset)
                entries.append(
                    {
                        "seq": seq,
                        "t_pre_us": t_pre,
                        "t_post_us": t_post,
                        "channel": ch,
                        "bit": bit,
                        "edge_dir": edge_dir,
                        "pre_bit": pre_bit,
                        "post_bit": post_bit,
                        "flags": flags,
                    }
                )
                offset += _EVENT_LOG_ENTRY.size
            decoded["decoded"] = {
                "seq_next": seq_next,
                "returned_entries": returned,
                "entries": entries,
            }
        elif type_name == "HV_SCHED_CLEAR_ERRORS" and ok and len(payload) >= _plane_end(len(_SCHED_CLEAR_LABELS)):
            decoded["decoded"] = _mask_planes(payload, _SCHED_CLEAR_LABELS)
        elif type_name == "EVENT_SCHEDULE_STATE" and len(payload) >= _EVT_SCHED_STATE.size:
            old_state, new_state, t_boot_ms, trigger = _EVT_SCHED_STATE.unpack_from(payload)
            decoded["decoded"] = {
                "old_state": old_state,
                "new_state": new_state,
                "old_state_name": SCHEDULE_STATE_NAMES.get(old_state, "unknown"),
                "new_state_name": SCHEDULE_STATE_NAMES.get(new_state, "unknown"),
                "t_since_boot_ms": t_boot_ms,
                "trigger": trigger,
            }
        elif type_name == "EVENT_SCHEDULE_COMPLETE" and len(payload) >= _EVT_SCHED_COMPLETE.size:
            t_since_start, completed, error = _EVT_SCHED_COMPLETE.unpack_from(payload)
            decoded["decoded"] = {
                "t_since_start_us": t_since_start,
                "completed_mask": list(completed),
                "error_mask": list(error),
            }
        elif type_name == "EVENT_SCHEDULE_ERROR" and len(payload) >= _EVT_SCHED_ERROR.size:
            ch, bit, kind, t_since_start, seq = _EVT_SCHED_ERROR.unpack_from(payload)
            decoded["decoded"] = {
                "channel": ch,
                "bit": bit,
                "kind": kind,
                "t_since_start_us": t_since_start,
                "seq": seq,
            }
        elif type_name == "EVENT_TELEMETRY" and len(payload) >= _EVT_TELEMETRY_HEAD.size:
            # Layout: mode(1) board_mask(8) cycle_id(1) total(1) page_start(1)
            #         hv_feedback(8) returned(1) [ch(1) mux(1) bus_mV(2) curr_mA(2)]xN
            (mode, board_mask, cycle_id, total, page_start,
             hv_feedback, returned) = _EVT_TELEMETRY_HEAD.unpack_from(payload)
            entries = []
            off = _EVT_TELEMETRY_HEAD.size
            for _ in range(returned):
                if off + _EVT_TELEMETRY_ENTRY.size > len(payload):
                    break
                ch, mux, bus_mv, current_ma = _EVT_TELEMETRY_ENTRY.unpack_from(payload, off)
                entries.append({
                    "channel": ch,
                    "mux_port": mux,
                    "bus_mV": bus_mv,
                    "current_mA": current_ma,
                })
                off += _EVT_TELEMETRY_ENTRY.size
            decoded["decoded"] = {
                "telemetry_mode": mode,
                "board_mask": list(board_mask),
                "cycle_id": cycle_id,
                "total_matching_entries": total,
                "page_start": page_start,
                "hv_feedback": list(hv_feedback),
                "returned_entries": returned,
                "entries": entries,
            }
        elif type_name == "EVENT_HEARTBEAT" and len(payload) >= _EVT_HEARTBEAT.size:
            uptime_ms, app_state, fault_bits, schedule_state = _EVT_HEARTBEAT.unpack_from(payload)
            decoded["decoded"] = {
                "device_uptime_ms": uptime_ms,
                "app_state": app_state,
                "fault_bits": fault_bits,
                "schedule_state": schedule_state,
                "schedule_state_name": SCHEDULE_STATE_NAMES.get(schedule_state, "unknown"),
            }
        return decoded

    def _update_latest(self, decoded: dict[str, Any]) -> None:
        type_name = decoded["type"]
        if type_name == "GET_INFO":
            self._latest["info"] = decoded
        elif type_name == "GET_STATUS":
            self._latest["status"] = decoded
        elif type_name in {"HV_GET_ALL_BYTES", "HV_GET_CHANNEL_BYTE", "HV_REFRESH_FEEDBACK"}:
            self._latest["hv"] = decoded
        elif type_name == "HV_SCHED_GET_STATUS":
            self._latest["schedule_status"] = decoded
        elif type_name == "HV_SCHED_GET_CAPS":
            self._latest["schedule_caps"] = decoded


SHV_STATUS_FIELDS = (
    ("state", "B"), ("stopReason", "B"), ("entryIndex", "H"), ("filamentIndex", "B"),
    ("pulsesThisFilament", "B"), ("entryCount", "H"), ("totalPulsesTarget", "I"),
    ("totalPulsesDone", "I"), ("elapsedMs", "I"), ("faultFilament", "B"),
    ("capabilityFlags", "B"), ("triggerEdges", "I"), ("uncounted", "I"), ("underfed", "I"),
    ("mismatches", "I"), ("rbSaturated", "I"), ("unsafeSlots", "Q"), ("off_mismatches", "I"),
    ("rbDropped", "I"), ("rbStale", "I"), ("rbIrqs", "I"), ("gated", "B"),
    ("releasedRows", "H"), ("droppedEdges", "I"), ("suppressedNotHot", "I"),
    ("skippedRows", "H"), ("cuts", "I"), ("cutsLate", "I"),
)
"""SHV_GET_STATUS reply fields after the status byte, in wire order, as (name, struct code); little endian. Fields from triggerEdges on are appended by newer firmware. source: RP2350 uart_protocol.md section 17A.0 (SHV_GET_STATUS 0x79); cuts and cutsLate follow it in the v3 firmware (the doc ends at skipped_rows). unit: (name, struct code)."""


def _shv_spans() -> dict[str, tuple[int, int]]:
    """{field: (start, end)} byte offsets of SHV_STATUS_FIELDS in the reply payload."""
    spans: dict[str, tuple[int, int]] = {}
    off = STATUS_BYTES
    for name, code in SHV_STATUS_FIELDS:
        size = struct.calcsize("<" + code)
        spans[name] = (off, off + size)
        off += size
    return spans


STATUS_BYTES = 1
"""Leading status byte of every RP2350 response payload. source: RP2350 uart_protocol.md section 10. unit: bytes."""
SHV_SPANS = _shv_spans()
"""Byte span (start, end) of each SHV_GET_STATUS field in the reply payload. source: RP2350 uart_protocol.md section 17A.0 (offsets @23, @27, ... @78 as listed there). unit: byte offsets."""
SHV_CAP_PRECISION = 0x01
"""capability_flags bit 0: PIO precision firing is live (else the bit-bang ISR path). source: RP2350 uart_protocol.md section 17A.0 (capability_flags table). unit: bit mask."""
SHV_CAP_ENVELOPE = 0x02
"""capability_flags bit 1: the kReadyOut pulse-envelope alarm was claimed. source: RP2350 uart_protocol.md section 17A.0 (capability_flags table). unit: bit mask."""
SHV_CAP_DELAY_APPLIES = 0x04
"""capability_flags bit 2: a trigger delay can be honoured on the live path. source: RP2350 uart_protocol.md section 17A.0 (capability_flags table). unit: bit mask."""
SHV_CAP_DELAY_NONZERO = 0x08
"""capability_flags bit 3: a non-zero trigger delay is configured. source: RP2350 uart_protocol.md section 17A.0 (capability_flags table). unit: bit mask."""
HEX_BASE = 16
"""Base of hex text in /api/raw payloads. source: definition of hexadecimal. unit: number base."""
CH_GET_POWER_STATE = 0x36
"""Frame type: read one board's power state. source: RP2350 include/uart/uart_protocol_types.h ChGetPowerState. unit: frame type code."""
CH_STARTUP_OCP = 0x37
"""Frame type: get/set the startup OCP floor. source: RP2350 include/uart/uart_protocol_types.h ChStartupOcp. unit: frame type code."""
CH_SLEW_RATE = 0x3C
"""Frame type: get/set the three voltage-ramp slew rates. source: RP2350 uart_protocol.md section 17A.1c (CH_SLEW_RATE 0x3C). unit: frame type code."""


def shv_status_field(p: bytes, name: str):
    """Value of one SHV_GET_STATUS field, or None when an older firmware's shorter
    reply does not hold it (absent, not zero)."""
    start, end = SHV_SPANS[name]
    return int.from_bytes(p[start:end], "little") if len(p) >= end else None


def shv_status_flag(p: bytes, bit: int | None, name: str = "capabilityFlags"):
    """A capability bit (bit given) or a whole-byte boolean (bit None) of an
    SHV_GET_STATUS field; None when the reply is too short to hold it."""
    value = shv_status_field(p, name)
    if value is None:
        return None
    return bool(value) if bit is None else bool(value & bit)


TYPE_IDS = {name: code for code, name in TYPE_NAMES.items()}
"""Command/event name to frame TYPE code (inverse of TYPE_NAMES). source: RP2350 uart_protocol.md section 11 (packet types). unit: type code by name."""
PAGE_MAX_ENTRIES_DEFAULT = 8
"""Default max_entries of a paged board query (CH_GET_INA219, CH_GET_TPS_STATUS_PAGE) when the caller gives none. source: design choice (uart_protocol.md section 14.5 only requires max_entries > 0). unit: entries."""
EVENT_LOG_MAX_ENTRIES_DEFAULT = 16
"""Default max_entries of HV_SCHED_GET_EVENT_LOG when the caller gives none. source: design choice (uart_protocol.md section 17.13: firmware may return fewer to fit the frame). unit: entries."""
DURATION_TOLERANCE_US_DEFAULT = 20
"""Default duration_tolerance_us of HV_SCHED_SET_ENTRY when the caller gives none. source: design choice (uart_protocol.md section 17.3 leaves it to the host). unit: us."""


def build_command_payload(command: str, body: dict[str, Any]) -> tuple[int, int, bytes]:
    command = command.upper()
    single = body.get("target") == "single"
    flags = FLAG_TARGET_IS_SINGLE_BOARD if single else 0

    def ocp_threshold_ma() -> int:
        return int(body.get("threshold_mA", body.get("milliamps", 0)))

    if command == "PING":
        return TYPE_IDS["PING"], 0, int(body.get("tag", 0)).to_bytes(4, "little")
    if command == "GET_INFO":
        return TYPE_IDS["GET_INFO"], 0, b""
    if command == "GET_STATUS":
        return TYPE_IDS["GET_STATUS"], 0, b""
    if command == "CLEAR_FAULTS":
        return TYPE_IDS["CLEAR_FAULTS"], 0, bytes([int(body.get("mask", 0)) & BYTE_MASK])
    if command == "ENTER_SAFE_STATE":
        return TYPE_IDS["ENTER_SAFE_STATE"], 0, bytes([int(body.get("reason", 0)) & BYTE_MASK])
    if command == "GET_EVENT_CONFIG":
        return TYPE_IDS["GET_EVENT_CONFIG"], 0, b""
    if command == "SET_EVENT_CONFIG":
        payload = bytes([int(body.get("event_enable_bits", 0)) & BYTE_MASK])
        payload += u16(int(body.get("telemetry_period_ms", 0)))
        payload += bytes([int(body.get("telemetry_mode", 0)) & BYTE_MASK])
        payload += parse_mask(body.get("board_mask", [0] * BOARD_MASK_BYTES))
        return TYPE_IDS["SET_EVENT_CONFIG"], 0, payload
    if command == "RUN_SCAN":
        return TYPE_IDS["RUN_SCAN"], 0, b""
    if command == "RUN_SELF_TEST":
        return TYPE_IDS["RUN_SELF_TEST"], 0, b""
    if command == "RUN_HV_SELF_TEST":
        return TYPE_IDS["RUN_HV_SELF_TEST"], 0, b""
    if command == "RUN_I2C_SELF_TEST":
        return TYPE_IDS["RUN_I2C_SELF_TEST"], 0, b""

    if command == "HV_SET_BIT":
        # writeMode (on the wire, final byte): 0=NoVerify, 1=Verify, 2=Force.
        # `force=True` overrides `verify` to send mode 2 (bench-debug path
        # that skips the auto-clear on mismatch).
        mode = 2 if body.get("force", False) else (1 if body.get("verify", True) else 0)
        payload = bytes(
            [
                int(body["channel"]) & BYTE_MASK,
                int(body["bit"]) & BYTE_MASK,
                1 if body.get("value", False) else 0,
                mode,
            ]
        )
        return TYPE_IDS["HV_SET_BIT"], 0, payload
    if command == "HV_SET_CHANNEL_BYTE":
        mode = 2 if body.get("force", False) else (1 if body.get("verify", True) else 0)
        payload = bytes(
            [
                int(body["channel"]) & BYTE_MASK,
                int(body["value"]) & BYTE_MASK,
                mode,
            ]
        )
        return TYPE_IDS["HV_SET_CHANNEL_BYTE"], 0, payload
    if command == "HV_GET_CHANNEL_BYTE":
        return TYPE_IDS["HV_GET_CHANNEL_BYTE"], 0, bytes([int(body["channel"]) & BYTE_MASK])
    if command == "HV_GET_ALL_BYTES":
        return TYPE_IDS["HV_GET_ALL_BYTES"], 0, b""
    if command == "HV_REFRESH_FEEDBACK":
        channel = body.get("channel", BYTE_MASK)
        return TYPE_IDS["HV_REFRESH_FEEDBACK"], 0, bytes([int(channel) & BYTE_MASK])
    if command == "HV_SET_MULTI_CHANNEL":
        values = body.get("values", [0] * BOARD_MASK_BYTES)
        if len(values) != BOARD_MASK_BYTES:
            raise ValueError("values must contain 8 channel bytes")
        payload = bytes([int(body.get("channel_mask", 0)) & BYTE_MASK])
        payload += bytes(int(v) & BYTE_MASK for v in values)
        mode = 2 if body.get("force", False) else (1 if body.get("verify", True) else 0)
        payload += bytes([mode])
        return TYPE_IDS["HV_SET_MULTI_CHANNEL"], 0, payload

    if command == "HV_PULSE":
        verify_mode = int(body.get("verify_mode", 0)) & BYTE_MASK
        width_us = int(body.get("width_us", 0))
        if single:
            channel = int(body["channel"]) & BYTE_MASK
            bit = int(body.get("bit", body.get("mux_port", 0))) & BYTE_MASK
            payload = bytes([channel, bit]) + u32(width_us) + bytes([verify_mode])
            return TYPE_IDS["HV_PULSE"], FLAG_TARGET_IS_SINGLE_BOARD, payload
        hv_mask = parse_mask(body.get("hv_mask", body.get("board_mask", [0] * BOARD_MASK_BYTES)))
        payload = hv_mask + u32(width_us) + bytes([verify_mode])
        return TYPE_IDS["HV_PULSE"], 0, payload

    if single:
        channel = int(body["channel"]) & BYTE_MASK
        mux = int(body["mux_port"]) & BYTE_MASK
        if command in {"CH_SET_ISO_ENABLE", "CH_SET_TPS_ENABLE"}:
            payload = bytes([channel, mux, 1 if body.get("enable", False) else 0])
            return (TYPE_IDS["CH_SET_ISO_ENABLE"] if command == "CH_SET_ISO_ENABLE" else TYPE_IDS["CH_SET_TPS_ENABLE"]), flags, payload
        if command == "CH_SET_TPS_VOLTAGE":
            payload = (
                bytes([channel, mux])
                + u16(int(body["millivolts"]))
                + bytes([1 if body.get("enable_after_set", True) else 0])
            )
            return TYPE_IDS["CH_SET_TPS_VOLTAGE"], flags, payload
        if command == "CH_SET_TPS_OCP_THRESHOLD":
            payload = bytes([channel, mux]) + u16(ocp_threshold_ma())
            return TYPE_IDS["CH_SET_TPS_OCP_THRESHOLD"], flags, payload
        if command == "CH_READ_TPS_REGISTER":
            payload = bytes(
                [
                    channel,
                    mux,
                    int(body["reg"]) & BYTE_MASK,
                    int(body.get("width_bytes", 1)) & BYTE_MASK,
                ]
            )
            return TYPE_IDS["CH_READ_TPS_REGISTER"], 0, payload
        if command == "CH_WRITE_TPS_REGISTER":
            payload = bytes(
                [
                    channel,
                    mux,
                    int(body["reg"]) & BYTE_MASK,
                    int(body.get("width_bytes", 1)) & BYTE_MASK,
                ]
            ) + u16(int(body["value"]))
            return TYPE_IDS["CH_WRITE_TPS_REGISTER"], 0, payload
        if command == "CH_READ_INA219_REGISTER":
            payload = bytes([channel, mux, int(body["reg"]) & BYTE_MASK])
            return TYPE_IDS["CH_READ_INA219_REGISTER"], 0, payload
        if command == "CH_WRITE_INA219_REGISTER":
            payload = bytes([channel, mux, int(body["reg"]) & BYTE_MASK]) + u16(int(body["value"]))
            return TYPE_IDS["CH_WRITE_INA219_REGISTER"], 0, payload
        if command == "CH_SET_INA219_PGA":
            payload = bytes([channel, mux, int(body["pga_code"]) & BYTE_MASK])
            return TYPE_IDS["CH_SET_INA219_PGA"], flags, payload
        if command in {"CH_GET_TPS_STATUS", "CH_GET_INA219", "CH_GET_PRESENT", "CH_GET_DIAGNOSIS"}:
            return TYPE_IDS[command], flags, bytes([channel, mux])

    mask = parse_mask(body.get("board_mask", [0] * BOARD_MASK_BYTES))
    if command in {"CH_SET_ISO_ENABLE", "CH_SET_TPS_ENABLE"}:
        payload = mask + bytes([1 if body.get("enable", False) else 0])
        return (TYPE_IDS["CH_SET_ISO_ENABLE"] if command == "CH_SET_ISO_ENABLE" else TYPE_IDS["CH_SET_TPS_ENABLE"]), 0, payload
    if command == "CH_SET_TPS_VOLTAGE":
        payload = (
            mask
            + u16(int(body["millivolts"]))
            + bytes([1 if body.get("enable_after_set", True) else 0])
        )
        return TYPE_IDS["CH_SET_TPS_VOLTAGE"], 0, payload
    if command == "CH_SET_TPS_OCP_THRESHOLD":
        payload = mask + u16(ocp_threshold_ma())
        return TYPE_IDS["CH_SET_TPS_OCP_THRESHOLD"], 0, payload
    if command == "CH_SET_INA219_PGA":
        payload = mask + bytes([int(body["pga_code"]) & BYTE_MASK])
        return TYPE_IDS["CH_SET_INA219_PGA"], 0, payload
    if command == "CH_GET_TPS_STATUS":
        return TYPE_IDS["CH_GET_TPS_STATUS"], 0, mask
    if command == "CH_GET_TPS_STATUS_PAGE":
        return (
            TYPE_IDS["CH_GET_TPS_STATUS_PAGE"],
            0,
            mask
            + bytes([int(body.get("page_start", 0)) & BYTE_MASK, int(body.get("max_entries", PAGE_MAX_ENTRIES_DEFAULT)) & BYTE_MASK]),
        )
    if command == "CH_GET_INA219":
        return (
            TYPE_IDS["CH_GET_INA219"],
            0,
            mask
            + bytes([int(body.get("page_start", 0)) & BYTE_MASK, int(body.get("max_entries", PAGE_MAX_ENTRIES_DEFAULT)) & BYTE_MASK]),
        )
    if command == "CH_GET_PRESENT":
        return TYPE_IDS["CH_GET_PRESENT"], 0, mask
    if command == "CH_GET_DIAGNOSIS":
        return TYPE_IDS["CH_GET_DIAGNOSIS"], 0, mask
    if command == "CH_GET_BOARD_BITMAPS":
        return TYPE_IDS["CH_GET_BOARD_BITMAPS"], 0, mask
    if command == "CH_GET_I2C_ENABLE_MASK":
        return TYPE_IDS["CH_GET_I2C_ENABLE_MASK"], 0, b""
    if command == "CH_SET_I2C_ENABLE_MASK":
        # Single-byte mask. Bit N = 1 means channel N enabled.
        return TYPE_IDS["CH_SET_I2C_ENABLE_MASK"], 0, bytes([int(body.get("mask", BYTE_MASK)) & BYTE_MASK])

    if command == "HV_SCHED_GET_CAPS":
        return TYPE_IDS["HV_SCHED_GET_CAPS"], 0, b""
    if command == "HV_SCHED_GET_ENTRY":
        return TYPE_IDS["HV_SCHED_GET_ENTRY"], 0, bytes([int(body["channel"]) & BYTE_MASK, int(body["bit"]) & BYTE_MASK])
    if command == "HV_SCHED_SET_ENTRY":
        reserved = body.get("reserved", [0, 0, 0])
        if len(reserved) != 3:
            raise ValueError("reserved must contain 3 bytes")
        payload = bytes([int(body["channel"]) & BYTE_MASK, int(body["bit"]) & BYTE_MASK])
        payload += u32(int(body.get("start_delay_us", 0)))
        payload += u32(int(body.get("on_duration_us", 0)))
        payload += u32(int(body.get("off_duration_us", 0)))
        payload += u16(int(body.get("repeat_count", 0)))
        payload += u16(int(body.get("duration_tolerance_us", DURATION_TOLERANCE_US_DEFAULT)))
        payload += bytes([int(body.get("verify_mode", 0)) & BYTE_MASK])
        payload += bytes(int(r) & BYTE_MASK for r in reserved)
        return TYPE_IDS["HV_SCHED_SET_ENTRY"], 0, payload
    if command == "HV_SCHED_GET_ENABLE_MATRIX":
        return TYPE_IDS["HV_SCHED_GET_ENABLE_MATRIX"], 0, b""
    if command == "HV_SCHED_SET_ENABLE_MATRIX":
        enable = parse_mask(body.get("enable", body.get("board_mask", [0] * BOARD_MASK_BYTES)))
        return TYPE_IDS["HV_SCHED_SET_ENABLE_MATRIX"], 0, enable
    if command == "HV_SCHED_SET_ENABLE_BIT":
        return TYPE_IDS["HV_SCHED_SET_ENABLE_BIT"], 0, bytes(
            [
                int(body["channel"]) & BYTE_MASK,
                int(body["bit"]) & BYTE_MASK,
                1 if body.get("enabled", False) else 0,
            ]
        )
    if command == "HV_SCHED_CLEAR":
        return TYPE_IDS["HV_SCHED_CLEAR"], 0, b""
    if command == "HV_SCHED_GET_STATUS":
        return TYPE_IDS["HV_SCHED_GET_STATUS"], 0, b""
    if command == "HV_SCHED_ARM":
        # ARM payload byte = trigger mode (NOT "force"):
        #   0 = software-startable  (fires on HV_SCHED_START)
        #   1 = wait for hardware trigger on SyncIn (fires on a SyncOut edge)
        mode = int(body.get("arm_mode", body.get("force", 0))) & BYTE_MASK
        return TYPE_IDS["HV_SCHED_ARM"], 0, bytes([mode])
    if command == "HV_SCHED_START":
        subset = parse_mask(body.get("subset_mask", [BYTE_MASK] * BOARD_MASK_BYTES))
        return TYPE_IDS["HV_SCHED_START"], 0, subset
    if command == "HV_SCHED_STOP":
        subset = parse_mask(body.get("subset_mask", [BYTE_MASK] * BOARD_MASK_BYTES))
        return TYPE_IDS["HV_SCHED_STOP"], 0, subset
    if command == "HV_SCHED_DISARM":
        return TYPE_IDS["HV_SCHED_DISARM"], 0, b""
    if command == "HV_SCHED_GET_EVENT_LOG":
        payload = u32(int(body.get("since_seq", 0)))
        payload += u16(int(body.get("max_entries", EVENT_LOG_MAX_ENTRIES_DEFAULT)))
        return TYPE_IDS["HV_SCHED_GET_EVENT_LOG"], 0, payload
    if command == "HV_SCHED_CLEAR_EVENT_LOG":
        return TYPE_IDS["HV_SCHED_CLEAR_EVENT_LOG"], 0, b""
    if command == "HV_SCHED_CLEAR_ERRORS":
        path_mask = parse_mask(body.get("path_mask", [BYTE_MASK] * BOARD_MASK_BYTES))
        return TYPE_IDS["HV_SCHED_CLEAR_ERRORS"], 0, path_mask

    raise ValueError(f"Unsupported UART command: {command}")


# --------------------------------------------------------------------------- #
# Bridge + controller discovery
# --------------------------------------------------------------------------- #
#
# Two distinct things can be alive or silent at any ESP32 bridge address:
#
#   1. The ESP32 itself — it runs the `config_portal` HTTP server on :80 and
#      the raw TCP byte pipe on :3333. The portal is served entirely by the
#      ESP32 and exposes per-unit identity (AP SSID `CTPower-XXXXXX`), the
#      current STA IP, and whether the :3333 slot is already owned by a
#      client. These facts are meaningful even when the RP2350B behind the
#      bridge is dead or missing.
#
#   2. The RP2350B controller — reachable *through* the bridge's :3333 byte
#      pipe. It speaks the UART protocol in `uart_protocol.md`. A PING frame
#      round-trip (sub-second on LAN when the controller is up) is the only
#      way to confirm it is actually running.
#
# The scanner reports both facets separately so the GUI can tell a user "the
# bridge is fine but your RP2350B isn't responding" vs. "nothing at all at
# this address". Subnet sweep: (a) 192.168.4.0/24 always, since that's the AP
# fallback, and (b) the /24 of whatever interface routes to the internet.

BRIDGE_HTTP_PORT = 80
"""TCP port of the ESP32 bridge's HTTP portal (config_portal). source: ESP32 include/config.h kHttpPort. unit: TCP port."""
BRIDGE_HTTP_TIMEOUT = 0.6
"""HTTP timeout when scraping a bridge's portal page during a LAN scan. source: design choice (LAN round trips are sub-second). unit: s."""
HTTP_OK = 200
"""HTTP status: success. source: RFC 9110 section 15.3.1. unit: HTTP status code."""
HTTP_BAD_REQUEST = 400
"""HTTP status: the device rejected the request. source: RFC 9110 section 15.5.1. unit: HTTP status code."""
HTTP_NOT_FOUND = 404
"""HTTP status: the bridge firmware has no such endpoint. source: RFC 9110 section 15.5.5. unit: HTTP status code."""
PORTAL_READ_BYTES = 8192
"""Bytes of the portal page read when scraping it (the status table sits at the top). source: design choice. unit: bytes."""
LOCAL_IP_PROBE_HOST = "8.8.8.8"
"""Public address a UDP socket is "connected" to so the OS picks the primary local IP (nothing is sent). source: design choice (any routable address). unit: IPv4 address."""
LOCAL_IP_PROBE_PORT = 80
"""Port of that UDP connect (never contacted). source: design choice. unit: UDP port."""
LOCAL_IP_PROBE_TIMEOUT_S = 0.3
"""Socket timeout of the primary-IP probe. source: design choice. unit: s."""
SUBNET_HOST_LIMIT = 255
"""Exclusive end of the host numbers swept in a /24 (hosts 1..254). source: IPv4 /24 addressing (255 is the broadcast address). unit: host number."""
IPV4_SORT_INVALID = 256
"""Sort key of a malformed address: after every valid octet (max 255). source: IPv4 octet range. unit: octet value."""
SCAN_PING_SEQ = 0x73
"""SEQ of the scan's one-off PING probe. source: design choice. unit: sequence number."""
SCAN_PING_TAG = 0xCAFEF00D
"""4-byte tag echoed by the PING probe. source: design choice (RP2350 uart_protocol.md section 12.1: PING payload is echoed). unit: u32."""
PROBE_RECV_BYTES = 512
"""Bytes read per recv() while waiting for the PING reply. source: design choice (>= one PING reply frame). unit: bytes."""
SCAN_CONNECT_TIMEOUT_S = 0.25
"""TCP connect timeout of one host probe in a LAN scan. source: design choice (LAN round trips are sub-second). unit: s."""
SCAN_MAX_WORKERS = 128
"""Parallel probes of a LAN scan. source: design choice. unit: threads."""
MV_PER_V = 1000.0
"""Millivolts per volt. source: SI. unit: mV/V."""
BYTES_PER_KIB = 1024
"""Bytes per KiB. source: IEC 80000-13. unit: bytes/KiB."""
ADC_WINDOW_SAMPLES_DEFAULT = 1000
"""Default samples of stm32_adc_window() (1000 = 1 ms at 1 MSPS). source: design choice. unit: samples."""
ADC_WINDOW_TIMEOUT_S = 1.5
"""HTTP timeout of stm32_adc_window(). source: design choice. unit: s."""
SYNC_CAPTURE_TIMEOUT_S = 60.0
"""Default HTTP timeout of a synced capture: the device blocks for the shot (+ external-trigger wait) before replying. source: design choice. unit: s."""
ADC_STREAM_MARGIN_S = 1.5
"""Slack added to n_samples / rate_hz when sizing the HTTP timeout of an ADC stream start. source: design choice. unit: s."""
ADC_CAPTURE_ARM_HTTP_TIMEOUT_S = 70.0
"""Default HTTP timeout of adc_capture_arm: above the device's 60 s GPIO-trigger wait cap. source: ESP32 /adc/capture/arm (60 s trigger wait cap), design choice. unit: s."""
ADC_DATA_TIMEOUT_S = 10.0
"""HTTP timeout when fetching captured ADC data from the device. source: design choice. unit: s."""
ADC_SPI_SHOT_TIMEOUT_S = 20.0
"""HTTP timeout of a bounded SPI shot, which blocks about n/fs s. source: design choice. unit: s."""
ADC_RATE_HZ_DEFAULT = 1000000
"""Default STM32 ADC sample rate for arming the pulse detector (1 MSPS). source: STM32G431 ADC streaming rate used by the GUI; design choice. unit: Hz."""
ADC_READY_SAMPLES_DEFAULT = 2000
"""Default window length of adc_ready_arm. source: design choice. unit: samples."""
ADC_RING_WINDOW_WAIT_MS = 1000
"""Default wait of adc_ring_window for an external trigger edge. source: design choice. unit: ms."""
ADC_RING_WINDOW_TIMEOUT_S = 6.0
"""Default HTTP timeout of the ring window calls. source: design choice. unit: s."""

_AP_SSID_RE = re.compile(r"CTPower-[0-9A-Fa-f]{6}")
"""Matches the bridge's access-point SSID (CTPower- plus 6 hex digits). source: ESP32 src/config_portal.cpp (AP name). unit: regular expression."""
_ROW_RE = re.compile(
    r"<tr>\s*<th>([^<]+)</th>\s*<td>(.*?)</td>\s*</tr>",
    re.IGNORECASE | re.DOTALL,
)
"""Matches one label/value row of the portal's status table. source: ESP32 src/config_portal.cpp (status page HTML). unit: regular expression."""
_TAG_RE = re.compile(r"<[^>]+>")
"""Matches an HTML tag, to strip it from a portal value. source: HTML syntax. unit: regular expression."""


def _strip_html(value: str) -> str:
    return unescape(_TAG_RE.sub("", value)).strip()


def fetch_bridge_info(host: str, timeout: float = BRIDGE_HTTP_TIMEOUT) -> dict[str, Any] | None:
    """
    GET http://{host}/ and extract the config_portal status table. Returns None
    if the HTTP request fails or the response doesn't look like the portal.

    The portal page renders `<tr><th>Label</th><td>Value</td></tr>` rows, so
    this is a simple scrape rather than a full HTML parse. Keys we care about
    are normalized into lowercase snake_case for downstream use.
    """
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 — trusted LAN, plain HTTP
            body = resp.read(PORTAL_READ_BYTES).decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
        return None

    # Hard sanity check: the portal's title + the CTPower-XXXXXX pattern must
    # both appear, or we treat this as "some other HTTP server on :80".
    if "CT Power Controller Bridge" not in body and "CT Power Bridge" not in body:
        return None
    ssid_match = _AP_SSID_RE.search(body)
    if ssid_match is None:
        return None

    info: dict[str, Any] = {
        "ap_ssid": ssid_match.group(0),
        "ap_ip": None,
        "sta_connected": None,
        "sta_ip": None,
        "tcp_port": None,
        "tcp_client_busy": None,
    }
    for label, raw_value in _ROW_RE.findall(body):
        key = label.strip().lower()
        value = _strip_html(raw_value)
        if key == "ap ip":
            info["ap_ip"] = value
        elif key == "sta":
            info["sta_connected"] = value.lower().startswith("connected")
        elif key == "sta ip":
            info["sta_ip"] = value
        elif key == "tcp port":
            try:
                info["tcp_port"] = int(value)
            except ValueError:
                pass
        elif key == "tcp client":
            info["tcp_client_busy"] = value.lower().startswith("yes")
    return info


def _primary_local_ip() -> str | None:
    """
    Infer the primary IPv4 by opening a UDP socket towards a public address.
    No traffic is actually sent — the OS just fills in the source address. This
    fails when there is no upstream route (e.g. joined to the ESP32 AP with no
    internet), in which case we return None and fall back to the AP subnet.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(LOCAL_IP_PROBE_TIMEOUT_S)
        sock.connect((LOCAL_IP_PROBE_HOST, LOCAL_IP_PROBE_PORT))
        ip = sock.getsockname()[0]
        return ip if isinstance(ip, str) and ip.count(".") == 3 else None
    except OSError:
        return None
    finally:
        sock.close()


def _candidate_hosts() -> list[str]:
    candidates: set[str] = set()
    # ESP32 AP gateway is always .1 in its own subnet.
    for i in range(1, SUBNET_HOST_LIMIT):
        candidates.add(f"192.168.4.{i}")

    primary = _primary_local_ip()
    if primary is not None:
        parts = primary.split(".")
        if len(parts) == 4:
            base = ".".join(parts[:3])
            for i in range(1, SUBNET_HOST_LIMIT):
                candidates.add(f"{base}.{i}")
            # Exclude our own IP so we don't waste a probe.
            candidates.discard(primary)

    def sort_key(ip: str) -> tuple[int, ...]:
        try:
            return tuple(int(part) for part in ip.split("."))
        except ValueError:
            return (IPV4_SORT_INVALID,)

    return sorted(candidates, key=sort_key)


def _probe_tcp(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def _probe_controller(host: str, port: int, timeout: float) -> dict[str, Any]:
    """
    Connect to the bridge, send a PING, and measure whether the RP2350B
    behind it answers. Returns `{responsive: bool, rtt_ms: int | None}`.

    This deliberately avoids borrowing the live `TcpProtocolClient` — the
    scan must be safe to run while the GUI has no session open, and must
    not leave probes contending for the bridge's single client slot beyond
    this short window.
    """
    seq = SCAN_PING_SEQ
    frame = Frame(VERSION, TYPE_IDS["PING"], FLAG_ACK_REQUIRED, seq,
                  SCAN_PING_TAG.to_bytes(4, "little")).encode()
    parser = FrameParser()
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(frame)
            deadline = start + timeout
            while time.monotonic() < deadline:
                try:
                    data = sock.recv(PROBE_RECV_BYTES)
                except socket.timeout:
                    break
                if not data:
                    break
                for reply in parser.feed(data):
                    if reply.type == TYPE_IDS["PING"] and reply.seq == seq:
                        return {
                            "responsive": True,
                            "rtt_ms": int((time.monotonic() - start) * MS_PER_S),
                        }
    except (OSError, socket.timeout):
        return {"responsive": False, "rtt_ms": None}
    return {"responsive": False, "rtt_ms": None}


def inspect_host(
    host: str,
    port: int = BRIDGE_PORT,
    connect_timeout: float = SCAN_CONNECT_TIMEOUT_S,
    controller_timeout: float = 0.5,
    http_timeout: float = BRIDGE_HTTP_TIMEOUT,
    probe_controller: bool = True,
) -> dict[str, Any]:
    """
    Gather ESP32-side and RP2350B-side facts about one host. This is the
    per-candidate worker used by `scan_for_bridge()`, but also callable
    directly when the UI wants to refresh a single row.
    """
    port_open = _probe_tcp(host, port, connect_timeout)

    # ESP32 side: talk to the portal on :80 regardless of whether :3333 is
    # open — it's possible (rarely) for the TCP bridge to be restarting while
    # the portal is up, and the UI still wants to show the bridge's name.
    bridge_info = fetch_bridge_info(host, timeout=http_timeout)
    bridge: dict[str, Any] = {
        "port_open": port_open,
        "http_reachable": bridge_info is not None,
        "name": bridge_info.get("ap_ssid") if bridge_info else None,
        "ap_ip": bridge_info.get("ap_ip") if bridge_info else None,
        "sta_connected": bridge_info.get("sta_connected") if bridge_info else None,
        "sta_ip": bridge_info.get("sta_ip") if bridge_info else None,
        "tcp_port": bridge_info.get("tcp_port") if bridge_info else None,
        "tcp_client_busy": bridge_info.get("tcp_client_busy") if bridge_info else None,
    }
    # "Bridge is here" = any evidence from either channel.
    bridge["present"] = port_open or bridge_info is not None

    # RP2350B side: only try the PING if :3333 is open AND the portal doesn't
    # already tell us someone else owns the slot. Probing a busy slot will
    # always report responsive=False and may kick the real client.
    controller: dict[str, Any] = {
        "responsive": False,
        "rtt_ms": None,
        "skipped_reason": None,
    }
    if probe_controller and port_open and not bridge.get("tcp_client_busy"):
        controller.update(_probe_controller(host, port, controller_timeout))
    elif not port_open:
        controller["skipped_reason"] = "tcp_closed"
    elif bridge.get("tcp_client_busy"):
        controller["skipped_reason"] = "slot_busy"
    elif not probe_controller:
        controller["skipped_reason"] = "not_requested"

    return {
        "host": host,
        "port": port,
        "bridge": bridge,
        "controller": controller,
    }


def scan_for_bridge(
    port: int = BRIDGE_PORT,
    connect_timeout: float = SCAN_CONNECT_TIMEOUT_S,
    controller_timeout: float = 0.5,
    http_timeout: float = BRIDGE_HTTP_TIMEOUT,
    max_workers: int = SCAN_MAX_WORKERS,
    probe_controller: bool = True,
) -> list[dict[str, Any]]:
    """
    Return every host where either the TCP bridge port or the HTTP portal
    answers. Each record carries separate `bridge` and `controller` blocks so
    the caller can distinguish "ESP32 is up, RP2350B is silent" from "nothing
    at all". The scan is parallelized per-candidate, so wall time is roughly
    max(connect_timeout, http_timeout, controller_timeout) on a cold LAN.
    """
    candidates = _candidate_hosts()

    # Stage 1: cheap TCP probe to narrow down the list. HTTP scrape + PING are
    # too slow to run against every /24 entry.
    opened: list[str] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_probe_tcp, host, port, connect_timeout): host for host in candidates}
        for fut in as_completed(futures):
            if fut.result():
                opened.append(futures[fut])

    def ip_sort(ip: str) -> tuple[int, ...]:
        try:
            return tuple(int(part) for part in ip.split("."))
        except ValueError:
            return (IPV4_SORT_INVALID,)

    opened.sort(key=ip_sort)
    if not opened:
        return []

    # Stage 2: per-host inspection (HTTP + optional PING), parallelized.
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(opened)))) as pool:
        futs = {
            pool.submit(
                inspect_host,
                host,
                port,
                connect_timeout,
                controller_timeout,
                http_timeout,
                probe_controller,
            ): host
            for host in opened
        }
        by_host: dict[str, dict[str, Any]] = {}
        for fut in as_completed(futs):
            host = futs[fut]
            try:
                by_host[host] = fut.result()
            except Exception as exc:  # pragmatic: don't let one bad host poison the scan
                by_host[host] = {
                    "host": host,
                    "port": port,
                    "bridge": {"present": True, "port_open": True, "http_reachable": False,
                               "name": None, "error": str(exc)},
                    "controller": {"responsive": False, "rtt_ms": None, "skipped_reason": "exception"},
                }
    for host in opened:
        results.append(by_host[host])
    return results


# -----------------------------------------------------------------------------
# ADC bridge HTTP helpers (talk to the device's :80 portal)
# -----------------------------------------------------------------------------
#
# The device exposes:
#   GET  /adc                        -> JSON {have, raw, total, total_hi, rate_hz, bits}
#   GET  /adc/burst?n=N              -> application/octet-stream of N * u16 LE
#   GET  /adc/stream                 -> JSON {active, packets, samples, drops}
#   POST /adc/stream/start?host=&port= (form-encoded body or query) -> text/plain
#   POST /adc/stream/stop                                            -> text/plain
#
# These helpers run from the GUI host (the laptop), not the device. They proxy
# through to the device's port 80. None of them are TCP-bridge aware — they
# don't touch the :3333 byte pipe and are safe to call while connected.

ADC_DEFAULT_HTTP_TIMEOUT = 1.0
"""Default HTTP timeout of the bridge's ADC/sync/STM32 endpoints. source: design choice. unit: s."""


def _http_get(url: str, timeout: float, accept_binary: bool = False) -> tuple[int, bytes, dict[str, str]]:
    """GET that returns (status, body_bytes, headers_dict). Headers are lowercased."""
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 trusted LAN
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, body, headers


def _http_post_form(url: str, fields: dict[str, str], timeout: float) -> tuple[int, str]:
    """POST application/x-www-form-urlencoded. Returns (status, text)."""
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # Surface the device's body as the message — endpoints reply text/plain.
        return exc.code, exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)


def adc_get_snapshot(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc"
    try:
        status, body, _ = _http_get(url, timeout=timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}"}
        return {"ok": True, "snapshot": json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_get_stream_status(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/stream"
    try:
        status, body, _ = _http_get(url, timeout=timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}"}
        return {"ok": True, "device_stream": json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


# -----------------------------------------------------------------------------
# STM32 status.
#
# NOTE: the previous (uncommitted) implementation here was a _Stm32BridgeClient
# that held a persistent TCP connection to the ESP32's :3335 transparent
# bridge and cached the 1 Hz EVT_HEARTBEAT frames, so the GUI saw real
# heartbeat cadence. That code was lost to a stray `git checkout`. This is a
# simpler HTTP-poll replacement against the device's /stm32 endpoint
# (config_portal handleStm32Status). Functionally equivalent for the badge;
# poll-rate rather than push. The cached-bridge version can be re-added later
# if the synthesized-tick smoothing matters.
# -----------------------------------------------------------------------------

STM32_BRIDGE_PORT = 3335
"""TCP port of the ESP32 transparent bridge to the STM32. source: ESP32 include/config.h kStmTcpPort. unit: TCP port."""


def fetch_stm32_status(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """GET the STM32 heartbeat/link status from the device's /stm32 endpoint."""
    if not host:
        return {"ever_seen": False, "age_ms": 0, "error": "no host"}
    try:
        status, body, _ = _http_get(f"http://{host}:{BRIDGE_HTTP_PORT}/stm32", timeout)
        if status != HTTP_OK:
            return {"ever_seen": False, "age_ms": 0, "error": f"HTTP {status}"}
        return json.loads(body.decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            json.JSONDecodeError) as exc:
        return {"ever_seen": False, "age_ms": 0, "error": str(exc)}


def fetch_wifi_diag(host: str, timeout: float = 2.0) -> dict[str, Any]:
    """GET the bridge ESP32's own WiFi link (/wifi/diag): rssi (dBm, this
    station), ap_rssi, channel, sta_bandwidth, ps (power save). Adds http_ms,
    the round trip of this request -- the ESP32 alone, no RP2350/STM32 behind
    it. On failure {"error": ...}, never a made-up reading."""
    if not host:
        return {"error": "no host"}
    t0 = time.monotonic()
    try:
        status, body, _ = _http_get(f"http://{host}:{BRIDGE_HTTP_PORT}/wifi/diag", timeout)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"error": str(exc)}
    ms = (time.monotonic() - t0) * MS_PER_S
    if status == HTTP_NOT_FOUND:
        return {"error": "this bridge firmware has no /wifi/diag", "http_ms": ms}
    if status != HTTP_OK:
        return {"error": f"HTTP {status}", "http_ms": ms}
    try:
        out = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return {"error": f"bad /wifi/diag reply: {exc}", "http_ms": ms}
    out["http_ms"] = ms
    return out


def _post_result(status: int, text: str) -> dict[str, Any]:
    """Standard result for a plain-text POST to the ESP32 bridge.

    On failure the reason goes in "error" -- the key every caller actually
    checks -- and not only in "message". This dict used to be hand-built at
    14 separate call sites and every one of them set "message" alone, so a
    failed call surfaced as a bare ok:False while the device's own
    explanation ("hsadc_config failed (UART)", "ds3502_set failed") was
    dropped on the floor. Each site had to REMEMBER to report the reason;
    none did. Building it in one place is what stops the next one forgetting.
    """
    ok = status == HTTP_OK
    body = text.strip()
    out = {"ok": ok, "status": status, "message": body}
    if not ok:
        out["error"] = f"HTTP {status}: {body or '(no detail)'}"
        return out
    # Some of these endpoints answer with JSON carrying their OWN ok/error, and
    # deliberately use HTTP 200 for "the request succeeded and the answer is no"
    # (same reasoning as sendNoDevice: a definite answer is not a transport
    # failure). Basing ok purely on the status code then reported a refused
    # operation as a success with the real answer stringified into "message" --
    # observed on ready_renew when nothing was armed: {"ok": True, "message":
    # '{"ok":false,"error":"not armed"}'}. Honour the embedded verdict.
    if body.startswith("{"):
        try:
            inner = json.loads(body)
        except ValueError:
            return out
        if isinstance(inner, dict):
            if inner.get("ok") is False:
                out["ok"] = False
                out["error"] = str(inner.get("error") or "device reported ok:false")
            # Merge the device's own fields up so callers do not have to parse
            # "message" themselves. Never overwrite ok/status/message/error.
            for k, v in inner.items():
                if k not in ("ok", "status", "message", "error"):
                    out.setdefault(k, v)
    return out


def _stm32_get_json(host: str, path: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    try:
        status, body, _ = _http_get(f"http://{host}:{BRIDGE_HTTP_PORT}{path}", timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}: {body.decode('utf-8','replace').strip()}"}
        return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # urllib RAISES on 4xx/5xx, so the branch above never runs for them and
        # str(exc) is only "HTTP Error 409: Conflict" -- the device's own
        # explanation is sitting in the response body and was being thrown away.
        # That cost real debugging time: the ESP32 replies "adc_window rejected
        # (ADC not streaming? arm HSADC first)", which says exactly what to do,
        # and the user saw a bare status name instead.
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace").strip()
        except Exception as exc:
            note_failure("_stm32_get_json: exc.read().decode('utf-8', 'replace').strip", exc)
        return {"ok": False, "status": exc.code,
                "error": f"HTTP {exc.code}: {detail}" if detail else str(exc)}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def _stm32_post(host: str, path: str, fields: dict[str, str],
                timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    try:
        status, text = _http_post_form(f"http://{host}:{BRIDGE_HTTP_PORT}{path}", fields, timeout)
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {}
        ok = status == HTTP_OK and body.get("ok", status == HTTP_OK)
        out = {"ok": ok, "status": status, **body, "message": text.strip()}
        # On failure carry the REASON in "error", the key every caller checks.
        # This used to set only "message", so a failed POST came back as a bare
        # ok:False with no explanation -- e.g. enable_emission() reported failure
        # while the ESP32 had said exactly why ("hv enable failed (UART)"). The
        # GET sibling (_stm32_get_json) always set "error"; this one never did,
        # so the two halves of the same module disagreed about how a failure is
        # reported. Don't clobber an "error" the device itself supplied.
        if not ok and not out.get("error"):
            detail = text.strip() or f"HTTP {status}"
            out["error"] = f"HTTP {status}: {detail}" if status != HTTP_OK else detail
        return out
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def stm32_ds3502_get(host: str, ch: str) -> dict[str, Any]:
    """Read a DS3502 wiper. ch = 0|1|2|ev|ei|fv."""
    return _stm32_get_json(host, f"/stm32/ds3502?ch={ch}")


def stm32_ds3502_set(host: str, ch: str, wiper: int) -> dict[str, Any]:
    """Set a DS3502 wiper (0..127)."""
    return _stm32_post(host, "/stm32/ds3502", {"ch": str(ch), "wiper": str(int(wiper))})


def stm32_hv_status(host: str) -> dict[str, Any]:
    """Read actual HV pin state and safety flags (emission_on, focus_on, ads1115_alert, amc3301_diag)."""
    return _stm32_get_json(host, "/stm32/hv_status")


def stm32_hv_guard(host: str, op: str | None = None, **cfg) -> dict[str, Any]:
    """The STM32's own HV guard (OP 0x1D, through the ESP32's /stm32/hv_guard).
    op None: status. op='clear': clear its latch (the rails stay off).
    op='config': enabled, thr, n, window, learn. Status fields: enabled,
    latched, learned, thr_counts, n_windows, window_samples, learn_windows,
    base_x16 / last_x16 / trip_mean_x16 / trip_base_x16 (ADC counts x 16),
    trips, windows. Older ESP32 firmware: HTTP 404; older STM32: 501."""
    if op is None:
        return _stm32_get_json(host, "/stm32/hv_guard")
    return _stm32_post(host, "/stm32/hv_guard",
                       {"op": str(op), **{k: str(int(v)) for k, v in cfg.items()}})


def stm32_hv_enable_set(host: str, ch: str, on: bool) -> dict[str, Any]:
    """Enable/disable an HV output. ch = 'emission' | 'focus'."""
    return _stm32_post(host, "/stm32/hv_enable", {"ch": str(ch), "on": "1" if on else "0"})


FOCUS_ADS_V_PER_HV_V = 0.009008
"""FOCUS_V divider, ADS1115 ch1: the pin sees Vout = -V_focus * 0.009008.
Converted HERE, from the raw pin mV the ESP32 sends, so a new divider only
needs this number changed -- no ESP32 reflash. The ESP32's own focus_v
(0-5 V -> 0..-1000 V, out of date) is replaced.
source: not found in the protocol docs (hardware ratio of the focus divider). unit: V at the pin per V of focus HV."""


def focus_hv_volts(pin_mv: float) -> float:
    """Focus rail volts (negative) from the ADS1115 ch1 pin voltage in mV."""
    return -(pin_mv / MV_PER_V) / FOCUS_ADS_V_PER_HV_V


def stm32_ads1115(host: str) -> dict[str, Any]:
    """Read the 4 ADS1115 channels (raw codes, mV, engineering units).
    focus_v is computed here from mv[1] (see FOCUS_ADS_V_PER_HV_V); a reply
    without it has no focus_v at all rather than the ESP32's stale value."""
    r = _stm32_get_json(host, "/stm32/ads1115")
    if isinstance(r, dict) and "focus_v" in r:
        mv = r.get("mv")
        try:
            r["focus_v"] = round(focus_hv_volts(float(mv[1])), 1)
        except (TypeError, ValueError, IndexError):
            r.pop("focus_v", None)
    return r


def stm32_adc_window(host: str, n: int = ADC_WINDOW_SAMPLES_DEFAULT) -> dict[str, Any]:
    """Pulse-INDEPENDENT windowed ADC summary (STM32 ground truth) over the next
    `n` samples (1000 = 1 ms @ 1 MSPS). Returns n/min/max/mean/rms/std/pp. Requires
    the high-speed ADC to be streaming (arm HSADC in detector mode first)."""
    return _stm32_get_json(host, f"/stm32/adc_window?n={int(n)}", timeout=ADC_WINDOW_TIMEOUT_S)


def stm32_hv_set_target(host: str, chan: str, target: int, tol: int = 4, max_step: int = 1) -> dict[str, Any]:
    """Closed-loop HV: drive DS3502 until ADS1115 ≈ `target` (counts). chan = 'emission'|'focus'."""
    return _stm32_post(host, "/stm32/hv_set_target",
                       {"chan": str(chan), "target": str(int(target)),
                        "tol": str(int(tol)), "max_step": str(int(max_step))})


def stm32_hv_get_target(host: str, chan: str) -> dict[str, Any]:
    """Read the closed-loop target/state for a channel (target, last_adc, active, at_target)."""
    return _stm32_get_json(host, f"/stm32/hv_get_target?chan={chan}")


def stm32_hv_clear_target(host: str, chan: str) -> dict[str, Any]:
    """Disable closed-loop for a channel (wiper stays put)."""
    return _stm32_post(host, "/stm32/hv_clear_target", {"chan": str(chan)})


def stm32_mams_cut(host: str, threshold: int | None = None) -> dict[str, Any]:
    """The STM32's mAms CUT (fw_build >= 0x00030002): read it, or set the
    threshold in LSB*samples (0 = off). {ok, threshold, cuts, last_cut_at_samples}."""
    if threshold is None:
        return _stm32_get_json(host, "/stm32/mams_cut")
    return _stm32_post(host, "/stm32/mams_cut", {"threshold": str(int(threshold))})


def stm32_cut_pulse(host: str, us: int) -> dict[str, Any]:
    """Drive the CUT line (STM32 PA2) high `us` microseconds now -- a wiring test
    of PA2 -> U23 -> RP2350 GP46 -> /OE with no HV. Refused while a cut is armed."""
    return _stm32_post(host, "/stm32/cut_pulse", {"us": str(int(us))}, timeout=4.0)


def stm32_i2c_scan(host: str) -> dict[str, Any]:
    """Scan the STM32's I2C bus (0x08..0x77); returns ACKed 7-bit addresses."""
    return _stm32_post(host, "/stm32/i2c_scan", {}, timeout=4.0)


def stm32_connect(host: str, port: int = STM32_BRIDGE_PORT) -> dict[str, Any]:
    """Compat shim. The HTTP-poll status path needs no persistent connection;
    return the current status so the connect flow has something to show."""
    _ = port
    return fetch_stm32_status(host)


def stm32_disconnect() -> None:
    """Compat shim — nothing to tear down in the HTTP-poll model."""
    return None


def stm32_connected() -> bool:
    return False


# -----------------------------------------------------------------------------
# Multi-device sync / trigger (device /sync/* endpoints)
# -----------------------------------------------------------------------------

def sync_get_status(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    try:
        status, body, _ = _http_get(f"http://{host}:{BRIDGE_HTTP_PORT}/sync/status", timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}"}
        return {"ok": True, **json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def sync_post_config(host: str, fields: dict[str, str],
                     timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    try:
        status, text = _http_post_form(
            f"http://{host}:{BRIDGE_HTTP_PORT}/sync/config", fields, timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": text.strip() or f"HTTP {status}"}
        return {"ok": True, **json.loads(text)}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def sync_post_fire(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    status, text = _http_post_form(f"http://{host}:{BRIDGE_HTTP_PORT}/sync/fire", {}, timeout)
    return _post_result(status, text)


def sync_post_abort(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    status, text = _http_post_form(f"http://{host}:{BRIDGE_HTTP_PORT}/sync/abort", {}, timeout)
    return _post_result(status, text)


_BURST_OLD_FW = "need count>0 & rate_hz>0"
"""Error text of ESP32 firmware that predates period_us and takes only an integer rate_hz, which can express only periods that divide 1 s (400 ms went out as 2 Hz = 500 ms). source: ESP32 src/config_portal.cpp (/sync/burst handler, old error string). unit: error text."""


def sync_post_burst(host: str, count: int, period_us: int,
                    timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Arm the HARDWARE-timed pulse train: ONE call, the ESP32 gptimer emits
    `count` SyncOut pulses `period_us` apart and stops itself. No HTTP per
    pulse -- the cadence is hardware-timed at the real trigger rate.

    Older ESP32 firmware has no period_us: there the train is sent as rate_hz
    only when that is EXACT (period divides 1 s), and refused otherwise --
    never sent at a different spacing than asked."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/sync/burst"
    status, text = _http_post_form(url, {"count": str(int(count)), "period_us": str(int(period_us))},
                                   timeout)
    if status == HTTP_BAD_REQUEST and _BURST_OLD_FW in text:
        if period_us <= 0 or US_PER_S % int(period_us):
            return {"ok": False, "status": status,
                    "error": (f"this ESP32's firmware takes the spacing only as a whole "
                              f"rate in Hz, which cannot make {period_us / (US_PER_S / MS_PER_S):g} ms (only "
                              f"periods that divide 1 s: 1, 2, 4, 5, 8, 10, 20, 25, 40, 50, "
                              f"100, 125, 200, 250, 500, 1000 ms ...) -- flash the ESP32 "
                              f"with period_us support, or use one of those")}
        status, text = _http_post_form(url, {"count": str(int(count)),
                                             "rate_hz": str(US_PER_S // int(period_us))}, timeout)
    try:
        body = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        body = {"error": text.strip()}
    return {"ok": status == HTTP_OK, "status": status, **body}


def sync_get_burst_status(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    try:
        status, body, _ = _http_get(f"http://{host}:{BRIDGE_HTTP_PORT}/sync/burst/status", timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}"}
        return {"ok": True, **json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def sync_post_burst_stop(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    status, text = _http_post_form(f"http://{host}:{BRIDGE_HTTP_PORT}/sync/burst/stop", {}, timeout)
    return _post_result(status, text)


def sync_post_capture(host: str, fields: dict[str, str],
                      timeout: float = SYNC_CAPTURE_TIMEOUT_S) -> dict[str, Any]:
    """Run a synced capture. Longer default timeout — the device blocks for
    the shot duration (+ external-trigger wait) before replying."""
    try:
        status, text = _http_post_form(
            f"http://{host}:{BRIDGE_HTTP_PORT}/sync/capture", fields, timeout)
        body = {}
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            pass
        return {"ok": status == HTTP_OK and body.get("ok", False),
                "status": status, **body,
                "message": body.get("err", text.strip())}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def sync_post_stream_capture(host: str, fields: dict[str, str],
                             timeout: float = SYNC_CAPTURE_TIMEOUT_S) -> dict[str, Any]:
    """Run a combined approach-A synced acquisition: the device streams
    n_samples of STM32 SPI ADC over UDP and pulses SyncOut mid-stream to fire
    the HV schedule. Blocks for the whole window (~n_samples/rate_hz s), so the
    caller should size the timeout from those fields."""
    n = int(fields.get("n_samples", 0) or 0)
    r = int(fields.get("rate_hz", 0) or 0)
    if n and r:
        timeout = max(timeout, (n / r) + 3.0)
    try:
        status, text = _http_post_form(
            f"http://{host}:{BRIDGE_HTTP_PORT}/sync/stream_capture", fields, timeout)
        body = {}
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            pass
        return {"ok": status == HTTP_OK and body.get("ok", False),
                "status": status, **body,
                "message": body.get("err", text.strip())}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_get_burst(host: str, count: int,
                  timeout: float = max(ADC_DEFAULT_HTTP_TIMEOUT, 2.0)) -> dict[str, Any]:
    """
    Fetch the most recent `count` samples as raw bytes. Returns a dict with
    keys (ok, status, bytes, headers). The device sends `application/octet-stream`
    of count*2 bytes (little-endian u16); the response also carries
    X-ADC-Rate-Hz / X-ADC-Bits / X-ADC-Count headers we forward verbatim.
    """
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/burst?n={int(count)}"
    try:
        status, body, headers = _http_get(url, timeout=timeout, accept_binary=True)
        if status != HTTP_OK:
            return {"ok": False, "status": status, "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, "status": HTTP_OK, "bytes": body, "headers": headers}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_post_stream_start(host: str, dest_host: str, dest_port: int,
                          source: str = "sampler",
                          rate_hz: int | None = None,
                          n_samples: int | None = None,
                          timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/stream/start"
    fields: dict[str, str] = {"host": dest_host,
                              "port": str(int(dest_port)),
                              "source": str(source)}
    if rate_hz is not None:
        fields["rate_hz"] = str(int(rate_hz))
    if n_samples is not None:
        fields["n_samples"] = str(int(n_samples))
    if source == "spi" and rate_hz and n_samples:
        timeout = max(timeout, (n_samples / rate_hz) + ADC_STREAM_MARGIN_S)
    try:
        status, text = _http_post_form(url, fields, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_post_stream_stop(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/stream/stop"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


# -----------------------------------------------------------------------------
# Passive UDP listener for the ADC stream
# -----------------------------------------------------------------------------
#
# The device's UDP wire format (see firmware include/adc_stream.h Header):
#   <I I Q q q I I H B B I  =  48 bytes
#     magic(4) seq(4) first_index(8) t_first_us(8) t_last_us(8)
#     rate_hz(4) dropped(4) count(2) bits(1) reserved(1) pad(4)
# followed by `count` little-endian u16 samples (12-bit data in low bits).
#
# The listener is intentionally lightweight: it does not buffer samples — only
# decodes headers and tracks rolling statistics. That is enough for the GUI to
# answer "are packets actually arriving and how fast" without dragging WebSocket
# / SSE / live plotting into this module. If/when a live plot is wanted, this is
# the natural place to add a ring of samples.

ADC_HEADER_BYTES = 48
"""Wire size of one ADC stream packet header. source: ESP32 include/adc_stream.h (static_assert sizeof(Header) == 48). unit: bytes."""
ADC_PACKED_BITS = 12
"""Sample width that is bit-packed on the wire (2 samples per 3 bytes). source: ESP32 include/adc_stream.h (Header.bits, 12-bit data). unit: bits."""
NIBBLE_MASK = 0x0F
"""Mask of the low 4 bits of a byte (the high nibble of a packed 12-bit sample). source: 12-bit packing of ESP32 adc_stream.cpp packSamples12. unit: bit mask."""
U32_HALF_RANGE = 0x7FFFFFFF
"""Largest forward step of a wrapping u32 packet counter that still counts as a gap (not a reorder). source: design choice (serial-number arithmetic, RFC 1982). unit: packets."""
ADC_RECORD_BUFFER_BYTES = 256 * BYTES_PER_KIB
"""File buffer of the ADC stream recording. source: design choice. unit: bytes."""
ADC_SOCKET_RCVBUF_BYTES = 4 * BYTES_PER_KIB * BYTES_PER_KIB
"""Receive buffer requested for the ADC stream socket. source: design choice. unit: bytes."""
ADC_SOCKET_POLL_S = 0.4
"""Accept/recv timeout of the ADC stream listener so it can notice stop(). source: design choice. unit: s."""
_ADC_HDR_FMT = "<IIQqqIIHBBI"
"""Struct format of the ADC stream packet header: magic, seq, first_index, t_first_us, t_last_us, rate_hz, dropped, count, bits, reserved, pad. source: ESP32 include/adc_stream.h (struct Header). unit: struct format."""
_ADC_HDR_LEN = struct.calcsize(_ADC_HDR_FMT)
"""Size of the ADC stream packet header computed from its format. source: ESP32 include/adc_stream.h (struct Header). unit: bytes."""
assert _ADC_HDR_LEN == ADC_HEADER_BYTES, f"unexpected adc header size {_ADC_HDR_LEN}"
ADC_MAGIC          = 0x31434441
"""'ADC1' -- legacy alias. source: ESP32 include/adc_stream.h kMagicSampler. unit: u32 tag."""
ADC_MAGIC_SAMPLER  = 0x31434441
"""'ADC1' -- ESP32 internal ADC. source: ESP32 include/adc_stream.h kMagicSampler. unit: u32 tag."""
ADC_MAGIC_SPI      = 0x32434441
"""'ADC2' -- STM32 SPI source. source: ESP32 include/adc_stream.h kMagicSpi. unit: u32 tag."""
ADC_MAGIC_SYNTH    = 0x53434441
"""'ADCS' -- synthetic load generator. source: ESP32 include/adc_stream.h kMagicSynth. unit: u32 tag."""
ADC_VALID_MAGICS = {ADC_MAGIC_SAMPLER, ADC_MAGIC_SPI, ADC_MAGIC_SYNTH}
"""Packet magics the listener accepts. source: ESP32 include/adc_stream.h (kMagic*). unit: set of u32 tags."""
ADC_MAGIC_NAMES = {
    ADC_MAGIC_SAMPLER: "sampler",
    ADC_MAGIC_SPI:     "spi",
    ADC_MAGIC_SYNTH:   "synth",
}
"""Source name by packet magic. source: ESP32 include/adc_stream.h (kMagic*). unit: name by u32 tag."""


class AdcUdpListener:
    """Threaded TCP listener for the device's ADC stream.

    Despite the legacy class name, this is now a TCP server: the device
    opens a single inbound connection at stream-start time and writes
    framed packets (48-byte Header + packed 12-bit payload). TCP's flow
    control replaces UDP's drop-on-overflow semantics — no samples are
    lost when the link transiently stalls.

    Wire payload is 12-bit packed (header.bits == 12). Unpack happens on
    the fly so samples_snapshot() callers still receive 16-bit u16-LE
    bytes exactly as before."""

    _BUF_BYTES = 32 * BYTES_PER_KIB
    """Rolling sample-byte ring of unpacked 16-bit samples (= 16384 u16 samples). source: design choice. unit: bytes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._port: int = 0
        self._sample_buf = bytearray(self._BUF_BYTES)
        self._sample_head = 0     # next write offset into _sample_buf (bytes)
        self._sample_filled = 0   # bytes ever written, capped at _BUF_BYTES
        self._record_fp = None    # optional file sink (raw u16 LE) for recording
        self._reset_stats()

    def _reset_stats(self) -> None:
        self._stats: dict[str, Any] = {
            "active": False,
            "port": 0,
            "packets": 0,
            "samples": 0,
            "drops_device": 0,
            "missed_packets": 0,  # gaps in `seq`
            "bad_magic": 0,
            "last_seq": None,
            "last_first_index": None,
            "last_t_first_us": None,
            "last_t_last_us": None,
            "last_rate_hz": None,
            "last_bits": None,
            "last_count": None,
            "last_recv_unix": None,
            "rate_hz_obs": None,    # samples/sec observed on the wire
            "buffered_samples": 0,  # u16 samples currently in the ring
            "session_started_unix": None,
        }

    def is_active(self) -> bool:
        with self._lock:
            return self._running

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._stats)

    def start(self, port: int, record_path: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": False, "error": "listener already running"}
            if record_path:
                try:
                    self._record_fp = open(record_path, "wb", buffering=ADC_RECORD_BUFFER_BYTES)
                except OSError as exc:
                    return {"ok": False, "error": f"record file: {exc}"}
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, ADC_SOCKET_RCVBUF_BYTES)
                sock.bind(("0.0.0.0", int(port)))
                sock.listen(1)
                sock.settimeout(ADC_SOCKET_POLL_S)
            except OSError as exc:
                if self._record_fp is not None:
                    with suppress(OSError):   # recording file: closing it can only fail with I/O
                        self._record_fp.close()
                    self._record_fp = None
                return {"ok": False, "error": str(exc)}
            self._sock = sock
            self._port = int(port)
            self._running = True
            self._reset_stats()
            self._sample_head = 0
            self._sample_filled = 0
            self._stats["active"] = True
            self._stats["port"] = self._port
            self._stats["session_started_unix"] = time.time()
            self._thread = threading.Thread(target=self._run, name="adc_udp_rx", daemon=True)
            self._thread.start()
            return {"ok": True, "port": self._port}

    def samples_snapshot(self, n: int) -> bytes:
        """
        Return the most recent `n` samples as little-endian u16 bytes
        (length = 2*n_actual, where n_actual = min(n, samples in ring)).
        Cheap, holds the listener lock only long enough to copy out.
        """
        if n <= 0:
            return b""
        want_bytes = min(int(n) * 2, self._BUF_BYTES)
        with self._lock:
            avail = min(self._sample_filled, want_bytes)
            if avail == 0:
                return b""
            head = self._sample_head
            start = (head - avail) % self._BUF_BYTES
            if start < head:
                return bytes(self._sample_buf[start:head])
            # Ring wrap.
            return bytes(self._sample_buf[start:]) + bytes(self._sample_buf[:head])

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self._running:
                return {"ok": True}
            self._running = False
            sock = self._sock
            self._sock = None
        if sock is not None:
            with suppress(OSError):
                sock.close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._record_fp is not None:   # rx thread has joined → safe to close
            with suppress(OSError):           # recording file: I/O only
                self._record_fp.flush()
                self._record_fp.close()
            self._record_fp = None
        with self._lock:
            self._stats["active"] = False
        return {"ok": True}

    def _run(self) -> None:
        # TCP listener: accept one device connection at a time, then parse
        # framed records (48-byte header + packed 12-bit payload) until the
        # peer closes (stream stopped) or stop() is called.
        first_pkt: tuple[int, int] | None = None
        last_seq: int | None = None
        while True:
            with self._lock:
                if not self._running:
                    return
                lsock = self._sock
            if lsock is None:
                return
            try:
                conn, _addr = lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(ADC_SOCKET_POLL_S)
            try:
                while True:
                    with self._lock:
                        if not self._running:
                            break
                    hdr_bytes = self._recv_exact(conn, _ADC_HDR_LEN)
                    if hdr_bytes is None:
                        break
                    try:
                        hdr = struct.unpack(_ADC_HDR_FMT, hdr_bytes)
                    except struct.error:
                        with self._lock:
                            self._stats["bad_magic"] += 1
                        break
                    (magic, seq, first_index, t_first_us, t_last_us,
                     rate_hz, dropped, count, bits, _, _) = hdr
                    if magic not in ADC_VALID_MAGICS:
                        with self._lock:
                            self._stats["bad_magic"] += 1
                        break

                    payload_len = self._payload_bytes(count, bits)
                    payload = self._recv_exact(conn, payload_len) \
                        if payload_len > 0 else b""
                    if payload is None:
                        break
                    samples_u16le = (self._unpack_12bit_to_u16le(payload, count)
                                     if bits == ADC_PACKED_BITS else payload)
                    source_name = ADC_MAGIC_NAMES.get(magic)

                    now = time.time()
                    with self._lock:
                        self._stats["packets"] += 1
                        self._stats["samples"] += count
                        self._stats["drops_device"] += dropped
                        ring_len = len(samples_u16le)
                        if ring_len > 0:
                            head = self._sample_head
                            end = head + ring_len
                            if end <= self._BUF_BYTES:
                                self._sample_buf[head:end] = samples_u16le
                                self._sample_head = end % self._BUF_BYTES
                            else:
                                first = self._BUF_BYTES - head
                                self._sample_buf[head:] = samples_u16le[:first]
                                self._sample_buf[:ring_len - first] = \
                                    samples_u16le[first:]
                                self._sample_head = ring_len - first
                            self._sample_filled = min(
                                self._sample_filled + ring_len, self._BUF_BYTES
                            )
                            self._stats["buffered_samples"] = \
                                self._sample_filled // 2
                        if last_seq is not None:
                            gap = (seq - last_seq - 1) & U32_MASK
                            if gap and gap < U32_HALF_RANGE:
                                self._stats["missed_packets"] += gap
                        last_seq = seq
                        self._stats["last_seq"] = seq
                        self._stats["last_first_index"] = first_index
                        self._stats["last_t_first_us"] = t_first_us
                        self._stats["last_t_last_us"] = t_last_us
                        self._stats["last_rate_hz"] = rate_hz
                        self._stats["last_bits"] = bits
                        self._stats["last_count"] = count
                        self._stats["last_recv_unix"] = now
                        self._stats["last_source"] = source_name
                        if first_pkt is None:
                            first_pkt = (first_index, t_first_us)
                        fi0, ts0 = first_pkt
                        dt = t_last_us - ts0
                        if dt > 0:
                            self._stats["rate_hz_obs"] = (
                                (first_index + count - fi0) * US_PER_S / dt
                            )
                    # File sink (recording): write every received sample (raw
                    # u16 LE) outside the stats lock so disk I/O can't stall
                    # status()/snapshot(). Only this rx thread writes it.
                    fp = self._record_fp
                    if fp is not None and samples_u16le:
                        try:
                            fp.write(samples_u16le)
                        except OSError:
                            pass
            finally:
                with suppress(OSError):
                    conn.close()
                first_pkt = None
                last_seq = None

    @staticmethod
    def _payload_bytes(count: int, bits: int) -> int:
        """Wire bytes for `count` samples at given bit depth. 12-bit packs
        2 samples per 3 bytes, with a 2-byte tail for an odd count."""
        if bits == ADC_PACKED_BITS:
            return (count // 2) * 3 + (2 if count & 1 else 0)
        return count * 2

    @staticmethod
    def _unpack_12bit_to_u16le(packed: bytes, count: int) -> bytes:
        """Convert packed 12-bit payload to a flat u16-LE byte string of
        length count*2. Matches firmware adc_stream.cpp::packSamples12."""
        out = bytearray(count * 2)
        di = 0
        si = 0
        for _ in range(count // 2):
            b0 = packed[si]; b1 = packed[si + 1]; b2 = packed[si + 2]
            s0 = b0 | ((b1 & NIBBLE_MASK) << BYTE_BITS)
            s1 = (b1 >> 4) | (b2 << 4)
            out[di]     = s0 & BYTE_MASK
            out[di + 1] = (s0 >> BYTE_BITS) & NIBBLE_MASK
            out[di + 2] = s1 & BYTE_MASK
            out[di + 3] = (s1 >> BYTE_BITS) & NIBBLE_MASK
            di += 4; si += 3
        if count & 1:
            b0 = packed[si]; b1 = packed[si + 1]
            s0 = b0 | ((b1 & NIBBLE_MASK) << BYTE_BITS)
            out[di]     = s0 & BYTE_MASK
            out[di + 1] = (s0 >> BYTE_BITS) & NIBBLE_MASK
        return bytes(out)

    def _recv_exact(self, conn: socket.socket, n: int) -> bytes | None:
        """Read exactly n bytes or None if peer closed / stop()."""
        buf = bytearray(n)
        off = 0
        while off < n:
            with self._lock:
                if not self._running:
                    return None
            try:
                got = conn.recv_into(memoryview(buf)[off:], n - off)
            except socket.timeout:
                continue
            except OSError:
                return None
            if got == 0:
                return None
            off += got
        return bytes(buf)


# -----------------------------------------------------------------------------
# Triggered-capture HTTP helpers (Mode 1)
# -----------------------------------------------------------------------------
#
# Maps to the device's:
#   GET  /adc/capture                 -> JSON {state, trigger, pre, post, ...}
#   POST /adc/capture/arm             -> arm software or GPIO trigger; blocks
#                                        until window is collected or timeout
#   GET  /adc/capture/data            -> raw u16 LE bytes; multiple GETs are safe
#   POST /adc/capture/clear           -> discard buffer, allow next arm

def adc_capture_info(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/capture"
    try:
        status, body, _ = _http_get(url, timeout=timeout)
        if status != HTTP_OK:
            return {"ok": False, "error": f"HTTP {status}"}
        return {"ok": True, "capture": json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_capture_arm(host: str, pre: int, post: int,
                    trigger: str = "software",
                    pin: int | None = None,
                    edge: str = "rising",
                    timeout_ms: int | None = None,
                    http_timeout: float = ADC_CAPTURE_ARM_HTTP_TIMEOUT_S) -> dict[str, Any]:
    """
    `http_timeout` must comfortably exceed the device's `timeout_ms` plus
    the post-fill duration. The device's GPIO-arm caps the trigger wait
    at 60 s, so 70 s default is a safe ceiling.
    """
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/capture/arm"
    fields = {"pre": str(int(pre)), "post": str(int(post)), "trigger": trigger}
    if trigger == "gpio":
        if pin is None:
            return {"ok": False, "error": "pin is required for gpio trigger"}
        fields["pin"] = str(int(pin))
        fields["edge"] = edge
        if timeout_ms is not None:
            fields["timeout_ms"] = str(int(timeout_ms))
    try:
        status, text = _http_post_form(url, fields, http_timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_capture_data(host: str, timeout: float = ADC_DATA_TIMEOUT_S) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/capture/data"
    try:
        status, body, headers = _http_get(url, timeout=timeout, accept_binary=True)
        if status != HTTP_OK:
            return {"ok": False, "status": status,
                    "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, "status": HTTP_OK, "bytes": body, "headers": headers}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def pulse_events_get(host: str, since: int = 0,
                     timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Fetch new STM32-measured pulse events with id > `since`. The host
    poll cursor lives in `last_id`; callers should persist it and pass it
    back as `since` to get only the delta on subsequent calls."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/pulse_events?since={int(since)}"
    try:
        status, body, _headers = _http_get(url, timeout=timeout)
        if status != HTTP_OK:
            return {"ok": False, "status": status,
                    "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, **json.loads(body.decode("utf-8"))}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError,
            json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_spi_shot_arm(host: str, n_samples: int, rate_hz: int,
                     timeout: float = ADC_SPI_SHOT_TIMEOUT_S) -> dict[str, Any]:
    """Fire a bounded STM32→ESP32 SPI shot into PSRAM. Blocks ~n/fs s while the
    STM32 ADC streams, then returns the device JSON (ok, n_samples, rate_hz,
    run_id, capture_us, preamble). The same shot drives the STM32 pulse_detector,
    so /pulse_events fills during it."""
    url = (f"http://{host}:{BRIDGE_HTTP_PORT}/adc/spi_shot_arm"
           f"?n_samples={int(n_samples)}&rate_hz={int(rate_hz)}")
    try:
        status, text = _http_post_form(url, {}, timeout)
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {}
        if status != HTTP_OK:
            return {"ok": False, "status": status,
                    "error": text.strip() or f"HTTP {status}", **body}
        return {"ok": True, "status": HTTP_OK, **body}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_spi_shot_data(host: str, timeout: float = ADC_DATA_TIMEOUT_S) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/spi_shot_data"
    try:
        status, body, headers = _http_get(url, timeout=timeout, accept_binary=True)
        if status != HTTP_OK:
            return {"ok": False, "status": status,
                    "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, "status": HTTP_OK, "bytes": body, "headers": headers}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


# ---- Continuous rolling-ring STM32 ADC capture (adc_spi.cpp ring_*) ----------
# ring_start arms the STM32 for continuous capture; a core-1 task drains
# DATA_READY blocks into a PSRAM ring. The same continuous stream feeds the
# STM32 pulse_detector, so /pulse_events fills while the ring runs.

def adc_ring_start(host: str, rate_hz: int,
                   timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/start?rate_hz={int(rate_hz)}"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_stop(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/stop"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_peek(host: str, n: int,
                  timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Newest `n` ring samples as raw u16 LE bytes + X-Ring-* headers."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/peek?n={int(n)}"
    try:
        status, body, headers = _http_get(url, timeout=timeout, accept_binary=True)
        if status != HTTP_OK:
            return {"ok": False, "status": status,
                    "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, "status": HTTP_OK, "bytes": body, "headers": headers}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_tap_start(host: str, dest_ip: str, port: int, decim: int = 1,
                       timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Stream the running ring to dest_ip:port over the adc_stream TCP socket
    (decimated to fs/decim) for host-side recording of the raw ADC waveform."""
    url = (f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/tap_start"
           f"?host={dest_ip}&port={int(port)}&decim={int(decim)}")
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_tap_stop(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/tap_stop"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_pulse_diag(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """STM32 pulse-detector diagnostics + ESP32-side RX counters. Used to ask the
    hardware whether the ADC is actually converting, rather than trusting any
    bookkeeping about whether something armed it."""
    return _stm32_get_json(host, "/pulse_diag", timeout)


def adc_ready_arm(host: str, rate_hz: int = ADC_RATE_HZ_DEFAULT, n_samples: int = ADC_READY_SAMPLES_DEFAULT,
                  bg_gap: int | None = None, bg_window: int | None = None,
                  ttl_ms: int | None = None,
                  timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Arm the RP2350->STM32 pulse-envelope relay AND (inside it) the STM32
    detector. This is what makes a fired pulse actually get MEASURED: the
    detector times each pulse from the real envelope on PA4, which only moves
    while the relay is mirroring GPIO39 -> GPIO34. adc_pulse_arm() alone arms the
    detector but not the relay, so PA4 never moves and a fire yields 0 events.

    bg_gap / bg_window are ONE symmetric pair in SAMPLES: the ESP32 applies each
    to BOTH sides of the envelope (settle, then average). Both the ESP32 and the
    STM32 REFUSE out-of-range values rather than clamping: window 1..1024, gap
    0..3072, and their sum <= 4096 (the STM32's raw-sample history). Clamping
    would be invisible at both ends -- background_n and background_gap also
    shrink legitimately when history is short, so a truncated request could not
    be told apart from one that simply ran out of history."""
    url = (f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ready_arm"
           f"?rate_hz={int(rate_hz)}&n_samples={int(n_samples)}")
    # Omitted entirely rather than sent as 0: the ESP32 falls back to its own
    # defaults for an absent param, and 0 means something different (a window of
    # 0 is "do not measure"). Passing 0 to mean "unspecified" would silently
    # turn the measurement off.
    if bg_gap    is not None: url += f"&bg_gap={int(bg_gap)}"
    if bg_window is not None: url += f"&bg_window={int(bg_window)}"
    # Same omit-vs-zero rule: ttl_ms=0 explicitly DISABLES the auto-disarm, so
    # sending 0 for "unspecified" would turn off the very recovery it is for.
    if ttl_ms    is not None: url += f"&ttl_ms={int(ttl_ms)}"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ready_renew(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Push the relay's auto-disarm deadline out by its TTL. For a run that
    legitimately outlasts it; an ordinary fire finishes well inside the
    default."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ready_renew"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ready_disarm(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ready_disarm"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ready_status(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    return _stm32_get_json(host, "/adc/ready_status", timeout)


def adc_pulse_arm(host: str, rate_hz: int = ADC_RATE_HZ_DEFAULT,
                  timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    """Arm the STM32 ADC for pulse-detect ONLY (EVT_PULSE over UART) — no ESP32
    continuous SPI read, so it won't load WiFi like the ring does. Use for
    per-pulse measurement/calibration."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/pulse_arm?rate_hz={int(rate_hz)}"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_pulse_disarm(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/pulse_disarm"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_window(host: str, pre: int, post: int, src: str = "fire",
                    timeout_ms: int = ADC_RING_WINDOW_WAIT_MS, timeout: float = ADC_RING_WINDOW_TIMEOUT_S) -> dict[str, Any]:
    """Trigger-aligned window extract from the running ring. src:
      'fire' → ESP32 pulses GP37 (sync_io::firePulse) and uses that exact edge µs;
      'gp40' → block up to timeout_ms for the external RP2350-echoed GP40 edge;
      'now'  → software trigger at the current time.
    Returns the device JSON (ok, pre, count, rate_hz, trigger_us)."""
    qs = f"?pre={int(pre)}&post={int(post)}&timeout_ms={int(timeout_ms)}"
    if src == "gp40":
        qs += "&src=gp40"
    elif src == "fire":
        qs += "&fire=1"
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/window{qs}"
    try:
        status, text = _http_post_form(url, {}, timeout)
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {}
        if status != HTTP_OK:
            return {"ok": False, "status": status, "error": text.strip() or f"HTTP {status}"}
        return {"ok": True, "status": HTTP_OK, **body}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def adc_ring_window_data(host: str, timeout: float = ADC_RING_WINDOW_TIMEOUT_S) -> dict[str, Any]:
    """The last extracted window as raw u16 LE bytes + X-Win-* headers."""
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/ring/window_data"
    try:
        status, body, headers = _http_get(url, timeout=timeout, accept_binary=True)
        if status != HTTP_OK:
            return {"ok": False, "status": status, "error": body.decode("utf-8", errors="replace")}
        return {"ok": True, "status": HTTP_OK, "bytes": body, "headers": headers}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def primary_local_ip() -> str | None:
    """Public alias for the host's primary IPv4 (the address the ESP32 ring tap
    connects back to). Falls back to None when there's no upstream route."""
    return _primary_local_ip()


# ---- ESP32-native framed command protocol (esp_cmd, TCP 3334) ---------------
# SOF 0xA5 0x5C | VER op flags seq len_lo len_hi | payload | CRC16-CCITT(LE).
# Used here for the Mode-2 fire-correlated per-pulse path: RING_PULSE_ARM /
# DISARM (request/response) + RING_PULSE_EVENT (pushed per GP40 edge). A
# persistent reader thread keeps the socket open so pushed events arrive.
ESP_CMD_PORT = 3334
"""TCP port of the ESP32-native framed command server. source: ESP32 include/config.h kEspCmdTcpPort. unit: TCP port."""
_ESP_SOF0 = RP2350_SOF0
"""First start-of-frame byte of the ESP32-native protocol (0xA5, shared by every family). source: ESP32 src/esp_cmd.cpp kSof0. unit: byte."""
_ESP_SOF1 = 0x5C
"""Second start-of-frame byte of the ESP32-native protocol (STM32 0x5B, RP2350 0x5A). source: ESP32 src/esp_cmd.cpp kSof1. unit: byte."""
_ESP_OP_PING = 0x01
"""esp_cmd op: echo the payload back. source: ESP32 include/esp_cmd.h kOpPing. unit: op code."""
_ESP_OP_RING_PULSE_ARM = 0x45
"""esp_cmd op: arm the fire-correlated per-pulse path (pre u32, post u32, thresh u16). source: ESP32 include/esp_cmd.h kOpRingPulseArm. unit: op code."""
_ESP_OP_RING_PULSE_DISARM = 0x46
"""esp_cmd op: disarm the per-pulse path. source: ESP32 include/esp_cmd.h kOpRingPulseDisarm. unit: op code."""
_ESP_OP_RING_PULSE_EVENT = 0x47
"""esp_cmd op of the pushed per-pulse summary event. source: ESP32 include/esp_cmd.h kOpRingPulseEvent. unit: op code."""
_ESP_F_RESP = FLAG_IS_RESPONSE
"""esp_cmd FLAGS bit 1: response frame (same bit as the RP2350 protocol). source: ESP32 src/esp_cmd.cpp kFlagIsResponse. unit: bit mask."""
_ESP_F_ERR = FLAG_IS_ERROR
"""esp_cmd FLAGS bit 2: error response (same bit as the RP2350 protocol). source: ESP32 src/esp_cmd.cpp kFlagIsError. unit: bit mask."""
_ESP_F_EVENT = FLAG_IS_EVENT
"""esp_cmd FLAGS bit 3: unsolicited event (same bit as the RP2350 protocol). source: ESP32 src/esp_cmd.cpp kFlagIsEvent. unit: bit mask."""
_ESP_EVENT_FMT = "<IqIIIHHIIq"
"""RING_PULSE_EVENT payload: seq u32 | t_edge_us i64 | fs_hz u32 | n u32 | pre u32 | baseline u16 | peak u16 | peak_index u32 | width u32 | integral i64. source: ESP32 include/esp_cmd.h (kOpRingPulseEvent payload). unit: struct format."""
_ESP_EVENT_LEN = struct.calcsize(_ESP_EVENT_FMT)
"""Bytes of one RING_PULSE_EVENT payload (44). source: ESP32 include/esp_cmd.h (kOpRingPulseEvent payload). unit: bytes."""
ESP_STATUS_MISSING = 0xFF
"""Status assumed for an esp_cmd response that carries no payload. source: design choice (no ESP32 status uses 0xFF). unit: status code."""
ESP_RECV_BYTES = 4096
"""Bytes read per recv() of the esp_cmd socket. source: design choice. unit: bytes."""
ESP_RX_BUF_LIMIT_BYTES = 4096
"""Unparsed esp_cmd bytes kept while hunting for a start of frame, before all but the last are dropped. source: design choice. unit: bytes."""
ESP_EVENTS_MAX = 1024
"""Buffered per-pulse events before the oldest are dropped. source: design choice. unit: events."""
ESP_EVENTS_KEEP = 512
"""Per-pulse events kept after the buffer overflowed. source: design choice. unit: events."""
ESP_CMD_POLL_TIMEOUT_S = 0.4
"""Socket read timeout of the esp_cmd reader so it notices disconnect. source: design choice. unit: s."""


def _esp_crc16(b: bytes) -> int:
    return crc16_ccitt_false(b)


class EspCmdClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._host: str | None = None
        self._seq = 1
        self._events: list[dict[str, Any]] = []   # assigned monotonic 'eid'
        self._event_next = 1
        self._pending: dict[int, list] = {}        # seq -> [status_or_None, Event]
        self._last_error: str | None = None

    def is_connected(self) -> bool:
        with self._lock:
            return self._running

    def connect(self, host: str) -> bool:
        with self._lock:
            if self._running and self._host == host:
                return True
            self._close_locked()
            try:
                s = socket.create_connection((host, ESP_CMD_PORT), timeout=2.0)
                s.settimeout(ESP_CMD_POLL_TIMEOUT_S)
            except OSError as exc:
                self._last_error = str(exc)
                return False
            self._sock = s
            self._host = host
            self._running = True
            self._thread = threading.Thread(target=self._run, name="esp_cmd_rx", daemon=True)
            self._thread.start()
            return True

    def _close_locked(self) -> None:
        self._running = False
        if self._sock is not None:
            with suppress(OSError):
                self._sock.close()
            self._sock = None

    def disconnect(self) -> None:
        with self._lock:
            self._close_locked()
            th = self._thread
            self._thread = None
        if th is not None:
            th.join(timeout=1.0)

    def _frame(self, op: int, payload: bytes, seq: int, flags: int = FLAG_ACK_REQUIRED) -> bytes:
        body = FRAME_HEADER.pack(VERSION, op, flags, seq & BYTE_MASK,
                                 len(payload) & U16_MASK) + payload
        c = _esp_crc16(body)
        return bytes([_ESP_SOF0, _ESP_SOF1]) + body + c.to_bytes(FRAME_CRC_LEN, "little")

    def request(self, op: int, payload: bytes = b"", timeout: float = 2.0) -> dict[str, Any]:
        with self._lock:
            if not self._running or self._sock is None:
                return {"ok": False, "error": "not connected"}
            seq = self._seq & BYTE_MASK
            self._seq = (self._seq + 1) & BYTE_MASK
            ev = threading.Event()
            self._pending[seq] = [None, ev]
            try:
                self._sock.sendall(self._frame(op, payload, seq, flags=FLAG_ACK_REQUIRED))
            except OSError as exc:
                self._pending.pop(seq, None)
                return {"ok": False, "error": str(exc)}
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(seq, None)
            return {"ok": False, "error": "response timeout"}
        with self._lock:
            status = self._pending.pop(seq, [None])[0]
        return {"ok": status == 0x00, "status": status}

    def arm(self, pre: int, post: int, thresh: int, report: int) -> dict[str, Any]:
        payload = struct.pack("<IIHB", int(pre) & U32_MASK, int(post) & U32_MASK,
                              int(thresh) & U16_MASK, int(report) & BYTE_MASK)
        return self.request(_ESP_OP_RING_PULSE_ARM, payload)

    def disarm(self) -> dict[str, Any]:
        return self.request(_ESP_OP_RING_PULSE_DISARM)

    def events_since(self, since: int) -> list[dict[str, Any]]:
        with self._lock:
            return [e for e in self._events if e["eid"] > since]

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"connected": self._running, "host": self._host,
                    "buffered": len(self._events), "last_eid": self._event_next - 1,
                    "error": self._last_error}

    def _run(self) -> None:
        buf = bytearray()
        while True:
            with self._lock:
                if not self._running:
                    return
                sock = self._sock
            if sock is None:
                return
            try:
                chunk = sock.recv(ESP_RECV_BYTES)
            except socket.timeout:
                continue
            except OSError:
                with self._lock:
                    self._running = False
                return
            if not chunk:   # peer closed
                with self._lock:
                    self._running = False
                return
            buf.extend(chunk)
            self._drain(buf)

    def _drain(self, buf: bytearray) -> None:
        while True:
            i = buf.find(b"\xA5\x5C")
            if i < 0:
                if len(buf) > ESP_RX_BUF_LIMIT_BYTES:
                    del buf[:-1]
                return
            if i:
                del buf[:i]
            if len(buf) < FRAME_PREFIX_LEN:
                return
            _ver, op, flags, seq, plen = FRAME_HEADER.unpack_from(buf, FRAME_SOF_LEN)
            total = FRAME_PREFIX_LEN + plen + FRAME_CRC_LEN
            if len(buf) < total:
                return
            body = bytes(buf[FRAME_SOF_LEN:FRAME_PREFIX_LEN + plen])
            crc = int.from_bytes(buf[FRAME_PREFIX_LEN + plen : total], "little")
            payload = bytes(buf[FRAME_PREFIX_LEN:FRAME_PREFIX_LEN + plen])
            del buf[:total]
            if _esp_crc16(body) != crc:
                continue
            self._dispatch(op, flags, seq, payload)

    def _dispatch(self, op: int, flags: int, seq: int, payload: bytes) -> None:
        if flags & _ESP_F_EVENT:
            if op == _ESP_OP_RING_PULSE_EVENT and len(payload) >= _ESP_EVENT_LEN:
                (pseq, t_edge_us, fs_hz, n, pre, baseline, peak, peak_index,
                 width, integral) = struct.unpack_from(_ESP_EVENT_FMT, payload, 0)
                with self._lock:
                    self._events.append({
                        "eid": self._event_next, "seq": pseq, "t_edge_us": t_edge_us,
                        "fs_hz": fs_hz, "n": n, "pre": pre, "baseline": baseline,
                        "peak": peak, "peak_index": peak_index, "width": width,
                        "integral": integral})
                    self._event_next += 1
                    if len(self._events) > ESP_EVENTS_MAX:
                        self._events = self._events[-ESP_EVENTS_KEEP:]
            return
        if flags & _ESP_F_RESP:
            status = payload[0] if payload else ESP_STATUS_MISSING
            with self._lock:
                p = self._pending.get(seq)
                if p is not None:
                    p[0] = status
                    p[1].set()


def adc_capture_clear(host: str, timeout: float = ADC_DEFAULT_HTTP_TIMEOUT) -> dict[str, Any]:
    url = f"http://{host}:{BRIDGE_HTTP_PORT}/adc/capture/clear"
    try:
        status, text = _http_post_form(url, {}, timeout)
        return _post_result(status, text)
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
