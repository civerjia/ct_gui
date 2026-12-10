"""CTClient: MOSFET/switch tests, self-test, test flows.

One part of the client class, split out of one 9900-line file by section:
    HV grid MOSFET test (via a real SHV pulse)
    Board self-test & I2C diagnostics
    HV switch toggle test
    Test & measurement flows

It is a mixin: CTClient in _client.py inherits it, and every name the methods
use comes from _base (star-imported, underscore names included -- see
_base.__all__) or, for CTClient itself, is bound in by _client.py.
"""
from ._base import *  # noqa: F401,F403
from ct import defaults as ct_defaults  # noqa: E402

# ── unit conversions ─────────────────────────────────────────────────────────
from ct.units import MA_PER_A as _MA_PER_A  # noqa: E402  (one definition)
from ct.units import MV_PER_V as _MV_PER_V  # noqa: E402  (one definition)
_OHM_PER_KOHM = 1000.0
"""Ohms per kilohm. source: SI. unit: ohm/kohm"""
_PCT = 100
"""Percent per unit fraction. source: definition of percent. unit: %"""

# ── wire-frame geometry (RP2350 replies decoded here) ────────────────────────
from ct.power_state import CHANNELS_PER_CONTROLLER as _CHANNELS_PER_CONTROLLER  # noqa: E402  (one definition)
from ct.power_state import BOARDS_PER_CHANNEL as _BOARDS_PER_CHANNEL  # noqa: E402  (one definition)
_DEFAULT_CHANNELS = 6
"""Channels read by default (CH1-CH6; CH7/CH8 are never used on this rig).
source: design choice (rig wiring). unit: channels"""
_BOOT_INFO_BYTES = 24
"""Length of the GET_BOOT_INFO (0x64) reply. source: uart_protocol.md 15.5
SYS_BOOT_INFO. unit: bytes"""
_BOOT_INFO_UPTIME_OFF = 8
"""Offset of u32 uptime_ms in the GET_BOOT_INFO reply. source: uart_protocol.md
15.5. unit: byte offset"""
_BOOT_INFO_GIT_OFF = 12
"""Offset of the 12-byte NUL-padded git hash in the GET_BOOT_INFO reply.
source: uart_protocol.md 15.5. unit: byte offset"""
_BH_HEAD_BYTES = 9
"""CH_GET_BOARD_HEALTH reply head: status, channel, flags, u32 dark_for_ms, u16
dark_count. source: uart_protocol.md 0x3E. unit: bytes"""
_BH_BOARD_BYTES = 15
"""One board's record in CH_GET_BOARD_HEALTH. source: uart_protocol.md 0x3E.
unit: bytes"""
_BH_TIMES_DARK_OFF = 7
"""Offset of u16 dark_count in the CH_GET_BOARD_HEALTH head. source:
uart_protocol.md 0x3E. unit: byte offset"""
_BH_BOARD_OFF = {"next_probe_ms": 7, "lost_count": 11, "recover_count": 13}
"""Field offsets inside one board's 15-byte CH_GET_BOARD_HEALTH record (flags 0,
fail_streak 1, probe_fails 2, lost_for_ms 3 are read at their literal offsets).
source: uart_protocol.md 0x3E. unit: byte offset"""
_I2C_STATS_BYTES = 54
"""Minimum length of a CH_GET_I2C_STATS reply. source: the reply layout decoded
in i2c_stats() (not in uart_protocol.md; RP2350 console `i2cstat`). unit: bytes"""
_I2C_STATS_OFF = {"nacks": 7, "recoveries": 11, "bus_clears": 15, "sda_stuck": 19,
                  "retry_fails": 23, "last_timeout_addr": 31, "last_timeout_ms_ago": 34,
                  "nak_streak": 38, "max_nak_streak": 42, "last_ok_ms_ago": 46,
                  "bad_ina_reads": 50}
"""Field offsets in the CH_GET_I2C_STATS reply (timeouts u32 at 3, bus flag at 2).
source: the layout decoded in i2c_stats(); not in uart_protocol.md. unit: byte offset"""
_AGO_NEVER = 0xFFFFFFFF
"""'ms ago' value meaning the event never happened. source: RP2350 firmware
convention as decoded in i2c_stats(). unit: ms"""
_PIN_REPORT_HEAD_BYTES = 4
"""GET_PIN_REPORT page head: status, total, ?, count. source: layout decoded in
pin_report() (not in uart_protocol.md). unit: bytes"""
_PIN_REC_BYTES = 11
"""One pin's record in GET_PIN_REPORT. source: layout decoded in pin_report().
unit: bytes"""
_PIN_REC_OFF = {"bits": 3, "verdict": 4, "reason": 5, "samples": 6, "detail_b": 7,
                "detail_a": 8, "ones": 9, "edges": 10}
"""Field offsets inside a GET_PIN_REPORT pin record (gpio 0, owner 2 are read at
their literal offsets). source: layout decoded in pin_report(). unit: byte offset"""
_PIN_REASON_INPUT = 10
"""Pin-report reason code 'input: level and edges only' (see _PIN_REASONS).
source: RP2350 firmware pin-report table. unit: code"""
_PIN_REASONS_WITH_DETAIL = (6, 8)
"""Reason codes whose record also carries a readback count (pulled low but pad
HIGH; driven but pad reads the other level). source: _PIN_REASONS. unit: codes"""
_PIN_PROBE_HEAD_BYTES = 12
"""PIN_PROBE reply head: status, ?, ?, chain_transitions, u64 165-chain bits.
source: layout decoded in pin_probe(). unit: bytes"""
_PIN_PROBE_PINS = 7
"""Pins probed (one entry each) in a PIN_PROBE reply. source: layout decoded in
pin_probe(). unit: pins"""
_PIN_PROBE_ENTRY_BYTES = 7
"""One pin's entry in PIN_PROBE: gpio, flags, owner, u16 rise, u16 fall. source:
layout decoded in pin_probe(). unit: bytes"""
_PROBE_RISE_OFF = 3
"""Offset of u16 rise time inside a PIN_PROBE entry. source: layout decoded in
pin_probe(). unit: byte offset"""
_PROBE_FALL_OFF = 5
"""Offset of u16 fall time inside a PIN_PROBE entry. source: layout decoded in
pin_probe(). unit: byte offset"""
_PROBE_NO_EDGE_US = 20000
"""Probe edge time at/above which the pin never moved (saturated timer).
source: pin_probe() docstring (`>20000 us`). unit: us"""
_LATCH_NO_EDGE_US = 2000
"""Same, for the LATCH lines (fw d34d343+), which are timed on a shorter window.
source: design choice (firmware time-out of the latch probe). unit: us"""
_LATCH_HEAD_BYTES = 3
"""LATCH block head in PIN_PROBE: tested mask, bad mask, sticky mask. source:
layout decoded in pin_probe(). unit: bytes"""
_LATCH_ENTRY_BYTES = 4
"""One LATCH line in PIN_PROBE: u16 rise, u16 fall. source: layout decoded in
pin_probe(). unit: bytes"""
_CHAIN_BITS = 64
"""Bits of the 74HC165 chain clocked out by PIN_PROBE (8 bytes). source: the
u64 chain field of the PIN_PROBE reply. unit: bits"""
_PULSE_REC_V1_BYTES = 16
"""Oldest pulse-log record size (no heating voltage). source: uart_protocol.md
SHV_GET_PULSE_LOG 0x7A (16 bytes before fw 530b925). unit: bytes"""
_PULSE_REC_V2_BYTES = 20
"""Pulse-log record size with the heating voltage but no dt. source:
uart_protocol.md SHV_GET_PULSE_LOG 0x7A. unit: bytes"""
_PULSE_REC_BYTES = 24
"""Current pulse-log record size (voltage and dt). source: uart_protocol.md
SHV_GET_PULSE_LOG 0x7A. unit: bytes"""
_FW_STATUS_BUSY = 0x0F
"""Firmware status Busy. source: uart_protocol.md status table (0x0F BUSY).
unit: status code"""
_FW_STATUS_UNSUPPORTED = 0x0E
"""Firmware status Unsupported. source: uart_protocol.md status table (0x0E
UNSUPPORTED). unit: status code"""

# ── timeouts for backend round trips ─────────────────────────────────────────
_BACKEND_TIMEOUT_S = 10.0
"""Timeout of a backend call that does not wait on the I2C bus. source: design
choice. unit: s"""
_BACKEND_SLOW_TIMEOUT_S = 30.0
"""Timeout of a backend call that reads every board / all-off. source: design
choice. unit: s"""
_BACKEND_SELFTEST_TIMEOUT_S = 60.0
"""Timeout of /api/selftest, which walks every channel. source: design choice.
unit: s"""
_BACKEND_PAUSE_TIMEOUT_S = 5.0
"""Timeout of the short poll-pause/resume calls around a switch test. source:
design choice. unit: s"""
_BACKEND_SNAPSHOT_TIMEOUT_S = 20.0
"""Timeout of one board-snapshot read. source: design choice. unit: s"""
_SAVE_TIMEOUT_S = 20.0
"""Timeout of saving a record on the backend. source: design choice. unit: s"""
_PIN_PROBE_TIMEOUT_S = 15.0
"""Timeout of PIN_PROBE, which times every pin edge. source: design choice.
unit: s"""
_FOCUS_DISCHARGE_TIMEOUT_S = 60.0
"""Default wait for the focus rail to discharge. source: design choice. unit: s"""

# ── report text ──────────────────────────────────────────────────────────────
_CLIP_CHARS = 100
"""Characters of a failed call's description kept in a problem note. source:
design choice. unit: characters"""
_CLIP_LONG_CHARS = 120
"""Same, for notes with less other text. source: design choice. unit: characters"""
_CLIP_LONGEST_CHARS = 160
"""Same, for per-filament notes. source: design choice. unit: characters"""
_SKIPPED_LIST_MAX = 6
"""Skipped filaments named in a note before it ends in '...'. source: design
choice. unit: filaments"""

# ── MOSFET test / sweep ──────────────────────────────────────────────────────
_RAIL_POLL_S = 0.3
"""Wait between emission-rail read-backs. source: design choice. unit: s"""
_RAIL_TOL_FRAC = 0.10
"""A rail counts as up when its read-back is within this fraction of the set
value. source: design choice. unit: fraction"""
_MOSFET_MAX_ON_MS = 40
"""max_on_ms handed to the test pulse. source: design choice (> the test pulse
width). unit: ms"""
_MOSFET_TOTAL_FLOOR_MS = 10000
"""Lower bound of total_ms for the test train. source: design choice. unit: ms"""
_MOSFET_SHOT_SLACK_MS = 1000
"""Time added per shot to total_ms. source: design choice. unit: ms"""
_MOSFET_FIRE_TIMEOUT_BASE_S = 15.0
"""Fixed part of the fire call's timeout (plus the train length). source: design
choice. unit: s"""
_MOSFET_TEST_EMISSION_V = 100.0
"""mosfet_test default emission rail. source: design choice (0.97 mA expected,
see the class comment). unit: V"""
_MOSFET_TEST_LIMIT_MA = 30.0
"""Emission current limit used by the MOSFET test and sweep: the working value,
at 5 mA the rail never came up (see mosfet_test docstring). source: bench
finding. unit: mA"""
_MOSFET_TEST_WIDTH_US = 1000
"""Default test-pulse width. source: design choice. unit: us"""
_SWEEP_V_START = 50.0
"""mosfet_sweep first rail voltage. source: design choice (docstring: -50..-80 V).
unit: V"""
_SWEEP_V_STEP = 10.0
"""mosfet_sweep rail step. source: design choice. unit: V"""
_SWEEP_R_OVERSHOOT = 5
"""A fitted resistance more than this many times the nominal means 'dead'.
source: design choice. unit: ratio"""
_SWEEP_MIN_R2 = 0.9
"""Minimum R^2 of the V/I fit for a pass. source: design choice. unit: ratio"""

# ── heat-short / scan defaults ───────────────────────────────────────────────
_HEAT_TEST_HEAT_MA = 1300.0
"""heat_short_test heating current (the IDLE current). source: design choice
(see the class comment, 2026-10-06). unit: mA"""
_HEAT_TEST_HEAT_S = 8.0
"""heat_short_test heating time per filament. source: design choice. unit: s"""
_HEAT_TEST_EMISSION_V = 200.0
"""heat_short_test emission rail. source: design choice. unit: V"""
_HEAT_TEST_LIMIT_MA = 55.0
"""heat_short_test emission current limit. source: design choice. unit: mA"""
_HEAT_TEST_FOCUS_V = 350.0
"""heat_short_test focus rail. source: design choice. unit: V"""
_HEAT_TEST_RECOVER_S = 30.0
"""heat_short_test cool-down/recovery wait. source: design choice. unit: s"""
_HEAT_TEST_SAMPLE_S = 0.25
"""heat_short_test focus sampling interval. source: design choice. unit: s"""
_ADS_MEAN_GAP_S = 0.15
"""Gap between the ADS reads averaged by _ads_mean(). source: design choice.
unit: s"""
_SHORT_SCAN_EMISSION_V = 30.0
"""emission_short_scan default rail (~1 mA per closed path at -30 V). source:
design choice. unit: V"""
_SHORT_SCAN_LIMIT_MA = 30.0
"""emission_short_scan default current limit. source: design choice. unit: mA"""
_SHORT_SCAN_THRESHOLD_MA = 5.0
"""emission_short_scan: increase over baseline that counts as a short. source:
design choice (docstring). unit: mA"""
_LEAK_SCAN_EMISSION_V = 30.0
"""focus_leak_scan default emission rail. source: design choice. unit: V"""
_LEAK_SCAN_LIMIT_MA = 20.0
"""focus_leak_scan default current limit. source: design choice. unit: mA"""
_LEAK_SCAN_FRAC = 0.8
"""focus_leak_scan: focus must follow emission by at least this fraction to call
a leak. source: design choice. unit: fraction"""
_LEAK_MIN_SPAN_V = 5.0
"""focus_leak_scan: smallest emission-vs-focus-baseline span that can be judged.
source: design choice. unit: V"""
_LEAK_DRIFT_FRAC = 0.25
"""focus_leak_scan: baseline drift above this fraction of the span invalidates the
run. source: design choice. unit: fraction"""
_SELFTEST_VCAP_MV = 9500
"""firmware_selftest default expected output-voltage cap. source: design choice
(the cap the CT backend applies; the firmware default CT_VCAP_MV is 11000,
uart_protocol.md). unit: mV"""


def _le(raw, offset: int, size: int) -> int:
    """Little-endian unsigned integer of `size` bytes at `offset` of a reply."""
    return int.from_bytes(bytes(raw[offset:offset + size]), "little")




class DiagnosticsMixin:
    _T6_MIN_FIT_POINTS = 3
    """fit_cold_resistance(): 2 unknowns (a, R0); fewer points cannot be fitted. unit: points."""
    _T6_MAX_COLLINEARITY = 0.95
    """Above this, the I and I^3 columns of the fit are too alike over the sampled
    currents to split R0 from the self-heating term. source: sweeps that fit
    properly measure ~0.85; the bench load that does not, 0.9916. unit: correlation."""

    # ── HV grid MOSFET test (via a real SHV pulse) ───────────────────────────
    # hv_switch_test() drives the switch and reads the 74HC165 sense back: it
    # proves the CONTROL path reached the gate. It cannot prove the MOSFET
    # actually conducts -- a dead device still reads back the bit that was
    # written to it.
    #
    # This fires a real HV pulse instead and measures the current that flows.
    # Each sub-board has two diodes in series with a 100 kOhm resistor across
    # the switch, so with the MOSFET on and the filament COLD the only path is
    #
    #     I = (|V_emission| - Vf1 - Vf2) / R     e.g. (100 - 2.82) / 100k
    #                                                 = 0.972 mA at 100 V
    #
    # Seeing that current is the proof. It is also already confirmed on this
    # bench: what the emission work earlier called a non-emission "pedestal"
    # matches this path to within 3% at 50, 100, 150 and 200 V (measured
    # 0.488 / 1.004 / 1.533 / 1.979 mA against 0.472 / 0.972 / 1.472 / 1.972).

    _MOSFET_VF_V = (0.82, 2.0)
    """Sub-board diode drops, two in series with _MOSFET_R_OHM. source: bench
    measurement (the block comment above), not a datasheet number. unit: V"""
    _MOSFET_R_OHM = 100_000.0
    """Resistor across the grid switch on a sub-board. source: sub-board
    schematic (100 kOhm, see the block comment above). unit: ohm"""
    _MOSFET_TOL_FRAC = 0.35
    """A reading this far from expected is still a pass. Wide on purpose: a
    diode's Vf moves with temperature and with the current through it, and at
    ~1 mA neither drop is the datasheet number. The test is asking "does it
    conduct at all", not "is the resistor 1% tolerance". source: design
    choice. unit: fraction of expected"""
    _MOSFET_DEAD_FRAC = 0.30
    """Below this fraction of expected, the switch is not conducting. source:
    design choice. unit: fraction of expected"""
    _MOSFET_SHORT_FRAC = 5.0
    """At or above this multiple of the expected diode-path current, the path is
    a SHORT. source: 2026-10-13 bench: 81/90 drew 57-60 mA cold (58x) and came
    back "inconclusive" (mosfet_test) and "dead / not conducting"
    (mosfet_sweep). unit: multiple of expected"""

    @classmethod
    def mosfet_expected_ma(cls, emission_v: float,
                           r_ohm: float | None = None,
                           vf_v=None) -> float:
        """The current the diode path should pass at this rail voltage."""
        vf = sum(vf_v if vf_v is not None else cls._MOSFET_VF_V)
        return (abs(float(emission_v)) - vf) / float(r_ohm or cls._MOSFET_R_OHM) * _MA_PER_A

    def _hv_off_problem(self) -> str | None:
        """Turn the emission rail off. None if that worked, else what to report.

        Never raises -- it runs in finally blocks, where raising would replace
        whatever exception is already on its way out. A failure is RETURNED so
        the caller puts it in front of the reader: a rail that may still be live
        is the one thing a teardown must not keep quiet about. (If it goes
        unreported anyway, nothing turns the rail off by itself: the backend's
        dead-man watchdog only opens the grid MOSFETs, never the rails.)
        """
        try:
            r = self.enable_emission(False)
        except Exception as exc:          # defensive: the client should not raise
            return f"turning the emission rail OFF raised {type(exc).__name__}: {exc} — it may still be LIVE"
        if not r.get("ok"):
            return (f"turning the emission rail OFF failed "
                    f"({r.get('error') or 'no reason given'}) — it may still be LIVE")
        return None

    def _mosfet_targets(self, filaments) -> tuple[list[int], list[str]]:
        """Live filaments on CONNECTED controllers, and why any were dropped.
        An unconnected controller's filaments can only fail -- slowly, ~5 s each
        -- and would read as inconclusive for a reason that is not theirs."""
        wanted = self._live_user_indices() if filaments is None else \
            [int(f) for f in filaments]
        wanted = [f for f in wanted if not self._is_dead(f)]
        conn = set(self._connected_controllers())
        rows = ((self.get_mapping() or {}).get("mapping") or {}).get("filaments") or []
        ctrl_of = {int(r["filament"]): int(r["controller"]) + 1 for r in rows
                   if r.get("controller") in (0, 1)}
        keep, skipped = [], []
        for f in wanted:
            c = ctrl_of.get(self._fid_of(f))
            (keep if c in conn else skipped).append(f)
        notes = ([f"{len(skipped)} filament(s) not tested: their controller is not "
                  f"connected ({skipped[:_SKIPPED_LIST_MAX]}{'...' if len(skipped) > _SKIPPED_LIST_MAX else ''})"]
                 if skipped else [])
        return keep, notes

    def _mosfet_rail(self, volts: float, timeout_s: float = 3.0) -> tuple[float | None, str | None]:
        """Set the emission rail and wait until it READS BACK within 10%.
        (read value, None) on success, (last read, problem) otherwise."""
        self.set_emission_v(abs(volts))
        deadline = time.time() + timeout_s
        v = None
        while True:
            time.sleep(_RAIL_POLL_S)
            v = self.read_emission_v()
            if v is not None and abs(abs(v) - abs(volts)) <= _RAIL_TOL_FRAC * abs(volts):
                return v, None
            if time.time() >= deadline:
                return v, (f"the emission rail did not reach -{abs(volts):g} V "
                           f"(read {'nothing' if v is None else f'{v:.1f} V'}) -- check "
                           f"the current limit and the HV LUT; nothing measured on it")

    def _mosfet_fire(self, f: int, *, pulses: int, width_us: int,
                     inter_pulse_ms: int, controller) -> dict:
        """Fire `pulses` on one cold filament: {"nets": [signed net mA per
        shot], "on_mismatch": bool, "error": str | None}."""
        fr = self.fire_single_pulse(
            f, num_pulses=pulses, width_us=width_us,
            pulse_interval_ms=inter_pulse_ms, max_on_ms=_MOSFET_MAX_ON_MS,
            total_ms=max(_MOSFET_TOTAL_FLOOR_MS, pulses * (inter_pulse_ms + _MOSFET_SHOT_SLACK_MS)),
            controller=controller, trigger="sim",
            timeout_s=_MOSFET_FIRE_TIMEOUT_BASE_S + pulses * inter_pulse_ms / MS_PER_S,
            verify=True, reuse=False, measure=True)
        nets = [e["plateau_net_ma"] for e in (fr.get("measured") or [])
                if e.get("plateau_net_ma") is not None and not e.get("empty_envelope")]
        return {"nets": nets, "on_mismatch": bool(fr.get("on_mismatch")),
                "error": fr.get("error")}

    def mosfet_test(self, filaments=None,
                    emission_v: float = _MOSFET_TEST_EMISSION_V,
                    limit_ma: float = _MOSFET_TEST_LIMIT_MA,
                    width_us: int = _MOSFET_TEST_WIDTH_US,
                    pulses: int = 3,
                    inter_pulse_ms: int | None = None,   # old name of pulse_interval_ms
                    r_ohm: float | None = None,
                    vf_v=None,
                    tolerance_frac: float | None = None,
                    controller: int | None = None,
                    progress=None,
                    pulse_interval_ms: int | None = None,  # spacing (ms); default
                                      # SHOT_PULSE_INTERVAL_MS = 500; sim 1..2147483597
                    ) -> dict:
        """Prove each HV grid MOSFET actually CONDUCTS, by firing through it.

            r = ct.mosfet_test([0, 1, 2], emission_v=100)
            print(r)

        Fires a real pulse per filament with every filament COLD, and measures
        the current. Cold is what makes it a MOSFET test rather than an
        emission test: with no thermionic current the only path is the
        sub-board's two diodes in series with its 100 kOhm resistor, so a
        reading of (|V| - Vf1 - Vf2)/R means the device conducted and anything
        near zero means it did not.

        WHY NOT STOP. The filaments are driven to SLEEP, not STOP, and that is
        not a preference. At STOP the board's isolated 12 V rail is off, so
        ShvArm SKIPS the filament as unsafe -- the envelope still fires for the
        counted trigger and the detector still records a shot, so a STOPped
        filament would read as ~0 mA and be reported as a DEAD MOSFET when in
        fact nothing was ever tried. SLEEP enables the rail without any heating
        current, which is exactly what this test wants.

        THE CURRENT LIMIT. limit_ma is the emission supply's limit, and 30 mA is
    the working value: at 5 mA the rail never came up (set 80 V, read back
    -16 V, 2026-09-25) and every verdict was measured on the wrong rail. The
    rail is now read back before anything fires and the test refuses to run on
    one more than 10% away from what was set.

    ONE VOLTAGE CANNOT SEPARATE A HEALTHY PATH FROM AN OFFSET: a front-end
    offset of -0.4 mA calls a good MOSFET dead at a low rail. mosfet_sweep()
    fits several voltages and judges the slope; prefer it.

    This complements hv_switch_test() rather than replacing it: that one
        reads the 74HC165 sense back and proves the CONTROL path reached the
        gate, which a dead MOSFET also passes. Run both and a disagreement is
        informative -- switch bit set, no current, is a failed device.

        Returns
            {"ok":            every tested filament passed,
             "emission_v":    the rail actually read back,
             "expected_ma":   (|V| - Vf) / R,
             "results":       {user_index: {"measured_ma", "expected_ma",
                                            "ratio", "verdict", "shots",
                                            "note"}},
             "counts":        {"pass", "dead", "inconclusive"},
             "problems":      [str]}

        Verdicts, three of them for the same reason hv_switch_test has three: a
        reading that is neither the expected current nor zero is not a pass and
        not a failure, and collapsing it either way loses the one thing worth
        knowing.

            pass          within `tolerance_frac` of expected
            dead          below _MOSFET_DEAD_FRAC of expected -- not conducting
            inconclusive  in between, or no pulse was measured at all
        """
        inter_pulse_ms, _err = self._interval_arg(  # see SHOT/TRAIN_PULSE_INTERVAL_MS
            pulse_interval_ms, inter_pulse_ms, self.SHOT_PULSE_INTERVAL_MS, "inter_pulse_ms")
        if _err:
            return {"ok": False, "error": _err}
        tol = self._MOSFET_TOL_FRAC if tolerance_frac is None else float(tolerance_frac)
        wanted, problems = self._mosfet_targets(filaments)
        if not wanted:
            return {"ok": False, "results": {}, "counts": {},
                    "problems": problems + ["no live filament on a connected controller"]}

        # THE RAIL FIRST, BEFORE ANYTHING IS ENERGISED -- and READ BACK: a rail
        # that did not come up must not be measured (5 mA limit: -16 V of 80).
        self.set_emission_i(limit_ma)
        self.set_emission_v(abs(emission_v))
        self.enable_emission(True)
        v_read, rail_problem = self._mosfet_rail(emission_v)
        hv = self.hv_status()
        if rail_problem or not hv.get("emission_on"):
            off = self._hv_off_problem()
            return {"ok": False, "emission_v": v_read, "results": {}, "counts": {},
                    "problems": problems + [rail_problem or "the emission rail did not come on "
                                            "-- nothing to measure, and no filament was touched"]
                                + ([off] if off else [])}
        v_eff = abs(v_read)
        expected = self.mosfet_expected_ma(v_eff, r_ohm, vf_v)
        if expected <= 0:
            off = self._hv_off_problem()
            return {"ok": False, "results": {}, "counts": {},
                    "problems": problems + [f"rail {v_eff} V is at or below the "
                                 f"{sum(vf_v or self._MOSFET_VF_V)} V of diode "
                                 f"drop -- no current can flow through the path "
                                 f"this test measures"] + ([off] if off else [])}

        results: dict[int, dict] = {}
        hv_off = None
        try:
            with self.energised(*wanted):
                try:
                    # COLD, and on the iso rail. sleep_all() does both.
                    self.stop_all(wanted)
                    sl = self.sleep_all(wanted)
                    if not sl.get("ok"):
                        problems.append(f"could not put every filament to SLEEP "
                                        f"({self.describe(sl)[:_CLIP_CHARS]}) -- a filament "
                                        f"still at STOP reads as a dead MOSFET")
                    for f in wanted:
                        m = self._mosfet_fire(f, pulses=pulses, width_us=width_us,
                                              inter_pulse_ms=inter_pulse_ms,
                                              controller=controller)
                        nets = m["nets"]
                        row = {"measured_ma": None, "expected_ma": round(expected, 4),
                               "ratio": None, "verdict": "inconclusive",
                               "shots": len(nets), "note": None}
                        if not nets:
                            row["note"] = (m["error"] or "no pulse was measured -- the "
                                           "switch was never actually exercised")
                        elif m["on_mismatch"]:
                            # The switch never closed: ~0 mA says nothing about the
                            # MOSFET. The switch fault itself is the finding.
                            row["measured_ma"] = round(sum(nets) / len(nets), 4)
                            row["note"] = m["error"]
                        else:
                            mean = sum(nets) / len(nets)
                            row["measured_ma"] = round(mean, 4)
                            row["ratio"] = round(mean / expected, 3)
                            if abs(mean - expected) <= tol * expected:
                                row["verdict"] = "pass"
                            elif mean >= self._MOSFET_SHORT_FRAC * expected:
                                row["verdict"] = "short"
                                row["note"] = (f"{mean:.1f} mA against {expected:.3f} mA "
                                               f"expected ({mean / expected:.0f}x) -- a low-"
                                               f"impedance path after the MOSFET (short)")
                            elif mean < self._MOSFET_DEAD_FRAC * expected:
                                row["verdict"] = "dead"
                                row["note"] = (f"{mean:.3f} mA against {expected:.3f} mA "
                                               f"expected -- the MOSFET is not conducting")
                            else:
                                row["note"] = (f"{mean:.3f} mA against {expected:.3f} mA "
                                               f"expected ({mean / expected:.2f}x) -- "
                                               f"neither the diode path nor zero")
                        results[int(f)] = row
                        if callable(progress):
                            progress(int(f), row)
                finally:
                    # The rail comes down FIRST, before energised() STOPs the
                    # filaments: that teardown can be slow, and a rail left on
                    # while it runs is exposure with nothing being measured
                    # (it once stayed up 4 minutes past the last shot).
                    hv_off = self._hv_off_problem()
        finally:
            if hv_off is None:
                hv_off = self._hv_off_problem()   # idempotent; covers a failure before the inner try

        if hv_off:
            problems.append(hv_off)
        counts = {"pass": 0, "dead": 0, "short": 0, "inconclusive": 0}
        for row in results.values():
            counts[row["verdict"]] += 1
        for f, row in sorted(results.items()):
            if row["verdict"] != "pass":
                problems.append(f"filament {f}: {row['verdict']} -- {row['note']}")
        return {"ok": not problems and bool(results),
                "emission_v": v_read, "expected_ma": round(expected, 4),
                "tolerance_frac": tol, "results": results, "counts": counts,
                "problems": problems}

    # ── Heat-short test: does a HOT filament short focus to emission? ────────
    # 2026-10-06: with every Power-1 filament at IDLE 1300 mA (no ACTIVE, no
    # pulse, every grid switch open) focus collapsed from -348 V to emission
    # +~2 V after 30-120 s. Toggling focus off/on collapsed it again at once (a
    # real path, not a latched supply); with the heaters off it sat at emission
    # -0.2 V (the ~2 V had been the heater drop) and snapped back 5.7 s later.
    # A filament that, hot, touches or reaches the focus electrode. This test
    # heats ONE filament at a time with both rails up and watches for exactly
    # that, so the filament can be named.

    #: A SHORT is focus falling away from its own cold baseline by more than
    #: max(_HEAT_SHORT_DROP_V, _HEAT_SHORT_DROP_FRAC x |baseline|). Never a
    #: comparison with emission: focus is sometimes run below emission on
    #: purpose, and that is not a fault.
    _HEAT_SHORT_DROP_V = 20.0
    """Absolute focus drop below its own cold baseline that counts as a short.
    source: design choice (see the comment above). unit: V"""
    _HEAT_SHORT_DROP_FRAC = 0.10
    """Relative focus drop (of |baseline|) that counts as a short. source: design
    choice. unit: fraction"""

    def heat_short_test(self, filaments=None,
                        heat_ma: float = _HEAT_TEST_HEAT_MA,
                        heat_s: float = _HEAT_TEST_HEAT_S,
                        emission_v: float = _HEAT_TEST_EMISSION_V,
                        limit_ma: float = _HEAT_TEST_LIMIT_MA,
                        focus_v: float = _HEAT_TEST_FOCUS_V,
                        recover_s: float = _HEAT_TEST_RECOVER_S,
                        sample_s: float = _HEAT_TEST_SAMPLE_S,
                        stop_on_short: bool = False,
                        progress=None,
                        abort=None) -> dict:
        """Heat each filament on its own and watch focus for a short to emission.

            r = ct.heat_short_test()                       # every live filament
            r = ct.heat_short_test([3, 15], heat_s=15)
            print(r)

        Emission -emission_v (limit limit_ma) and focus -focus_v are brought
        up and READ BACK first; every filament is cold (STANDBY) except the one
        under test, which goes STANDBY -> IDLE at heat_ma for heat_s while
        focus, emission and the emission current are sampled every sample_s.
        Then it goes back to SLEEP (heater off) before the next one. No grid
        switch is ever closed and nothing is fired.

        A SHORT is focus falling from its cold baseline (read with every
        filament cold, rails up) by more than max(20 V, 10 %). Not a comparison
        with emission -- focus below emission is a legal setting. The filament
        goes to SLEEP at
        once, and the test waits up to recover_s for focus to come back: a
        focus that does not come back means the next filament cannot be judged,
        so the test stops there and says so. stop_on_short=True stops at the
        first short anyway.

        Emission or focus already on is not refused: both are set to this
        test's values and read back (params["was_on"] records what they were).
        abort: optional callable; returning True stops after the current
        filament. progress(filament, row) is called after each one.

        Returns
            {"ok":        no short and nothing unmeasured,
             "params":    what was run,
             "baseline":  {"focus_v", "emission_v", "emission_i_ma"} all cold,
             "results":   {user_index: {"verdict": "ok" | "short" | "unmeasured",
                                        "short_after_s", "focus_v_min",
                                        "emission_v", "di_ma", "recovered_s",
                                        "note"}},
             "counts":    {"ok", "short", "unmeasured"},
             "problems":  [str]}

        di_ma is the emission current at the short minus the cold baseline: a
        short draws focus-supply current into the cathode network, so it comes
        out NEGATIVE (-1.5 to -2.2 mA seen). A positive step of ~2 mA per path
        would instead mean a grid MOSFET conducting.
        """
        drop_v, drop_frac = self._HEAT_SHORT_DROP_V, self._HEAT_SHORT_DROP_FRAC
        f0_holder = {"f0": None}       # |focus| cold baseline, set once read
        params = {"heat_ma": heat_ma, "heat_s": heat_s, "emission_v": -abs(emission_v),
                  "limit_ma": limit_ma, "focus_v": -abs(focus_v), "recover_s": recover_s}
        wanted, problems = self._mosfet_targets(filaments)
        if not wanted:
            return {"ok": False, "params": params, "results": {}, "counts": {},
                    "problems": problems + ["no live filament on a connected controller"]}
        hv = self.hv_status()
        if not hv.get("ok"):
            return {"ok": False, "params": params, "results": {}, "counts": {},
                    "problems": problems + [f"cannot read the HV state ({hv.get('error')}) "
                                            f"-- not writing setpoints blind"]}
        # Rails already ON are not refused: both are SET to this test's values
        # and read back below (2026-10-13, the user: measurements set their
        # starting conditions).
        params["was_on"] = {"emission": bool(hv.get("emission_on")),
                            "focus": bool(hv.get("focus_on"))}

        def read():
            a = self.read_ads_all()
            if not a.get("ok") or a.get("focus_v") is None or a.get("emiss_v") is None:
                return None
            f, e = float(a["focus_v"]), float(a["emiss_v"])
            i = a.get("emiss_i_ma")
            f0 = f0_holder["f0"]
            return {"focus_v": f, "emission_v": e,
                    "emission_i_ma": None if i is None else float(i),
                    "short": f0 is not None and abs(f) < f0 - max(drop_v, drop_frac * f0)}

        def wait_recovered(limit_s):
            t0 = time.time()
            while time.time() - t0 < limit_s:
                s = read()
                if s and not s["short"]:
                    return round(time.time() - t0, 1)
                time.sleep(0.5)
            return None

        results: dict[int, dict] = {}
        baseline = None
        hv_off = None
        try:
            with self.energised(*wanted):
                try:
                    self.stop_all(wanted)
                    self.sleep_all(wanted)
                    sb = self.standby_all(wanted)
                    if not sb.get("ok"):
                        problems.append(f"not every filament reached STANDBY "
                                        f"({self.describe(sb)[:_CLIP_LONG_CHARS]})")
                    # Rails up, and READ BACK before anything is heated.
                    self.set_emission_i(limit_ma)
                    self.enable_emission(True)
                    v_em, rail_problem = self._mosfet_rail(emission_v)
                    if rail_problem:
                        problems.append(rail_problem)
                        return {"ok": False, "params": params, "results": {},
                                "counts": {}, "problems": problems}
                    self.set_focus_v(abs(focus_v))
                    self.enable_focus(True)
                    time.sleep(1.0)
                    baseline = read()
                    if baseline is None:
                        problems.append("ADS1115 read failed -- no cold baseline, nothing judged")
                        return {"ok": False, "params": params, "results": {},
                                "counts": {}, "problems": problems}
                    if abs(abs(baseline["focus_v"]) - abs(focus_v)) > _RAIL_TOL_FRAC * abs(focus_v):
                        problems.append(f"focus did not reach -{abs(focus_v):g} V cold "
                                        f"(read {baseline['focus_v']:.1f} V) -- nothing judged")
                        return {"ok": False, "params": params, "baseline": baseline,
                                "results": {}, "counts": {}, "problems": problems}
                    i0 = baseline["emission_i_ma"]
                    f0_holder["f0"] = abs(baseline["focus_v"])

                    for f in wanted:
                        if callable(abort) and abort():
                            problems.append("aborted")
                            break
                        row = {"verdict": "unmeasured", "short_after_s": None,
                               "focus_v_min": None, "emission_v": None, "di_ma": None,
                               "recovered_s": None, "note": None}
                        r = self.idle_one(f, current_ma=heat_ma)
                        if not r.get("ok"):
                            row["note"] = f"could not heat it: {self.describe(r)[:_CLIP_LONGEST_CHARS]}"
                            results[int(f)] = row
                            if callable(progress):
                                progress(int(f), row)
                            continue
                        t0 = time.time()
                        fmin, reads = None, 0
                        while time.time() - t0 < heat_s:
                            s = read()
                            if s:
                                reads += 1
                                if fmin is None or abs(s["focus_v"]) < abs(fmin):
                                    fmin = s["focus_v"]
                                if s["short"]:
                                    row.update(verdict="short",
                                               short_after_s=round(time.time() - t0, 1),
                                               emission_v=s["emission_v"],
                                               di_ma=(None if s["emission_i_ma"] is None or i0 is None
                                                      else round(s["emission_i_ma"] - i0, 2)))
                                    break
                            time.sleep(sample_s)
                        self.sleep_one(f)                      # heater off at once
                        row["focus_v_min"] = None if fmin is None else round(fmin, 1)
                        if row["verdict"] == "short":
                            row["recovered_s"] = wait_recovered(recover_s)
                            row["note"] = (f"focus fell to {row['focus_v_min']} V (emission "
                                           f"{row['emission_v']} V) {row['short_after_s']} s into "
                                           f"heating at {heat_ma:g} mA; "
                                           + (f"back {row['recovered_s']} s after the heater went off"
                                              if row["recovered_s"] is not None else
                                              f"NOT back {recover_s:g} s after the heater went off"))
                        elif reads:
                            row["verdict"] = "ok"
                        else:
                            row["note"] = "no ADS1115 reading while it was hot"
                        results[int(f)] = row
                        if callable(progress):
                            progress(int(f), row)
                        if row["verdict"] == "short" and (stop_on_short or row["recovered_s"] is None):
                            if row["recovered_s"] is None:
                                problems.append(f"focus did not recover after filament {f} -- "
                                                f"stopped: the rest cannot be judged")
                            break
                finally:
                    # Rails down FIRST, then energised() STOPs the filaments.
                    off_f = self.enable_focus(False)
                    hv_off = self._hv_off_problem()
                    if not off_f.get("ok"):
                        hv_off = ((hv_off + "; ") if hv_off else "") + \
                            f"turning focus OFF failed ({off_f.get('error')}) -- it may still be LIVE"
        finally:
            if hv_off is None:
                hv_off = self._hv_off_problem()
        if hv_off:
            problems.append(hv_off)
        counts = {"ok": 0, "short": 0, "unmeasured": 0}
        for row in results.values():
            counts[row["verdict"]] += 1
        for f, row in sorted(results.items()):
            if row["verdict"] != "ok":
                problems.append(f"filament {f}: {row['verdict']} -- {row['note']}")
        return {"ok": not problems and bool(results), "params": params,
                "baseline": baseline, "results": results, "counts": counts,
                "problems": problems}

    # ── Emission short scan / focus leak scan (GUI tests 2 and 3) ─────────────
    # Ported from web/tests.js 2026-10-13 so a script (or the backend) runs the
    # same screen. Two differences from the JS, both because of the ADS1115,
    # which refreshes every ~0.1-0.4 s: the reading is taken settle_s (0.5 s,
    # not 60 ms) after the switch closes, so it is not the value from BEFORE
    # it closed; and a short is judged on the INCREASE over the all-open
    # baseline, because the ADS emission current has an offset (13.6 mA read
    # at -200 V with every switch open).

    def _ads_mean(self, n: int = 2, gap_s: float = _ADS_MEAN_GAP_S):
        """Mean |focus V|, |emission V|, emission mA over n ADS reads, or None."""
        fs, es, cs = [], [], []
        for i in range(n):
            a = self.read_ads_all()
            if a.get("ok") and a.get("focus_v") is not None and a.get("emiss_v") is not None:
                fs.append(abs(float(a["focus_v"])))
                es.append(abs(float(a["emiss_v"])))
                if a.get("emiss_i_ma") is not None:
                    cs.append(float(a["emiss_i_ma"]))
            if i < n - 1:
                time.sleep(gap_s)
        if not fs:
            return None
        return {"focus_v": sum(fs) / len(fs), "emission_v": sum(es) / len(es),
                "emission_ma": (sum(cs) / len(cs)) if cs else None}

    def _scan_setup(self, filaments, emission_v: float, limit_ma: float, focus_off: bool):
        """Cold (SLEEP), rail up and read back; focus OFF if asked. Returns
        (wanted, problems, rail_v) -- wanted empty means do not scan."""
        wanted, problems = self._mosfet_targets(filaments)
        if not wanted:
            return [], problems + ["no live filament on a connected controller"], None
        self.stop_all(wanted)
        sl = self.sleep_all(wanted)
        if not sl.get("ok"):
            problems.append(f"not every filament reached SLEEP ({self.describe(sl)[:_CLIP_LONG_CHARS]})")
        if focus_off:
            self.enable_focus(False)
            # Focus does not drop the moment it is switched off: it bleeds down
            # from wherever it was (-210 V took tens of seconds, 2026-10-13 --
            # a baseline read 0.5 s later said 157 V and ruined the scan).
            # Wait until it is near 0 and settled.
            settled, last = self._wait_focus_discharged()
            if not settled:
                return [], problems + [f"focus did not discharge after being switched off "
                                       f"(still {last} V after 60 s) -- nothing judged"], None
        self.set_emission_i(limit_ma)
        self.set_emission_v(abs(emission_v))
        self.enable_emission(True)
        v_read, bad = self._mosfet_rail(emission_v)
        if bad:
            return [], problems + [bad], v_read
        return wanted, problems, v_read

    _FOCUS_OFF_V = 5.0
    """|focus| below this counts as discharged ... source: design choice.
    unit: V"""
    _FOCUS_STABLE_V = 1.0
    """... once two reads 1 s apart agree to within this. source: design choice.
    unit: V"""

    def _wait_focus_discharged(self, timeout_s: float = _FOCUS_DISCHARGE_TIMEOUT_S):
        """(True, V) once |focus| is below _FOCUS_OFF_V and steady; (False, last V)
        after timeout_s."""
        deadline = time.monotonic() + timeout_s
        prev = None
        last = None
        while time.monotonic() < deadline:
            a = self.read_ads_all()
            v = a.get("focus_v") if a.get("ok") else None
            if v is not None:
                last = round(float(v), 1)
                if abs(v) < self._FOCUS_OFF_V and prev is not None and abs(v - prev) < self._FOCUS_STABLE_V:
                    return True, last
                prev = float(v)
            time.sleep(1.0)
        return False, last

    def _scan_teardown(self, problems: list, reason: str) -> None:
        """Every grid switch OPEN (confirmed by read-back), then the rail OFF."""
        try:
            r = self._post("/api/hv-all-off", {"reason": reason}, timeout=_BACKEND_SLOW_TIMEOUT_S)
            if not r.get("ok"):
                problems.append(f"grid switches not confirmed open after the scan: "
                                f"{r.get('error') or r}")
        except Exception as exc:
            problems.append(f"grid all-off raised {type(exc).__name__}: {exc}")
        off = self._hv_off_problem()
        if off:
            problems.append(off)

    def emission_short_scan(self, filaments=None, emission_v: float = _SHORT_SCAN_EMISSION_V,
                            limit_ma: float = _SHORT_SCAN_LIMIT_MA, settle_s: float = 0.5,
                            threshold_ma: float = _SHORT_SCAN_THRESHOLD_MA, progress=None) -> dict:
        """GUI test 2: find filaments whose grid MOSFET path draws real current
        cold -- a short.

            r = ct.emission_short_scan()          # every live filament
            print(r)

        Every filament cold (SLEEP), emission -emission_v at limit_ma (read
        back). Phase 1: per controller channel, close ALL its filaments'
        switches, wait settle_s, read the ADS emission current. A channel whose
        current rose more than threshold_ma over the all-open baseline is a
        suspect. Phase 2: each filament of a suspect channel alone; above the
        threshold = short. A healthy path draws ~1 mA at -30 V per closed
        switch (two diodes + 100 kOhm), so a whole clean channel stays well
        under 5 mA. Ends with every switch confirmed open and the rail OFF;
        filaments are left at SLEEP. progress(stage, filament_or_channel, row).

        Returns {"ok", "params", "rail_v", "baseline_ma", "channels": {"P1 CH2":
        {"di_ma", "suspect"}}, "results": {f: {"verdict": "ok" | "short",
        "di_ma"}}, "counts", "problems"}. A filament in a clean channel gets the
        channel's di_ma (it was never measured alone).
        """
        params = {"emission_v": -abs(emission_v), "limit_ma": limit_ma,
                  "settle_s": settle_s, "threshold_ma": threshold_ma}
        out = {"ok": False, "params": params, "rail_v": None, "baseline_ma": None,
               "channels": {}, "results": {}, "counts": {}, "problems": []}
        problems = out["problems"]
        try:
            wanted, setup_problems, out["rail_v"] = self._scan_setup(
                filaments, emission_v, limit_ma, focus_off=False)
            problems.extend(setup_problems)
            if not wanted:
                return out
            groups: dict = {}
            for f in wanted:
                site = self.filament_to_board(f) or {}
                key = f"P{site.get('controller')} CH{int(site.get('channel', 0)) + 1}"
                groups.setdefault(key, []).append(int(f))
            time.sleep(settle_s)
            base = self._ads_mean(3)
            if not base or base.get("emission_ma") is None:
                problems.append("ADS1115 read failed -- no baseline, nothing judged")
                return out
            i0 = base["emission_ma"]
            out["baseline_ma"] = round(i0, 3)

            def measure(fils):
                on = self.hv_grid_set_all(fils, on=True)
                time.sleep(settle_s)
                r = self._ads_mean(2)
                self.hv_grid_off_all(fils)
                if not on.get("ok") or not r or r.get("emission_ma") is None:
                    return None, (on.get("error") or "switch command failed") if not on.get("ok") \
                        else "ADS1115 read failed"
                return round(r["emission_ma"] - i0, 3), None

            suspects = []
            for key, fils in sorted(groups.items()):
                di, err = measure(fils)
                row = {"filaments": fils, "di_ma": di, "suspect": err is None and di > threshold_ma}
                if err:
                    row["error"] = err
                    problems.append(f"{key}: unmeasured ({err})")
                out["channels"][key] = row
                if callable(progress):
                    progress("channel", key, row)
                if row["suspect"]:
                    suspects.append(key)
                elif err is None:
                    for f in fils:
                        out["results"][f] = {"verdict": "ok", "di_ma": di, "alone": False}
            for key in suspects:
                for f in groups[key]:
                    di, err = measure([f])
                    row = ({"verdict": "unmeasured", "error": err} if err else
                           {"verdict": "short" if di > threshold_ma else "ok", "di_ma": di,
                            "alone": True})
                    out["results"][f] = row
                    if callable(progress):
                        progress("filament", f, row)
        finally:
            self._scan_teardown(problems, "emission short scan end")
        counts = {"ok": 0, "short": 0, "unmeasured": 0}
        for row in out["results"].values():
            counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
        out["counts"] = counts
        for f, row in sorted(out["results"].items()):
            if row["verdict"] == "short":
                problems.append(f"filament {f}{self._mosfet_site(f)}: SHORT -- +{row['di_ma']} mA "
                                f"over the all-open baseline at -{abs(emission_v):g} V (threshold "
                                f"{threshold_ma:g} mA)")
        out["ok"] = bool(out["results"]) and not problems
        return out

    def focus_leak_scan(self, filaments=None, emission_v: float = _LEAK_SCAN_EMISSION_V,
                        limit_ma: float = _LEAK_SCAN_LIMIT_MA, settle_s: float = 0.5,
                        leak_frac: float = _LEAK_SCAN_FRAC, progress=None) -> dict:
        """GUI test 3: find filaments whose focus side is connected to their
        emission side -- a closed grid switch pulls FOCUS to the emission
        voltage.

            r = ct.focus_leak_scan()
            print(r)

        Every filament cold (SLEEP), focus OFF, emission -emission_v at limit_ma
        (read back). Baseline: focus with every switch open. Per filament: close
        its switch, wait settle_s, read focus and emission, open it. A leak is
        focus moving at least leak_frac of the way from its baseline to the
        emission voltage. The baseline is read again at the end: if focus did
        not come back, every reading rode on something else and the result says
        so. Ends with every switch confirmed open and the rail OFF; filaments
        left at SLEEP. progress(filament, row).

        Returns {"ok", "params", "rail_v", "baseline": {"before", "after"},
        "results": {f: {"verdict": "ok" | "leak" | "unmeasured", "focus_v",
        "emission_v", "ratio"}}, "counts", "drift_bad", "problems"}.
        """
        params = {"emission_v": -abs(emission_v), "limit_ma": limit_ma,
                  "settle_s": settle_s, "leak_frac": leak_frac}
        out = {"ok": False, "params": params, "rail_v": None,
               "baseline": {"before": None, "after": None}, "results": {},
               "counts": {}, "drift_bad": None, "problems": []}
        problems = out["problems"]
        try:
            wanted, setup_problems, out["rail_v"] = self._scan_setup(
                filaments, emission_v, limit_ma, focus_off=True)
            problems.extend(setup_problems)
            if not wanted:
                return out
            time.sleep(settle_s)
            base0 = self._ads_mean(3)
            out["baseline"]["before"] = base0
            if not base0:
                problems.append("ADS1115 read failed -- no focus baseline, nothing judged")
                return out
            for f in wanted:
                on = self.hv_grid_set(f, True)
                time.sleep(settle_s)
                r = self._ads_mean(2) if on.get("ok") else None
                self.hv_grid_set(f, False)
                span = (r["emission_v"] - base0["focus_v"]) if r else 0.0
                if not on.get("ok") or not r or span < _LEAK_MIN_SPAN_V:
                    why = (f"switch command failed ({on.get('error')})" if not on.get("ok") else
                           "ADS1115 read failed" if not r else
                           f"emission {r['emission_v']:.1f} V too close to the focus baseline to judge")
                    row = {"verdict": "unmeasured", "reason": why}
                else:
                    ratio = (r["focus_v"] - base0["focus_v"]) / span
                    row = {"verdict": "leak" if ratio >= leak_frac else "ok",
                           "focus_v": round(-r["focus_v"], 1), "emission_v": round(-r["emission_v"], 1),
                           "ratio": round(ratio, 3)}
                out["results"][int(f)] = row
                if callable(progress):
                    progress(int(f), row)
            base1 = self._ads_mean(3)
            out["baseline"]["after"] = base1
            rail = abs(out["rail_v"]) if out["rail_v"] is not None else abs(emission_v)
            drift = (base1["focus_v"] - base0["focus_v"]) if base1 else None
            out["drift_bad"] = drift is None or abs(drift) > _LEAK_DRIFT_FRAC * max(_LEAK_MIN_SPAN_V, rail - base0["focus_v"])
            if out["drift_bad"]:
                after_txt = "?" if base1 is None else f"{base1['focus_v']:.1f}"
                problems.append(f"focus baseline did not return ({base0['focus_v']:.1f} V before, "
                                f"{after_txt} V after) -- "
                                f"the per-filament readings are unreliable")
        finally:
            self._scan_teardown(problems, "focus leak scan end")
        counts = {"ok": 0, "leak": 0, "unmeasured": 0}
        for row in out["results"].values():
            counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
        out["counts"] = counts
        for f, row in sorted(out["results"].items()):
            if row["verdict"] == "leak":
                problems.append(f"filament {f}{self._mosfet_site(f)}: LEAK -- focus {row['focus_v']} V "
                                f"with emission {row['emission_v']} V ({round(row['ratio'] * _PCT)}% of "
                                f"the way)")
            elif row["verdict"] == "unmeasured":
                problems.append(f"filament {f}: unmeasured -- {row['reason']}")
        out["ok"] = bool(out["results"]) and not problems
        return out

    def mosfet_sweep(self, filaments=None,
                     v_start: float = _SWEEP_V_START,
                     v_step: float = _SWEEP_V_STEP,
                     n: int = 4,
                     limit_ma: float = _MOSFET_TEST_LIMIT_MA,
                     width_us: int = _MOSFET_TEST_WIDTH_US,
                     pulses: int = 3,
                     inter_pulse_ms: int | None = None,   # old name of pulse_interval_ms
                     r_ohm: float | None = None,
                     tolerance_frac: float | None = None,
                     controller: int | None = None,
                     progress=None,
                     pulse_interval_ms: int | None = None,  # spacing (ms); default
                                       # SHOT_PULSE_INTERVAL_MS = 500; sim 1..2147483597
                     allow_gate_stuck: bool = False,
                     ) -> dict:
        """The MOSFET test at n >= 3 emission voltages, judged on the SLOPE.

        allow_gate_stuck=True runs it although a gate is marked STUCK ON (the
        backend refuses HV ON then) -- to test exactly that switch; the backend
        allows it only up to 100 V. A stuck-ON switch conducts between pulses
        too, so its net reads ~0 ("dead") while the all-off baseline is higher.

            r = ct.mosfet_sweep()                      # -50/-60/-70/-80 V, 30 mA limit
            r = ct.mosfet_sweep([0, 1, 2], v_start=40, v_step=10, n=5)
            print(r)

        Every filament COLD (SLEEP), as in mosfet_test(): the only current path
        is the sub-board's two diodes and its resistor through the grid MOSFET,
        I = (V - Vf) / R. Each filament is fired at every voltage and its I-V
        points are fitted to a line. The slope gives R_eq; a constant
        front-end offset lands in the intercept and cannot fake a verdict --
        which is exactly what a single voltage cannot do (-0.4 mA offsets called
        good MOSFETs dead at a low rail). The intercept is reported as vf_v but
        is only a diode drop when there is no offset: judge on r_kohm.

        The rail is read back at every step; the sweep stops at the first step
        that is more than 10% off (the limit is usually why). HV off first on
        teardown, then the filaments.

        Returns {"ok", "volts": set points, "rail_v": read-backs,
        "results": {user_index: {"points": [[V, mA], ...], "r_kohm", "vf_v",
        "r2", "verdict", "note"}}, "counts": {"pass", "dead", "odd",
        "unmeasured"}, "problems"}.

        Verdicts (nominal r_ohm, default 100 kOhm; tolerance default 35%):
            pass         |R_eq - R| <= tol*R and r2 >= 0.9
            dead         slope <= 0, R_eq > 5 R, or the top-voltage current
                         < 30% of expected -- not conducting
            odd          conducts, but R_eq is off or the fit is poor
            unmeasured   fewer than 3 usable points
        """
        inter_pulse_ms, _err = self._interval_arg(  # see SHOT/TRAIN_PULSE_INTERVAL_MS
            pulse_interval_ms, inter_pulse_ms, self.SHOT_PULSE_INTERVAL_MS, "inter_pulse_ms")
        if _err:
            return {"ok": False, "error": _err}
        n = max(3, int(n))
        volts = [abs(float(v_start)) + i * abs(float(v_step)) for i in range(n)]
        r_nom = float(r_ohm or self._MOSFET_R_OHM) / _OHM_PER_KOHM          # kOhm
        tol = self._MOSFET_TOL_FRAC if tolerance_frac is None else float(tolerance_frac)
        wanted, problems = self._mosfet_targets(filaments)
        if not wanted:
            return {"ok": False, "results": {}, "counts": {},
                    "problems": problems + ["no live filament on a connected controller"]}
        # A rail already ON is not refused: this test SETS its own voltages
        # (2026-10-13, the user: measurements set their starting conditions).
        was_on = bool(self.hv_status().get("emission_on"))
        points: dict[int, list] = {f: [] for f in wanted}
        rail: list = []
        hv_off = None
        self.set_emission_i(limit_ma)
        try:
            with self.energised(*wanted):
                try:
                    self.stop_all(wanted)
                    sl = self.sleep_all(wanted)
                    if not sl.get("ok"):
                        problems.append(f"could not put every filament to SLEEP "
                                        f"({self.describe(sl)[:_CLIP_CHARS]})")
                    for i, v in enumerate(volts):
                        if i == 0:
                            self.set_emission_v(v)
                            on = self.enable_emission(True, allow_gate_stuck=allow_gate_stuck)
                            if not on.get("ok"):
                                problems.append(f"emission did not come on: {on.get('error')}")
                                break
                        v_read, bad = self._mosfet_rail(v)
                        rail.append(v_read)
                        if bad:
                            problems.append(bad)
                            break
                        for f in wanted:
                            m = self._mosfet_fire(f, pulses=pulses, width_us=width_us,
                                                  inter_pulse_ms=inter_pulse_ms,
                                                  controller=controller)
                            if m["nets"] and not m["on_mismatch"]:
                                points[f].append([round(abs(v_read), 2),
                                                  round(sum(m["nets"]) / len(m["nets"]), 4)])
                            if callable(progress):
                                progress(v, int(f), m)
                finally:
                    hv_off = self._hv_off_problem()     # rail FIRST, then the filaments
        finally:
            if hv_off is None:
                hv_off = self._hv_off_problem()
        if hv_off:
            problems.append(hv_off)

        results: dict[int, dict] = {}
        counts = {"pass": 0, "dead": 0, "short": 0, "odd": 0, "unmeasured": 0}
        vf_nom = sum(self._MOSFET_VF_V)
        for f in wanted:
            p = points[f]
            row = {"points": p, "r_kohm": None, "vf_v": None, "r2": None,
                   "verdict": "unmeasured", "note": f"{len(p)} of {n} points"}
            if len(p) >= 3:
                xs = [q[0] for q in p]
                ys = [q[1] for q in p]
                k = len(p)
                mx, my = sum(xs) / k, sum(ys) / k
                sxx = sum((x - mx) ** 2 for x in xs)
                sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
                syy = sum((y - my) ** 2 for y in ys)
                a = sxy / sxx if sxx else 0.0
                b = my - a * mx
                r2 = (sxy * sxy / (sxx * syy)) if sxx and syy else 0.0
                row["r2"] = round(r2, 3)
                i_top, i_exp = ys[-1], (xs[-1] - vf_nom) / r_nom
                if a > 0:
                    row["r_kohm"] = round(1.0 / a, 1)
                    row["vf_v"] = round(-b / a, 2)
                if i_exp > 0 and i_top >= self._MOSFET_SHORT_FRAC * i_exp:
                    row["verdict"] = "short"
                    row["note"] = (f"{i_top:.1f} mA at {xs[-1]:g} V against {i_exp:.2f} mA "
                                   f"expected ({i_top / i_exp:.0f}x) -- a low-impedance path "
                                   f"after the MOSFET (short)")
                elif a <= 0 or 1.0 / a > _SWEEP_R_OVERSHOOT * r_nom or i_top < self._MOSFET_DEAD_FRAC * i_exp:
                    row["verdict"], row["note"] = "dead", "not conducting"
                elif abs(1.0 / a - r_nom) <= tol * r_nom and r2 >= _SWEEP_MIN_R2:
                    row["verdict"], row["note"] = "pass", None
                else:
                    row["verdict"] = "odd"
                    row["note"] = f"R_eq {1.0 / a:.0f} kOhm (nominal {r_nom:.0f}), r2 {r2:.2f}"
            counts[row["verdict"]] += 1
            results[int(f)] = row
            if row["verdict"] != "pass":
                problems.append(f"filament {f}: {row['verdict']} -- {row['note']}")
        return {"ok": not problems and bool(results), "volts": volts, "rail_v": rail,
                "limit_ma": limit_ma, "results": results, "counts": counts,
                "emission_was_on": was_on, "problems": problems}

    # ── Board self-test & I2C diagnostics ─────────────────────────────────────
    # The GUI's I2C panel, as API calls. These ask "is the hardware wired up and
    # answering", not "is the filament good" -- for the latter see the test
    # flows below.
    #
    # All four return {controller: {...}} keyed by 1/2, covering only CONNECTED
    # controllers. A controller missing from the result was not reached, which
    # is NOT the same as a controller that answered with nothing; each one also
    # carries its own `*_error` key when that controller's own call failed, so
    # one dead controller never silently shrinks the other's result.

    def chip_health(self) -> dict:
        """I2C presence scan (CH_GET_PRESENT): which chips answer, per board.

        Read-only and safe at any time, including while a schedule fires.
        Returns {"ok", "controllers": {"1": {...}}}; a controller whose scan
        raised carries "present_error" instead of counts.

        This is NOT present_filaments(): that one sleeps every board to power
        the presence-sense rail and returns global filament indices; this reads
        the chips and returns the per-controller health the GUI's I2C panel
        shows. They also disagree by design -- a board can answer I2C here and
        still be unusable as a filament.
        """
        return self._post("/api/present", {}, timeout=_BACKEND_SLOW_TIMEOUT_S)

    def diagnosis(self) -> dict:
        """Deep per-board, per-chip I2C classification (CH_GET_DIAGNOSIS).

        Each chip lands in one of: operational / register-only / address-only /
        missing -- so a chip that ACKs its address but will not talk registers
        is distinguishable from one that is simply absent. That distinction is
        the whole point: both look like "not working" from every other read in
        this client.

        THREE THINGS IN A DUMP THAT LOOK LIKE FAULTS AND ARE NOT. Each of
        these was read as a fault on this bench before being run down:

          hv_io_state never better than `addr`, on EVERY channel
              The HV-current expander (0x23) is NOT FITTED -- these are 3-chip
              boards. The firmware's own `scan` says so outright:
              "hv=not fitted (3-chip board; 0x23 removed)". Nothing to
              diagnose, and it will never improve.

          tps_state / ina_state = `addr` on a populated, healthy channel
              Those chips sit behind the isolated 12 V rail. With the filaments
              at STOP the rail is off, so they ACK their address and nothing
              else. Energise before reading anything into it.

          tps_state / ina_state = `op`
              Impossible by construction: their operational-register writes
              have side effects (voltage change, measurement reset), so the
              firmware leaves both `op` masks at 0 permanently. `reg` is their
              ceiling.

        A board-wide `addr` CAN mean the control cable is unplugged -- that
        cost a working RP2350 a near-replacement here -- but check the three
        above first.

        WHAT THIS CANNOT TELL YOU: whether the bus wedged or the devices went
        quiet. Both arrive here as `missing`, and they send you to opposite
        ends of the hardware. The RP2350's own counters separate them --
        ct.i2c_stats() (the console's `i2cstat`):

            timeouts/recoveries/busClears/sdaStuck climbing
                -> the BUS wedged, a slave was holding SDA
            nacks climbing with timeouts flat
                -> the bus is fine, the DEVICES are not answering (no ISO
                   power, absent board, dead chip)

        Measured here: a channel whose entire board set read `missing` had
        timeouts=0, recoveries=0, sdaStuck=0 and only NACKs -- nothing had ever
        been stuck, and time spent on the I2C driver for it was time wasted.
        ct.i2c_stats(clear=True) zeroes the counters, which is what makes a
        single-operation before/after measurement possible.

        Read-only, ~300 ms per controller. Returns {"ok", "controllers": {...}},
        each carrying "channel_mask" (the host's poll set) and
        "fw_channel_mask" (the firmware's own, kept only for diagnostics -- it
        is inert), or "error".
        """
        return self._post("/api/diagnosis", {}, timeout=_BACKEND_SLOW_TIMEOUT_S)

    def read_tca9554(self) -> dict:
        """Full TCA9554 expander register dump per channel (CH_READ_TCA9554).

        Config/input/output/polarity registers with the per-read ACK flag.

        THE VALUES ARE ONLY MEANINGFUL WHERE `ok` SAYS SO. `ok` is a 4-bit mask
        of which reads ACKed -- bit0 config(0x03), bit1 input(0x00), bit2
        output(0x01), bit3 polarity(0x02) -- and a register that did not answer
        comes back as 0, which is a perfectly legal register value. A chip
        reading `config=0 input=0 output=0 polarity=0 ok=0` has told you
        NOTHING; the same four zeros with `ok=15` is a real, all-zero chip.
        Gate on `ok` before reading any value; `ok=15` is the only fully
        trusted row.

        The partial values carry information of their own. `ok=1` means the
        FIRST read of the burst landed and the rest did not -- a different
        fault from `ok=0`. On this bench that exact pattern (first transaction
        answered, everything after it silent until the bus went idle) was the
        entire signature of a bad channel, and it is invisible unless the mask
        is read. It survived swapping that channel's I2C implementation
        outright, which is what ruled the controller out and sent the hunt to
        the channel's own hardware.

        Read-only. Returns {"ok", "controllers": {...}} with "tca9554_error" on
        a controller that failed.
        """
        return self._post("/api/tca9554-read", {}, timeout=_BACKEND_SLOW_TIMEOUT_S)

    def self_test(self) -> dict:
        """TCA9554 toggle self-test (CH_TCA9554_SELF_TEST) + a chip-health scan.

        THIS ONE DRIVES PINS. The backend refuses it on any controller that is
        running a schedule and says so in that controller's "selftest_error"
        rather than disarming for you -- stopping someone else's run to satisfy
        a diagnostic is not a decision this call gets to make. Disarm first.

        Non-destructive on an idle controller: it toggles the expander outputs
        and reads them back. On firmware without the 0x60 handler it falls back
        to deriving chip liveness from the 0x61 register read's ACK flags, so a
        missing handler degrades to a weaker answer rather than to a wrong one.

        Returns {"ok", "controllers": {...}}.
        """
        return self._post("/api/selftest", {}, timeout=_BACKEND_SELFTEST_TIMEOUT_S)

    # ── RP2350 on-chip diagnostics (formerly USB-console only) ──────────────
    # The same measurements as the RP2350 console commands `health`, `i2cstat`,
    # `pinreport` and `pinprobe` -- the firmware measures once and both the
    # console and these print that one result, so the two cannot disagree.
    # Each covers every CONNECTED controller, or one if `controller` is given;
    # a controller that did not answer carries its own "error" and no data.

    #: GPIO -> name, as the RP2350 firmware's pin table has it.
    _PIN_NAMES = {0: "UART_TX", 1: "UART_RX", 2: "I2C1_SDA", 3: "I2C1_SCL", 4: "I2C2_SDA",
                  5: "I2C2_SCL", 6: "I2C3_SDA", 7: "I2C3_SCL", 8: "I2C4_SDA", 9: "I2C4_SCL",
                  10: "I2C5_SDA", 11: "I2C5_SCL", 12: "I2C6_SDA", 13: "I2C6_SCL",
                  18: "S0", 19: "MISO", 20: "S2", 21: "S1", 22: "LOAD_N", 23: "CLKINH",
                  24: "ISO_INT", 25: "MOSI", 27: "MUX_RST_N", 28: "SRCLR_N", 29: "TPS_INT",
                  30: "HV_INT", 31: "SCK", 32: "TRIG_OUT", 33: "SYNC_OUT", 34: "READY_OUT",
                  35: "READY_IN", 36: "SYNC_IN", 37: "LATCH0", 38: "LATCH1", 39: "LATCH2",
                  40: "LATCH3", 41: "LATCH4", 42: "LATCH5", 43: "LATCH6", 44: "LATCH7",
                  45: "DLY_TRIG"}
    """GPIO number to pin name, as the RP2350 firmware pin table has it. source: RP2350 firmware pin table (console `pinreport`). unit: GPIO number -> name"""
    _PIN_VERDICTS = {0: "OK", 1: "FAIL", 2: "WARN", 3: "info"}
    """Pin-report verdict code to text. source: RP2350 firmware pin-report table. unit: code -> text"""
    _PIN_REASONS = {0: "", 1: "pad isolated", 2: "input buffer off",
                    3: "no owner (funcsel NULL)", 4: "I2C pin not on PIO",
                    5: "UART pin not on UART", 6: "pulled low but pad stays HIGH",
                    7: "released but held LOW (stuck bus)",
                    8: "driven but pad reads the other level -- held from outside",
                    9: "interrupt line asserted (low) the whole window",
                    10: "input: level and edges only"}
    """Pin-report reason code to text. source: RP2350 firmware pin-report table. unit: code -> text"""

    def _diag_cmd(self, controller: int, command: str, body: dict | None = None,
                  timeout: float = _BACKEND_TIMEOUT_S):
        """(raw payload, None) or (None, error) for one /api/cmd round trip.
        A firmware status other than Ok is an error, never an empty answer."""
        r = self._post("/api/cmd", {"controller": int(controller), "command": command,
                                    **(body or {})}, timeout=timeout)
        raw = ((r.get("response") or {}).get("raw")) if r.get("ok") else None
        if not raw:
            return None, r.get("error") or f"no response to {command}"
        if raw[0] != 0:
            # 0x0E Unsupported is what the firmware answers an unknown command
            # with (it was mapped from 0x02, which is BadCrc).
            names = {_FW_STATUS_BUSY: "Busy -- a schedule owns the hardware; try after the run",
                     _FW_STATUS_UNSUPPORTED: "not supported by this firmware -- flash a newer RP2350 build",
                     0x04: "unknown command type for this firmware -- flash a newer RP2350 build"}
            return None, f"{command}: firmware status 0x{raw[0]:02X} " + names.get(raw[0], "")
        return raw, None

    # ── firmware identity + self-test, over the bridge (no USB) ───────────
    _BOOT_STAGE_STABLE = 0x64
    """Boot-guard stage that means "this boot ran 30 s: stable". source:
    uart_protocol.md 15.5 SYS_BOOT_INFO (0x64 stable). unit: stage code"""
    _BOOT_STABLE_GRACE_S = 35.0
    """A boot younger than this is "still booting", not "unstable" (the guard
    marks stable at 30 s; a little slack for the read itself). source: design
    choice (30 s guard of docs/boot_robustness.md plus 5 s). unit: s"""
    _BOOT_STAGES = {1: "preinit", 2: "setup", 3: "serial up", 4: "constructing app",
                    5: "app constructed", 6: "app begun", 10: "I2C init", 11: "I2C done",
                    12: "HV init done", 0x64: "stable (30 s)", 0xBB: "entered BOOTSEL on purpose"}
    """Boot-guard stage code to name. source: uart_protocol.md 15.5 SYS_BOOT_INFO (stage field). unit: code -> text"""

    def _firmware_info_one(self, c: int) -> dict:
        raw, err = self._diag_cmd(c, "GET_BOOT_INFO")
        if err:
            if "unknown command" in err:
                return {"ok": False, "controller": c, "unsupported": True,
                        "error": "the backend predates GET_BOOT_INFO -- it updates itself "
                                 "when the rig is quiet"}
            if "status 0x0E" in err or "status 0x04" in err:
                return {"ok": False, "controller": c, "unsupported": True,
                        "error": "this RP2350 firmware predates GET_BOOT_INFO "
                                 "(0x64, fw 98086b2): no boot record over the bridge"}
            return {"ok": False, "controller": c, "error": err}
        if len(raw) < _BOOT_INFO_BYTES:
            return {"ok": False, "controller": c, "error": f"short GET_BOOT_INFO reply {raw}"}
        le32 = lambda o: _le(raw, o, 4)  # noqa: E731
        git = bytes(raw[_BOOT_INFO_GIT_OFF:_BOOT_INFO_BYTES]).split(b"\0", 1)[0].decode("ascii", "replace")
        pc = le32(4)
        return {"ok": True, "controller": c,
                "git": git, "dirty": git.endswith("+"),
                "failed_boots": raw[1],
                "prev_stage": raw[2], "prev_stage_name": self._BOOT_STAGES.get(raw[2], "?"),
                "stage": raw[3], "stage_name": self._BOOT_STAGES.get(raw[3], "?"),
                "fault_pc": pc or None, "uptime_s": round(le32(_BOOT_INFO_UPTIME_OFF) / MS_PER_S, 1)}

    def firmware_info(self, controller: int | None = None) -> dict:
        """Which firmware each RP2350 runs and how it booted -- over the
        bridge, no USB (RP2350 fw 98086b2+, GET_BOOT_INFO 0x64). Read-only.

            r = ct.firmware_info()
            r["controllers"]["1"]["git"]            # "98086b2d" ("+" = dirty build)
            r["controllers"]["1"]["failed_boots"]   # boots that never became stable
            r["controllers"]["1"]["fault_pc"]       # last hardfault pc, or None

        per controller: git, dirty, failed_boots (unstable boots before this
        one; 3 in a row make the chip enter BOOTSEL by itself), prev_stage(+
        _name: how far the previous boot got), stage(+_name: this boot;
        0x64 = stable), fault_pc, uptime_s. Older firmware: ok False,
        "unsupported" True -- not a failure of the board."""
        return self._per_controller(controller, self._firmware_info_one)

    def firmware_selftest(self, controller: int | None = None,
                          expect_vcap_mv: int = _SELFTEST_VCAP_MV,
                          expect_slew: dict | None = None) -> dict:
        """Check every connected RP2350 over the bridge -- no USB, read-only,
        safe at any time (nothing is energised, nothing is fired):

          boot       GET_BOOT_INFO: no failed boots before this one, no
                     hardfault recorded, this boot stable (or how far it got)
          firmware   the same git build on every controller, not a dirty one
          vcap       the output-voltage cap in force (expect_vcap_mv, 9500)
          slew       the slew rates in force (expect_slew, SLEW_DEFAULTS)
          pulse_log  pulse records are 20 bytes (heating voltage recorded) --
                     only judged when the log has records

            print(ct.firmware_selftest())

        Returns {"ok", "checks": [{"controller", "check", "ok", "detail"}],
        "problems": [str], "controllers": {c: firmware_info row}}. A check
        that could not be made (old firmware, empty log) is reported with
        ok None, not counted as a failure."""
        want_slew = dict(expect_slew or self.SLEW_DEFAULTS)
        ctrls = [int(controller)] if controller is not None else self._connected_controllers()
        checks, infos = [], {}

        def add(c, name, ok, detail):
            checks.append({"controller": c, "check": name, "ok": ok, "detail": detail})
        if not ctrls:
            return {"ok": False, "checks": [], "problems": ["no controller connected"],
                    "controllers": {}}
        for c in ctrls:
            fi = self._firmware_info_one(c)
            infos[str(c)] = fi
            if fi.get("unsupported"):
                add(c, "boot", None, fi["error"])
            elif not fi.get("ok"):
                add(c, "boot", False, fi.get("error"))
            else:
                bad = []
                if fi["failed_boots"]:
                    bad.append(f"{fi['failed_boots']} failed boot(s) before this one "
                               f"(previous reached stage 0x{fi['prev_stage']:X} "
                               f"{fi['prev_stage_name']})")
                if fi["fault_pc"]:
                    bad.append(f"hardfault recorded at pc 0x{fi['fault_pc']:08X} "
                               f"(addr2line on the matching firmware.elf)")
                booting = (fi["stage"] != self._BOOT_STAGE_STABLE
                           and fi["uptime_s"] < self._BOOT_STABLE_GRACE_S)
                if fi["stage"] != self._BOOT_STAGE_STABLE and not booting:
                    bad.append(f"this boot is at stage 0x{fi['stage']:X} {fi['stage_name']} "
                               f"after {fi['uptime_s']} s")
                if booting and not bad:
                    # Up less than the guard's 30 s: not judged yet, not failed.
                    add(c, "boot", None, f"still booting: stage 0x{fi['stage']:X} "
                                         f"{fi['stage_name']} at {fi['uptime_s']} s (stable at 30 s)")
                else:
                    add(c, "boot", not bad, "; ".join(bad) or
                        f"stable, up {fi['uptime_s']} s, fw {fi['git']}")
            cap = self._voltage_cap_one(c, None)
            add(c, "vcap", cap.get("mv") == int(expect_vcap_mv) if cap.get("ok") else False,
                f"{cap.get('mv')} mV (want {int(expect_vcap_mv)})" if cap.get("ok") else cap.get("error"))
            sl = self._get_slew_rates_one(c)
            got = {k: sl.get(k) for k in want_slew}
            add(c, "slew", got == want_slew if sl.get("ok") else False,
                f"{got} (want {want_slew})" if sl.get("ok") else sl.get("error"))
            pl = self._shv(c, {"op": "pulse_log", "start": 0})
            recs = pl.get("records") or []
            size = pl.get("record_bytes")
            if size is None and recs:      # backend older than record_bytes
                r0 = recs[0]
                size = (_PULSE_REC_V1_BYTES if r0.get("heat_bus_unavailable") == "firmware_no_voltage"
                        else _PULSE_REC_V2_BYTES if r0.get("heat_dt_unavailable") == "firmware_no_timing"
                        or "heat_meas_dt_ms" not in r0 else _PULSE_REC_BYTES)
            if not pl.get("ok"):
                add(c, "pulse_log", False, pl.get("error") or "pulse log unreadable")
            elif not recs:
                add(c, "pulse_log", None, "log empty since the last reset -- record size not judged")
            else:
                add(c, "pulse_log", size >= _PULSE_REC_BYTES, f"{size}-byte records"
                    + ("" if size >= _PULSE_REC_BYTES else " -- this firmware does not record the heating "
                       + ("voltage" if size < _PULSE_REC_V2_BYTES else "reading's time (dt) relative to the trigger")))
        gits = {c: fi.get("git") for c, fi in infos.items() if fi.get("ok")}
        if len(gits) > 1:
            add(None, "firmware", len(set(gits.values())) == 1, f"builds {gits}")
        dirty = [c for c, fi in infos.items() if fi.get("dirty")]
        if dirty:
            add(None, "firmware", False, f"controller(s) {dirty} run a build from uncommitted code")
        problems = [f"{'P' + str(x['controller']) if x['controller'] else 'rig'} {x['check']}: {x['detail']}"
                    for x in checks if x["ok"] is False]
        return {"ok": not problems, "checks": checks, "problems": problems, "controllers": infos}

    def _per_controller(self, controller, fn) -> dict:
        ctrls = [int(controller)] if controller is not None else self._connected_controllers()
        if not ctrls:
            return {"ok": False, "error": "no controller connected", "controllers": {}}
        per = {str(c): fn(c) for c in ctrls}
        return {"ok": all(v.get("ok") for v in per.values()), "controllers": per}

    def board_health(self, controller: int | None = None, channels=range(_DEFAULT_CHANNELS)) -> dict:
        """Which boards the RP2350 has LOST and which channels are DARK -- the
        firmware's dynamic failure tracking (RP2350 00397fe). Read-only, no
        I2C: safe at any time, including during a schedule run.

            r = ct.board_health()
            print(r)                          # one line per channel
            r["controllers"]["1"]["lost"]     # ["CH1.7", "CH2.7"]

        A LOST board failed >= 2 visits spanning >= 1 s: its control work is
        suspended and it is probed on a doubling backoff (0.25 -> 5 s). When it
        answers it is brought back to its COMMANDED state up the ladder (an
        ACTIVE board through a converged IDLE first) -- `recovering` meanwhile.
        A DARK channel is one whose mux stopped answering: only the mux is
        probed until it returns. Boards at STOP are never lost (silence is
        normal there).

        Returns {"ok", "controllers": {"1": {"ok", "lost": [labels], "dark":
        [channels], "channels": {"CH1": {"state" ok/DARK, "boards_ok",
        "lost", "recovering", "dark_for_ms", "times_dark"}}, "attention":
        {label: board} (only boards with something to say), "boards": {every
        board: {"state", "fail_streak", "lost_for_ms", "next_probe_ms",
        "probe_fails", "lost_count", "recover_count"}}}}}. The print shows
        channels + attention; r.full() and the dict carry every board.
        """
        def one(c: int) -> dict:
            out: dict = {"ok": True, "lost": [], "dark": [], "channels": {},
                         "attention": {}, "boards": {}, "_detail": ["boards"]}
            for ch in channels:
                raw, err = self._diag_cmd(c, "CH_GET_BOARD_HEALTH", {"channel": int(ch)})
                if err or len(raw) < _BH_HEAD_BYTES + _BOARDS_PER_CHANNEL * _BH_BOARD_BYTES:
                    return {"ok": False, "error": err or f"short CH_GET_BOARD_HEALTH reply ({len(raw)} bytes)"}
                u16 = lambda i: _le(raw, i, 2)
                u32 = lambda i: _le(raw, i, 4)
                dark = bool(raw[2] & 1)
                boards = {}
                for m in range(_BOARDS_PER_CHANNEL):
                    o = _BH_HEAD_BYTES + m * _BH_BOARD_BYTES
                    lost, rec = bool(raw[o] & 1), bool(raw[o] & 2)
                    label = f"CH{ch + 1}.{m + 1}"
                    boards[label] = {"state": "LOST" if lost else ("recovering" if rec else "ok"),
                                     "fail_streak": raw[o + 1], "probe_fails": raw[o + 2],
                                     "lost_for_ms": u32(o + 3) if lost else None,
                                     "next_probe_ms": u32(o + _BH_BOARD_OFF["next_probe_ms"]) if lost else None,
                                     "lost_count": u16(o + _BH_BOARD_OFF["lost_count"]), "recover_count": u16(o + _BH_BOARD_OFF["recover_count"])}
                    if lost:
                        out["lost"].append(label)
                # One FLAT record per channel, so it prints as one line; the
                # per-board detail is kept in `boards` (r.full(), the call log).
                lost_l = [lb for lb, b in boards.items() if b["state"] == "LOST"]
                rec_l = [lb for lb, b in boards.items() if b["state"] == "recovering"]
                out["channels"][f"CH{ch + 1}"] = {
                    "state": "DARK" if dark else "ok",
                    "boards_ok": sum(1 for b in boards.values() if b["state"] == "ok"),
                    "lost": ", ".join(lost_l) or "-", "recovering": ", ".join(rec_l) or "-",
                    "dark_for_ms": u32(3) if dark else None, "times_dark": u16(_BH_TIMES_DARK_OFF)}
                out["boards"].update(boards)
                # Boards with anything to say (lost, recovering, or a history).
                out["attention"].update({lb: b for lb, b in boards.items()
                                         if b["state"] != "ok" or b["lost_count"] or b["fail_streak"]})
                if dark:
                    out["dark"].append(f"CH{ch + 1}")
            return out
        return self._per_controller(controller, one)

    def i2c_stats(self, controller: int | None = None, channels=range(_DEFAULT_CHANNELS),
                  clear: bool = False) -> dict:
        """The RP2350's I2C bus counters per channel (console `i2cstat`).
        Read-only, no I2C: safe at any time, including during a run.

            r = ct.i2c_stats()                # everything since boot / last clear
            r = ct.i2c_stats(clear=True)      # read, then zero (a clean window)

        How to read it -- the numbers that matter:
            timeouts / recoveries / bus_clears / sda_stuck climbing
                the BUS wedged (a slave holding SDA); sda_stuck = hardware
            nak_streak growing and never resetting, 0 timeouts
                the channel's chips stopped answering (cable, power) -- the
                "dark channel" signature
            nacks alone
                normal: every probe of an empty slot is a NAK
            bad_ina_reads
                corrupted INA219 transfers discarded (C1's high-byte 0x8x)
        """
        def one(c: int) -> dict:
            rows = {}
            for ch in channels:
                raw, err = self._diag_cmd(c, "CH_GET_I2C_STATS", {"channel": int(ch), "clear": bool(clear)})
                if err or len(raw) < _I2C_STATS_BYTES:
                    return {"ok": False, "error": err or f"short CH_GET_I2C_STATS reply ({len(raw)} bytes)"}
                u32 = lambda i: _le(raw, i, 4)
                ago = lambda v: None if v == _AGO_NEVER else v
                rows[f"CH{ch + 1}"] = {
                    "timeouts": u32(3), "nacks": u32(_I2C_STATS_OFF["nacks"]), "recoveries": u32(_I2C_STATS_OFF["recoveries"]),
                    "bus_clears": u32(_I2C_STATS_OFF["bus_clears"]), "sda_stuck": u32(_I2C_STATS_OFF["sda_stuck"]), "retry_fails": u32(_I2C_STATS_OFF["retry_fails"]),
                    "nak_streak": u32(_I2C_STATS_OFF["nak_streak"]), "max_nak_streak": u32(_I2C_STATS_OFF["max_nak_streak"]),
                    "last_ok_ms_ago": ago(u32(_I2C_STATS_OFF["last_ok_ms_ago"])), "bad_ina_reads": u32(_I2C_STATS_OFF["bad_ina_reads"]),
                    "last_timeout_ms_ago": ago(u32(_I2C_STATS_OFF["last_timeout_ms_ago"])),
                    "last_timeout_addr": f"0x{raw[_I2C_STATS_OFF['last_timeout_addr']]:02X}" if u32(3) else None,
                    "bus": "hw" if raw[2] else "pio"}
            return {"ok": True, "cleared": bool(clear), "channels": rows}
        return self._per_controller(controller, one)

    def pin_report(self, controller: int | None = None) -> dict:
        """Every GPIO the RP2350 firmware uses, checked as the chip sees it
        (console `pinreport`). READ-ONLY: samples registers for ~50 ms and
        drives nothing. Refused (Busy) while a schedule is armed or running.

            r = ct.pin_report()
            print(r)                          # one line per pin, FAIL/WARN first
            r["controllers"]["1"]["fail"]     # ["SCK (gp31): driven but pad ..."]

        FAIL = a driven output whose pad reads the other level (held from
        outside -- the 2026-09-24 GP31 fault), an I2C line stuck, a pin on the
        wrong owner, pad isolation on. WARN = an interrupt line asserted the
        whole window. A static read cannot clear a pin whose driver died at the
        level it happens to be driven to: pin_probe() drives the safe ones.
        """
        def one(c: int) -> dict:
            pins, page, total = {}, 0, None
            while total is None or len(pins) < total:
                raw, err = self._diag_cmd(c, "GET_PIN_REPORT", {"page": page})
                if err or len(raw) < 4:
                    return {"ok": False, "error": err or "short PIN_REPORT reply"}
                total, count = raw[1], raw[3]
                if count == 0:
                    break
                for i in range(count):
                    o = _PIN_REPORT_HEAD_BYTES + i * _PIN_REC_BYTES
                    gpio, bits, verdict, reason = (raw[o], raw[o + _PIN_REC_OFF["bits"]],
                                                   raw[o + _PIN_REC_OFF["verdict"]], raw[o + _PIN_REC_OFF["reason"]])
                    name = self._PIN_NAMES.get(gpio, f"gp{gpio}")
                    samples, ones, edges = (raw[o + _PIN_REC_OFF["samples"]], raw[o + _PIN_REC_OFF["ones"]],
                                            raw[o + _PIN_REC_OFF["edges"]])
                    note = self._PIN_REASONS.get(reason, f"reason {reason}")
                    if reason == _PIN_REASON_INPUT:
                        note = f"input: high {ones}/{samples}, {edges} edges"
                    elif reason in _PIN_REASONS_WITH_DETAIL:
                        note += f" ({raw[o + _PIN_REC_OFF['detail_a']]}/{raw[o + _PIN_REC_OFF['detail_b']]})"
                    pins[name] = {"gpio": gpio, "verdict": self._PIN_VERDICTS.get(verdict, verdict),
                                  "owner": raw[o + 2], "oe": bits & 1, "out": (bits >> 1) & 1,
                                  "in": (bits >> 2) & 1, "note": note or None}
                page += 1
            fail = [f"{n} (gp{p['gpio']}): {p['note']}" for n, p in pins.items() if p["verdict"] == "FAIL"]
            warn = [f"{n} (gp{p['gpio']}): {p['note']}" for n, p in pins.items() if p["verdict"] == "WARN"]
            inputs = {n: p["note"] for n, p in pins.items() if p["verdict"] == "info"}
            return {"ok": not fail, "summary": f"{len(pins)} pins, {len(fail)} FAIL, {len(warn)} WARN",
                    "fail": fail, "warn": warn, "inputs": inputs,
                    "pins": pins, "_detail": ["pins"]}
        return self._per_controller(controller, one)

    def pin_probe(self, controller: int | None = None) -> dict:
        """ACTIVE test of the HV shift chain's safe pins (console `pinprobe`):
        drives SCK, MOSI, LOAD_N, CLKINH, S0-S2 high and low and times each pad
        edge, then clocks the 165 read-back chain 64 bits. Since RP2350 fw
        d34d343+ it also drives each channel's LATCH (RCLK) line 0->1->0 with
        /SRCLR held low, so only zeros can reach the 595 outputs: no grid switch
        can CLOSE, but a channel whose switch is ON is skipped (latching zeros
        would open it). A LATCH line that will not come back low freezes its
        595 -- every later OFF on that channel is lost -- and is a FAIL here
        ("latches" in the result; "latch_bad_since_boot" = failed on any latch
        since boot). It DRIVES pins, so it takes the lease and is refused while
        a schedule runs.

            with ct.lease(note="pin probe"):
                r = ct.pin_probe()
            print(r)

        Healthy: every pin rises and falls in 0-2 us. `>20000 us` = the pin
        never followed (a dead driver or a line held from outside); a slow edge
        names its load. The 165 clock-out reads whichever channel S0-S2 address
        at the time; with all grid switches off its inputs are all equal, so a
        constant stream (all 1s on the bench, 2026-09-25) is NORMAL in circuit.
        It is a real test only out of circuit. For the chain in circuit use
        read_hv_diag165() / hv_switch_test() with HV off.
        """
        def one(c: int) -> dict:
            raw, err = self._diag_cmd(c, "PIN_PROBE", {}, timeout=_PIN_PROBE_TIMEOUT_S)
            if err or len(raw) < _PIN_PROBE_HEAD_BYTES + _PIN_PROBE_PINS * _PIN_PROBE_ENTRY_BYTES:
                return {"ok": False, "error": err or "short PIN_PROBE reply"}
            bits = int.from_bytes(bytes(raw[4:_PIN_PROBE_HEAD_BYTES]), "little")
            pins = {}
            for i in range(_PIN_PROBE_PINS):
                o = _PIN_PROBE_HEAD_BYTES + i * _PIN_PROBE_ENTRY_BYTES
                gpio, flags, owner = raw[o], raw[o + 1], raw[o + 2]
                rise, fall = _le(raw, o + _PROBE_RISE_OFF, 2), _le(raw, o + _PROBE_FALL_OFF, 2)
                name = self._PIN_NAMES.get(gpio, f"gp{gpio}")
                if flags & 1:
                    pins[name] = {"gpio": gpio, "verdict": "SKIPPED", "note": f"not on SIO (owner {owner})"}
                    continue
                us = lambda v: f">{v} us" if v >= _PROBE_NO_EDGE_US else f"{v} us"
                pins[name] = {"gpio": gpio, "verdict": "OK" if flags & 2 else "FAIL",
                              "rise": us(rise), "fall": us(fall),
                              "note": None if flags & 2 else ("will not go HIGH" if rise >= _PROBE_NO_EDGE_US else
                                                               "will not go LOW (held high)" if fall >= _PROBE_NO_EDGE_US
                                                               else "slow edge")}
            chain = "".join("1" if (bits >> i) & 1 else "0" for i in range(_CHAIN_BITS))
            bad = [f"{n} (gp{p['gpio']}): {p['note']}" for n, p in pins.items() if p["verdict"] == "FAIL"]
            latches, sticky = None, None
            o = _PIN_PROBE_HEAD_BYTES + _PIN_PROBE_PINS * _PIN_PROBE_ENTRY_BYTES
            if len(raw) >= o + _LATCH_HEAD_BYTES + _CHANNELS_PER_CONTROLLER * _LATCH_ENTRY_BYTES:          # fw d34d343+: LATCH lines appended
                tested, lbad, sticky_m = raw[o], raw[o + 1], raw[o + 2]
                latches = {}
                for ch in range(_CHANNELS_PER_CONTROLLER):
                    q = o + _LATCH_HEAD_BYTES + ch * _LATCH_ENTRY_BYTES
                    rise, fall = _le(raw, q, 2), _le(raw, q + 2, 2)
                    name = f"LATCH{ch} (CH{ch + 1})"
                    if not (tested >> ch) & 1:
                        latches[name] = {"verdict": "SKIPPED", "note": "a switch is ON (or PIO owns it)"}
                        continue
                    ok = not (lbad >> ch) & 1
                    latches[name] = {"verdict": "OK" if ok else "FAIL", "rise": f"{rise} us", "fall": f"{fall} us",
                                     "note": None if ok else ("will not go HIGH" if rise >= _LATCH_NO_EDGE_US else
                                                              "will not go LOW: the 595 freezes, OFFs are lost"
                                                              if fall >= _LATCH_NO_EDGE_US else "slow edge")}
                    if not ok:
                        bad.append(f"{name}: {latches[name]['note']}")
                sticky = [f"CH{ch + 1}" for ch in range(_CHANNELS_PER_CONTROLLER) if (sticky_m >> ch) & 1]
            return {"ok": not bad, "fail": bad, "pins": pins,
                    "latches": latches, "latch_bad_since_boot": sticky,
                    "chain_165": chain, "chain_transitions": raw[3],
                    # The clock-out reads whichever channel S0-S2 address right now,
                    # and with every grid switch off all its sense inputs are equal:
                    # a CONSTANT stream is normal in circuit. It proves the clock/load
                    # reach the chips only when it moves; for a real in-circuit chain
                    # check use read_hv_diag165() / hv_switch_test() (HV off).
                    "chain_note": ("constant stream: normal in circuit (all sense inputs equal, "
                                   "switches off). Out of circuit, all 0 = MISO undriven. Real "
                                   "chain check: read_hv_diag165() / hv_switch_test()") if raw[3] == 0
                                  else "MISO moves: the clock and load reach the chips"}
        return self._per_controller(controller, one)

    # ── HV switch toggle test ─────────────────────────────────────────────────

    _HV_SETTLE_MS = ct_defaults.HV_SETTLE_MS
    """host-side settle before reading the 165 back (ct.defaults)"""
    _HV_RETRY_ATTEMPTS = 4
    """transient-only retries"""
    _HV_RETRY_DELAY_S = 0.2
    """Wait before retrying a transient HV-switch command failure. source: design
    choice. unit: s"""
    _HV_POLLPAUSE_EVERY = 8
    """re-arm the auto-expiring pause every N switches. source: design choice.
    unit: switches"""

    def _hv_cmd_transient(self, r: dict) -> bool:
        """True if this failure is worth retrying.

        A transport timeout (no status frame came back at all) or a momentarily
        busy device mailbox is transient. VERIFY_FAIL is NOT: it means the
        switch did not actuate, which is the very thing the test is looking
        for. Retrying it would turn a dead switch into a passing one.
        """
        if r.get("ok"):
            return False
        st = ((r.get("response") or {}).get("status"))
        if not st:
            return True              # no status frame => transport error
        return st == "BUSY"

    def _hv_cmd_retry(self, command: str, body: dict, controller: int) -> dict:
        saved, self.max_retries = self.max_retries, 0
        try:
            return self._hv_cmd_retry_(command, body, controller)
        finally:
            self.max_retries = saved

    def _hv_cmd_retry_(self, command: str, body: dict, controller: int) -> dict:
        for attempt in range(self._HV_RETRY_ATTEMPTS):
            # ONE layer of retry, not two. _post() already retries transients
            # with exponential backoff (3 attempts, 0.5 s then 1.0 s), and this
            # loop adds 4 more at 200 ms -- they MULTIPLY. Measured on a
            # 48-switch run: the first five operations took 11, 13, 20, 23 and
            # 8 seconds, about 76 s before the link settled and the remaining
            # 43 switches ran at 0.2-1 s each. From the GUI, which has no
            # progress at this granularity, that opening stretch is
            # indistinguishable from a hang.
            #
            # A per-bit switch read has no business waiting 20 s: nothing about
            # the answer improves, and the test's own INCONCLUSIVE verdict
            # already means "re-run this one". So the outer loop owns the
            # policy and the inner client is told not to retry at all.
            #
            # /api/power-cmd, NOT /api/cmd: the HV switch opcodes (notably
            # HV_REFRESH_FEEDBACK, which is what forces a FRESH 165 read) are
            # only routed by the power-cmd handler. /api/cmd answers
            # "unknown command" for it, and that reads as a transport error --
            # i.e. every switch would come back INCONCLUSIVE rather than the
            # test failing loudly. Measured exactly that: 8/8 inconclusive,
            # restored_off 0/8, on a bench whose switches are fine.
            r = self._post("/api/power-cmd", {"controller": int(controller),
                                              "command": command, **body}, timeout=_BACKEND_TIMEOUT_S)
            if not self._hv_cmd_transient(r):
                return r
            if attempt < self._HV_RETRY_ATTEMPTS - 1:
                time.sleep(self._HV_RETRY_DELAY_S)
        return r

    def _hv_force_read_bit(self, controller: int, channel: int, bit: int,
                           value: bool) -> int | None:
        """Drive one HV switch and read the 165 sense line back. 0/1, or None on
        a transport error (which is INCONCLUSIVE, not a failure).

        Why the host settle: the firmware's own HV_SET_BIT verify reads the 165
        the instant after latching the 595, racing the switch's physical
        settling, so a marginal switch verifies differently run to run. The
        settle cannot go in the firmware (it lives in the core-1 verify chain on
        a tight stack), so it lives here: force-write the bit (no firmware
        verify, no fault/clear), wait, force a FRESH 165 read, then fetch.
        """
        w = self._hv_cmd_retry("HV_SET_BIT",
                               {"channel": channel, "bit": bit,
                                "value": bool(value), "force": True}, controller)
        if not w.get("ok"):
            return None
        time.sleep(self._HV_SETTLE_MS / MS_PER_S)
        rf = self._hv_cmd_retry("HV_REFRESH_FEEDBACK", {"channel": channel}, controller)
        if not rf.get("ok"):
            return None
        g = self._hv_cmd_retry("HV_GET_ALL_BYTES", {}, controller)
        fb = ((g.get("response") or {}).get("decoded") or {}).get("feedback") if g.get("ok") else None
        if not fb:
            return None
        return (int(fb[channel]) >> bit) & 1

    def hv_switch_test(self, controller: int = 1,
                       channel_mask=None,          # None = all 8; or 0xFF-style
                                                    # int, or a list of channels
                       progress=None) -> dict:
        """Exercise every HV grid switch on the selected channels: force it ON,
        read the 165 sense back TWICE, then restore it OFF.

        Tests the SWITCH, not emission. **Run with the HV voltage at 0** -- this
        actuates the grid switches, and the read-back says whether the switch
        moved, which has nothing to do with whether HV is present. For the
        expander CHIP rather than the switch, use self_test().

        channel_mask: None for all 8, a bitmask (bit N = channel N, so 0b11 is
        CH1+CH2), or an explicit list like [0, 1]. Channels are 0-based here and
        labelled CH1..CH8 in the result, matching the GUI.

        ## Three outcomes, not two

        A switch that reads back inconsistently is NOT a pass and NOT a
        failure -- it is a marginal switch, and collapsing it either way loses
        the one thing worth knowing about it:

            pass          actuated on both reads AND released when restored
            dead          both reads returned 0 -- consistently did not actuate
            stuck_on      actuated, but did NOT release when driven back OFF --
                          the grid is left connected, which is worse than a
                          switch that never closes
            inconclusive  the two reads disagreed, a read never arrived, or the
                          release could not be confirmed

        Retries follow the same rule: a transport timeout or a busy mailbox is
        retried, a VERIFY_FAIL never is. Retrying the failure the test exists to
        find would turn a dead switch into a passing one.

        Returns {"ok", "pass", "results": {"CH1.1": "pass"|"dead"|
        "inconclusive", ...}, "dead": [...], "inconclusive": [...], "counts",
        "channels", "restored_off"}. Never raises.
        """
        say = progress or (lambda _msg: None)
        if channel_mask is None:
            channels = list(range(_CHANNELS_PER_CONTROLLER))
        elif isinstance(channel_mask, int):
            channels = [c for c in range(_CHANNELS_PER_CONTROLLER) if channel_mask & (1 << c)]
        else:
            channels = sorted({int(c) for c in channel_mask})
        bad = [c for c in channels if not (0 <= c < _CHANNELS_PER_CONTROLLER)]
        if bad:
            return {"ok": False, "error": f"channel(s) {bad} outside 0..7",
                    "results": {}}
        if not channels:
            return {"ok": False, "error": "channel_mask selected no channels",
                    "results": {}}

        # A disconnected controller makes every read fail, which is reported
        # honestly per switch (inconclusive) but came back ok=True overall --
        # "the test ran" for a test that could not reach the hardware. Check
        # first and say so.
        st = (self.status().get("controllers") or {}).get(str(int(controller)), {})
        if not st.get("connected"):
            return {"ok": False, "results": {},
                    "error": f"controller {controller} is not connected — no "
                             f"switch could be reached, so there is no result "
                             f"to report (not even a failing one)"}
        keys = [(c, b) for c in channels for b in range(_BOARDS_PER_CHANNEL)]
        results: dict[str, str] = {}
        restored = 0
        # The pause stops the backend's 1 Hz PING from interleaving with these
        # round trips on the single shared bridge socket. It AUTO-EXPIRES
        # (POLL_PAUSE_MAX_S), which is why it is re-armed below rather than set
        # once -- and why a crash here cannot wedge the poller.
        self._post("/api/poll-pause", {"controller": int(controller),
                                       "paused": True}, timeout=_BACKEND_PAUSE_TIMEOUT_S)
        try:
            for n, (c, b) in enumerate(keys):
                if n % self._HV_POLLPAUSE_EVERY == 0:
                    self._post("/api/poll-pause", {"controller": int(controller),
                                                   "paused": True}, timeout=_BACKEND_PAUSE_TIMEOUT_S)
                label = f"CH{c + 1}.{b + 1}"
                say(f"{label} ({n + 1}/{len(keys)})…")
                s1 = self._hv_force_read_bit(controller, c, b, True)
                s2 = self._hv_force_read_bit(controller, c, b, True)
                # Restore OFF, and CHECK IT LANDED. This used to count a
                # restore as successful whenever the READ succeeded, ignoring
                # what it read -- so a switch that actuates ON reliably but will
                # not release read back 1, counted as restored, and scored a
                # clean pass. That is the more dangerous failure of the two: the
                # grid is left connected. The GUI showed it as a tick beside the
                # tile's own desired/feedback mismatch marker.
                off = self._hv_force_read_bit(controller, c, b, False)
                if off == 0:
                    restored += 1
                if s1 is None or s2 is None:
                    results[label] = "inconclusive"
                elif s1 == 1 and s2 == 1:
                    # It actuated. Whether it RELEASED is a separate question,
                    # and a switch that will not release is not a pass.
                    if off == 0:
                        results[label] = "pass"
                    elif off == 1:
                        results[label] = "stuck_on"
                    else:
                        results[label] = "inconclusive"
                elif s1 == 0 and s2 == 0:
                    results[label] = "dead"
                else:
                    results[label] = "inconclusive"
        finally:
            # Always resume, including on exception: leaving the PING paused
            # would make the controller look unreachable afterwards.
            self._post("/api/poll-pause", {"controller": int(controller),
                                           "paused": False}, timeout=_BACKEND_PAUSE_TIMEOUT_S)

        counts: dict[str, int] = {}
        for v in results.values():
            counts[v] = counts.get(v, 0) + 1
        dead = sorted(k for k, v in results.items() if v == "dead")
        inconc = sorted(k for k, v in results.items() if v == "inconclusive")
        stuck = sorted(k for k, v in results.items() if v == "stuck_on")
        return {"ok": True, "pass": not dead and not inconc and not stuck,
                "results": results, "stuck_on": stuck,
                "dead": dead, "inconclusive": inconc, "counts": counts,
                "channels": [c + 1 for c in channels],
                # Switches whose restore-to-OFF was confirmed. Short of the
                # total means one may still be ON -- worth seeing, not hiding.
                "restored_off": f"{restored}/{len(keys)}",
                # One line per switch is 48 lines of "pass": kept in the dict
                # and r.full(), left out of the print (dead / stuck_on /
                # inconclusive above name every switch that matters).
                "_detail": ["results"]}

    # ── Test & measurement flows ──────────────────────────────────────────────
    # Ports of the GUI's "Calibration & Test" tab, so a flow can be run from a
    # script instead of a browser tab that has to stay open. Same thresholds,
    # same order of operations, same numbers -- see each method for where it
    # deliberately differs.
    #
    # Only the two flows that need nothing but the INA219 are here. The other
    # four (emission short scan, focus leak scan, emission current, emission
    # calibration) all need the DS3502s and the ADS1115 to set and read an HV
    # operating point, which the lab board does not have fitted -- they can be
    # written, but not verified, on this bench, so they are not yet written.

    def read_board_faults(self, filaments=None) -> dict:
        """Per-filament TPS55289 fault / HV-overcurrent flags, keyed by
        USER_INDEX. Returns {} on failure (never raises).

        Each flag is True, False, or **None**. None means the firmware marked
        that field's read as invalid (its `*_valid` twin is clear -- a missing
        or faulty chip, or a board built without it), so the flag is UNKNOWN,
        not "no fault". The GUI's test 1 reads the raw `tps_fault` bit without
        consulting its validity twin, which silently turns every unreadable
        board into a passing one; this is that same data with the hole left
        visible.

        Returns {user_index: {"tps_fault", "hv_overcurrent", "present",
        "controller", "channel", "position"}}.
        """
        want = self._want_filaments(filaments)
        mapping = self.get_mapping().get("mapping") or {}
        site_to_user: dict[tuple, int] = {}
        for row in mapping.get("filaments") or []:
            fid = row.get("filament")
            if fid is None or row.get("slot") is None or row.get("controller") is None:
                continue
            site_to_user[(row["controller"] + 1, row["channel"], row["position"])] = \
                self._user_index_of(fid)
        out: dict[int, dict] = {}
        for cid in sorted({site[0] for site in site_to_user}):
            r = self._get(f"/api/board-snapshot?controller={cid}", timeout=_BACKEND_SNAPSHOT_TIMEOUT_S)
            if not r.get("ok"):
                continue
            for b in r.get("boards") or []:
                user_index = site_to_user.get((cid, b.get("channel"), b.get("mux_port")))
                if user_index is None:
                    continue
                out[user_index] = {
                    "index": user_index, "controller": cid,
                    "channel": b.get("channel"), "position": b.get("mux_port"),
                    "present": bool(b.get("present")),
                    "tps_fault": (bool(b.get("tps_fault"))
                                  if b.get("tps_fault_valid") else None),
                    "hv_overcurrent": (bool(b.get("hv_overcurrent"))
                                       if b.get("hv_overcurrent_valid") else None),
                }
        if want is not None:
            keep = set(want)
            out = {k: v for k, v in out.items() if k in keep}
        return out

    def _thermal_history_raw(self) -> dict:
        """The raw /api/thermal-history response, so callers can tell an EMPTY
        history (nothing commanded yet) apart from an ABSENT one (a backend too
        old to have the endpoint). Both leave thermal_history() returning {},
        and only one of them is fixed by waiting."""
        return self._get("/api/thermal-history", timeout=_BACKEND_TIMEOUT_S)

    def thermal_history(self, filaments=None) -> dict:
        """How long each filament has been de-energised, keyed by USER_INDEX.

        A filament that was just run is still hot, and hot tungsten reads a
        substantially higher resistance than cold tungsten — so "resistance"
        without a thermal precondition is not a repeatable number. This is the
        precondition, read from the backend (which outlives any one script and
        therefore remembers what the previous script left hot).

        Returns {user_index: {"state", "energising", "since_command_s",
        "cold_for_s"}}. `cold_for_s` is None while the filament is still
        energised. A filament MISSING from the result is unknown, not cold —
        the backend only knows what it commanded, so a fresh backend or a
        controller reconnect erases the history. Do not substitute 0 or
        infinity for a missing entry; treat it as "must cool it yourself".
        """
        want = self._want_filaments(filaments)
        r = self._thermal_history_raw()
        out = {}
        for fid_s, row in (r.get("filaments") or {}).items():
            user_index = self._user_index_of(int(fid_s))
            out[user_index] = {**row, "index": user_index}
        if want is not None:
            keep = set(want)
            out = {k: v for k, v in out.items() if k in keep}
        return out

    def cool_down(self, filaments=None, *, cool_s: float,
                  poll_s: float = 2.0, progress=None) -> dict:
        """De-energise `filaments` and wait until every one of them has been off
        for at least `cool_s` seconds. Returns once the precondition holds.

        Credits time already served: a filament the backend says has been at
        STOP for 300 s does not get another wait. Only filaments that are
        actually energised (or whose history is unknown) are commanded to STOP,
        precisely so that a filament already cooling does not have its clock
        reset by a redundant STOP.

        There is no default for `cool_s` anywhere in this client and there
        should not be: the right value is the thermal time constant of the real
        filament assembly in its vacuum envelope, which is a property of the
        production rig and cannot be inferred from the bench's dummy loads.
        Measure it once on the real hardware (sweep_filament_impedance()'s
        `hysteresis` output is the instrument for that) and pass that.

        Returns {"ok", "waited_s", "already_cold_s", "stopped": [...],
        "unknown": [...]}.
        """
        say = progress or (lambda _msg: None)
        # A negative cool_s is almost always a computed value that came out
        # wrong (a subtraction of timestamps, say). Treating it as "no wait"
        # silently grants the precondition this call exists to establish.
        if float(cool_s) < 0:
            return {"ok": False, "waited_s": 0.0, "already_cold_s": None,
                    "stopped": [], "unknown": [],
                    "error": f"cool_s={cool_s} is negative; nothing was cooled. "
                             f"A negative wait is not zero wait — it is a number "
                             f"that was computed wrong."}
        targets = self._live_user_indices(filaments)
        if not targets:
            return {"ok": True, "waited_s": 0.0, "already_cold_s": None,
                    "stopped": [], "unknown": []}
        hist = self.thermal_history(targets)
        unknown = [f for f in targets if f not in hist]
        hot = [f for f in targets if (hist.get(f) or {}).get("energising")]
        to_stop = sorted(set(hot) | set(unknown))
        if to_stop:
            say(f"STOP on {len(to_stop)} filament(s) before cooling…")
            self.stop_all(to_stop)
        hist = self.thermal_history(targets)
        # The weakest link sets the wait: one filament that was just running
        # makes the whole batch's measurement warm, not just its own row.
        served = [float((hist.get(f) or {}).get("cold_for_s") or 0.0)
                  for f in targets]
        already = min(served) if served else 0.0
        wait = max(0.0, float(cool_s) - already)
        if wait > 0:
            say(f"cooling {wait:.0f} s (already off {already:.0f} s)…")
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
        return {"ok": True, "waited_s": wait, "already_cold_s": already,
                "stopped": to_stop, "unknown": unknown}

    def _thermal_precondition(self, targets, cool_s, say) -> dict:
        """Shared preamble for the measurement flows: optionally establish, and
        always REPORT, the cold-start precondition. Never silently asserts the
        filament was cold."""
        if cool_s is not None:
            cooled = self.cool_down(targets, cool_s=cool_s, progress=say)
        else:
            cooled = None
        raw = self._thermal_history_raw()
        hist = self.thermal_history(targets)
        known = [float(hist[f]["cold_for_s"]) for f in targets
                 if f in hist and hist[f].get("cold_for_s") is not None]
        unknown = [f for f in targets if f not in hist
                   or hist[f].get("cold_for_s") is None]
        coldest = min(known) if known else None
        if not raw.get("ok"):
            # No endpoint (older backend) or the call failed. Report it as what
            # it is -- the precondition is UNVERIFIABLE, which is not the same
            # as unmet, and must not read as met either.
            return {"required_s": cool_s, "coldest_off_s": None,
                    "unknown_history": list(targets), "met": None,
                    # Truncated: a 404's body is a full HTML error page, and an
                    # unabridged one buries every other line of the report.
                    "note": f"thermal history unavailable: "
                            f"{str(raw.get('error') or 'backend did not answer')[:_CLIP_LONG_CHARS]}",
                    "cool_down": cooled}
        if cool_s is None:
            note = ("no cool_s requested — R is whatever temperature these "
                    "filaments happen to be at")
            met = None
        elif unknown:
            note = (f"{len(unknown)} filament(s) have no usable cooling history; "
                    f"cannot confirm the cold start")
            met = None
        else:
            met = coldest is not None and coldest >= float(cool_s)
            note = (f"off for at least {coldest:.0f} s" if met else
                    f"only {coldest:.0f} s off, wanted {float(cool_s):.0f} s")
        return {"required_s": cool_s, "coldest_off_s": coldest,
                "unknown_history": unknown, "met": met, "note": note,
                "cool_down": cooled}

    def measure_filament_resistance(self, filaments=None, *,
                                    settle_s: float | None = None,
                                    short_ohm: float | None = None,
                                    open_ma: float | None = None,
                                    cool_s: float | None = None,
                                    progress=None) -> dict:
        """TEST 1 -- filament resistance at the 0.8 V STANDBY floor.

        Drives every live filament (or just `filaments`) to STANDBY, holds for
        `settle_s`, then takes ONE live INA219 V+I pair per board and reports
        R = V/I with a short/open verdict. Cheap and quick -- this is the
        go/no-go screen you run before anything else; sweep_filament_impedance()
        is the careful version.

        STANDBY is genuinely energised (the firmware's 0.8 V floor, ~0.9 A into
        a real filament), so the whole flow runs inside energised() and every
        touched filament is STOPped on the way out -- including on exception or
        Ctrl-C.

        A per-filament STANDBY failure does NOT abort the run: those filaments
        are reported as `standby_fail` and the rest are still measured. Only a
        STANDBY that applied to nothing at all aborts.

        ## This R is NOT a cold resistance

        It is R at the filament's temperature after `settle_s` at the 0.8 V
        floor, and 0.8 V into a real filament is ~0.7 W, so the filament is
        heating for the whole settle. Run this twice back to back and the
        second run reads higher. That is fine for what this test is -- a
        short/open screen, where the thresholds are orders of magnitude away
        from the drift -- but the number must not be recorded as a filament's
        cold resistance, and two runs' numbers are only comparable if both
        started from the same temperature. For a cold resistance, use
        sweep_filament_impedance(), which extrapolates to zero power.

        `cool_s`: de-energise and wait this long before measuring, so runs
        start from a comparable temperature; None (default) skips the wait. The
        thermal state is REPORTED either way, under "thermal" -- there is no
        invented default here, because the right value is a property of the
        real filament assembly. See cool_down().

        settle_s/short_ohm/open_ma default to the GUI's own box values
        (_T1_SETTLE_S / _T1_SHORT_OHM / _T1_OPEN_MA).
        progress: optional callable(str) for a live line; None = silent.

        Returns {"ok", "pass", "results": {user_index: {...}}, "counts",
        "flagged", "thresholds", "thermal"}. Per filament: "R_ohm" (None when
        no current flowed -- an absent measurement, not a fabricated 0 or
        infinity), "bus_mV", "current_mA", "tps_fault", "verdict"
        ("ok"/"short"/"open"/"standby_fail"), "reason".
        """
        settle_s = self._T1_SETTLE_S if settle_s is None else float(settle_s)
        short_ohm = self._T1_SHORT_OHM if short_ohm is None else float(short_ohm)
        open_ma = self._T1_OPEN_MA if open_ma is None else float(open_ma)
        say = progress or (lambda _msg: None)
        thresholds = {"settle_s": settle_s, "short_ohm": short_ohm, "open_ma": open_ma}

        targets = self._live_user_indices(filaments)
        if not targets:
            return {"ok": False, "error": "no live filaments to measure",
                    "results": {}, "thresholds": thresholds}

        thermal = self._thermal_precondition(targets, cool_s, say)
        with self.energised(*targets):
            say(f"STANDBY on {len(targets)} filament(s)…")
            prep = self.standby_all(targets)
            failed = {int(f) for f in (prep.get("failed") or [])}
            applied = int(prep.get("applied") or 0)
            if applied == 0:
                return {"ok": False,
                        "error": prep.get("error") or "STANDBY applied to nothing",
                        "prep": prep, "results": {}, "thresholds": thresholds,
                        "thermal": thermal}
            say(f"settling {settle_s:.1f} s at STANDBY…")
            time.sleep(settle_s)
            say("reading INA219 V/I…")
            vi = self.read_filament_vi_live(targets)
            faults = self.read_board_faults(targets)

        results: dict[int, dict] = {}
        for f in targets:
            entry = vi.get(f) or {}
            fault = (faults.get(f) or {}).get("tps_fault")
            row = {"index": f, "bus_mV": entry.get("bus_mV"),
                   "current_mA": entry.get("current_mA"),
                   "present": bool(entry.get("present")),
                   "tps_fault": fault, "R_ohm": None,
                   "verdict": None, "reason": None}
            if f in failed:
                row["verdict"], row["reason"] = "standby_fail", "STANDBY was refused"
                results[f] = row
                continue
            if not row["present"]:
                row["verdict"], row["reason"] = "absent", "board not present"
                results[f] = row
                continue
            m_a, m_v = row["current_mA"], row["bus_mV"]
            if m_a is None or m_v is None:
                # The live read fell back to cache (a schedule is firing) or the
                # board answered nothing. No pair, no resistance -- do not
                # divide a real voltage by a missing current.
                row["verdict"], row["reason"] = "no_reading", "no live V/I pair"
                results[f] = row
                continue
            # R is left None rather than infinity when no current flows: the
            # verdict already says "open", and an infinity here would not
            # survive a round trip through JSON.
            if m_a > 0:
                row["R_ohm"] = (m_v / _MV_PER_V) / (m_a / _MA_PER_A)
            if fault:
                row["verdict"], row["reason"] = "short", "TPS55289 fault flag set"
            elif row["R_ohm"] is not None and row["R_ohm"] < short_ohm:
                row["verdict"] = "short"
                row["reason"] = f"R {row['R_ohm']:.3f} Ω < {short_ohm} Ω"
            elif m_a < open_ma:
                row["verdict"] = "open"
                row["reason"] = f"{m_a:.0f} mA < {open_ma} mA at {m_v:.0f} mV"
            else:
                row["verdict"] = "ok"
            if fault is None and row["verdict"] == "ok":
                # Passed on R alone; the fault bit could not be read, so say so
                # rather than letting the pass imply it was checked.
                row["reason"] = "TPS fault flag unreadable — verdict from R only"
            results[f] = row

        counts: dict[str, int] = {}
        for row in results.values():
            counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
        flagged = [f"F{row['index']}: {row['verdict'].upper()} ({row['reason']})"
                   for row in results.values()
                   if row["verdict"] not in ("ok", "absent")]
        return {"ok": True, "pass": not flagged, "results": results,
                "counts": counts, "flagged": flagged, "thresholds": thresholds,
                "thermal": thermal,
                "dead_skipped": prep.get("dead_skipped") or []}

    @staticmethod
    def fit_cold_resistance(curve) -> dict:
        """Least-squares fit of a filament V-I curve to V = a·I³ + R₀·I, i.e.
        R(I) = a·I² + R₀ -- so R₀ is the cold (zero-current) resistance and `a`
        is the self-heating coefficient.

        curve: [{"v": volts, "i": amps}, ...]; points with a missing v or i are
        skipped.

        ALWAYS returns a dict -- never a bare number and never None:

            {"R0_ohm": float|None, "a": float|None, "points": int,
             "collinearity": float|None, "r0_pinned": bool,
             "rms_residual_frac": float|None, "reason": str|None}

        `R0_ohm` is None whenever the fit could not resolve it, and `reason`
        says which of the four ways it failed. Nothing here ever reports an
        unresolved R₀ as 0 Ω, because downstream that number is compared
        against a short threshold and a fabricated zero reads as a dead short.

        ## Where this deliberately differs from the GUI's fitR0()

        The maths is identical (verified bit-for-bit against the original JS
        across eight curves, including its R₀ < 0 branch). Two of its outputs
        are not carried over, because both are unresolved fits wearing a
        number:

        1. **Singular normal equations** (every point at the same current --
           what an empty board pinned at the voltage floor produces). fitR0()
           returns `{R0: 0, a: 0}`. Here: R₀ None, reason "same current".
        2. **Ill-conditioned fit.** Over a narrow current range I and I³ are
           nearly the same shape, so the split between R₀ and `a` is not
           identifiable and R₀ lands anywhere -- usually negative, which then
           trips fitR0()'s R₀ < 0 branch and pins it to exactly 0. Measured on
           this bench: a load holding 0.99-1.11 A across an 0.88-1.46 V sweep,
           R = 0.89-1.31 Ω throughout, was fitted as R₀ = 0 Ω and would have
           been reported SHORT. `collinearity` (= Σi⁴² / Σi⁶·Σi², in [0,1],
           1 = indistinguishable) was 0.9916 there against 0.85 for sweeps that
           fit properly, so _T6_MAX_COLLINEARITY sits between them.

        A pinned R₀ = 0 from the surviving R₀ < 0 branch is kept, since it is
        the GUI's documented behaviour, but it is flagged `r0_pinned` so the
        caller can refuse to call it a short.
        """
        pts = [p for p in (curve or [])
               if p.get("i") is not None and p.get("v") is not None]
        out = {"R0_ohm": None, "a": None, "points": len(pts),
               "collinearity": None, "r0_pinned": False,
               "rms_residual_frac": None, "reason": None}
        if len(pts) < DiagnosticsMixin._T6_MIN_FIT_POINTS:
            out["reason"] = (f"only {len(pts)} usable point(s), need "
                             f"{DiagnosticsMixin._T6_MIN_FIT_POINTS}")
            return out
        s_i6 = s_i4 = s_i2 = s_i3_v = s_iv = 0.0
        for p in pts:
            i = float(p["i"]); v = float(p["v"])
            i2 = i * i; i3 = i2 * i
            s_i6 += i3 * i3; s_i4 += i2 * i2; s_i2 += i2
            s_i3_v += i3 * v; s_iv += i * v
        det = s_i6 * s_i2 - s_i4 * s_i4
        if not det or not (s_i6 * s_i2):
            out["collinearity"] = 1.0
            out["reason"] = "every point at the same current — R₀ not resolvable"
            return out
        # Cauchy-Schwarz bounds this at 1; it reaches 1 exactly when I and I³
        # are proportional over the sampled currents, i.e. when the sweep never
        # moved the current.
        out["collinearity"] = s_i4 * s_i4 / (s_i6 * s_i2)
        if out["collinearity"] >= DiagnosticsMixin._T6_MAX_COLLINEARITY:
            currents = [float(p["i"]) for p in pts]
            span = (max(currents) - min(currents)) / max(currents) * _PCT
            out["reason"] = (f"current moved only {span:.0f}% over the sweep "
                             f"(collinearity {out['collinearity']:.4f} ≥ "
                             f"{DiagnosticsMixin._T6_MAX_COLLINEARITY}) — R₀ and the I² "
                             f"term are not separable")
            return out
        a = (s_i3_v * s_i2 - s_i4 * s_iv) / det
        r0 = (s_i6 * s_iv - s_i4 * s_i3_v) / det
        if r0 < 0:
            r0 = 0.0
            a = (s_i3_v / s_i6) if s_i6 else 0.0
            out["r0_pinned"] = True
            out["reason"] = "fitted R₀ was negative — pinned to 0, not measured"
        out["R0_ohm"], out["a"] = r0, a
        # How well the model actually describes this load, as an RMS residual
        # relative to V. Reported, NOT gated on: a threshold would need a
        # population of real filaments to calibrate, and there isn't one on this
        # bench. It exists because R₀ alone looks equally authoritative whether
        # the curve is a tungsten filament or something the a·I²+R₀ form does
        # not fit at all -- the bench's current-limited dummy load fits to 22%
        # and still yields a tidy-looking R₀.
        ss = 0.0
        for p in pts:
            i = float(p["i"]); v = float(p["v"])
            ss += ((a * i * i * i + r0 * i) - v) ** 2 / (v * v) if v else 0.0
        out["rms_residual_frac"] = (ss / len(pts)) ** 0.5
        return out

    def sweep_filament_impedance(self, filaments=None, *,
                                 start_mv: int | None = None,
                                 end_mv: int | None = None,
                                 step_mv: int | None = None,
                                 dwell_s: float | None = None,
                                 short_ohm: float | None = None,
                                 cool_s: float | None = None,
                                 hysteresis_tol: float | None = None,
                                 save: bool = True,
                                 progress=None) -> dict:
        """TEST 6 -- per-filament impedance sweep, fitted to a cold resistance.

        For each live filament in turn: hold VOLTAGE mode at start_mv, dwell,
        read the INA219, step up by step_mv, repeat to end_mv, STOP, then fit
        the collected V-I curve with fit_cold_resistance(). One filament is
        energised at a time, and it is STOPped before the next one starts.

        SLOW -- one filament's sweep is roughly
        `dwell_s * (1 + (end_mv - start_mv) // step_mv)` seconds, so all 96 at
        the defaults is well over an hour. Pass `filaments` to sweep a subset.

        Unlike measure_filament_resistance(), which divides one V by one I at a
        single operating point, this fits a whole curve, so it separates the
        cold resistance R₀ from the self-heating term -- the number you want
        when comparing filaments to each other.

        ## R₀ is a cold resistance only if the filament was actually cold

        R₀ is the fit's extrapolation to zero dissipated power, so it equals the
        room-temperature resistance only when the sweep both STARTS at ambient
        and stays in thermal equilibrium throughout. A filament that ran
        recently is still hot and reads high; one swept faster than it can shed
        heat climbs during the sweep. Neither shows up in the fit -- both just
        move R₀, and the GUI's version reports the result as a cold resistance
        either way.

        Two independent guards, because they fail differently:

        - `cool_s` (default None = no wait): de-energise and wait this long
          before sweeping, crediting time already served. Establishes the start
          condition. Reported under "thermal".
        - The **return point** (always taken): after the last step the sweep
          goes back to `start_mv`, re-measures, and compares R with the opening
          point. This TESTS equilibrium instead of assuming it, and needs no
          knowledge of the filament's thermal constant. Drift beyond
          `hysteresis_tol` (default _T6_HYSTERESIS_TOL) marks R₀ not-cold.

        Per filament, `r0_is_cold` is True / False / None (unverified), with
        `cold_note` saying why, and the run-level `r0_not_cold` lists every
        filament whose R₀ fitted but is not a cold resistance. A not-cold R₀ is
        still returned -- it is a real measurement at an unknown temperature --
        but it is never silently labelled as cold.

        start_mv is clamped up to the firmware's 0.8 V floor: below it the
        regulator does not start at all, so a lower request would silently
        collect points that are all the same voltage.

        save=True writes the curves and fits to the backend's calibration
        directory as `impedance_sweep_<timestamp>.json` + `.csv`.
        progress: optional callable(str); None = silent.

        Returns {"ok", "results": {user_index: {"R0_ohm", "a", "verdict",
        "curve": [{"v","i","mv_set"}], "points"}}, "params", "counts",
        "flagged", "saved"}. A filament whose curve could not be fitted gets
        "R0_ohm": None and verdict "no_fit" -- never a placeholder number.
        """
        start_mv = self._T6_START_MV if start_mv is None else int(start_mv)
        end_mv = self._T6_END_MV if end_mv is None else int(end_mv)
        step_mv = self._T6_STEP_MV if step_mv is None else int(step_mv)
        dwell_s = self._T6_DWELL_S if dwell_s is None else float(dwell_s)
        short_ohm = self._T6_SHORT_OHM if short_ohm is None else float(short_ohm)
        hysteresis_tol = (self._T6_HYSTERESIS_TOL if hysteresis_tol is None
                          else float(hysteresis_tol))
        say = progress or (lambda _msg: None)

        start_mv = max(self._T6_START_MV, start_mv)
        if step_mv <= 0:
            return {"ok": False, "error": f"step_mv={step_mv} must be positive",
                    "results": {}}
        if end_mv < start_mv:
            return {"ok": False,
                    "error": f"end_mv={end_mv} is below start_mv={start_mv}",
                    "results": {}}
        steps = list(range(start_mv, end_mv + 1, step_mv))
        params = {"start_mv": start_mv, "end_mv": end_mv, "step_mv": step_mv,
                  "dwell_s": dwell_s, "short_ohm": short_ohm,
                  "cool_s": cool_s, "hysteresis_tol": hysteresis_tol,
                  "steps_per_filament": len(steps)}

        targets = self._live_user_indices(filaments)
        if not targets:
            return {"ok": False, "error": "no live filaments to sweep",
                    "results": {}, "params": params}

        thermal = self._thermal_precondition(targets, cool_s, say)
        results: dict[int, dict] = {}
        # One energised() around the whole run, not one per filament: if the
        # loop dies partway through, the filament being swept AND any earlier
        # one whose STOP did not land both still get stopped.
        with self.energised(*targets):
            for n, f in enumerate(targets, 1):
                curve = []
                for mv in steps:
                    say(f"F{f} ({n}/{len(targets)}) @ {mv} mV…")
                    r = self.voltage_one(f, mv)
                    if not r.get("ok"):
                        curve.append({"mv_set": mv, "v": None, "i": None,
                                      "error": r.get("error") or "set failed"})
                        continue
                    time.sleep(dwell_s)
                    entry = self.read_filament_vi_live([f]).get(f) or {}
                    m_a, m_v = entry.get("current_mA"), entry.get("bus_mV")
                    if entry.get("present") and m_a is not None and m_v is not None and m_a > 0:
                        curve.append({"mv_set": mv, "v": m_v / _MV_PER_V, "i": m_a / _MA_PER_A})
                    else:
                        # Kept in the curve with v/i None so the record shows the
                        # step was attempted; fit_cold_resistance() skips it.
                        curve.append({"mv_set": mv, "v": None, "i": None})
                # Return to the FIRST voltage and re-measure. If the filament is
                # at the same temperature as when the sweep opened, this reads
                # the same R; if the sweep heated it faster than it could shed
                # the heat, it reads higher, and by how much. This is the only
                # thing here that TESTS the fit's premise rather than assuming
                # it -- and unlike a cool-down time, it needs no prior knowledge
                # of the filament's thermal constant, so it works on any rig.
                hysteresis = None
                first = next((p for p in curve if p.get("i")), None)
                if first is not None:
                    say(f"F{f}: return to {steps[0]} mV for the hysteresis check…")
                    rr = self.voltage_one(f, steps[0])
                    if rr.get("ok"):
                        time.sleep(dwell_s)
                        e = self.read_filament_vi_live([f]).get(f) or {}
                        m_a, m_v = e.get("current_mA"), e.get("bus_mV")
                        if e.get("present") and m_a and m_v and m_a > 0:
                            r_open = first["v"] / first["i"]
                            r_back = (m_v / _MV_PER_V) / (m_a / _MA_PER_A)
                            hysteresis = {
                                "mv_set": steps[0], "v": m_v / _MV_PER_V,
                                "i": m_a / _MA_PER_A,
                                "r_open_ohm": r_open, "r_return_ohm": r_back,
                                # Positive = came back hotter than it started.
                                "drift_frac": (r_back - r_open) / r_open if r_open else None,
                            }
                self.stop_one(f)
                fit = self.fit_cold_resistance(curve)
                row = {"index": f, "curve": curve, "points": fit["points"],
                       "hysteresis": hysteresis,
                       "R0_ohm": fit["R0_ohm"], "a": fit["a"],
                       "collinearity": fit["collinearity"],
                       "r0_pinned": fit["r0_pinned"],
                       "rms_residual_frac": fit["rms_residual_frac"],
                       "verdict": "no_fit", "reason": fit["reason"]}
                if fit["R0_ohm"] is None:
                    pass                    # reason already explains which way
                elif fit["r0_pinned"]:
                    # R₀ = 0 here means "the fit wanted a negative one", not a
                    # measured 0 Ω. Calling that SHORT is the false alarm this
                    # whole path exists to avoid.
                    row["verdict"] = "no_fit"
                elif fit["R0_ohm"] < short_ohm:
                    row["verdict"] = "short"
                    row["reason"] = f"R₀ {fit['R0_ohm']:.4f} Ω < {short_ohm} Ω"
                else:
                    row["verdict"], row["reason"] = "ok", None
                # Whether the R0 that came out is a COLD resistance is a
                # separate question from whether the fit converged, and is
                # tracked separately so neither can stand in for the other.
                drift = (hysteresis or {}).get("drift_frac")
                if row["R0_ohm"] is None:
                    row["r0_is_cold"] = None
                elif drift is None:
                    row["r0_is_cold"] = None
                    row["cold_note"] = "no return point — cold start unverified"
                elif abs(drift) > hysteresis_tol:
                    row["r0_is_cold"] = False
                    row["cold_note"] = (
                        f"R at {steps[0]} mV drifted {drift * _PCT:+.1f}% over the "
                        f"sweep (tol ±{hysteresis_tol * _PCT:.0f}%) — the filament "
                        f"did not stay at one temperature, so R₀ is not a cold "
                        f"resistance")
                elif thermal["met"] is False:
                    row["r0_is_cold"] = False
                    row["cold_note"] = f"warm start: {thermal['note']}"
                elif thermal["met"] is None:
                    row["r0_is_cold"] = None
                    row["cold_note"] = f"cold start unconfirmed: {thermal['note']}"
                else:
                    row["r0_is_cold"] = True
                    row["cold_note"] = None
                results[f] = row
                say(f"F{f}: " + (f"R₀ = {row['R0_ohm']:.4f} Ω"
                                 if row["R0_ohm"] is not None else "no fit"))

        counts: dict[str, int] = {}
        for row in results.values():
            counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
        flagged = [f"F{row['index']}: {row['verdict'].upper()} ({row['reason']})"
                   for row in results.values() if row["verdict"] != "ok"]
        not_cold = [row["index"] for row in results.values()
                    if row.get("R0_ohm") is not None and row.get("r0_is_cold") is not True]
        out = {"ok": True, "pass": not flagged, "results": results,
               "params": params, "counts": counts, "flagged": flagged,
               "thermal": thermal, "r0_not_cold": sorted(not_cold),
               "saved": None}
        if save:
            out["saved"] = self.save_calibration("impedance_sweep", {
                "params": params,
                "curves": {str(k): v["curve"] for k, v in results.items()},
                "r0": {str(k): v["R0_ohm"] for k, v in results.items()},
                "a": {str(k): v["a"] for k, v in results.items()},
                # Saved alongside R0 on purpose: a stored cold resistance with
                # no record of whether the filament was cold is not a
                # calibration, it is a number.
                "r0_is_cold": {str(k): v.get("r0_is_cold") for k, v in results.items()},
                "hysteresis": {str(k): v.get("hysteresis") for k, v in results.items()},
                "thermal": thermal,
            })
        return out

    def save_calibration(self, name: str, data: dict) -> dict:
        """Write a calibration/measurement record to the backend's host disk as
        `<name>_<timestamp>.json` plus a flat `.csv` of `data["curves"]`.

        The file lands next to backend.py (its `calibration/` directory), NOT
        next to the calling script -- the backend is what owns the disk here.
        `name` is sanitised by the backend to [A-Za-z0-9._-].

        Returns {"ok", "json": path, "csv": path, "filaments"}; never raises.
        """
        return self._post("/api/calibration/save",
                          {"name": str(name), "data": data}, timeout=_SAVE_TIMEOUT_S)
