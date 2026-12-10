"""backend: dead-man watchdog machinery and the ACTIVE ladder guard (its loop stays in _server).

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
from ._wire import *  # noqa: F401,F403
from ._link import *  # noqa: F401,F403
from ct.failures import note_failure  # noqa: E402
from ct import settings  # noqa: E402  (every CT_* setting: ct/settings.py)


BACKEND_VERSION: dict = {"commit": None, "dirty": False}
"""The commit this backend runs ({"commit", "dirty", ...}); set at start-up (main)."""


# ── Dead-man safety watchdog — state and machinery ──────────────────────────
# See SAFETY_* in the constants section for the rules. State, not constants, so
# it lives here with the code that owns it.
_SAFETY_LOCK = threading.Lock()
"""Guards the dead-man safety state."""


_SAFETY = {
    "enabled": True,
    "active_timeout_s": SAFETY_ACTIVE_TIMEOUT_S,
    "active_fallback": SAFETY_ACTIVE_FALLBACK,
    "hv_timeout_s": SAFETY_HV_TIMEOUT_S,
}
"""Dead-man safety settings (enabled flag and timeouts)."""


# Last COMMAND that touched each thing, monotonic. Reads never write these.
_SAFETY_TOUCH_FIL: dict[int, float] = {}
"""FID -> monotonic time of the last COMMAND that touched it."""


# What the backend last COMMANDED the rails to. The STM32 pin is the truth, but
# reading it every tick is an I2C round trip on the shared link; the commanded
# state is enough to decide whether a timeout has anything to act on, and the
# off command it issues is idempotent if it turns out there was nothing on.
# FIDs whose grid MOSFET was last commanded closed (or whose open could not be
# confirmed). Not read back: the watchdog's clear-all is idempotent, so acting
# on "maybe closed" costs nothing and missing a closed one costs a lot.
_GRID_CLOSED: set[int] = set()
"""FIDs whose grid MOSFET was last commanded closed (or whose open could not be confirmed)."""


# What the watchdog has done, for /api/safety and the log. A count that never
# moves is how you know it has never had to act.
_SAFETY_EVENTS: list[dict] = []
"""What the watchdog has done, for /api/safety and the log."""


# FID -> monotonic time it was last hot (commanded ACTIVE/VOLTAGE, or commanded
# out of it). The HV guard names these as the suspects when a grid switch will
# not turn off: a blown FET only shows while its filament is hot enough to emit.
LAST_HOT: dict[int, float] = {}
"""fid -> monotonic time it was last seen hot (ACTIVE/VOLTAGE); the HV guard's suspects."""
UPDATE_LOCK = threading.Lock()
"""Guards UPDATE_STATUS (the backend's GitHub update check)."""
UPDATE_STATUS: dict = {"checked": False}
"""The last GitHub update check: {"checked", "latest", ...}. Here, not in
_server.py, so _remote.py reads it without importing _server (import cycle)."""


def safety_touch_filaments(fids, when: float | None = None) -> None:
    """Renew the dead-man timer for these filaments. COMMANDS ONLY."""
    t = when if when is not None else time.monotonic()
    with _SAFETY_LOCK:
        for f in fids or ():
            _SAFETY_TOUCH_FIL[int(f)] = t


# Set by the server: (kind, event) -> keeps the evidence around an incident
# (see incident_note). Here only so _safety_record can call it.
INCIDENT_HOOK: list = [None]
"""Set by the server: (kind, event) -> keeps the evidence around an incident."""


def _safety_record(kind: str, detail: dict) -> None:
    ev = {"kind": kind, "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **detail}
    with _SAFETY_LOCK:
        _SAFETY_EVENTS.append(ev)
        del _SAFETY_EVENTS[:-SAFETY_EVENTS_KEPT]
    log.warning("safety-watchdog: %s %s", kind, detail)
    if INCIDENT_HOOK[0]:
        try:
            INCIDENT_HOOK[0](kind, ev)
        except Exception as exc:          # evidence must never break the safety path
            log.warning("incident evidence not started for %s: %s", kind, exc)


SAFETY_EVENTS_KEPT = 100
"""Watchdog events kept for /api/safety. source: design choice. unit: events."""


FORCE_OFF_RETRY_S = 0.2
"""Pause between force-off rounds. source: design choice. unit: s."""


FORCE_OFF_DEADLINE_S = 15.0
"""keep trying this long before reporting a switch stuck ON
source: design choice. unit: s."""


def _hv_bytes(link: "ControllerLink") -> tuple[list[int], list[int]] | None:
    """(desired[8], feedback[8]) with feedback REALLY re-read from the 165s
    (0x14 mask 0xFF), desired from 0x13. None if either read fails."""
    fb = link.request(HV_REFRESH_FEEDBACK, bytes([BYTE_MASK]), flags=0, timeout=2.0)
    fraw = reply_raw(fb)
    if not fraw or len(fraw) < HV_REPLY_BYTES or fraw[0] != 0x00:
        return None
    # RP2350 v3 (2026-11-24) appends 8 bytes: the second 165 = MOSFET Vg
    # feedback, read in the same shift. Kept on the link (hv_vg_of); only
    # controllers whose sub-boards really carry it are trusted (vg_trusted).
    link.last_vg = (time.monotonic(), list(fraw[HV_REPLY_BYTES:HV_VG_REPLY_BYTES])) if len(fraw) >= HV_VG_REPLY_BYTES else None
    cur = link.request(HV_GET_ALL_BYTES, b"", flags=0, timeout=2.0)
    craw = reply_raw(cur)
    if not craw or len(craw) < HV_REPLY_BYTES or craw[0] != 0x00:
        return None
    return list(craw[1:HV_REPLY_BYTES]), list(fraw[1:HV_REPLY_BYTES])


#: Which controllers' sub-boards report MOSFET Vg on the second 165 (v3.1
#: sub-boards). The rig: P1 only -- P2 keeps OLD sub-boards whose pin is TPS
#: FAULT# (reads high, meaningless). From CT_VG_FEEDBACK_CONTROLLERS ("1",
#: "1,2"; empty = none) in state/rig_env.toml.
def vg_trusted(controller: int) -> bool:
    raw = settings.get('CT_VG_FEEDBACK_CONTROLLERS')
    return str(int(controller)) in {x.strip() for x in raw.replace(";", ",").split(",") if x.strip()}


def hv_vg_of(link: "ControllerLink", controller: int, max_age_s: float = 2.0) -> list[int] | None:
    """The Vg bytes the last _hv_bytes read brought, if this controller's Vg is
    trusted and the read is fresh; else None (unknown -- never 'all off')."""
    got = getattr(link, "last_vg", None)
    if not got or not vg_trusted(controller) or time.monotonic() - got[0] > max_age_s:
        return None
    return got[1]


def tca_vg_channel(link: "ControllerLink", ch: int) -> int | None:
    """Re-check source: the TCA9554 U13 on the Vg feedback lines (0x61, input
    register of the 2nd chip). Slow I2C; for disagreements only. None = failed."""
    try:
        resp = link.client.send_request(CH_READ_TCA9554, bytes([ch]), timeout=2.0)
    except Exception as exc:
        note_failure("tca_vg_channel: link.client.send_request", exc)
        return None
    raw = resp.get("raw") or []
    if resp.get("status_code") != 0x00 or len(raw) < TCA_READ_REPLY_BYTES or not raw[2 + TCA_CHIP_BYTES + 4]:
        return None
    return int(raw[2 + TCA_CHIP_BYTES + 1])


def fitted_mask(controller: int, ch: int) -> int:
    """Positions on Power `controller` (1-based) channel `ch` with a mapped
    sub-board. An empty slot's Vg line floats ON by design (no pull-down)."""
    import sys
    srv = sys.modules.get("ct.server._server")
    try:
        return sum(1 << pos for pos in range(BOARDS_PER_CHANNEL)
                   if srv.MAPPING.filament_for_board(int(controller) - 1, ch, pos) is not None)
    except Exception as exc:
        note_failure("fitted_mask: sum", exc)
        return 0


def vg_mask(controller: int, ch: int) -> int:
    """Positions whose Vg feedback counts: fitted (fitted_mask) and not put on
    the Vg-ignore list by a person (/api/vg-ignore, state/vg_ignore.json)."""
    import sys
    srv = sys.modules.get("ct.server._server")
    try:
        ign = srv.vg_ignored_mask(int(controller), ch)
    except Exception as exc:
        note_failure("vg_mask: srv.vg_ignored_mask", exc)
        ign = 0
    return fitted_mask(controller, ch) & ~ign & BYTE_MASK


def used_channel_mask(controller: int) -> int:
    """Bitmask of the channels that carry boards on Power `controller` (1-based),
    from the active-list mapping; 0xFF when the mapping names none (unknown --
    then every channel counts). CH7/CH8 are unused on this rig."""
    # The live mapping object is _server.MAPPING (reassigned when the mapping
    # is edited), so it is looked up at call time -- importing it from
    # _mapping found nothing and every channel counted (2026-10-08).
    import sys
    srv = sys.modules.get("ct.server._server")
    try:
        m = int(srv.MAPPING.channel_mask(int(controller) - 1)) & BYTE_MASK if srv else 0
    except Exception as exc:
        note_failure("used_channel_mask: int", exc)
        m = 0
    return m or BYTE_MASK


def force_grid_off(link: "ControllerLink", controller: int, masks: dict[int, int] | None = None,
                   reason: str = "") -> dict:
    """Open HV grid switches and do not stop until the hardware SAYS they are open.

    `masks` = {channel: bitmask} to open; None = every switch on the controller.
    An OFF whose outcome is unknown (timeout, refused, no read-back) is never
    taken as done: a switch left closed puts HV on a filament nobody asked for.
    Each round writes the zeros, then confirms with a real 165 read-back AND the
    firmware's desired byte. From the second round on it also sends SHV_DISARM
    first -- the /SRCLR clear-all, which works even while the PIO owns the shift
    pins (when HV_SET_* is refused) -- and keeps going until FORCE_OFF_DEADLINE_S.
    Returns {ok, rounds, disarmed, still_on: {ch: mask}, error?}."""
    want = {int(c): int(m) & BYTE_MASK
            for c, m in (masks or {c: BYTE_MASK for c in range(I2C_CHANNELS_PER_CONTROLLER)}).items()
            if int(m) & BYTE_MASK}
    # What must READ open to call it done: everything written, except that a
    # whole-controller clear (masks=None) is judged only on the channels in
    # use. An unused channel has no boards, its 165 inputs float, and it reads
    # 0xFF -- P2 CH8 after the 2026-10-08 power-up -- which no write can change.
    confirm = dict(want)
    if masks is None:
        used = used_channel_mask(controller)
        confirm = {c: m for c, m in want.items() if (used >> c) & 1}
    link.hold_monitor()
    deadline = time.monotonic() + FORCE_OFF_DEADLINE_S
    rounds, disarmed, still_on, last_err = 0, False, dict(want), None
    while True:
        rounds += 1
        last_err = None
        try:
            if rounds > 1:
                link.request(SHV_DISARM, b"", flags=0, timeout=2.0)
                disarmed = True
            if set(want) == set(range(I2C_CHANNELS_PER_CONTROLLER)) and all(m == BYTE_MASK for m in want.values()):
                link.request(HV_SET_MULTI_CHANNEL, bytes([BYTE_MASK]) + bytes(I2C_CHANNELS_PER_CONTROLLER) + bytes([2]),
                             flags=0, timeout=3.0)
            else:
                for ch, m in want.items():
                    for bit in range(BOARDS_PER_CHANNEL):
                        if m & (1 << bit):
                            link.request(HV_SET_BIT, bytes([ch, bit, 0, 2]), flags=0, timeout=2.0)
            got = _hv_bytes(link)
            if got is None:
                last_err = "read-back failed"
            else:
                desired, feedback = got
                still_on = {ch: (desired[ch] | feedback[ch]) & m for ch, m in confirm.items()
                            if (desired[ch] | feedback[ch]) & m}
                if not still_on:
                    break
                last_err = "switch still reads ON"
        except Exception as exc:
            last_err = str(exc)
        if time.monotonic() >= deadline:
            break
        time.sleep(FORCE_OFF_RETRY_S)
    ok = not still_on and last_err is None
    out = {"ok": ok, "rounds": rounds, "disarmed": disarmed}
    # "Confirmed" above is the 595 read-back (upstream of the 33R). Where the
    # sub-board reports its MOSFET gate (Vg, second 165; trusted controllers,
    # fitted slots), a gate still ON is said -- not "confirmed OPEN". It does
    # not change ok: what conducts is judged by current (HV guard).
    vg = hv_vg_of(link, controller) if ok else None
    vg_on = {ch: vg[ch] & m & vg_mask(controller, ch) for ch, m in confirm.items()
             if vg is not None and vg[ch] & m & vg_mask(controller, ch)}
    if vg_on:
        out["vg_still_on"] = {str(c): m for c, m in vg_on.items()}
        log.warning("HV force-off P%d %s: 595 read-back OPEN after %d round(s), but the MOSFET "
                    "Vg still reads ON at %s -- the gate may still be open (%s)",
                    controller, _masks_text(want), rounds, _masks_text(vg_on), reason or "requested")
    elif ok:
        if rounds > 1 or reason:
            log.warning("HV force-off P%d %s: confirmed OPEN after %d round(s)%s (%s)",
                        controller, _masks_text(want), rounds,
                        ", SHV_DISARM used" if disarmed else "", reason or "requested")
    else:
        out["still_on"] = {str(c): m for c, m in still_on.items()}
        out["error"] = (f"Power {controller}: could NOT confirm HV switch(es) "
                        f"{_masks_text(still_on)} open after {rounds} tries in "
                        f"{FORCE_OFF_DEADLINE_S:.0f} s ({last_err}) -- treat them as CLOSED; "
                        f"turn emission/focus off")
        log.error("HV force-off FAILED: %s (%s)", out["error"], reason or "requested")
    return out


def _masks_text(masks: dict[int, int]) -> str:
    """{0: 0b1100} -> 'CH1.3, CH1.4' (1-based, as the GUI names them); a whole
    channel is 'CH2 (all)', every channel 'all switches'."""
    if len(masks) == I2C_CHANNELS_PER_CONTROLLER and all(m & BYTE_MASK == BYTE_MASK for m in masks.values()):
        return "all switches"
    names = []
    for c, m in sorted(masks.items()):
        if m & BYTE_MASK == BYTE_MASK:
            names.append(f"CH{c + 1} (all)")
        else:
            names += [f"CH{c + 1}.{b + 1}" for b in range(BOARDS_PER_CHANNEL) if m & (1 << b)]
    return ", ".join(names) or "none"


def _safety_open_grid() -> None:
    """Open EVERY HV grid MOSFET on every connected controller, confirmed from
    the 165 read-back (force_grid_off: zero write, then SHV_DISARM's /SRCLR
    clear-all if that does not take). The emission and focus rails are NOT
    touched -- see SAFETY_HV_TIMEOUT_S."""
    with _SAFETY_LOCK:
        closed = sorted(_GRID_CLOSED)
    results, all_ok = {}, True
    for cid, link in sorted(CONTROLLERS.items()):
        if not link or not link.client.connected:
            results[str(cid)] = {"ok": False, "error": "not connected"}
            all_ok = False
            continue
        r = force_grid_off(link, cid, None, reason="dead-man: no HV grid command within the timeout")
        results[str(cid)] = r
        all_ok = all_ok and bool(r.get("ok"))
    if all_ok:
        with _SAFETY_LOCK:
            _GRID_CLOSED.clear()
    # Not cleared on failure: the timer was renewed by the caller, so the
    # clear is retried after another hv_timeout_s instead of being forgotten.
    _safety_record("grid_off" if all_ok else "grid_off_failed",
                   {"reason": "no HV grid command within the timeout",
                    "filaments": closed, "results": results})


def _safety_schedule_running() -> tuple[bool, str | None]:
    """(a schedule is running somewhere, or why that could not be determined).

    A RUN IS ACTIVE CONTROL. The host pre-heats, arms, and then the firmware
    drives the plan for minutes with no further host command -- the client is
    only polling, and polls do not renew by design. Without this the watchdog
    would walk the filaments back MID-RUN, and it would do it by calling
    prep_filaments() directly, which bypasses the "running -- disarm first"
    guard that the single-filament endpoint applies for exactly this reason.
    So the run would be corrupted while HV was firing.

    Checked only when a timer has already expired, not every tick: one
    SHV_GET_STATUS per connected controller at the moment of decision costs
    far less than the same read at 1 Hz forever on the shared link.
    """
    for cid, link in sorted(CONTROLLERS.items()):
        if not link or not link.client.connected:
            continue
        try:
            st = shv_status_retry(link)
        except Exception as exc:
            return False, f"controller {cid}: {exc}"
        if st and st.get("state") in (1, 2):   # 1 = armed, 2 = running
            # Armed counts: an armed schedule waiting for its trigger is
            # deliberate control, and clearing the grid would disarm it.
            return True, None
    return False, None


# The IDLE current (mA) each FID was last commanded to -- what a timed ACTIVE
# returns to when the caller does not name one.
LAST_IDLE_MA: dict[int, int] = {}
"""The IDLE current (mA) each FID was last commanded to -- what a timed ACTIVE returns to when the caller does not name one."""


# ── IDLE in voltage mode (2026-11-02) ───────────────────────────────────────
# IDLE can hold a VOLTAGE instead of a current: the CC loop's IDLE failed
# where the voltage loop held (P2 CH3, 2026-11-01). The firmware has no such
# state -- it is its VOLTAGE(6) at the filament's IDLE voltage -- so WHICH
# VOLTAGE is an IDLE is kept here. LAST_POWER_STATE still says 6 (what the
# firmware is in); everything that asks "at IDLE?" / "hot?" goes through
# is_idle() / is_hot() below.
class IdleMv(int):
    """An IDLE to go back to, in mV (voltage mode). A plain int is mA."""


IDLE_VOLT_NOW: dict[int, int] = {}
"""FID -> mV, while at voltage IDLE"""
# Called (no lock held) whenever IDLE_VOLT_NOW changes: the server saves it, so
# a restarted backend still knows which firmware VOLTAGE is an IDLE -- without
# it every voltage IDLE read back as heating, and an HV guard trip would STOP
# them all.
IDLE_V_HOOK: list = [None]
"""Set by the server: called (no lock held) whenever IDLE_VOLT_NOW changes, so it can be saved."""
# What each FID was last idled at: int = mA (CC), IdleMv = mV. The default a
# timed ACTIVE/VOLTAGE returns to.
LAST_IDLE: dict[int, int] = {}
"""What each FID was last idled at: int = mA (CC), IdleMv = mV. The default a timed ACTIVE/VOLTAGE returns to."""
# Per-filament IDLE voltage: {FID: {"mV", "mA", "at_mA", "learned"}} -- learned
# from the filament's own voltage at its CC IDLE, or set by hand. Loaded and
# saved by the server (STATE_DIR/idle_voltage.json).
IDLE_MV_TABLE: dict[int, dict] = {}
"""Per-filament IDLE voltage {FID: {mV, mA, at_mA, learned}}, saved by the server (STATE_DIR/idle_voltage.json)."""
# No IDLE voltage above this: an "IDLE" is not allowed to heat like ACTIVE.
# The learned ones are 2.1-2.9 V at 1200 mA (2026-11-02).
IDLE_V_CEILING_MV = 4000
"""No IDLE voltage above this. source: bench, learned ones are 2.1-2.9 V at 1200 mA (2026-11-02). unit: mV."""
# A voltage IDLE is warm when the voltage has arrived, it has been held this
# long, and the current says the filament is there (an open filament's voltage
# arrives too): at least IDLE_V_MIN_FRAC of the current it was learned at, or
# IDLE_V_MIN_MA when that is not known.
IDLE_V_WARM_HOLD_S = 10.0
"""source: design choice. unit: s."""
IDLE_V_MIN_FRAC = 0.5
"""source: design choice. unit: fraction of the learned current."""
IDLE_V_MIN_MA = 300
"""source: design choice. unit: mA."""


def is_idle(fid: int, st: int | None = None) -> bool:
    """At IDLE, either mode."""
    if st is None:
        st = (LAST_POWER_STATE.get(int(fid)) or (None, 0))[0]
    return st == POWER_STATE_IDLE or (st == POWER_STATE_VOLTAGE and int(fid) in IDLE_VOLT_NOW)


def is_hot(fid: int, st: int | None = None) -> bool:
    """At ACTIVE, or a VOLTAGE that is not an IDLE."""
    if st is None:
        st = (LAST_POWER_STATE.get(int(fid)) or (None, 0))[0]
    return st == POWER_STATE_ACTIVE or (st == POWER_STATE_VOLTAGE
                                        and int(fid) not in IDLE_VOLT_NOW)


# Timed ACTIVE: FID -> (monotonic deadline, IDLE mA to return to). Set by the
# state endpoints when an ACTIVE command carries active_s; the deadline loop
# walks the filament back to IDLE when it passes. ANY later state command for
# that FID clears it (note_power_state), so a STOP or a new IDLE always wins.
ACTIVE_DEADLINES: dict[int, tuple[float, int]] = {}
"""Timed ACTIVE: FID -> (monotonic deadline, IDLE mA to return to)."""


# When each FID last LEFT ACTIVE (monotonic). A filament that was at firing
# current moments ago is hot, so the "IDLE must have settled" part of the
# ACTIVE guard does not apply to it for WARM_AFTER_ACTIVE_S: coming down from
# ACTIVE the CC loop keeps adjusting while the filament cools, and every
# re-sent IDLE restarts its settle test, so a hot filament could be refused
# ACTIVE for tens of seconds (2026-10-02 17:26, filament 16).
LAST_ACTIVE_LEFT: dict[int, float] = {}
"""When each FID last LEFT ACTIVE (monotonic)."""
WARM_AFTER_ACTIVE_S = 30.0
"""How long a filament that just left ACTIVE counts as warm. source: bench, 2026-10-02 17:26 filament 16. unit: s."""

# When each FID ENTERED IDLE (monotonic) -- from another state, not on a
# re-sent IDLE: the same IDLE again does not cool a filament, so it must not
# restart the "held at IDLE long enough" clock the ACTIVE guard uses.
IDLE_SINCE: dict[int, float] = {}
"""When each FID ENTERED IDLE (monotonic), not on a re-sent IDLE."""


def note_active_transition(fid: int, old_state, new_state: int, when: float,
                           old_idle_v: bool = False, new_idle_v: bool = False) -> None:
    """Record leaving ACTIVE and entering IDLE. Caller holds _SAFETY_LOCK.
    *_idle_v: that VOLTAGE is a voltage IDLE -- an IDLE here, not heating. A
    switch between CC IDLE and voltage IDLE stays one IDLE (the filament did
    not cool), so it keeps IDLE_SINCE; leaving a heating VOLTAGE counts like
    leaving ACTIVE."""
    old_idle = old_state == POWER_STATE_IDLE or (old_state == POWER_STATE_VOLTAGE and old_idle_v)
    new_idle = int(new_state) == POWER_STATE_IDLE or (int(new_state) == POWER_STATE_VOLTAGE
                                                      and new_idle_v)
    old_hot = old_state in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE) and not old_idle
    new_hot = int(new_state) in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE) and not new_idle
    if old_hot and not new_hot:
        LAST_ACTIVE_LEFT[int(fid)] = when
    if new_idle:
        if not old_idle or int(fid) not in IDLE_SINCE:
            IDLE_SINCE[int(fid)] = when
    else:
        IDLE_SINCE.pop(int(fid), None)


# Who last commanded each filament's power state (the "owner"). A keepalive
# with no explicit filament list renews ONLY its sender's filaments: it used to
# renew every filament, so when the client that held a filament at ACTIVE
# crashed, any other client that had ever energised anything (a monitor that
# once set IDLE) kept that ACTIVE alive forever (2026-10-07, two
# combined_clients). The owner is the request's session (X-CT-Session, set by
# backend-side remote sessions) or its X-CT-Client, captured per request thread.
POWER_OWNER: dict[int, str] = {}
"""FID -> who last commanded its power state."""
_REQUEST_OWNER = threading.local()
"""Per request thread: the client name captured from X-CT-Client."""


def set_request_owner(owner: str | None) -> None:
    """Called at the top of every POST: whose commands this thread carries."""
    _REQUEST_OWNER.owner = owner


def request_owner() -> str | None:
    return getattr(_REQUEST_OWNER, "owner", None)


def owned_filaments(owner: str) -> list[int]:
    with _SAFETY_LOCK:
        return [f for f, o in POWER_OWNER.items() if o == owner]


def note_power_state(fids, state: int, args=None, idle_v: bool = False) -> None:
    """Record CONFIRMED power-state commands. `args`: the mA each FID was given
    ({fid: mA}, or one number for all) -- kept for IDLE, as a timed ACTIVE's
    default return current. idle_v: `state` is the firmware VOLTAGE(6) that
    holds a voltage IDLE, and `args` are its mV."""
    now = time.monotonic()
    owner = request_owner()
    idle_v = bool(idle_v) and int(state) == POWER_STATE_VOLTAGE
    before = dict(IDLE_VOLT_NOW)
    with _SAFETY_LOCK:
        for f in fids:
            if owner:
                POWER_OWNER[int(f)] = owner
            prev = LAST_POWER_STATE.get(int(f))
            was_idle_v = int(f) in IDLE_VOLT_NOW
            note_active_transition(int(f), prev[0] if prev else None, int(state), now,
                                   old_idle_v=was_idle_v, new_idle_v=idle_v)
            if (not idle_v and int(state) in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE)) or \
                    (prev and is_hot(int(f), prev[0])):
                LAST_HOT[int(f)] = now
            LAST_POWER_STATE[int(f)] = (int(state), now)
            ACTIVE_DEADLINES.pop(int(f), None)
            a = None
            if args is not None:
                a = args.get(int(f)) if isinstance(args, dict) else args
            if idle_v:
                if a is not None:
                    IDLE_VOLT_NOW[int(f)] = int(a)
                    LAST_IDLE[int(f)] = IdleMv(int(a))
            else:
                IDLE_VOLT_NOW.pop(int(f), None)
                if int(state) == POWER_STATE_IDLE and a is not None:
                    LAST_IDLE_MA[int(f)] = int(a)
                    LAST_IDLE[int(f)] = int(a)
    if IDLE_VOLT_NOW != before and IDLE_V_HOOK[0]:
        try:
            IDLE_V_HOOK[0]()
        except Exception as exc:
            note_failure("note_power_state: IDLE_V_HOOK[0]", exc)
    # Every power-state COMMAND funnels through here, which makes it the one
    # place the dead-man timer has to be renewed from. Reads do not reach it.
    safety_touch_filaments(fids, now)


def set_active_deadlines(fids, active_s: float, idle_ma: dict) -> None:
    """Start the timed-ACTIVE clock for FIDs that just LANDED at ACTIVE. Call
    after note_power_state (which clears any previous deadline). idle_ma values:
    int = back to that IDLE current, IdleMv = back to that IDLE voltage."""
    until = time.monotonic() + float(active_s)
    with _SAFETY_LOCK:
        for f in fids:
            b = idle_ma[int(f)]
            ACTIVE_DEADLINES[int(f)] = (until, b if isinstance(b, IdleMv) else int(b))


# A filament held at IDLE this long, whose measured current is within
# IDLE_WARM_TOL_MA (or IDLE_WARM_TOL_FRAC of target, whichever is larger) of its
# target, IS warm even if the CC loop's arrival flag says "ramping".
IDLE_WARM_HOLD_S = 10.0
"""source: design choice. unit: s."""
IDLE_WARM_TOL_MA = 100
"""source: design choice. unit: mA."""
IDLE_WARM_TOL_FRAC = 0.08
"""source: design choice. unit: fraction of the target."""


def ladder_blocks_active(fid: int, arrival: str | None = None,
                         arrival_known: bool = False,
                         current_ma: float | None = None,
                         target_ma: float | None = None) -> str | None:
    """None if ACTIVE is allowed for this filament, else why not.

    `arrival` is the CC loop's own verdict from 0x3A, when the caller has it.
    Being COMMANDED to IDLE is not the same as having REACHED it: a shorted
    board accepts the IDLE write (the write lands, the output never comes up),
    so state alone let ACTIVE through on a filament that never warmed. That was
    observed on the shorted CH2.8 -- IDLE reported cannot_start and ACTIVE was
    then permitted. Requiring `settled` closes it; the whole point of promoting
    from IDLE is that the filament is actually warm.
    """
    known = LAST_POWER_STATE.get(int(fid))
    if known is None:
        return ("power state unknown to this backend (no state commanded since "
                "connect, or the controller reconnected) — run the ladder "
                "STOP→SLEEP→STANDBY→IDLE first")
    st, when = known
    idle_v = st == POWER_STATE_VOLTAGE and int(fid) in IDLE_VOLT_NOW
    if st in (POWER_STATE_ACTIVE, POWER_STATE_VOLTAGE) and not idle_v:
        # Re-commanding while already hot: both are only reachable from a
        # settled IDLE (this guard), so the filament is warm. scan_view
        # pre-heats the next filaments to VOLTAGE and their own
        # fire_single_pulse then sets VOLTAGE again.
        return None
    if st != POWER_STATE_IDLE and not idle_v:
        return (f"currently at {power_state_name(st)}; ACTIVE may only be entered "
                f"from IDLE(4) — going straight to firing current damages the "
                f"filament, and in vacuum that is unrepairable. Ladder: "
                f"STOP→SLEEP→STANDBY→IDLE→(settle)→ACTIVE")
    if not arrival_known:
        return None          # older firmware reports no arrival: state-only check
    held_s = time.monotonic() - IDLE_SINCE.get(int(fid), when)
    if idle_v:
        return _idle_v_not_warm(int(fid), arrival, current_ma, held_s)
    if arrival == "settled":
        return None
    # "ramping" is not only "still warming up". The firmware clears its
    # settled flag whenever the current drifts more than 60 mA off target
    # (kCurrentLoopReengageBandMa) and only sets it again after 4 flat reads --
    # a filament with a noisy contact flips to "ramping" for a moment after an
    # hour at IDLE (filament 8, 2026-10-05 10:50, at 1280/1300 mA). The guard is
    # about WARMTH, so ask the current: held at IDLE a while and measured near
    # its target is warm. A board re-armed from the floor (revive, fault retry)
    # or one that never came up (short, open) is far below target and is still
    # refused.
    if (arrival == "ramping" and held_s >= IDLE_WARM_HOLD_S
            and current_ma is not None and target_ma):
        tol = max(IDLE_WARM_TOL_MA, IDLE_WARM_TOL_FRAC * float(target_ma))
        if abs(float(current_ma) - float(target_ma)) <= tol:
            return None
    left = LAST_ACTIVE_LEFT.get(int(fid))
    if (arrival == "ramping" and left is not None
            and time.monotonic() - left <= WARM_AFTER_ACTIVE_S):
        # Still hot from ACTIVE: the settle requirement exists for a filament
        # that has not been warmed, which this one has. "capped" is still
        # refused (the output cannot reach the current at all).
        return None
    meas = (f"measured {current_ma:.0f} mA of {target_ma:.0f} mA target"
            if current_ma is not None and target_ma else "no current reading")
    return (f"not warm yet: at IDLE for {held_s:.0f} s, CC loop '{arrival}', {meas}. "
            f"ACTIVE is allowed once the loop settles, or after "
            f"{IDLE_WARM_HOLD_S:.0f} s at IDLE within "
            f"{IDLE_WARM_TOL_MA} mA of target — promoting an unwarmed filament "
            f"to firing current is what this guard prevents")


def _idle_v_not_warm(fid: int, arrival, current_ma, held_s: float) -> str | None:
    """ladder_blocks_active for a voltage IDLE. Its voltage arrives in a second
    or two whatever the filament's temperature, so arrival alone is not
    warmth: the voltage must have arrived, be held IDLE_V_WARM_HOLD_S (the
    time counts from entering IDLE in either mode -- a switch from a warm CC
    IDLE is already warm), and the current must show a filament (an open one
    arrives at its voltage with nothing flowing). Just down from heating
    (WARM_AFTER_ACTIVE_S) it is warm if the current is there."""
    ent = IDLE_MV_TABLE.get(int(fid)) or {}
    min_ma = (IDLE_V_MIN_FRAC * float(ent["mA"])) if ent.get("mA") else IDLE_V_MIN_MA
    mv = IDLE_VOLT_NOW.get(int(fid))
    cur_ok = current_ma is not None and float(current_ma) >= min_ma
    left = LAST_ACTIVE_LEFT.get(int(fid))
    if cur_ok and left is not None and time.monotonic() - left <= WARM_AFTER_ACTIVE_S \
            and arrival != "capped":
        return None
    if cur_ok and arrival in ("settled", "settling") and held_s >= IDLE_V_WARM_HOLD_S:
        return None
    meas = (f"measured {current_ma:.0f} mA (needs >= {min_ma:.0f})"
            if current_ma is not None else "no current reading")
    return (f"not warm yet: at voltage IDLE {mv} mV for {held_s:.0f} s, voltage loop "
            f"'{arrival}', {meas}. ACTIVE is allowed once the voltage has arrived, "
            f"{IDLE_V_WARM_HOLD_S:.0f} s at IDLE have passed and the current shows a "
            f"filament — promoting an unwarmed filament to firing current is what "
            f"this guard prevents")


def _with_dead_stopped(out: dict, stopped: dict) -> dict:
    """Fold the STOP sent to dead filaments (see DEAD_SLEEP_IS_STOP) into a
    SLEEP batch's result: they are listed apart in dead_stopped, and a STOP
    that did not land fails the batch like any other failure."""
    if not stopped:
        return out
    out["dead_stopped"] = list(stopped.get("touched") or [])
    out["failed"] = list(out.get("failed") or []) + list(stopped.get("failed") or [])
    out["applied"] = int(out.get("applied") or 0) + int(stopped.get("applied") or 0)
    out["ok"] = bool(out.get("ok")) and bool(stopped.get("ok"))
    return out


# Every name above, for `from ... import *` (underscore names included).
# A LITERAL list, not computed: editors (Pylance/pyright) read __all__
# statically, and a computed one left every star-imported helper
# "not defined" -- goto definition stopped working. tests/test_star_exports.py
# fails if this falls out of step with the module's globals.
__all__ = [
    "header_int",
    "BYTE_BITS",
    "reply_headers", "reply_raw", "u16le_samples",
    "BOARDS_PER_CHANNEL", "BYTE_MASK", "CC_ARRIVAL_NAMES", "I2C_CHANNELS_PER_CONTROLLER", "DIAGNOSIS_TIMEOUT_S", "HTTP_HIST_LEN", "HV_GET_ALL_BYTES", "HV_REPLY_BYTES", "HV_SET_BIT", "HV_SET_MULTI_CHANNEL", "HV_VG_REPLY_BYTES", "LATENCY_P95_FRACTION", "LINK_QUALITY_WINDOW_S", "LOG_BACKUP_COUNT", "LOG_MAX_BYTES", "MS_PER_S", "PAGED_READ_ENTRIES", "PAGED_READ_MAX_PAGES", "PING_TIMEOUT_S", "PIPELINE_RETRY_TIMEOUT_S", "PIPELINE_WINDOW", "POLL_JOIN_TIMEOUT_S", "READ_TIMEOUT_S", "SECONDS_PER_HOUR", "TCA_CHIP_BYTES", "TCA_READ_REPLY_BYTES",
    "FORCE_OFF_RETRY_S", "SAFETY_EVENTS_KEPT",
    "CC_ARRIVAL_MASK", "CC_BASE_MASK", "CC_STALE", "CC_UNAVAILABLE", "TELEMETRY_INVALID_MIN",
    "DOWNLOAD_FRAME_TIMEOUTS_S",
    "DOWNLOAD_WINDOW",
    "DOWNLOAD_PARALLEL",
    "POWER_OWNER", "_REQUEST_OWNER", "set_request_owner", "request_owner", "owned_filaments",
    "LAST_HOT", "UPDATE_LOCK", "UPDATE_STATUS",
    "RETRY_TIMEOUTS_S", "request_retry", "shv_status_retry",
    "deque",
    "ACTIVE_FLOOR_MA", "ALL_BOARDS_MASK", "Any", "BRIDGE_DOWN_REMIND_S", "BRIDGE_PORT",
    "BaseHTTPRequestHandler", "CALIB_DIR", "CH_FILAMENT_CURRENTS",
    "CH_GET_BOARD_BITMAPS", "CH_GET_BOARD_CACHE", "CH_GET_BOARD_HEALTH",
    "CH_GET_CACHED_CURRENTS", "CH_GET_DIAGNOSIS", "CH_GET_I2C_ENABLE_MASK",
    "CH_GET_INA219", "CH_GET_PRESENT", "CH_READ_TCA9554", "CH_RESET_MUX",
    "CH_SET_I2C_ENABLE_MASK", "CH_SET_POWER_STATE", "CH_TCA9554_SELF_TEST",
    "CONTROLLERS", "ControllerLink", "DEAD_STATE_PATH", "ORDER_STATE_PATH", "DEFAULT_CHANNELS",
    "DEFAULT_GROUP_SIZE", "ENERGISING_STATES", "ESPCMD", "EVENT_TELEMETRY_ENABLE_BIT",
    "EspCmdClient", "FILAMENTS_PER_CONTROLLER", "FILAMENT_COUNT", "FLAG_SINGLE",
    "GEOMETRY", "HTTPStatus", "HV_REFRESH_FEEDBACK", "HV_SET_SHIFT_HZ",
    "IdleMv", "IDLE_VOLT_NOW", "IDLE_V_HOOK", "INCIDENT_HOOK", "LAST_IDLE", "IDLE_MV_TABLE", "IDLE_V_CEILING_MV",
    "IDLE_V_WARM_HOLD_S", "IDLE_V_MIN_FRAC", "IDLE_V_MIN_MA", "is_idle", "is_hot",
    "_idle_v_not_warm",
    "ACTIVE_DEADLINES", "IDLE_CEILING_MA", "IDLE_SINCE", "IDLE_WARM_HOLD_S", "IDLE_WARM_TOL_FRAC", "IDLE_WARM_TOL_MA", "LAST_ACTIVE_LEFT", "LAST_IDLE_MA", "LAST_POWER_STATE", "LOCK_TTL_DEFAULT_S", "LOCK_TTL_MAX_S",
    "LOG_DIR", "NO_FILAMENT", "PING_PAYLOAD", "PING_TYPE", "LINK_SILENT_S", "MONITOR_YIELD_S", "WIFI_DIAG_PERIOD_S", "POLL_PAUSE_MAX_S",
    "POWER_SLOTS", "POWER_STATE_ACTIVE", "POWER_STATE_IDLE", "POWER_STATE_NAMES",
    "POWER_STATE_SLEEP", "POWER_STATE_STANDBY", "POWER_STATE_STOP",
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
    "BACKEND_VERSION", "_DEAD_LOCK", "_DIAG_CHIPS", "_DailySizeRotatingHandler",
    "EM_I_FULL_MA", "_GRID_CLOSED", "_HV_DS_CH", "_HV_FULL_V", "_OCP_MA_PER_CODE",
    "_OCP_SENSE_RESISTOR_OHMS", "_ORDER_LOCK", "_SAFETY", "_SAFETY_EVENTS",
    "_SAFETY_LOCK", "_SAFETY_TOUCH_FIL", "_SINGLE_0X3A_TRUSTED", "_TPS_IOUT_LIMIT_REG",
    "_coerce_bytes", "_coerce_int", "_is_read_command", "_le", "_pipeline_reliable",
    "_popcount", "_safety_open_grid", "FORCE_OFF_DEADLINE_S", "_hv_bytes", "vg_trusted", "hv_vg_of", "tca_vg_channel", "fitted_mask", "vg_mask", "force_grid_off", "used_channel_mask", "_masks_text", "_safety_record", "_safety_schedule_running",
    "_setup_logging", "_status_err", "_status_ok", "_Suppress", "_u16", "_u32",
    "_unpack_spi_shot", "_with_dead_stopped", "adc_get_burst", "adc_pulse_arm",
    "adc_pulse_diag", "adc_pulse_disarm", "adc_ready_arm", "adc_ready_disarm",
    "adc_ready_renew", "adc_ready_status", "adc_ring_peek", "adc_ring_start",
    "adc_ring_stop", "adc_ring_window", "adc_ring_window_data", "adc_spi_shot_arm",
    "adc_spi_shot_data", "annotations", "build_command_payload", "build_payload",
    "copy", "csv", "datetime", "decode_shv_status", "enum", "fetch_bridge_info",
    "fetch_stm32_status", "fetch_wifi_diag", "mark_low_priority", "json", "ladder_blocks_active", "log", "logging",
    "WARM_AFTER_ACTIVE_S", "note_active_transition", "note_power_state", "os",
    "set_active_deadlines", "parse_power_state", "power_state_name",
    "primary_local_ip", "pulse_events_get", "safety_touch_filaments", "scan_for_bridge",
    "stm32_adc_window", "stm32_ads1115", "stm32_ds3502_get", "stm32_ds3502_set",
    "stm32_hv_clear_target", "stm32_hv_enable_set", "stm32_hv_get_target",
    "stm32_hv_set_target", "stm32_hv_status", "sync_get_burst_status",
    "sync_get_status", "sync_post_abort", "sync_post_burst", "sync_post_burst_stop",
    "sync_post_config", "sync_post_fire", "threading", "time",
    "DS3502_WIPER_MAX",
    "NOTES_STATE_PATH",
    "_NOTES_LOCK",
    "stm32_cut_pulse",
    "stm32_mams_cut",
    "CH_I2C_SCAN",
    "shutil",
    "note_failure",
    "_proto",
    "settings",
]
