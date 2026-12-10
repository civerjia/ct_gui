"""backend: board monitor -- the cache reads and snapshot shape (its thread stays in _server).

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
    stm32_ads1115,
    stm32_adc_window,
    stm32_hv_set_target,
    stm32_hv_get_target,
    stm32_hv_clear_target,
)
from ct.paths import CALIB_DIR, LOG_DIR, RECORD_DIR, RUN_REPORT_DIR, STATE_DIR  # noqa: E402
from ct.paths import WEB_DIR as STATIC_DIR  # noqa: E402

from ._common import *  # noqa: F401,F403
from typing import TYPE_CHECKING
from ct.failures import note_failure  # noqa: E402

if TYPE_CHECKING:   # editors only: the annotations below name it
    from ._link import ControllerLink


# ── Board monitor: ONE reader per controller for the ring AND the matrix ────
# The ring (/api/telemetry) and the boards matrix (/api/board-snapshot) used to
# poll the RP2350 separately -- the matrix with live I2C (CH_GET_PRESENT, a
# paged live INA sweep) every ~500 ms, the ring with its own status + cached
# reads -- queueing on one link, timing each other out, and filling the gaps
# with 0 V. Now a single thread per controller reads the firmware's board cache
# (0x3D: no I2C -- the firmware's own power job keeps it, concurrently) and both
# endpoints serve from what it last read.
#
# A RUN IS DETERMINISTIC, and the cache must still be readable during it. While
# a schedule is armed or running the monitor drops to 1 Hz: SHV_GET_STATUS plus
# one 0x3D -- both no-I2C, but each reply costs the RP2350 core-0 UART time, so
# not at the idle rate -- and no bitmaps (TCA I2C; the firmware answers Busy to
# them during a run anyway). When the firmware's telemetry push is on, its
# newer values are laid over the 0x3D ones. Boards the run is not driving keep
# their last monitor reading, with its real age (firmware: the idle monitor is
# off during a run and does not expire them then).
MONITOR_PERIOD_S = 0.25
"""0x3D read cadence when idle
source: design choice. unit: s."""


MONITOR_RUN_STATUS_S = 1.0
"""status + 0x3D cadence while a run owns the board"""


MONITOR_BITMAP_PERIOD_S = 2.0
"""iso/tps-enable/fault bitmaps (TCA reads), idle only"""


MONITOR_HEALTH_PERIOD_S = 1.0
"""0x3E (lost boards / dark channels), idle AND during a run: no I2C"""
MONITOR_HEALTH_STALE_S = 5.0
"""older than this, the health fields are not served
source: design choice. unit: s."""
MONITOR_STALE_S = 2.0
"""a snapshot older than this is not served as data"""


MONITOR_BITMAP_HOLD_S = 10.0
"""a bitmap bit keeps its last GOOD value this long
source: design choice. unit: s."""


MONITOR_ARM_HINT_S = 2.0
"""an SHV_ARM this recent counts as a run already"""


_BOARD_MON_LOCK = threading.Lock()
"""Guards the board-monitor state."""


_BOARD_MON: dict[int, dict] = {}
"""controller (1-based) -> latest snapshot"""


BOARD_CACHE_PAGE_ENTRIES = 64
"""Entries asked for per CH_GET_BOARD_CACHE page.
source: RP2350b uart_protocol.md 17A.1d (maxEntries). unit: entries."""


BOARD_CACHE_HEADER_BYTES = 4
"""Bytes before the entries of a CH_GET_BOARD_CACHE reply (status, total, pageStart, returned).
source: RP2350b uart_protocol.md 17A.1d. unit: bytes."""


BOARD_CACHE_ENTRY_BYTES = 10
"""Bytes per CH_GET_BOARD_CACHE entry (channel, mux, flags, state, current, bus, age).
source: RP2350b uart_protocol.md 17A.1d. unit: bytes."""


BOARD_CACHE_CURRENT_OFFSET = 4
"""Offset of the i16 current in a board-cache entry. source: RP2350b uart_protocol.md 17A.1d. unit: bytes."""


BOARD_CACHE_BUS_OFFSET = 6
"""Offset of the u16 bus voltage in a board-cache entry. source: RP2350b uart_protocol.md 17A.1d. unit: bytes."""


BOARD_CACHE_AGE_OFFSET = 8
"""Offset of the u16 age in a board-cache entry. source: RP2350b uart_protocol.md 17A.1d. unit: bytes."""


BOARD_CACHE_AGE_UNKNOWN = 0xFFFF
"""Age value meaning the board has no valid age. source: RP2350b uart_protocol.md 17A.1d. unit: ms."""


BC_FLAG_NOT_READY = 0x80
"""Board-cache flags bit 7: channel not ready. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_TPS_OE = 0x40
"""Board-cache flags bit 6: TPS output enable. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_TPS_ANSWERED = 0x20
"""Board-cache flags bit 5: TPS answered. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_TPS_KNOWN = 0x10
"""Board-cache flags bit 4: TPS state known. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_FROM_CC_LOOP = 0x08
"""Board-cache flags bit 3: value comes from the CC loop. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_BUS_VALID = 0x04
"""Board-cache flags bit 2: bus voltage valid. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_CURRENT_VALID = 0x02
"""Board-cache flags bit 1: current valid. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


BC_FLAG_PRESENT = 0x01
"""Board-cache flags bit 0: board present. source: RP2350b uart_protocol.md 17A.1d. unit: bit mask."""


def read_board_cache(link: "ControllerLink", channels) -> dict | None:
    """Paged 0x3D read over `channels`: {(ch, mux): board dict}, or None if the
    read failed (never a half-filled dict reported as complete).

    Entry (10 bytes): channel, mux, flags, powerState, current_mA i16,
    bus_mV u16, age_ms u16. flags: bit0 present, bit1 current valid, bit2 bus
    valid, bit3 from CC loop, bit4 TPS known, bit5 TPS answered, bit6 TPS OE,
    bit7 channel not ready. An invalid value is None here, never 0."""
    mask = bytearray(I2C_CHANNELS_PER_CONTROLLER)
    for c in channels:
        if 0 <= int(c) < I2C_CHANNELS_PER_CONTROLLER:
            mask[int(c)] = BYTE_MASK
    out: dict[tuple, dict] = {}
    page_start, guard = 0, 0
    while guard < PAGED_READ_MAX_PAGES:
        guard += 1
        resp = link.request(CH_GET_BOARD_CACHE, bytes(mask) + bytes([page_start & BYTE_MASK, BOARD_CACHE_PAGE_ENTRIES]),
                            flags=0, timeout=READ_TIMEOUT_S)
        raw = reply_raw(resp) or []
        if len(raw) < 4 or raw[0] != 0:
            return None
        total, returned = raw[1], raw[3]
        if len(raw) < BOARD_CACHE_HEADER_BYTES + returned * BOARD_CACHE_ENTRY_BYTES:
            return None
        for i in range(returned):
            e = raw[BOARD_CACHE_HEADER_BYTES + i * BOARD_CACHE_ENTRY_BYTES:
                    BOARD_CACHE_HEADER_BYTES + (i + 1) * BOARD_CACHE_ENTRY_BYTES]
            flags = e[2]
            cur = int.from_bytes(bytes(e[BOARD_CACHE_CURRENT_OFFSET:BOARD_CACHE_CURRENT_OFFSET + 2]), "little", signed=True)
            bus = int.from_bytes(bytes(e[BOARD_CACHE_BUS_OFFSET:BOARD_CACHE_BUS_OFFSET + 2]), "little")
            age = int.from_bytes(bytes(e[BOARD_CACHE_AGE_OFFSET:BOARD_CACHE_AGE_OFFSET + 2]), "little")
            not_ready = bool(flags & BC_FLAG_NOT_READY)
            tps_known = bool(flags & BC_FLAG_TPS_KNOWN) and not not_ready
            out[(e[0], e[1])] = {
                "known": not not_ready,
                "present": bool(flags & BC_FLAG_PRESENT) and not not_ready,
                "current_mA": cur if flags & BC_FLAG_CURRENT_VALID else None,
                "bus_mV": bus if flags & BC_FLAG_BUS_VALID else None,
                "from_cc_loop": bool(flags & BC_FLAG_FROM_CC_LOOP),
                "tps_present": bool(flags & BC_FLAG_TPS_ANSWERED) if tps_known else None,
                "oe": bool(flags & BC_FLAG_TPS_OE) if tps_known else None,
                "power_state": e[3],
                "age_ms": None if age == BOARD_CACHE_AGE_UNKNOWN else age,
            }
        if returned == 0 or page_start + returned >= total:
            break
        page_start += returned
    return out


def _pushed_boards(link: "ControllerLink") -> dict:
    """Board-keyed newest values from the firmware's telemetry push (no request).
    Sentinels (0xFFF0..0xFFFF) are None -- see read_pushed_telemetry."""
    board: dict[tuple, dict] = {}
    try:
        events = link.client.events()
    except Exception as exc:
        note_failure("_pushed_boards: link.client.events", exc)
        events = []
    for ev in events:
        if ev.get("type") != "EVENT_TELEMETRY":
            continue
        for e in (ev.get("decoded") or {}).get("entries", []):
            current_ma, mv = e.get("current_mA", 0), e.get("bus_mV", 0)
            valid = current_ma < TELEMETRY_INVALID_MIN
            board[(e.get("channel"), e.get("mux_port"))] = {
                "known": True, "present": valid,
                "current_mA": current_ma if valid else None,
                "bus_mV": mv if mv < TELEMETRY_INVALID_MIN else None,
                "from_cc_loop": True, "tps_present": None, "oe": None,
                "power_state": None, "age_ms": None, "pushed": True}
    return board


HEALTH_HEADER_BYTES = 9
"""Bytes before the per-board records of a CH_GET_BOARD_HEALTH reply.
source: RP2350b uart_protocol.md (CH_GET_BOARD_HEALTH 0x3E). unit: bytes."""


HEALTH_BOARD_BYTES = 15
"""Bytes per board record of a CH_GET_BOARD_HEALTH reply.
source: RP2350b uart_protocol.md (CH_GET_BOARD_HEALTH 0x3E). unit: bytes."""


HEALTH_CC_BYTES = 14
"""Bytes per board of the CC visit diagnostics appended by RP2350 fw 14e9e6a.
source: RP2350b uart_protocol.md (CH_GET_BOARD_HEALTH 0x3E). unit: bytes."""


HEALTH_DARK_COUNT_OFFSET = 7
"""Offset of the channel dark_count u16 in a CH_GET_BOARD_HEALTH reply.
source: RP2350b uart_protocol.md (CH_GET_BOARD_HEALTH 0x3E). unit: bytes."""


HEALTH_NEXT_PROBE_OFFSET = 7
"""Offset of next_probe_ms u32 in a board record. source: RP2350b uart_protocol.md (0x3E). unit: bytes."""


HEALTH_LOST_COUNT_OFFSET = 11
"""Offset of lost_count u16 in a board record. source: RP2350b uart_protocol.md (0x3E). unit: bytes."""


HEALTH_RECOVER_COUNT_OFFSET = 13
"""Offset of recover_count u16 in a board record. source: RP2350b uart_protocol.md (0x3E). unit: bytes."""


ORPHAN_VALID_S = 6.0
"""An orphan (listed absent, output read ON) reading stays valid this long.
source: design choice. unit: s."""


def read_board_health(link: "ControllerLink", channels) -> dict | None:
    """0x3E for every channel in `channels`: {ch: {dark, dark_for_ms, dark_count,
    boards: {mux: {lost, recovering, fail_streak, probe_fails, lost_for_ms,
    next_probe_ms, lost_count, recover_count}}}}. None if ANY channel's read
    failed or the firmware does not know the command -- never a half answer."""
    out: dict[int, dict] = {}
    for c in channels:
        c = int(c)
        if not 0 <= c < I2C_CHANNELS_PER_CONTROLLER:
            continue
        resp = link.request(CH_GET_BOARD_HEALTH, bytes([c]), flags=0, timeout=1.0)
        raw = reply_raw(resp) or []
        if len(raw) < HEALTH_HEADER_BYTES + BOARDS_PER_CHANNEL * HEALTH_BOARD_BYTES or raw[0] != 0 or raw[1] != c:
            return None
        u16 = lambda i: int.from_bytes(bytes(raw[i:i + 2]), "little")
        u32 = lambda i: int.from_bytes(bytes(raw[i:i + 4]), "little")
        boards = {}
        for m in range(BOARDS_PER_CHANNEL):
            o = HEALTH_HEADER_BYTES + m * HEALTH_BOARD_BYTES
            boards[m] = {"lost": bool(raw[o] & 0x01), "recovering": bool(raw[o] & 0x02),
                         "fail_streak": raw[o + 1], "probe_fails": raw[o + 2],
                         "lost_for_ms": u32(o + 3), "next_probe_ms": u32(o + HEALTH_NEXT_PROBE_OFFSET),
                         "lost_count": u16(o + HEALTH_LOST_COUNT_OFFSET),
                         "recover_count": u16(o + HEALTH_RECOVER_COUNT_OFFSET)}
        # Appended by RP2350 fw 14e9e6a: 8 x 14 bytes of CC visit diagnostics.
        # Absent on older firmware -- then "cc" is missing, never zeros.
        base = HEALTH_HEADER_BYTES + BOARDS_PER_CHANNEL * HEALTH_BOARD_BYTES
        if len(raw) >= base + BOARDS_PER_CHANNEL * HEALTH_CC_BYTES:
            names = ("visits", "fails", "fails_after_other", "gap_max_ms", "gaps_over_3s",
                     "revives", "rearms")
            for m in range(BOARDS_PER_CHANNEL):
                o = base + m * HEALTH_CC_BYTES
                boards[m]["cc"] = {n: u16(o + 2 * i) for i, n in enumerate(names)}
        out[c] = {"dark": bool(raw[2] & 0x01), "dark_for_ms": u32(3), "dark_count": u16(HEALTH_DARK_COUNT_OFFSET),
                  "boards": boards}
    return out


def board_monitor_snapshot(cid: int) -> dict | None:
    """The monitor's latest snapshot for one controller, or None."""
    with _BOARD_MON_LOCK:
        snap = _BOARD_MON.get(cid)
        return dict(snap) if snap else None


def monitor_board_rows(cid: int) -> tuple[list, dict]:
    """64 board dicts in /api/board-snapshot's shape, from the monitor. Values
    that are not readings are None (bus_mV/current_mA) or flagged invalid --
    never 0. Also returns a meta dict (age, source, run_owns)."""
    snap = board_monitor_snapshot(cid) or {}
    now = time.monotonic()
    boards = snap.get("boards") or {}
    # While a schedule op holds the link the monitor deliberately reads
    # nothing; the last values (seconds old) stay servable for that window
    # instead of the grid and ring blanking on every fire.
    held = now < snap.get("held_until", 0.0)
    fresh = bool(boards) and ((now - snap.get("boards_at", 0.0)) <= MONITOR_STALE_S
                              or (held and (now - snap.get("boards_at", 0.0))
                                  <= MONITOR_STALE_S + MONITOR_YIELD_S + 1.0))
    bitmaps = snap.get("bitmaps") or {}
    health = snap.get("health") or {}
    health_ok = bool(health) and (now - snap.get("health_at", 0.0)) <= MONITOR_HEALTH_STALE_S
    rows = []
    for ch in range(I2C_CHANNELS_PER_CONTROLLER):
        for mux in range(BOARDS_PER_CHANNEL):
            b = boards.get((ch, mux)) if fresh else None
            bm = bitmaps.get((ch, mux)) or {}
            row = {"channel": ch, "mux_port": mux, "label": f"CH{ch + 1}.{mux + 1}",
                   "present": bool(b and b.get("present")),
                   "ina_present": bool(b and b.get("present")),
                   "tps_present": b.get("tps_present") if b else None,
                   "oe": b.get("oe") if b else None,
                   "mux_present": bool(b and b.get("known")),
                   "bus_mV": b.get("bus_mV") if b else None,
                   "current_mA": b.get("current_mA") if b else None,
                   "age_ms": b.get("age_ms") if b else None,
                   "power_state": (b.get("power_state") or None) if b and b.get("known") else None,
                   "from_cc_loop": bool(b and b.get("from_cc_loop")),
                   "present_valid": bool(b and b.get("known")),
                   "current_mA_valid": bool(b) and b.get("current_mA") is not None}
            # Listed ABSENT by the firmware but its output read ON directly
            # (see ORPHAN_READ_S): the real V/I, flagged -- never hidden.
            orph = (snap.get("orphans") or {}).get((ch, mux))
            row["unregulated"] = bool(b is not None and not row["present"] and orph and orph.get("confirmed")
                                      and (now - orph["at"]) <= ORPHAN_VALID_S)
            if row["unregulated"]:
                row["bus_mV"], row["current_mA"] = orph["bus_mV"], orph["current_mA"]
                row["age_ms"] = round((now - orph["at"]) * MS_PER_S)
                row["current_mA_valid"] = True
            for name in ("iso_enabled", "tps_enabled", "tps_fault", "hv_overcurrent"):
                v = bm.get(name)
                ok = v is not None and (now - v[1]) <= MONITOR_BITMAP_HOLD_S
                row[name] = bool(v[0]) if ok else False
                row[f"{name}_valid"] = ok
            # Dynamic failure / recovery (firmware 0x3E). Without it (old
            # firmware, failed read) the fields are None: unknown, not "fine".
            hc = health.get(ch) if health_ok else None
            hb = (hc or {}).get("boards", {}).get(mux)
            row["health_valid"] = hb is not None
            dark_conf = bool(((snap.get("dark") or {}).get(ch) or {}).get("confirmed"))
            row["channel_dark"] = (bool(hc["dark"]) or dark_conf) if hc else (True if dark_conf else None)
            for k in ("lost", "recovering", "lost_for_ms", "next_probe_ms", "probe_fails",
                      "lost_count", "recover_count"):
                row[k] = hb[k] if hb else None
            rows.append(row)
    meta = {"age_ms": round((now - snap.get("boards_at", 0.0)) * MS_PER_S) if boards else None,
            "source": snap.get("source"), "run_owns": bool(snap.get("run_owns")),
            "fresh": fresh, "held": held,
            "dark_channels": sorted({ch + 1 for ch, h in health.items() if h.get("dark")}
                                    | {ch + 1 for ch, st in (snap.get("dark") or {}).items()
                                       if st.get("confirmed")})
            if health_ok or snap.get("dark") else None}
    return rows, meta


# Every name above, for `from ... import *` (underscore names included).
# A LITERAL list, not computed: editors (Pylance/pyright) read __all__
# statically, and a computed one left every star-imported helper
# "not defined" -- goto definition stopped working. tests/test_star_exports.py
# fails if this falls out of step with the module's globals.
__all__ = [
    "header_int",
    "BYTE_BITS",
    "reply_headers", "reply_raw", "u16le_samples",
    "BOARDS_PER_CHANNEL", "BYTE_MASK", "CC_ARRIVAL_NAMES", "I2C_CHANNELS_PER_CONTROLLER", "DIAGNOSIS_TIMEOUT_S", "HV_GET_ALL_BYTES", "HV_REPLY_BYTES", "HV_SET_BIT", "HV_SET_MULTI_CHANNEL", "HV_VG_REPLY_BYTES", "LOG_BACKUP_COUNT", "LOG_MAX_BYTES", "MS_PER_S", "PAGED_READ_ENTRIES", "PAGED_READ_MAX_PAGES", "READ_TIMEOUT_S", "SECONDS_PER_HOUR", "TCA_CHIP_BYTES", "TCA_READ_REPLY_BYTES",
    "BC_FLAG_BUS_VALID", "BC_FLAG_CURRENT_VALID", "BC_FLAG_FROM_CC_LOOP", "BC_FLAG_NOT_READY", "BC_FLAG_PRESENT", "BC_FLAG_TPS_ANSWERED", "BC_FLAG_TPS_KNOWN", "BC_FLAG_TPS_OE", "BOARD_CACHE_AGE_OFFSET", "BOARD_CACHE_AGE_UNKNOWN", "BOARD_CACHE_BUS_OFFSET", "BOARD_CACHE_CURRENT_OFFSET", "BOARD_CACHE_ENTRY_BYTES", "BOARD_CACHE_HEADER_BYTES", "BOARD_CACHE_PAGE_ENTRIES", "HEALTH_BOARD_BYTES", "HEALTH_CC_BYTES", "HEALTH_DARK_COUNT_OFFSET", "HEALTH_HEADER_BYTES", "HEALTH_LOST_COUNT_OFFSET", "HEALTH_NEXT_PROBE_OFFSET", "HEALTH_RECOVER_COUNT_OFFSET", "ORPHAN_VALID_S",
    "CC_ARRIVAL_MASK", "CC_BASE_MASK", "CC_STALE", "CC_UNAVAILABLE", "TELEMETRY_INVALID_MIN",
    "DOWNLOAD_FRAME_TIMEOUTS_S",
    "DOWNLOAD_WINDOW",
    "DOWNLOAD_PARALLEL",
    "TYPE_CHECKING",
    "ACTIVE_FLOOR_MA", "ALL_BOARDS_MASK", "Any", "BRIDGE_DOWN_REMIND_S", "BRIDGE_PORT",
    "BaseHTTPRequestHandler", "CALIB_DIR", "CH_FILAMENT_CURRENTS",
    "CH_GET_BOARD_BITMAPS", "CH_GET_BOARD_CACHE", "CH_GET_BOARD_HEALTH",
    "CH_GET_CACHED_CURRENTS", "CH_GET_DIAGNOSIS", "CH_GET_I2C_ENABLE_MASK",
    "CH_GET_INA219", "CH_GET_PRESENT", "CH_READ_TCA9554", "CH_RESET_MUX",
    "CH_SET_I2C_ENABLE_MASK", "CH_SET_POWER_STATE", "CH_TCA9554_SELF_TEST",
    "DEAD_STATE_PATH", "ORDER_STATE_PATH", "DEFAULT_CHANNELS", "DEFAULT_GROUP_SIZE", "ENERGISING_STATES",
    "ESPCMD", "EVENT_TELEMETRY_ENABLE_BIT", "EspCmdClient", "FILAMENTS_PER_CONTROLLER",
    "FILAMENT_COUNT", "FLAG_SINGLE", "GEOMETRY", "HTTPStatus", "HV_REFRESH_FEEDBACK",
    "HV_SET_SHIFT_HZ", "IDLE_CEILING_MA", "LAST_POWER_STATE", "LOCK_TTL_DEFAULT_S",
    "LOCK_TTL_MAX_S", "LOG_DIR", "MONITOR_ARM_HINT_S", "MONITOR_BITMAP_HOLD_S",
    "MONITOR_BITMAP_PERIOD_S", "MONITOR_HEALTH_PERIOD_S", "MONITOR_HEALTH_STALE_S",
    "MONITOR_PERIOD_S", "MONITOR_RUN_STATUS_S", "MONITOR_STALE_S", "NO_FILAMENT",
    "PING_PAYLOAD", "PING_TYPE", "LINK_SILENT_S", "MONITOR_YIELD_S", "WIFI_DIAG_PERIOD_S", "POLL_PAUSE_MAX_S", "POWER_SLOTS",
    "POWER_STATE_ACTIVE", "POWER_STATE_IDLE", "POWER_STATE_NAMES", "POWER_STATE_SLEEP",
    "POWER_STATE_STANDBY", "POWER_STATE_STOP", "POWER_STATE_VOLTAGE", "Path",
    "PowerState", "RECORD_DIR", "RUN_REPORT_DIR", "SAFETY_ACTIVE_FALLBACK",
    "SAFETY_ACTIVE_TIMEOUT_S", "SAFETY_HV_TIMEOUT_S", "SAFETY_TICK_S",
    "SCAN_TELEMETRY_PERIOD_MS", "SCOPE_PER_CONTROLLER", "SET_EVENT_CONFIG", "SHV_ARM",
    "SHV_CAPABILITY", "SHV_CLEAR_TABLE", "SHV_DISARM", "SHV_EMIT_CHUNK",
    "SHV_FAULT_POLICY", "SHV_GET_ACTIVE_LIST", "SHV_GET_CONFIG", "SHV_GET_PULSE_LOG",
    "SHV_GET_STATUS", "SHV_GET_TABLE_INFO", "SHV_HEAT_CHUNK", "SHV_HEAT_CLEAR",
    "SHV_HEAT_GET_INFO", "SHV_HEAT_SET_ENTRIES", "SHV_SET_ACTIVE_LIST",
    "SHV_SET_CONFIG", "SHV_SET_ENTRIES", "SHV_TRIGGER_DELAY", "STATE_DIR", "STATIC_DIR",
    "TELEMETRY_MODE_CACHED", "TPS_STATUS_TIMEOUT_S", "TYPE_NAMES", "TcpProtocolClient",
    "ThreadingHTTPServer", "UART_STATUS_NAMES", "_BOARD_MON", "_BOARD_MON_LOCK",
    "_DEAD_LOCK", "_DIAG_CHIPS", "_DailySizeRotatingHandler", "EM_I_FULL_MA",
    "_HV_DS_CH", "_HV_FULL_V", "_OCP_MA_PER_CODE", "_OCP_SENSE_RESISTOR_OHMS",
    "_ORDER_LOCK", "_SINGLE_0X3A_TRUSTED", "_TPS_IOUT_LIMIT_REG", "_pushed_boards",
    "_setup_logging", "adc_get_burst", "adc_pulse_arm", "adc_pulse_diag",
    "adc_pulse_disarm", "adc_ready_arm", "adc_ready_disarm", "adc_ready_renew",
    "adc_ready_status", "adc_ring_peek", "adc_ring_start", "adc_ring_stop",
    "adc_ring_window", "adc_ring_window_data", "adc_spi_shot_arm", "adc_spi_shot_data",
    "annotations", "board_monitor_snapshot", "build_command_payload", "copy", "csv",
    "datetime", "enum", "fetch_bridge_info", "fetch_stm32_status", "fetch_wifi_diag", "mark_low_priority", "json", "log",
    "logging", "monitor_board_rows", "os", "parse_power_state", "power_state_name",
    "primary_local_ip", "pulse_events_get", "read_board_cache", "read_board_health",
    "scan_for_bridge", "stm32_adc_window", "stm32_ads1115", "stm32_ds3502_get",
    "stm32_ds3502_set", "stm32_hv_clear_target", "stm32_hv_enable_set",
    "stm32_hv_get_target", "stm32_hv_set_target", "stm32_hv_status",
    "sync_get_burst_status", "sync_get_status", "sync_post_abort", "sync_post_burst",
    "sync_post_burst_stop", "sync_post_config", "sync_post_fire", "threading", "time",
    "DS3502_WIPER_MAX",
    "NOTES_STATE_PATH",
    "_NOTES_LOCK",
    "stm32_cut_pulse",
    "stm32_mams_cut",
    "CH_I2C_SCAN",
    "shutil",
    "note_failure",
]
