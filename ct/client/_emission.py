"""CTClient: emission vs heating, pedestal, temperature/work function.

One part of the client class, split out of one 9900-line file by section:
    emission vs heating current
    the emission pedestal
    temperature from resistance, work function from emission

It is a mixin: CTClient in _client.py inherits it, and every name the methods
use comes from _base (star-imported, underscore names included -- see
_base.__all__) or, for CTClient itself, is bound in by _client.py.
"""
from ._base import *  # noqa: F401,F403
from ct.fit import fit_line  # noqa: E402
from ct import power_state  # noqa: E402
from ct.failures import note_failure  # noqa: E402

# ---- named numbers (every one: meaning, source, unit) ----------------------

from ct.units import MS_PER_S as _MS_PER_S  # noqa: E402  (one definition)
"""Unit conversion.
source: SI. unit: ms per s"""

from ct.units import US_PER_MS as _US_PER_MS  # noqa: E402  (one definition)
"""Unit conversion.
source: SI. unit: us per ms"""

from ct.units import MA_PER_A as _MA_PER_A  # noqa: E402  (one definition)
"""Unit conversion.
source: SI. unit: mA per A"""

_PERCENT_PER_FRAC = 100
"""Unit conversion for fractions shown as percentages.
source: definition. unit: percent per unit fraction"""

_EPS = 1e-9
"""Guard against dividing by zero when a maximum can be 0.
source: design choice. unit: same as the guarded quantity (mA)"""

from ._schedule import DEFAULT_WIDTH_US as _DEFAULT_WIDTH_US  # noqa: E402  (one definition)
"""Default detector-pulse width of every emission sweep, ramp and calibration.
source: design choice (the daily firing width, see firing-real-usage). unit: us"""

_SHOT_MAX_ON_MS = 40
"""max_on_ms handed to fire_single_pulse: the firmware's cap on one switch
closure for these test trains.
source: design choice. unit: ms"""

_EVH_START_MA = 2500
"""emission_vs_heating: first ACTIVE point, where firing starts.
source: design choice. unit: mA"""

_EVH_MAX_MA = 2800
"""emission_vs_heating: last ACTIVE point, never exceeded.
source: design choice. unit: mA"""

_EVH_STEP_MA = 100
"""emission_vs_heating: spacing between heating points.
source: design choice. unit: mA"""

_EVH_IDLE_MA = 1500
"""emission_vs_heating: the IDLE rung of the ladder (pre-heat).
source: design choice. unit: mA"""

_EVH_SETTLE_S = 0.3
"""emission_vs_heating: extra dwell after the CC loop says settled.
source: design choice. unit: s"""

_HEAT_SETTLE_TIMEOUT_S = 40.0
"""How long to wait for an IDLE/ACTIVE heating current to arrive and hold.
source: design choice. unit: s"""

_ACTIVE_SETTLE_TIMEOUT_S = 30.0
"""emission_vs_heating: how long to wait for each ACTIVE point to settle.
source: design choice. unit: s"""

_CAL_START_MA = 1800
"""emission_calibration: ACTIVE current held until stable before the ramp.
source: design choice. unit: mA"""

_CAL_END_MA = 2500
"""emission_calibration: ACTIVE end current, commanded in one go.
source: design choice. unit: mA"""

_CAL_PULSES = 40
"""emission_calibration: pulses in the train fired through the ramp.
source: design choice. unit: pulses"""

_CAL_EMISSION_V = 200.0
"""emission_calibration: emission-grid setpoint magnitude.
source: design choice. unit: V"""

_CAL_LIMIT_MA = 55.0
"""emission_calibration: emission current limit.
source: design choice. unit: mA"""

_CAL_IDLE_MA = 1200
"""emission_calibration: IDLE rung below ACTIVE, where all filaments end
(the same value as ct.defaults.IDLE_MA's default).
source: design choice. unit: mA"""

_CAL_MIN_SPAN_MA = 100
"""emission_calibration: minimum end-above-start span when end <= start.
source: design choice. unit: mA"""

_PULSE_GAP_MARGIN_MS = 5
"""Minimum quiet time between the end of a pulse and the next one.
source: design choice. unit: ms"""

_PULSE_GAP_MIN_MS = 10
"""Smallest pulse-to-pulse gap emission_calibration will use.
source: design choice. unit: ms"""

_FOCUS_TOL_FRAC = 0.10
"""Focus read-back may differ from the setpoint by this fraction.
source: design choice. unit: fraction of the setpoint"""

_CAL_LADDER_CLIP = 120
"""Characters of a ladder-step refusal kept in the report.
source: design choice. unit: characters"""

_CAL_ACTIVE_CLIP = 140
"""Characters of an ACTIVE-start refusal kept in the report.
source: design choice. unit: characters"""

_CAL_REFUSAL_CLIP = 160
"""Characters of an ACTIVE/sweep-point refusal kept in the report.
source: design choice. unit: characters"""

_RAMP_CMD_CLIP = 110
"""Characters of the ramp's ACTIVE-command error kept in the report.
source: design choice. unit: characters"""

_PEDESTAL_HOLD_CLIP = 100
"""Characters of a pedestal heat-hold failure kept in the report.
source: design choice. unit: characters"""

_LADDER_RETRY_WINDOW_S = 30.0
"""How long to keep retrying ACTIVE while the ladder says IDLE is not warm yet.
source: design choice. unit: s"""

_CAL_TRAIN_MARGIN_MS = 30000
"""Slack added to a train's own length for the schedule's total_ms.
source: design choice. unit: ms"""

_CAL_TRAIN_MARGIN_S = 30.0
"""Slack added to a train's own length for the wait and the ACTIVE hold.
source: design choice. unit: s"""

_FIRE_TIMEOUT_MARGIN_S = 15.0
"""Slack added to a train's own length for the fire/wait timeout.
source: design choice. unit: s"""

_COLLECTOR_JOIN_TIMEOUT_S = 5.0
"""How long to wait for the background event reader to stop.
source: design choice. unit: s"""

_REF_MV_FALLBACK = 1200.0
"""Detector reference used for the mA-per-count slope when the measurement
carries no ref_mv.
source: design choice. unit: mV"""

_RAMP_FROM_MA = 1500
"""emission_ramp: where the ramp starts (already held).
source: design choice. unit: mA"""

_RAMP_TO_MA = 2800
"""emission_ramp: where the ramp is commanded to go.
source: design choice. unit: mA"""

_RAMP_PULSES = 30
"""emission_ramp: shots fired across the ramp (30 x 100 ms = 3 s, about one
IDLE->ACTIVE climb).
source: design choice. unit: pulses"""

_RAMP_IDLE_MA = 1400
"""emission_ramp: IDLE current the ramp's end-state walk returns to.
source: design choice. unit: mA"""

_TRAIN_TOTAL_MS_MIN = 10000
"""Smallest total_ms given to a firing schedule.
source: design choice. unit: ms"""

_TRAIN_TOTAL_MS_MARGIN = 5000
"""Slack added to a ramp's train length for the schedule's total_ms.
source: design choice. unit: ms"""

_TRAIN_PULSE_SLACK_MS = 1000
"""Per-pulse slack added to the pulse interval for the schedule's total_ms.
source: design choice. unit: ms"""

_LAG_HEAT_MATCH_FRAC = 0.01
"""Two shots count as 'same heating current' within this fraction.
source: design choice. unit: fraction"""

_LAG_MIN_EMISSION_MA = 0.2
"""Emission below this is noise, not a ratio, for the thermal-lag check.
source: design choice. unit: mA"""

_LAG_CHANGE_FRAC = 0.10
"""Emission change between same-current shots that is reported as thermal lag.
source: design choice. unit: fraction"""

_AT_TOP_FRAC = 0.01
"""A shot within this fraction of the top current counts as 'at the top'.
source: design choice. unit: fraction"""

_R_DIGITS = 5
"""Decimal places kept for resistances in the reports.
source: design choice. unit: decimal places (ohm)"""

_R2_DIGITS = 6
"""Decimal places kept for r^2 in the report.
source: design choice. unit: decimal places"""

_CHARGE_DIGITS = 6
"""Decimal places kept for a corrected charge.
source: design choice. unit: decimal places (mA*ms)"""

_COLD_SHOT_FRAC = 0.8
"""A shot below this fraction of its heating setpoint landed during the ramp
(20% short of the setpoint).
source: design choice. unit: fraction of the setpoint"""

_PEDESTAL_HEAT_MA = 1400
"""Heating current for the pedestal measurement: too cool to emit.
source: design choice. unit: mA"""

_PEDESTAL_WIDTHS_US = (1000, 10000)
"""Pulse widths of the pedestal's 1/width test.
source: design choice. unit: us"""

_PEDESTAL_TOTAL_MS_MIN = 12000
"""Smallest total_ms of a pedestal firing schedule.
source: design choice. unit: ms"""

_PEDESTAL_PULSE_SLACK_MS = 1500
"""Per-pulse slack added to the pulse interval for the pedestal schedule.
source: design choice. unit: ms"""

_PEDESTAL_TIMEOUT_MARGIN_S = 20.0
"""Slack added to the pedestal train's own length for the fire timeout.
source: design choice. unit: s"""

_PEDESTAL_WIDTH_TOL_FRAC = 0.10
"""A pedestal that varies less than this across widths is width-independent.
source: design choice. unit: fraction"""

_PEDESTAL_TEMP_TOL_FRAC = 0.15
"""A pedestal within this fraction of the STANDBY value is temperature-
independent.
source: design choice. unit: fraction"""

_T_REF_K = 293.0
"""Reference (cold) temperature of the resistance ratio.
source: design choice (room temperature). unit: K"""

_R_COLD_OHM = 0.257
"""Nominal cold resistance of a filament at _T_REF_K, the default for the
temperature fits (override per filament).
source: design choice (nominal). unit: ohm"""

_BISECT_ITERS = 80
"""Bisection steps for the monotonic T inversions (range 3300 K / 2^80).
source: design choice. unit: iterations"""

_LEAD_BISECT_ITERS = 60
"""Bisection steps when solving the lead resistance for a known work function.
source: design choice. unit: iterations"""

_LEAD_WALK_STEPS = 40.0
"""The R_lead bracket is walked inward in 1/this of its width until computable.
source: design choice. unit: steps"""

_SOLVE_R_LEAD_MIN_OHM = -0.20
"""solve_lead_resistance: lower end of the R_lead bracket (negative to let a
wrong cold resistance show).
source: design choice. unit: ohm"""

_SOLVE_R_LEAD_MAX_OHM = 0.60
"""solve_lead_resistance: upper end of the R_lead bracket.
source: design choice. unit: ohm"""

_FIT_R_LEAD_MAX_OHM = 0.40
"""fit_richardson: upper end of the scanned R_lead range.
source: design choice. unit: ohm"""

_FIT_R_LEAD_STEP_OHM = 0.0005
"""fit_richardson: R_lead scan step.
source: design choice. unit: ohm"""

_MIN_SNR = 5.0
"""Points with signal/noise below this are dropped from the Richardson fit.
source: design choice. unit: ratio"""

_PLATEAU_R2_FRAC = 0.99
"""An R_lead fits 'as well as the best' if its r^2 is within this fraction.
source: design choice. unit: fraction of the best r^2"""

_PLATEAU_MAX_OHM = 0.05
"""A plateau of equally good R_lead wider than this means R_lead is undetermined.
source: design choice. unit: ohm"""

_PHI_MIN_EV = 1.5
"""Lowest work function any real cathode occupies (oxide ~1-2 eV).
source: handbook ranges quoted in the warning text. unit: eV"""

_PHI_MAX_EV = 6.0
"""Highest work function a plausible cathode fit may report.
source: handbook ranges quoted in the warning text. unit: eV"""

_MELT_WARN_FRAC = 0.95
"""Warn when the peak temperature exceeds this fraction of the melting point.
source: design choice. unit: fraction of _W_MELT_K"""

_MIN_T_SPAN_K = 200
"""Narrowest temperature span an Arrhenius slope is trusted over.
source: design choice. unit: K"""

_MIN_R2 = 0.98
"""Lowest r^2 of the Richardson line before warning.
source: design choice. unit: dimensionless"""

_SENS_DELTAS_OHM = (0.05,)
"""R_lead offsets used to probe the fit's sensitivity to R_lead.
source: design choice. unit: ohm"""



class EmissionMixin:
    # ── emission vs heating current ───────────────────────────────────────────
    # How much a filament emits depends on how hot it is, so the useful curve is
    # net emission current against HEATING current. The x-axis has to be what
    # the filament was ACTUALLY drawing when the pulse fired, not what it was
    # commanded: the CC loop settles near, not at, its target, and a pulse that
    # lands during the ramp sits at a current no host poll can recover
    # afterwards. The RP2350 snapshots it per pulse (heat_meas_mA in the pulse
    # log), which is the one number a host could never supply -- see
    # scan_report()'s "heating_at_pulse". This uses it as the x-axis and keeps
    # the commanded value only as a label.

    _ACTIVE_FLOOR_MA = power_state.ACTIVE_FLOOR_MA
    """ACTIVE below this is refused by the backend (it is the idle operating
    current -- promoting to ACTIVE must not LOWER the current). Mirrored here
    so a sweep whose whole range is under the floor says so before it heats
    anything, rather than failing on the first point."""

    _IDLE_CEILING_MA = power_state.IDLE_CEILING_MA
    """The IDLE ceiling, and the reason it needs mirroring MORE than the floor
    does. The two bounds live in different places and behave differently:
    the backend REFUSES an ACTIVE below the floor, but the RP2350 firmware
    CLAMPS an over-ceiling IDLE silently (tps55289_board_constants.h
    kIdleMaxMilliamps), so idle_one(f, 2500) used to come back ok, run at
    2000, and leave verify=True waiting for a current that was never going
    to arrive -- with nothing at any layer saying it had been clamped.
    
    Not a dividing line: 1500 is also the firmware's kIdleCurrentMaDefault,
    so 1500-2000 mA is legal for IDLE and for ACTIVE both."""

    _END_STATES = {"stop": STOP, "sleep": SLEEP, "standby": STANDBY, "idle": IDLE}
    """: end_state values emission_vs_heating() will leave a filament in. ACTIVE
    : is deliberately absent: the whole point of an end state is that the
    : filament is no longer at firing current when the call returns."""

    def _walk_to_end_state(self, fil: int, end_state: str, idle_ma, why: str) -> None:
        """From the STOP energised() left, climb the ladder rung by rung to
        end_state. Commanding IDLE straight from STOP skipped SLEEP and
        STANDBY -- the order every other path keeps (STOP->SLEEP->STANDBY)."""
        target = self._END_STATES[end_state]
        for st in (SLEEP, STANDBY, IDLE):
            if st > target:
                break
            self._state_one(fil, st, idle_ma if st == IDLE else 0, why)

    def _filament_and_interval(self, filament, pulse_interval_ms, inter_pulse_ms, default: int):
        """(filament, pulse spacing ms, error) for the emission runs: the spacing
        as _interval_arg reads it (the old name inter_pulse_ms still works), the
        filament as an int only once the spacing is valid."""
        spacing, err = self._interval_arg(  # see SHOT/TRAIN_PULSE_INTERVAL_MS
            pulse_interval_ms, inter_pulse_ms, default, "inter_pulse_ms")
        if err:
            return None, None, err
        return int(filament), spacing, None

    def emission_vs_heating(
        self,
        filament: int,                     # USER_INDEX, as everywhere
        start_ma: int = _EVH_START_MA,       # first ACTIVE point -- where firing starts
        max_ma: int = _EVH_MAX_MA,         # last ACTIVE point; never exceeded
        step_ma: int = _EVH_STEP_MA,        # spacing between points
        width_us: int = _DEFAULT_WIDTH_US,  # pulse width
        pulses_per_point: int = 3,         # shots averaged at each heating current
                                           # (3, not 2: the scatter of 2 shots
                                           # is not an estimate -- several
                                           # points came back sd = 0.000, which
                                           # then disables the significance cut
                                           # that uses it)
        idle_ma: int = _EVH_IDLE_MA,        # the IDLE rung of the ladder (pre-heat)
        end_state: str = "stop",           # where to leave it: stop/sleep/standby/idle
        inter_pulse_ms: int | None = None,   # old name of pulse_interval_ms
        settle_s: float = _EVH_SETTLE_S,    # extra dwell after the CC loop says settled
        idle_timeout_s: float = _HEAT_SETTLE_TIMEOUT_S,
        active_timeout_s: float = _ACTIVE_SETTLE_TIMEOUT_S,
        bg_gap_us: float | None = None,
        bg_window_us: float | None = None,
        controller: int | None = None,
        progress=None,                     # callable(point_dict) after each point
        save_as: str | None = None,        # write the curve to the backend's disk
        pedestal_ma=None,                  # None = compute from the rail (the
                                            # grid's own diode path);
                                            # "measure" = fire and measure it;
                                            # a float = use that; 0.0 = subtract
                                            # nothing
        pulse_interval_ms: int | None = None,  # spacing between pulses (ms);
                                               # default SHOT_PULSE_INTERVAL_MS = 500;
                                               # sim 1..2147483597
    ) -> dict:
        """PRECISE MEASUREMENT of one filament's emission against its heating current.

        One of a pair, and they are not interchangeable:

            emission_vs_heating()   THIS. Steps setpoints, measures V and I
                                    with the shots so every point has a
                                    resistance and therefore a temperature,
                                    and feeds fit_richardson(). Tens of
                                    seconds at firing current.
            emission_ramp()         quick verification -- one ramp, no
                                    settling, seconds. No temperature, and the
                                    curve is dynamic.

        Use this when the number has to stand up; use the other one to check
        that a filament is alive.

        Pre-heats through the ladder, then walks ACTIVE from `start_ma` up to
        `max_ma` in `step_ma` steps, firing `pulses_per_point` pulses at each
        step and measuring every one. Leaves the filament in `end_state`
        (default STOP) whatever happens -- including on an exception or Ctrl-C.

            r = ct.emission_vs_heating(8)                      # 2500..2800 mA
            for p in r["points"]:
                print(p["heat_mA"], "mA ->", p["net_ma"], "mA emission")

        WHY THE X-AXIS IS NOT `commanded_ma`. Each point reports three heating
        numbers and they are not interchangeable:

            commanded_ma   what ACTIVE was told to hold. A label, not a
                           measurement.
            settled_ma     what the CC loop reported after settling, from the
                           host's own verify. One poll, before the shots.
            heat_mA        the mean of the firmware's per-pulse snapshots --
                           the filament's current at the INSTANT each pulse
                           fired. This is the x-axis. On this bench a point
                           commanded 2600 mA fired at 2574 and 2566 mA.

        `heat_mA` is `None` when the firmware supplied no snapshot (see
        `heat_unavailable` for which reason), and such a point is kept with
        `usable: False` rather than falling back to the commanded value -- a
        curve whose x-axis silently mixes "measured" and "asked for" is worse
        than one with a gap in it.

        PULSES THAT FIRED COLD ARE DROPPED, NOT AVERAGED. A shot whose snapshot
        is more than 20% below the point's target landed before the filament
        got there; its emission is not comparable with the rest. Those pulses
        are recorded individually with `cold: True` and excluded from the
        point's mean, and the point says how many it lost.

        RECORDING. `save_as="emission_curve"` writes the result to the
        backend's own disk through save_calibration() -- a JSON with everything
        including the per-shot detail, and a flat CSV of the points, one row per
        heating current. The paths come back under `saved`. A save that fails
        does NOT fail the measurement (the numbers are already in the returned
        dict); it is reported under `saved` instead.

        HV MUST ALREADY BE ON. This does not touch the HV rails -- set them
        with set_emission_v()/set_focus_v()/enable_emission() first. It checks
        before heating anything and refuses if emission is off, because the
        alternative is a complete, plausible-looking curve of zeros.

        SAFETY. The ladder is walked in full (STOP->SLEEP->STANDBY->IDLE->
        ACTIVE): going straight to firing current damages a filament, and in
        vacuum that is unrepairable. ACTIVE is held only as long as the shots
        need, the sweep steps UPWARD so the filament is never taken above the
        point it has already reached, and `max_ma` is a hard ceiling -- a
        `start_ma`/`step_ma` combination that would overshoot it stops at the
        last point at or below instead. `end_state` cannot be ACTIVE.
        `active_s` in the result reports how long it actually spent at firing
        current.

        Returns
            {"ok":        every point produced at least one usable pulse,
             "filament":  int,
             "points":    [ ... one per heating current, see below ... ],
             "end_state": the state actually left behind,
             "active_s":  seconds spent at ACTIVE,
             "problems":  [str], empty when ok,
             "ref_mv":    the live reference used for the mA conversion}

        each point:
            {"commanded_ma", "settled_ma", "heat_mA", "heat_target_mA",
             "heat_unavailable":  reason string, or None,
             "net_ma":      mean net emission current (plateau - bg), or None,
             "net_ma_sd":   spread across the point's pulses (0.0 for one),
             "charge_mams": mean charge, or None -- net of the background
                            only, the diode path still in it,
             "emission_mams": mean charge with the diode path's
                            (pedestal_ma * on_us) removed, or None,
             "n_used", "n_fired", "n_cold",
             "usable":      bool,
             "pulses":      [ per-shot {heat_mA, net_ma, emission_ma,
                              charge_mams, emission_mams, on_us,
                              bg_ma, sigma_ma, cold} ]}
        """
        fil, inter_pulse_ms, _err = self._filament_and_interval(
            filament, pulse_interval_ms, inter_pulse_ms, self.SHOT_PULSE_INTERVAL_MS)
        if _err:
            return {"ok": False, "error": _err}
        problems: list[str] = []

        # ---- refuse bad requests BEFORE heating anything ---------------------
        if end_state not in self._END_STATES:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"end_state {end_state!r} is not one of "
                f"{sorted(self._END_STATES)} — ACTIVE is deliberately not "
                f"offered: the filament must not be left at firing current"]}
        if self._is_dead(fil):
            return {**self._dead_result(fil), "points": [], "problems": [
                f"filament {fil} is marked dead"]}
        if self.filament_to_board(fil) is None:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"filament {fil} has no board (unassigned in the active-list "
                f"mapping, or out of range)"]}
        if step_ma <= 0:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"step_ma must be positive, got {step_ma}"]}
        if start_ma > max_ma:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"start_ma {start_ma} is above max_ma {max_ma} — there is no "
                f"point to measure"]}
        if start_ma < self._ACTIVE_FLOOR_MA:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"start_ma {start_ma} mA is below the {self._ACTIVE_FLOOR_MA} mA "
                f"ACTIVE floor — ACTIVE may not lower the current below idle"]}
        if idle_ma >= start_ma:
            problems.append(
                f"idle_ma {idle_ma} is not below start_ma {start_ma}; the "
                f"pre-heat rung should be cooler than the first firing point")

        # A curve of zeros is what an off rail produces, and it looks exactly
        # like a filament that does not emit. Check once, up front.
        hv = self.hv_status()
        if not hv.get("ok"):
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"could not read HV status: {hv.get('error')} — refusing to "
                f"sweep without knowing whether the emission rail is on"]}
        if not hv.get("emission_on"):
            return {"ok": False, "filament": fil, "points": [], "problems": [
                "the emission rail is OFF — every pulse would measure "
                "background only. Set it with set_emission_v()/"
                "enable_emission(True) before calling this"]}

        # Inclusive of max_ma, and never past it: a step that would overshoot
        # simply is not taken. The ceiling is the caller's stated limit for the
        # filament, not a rounding target.
        currents = list(range(int(start_ma), int(max_ma) + 1, int(step_ma)))

        # A fired pulse's net current carries an ohmic leakage pedestal that is
        # not emission (~2 mA at -200 V on this bench). Measured by default,
        # because leaving it in is a 20-130% error on the numbers this function
        # exists to produce, and it hides under a curve that still looks clean.
        pedestal_ma, ped = self._resolve_pedestal(pedestal_ma, fil, idle_ma,
                                                  controller)
        if pedestal_ma is None:
            return {"ok": False, "filament": fil, "points": [],
                    "end_state": end_state, "active_s": 0.0, "ref_mv": None,
                    "pedestal": ped, "problems": [
                        f"could not determine what to subtract "
                        f"({ped.get('source')}): "
                        + (ped.get("error") or
                           "; ".join(ped.get("warnings") or ["unknown"]))
                        + ". Pass pedestal_ma=0.0 to sweep without the "
                          "correction, knowing every point is then high by the "
                          "grid's own diode current"]}
        problems.extend(ped.get("warnings") or [])

        points: list[dict] = []
        ref_mv = None
        active_s = 0.0
        try:
            with self.energised(fil):
                h = self._ladder_to_idle(fil, idle_ma, idle_timeout_s)
                if not h.get("ok"):
                    problems.append(
                        f"pre-heat to IDLE {idle_ma} mA did not complete "
                        f"({h.get('measured_ma')} mA, arrival="
                        f"{h.get('arrival')}) — not promoting to ACTIVE")
                    return {"ok": False, "filament": fil, "points": [],
                            "problems": problems, "end_state": end_state,
                            "active_s": 0.0, "ref_mv": None}

                t_active0 = time.monotonic()
                for ma in currents:
                    pt = self._emission_point(
                        fil, ma, width_us=width_us,
                        pulses=pulses_per_point,
                        inter_pulse_ms=inter_pulse_ms,
                        settle_s=settle_s, timeout_s=active_timeout_s,
                        bg_gap_us=bg_gap_us, bg_window_us=bg_window_us,
                        controller=controller, pedestal_ma=float(pedestal_ma))
                    ref_mv = pt.pop("_ref_mv", ref_mv)
                    points.append(pt)
                    if callable(progress):
                        progress(pt)
                    if pt.get("_fatal"):
                        problems.append(pt["_fatal"])
                        break
                active_s = time.monotonic() - t_active0
        finally:
            # energised() has already STOPped on the way out. Re-command the
            # requested end state after it, so "leave it at IDLE" means IDLE and
            # not "STOP, then IDLE would have been nice" -- and so the STOP
            # still happens on the paths where this one fails.
            if end_state != "stop":
                self._walk_to_end_state(fil, end_state, idle_ma, "emission_vs_heating end_state")

        for p in points:
            p.pop("_fatal", None)
        unusable = [p["commanded_ma"] for p in points if not p["usable"]]
        if unusable:
            problems.append(f"no usable pulse at {unusable} mA")
        if not points:
            problems.append("no points were measured")
        out = {"ok": not problems, "filament": fil, "points": points,
               "end_state": end_state, "active_s": round(active_s, 1),
               "problems": problems, "ref_mv": ref_mv,
               "pedestal_ma": float(pedestal_ma), "pedestal": ped}
        if save_as:
            out["saved"] = self.save_emission_curves(save_as, {fil: out}, {
                "start_ma": start_ma, "max_ma": max_ma, "step_ma": step_ma,
                "width_us": width_us, "pulses_per_point": pulses_per_point,
                "idle_ma": idle_ma, "end_state": end_state,
                "emission_v": self.read_emission_v(),
                "focus_v": self.read_focus_v(), "ref_mv": ref_mv})
        return out

    def emission_calibration(
        self,
        filaments=None,                    # list of USER_INDEX; None = first..last
        first: int | None = None,          # range, inclusive; None = from the lowest
        last: int | None = None,           #                    None = to the highest
        start_ma: int = _CAL_START_MA,       # ACTIVE, held until stable, then ...
        end_ma: int = _CAL_END_MA,           # ... ACTIVE end, commanded in one go
        pulses: int = _CAL_PULSES,          # the train fired through the ramp
        pulse_gap_ms: int | None = None,   # old name of pulse_interval_ms
        width_us: int = _DEFAULT_WIDTH_US,
        emission_v: float = _CAL_EMISSION_V,
        limit_ma: float = _CAL_LIMIT_MA,
        focus_on: bool = False,
        focus_v: float = 0.0,
        idle_ma: int = _CAL_IDLE_MA,         # IDLE rung below ACTIVE; where all end
        progress=None,                     # callable(filament, points | None, row | None)
        abort=None,                        # callable() -> True: stop after this filament
        save_as: str | None = "emission_calibration",
        pulse_interval_ms: int | None = None,  # spacing between pulses (ms);
                                               # default TRAIN_PULSE_INTERVAL_MS = 100;
                                               # sim 1..2147483597
        ) -> dict:
        """Emission vs heating current for a RANGE of filaments, one ramp each.

            r = ct.emission_calibration(first=0, last=11)        # 1800 -> 2500 mA
            r = ct.emission_calibration([16, 55], end_ma=2700, pulses=60)

        Per filament, all of it at ACTIVE: ACTIVE start_ma, held until the CC
        loop is stable; then ACTIVE end_ma is commanded ONCE and the pulse
        train fires straight away, `pulses` pulses `pulse_gap_ms` apart,
        through the whole climb with nothing stopping in between. Each pulse
        is paired with the heating current the firmware recorded AT that
        pulse -- that is its x. (The same firing as emission_ramp().)

        NOTHING IS REFUSED for a starting condition -- it is SET instead:
        emission -emission_v at limit_ma, focus on/off at focus_v as asked
        (both read back), filaments brought up from whatever state they are
        in. Out-of-range arguments are clamped and listed in "notes". Only
        another job (a schedule armed/running, the lease held by someone
        else) stops it -- the backend job checks that.

          1. ACTIVE start_ma, never cooling on the way: already ACTIVE ->
             straight there; IDLE -> ACTIVE; below IDLE -> up the ladder to
             IDLE idle_ma (stable), then ACTIVE. Waits until the loop reports
             start_ma stable (40 s at most).
          2. Arm the train (detector on), command ACTIVE end_ma, trigger.
          3. Train over -> IDLE idle_ma at once; only then are the pulse log
             and the detector events read (a train over 100 pulses is also
             read in the background while it fires -- never in its way).
          4. STOP only on an ERROR, named in row["error"]:
               "heating fault"  the firmware reports the output FAULTED
                                (cc_mode 2 open filament / 3 OCP-SCP on
                                consecutive reads, or a fault kind on the
                                board after the ramp) or STRUGGLING (the
                                output cannot start = a short);
               "exception"      a command raised; the filament's state is
                                unknown -- STOPped, and the whole run stops
                                (re-raised once the rails are off).
             Not errors (-> IDLE, next filament): start_ma not stable within
             40 s, ACTIVE refused, the train did not fire, abort.

        Emission and focus go OFF at the end, whatever happens.

        Returns {"ok", "params", "notes", "results": {f: row}, "problems",
        "aborted", "saved"}; row = {"filament", "points": [one per pulse],
        "end": "idle" | "stop", "stop_reason", "error", "active_s", "fired",
        "start_settled_ma"}.
        """
        pulse_gap_ms, _err = self._interval_arg(  # see SHOT/TRAIN_PULSE_INTERVAL_MS
            pulse_interval_ms, pulse_gap_ms, self.TRAIN_PULSE_INTERVAL_MS, "pulse_gap_ms")
        if _err:
            return {"ok": False, "error": _err}
        notes: list[str] = []
        floor, ceil = self._ACTIVE_FLOOR_MA, self._IDLE_CEILING_MA
        if start_ma < floor:
            notes.append(f"start {start_ma} mA raised to the {floor} mA ACTIVE floor")
            start_ma = floor
        if end_ma <= start_ma:
            notes.append(f"end {end_ma} mA is not above the start; using {start_ma + _CAL_MIN_SPAN_MA}")
            end_ma = start_ma + _CAL_MIN_SPAN_MA
        if idle_ma > start_ma:
            notes.append(f"idle {idle_ma} mA lowered to the start, {start_ma} mA")
            idle_ma = start_ma
        if idle_ma > ceil:
            notes.append(f"idle {idle_ma} mA lowered to the {ceil} mA IDLE ceiling")
            idle_ma = ceil
        pulses = max(1, int(pulses))
        if pulses > self._U8_MAX:
            notes.append(f"{pulses} pulses is over the {self._U8_MAX}-pulse schedule limit; "
                         f"using {self._U8_MAX}")
            pulses = self._U8_MAX
        width_us = max(1, int(width_us))
        if width_us > self._U16_MAX:
            notes.append(f"pulse width {width_us} us is over the {self._U16_MAX} us the schedule "
                         f"can carry; using {self._U16_MAX}")
            width_us = self._U16_MAX
        width_ms = width_us / _US_PER_MS
        if pulse_gap_ms < width_ms + _PULSE_GAP_MARGIN_MS:
            gap = int(math.ceil(width_ms + _PULSE_GAP_MARGIN_MS))
            notes.append(f"pulse gap {pulse_gap_ms} ms raised to {gap} ms (pulse is {width_ms:g} ms)")
            pulse_gap_ms = gap
        pulse_gap_ms = max(_PULSE_GAP_MIN_MS, int(pulse_gap_ms))
        params = {"start_ma": start_ma, "end_ma": end_ma, "pulses": pulses,
                  "pulse_gap_ms": pulse_gap_ms, "width_us": width_us,
                  "emission_v": -abs(float(emission_v)), "limit_ma": limit_ma,
                  "focus_on": bool(focus_on), "focus_v": -abs(float(focus_v)),
                  "idle_ma": idle_ma, "first": first, "last": last}
        out = {"ok": False, "params": params, "notes": notes, "results": {},
               "problems": [], "aborted": False, "saved": None}
        problems = out["problems"]

        if filaments is None:
            filaments = [f for f in self._live_user_indices()
                         if (first is None or f >= int(first)) and (last is None or f <= int(last))]
        wanted, skipped = self._mosfet_targets(filaments)
        notes.extend(skipped)
        dead = [int(f) for f in filaments if self._is_dead(int(f))]
        if dead:
            notes.append(f"dead, skipped: {dead}")
        if not wanted:
            problems.append("no live filament on a connected controller in that range")
            return out

        hv0 = self.hv_status()
        params["before"] = {k: hv0.get(k) for k in ("emission_on", "focus_on")}
        stopped_by_exception = None
        try:
            # ---- the rails: set as asked, whatever they were -------------------
            # Setpoints BEFORE the enable: a rail that was off comes up at the
            # asked voltage, not for a moment at whatever its wiper last held.
            for what, w in (("emission limit", self.set_emission_i(limit_ma)),
                            ("emission voltage", self.set_emission_v(abs(float(emission_v))))):
                if not w.get("ok"):
                    problems.append(f"{what} could not be set: {w.get('error') or w}")
                    return out
            en = self.enable_emission(True)
            if not en.get("ok"):
                problems.append(f"emission could not be turned on: {en.get('error') or en}")
                return out
            v_read, bad = self._mosfet_rail(emission_v)
            params["emission_v_read"] = None if v_read is None else round(float(v_read), 1)
            if bad:
                problems.append(bad)
                return out
            if focus_on:
                w = self.set_focus_v(abs(float(focus_v)))
                if not w.get("ok"):
                    problems.append(f"focus voltage could not be set: {w.get('error') or w}")
                    return out
                fo = self.enable_focus(True)
                if not fo.get("ok"):
                    problems.append(f"focus could not be turned on: {fo.get('error') or fo}")
                    return out
                time.sleep(0.5)
                fv = self.read_focus_v()
                params["focus_v_read"] = None if fv is None else round(float(fv), 1)
                if fv is None or abs(abs(fv) - abs(focus_v)) > _FOCUS_TOL_FRAC * abs(focus_v):
                    problems.append(f"focus did not reach -{abs(focus_v):g} V "
                                    f"(read {'nothing' if fv is None else f'{fv:.1f} V'})")
                    return out
            else:
                fo = self.enable_focus(False)
                if not fo.get("ok"):
                    problems.append(f"focus could not be turned off: {fo.get('error') or fo}")
                    return out
            pedestal, ped = self._resolve_pedestal(None, wanted[0], idle_ma, None)
            params["pedestal"] = ped
            if pedestal is None:
                notes.append("pedestal unknown -- nothing subtracted; emission_ma includes the "
                             "grid's diode path (net_ma is the raw value either way)")
                pedestal = 0.0
            params["pedestal_ma"] = round(float(pedestal), 3)

            for f in wanted:
                if callable(abort) and abort():
                    out["aborted"] = True
                    break
                try:
                    row = self._cal_filament(int(f), params, float(pedestal))
                except BaseException as exc:
                    stopped_by_exception = exc
                    row = {"filament": int(f), "points": [], "end": "stop",
                           "stop_reason": None, "active_s": None, "fired": 0,
                           "error": f"exception: {type(exc).__name__}: {exc}"}
                    try:
                        self.stop_one(int(f))
                    except Exception as stop_exc:
                        note_failure("emission_calibration: self.stop_one", stop_exc)
                out["results"][int(f)] = row
                if callable(progress):
                    progress(int(f), row["points"], row)
                if stopped_by_exception is not None:
                    break
        finally:
            off_f = self.enable_focus(False)
            if not off_f.get("ok"):
                problems.append(f"turning focus OFF failed ({off_f.get('error')}) -- it may still be LIVE")
            hv_off = self._hv_off_problem()
            if hv_off:
                problems.append(hv_off)

        for f, row in sorted(out["results"].items()):
            if row.get("error"):
                problems.append(f"filament {f}: {row['error']} -> STOPPED")
        if out["aborted"]:
            notes.append("aborted")
        if save_as and out["results"]:
            try:
                out["saved"] = self.save_emission_curves(
                    save_as, {f: {"points": r["points"], "ok": not r.get("error"),
                                  "problems": [p for p in (r.get("error"), r.get("stop_reason")) if p],
                                  "end_state": r.get("end"), "active_s": r.get("active_s"),
                                  "pedestal_ma": params.get("pedestal_ma")}
                              for f, r in out["results"].items()}, params)
            except Exception as exc:
                out["saved"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        out["ok"] = bool(out["results"]) and not problems
        if stopped_by_exception is not None:
            raise stopped_by_exception
        return out

    def _ladder_to_idle(self, fil: int, idle_ma: int, timeout_s: float) -> dict:
        """SLEEP -> STANDBY -> IDLE idle_ma on one filament and wait for the
        current to arrive. Returns the heating verdict ({} when none came
        back); its "ok" says whether the filament got there."""
        self.sleep_all([fil])
        self.standby_all([fil])
        r = self.idle_one(fil, idle_ma, verify=True, timeout_s=timeout_s)
        return r.get("heating") or {}

    def _cal_to_start(self, f: int, start_ma: int, idle_ma: int) -> tuple[str | None, dict]:
        """Bring one filament to ACTIVE start_ma and wait until it is stable,
        never cooling it on the way: already ACTIVE -> straight to start_ma;
        IDLE -> ACTIVE; below IDLE -> up the ladder to IDLE idle_ma (until
        stable), then ACTIVE. (None, heating) when there, else (why, heating)."""
        st = self.read_board_status(f)
        if not st.get("ok"):
            return f"power state unreadable: {st.get('error')}", {}
        state = st.get("state")
        if state not in (IDLE, ACTIVE):
            for rung in (SLEEP, STANDBY):
                if state is None or rung > state:
                    r = self._state_one(f, rung, 0, "emission_calibration ladder")
                    if not r.get("ok"):
                        return f"{rung.name} refused: {self.describe(r)[:_CAL_LADDER_CLIP]}", {}
            r = self.idle_one(f, idle_ma, verify=True, timeout_s=_HEAT_SETTLE_TIMEOUT_S)
            h = r.get("heating") or {}
            if not (r.get("ok") and h.get("ok")):
                return (f"IDLE {idle_ma} mA not stable in 40 s ({h.get('measured_ma')} mA, "
                        f"{h.get('arrival')})"), h
        r = self.active_one(f, start_ma, verify=True, timeout_s=_HEAT_SETTLE_TIMEOUT_S)
        deadline = time.monotonic() + _LADDER_RETRY_WINDOW_S
        while r.get("ladder_blocked") and not r.get("dead") and time.monotonic() < deadline:
            time.sleep(1.0)                      # IDLE not warm yet: let it get there
            r = self.active_one(f, start_ma, verify=True, timeout_s=_HEAT_SETTLE_TIMEOUT_S)
        h = r.get("heating") or {}
        if not r.get("ok"):
            return f"ACTIVE {start_ma} mA refused: {self.describe(r)[:_CAL_ACTIVE_CLIP]}", h
        if not h.get("ok"):
            return (f"ACTIVE {start_ma} mA not stable in 40 s ({h.get('measured_ma')} mA, "
                    f"{h.get('arrival')})"), h
        return None, h

    def _cal_filament(self, f: int, params: dict, pedestal: float) -> dict:
        """One filament of emission_calibration(); see its docstring."""
        row = {"filament": f, "points": [], "end": None, "stop_reason": None,
               "error": None, "active_s": None, "fired": 0, "start_settled_ma": None}
        start, end, idle_ma = params["start_ma"], params["end_ma"], params["idle_ma"]
        n, gap, width_us = params["pulses"], params["pulse_gap_ms"], params["width_us"]
        train_s = n * gap / _MS_PER_S
        shot, t_active, res, collector = {}, None, None, None
        try:
            why, h = self._cal_to_start(f, start, idle_ma)
            row["start_settled_ma"] = h.get("measured_ma")
            if h.get("elapsed_s") is not None and not why:
                # ACTIVE since the start command: verify's wait is that long
                t_active = time.monotonic() - float(h["elapsed_s"])
            if why:
                if h.get("faulted") or h.get("cannot_start"):
                    row["error"] = f"heating fault at {start} mA: {h.get('error')}"
                else:
                    row["stop_reason"] = why
                return row
            shot = self.shot_prepare(
                f, num_pulses=n, width_us=width_us, pulse_interval_ms=gap,
                max_on_ms=int(math.ceil(width_us / _US_PER_MS)) + 1,
                total_ms=int(train_s * _MS_PER_S) + _CAL_TRAIN_MARGIN_MS,
                trigger="sim", verify=True, reuse=True)
            shot = self.shot_measure_arm(shot, shot_wait_timeout_s=train_s + _CAL_TRAIN_MARGIN_S)
            shot = self.shot_arm(shot)
            if not shot.get("ok"):
                row["stop_reason"] = f"schedule not armed: {shot.get('error')}"
                return row
            # The end current in ONE command, then the train at once. Backend
            # backstop: back to idle_ma when the run ends / if this client dies.
            r = self.active_one(f, end, active_s=train_s + _CAL_TRAIN_MARGIN_S, then_idle_ma=idle_ma)
            if not r.get("ok"):
                row["stop_reason"] = f"ACTIVE {end} mA refused: {self.describe(r)[:_CAL_REFUSAL_CLIP]}"
                return row
            if t_active is None:
                t_active = time.monotonic()
            if n > self._CAL_RING_SAFE:
                collector = self._cal_event_collector(int(shot["since"]), gap)
            shot = self.shot_trigger(shot)
            shot = self.shot_wait(shot, timeout_s=train_s + _FIRE_TIMEOUT_MARGIN_S)
            # Train over: off ACTIVE before ANY read-back.
            ir = self.idle_one(f, idle_ma)
            row["end"] = "idle" if ir.get("ok") else f"IDLE failed: {ir.get('error')}"
            row["active_s"] = round(time.monotonic() - t_active, 2)
            t_active = None
            res = self.shot_records(shot)
            pre = collector() if collector else None
            collector = None
            res = self.shot_measured(shot, res, prefetched=pre)
        finally:
            if collector:
                collector()
            self.shot_abort(shot)
            if t_active is not None:
                row["active_s"] = round(time.monotonic() - t_active, 2)
            if row["error"]:
                st = self.stop_one(f)
                row["end"] = "stop" if st.get("ok") else f"STOP failed: {st.get('error')}"
            elif row["end"] is None:
                # Left before the train ended (refused / not stable / raised).
                st = self.idle_one(f, idle_ma)
                row["end"] = "idle" if st.get("ok") else f"IDLE failed: {st.get('error')}"

        row["fired"] = res.get("fired")
        if not res.get("ok"):
            row["stop_reason"] = res.get("error")
        events = list(res.get("measured") or [])
        log = [rec for rec in (self.shv_pulse_log(self._firing_controller(f, None)) or [])
               if rec.get("filament") == f]
        if events and len(log) == len(events):
            row["points"] = self._ramp_points(events, log, pedestal, res.get("ref_mv"))
        elif events:
            # Without a 1:1 pairing no pulse has a heating current: keep the
            # emission, x left empty, and say so -- never a guessed current.
            row["points"] = [{**p, "heat_mA": None, "heat_target_mA": None, "usable": False,
                              "heat_bus_mV": None, "heat_cmd_mV": None,
                              "heat_unavailable": "unpaired"}
                             for p in self._ramp_points(events, [{}] * len(events), pedestal,
                                                        res.get("ref_mv"))]
            row["stop_reason"] = ((row["stop_reason"] + "; ") if row["stop_reason"] else "") + (
                f"{len(log)} pulse-log records for {len(events)} events: cannot pair, "
                f"no heating current per pulse")
        st = self.read_board_status(f)
        if st.get("ok") and st.get("fault"):
            row["error"] = f"heating fault after the ramp: board reports {st.get('fault_name')}"
            stp = self.stop_one(f)
            row["end"] = "stop" if stp.get("ok") else f"STOP failed: {stp.get('error')}"
        return row

    _CAL_RING_SAFE = 100
    """The ESP32 keeps the last 128 detector events. A train longer than this is
    also read WHILE it runs (in a background thread, not in the heating path).
    source: design choice (a margin under the ESP32's 128-event ring).
    unit: events"""

    def _cal_event_collector(self, since: int, gap_ms: int):
        """Read detector events in the background, slowly enough to leave the
        ESP32 alone (its HTTP server shares a loop with the RP2350 relay) and
        fast enough that its 128-event ring never wraps. Returns stop(), which
        joins and hands back (events, ref_mv)."""
        got: list = []
        state = {"cursor": since, "ref": None}
        stop = threading.Event()
        period = max(0.5, min(2.0, 0.5 * self._CAL_RING_SAFE * gap_ms / _MS_PER_S))

        def _run():
            while not stop.wait(period):
                try:
                    ev = self.pulse_events_ma(state["cursor"])
                except Exception as exc:
                    note_failure("_run: self.pulse_events_ma", exc)
                    continue
                if ev.get("ok") and ev.get("events"):
                    got.extend(ev["events"])
                    state["cursor"] = ev["events"][-1]["id"]
                    state["ref"] = ev.get("ref_mv", state["ref"])
        t = threading.Thread(target=_run, name="cal_events", daemon=True)
        t.start()

        def _stop():
            stop.set()
            t.join(timeout=_COLLECTOR_JOIN_TIMEOUT_S)
            return list(got), state["ref"]
        return _stop

    def save_emission_curves(self, name: str, results: dict,
                             params: dict | None = None) -> dict:
        """Write one or more emission_vs_heating() results to the backend's
        disk, as one JSON plus one flat CSV covering every filament.

        `results` is {filament: <an emission_vs_heating() result>}. Built to
        take a whole sweep's worth at once rather than one file per filament:
        the interesting comparison is between filaments, and that is a lot
        easier from one table.

        The CSV carries the POINTS only, one row per heating current; the
        per-shot detail would not fit a flat table and lives in the JSON's
        "pulses" section instead. Returns save_calibration()'s
        {"ok", "json", "csv", "filaments"}."""
        curves, shots, meta = {}, {}, {}
        for fil, r in results.items():
            # `pulses` is a LIST -- it cannot go in a CSV cell, so it is lifted
            # out here rather than stringified into one. The point rows keep
            # the counts (n_used/n_fired/n_cold), which is what a flat table
            # can actually carry.
            curves[str(int(fil))] = [{k: v for k, v in p.items() if k != "pulses"}
                                     for p in (r.get("points") or [])]
            shots[str(int(fil))] = [{"commanded_ma": p.get("commanded_ma"),
                                     **s} for p in (r.get("points") or [])
                                    for s in (p.get("pulses") or [])]
            # The pedestal block travels WITH the curve, sigma included. It
            # is part of the reduction, not a side note: without its sigma the
            # significance cut lands somewhere else and the saved run replays
            # to different numbers than the live one did. Measured: 12 points
            # and phi 2.87 eV offline against 10 points and 3.65 eV live.
            meta[str(int(fil))] = {"ok": r.get("ok"), "problems": r.get("problems"),
                                   "active_s": r.get("active_s"),
                                   "end_state": r.get("end_state"),
                                   "ref_mv": r.get("ref_mv"),
                                   "pedestal_ma": r.get("pedestal_ma"),
                                   "pedestal": r.get("pedestal")}
        return self.save_calibration(name, {"params": params or {},
                                            "curves": curves,
                                            "pulses": shots,
                                            "per_filament": meta})

    _R_DRIFT_WARN = 0.02
    """Flag a point whose total resistance moved more than this across its own
    shots. 2% is about 25 K at these temperatures -- small against the 300 K
    the curve spans, large enough to be worth seeing.
    source: design choice. unit: fraction of R_total"""

    def _vi_pair(self, fil: int):
        """One matched INA219 V+I, as (mV, mA, ohm). None if it was not a live
        matched pair -- a fresh voltage over a stale current, or a cached entry
        with no voltage at all, would be a resistance that looks measured and
        is not."""
        vi = (self.read_filament_vi_live([fil]) or {}).get(fil) or {}
        if vi.get("cached") or not vi.get("bus_mV") or not vi.get("current_mA"):
            return None
        return (float(vi["bus_mV"]), float(vi["current_mA"]),
                float(vi["bus_mV"]) / float(vi["current_mA"]))

    def _ramp_points(self, events: list, log: list, pedestal_ma: float, ref_mv) -> list:
        """One point per pulse of a ramp: the detector event paired 1:1, in
        order, with the firmware's pulse-log record (the heating current AT
        that pulse). Callers check len(events) == len(log) first."""
        slope = (self.pulse_ma(1.0, ref_mv or _REF_MV_FALLBACK)
                 - self.pulse_ma(0.0, ref_mv or _REF_MV_FALLBACK))
        points = []
        for i, (e, rec) in enumerate(zip(events, log)):
            heat = rec.get("heat_meas_mA")
            net = e.get("plateau_net_ma")
            sigma4 = e.get("bg_sigma4")
            emis = None if net is None else round(net - pedestal_ma, 3)
            points.append({
                "shot": i, "seq": rec.get("seq"),
                "commanded_ma": None,          # there was no setpoint per shot
                "settled_ma": None,
                "heat_mA": heat,
                "heat_unavailable": rec.get("heat_meas_unavailable"),
                "heat_target_mA": rec.get("heat_target_mA"),
                # The firmware's heating voltage at this pulse (20-byte record):
                # cached, so NOT paired closely enough with heat_mA for a
                # resistance -- reported, not divided.
                "heat_bus_mV": rec.get("heat_bus_mV"),
                "heat_cmd_mV": rec.get("heat_cmd_mV"),
                # No live V/I pair during a run, so no resistance and no
                # temperature. None, not a value carried over from a
                # neighbouring shot.
                "bus_mV": None, "vi_current_mA": None, "r_total_ohm": None,
                "r_drift_frac": None,
                "pedestal_ma": round(float(pedestal_ma), 3),
                "net_ma": net, "emission_ma": emis, "net_ma_sd": None,
                "charge_mams": e.get("integral_mams"),
                "emission_mams": self._emission_charge(
                    e.get("integral_mams"), pedestal_ma, e.get("on_us")),
                "on_us": e.get("on_us"),
                "bg_ma": e.get("bg_ma"),
                "sigma_ma": round((sigma4 / 4.0) * slope, 4) if sigma4 else None,
                "n_used": 1 if (emis is not None and not e.get("empty_envelope")) else 0,
                "n_fired": 1, "n_cold": 0,
                "usable": bool(emis is not None and heat is not None
                               and not e.get("empty_envelope")),
                "pulses": [], "note": None,
            })
        return points

    def emission_ramp(
        self,
        filament: int,
        from_ma: int = _RAMP_FROM_MA,       # where the ramp starts (already held)
        to_ma: int = _RAMP_TO_MA,           # where it is commanded to go
        num_pulses: int = _RAMP_PULSES,      # shots fired ACROSS the ramp: 30 x 100 ms
                                       # = 3 s, about one IDLE->ACTIVE climb
        inter_pulse_ms: int | None = None,   # old name of pulse_interval_ms
        width_us: int = _DEFAULT_WIDTH_US,
        idle_ma: int = _RAMP_IDLE_MA,
        end_state: str = "stop",
        pedestal_ma=None,                  # see emission_vs_heating()
        bg_gap_us: float | None = None,
        bg_window_us: float | None = None,
        controller: int | None = None,
        save_as: str | None = None,
        pulse_interval_ms: int | None = None,  # spacing between pulses (ms);
                                               # default TRAIN_PULSE_INTERVAL_MS = 100;
                                               # sim 1..2147483597
        ) -> dict:
        """QUICK VERIFICATION. The whole curve in one ramp, seconds not a minute.

        One of a pair, and they are not interchangeable:

            emission_vs_heating()   the PRECISE measurement. Steps setpoints,
                                    measures V and I with the shots, gives a
                                    temperature, feeds fit_richardson().
                                    Tens of seconds at firing current.
            emission_ramp()         THIS. Quick verification -- is this
                                    filament emitting, and roughly how much.
                                    No temperature, and the curve it returns
                                    is dynamic (see below). Seconds.

        Reach for this to check a filament, compare filaments, or confirm
        nothing has broken. Reach for the other one when the number has to
        stand up.

        Nothing waits. The schedule is armed first, the ACTIVE command is
        issued in the gap between arming and triggering, and the train then
        fires straight through the CC loop's ramp. Each shot lands at whatever
        heating current the filament happened to be passing through, and the
        firmware's per-pulse snapshot says which -- so the x-axis comes out of
        the log rather than out of a setpoint that was waited for.

            r = ct.emission_ramp(8, from_ma=1500, to_ma=2800)
            print(r)                               # ~3 s at ACTIVE

        WHY THIS IS AS VALID AS THE STEPPED SWEEP. Richardson is an
        instantaneous relation: a shot's emission and the current it fired at
        belong together whether or not anything had settled. Waiting was never
        what made the stepped version right -- measuring the pair TOGETHER was.
        And waiting does not even reach equilibrium: at a fixed 2400 mA the CC
        loop reports settled in 2.6 s while the filament keeps warming for
        tens of seconds (R_total +12.7% and emission +17% between 8 s and 33 s).
        Every "settled" point was a point on a transient too -- just a slower,
        more expensive one.

        WHAT IS LOST, and it is not nothing. No filament VOLTAGE, so no
        resistance and no temperature. A live INA219 read is I2C and the
        backend refuses it while a schedule is firing (it would stall pulses),
        and the cached CC read carries current only. So this gives emission
        against heating CURRENT -- the curve itself -- but not the Richardson
        reduction, which needs R. Points come back with `r_total_ohm: None`
        rather than a resistance borrowed from elsewhere, and fit_richardson()
        will decline them. Use emission_vs_heating() when temperature is the
        point; use this when the curve is.

        COVERAGE IS NOT CONTROLLED. Where the shots land depends on how fast
        the CC loop ramps, which is a property of the slew configuration and
        the filament, not of this call. The result reports what was actually
        covered (`span_ma`, `gap_max_ma`) instead of pretending to a grid: a
        ramp that finished early bunches every shot at the top, and that shows
        up as a large gap rather than as a curve with an invented middle.

        Returns the same shape emission_vs_heating() does -- one dict per
        distinct shot rather than per setpoint -- plus:
            {"ramp": {"from_ma", "to_ma", "commanded_at_s", "train_ms"},
             "span_ma":   lowest to highest heating current actually hit,
             "gap_max_ma": the largest hole between consecutive shots}
        """
        fil, inter_pulse_ms, _err = self._filament_and_interval(
            filament, pulse_interval_ms, inter_pulse_ms, self.TRAIN_PULSE_INTERVAL_MS)
        if _err:
            return {"ok": False, "error": _err}
        problems: list[str] = []
        # `problems` makes the run INVALID; `notes` describes what a ramp
        # inherently is. Thermal lag and shots bunching at the destination are
        # properties of measuring on a transient, not faults -- filing them as
        # problems made a perfectly good quick check report ok=False, which
        # trains a reader to ignore the field on the one function whose whole
        # job is to be run often.
        notes: list[str] = []
        if end_state not in self._END_STATES:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"end_state {end_state!r} is not one of {sorted(self._END_STATES)}"]}
        if self._is_dead(fil):
            return {**self._dead_result(fil), "points": [], "problems": [
                f"filament {fil} is marked dead"]}
        if to_ma <= from_ma:
            return {"ok": False, "filament": fil, "points": [], "problems": [
                f"to_ma {to_ma} is not above from_ma {from_ma} — a ramp needs "
                f"somewhere to go"]}
        hv = self.hv_status()
        if not hv.get("ok") or not hv.get("emission_on"):
            return {"ok": False, "filament": fil, "points": [], "problems": [
                "the emission rail is OFF — every pulse would measure "
                "background only"]}

        pedestal_ma, ped = self._resolve_pedestal(pedestal_ma, fil, idle_ma,
                                                  controller)
        if pedestal_ma is None:
            return {"ok": False, "filament": fil, "points": [],
                    "pedestal": ped, "problems": [
                        f"could not determine what to subtract "
                        f"({ped.get('source')}): "
                        + (ped.get("error") or
                           "; ".join(ped.get("warnings") or ["unknown"]))]}
        problems.extend(ped.get("warnings") or [])

        ramp = {"from_ma": int(from_ma), "to_ma": int(to_ma),
                "commanded_at_s": None,
                "train_ms": int(num_pulses) * int(inter_pulse_ms)}
        fired = {}
        try:
            with self.energised(fil):
                h = self._ladder_to_idle(fil, from_ma, _HEAT_SETTLE_TIMEOUT_S)
                if not h.get("ok"):
                    problems.append(
                        f"could not reach the ramp's starting current "
                        f"{from_ma} mA ({h.get('measured_ma')} mA, arrival="
                        f"{h.get('arrival')})")
                    return {"ok": False, "filament": fil, "points": [],
                            "problems": problems, "ramp": ramp,
                            "pedestal_ma": pedestal_ma, "pedestal": ped}

                t0 = time.monotonic()

                def start_ramp():
                    # Runs ARMED, one instant before the trigger. verify=False
                    # deliberately: waiting here would defeat the whole point,
                    # and the ramp is verified after the fact by the per-pulse
                    # snapshots, which are better evidence than a poll anyway.
                    ramp["commanded_at_s"] = round(time.monotonic() - t0, 3)
                    ramp["command"] = self.active_one(fil, to_ma, verify=False)

                fired = self.fire_single_pulse(
                    fil, num_pulses=num_pulses, width_us=width_us,
                    pulse_interval_ms=inter_pulse_ms, max_on_ms=_SHOT_MAX_ON_MS,
                    total_ms=max(_TRAIN_TOTAL_MS_MIN, ramp["train_ms"] + _TRAIN_TOTAL_MS_MARGIN),
                    controller=controller, trigger="sim",
                    timeout_s=_FIRE_TIMEOUT_MARGIN_S + ramp["train_ms"] / _MS_PER_S,
                    verify=True, reuse=False, measure=True,
                    bg_gap_us=bg_gap_us, bg_window_us=bg_window_us,
                    on_armed=start_ramp)
                ramp["active_s"] = round(time.monotonic() - t0, 2)
        finally:
            if end_state != "stop":
                self._walk_to_end_state(fil, end_state, idle_ma, "emission_ramp end_state")

        cmd = (ramp.get("command") or {})
        if not cmd.get("ok"):
            problems.append(
                f"the ACTIVE command itself did not land ("
                f"{self.describe(cmd)[:_RAMP_CMD_CLIP]}) — the filament never ramped, so "
                f"every shot is at the starting current")
        events = fired.get("measured") or []
        if not events:
            problems.append(fired.get("error") or "the detector measured no pulse")
            return {"ok": False, "filament": fil, "points": [],
                    "problems": problems, "ramp": ramp,
                    "pedestal_ma": pedestal_ma, "pedestal": ped}

        log = [rec for rec in (self.shv_pulse_log(self._firing_controller(fil, controller)) or [])
               if rec.get("filament") == fil]
        if len(log) != len(events):
            # Without a 1:1 pairing every emission reading would go to the
            # wrong current, which on a RAMP is the whole measurement -- unlike
            # the stepped sweep, there is no setpoint to fall back on.
            problems.append(
                f"{len(log)} firmware snapshot(s) for {len(events)} measured "
                f"pulse(s) — they cannot be paired, and on a ramp there is no "
                f"setpoint to fall back on, so no point has a heating current")
            return {"ok": False, "filament": fil, "points": [],
                    "problems": problems, "ramp": ramp,
                    "pedestal_ma": pedestal_ma, "pedestal": ped}

        points = self._ramp_points(events, log, float(pedestal_ma), fired.get("ref_mv"))
        # THERMAL LAG. On a ramp the current arrives before the temperature
        # does, so emission at a given heating current is not a function of
        # that current alone -- it depends on how long the filament has been
        # there. This is measurable from the run itself and costs nothing:
        # wherever two shots fired at the SAME current at different times,
        # compare them. Measured on this bench, 20 shots over a 1500->2800 mA
        # ramp: the train outlasted the ramp, so 13 shots piled up at
        # 2757-2780 mA and emission went 10.03 -> 13.54 mA (+35%) across them
        # at a constant current.
        #
        # Reported rather than corrected. There is no correction: the honest
        # statement is that a ramp measures a DYNAMIC curve, and how far it
        # sits below the steady one depends on the slew rate.
        lag = None
        by_i = sorted((p for p in points if p["heat_mA"] is not None
                       and p["emission_ma"] is not None),
                      key=lambda p: p["shot"])
        for a in by_i:
            for b in by_i:
                if b["shot"] - a["shot"] < 3 or not a["heat_mA"]:
                    continue
                if abs(b["heat_mA"] - a["heat_mA"]) > _LAG_HEAT_MATCH_FRAC * a["heat_mA"]:
                    continue
                if a["emission_ma"] <= _LAG_MIN_EMISSION_MA:      # noise, not a ratio
                    continue
                frac = (b["emission_ma"] - a["emission_ma"]) / a["emission_ma"]
                if lag is None or abs(frac) > abs(lag["change_frac"]):
                    lag = {"heat_mA": a["heat_mA"], "shots": [a["shot"], b["shot"]],
                           "emission_ma": [a["emission_ma"], b["emission_ma"]],
                           "change_frac": round(frac, 4),
                           "apart_ms": (b["shot"] - a["shot"]) * int(inter_pulse_ms)}
        if lag and abs(lag["change_frac"]) > _LAG_CHANGE_FRAC:
            notes.append(
                f"thermal lag: two shots {lag['apart_ms']} ms apart at the same "
                f"{lag['heat_mA']} mA read {lag['emission_ma'][0]} and "
                f"{lag['emission_ma'][1]} mA ({lag['change_frac'] * _PERCENT_PER_FRAC:+.0f}%). "
                f"The current arrives before the temperature does, so this is a "
                f"DYNAMIC curve — at a given heating current it sits below the "
                f"settled one, by an amount that depends on the slew rate")

        points.sort(key=lambda p: (p["heat_mA"] is None, p["heat_mA"] or 0))
        heats = [p["heat_mA"] for p in points if p["heat_mA"] is not None]
        span = [min(heats), max(heats)] if heats else None
        gaps = [b - a for a, b in zip(heats, heats[1:])] if len(heats) > 1 else []
        gap_max = max(gaps) if gaps else None
        # The train and the ramp have to be the same LENGTH. Firing faster does
        # not add resolution once the ramp is over -- every extra shot lands at
        # the destination. Measured: 20 shots at 400 ms spanned 8 s against a
        # ~2.8 s ramp, so 7 covered it and 13 piled up at the top with a 222 mA
        # hole in the middle. The knob for resolution is the SLEW RATE, not the
        # pulse rate.
        if heats:
            top = max(heats)
            at_top = sum(1 for h in heats if h >= top - _AT_TOP_FRAC * top)
            if at_top > max(3, len(heats) // 3):
                notes.append(
                    f"{at_top} of {len(heats)} shots landed within 1% of the "
                    f"top current — the {ramp['train_ms']} ms train outlasted "
                    f"the ramp, so they are a dwell series at the destination, "
                    f"not coverage. Shorten the train (fewer pulses, or a wider "
                    f"spacing with fewer of them) to match the ramp, and slow "
                    f"the slew rate if you want more points across it")
        if span and span[1] - span[0] < 0.5 * (to_ma - from_ma):
            notes.append(
                f"the shots only cover {span[0]}–{span[1]} mA of the "
                f"{from_ma}–{to_ma} mA that was asked for — the train ended "
                f"before the ramp did, or the ramp finished before the train "
                f"started. Adjust num_pulses × inter_pulse_ms against the slew "
                f"rate rather than reading the missing range as flat")
        out = {"ok": not problems, "filament": fil, "points": points,
               "end_state": end_state, "active_s": ramp.get("active_s"),
               "problems": problems, "notes": notes, "thermal_lag": lag,
               "ref_mv": fired.get("ref_mv"),
               "pedestal_ma": float(pedestal_ma), "pedestal": ped,
               "ramp": ramp, "span_ma": span, "gap_max_ma": gap_max,
               "temperature_available": False}
        if save_as:
            out["saved"] = self.save_emission_curves(save_as, {fil: out}, {
                "mode": "ramp", "from_ma": from_ma, "to_ma": to_ma,
                "num_pulses": num_pulses, "inter_pulse_ms": inter_pulse_ms,
                "width_us": width_us, "end_state": end_state,
                "emission_v": self.read_emission_v(),
                "focus_v": self.read_focus_v(), "ref_mv": fired.get("ref_mv")})
        return out

    def _firing_controller(self, fil: int, controller: int | None) -> int:
        """The controller that FIRED this filament -- where its pulse log is.

        The pulse log (and with it the per-pulse heating snapshot, which is the
        x-axis of every emission curve) lives on whichever controller fired the
        pulse, not on the master. This used to read `controller or 1`, i.e.
        always the master: fine while only the master's pulses could be
        measured, and wrong the moment the second controller's envelope is
        wired in -- its snapshots would be looked for on the wrong board,
        found missing, and every point dropped as unpairable.
        """
        if controller is not None:
            return int(controller)
        board = self.filament_to_board(fil)
        return int(board["controller"]) if board else 1

    def _emission_point(self, fil: int, ma: int, *, width_us: int, pulses: int,
                        inter_pulse_ms: int, settle_s: float, timeout_s: float,
                        bg_gap_us, bg_window_us, controller,
                        pedestal_ma: float = 0.0) -> dict:
        """One heating current: promote, settle, fire, pair, average."""
        pt = {"commanded_ma": int(ma), "settled_ma": None, "heat_mA": None,
              "heat_target_mA": None, "heat_unavailable": None,
              "heat_bus_mV": None, "heat_cmd_mV": None,
              "bus_mV": None, "vi_current_mA": None, "r_total_ohm": None,
              "r_drift_frac": None,
              "net_ma": None, "net_ma_sd": None, "charge_mams": None,
              "emission_mams": None,
              "pedestal_ma": round(float(pedestal_ma), 3), "emission_ma": None,
              "n_used": 0, "n_fired": 0, "n_cold": 0, "usable": False,
              "pulses": [], "note": None}

        r = self.active_one(fil, ma, verify=True, timeout_s=timeout_s)
        if r.get("ladder_blocked") or r.get("dead"):
            # Fatal for the whole sweep: the ladder will not let the next,
            # HIGHER point through either.
            pt["note"] = self.describe(r)[:_CAL_REFUSAL_CLIP]
            pt["_fatal"] = f"{ma} mA: {pt['note']}"
            return pt
        h = r.get("heating") or {}
        pt["settled_ma"] = h.get("measured_ma")
        if not h.get("ok"):
            # Not fatal: a filament that cannot hold 2800 mA may still have
            # held 2500, and those points are real. Record and move on.
            pt["note"] = (f"did not reach {ma} mA "
                          f"({h.get('measured_ma')} mA, arrival={h.get('arrival')})")
            return pt
        if settle_s > 0:
            time.sleep(settle_s)

        # Matched V+I, a real INA219 read, which the backend refuses mid-run
        # (it would stall pulses) -- so it has to go either side of the firing,
        # never during it. R_total = V/I is the filament PLUS its leads.
        #
        # TAKEN TWICE, BRACKETING THE SHOTS, because the filament is still
        # heating. The CC loop's "settled" is about CURRENT, not temperature:
        # it holds the current within ~2.6 s while the filament keeps warming
        # for tens of seconds. Measured at 2400 mA, from the moment the loop
        # reported settled: R_total 2.754 -> 3.105 ohm over 8 to 33 s (+12.7%)
        # and emission 1.24 -> 1.45 mA, still climbing at 35 s.
        #
        # That does NOT mean the sweep has to wait -- Richardson is an
        # instantaneous relation, so a (T, I) pair measured together is
        # self-consistent wherever it sits on the transient. What it means is
        # that R has to be measured WITH the shots rather than before them.
        # The bracket gives the mean, and r_drift_frac says how far it moved
        # while they were taken, so a point whose temperature ran away during
        # its own measurement is visible instead of averaged into the curve.
        vi_before = self._vi_pair(fil)

        since = self.pulse_cursor()
        fr = self.fire_single_pulse(
            fil, num_pulses=pulses, width_us=width_us,
            pulse_interval_ms=inter_pulse_ms, max_on_ms=_SHOT_MAX_ON_MS,
            total_ms=max(_TRAIN_TOTAL_MS_MIN, pulses * (inter_pulse_ms + _TRAIN_PULSE_SLACK_MS)),
            controller=controller, trigger="sim",
            timeout_s=_FIRE_TIMEOUT_MARGIN_S + pulses * inter_pulse_ms / _MS_PER_S,
            verify=True, reuse=False, measure=True,
            bg_gap_us=bg_gap_us, bg_window_us=bg_window_us)
        vi_after = self._vi_pair(fil)
        pair = [v for v in (vi_before, vi_after) if v]
        if pair:
            pt["bus_mV"] = round(sum(v[0] for v in pair) / len(pair), 1)
            pt["vi_current_mA"] = round(sum(v[1] for v in pair) / len(pair), 1)
            pt["r_total_ohm"] = round(sum(v[2] for v in pair) / len(pair), _R_DIGITS)
            if len(pair) == 2 and vi_before[2]:
                pt["r_drift_frac"] = round((vi_after[2] - vi_before[2]) / vi_before[2], _R_DIGITS)
                if abs(pt["r_drift_frac"]) > self._R_DRIFT_WARN:
                    pt["note"] = ((pt["note"] + "; ") if pt.get("note") else "") + (
                        f"resistance moved {pt['r_drift_frac'] * _PERCENT_PER_FRAC:+.1f}% across "
                        f"this point's own shots — it is still heating, so its "
                        f"temperature is a mean over a moving target")

        events = fr.get("measured") or []
        pt["_ref_mv"] = fr.get("ref_mv")
        pt["n_fired"] = int(fr.get("fired") or 0)
        if not events:
            pt["note"] = fr.get("error") or "the detector measured no pulse"
            return pt

        # The RP2350's heating snapshots and the STM32's measurements are two
        # INDEPENDENT records of the same shots. Pair them by index only when
        # the counts agree; when they do not, the pairing is a guess and a
        # wrong pairing puts a real emission reading at the wrong heating
        # current -- the one error this whole function exists to avoid. Keep
        # the emission numbers, drop the per-pulse x, and say so.
        log = [rec for rec in (self.shv_pulse_log(self._firing_controller(fil, controller)) or [])
               if rec.get("filament") == fil]
        paired = len(log) == len(events)
        if not paired:
            pt["note"] = (f"{len(log)} firmware snapshot(s) for {len(events)} "
                          f"measured pulse(s) — cannot pair them, so this "
                          f"point has no measured heating current")

        slope = (self.pulse_ma(1.0, fr.get("ref_mv") or _REF_MV_FALLBACK)
                 - self.pulse_ma(0.0, fr.get("ref_mv") or _REF_MV_FALLBACK))
        nets, charges, emis_charges, heats = [], [], [], []
        bus_mvs, cmd_mvs = [], []
        for i, e in enumerate(events):
            rec = log[i] if paired else {}
            heat = rec.get("heat_meas_mA")
            target = rec.get("heat_target_mA")
            if target:
                pt["heat_target_mA"] = target
            if pt["heat_unavailable"] is None:
                pt["heat_unavailable"] = rec.get("heat_meas_unavailable")
            # 20% short of the setpoint = the shot landed during the ramp.
            cold = bool(heat is not None and target and heat < _COLD_SHOT_FRAC * target)
            sigma4 = e.get("bg_sigma4")
            shot = {"heat_mA": heat,
                    "heat_bus_mV": rec.get("heat_bus_mV"),
                    "heat_cmd_mV": rec.get("heat_cmd_mV"),
                    "net_ma": e.get("plateau_net_ma"),
                    "charge_mams": e.get("integral_mams"),
                    "on_us": e.get("on_us"),
                    "bg_ma": e.get("bg_ma"),
                    "sigma_ma": round((sigma4 / 4.0) * slope, 4) if sigma4 else None,
                    "cold": cold,
                    "empty_envelope": bool(e.get("empty_envelope"))}
            # A shot whose net current is under half the pedestal did not
            # conduct (the switch did not close): its "emission" would be a
            # zero minus the pedestal, a legal-looking negative. Kept in the
            # record, excluded from the point like a cold shot. A small
            # negative emission from noise is NOT this -- it stays.
            conducted = not (shot["net_ma"] is not None and pedestal_ma
                             and shot["net_ma"] < 0.5 * pedestal_ma)
            shot["path_conducted"] = conducted
            if shot["net_ma"] is not None and conducted:
                shot["emission_ma"] = round(shot["net_ma"] - pedestal_ma, 3)
            emis_q = self._emission_charge(shot["charge_mams"], pedestal_ma,
                                           shot["on_us"])
            if emis_q is not None and conducted:
                shot["emission_mams"] = emis_q
            pt["pulses"].append(shot)
            if cold:
                pt["n_cold"] += 1
                continue
            if not conducted:
                pt["n_not_conducted"] = pt.get("n_not_conducted", 0) + 1
                continue
            if shot["empty_envelope"] or shot["net_ma"] is None:
                continue
            nets.append(shot["net_ma"])
            if shot["charge_mams"] is not None:
                charges.append(shot["charge_mams"])
            if shot.get("emission_mams") is not None:
                emis_charges.append(shot["emission_mams"])
            if heat is not None:
                heats.append(heat)
            if shot["heat_bus_mV"] is not None:
                bus_mvs.append(shot["heat_bus_mV"])
            if shot["heat_cmd_mV"] is not None:
                cmd_mvs.append(shot["heat_cmd_mV"])

        pt["n_used"] = len(nets)
        if nets:
            pt["net_ma"] = round(sum(nets) / len(nets), 3)
            # The emission proper. Can legitimately be NEGATIVE at the cold end
            # (the pedestal is measured with its own noise, so a point with no
            # emission scatters either side of zero) -- NOT clamped at 0, for
            # the same reason `integral` is signed: flooring it would bias the
            # bottom of the curve upward and bend the Arrhenius slope.
            pt["emission_ma"] = round(pt["net_ma"] - pedestal_ma, 3)
            pt["net_ma_sd"] = round(
                math.sqrt(sum((x - sum(nets) / len(nets)) ** 2
                              for x in nets) / len(nets)), 3)
            pt["usable"] = True
        if charges:
            pt["charge_mams"] = round(sum(charges) / len(charges), 4)
        if emis_charges:
            pt["emission_mams"] = round(sum(emis_charges) / len(emis_charges), 4)
        if bus_mvs:
            pt["heat_bus_mV"] = round(sum(bus_mvs) / len(bus_mvs), 0)
        if cmd_mvs:
            pt["heat_cmd_mV"] = round(sum(cmd_mvs) / len(cmd_mvs), 0)
        if heats:
            pt["heat_mA"] = round(sum(heats) / len(heats), 1)
        elif pt["usable"] and pt["heat_unavailable"] is None and paired:
            pt["heat_unavailable"] = "no snapshot in any paired record"
        if pt["n_cold"]:
            pt["note"] = ((pt["note"] + "; ") if pt["note"] else "") + (
                f"{pt['n_cold']} of {len(pt['pulses'])} pulse(s) fired below "
                f"80% of the setpoint and were excluded")
        return pt

    # ── the emission pedestal ─────────────────────────────────────────────────
    # A fired pulse's net current is NOT all emission: heating-supply noise
    # contributes a floor that has to come off before the numbers mean
    # anything. Measured on this bench at -200 V with the filament too cool to
    # emit, it is ~2.0 mA, and it sat under every point of the first sweeps --
    # between 1500 and 2100 mA of heating, net stayed at 2.0 mA while the
    # filament crossed several hundred K. Left in, it dominates the
    # low-temperature end and bends the Richardson slope while the fit still
    # looks tidy, which is what makes it dangerous. Subtracted, the same points
    # span 0.17 to 8.7 mA.
    #
    # It scales with the emission rail (0.49 mA at -50 V against 1.98 mA at
    # -200 V), so it has to be measured at the voltage the curve will use.
    # It does not change with pulse width (2.13 mA at 500 us against 2.01 mA at
    # 10 ms) or with temperature (STANDBY 2.08 mA against IDLE 1400 mA
    # 2.02 mA) -- both of which this checks, because both must hold for one
    # subtracted number to be correct across a whole sweep.
    #
    # The DC background is a separate, deliberate part of the design and is not
    # this: it cancels out of `net` on its own.

    def _resolve_pedestal(self, pedestal_ma, fil: int, idle_ma: int,
                          controller) -> tuple[float | None, dict]:
        """Decide what to subtract from every pulse, and say where it came from.

            None        compute it from the live rail (the default, and free)
            "measure"   fire at a cold filament and measure it, the old way
            a float     use this, no questions

        Returns (value, info). `value` None means it could not be resolved --
        the caller refuses rather than subtracting 0, because subtracting 0 is
        indistinguishable from a correct subtraction in the output and leaves
        every point ~1-2 mA high.
        """
        if isinstance(pedestal_ma, (int, float)):
            return float(pedestal_ma), {"source": "given",
                                        "pedestal_ma": float(pedestal_ma)}
        if pedestal_ma == "measure":
            ped = self.measure_emission_pedestal(fil, heat_ma=idle_ma,
                                                 controller=controller)
            return ped.get("pedestal_ma"), {"source": "measured", **dict(ped)}
        d = self.diode_path_ma()
        return d.get("ma"), {"source": "diode_formula", **dict(d)}

    @staticmethod
    def _emission_charge(charge_mams, diode_ma, on_us):
        """charge_mams with the diode path's charge removed: diode_ma is a
        constant DC for as long as the switch is closed, so its charge is
        diode_ma * on_us / 1000 (mA*ms). None if any input is -- never the
        uncorrected charge under the corrected name."""
        if charge_mams is None or diode_ma is None or not on_us:
            return None
        return round(charge_mams - diode_ma * on_us / _US_PER_MS, _CHARGE_DIGITS)

    def diode_path_ma(self, emission_v: float | None = None,
                      r_ohm: float | None = None, vf_v=None) -> dict:
        """The current the HV grid's own diode path passes at this rail voltage.

        Every fired pulse carries this on top of the emission, because the same
        MOSFET that gates the emission also puts the sub-board's two diodes and
        its 100 kOhm resistor across the rail for the duration of the pulse:

            I = (|V| - Vf1 - Vf2) / R      0.972 mA at 100 V

        It is NOT emission and has to come off before a pulse current means
        anything. It was originally measured per run (see
        measure_emission_pedestal), which cost four extra firings and a minute;
        it is a deterministic function of the rail, so it is computed now and
        the measurement kept as the cross-check. The two agreed to within 3% at
        50, 100, 150 and 200 V on this bench.

        `emission_v` None reads the rail live -- the voltage ACTUALLY there,
        not the one that was commanded, because a rail sitting low would
        under-subtract by exactly its error.

        Returns {"ok", "ma", "emission_v", "r_ohm", "vf_total_v", "error"}.
        `ma` is None when the rail could not be read or is below the diode
        drop -- never 0.0, which would silently mean "nothing to subtract".
        """
        v = emission_v
        if v is None:
            v = self.read_emission_v()
        vf = sum(vf_v if vf_v is not None else self._MOSFET_VF_V)
        r = float(r_ohm or self._MOSFET_R_OHM)
        out = {"ok": False, "ma": None, "emission_v": v,
               "r_ohm": r, "vf_total_v": vf, "error": None}
        if v is None:
            out["error"] = ("could not read the emission rail, so the diode "
                            "current cannot be computed — a pulse current "
                            "reported without it is high by up to ~2 mA")
            return out
        if abs(v) <= vf:
            out["error"] = (f"rail {v} V is at or below the {vf} V of diode "
                            f"drop, so no current flows through this path")
            out["ma"] = 0.0          # a real zero here, not a missing value
            out["ok"] = True
            return out
        out["ma"] = round((abs(float(v)) - vf) / r * _MA_PER_A, 4)
        out["ok"] = True
        return out

    def measure_emission_pedestal(self, filament: int,
                                  heat_ma: int = _PEDESTAL_HEAT_MA,      # too cool to emit
                                  widths_us=_PEDESTAL_WIDTHS_US,  # the 1/width test
                                  pulses: int = 3,
                                  inter_pulse_ms: int | None = None,   # old name of pulse_interval_ms
                                  controller: int | None = None,
                                  pulse_interval_ms: int | None = None,  # spacing (ms); default
                                                    # SHOT_PULSE_INTERVAL_MS = 500; sim 1..2147483597
                                  ) -> dict:
        """Measure the non-emission part of a fired pulse's net current.

        Fires at `heat_ma` -- cool enough that thermionic emission is
        negligible -- and reports what is left. Also fires at STANDBY, the
        coolest state the hardware offers, as the check that `heat_ma` really
        is cool enough: if the two disagree, the "pedestal" already contains
        emission and subtracting it would remove real signal.

        HV must already be on, at the SAME emission voltage the curve will be
        measured at -- the pedestal scales with the rail (-50 V gave 0.49 mA
        where -200 V gave 1.98 mA). The voltage in force is recorded in the
        result so a later mismatch is visible.

        Returns
            {"ok", "pedestal_ma", "sd_ma", "emission_v",
             "width_independent": bool,   # steady current, not edge charge
             "temperature_independent": bool,  # matches STANDBY
             "by_width": {width_us: mean_ma}, "standby_ma",
             "warnings": [str]}

        `pedestal_ma` is None when the measurement did not hold together; it is
        never a plausible-looking number with the checks quietly failed.
        """
        inter_pulse_ms, _err = self._interval_arg(  # see SHOT/TRAIN_PULSE_INTERVAL_MS
            pulse_interval_ms, inter_pulse_ms, self.SHOT_PULSE_INTERVAL_MS, "inter_pulse_ms")
        if _err:
            return {"ok": False, "error": _err}
        out = {"ok": False, "pedestal_ma": None, "sd_ma": None,
               "emission_v": None, "width_independent": None,
               "temperature_independent": None, "by_width": {},
               "standby_ma": None, "warnings": []}
        hv = self.hv_status()
        if not hv.get("ok") or not hv.get("emission_on"):
            out["warnings"].append(
                "the emission rail is off — the pedestal scales with it, so a "
                "value measured with it off is not the one the curve needs "
                "subtracted")
            return out
        out["emission_v"] = self.read_emission_v()

        def shots(width):
            fr = self.fire_single_pulse(
                filament, num_pulses=pulses, width_us=width,
                pulse_interval_ms=inter_pulse_ms, max_on_ms=_SHOT_MAX_ON_MS,
                total_ms=max(_PEDESTAL_TOTAL_MS_MIN, pulses * (inter_pulse_ms + _PEDESTAL_PULSE_SLACK_MS)),
                controller=controller, trigger="sim",
                timeout_s=_PEDESTAL_TIMEOUT_MARGIN_S + pulses * inter_pulse_ms / _MS_PER_S,
                verify=True, reuse=False, measure=True)
            vals = [e["plateau_net_ma"] for e in (fr.get("measured") or [])
                    if e.get("plateau_net_ma") is not None
                    and not e.get("empty_envelope")]
            return vals

        with self.energised(filament):
            self.sleep_all([filament])
            self.standby_all([filament])
            standby_vals = shots(widths_us[0])
            if standby_vals:
                out["standby_ma"] = round(sum(standby_vals) / len(standby_vals), 3)

            r = self.idle_one(filament, heat_ma, verify=True, timeout_s=_HEAT_SETTLE_TIMEOUT_S)
            if not (r.get("heating") or {}).get("ok"):
                out["warnings"].append(
                    f"could not hold {heat_ma} mA to measure the pedestal at "
                    f"({self.describe(r)[:_PEDESTAL_HOLD_CLIP]})")
                return out
            all_vals = []
            for w in widths_us:
                vals = shots(w)
                if vals:
                    out["by_width"][int(w)] = round(sum(vals) / len(vals), 3)
                    all_vals.extend(vals)

        if not all_vals:
            out["warnings"].append("no pulse was measured")
            return out
        mean = sum(all_vals) / len(all_vals)
        out["pedestal_ma"] = round(mean, 3)
        out["sd_ma"] = round(math.sqrt(sum((x - mean) ** 2 for x in all_vals)
                                       / len(all_vals)), 4)

        # Edge charge would fall as 1/width: 20x the width, 1/20th the mean.
        # A steady current does not move. 10% over the tested span is the line.
        by_w = out["by_width"]
        if len(by_w) >= 2:
            lo, hi = min(by_w.values()), max(by_w.values())
            out["width_independent"] = (hi - lo) <= _PEDESTAL_WIDTH_TOL_FRAC * max(hi, _EPS)
            if not out["width_independent"]:
                out["warnings"].append(
                    f"the pedestal changes with pulse width ({by_w}) — it is not "
                    f"a steady current, so ONE number cannot be subtracted from "
                    f"every width. Measure it at the width the curve uses")
        if out["standby_ma"] is not None and mean > 0:
            # If heat_ma is already emitting, it reads HIGHER than STANDBY.
            out["temperature_independent"] = abs(out["standby_ma"] - mean) <= _PEDESTAL_TEMP_TOL_FRAC * mean
            if not out["temperature_independent"]:
                out["warnings"].append(
                    f"pedestal at {heat_ma} mA ({mean:.3f} mA) differs from "
                    f"STANDBY ({out['standby_ma']} mA) — the filament is already "
                    f"emitting at {heat_ma} mA, so this number is emission plus "
                    f"pedestal. Measure lower")
        out["ok"] = not out["warnings"]
        return out

    # ── temperature from resistance, work function from emission ──────────────
    # Two independent physical relations over the same sweep:
    #
    #   resistance thermometry   tungsten's resistivity is a known function of
    #                            temperature, so R_filament/R_cold gives T
    #   Richardson-Dushman       I = A_eff T^2 exp(-phi/kT), so ln(I/T^2)
    #                            against 1/T is a straight line whose slope is
    #                            -phi/k
    #
    # Neither is usable alone here. Thermometry needs R_filament, and what is
    # measured is R_filament + R_lead -- the leads are outside the INA219's
    # sense point and differ per filament. Richardson needs T. Putting them
    # together makes R_lead the one free parameter: the value that makes the
    # Richardson plot straightest is the lead resistance, and the temperatures
    # fall out of it. That is the whole idea, and it is only as good as the
    # data's conditioning -- see the warnings fit_richardson() emits.

    _W_RHO_POLY = (-0.9680, 1.9274e-2, 7.8260e-6, -1.8517e-9, 2.0790e-13)
    """Tungsten resistivity polynomial, c0 + c1*T + ... + c4*T^4, 300-3600 K.
    Spot-checked against the tabulated values it summarises: 5.47 at 300 K
    (table 5.44-5.6), 24.5 at 1000 (24.9), 57.4 at 2000 (56.7), 94.1 at
    3000 (92.0) -- a few percent at the top end, which matters less than it
    looks because T enters through a RATIO of two values from this same fit.
    source: Desai/Chu/James/Ho, J. Phys. Chem. Ref. Data 13, 1069 (1984).
    unit: uOhm*cm at T in K"""
    _W_RHO_T_MIN = 300.0
    """Lower edge of the resistivity fit's validity.
    source: Desai et al. 1984 (see _W_RHO_POLY). unit: K"""
    _W_RHO_T_MAX = 3600.0
    """Upper edge of the resistivity fit's validity.
    source: Desai et al. 1984 (see _W_RHO_POLY). unit: K"""
    _W_EXPANSION_PER_K = 4.5e-6
    """Linear thermal expansion of tungsten. R = rho*L/A and both L and A
    grow, so the net effect on resistance is a 1/(1+alpha*dT) factor -- about
    1% at 2500 K. Small, but free to include.
    source: nominal handbook value for tungsten. unit: 1/K"""
    _W_MELT_K = 3695.0
    """Tungsten melts here; a fit that lands near it is reporting that the
    inputs are wrong, not that the filament is about to melt.
    source: handbook melting point of tungsten. unit: K"""
    _BOLTZMANN_EV_PER_K = 8.617333262e-5
    """Boltzmann constant.
    source: CODATA 2018. unit: eV/K"""

    @classmethod
    def tungsten_resistivity(cls, t_k: float) -> float:
        """Tungsten resistivity (uOhm*cm) at `t_k` kelvin, 300-3600 K."""
        t = float(t_k)
        c = cls._W_RHO_POLY
        return c[0] + t * (c[1] + t * (c[2] + t * (c[3] + t * c[4])))

    @classmethod
    def tungsten_temperature(cls, r_ratio: float, t_ref_k: float = _T_REF_K
                             ) -> float | None:
        """Invert the resistance ratio R(T)/R(t_ref_k) to a temperature (K).

        Returns None when the ratio falls outside what 300-3600 K can produce
        -- a ratio below 1 means the "hot" resistance came out under the cold
        one, which is an input error (usually too large an R_lead), and
        returning some clamped edge temperature for it would hide exactly the
        thing the caller needs to see.
        """
        ratio = float(r_ratio)
        if not (ratio > 0) or not math.isfinite(ratio):
            return None

        def model(t):
            # Thermal expansion lengthens the filament and thickens it; the net
            # is a 1/(1+alpha*dT) factor on resistance.
            exp = 1.0 + cls._W_EXPANSION_PER_K * (t - t_ref_k)
            return (cls.tungsten_resistivity(t) /
                    cls.tungsten_resistivity(t_ref_k) / exp)

        return cls._invert_monotonic(model, ratio)

    @classmethod
    def _invert_monotonic(cls, model, target: float) -> float | None:
        """T in [_W_RHO_T_MIN, _W_RHO_T_MAX] with model(T) == target, for a model
        that rises with T there; None when target is outside model's range
        (never a clamped edge temperature). Bisection, _BISECT_ITERS steps."""
        lo, hi = cls._W_RHO_T_MIN, cls._W_RHO_T_MAX
        if target < model(lo) or target > model(hi):
            return None
        for _ in range(_BISECT_ITERS):
            mid = 0.5 * (lo + hi)
            if model(mid) < target:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    WORK_FUNCTION_EV = 4.5
    """Nominal work function. Pure tungsten. Used as an INPUT rather than
    fitted, because fitting it and the lead resistance together is what
    leaves both undetermined -- see solve_lead_resistance().
    source: handbook work function of tungsten (design choice: nominal 4.5).
    unit: eV"""

    @classmethod
    def emission_temperature(cls, emission_ma: float,
                             a_eff_ma_per_k2: float,
                             work_function_ev: float = WORK_FUNCTION_EV
                             ) -> float | None:
        """Invert Richardson-Dushman for T: solve I = A_eff*T^2*exp(-phi/kT).

        Returns None when no temperature in 300-3600 K produces this current --
        a non-positive current, or one outside what the given A_eff and phi can
        make. None, not a clamped edge value: an emission reading that the
        model cannot account for is a fact about the inputs, and a temperature
        returned for it would be read as a measurement.
        """
        i = float(emission_ma)
        if not (i > 0) or not (a_eff_ma_per_k2 > 0):
            return None

        def model(t):
            return a_eff_ma_per_k2 * t * t * math.exp(
                -work_function_ev / (cls._BOLTZMANN_EV_PER_K * t))

        return cls._invert_monotonic(model, i)

    @classmethod
    def filament_temperature(cls, *,
                             r_total_ohm: float | None = None,
                             r_lead_ohm: float = 0.0,
                             r_cold_ohm: float = _R_COLD_OHM,
                             t_ref_k: float = _T_REF_K,
                             emission_ma: float | None = None,
                             a_eff_ma_per_k2: float | None = None,
                             work_function_ev: float = WORK_FUNCTION_EV) -> dict:
        """Filament temperature, by whichever of the two routes you can feed.

            ct.filament_temperature(r_total_ohm=3.30, r_lead_ohm=0.20)
            ct.filament_temperature(emission_ma=2.79, a_eff_ma_per_k2=120.)
            ct.filament_temperature(r_total_ohm=3.30, r_lead_ohm=0.20,
                                    emission_ma=2.79, a_eff_ma_per_k2=120.)

        RESISTANCE route. `R_filament = r_total_ohm - r_lead_ohm`, then
        `R_filament / r_cold_ohm` inverted through tungsten's resistivity.
        Needs the lead resistance, which the INA219 cannot separate out (it
        sits upstream of the leads), and is SENSITIVE to it -- about -59 K per
        +0.1 ohm on this bench.

        EMISSION route. Richardson-Dushman inverted at a GIVEN work function.
        Needs `a_eff_ma_per_k2`, which folds in the emitting area, so it is a
        per-filament constant that has to come from a fit. Completely
        independent of the lead resistance, which is what makes the pair
        useful: where the two disagree, the lead resistance is wrong. That is
        what solve_lead_resistance() exploits.

        Returns every field always, None where an input was missing -- never a
        silent fallback from one route to the other:

            {"t_resistance_K", "t_emission_K", "delta_K",   # emission - resistance
             "r_filament_ohm", "r_ratio", "inputs": {...}, "notes": [str]}
        """
        out = {"t_resistance_K": None, "t_emission_K": None, "delta_K": None,
               "r_filament_ohm": None, "r_ratio": None, "notes": [],
               "inputs": {"r_total_ohm": r_total_ohm, "r_lead_ohm": r_lead_ohm,
                          "r_cold_ohm": r_cold_ohm, "t_ref_k": t_ref_k,
                          "emission_ma": emission_ma,
                          "a_eff_ma_per_k2": a_eff_ma_per_k2,
                          "work_function_ev": work_function_ev}}
        if r_total_ohm is not None:
            r_fil = float(r_total_ohm) - float(r_lead_ohm)
            out["r_filament_ohm"] = round(r_fil, _R_DIGITS)
            if r_fil <= 0:
                out["notes"].append(
                    f"lead resistance {r_lead_ohm} ohm is at or above the "
                    f"measured total {r_total_ohm} ohm — nothing is left for "
                    f"the filament")
            else:
                ratio = r_fil / float(r_cold_ohm)
                out["r_ratio"] = round(ratio, 4)
                t = cls.tungsten_temperature(ratio, t_ref_k)
                out["t_resistance_K"] = None if t is None else round(t, 1)
                if t is None:
                    out["notes"].append(
                        f"resistance ratio {ratio:.3f} is outside what "
                        f"300-3600 K tungsten produces" + (
                            " — below 1, so the hot resistance came out under "
                            "the cold one (r_lead_ohm too large)"
                            if ratio < 1 else ""))
        if emission_ma is not None and a_eff_ma_per_k2:
            t = cls.emission_temperature(emission_ma, a_eff_ma_per_k2,
                                         work_function_ev)
            out["t_emission_K"] = None if t is None else round(t, 1)
            if t is None:
                out["notes"].append(
                    f"{emission_ma} mA is outside what phi={work_function_ev} eV "
                    f"and A_eff={a_eff_ma_per_k2} produce over 300-3600 K")
        elif emission_ma is not None:
            out["notes"].append(
                "emission route needs a_eff_ma_per_k2 — it folds in the "
                "emitting area, so it is per filament and comes from a fit "
                "(fit_richardson()'s richardson_a_eff_ma_per_k2)")
        if out["t_resistance_K"] is not None and out["t_emission_K"] is not None:
            out["delta_K"] = round(out["t_emission_K"] - out["t_resistance_K"], 1)
        return out

    def solve_lead_resistance(self, result: dict,
                              work_function_ev: float = WORK_FUNCTION_EV,
                              r_cold_ohm: float = _R_COLD_OHM,
                              r_lead_min: float = _SOLVE_R_LEAD_MIN_OHM,
                              r_lead_max: float = _SOLVE_R_LEAD_MAX_OHM,
                              min_snr: float = _MIN_SNR,
                              t_ref_k: float = _T_REF_K) -> dict:
        """The lead resistance implied by a KNOWN work function.

        Fitting phi and R_lead together leaves both undetermined -- the
        Richardson line stays straight across a wide band of R_lead because
        shifting it rescales every temperature and the slope absorbs that
        (measured: r^2 0.99860 -> 0.99846 across 0 to 0.40 ohm while phi went
        4.115 -> 3.205 eV). Fixing phi removes that freedom: the slope is then
        -phi/k, R_lead is the only thing that can change the slope, and it has
        a unique solution.

        So this is the same fit run backwards. It brackets and bisects for the
        R_lead whose fitted slope equals -work_function_ev/k.

            s = ct.solve_lead_resistance(curve)            # phi = 4.5 eV
            print(s["r_lead_ohm"], s["temperatures_K"])

        `r_lead_min` is allowed to be NEGATIVE on purpose. A negative solution
        is not a lead resistance -- it is the measurement telling you that
        `r_cold_ohm` or the assumed phi is wrong, and clamping it at 0 would
        hide that behind a plausible-looking answer.

        Returns
            {"ok", "r_lead_ohm", "work_function_ev", "physical": bool,
             "bracketed": bool, "r_squared", "richardson_a_eff_ma_per_k2",
             "temperatures_K": [...], "points": [...], "warnings": [str]}
        """
        target = float(work_function_ev)

        def phi_at(rl):
            f = self.fit_richardson(result, r_cold_ohm=r_cold_ohm,
                                    r_lead_ohm=rl, min_snr=min_snr,
                                    t_ref_k=t_ref_k)
            return f["work_function_eV"] if f.get("ok") else None

        lo, hi = float(r_lead_min), float(r_lead_max)
        p_lo, p_hi = phi_at(lo), phi_at(hi)
        # Walk the ends inward until both are computable -- an R_lead that
        # drives a point below the cold resistance has no fit at all.
        step = (hi - lo) / _LEAD_WALK_STEPS
        while p_lo is None and lo < hi:
            lo += step
            p_lo = phi_at(lo)
        while p_hi is None and hi > lo:
            hi -= step
            p_hi = phi_at(hi)
        warnings: list[str] = []
        if p_lo is None or p_hi is None:
            return {"ok": False, "r_lead_ohm": None,
                    "work_function_ev": target, "physical": False,
                    "bracketed": False, "warnings": [
                        f"no lead resistance in [{r_lead_min}, {r_lead_max}] ohm "
                        f"gives a fit at all — check r_cold_ohm and the "
                        f"measured voltages"], "points": [], "temperatures_K": []}
        # phi falls monotonically with R_lead, so the target must sit between
        # the two ends for a solution to exist.
        if not (min(p_lo, p_hi) <= target <= max(p_lo, p_hi)):
            return {"ok": False, "r_lead_ohm": None,
                    "work_function_ev": target, "physical": False,
                    "bracketed": False, "warnings": [
                        f"phi = {target} eV is not reachable: over R_lead "
                        f"{lo:.3f} to {hi:.3f} ohm the fitted work function only "
                        f"spans {min(p_lo, p_hi):.3f} to {max(p_lo, p_hi):.3f} eV. "
                        f"Either the cold resistance ({r_cold_ohm} ohm) is wrong, "
                        f"or this cathode is not a {target} eV emitter"],
                    "points": [], "temperatures_K": [],
                    "phi_range_eV": [round(min(p_lo, p_hi), 4),
                                     round(max(p_lo, p_hi), 4)]}
        for _ in range(_LEAD_BISECT_ITERS):
            mid = 0.5 * (lo + hi)
            p_mid = phi_at(mid)
            if p_mid is None:
                break
            if (p_mid - target) * (p_lo - target) > 0:
                lo, p_lo = mid, p_mid
            else:
                hi, p_hi = mid, p_mid
        r_lead = 0.5 * (lo + hi)
        f = self.fit_richardson(result, r_cold_ohm=r_cold_ohm, r_lead_ohm=r_lead,
                                min_snr=min_snr, t_ref_k=t_ref_k)
        if not f.get("ok"):
            return {"ok": False, "r_lead_ohm": round(r_lead, _R_DIGITS),
                    "work_function_ev": target, "physical": r_lead >= 0,
                    "bracketed": True, "points": [], "temperatures_K": [],
                    "warnings": f.get("warnings") or ["fit failed at the solution"]}
        physical = r_lead >= 0
        if not physical:
            warnings.append(
                f"the solution is NEGATIVE ({r_lead:.4f} ohm), which no wiring "
                f"can be. At phi = {target} eV the data wants LESS resistance "
                f"than the INA219 measures, so one of the two assumptions is "
                f"off: r_cold_ohm = {r_cold_ohm} ohm, or the work function "
                f"itself. It is not a lead resistance")
        warnings.extend(w for w in (f.get("warnings") or [])
                        if "lead resistance" not in w and "scan edge" not in w)
        temps = [p["T_K"] for p in f["points"]]
        return {"ok": True, "r_lead_ohm": round(r_lead, _R_DIGITS),
                "work_function_ev": target, "physical": physical,
                "bracketed": True,
                "r_squared": f["r_squared"],
                "richardson_a_eff_ma_per_k2": f["richardson_a_eff_ma_per_k2"],
                "r_cold_ohm": r_cold_ohm,
                "temperatures_K": [round(t, 1) for t in temps],
                "n_points": f["n_points"], "dropped": f.get("dropped"),
                "points": f["points"], "warnings": warnings}

    def fit_richardson(self, result: dict,
                       r_cold_ohm: float = _R_COLD_OHM,    # filament at t_ref_k
                       r_lead_ohm: float | None = None,  # None = fit it
                       r_lead_min: float = 0.0,
                       r_lead_max: float = _FIT_R_LEAD_MAX_OHM,
                       r_lead_step: float = _FIT_R_LEAD_STEP_OHM,
                       t_ref_k: float = _T_REF_K,
                       min_snr: float = _MIN_SNR) -> dict:
        """Fit Richardson-Dushman to an emission_vs_heating() result, solving
        for the lead resistance and the per-point temperature together.

            r = ct.emission_vs_heating(8, start_ma=2200, step_ma=50)
            f = ct.fit_richardson(r)
            print(f)

        HOW. Each point gives a measured R_total = V_bus/I_heat, which is the
        filament in series with its leads. For a trial R_lead:

            R_fil = R_total - R_lead  ->  R_fil/r_cold_ohm  ->  T (tungsten)
            ln(I_emission / T^2)  vs  1/T   ->  straight line, slope -phi/k

        R_lead is scanned over [r_lead_min, r_lead_max] and the value giving
        the best least-squares line wins. `r_lead_ohm` pins it instead of
        fitting, for when it is known independently.

        WHAT IT WILL NOT DO. This does not report a temperature it cannot
        justify. The fit is checked and the result carries `trustworthy` plus a
        `warnings` list; a high r^2 on four points is not evidence on its own,
        because ln(I/T^2) vs 1/T is nearly straight for a WIDE range of R_lead
        over a narrow temperature span. What decides it:

          * `r_lead_plateau_ohm` -- the width of the R_lead band whose fit is
            within 1% of the best. Wide means R_lead is NOT determined by this
            data, whatever the argmax says. This is the number to read first.
          * an optimum at a scan EDGE means unconstrained, not "0.40".
          * `work_function_eV` outside 1.5-6.0 eV means the model does not fit
            the data, however straight the line looks. Pure tungsten is
            ~4.55 eV, thoriated ~2.6 eV, oxide ~1-2 eV.
          * temperatures near tungsten's 3695 K melting point, or points where
            R_fil came out below the cold resistance (ratio < 1), which means
            R_lead was over-subtracted.

        Returns
            {"ok", "trustworthy", "warnings": [str],
             "r_lead_ohm", "r_lead_fitted": bool, "r_lead_plateau_ohm",
             "r_lead_at_edge": bool,
             "work_function_eV", "richardson_a_eff", "r_squared", "n_points",
             "points": [{heat_mA, r_total_ohm, r_fil_ohm, r_ratio, T_K,
                         net_ma, ln_i_over_t2, inv_T, residual}],
             "scan": [{r_lead_ohm, r_squared, work_function_eV}]}
        """
        warnings: list[str] = []
        # `emission_ma` is net MINUS the pedestal; `net_ma` still has it in.
        # Fitting the uncorrected current is what bends the Arrhenius slope
        # while leaving the line looking straight, so a curve that carries no
        # correction says so rather than quietly using the wrong column.
        field = "emission_ma"
        if not any("emission_ma" in p for p in (result.get("points") or [])):
            field = "net_ma"
            warnings.append(
                "this curve carries no pedestal correction, so the fit is "
                "running on raw net current — the non-emission floor (~2 mA on "
                "this bench) dominates the cold end and flattens the slope. "
                "Re-measure with emission_vs_heating()'s default pedestal "
                "handling")
        # Points at or below zero emission carry no information for a log fit
        # and are dropped, not clamped -- they are the cold end scattering
        # around zero, which is the correct behaviour of a subtracted pedestal.
        #
        # So are points that are positive but not SIGNIFICANTLY positive. A log
        # fit treats 0.015 mA and 0.085 mA as a factor of 5.7 apart when both
        # are the same zero seen through noise, and a handful of those at the
        # cold end drags the slope through them: on this bench, keeping every
        # positive point took r^2 from 0.998 to 0.891 and moved the work
        # function from 4.12 to 2.41 eV.
        #
        # min_snr is 5, not 3, from the same bench: at 3 sigma two points
        # survived whose residuals were 3-5x every other point's, and r^2 went
        # 0.9986 -> 0.9795. At 5 and at 8 the surviving set is identical, so 5
        # is inside a plateau rather than tuned to a number. Dropped points are
        # reported under `dropped` -- silently trimming a fit is how a fit stops
        # meaning anything.
        ped_sd = ((result.get("pedestal") or {}).get("sd_ma")
                  if isinstance(result.get("pedestal"), dict) else None)
        pts, weak = [], []
        for p in (result.get("points") or []):
            if not (p.get("usable") and p.get("r_total_ohm")
                    and p.get(field) is not None):
                continue
            # The emission is a difference of two measured things, so its
            # uncertainty is both of theirs.
            sd = math.sqrt((p.get("net_ma_sd") or 0.0) ** 2
                           + (ped_sd or 0.0) ** 2) or None
            if p[field] <= 0 or (sd and p[field] < min_snr * sd):
                weak.append({"commanded_ma": p.get("commanded_ma"),
                             field: p[field], "sigma_ma": sd})
                continue
            pts.append(p)
        if weak:
            warnings.append(
                f"{len(weak)} point(s) dropped as indistinguishable from the "
                f"pedestal at {min_snr:g} sigma (up to "
                f"{max(w[field] for w in weak):.3f} mA) — they are the cold end "
                f"of the sweep, where the filament is not yet emitting "
                f"measurably. This is expected, not a fault; see `dropped`")
        if len(pts) < 3:
            return {"ok": False, "trustworthy": False, "n_points": len(pts),
                    "warnings": warnings + [
                        f"only {len(pts)} point(s) carry both a resistance and a "
                        f"positive emission current — a two-parameter line needs "
                        f"at least 3, and realistically 6+ over as wide a "
                        f"temperature span as the filament tolerates"],
                    "points": [], "scan": []}

        def line(r_lead):
            """Least-squares ln(I/T^2) vs 1/T at this lead resistance.
            Returns (r2, slope, intercept, rows) or None if any point is
            unphysical there."""
            xs, ys, rows = [], [], []
            for p in pts:
                r_fil = p["r_total_ohm"] - r_lead
                if r_fil <= 0:
                    return None
                ratio = r_fil / r_cold_ohm
                t_k = self.tungsten_temperature(ratio, t_ref_k)
                if t_k is None:
                    return None
                x = 1.0 / t_k
                y = math.log(p[field] / (t_k * t_k))
                xs.append(x)
                ys.append(y)
                rows.append({"heat_mA": p.get("heat_mA"),
                             "commanded_ma": p.get("commanded_ma"),
                             "r_total_ohm": p["r_total_ohm"],
                             "r_fil_ohm": round(r_fil, _R_DIGITS),
                             "r_ratio": round(ratio, 4),
                             "T_K": round(t_k, 1),
                             "net_ma": p.get("net_ma"),
                             "emission_ma": p[field],
                             "inv_T": x, "ln_i_over_t2": y})
            fit = fit_line(xs, ys)
            if fit.sxx <= 0 or fit.syy <= 0:
                return None
            slope, intercept, r2 = fit.slope, fit.intercept, fit.r2
            for row, x, y in zip(rows, xs, ys):
                row["residual"] = round(y - (intercept + slope * x), _R_DIGITS)
            return r2, slope, intercept, rows

        scan: list[dict] = []
        if r_lead_ohm is None:
            steps = int(round((r_lead_max - r_lead_min) / r_lead_step))
            for i in range(steps + 1):
                rl = r_lead_min + i * r_lead_step
                got = line(rl)
                if got is None:
                    continue
                r2, slope, _icept, _rows = got
                scan.append({"r_lead_ohm": round(rl, _R_DIGITS), "r_squared": r2,
                             "work_function_eV": -slope * self._BOLTZMANN_EV_PER_K})
            if not scan:
                return {"ok": False, "trustworthy": False, "n_points": len(pts),
                        "warnings": [
                            f"no lead resistance in [{r_lead_min}, {r_lead_max}] "
                            f"ohm makes the data physical — every trial left a "
                            f"filament resistance below the {r_cold_ohm} ohm cold "
                            f"value or outside the 300-3600 K tungsten range. "
                            f"Check r_cold_ohm and the measured voltages."],
                        "points": [], "scan": []}
            best = max(scan, key=lambda s: s["r_squared"])
            r_lead = best["r_lead_ohm"]
            fitted = True
        else:
            r_lead, fitted = float(r_lead_ohm), False

        got = line(r_lead)
        if got is None:
            return {"ok": False, "trustworthy": False, "n_points": len(pts),
                    "warnings": [f"R_lead {r_lead} ohm leaves at least one point "
                                 f"unphysical (filament resistance <= 0, or a "
                                 f"ratio outside the tungsten table)"],
                    "points": [], "scan": scan}
        r2, slope, intercept, rows = got
        phi = -slope * self._BOLTZMANN_EV_PER_K
        a_eff = math.exp(intercept)      # mA/K^2, geometry folded in

        # ---- is this worth believing? ---------------------------------------
        plateau = None
        at_edge = False
        if fitted and scan:
            # The band of R_lead whose fit is within 1% of the best. ln(I/T^2)
            # vs 1/T stays nearly straight across a wide range of R_lead when
            # the temperature span is narrow, so a high r^2 says almost nothing
            # on its own -- the WIDTH of this band is what says whether the
            # data actually pins R_lead down.
            good = [s["r_lead_ohm"] for s in scan
                    if s["r_squared"] >= _PLATEAU_R2_FRAC * max(x["r_squared"] for x in scan)]
            plateau = round(max(good) - min(good), 4)
            at_edge = (min(good) <= r_lead_min + r_lead_step
                       or max(good) >= r_lead_max - r_lead_step)
            if at_edge:
                warnings.append(
                    f"the best-fit lead resistance runs into the scan edge "
                    f"[{r_lead_min}, {r_lead_max}] ohm — the data does not "
                    f"bracket it, so {r_lead} ohm is where the scan stopped, "
                    f"not where the data points")
            if plateau > _PLATEAU_MAX_OHM:
                warnings.append(
                    f"lead resistance is NOT determined by this data: every "
                    f"value across a {plateau:.3f} ohm band fits within 1% of "
                    f"the best. Widen the heating range (more points, lower "
                    f"start_ma) before quoting {r_lead} ohm")
        if not _PHI_MIN_EV <= phi <= _PHI_MAX_EV:
            warnings.append(
                f"work function {phi:.2f} eV is outside the 1.5-6.0 eV range "
                f"any real cathode occupies (tungsten 4.55, thoriated ~2.6, "
                f"oxide ~1-2) — the straight line is fitting something that is "
                f"not Richardson emission")
        temps = [row["T_K"] for row in rows]
        if max(temps) > self._W_MELT_K * _MELT_WARN_FRAC:
            warnings.append(
                f"peak temperature {max(temps):.0f} K is within 5% of "
                f"tungsten's {self._W_MELT_K:.0f} K melting point — that is an "
                f"input error, not a measurement")
        span = max(temps) - min(temps)
        if span < _MIN_T_SPAN_K:
            warnings.append(
                f"the points span only {span:.0f} K; an Arrhenius slope over "
                f"so short a lever arm is dominated by noise. Extend the sweep "
                f"downward (lower start_ma) rather than adding points at the top")
        if r2 < _MIN_R2:
            warnings.append(f"r^2 {r2:.4f} — the points are not on a line; "
                            f"the emission may be space-charge limited rather "
                            f"than temperature limited (check that emission "
                            f"still varies strongly with heating current)")

        # HOW MUCH THE ANSWER DEPENDS ON R_lead. The Richardson line stays
        # straight across a wide range of lead resistance -- shifting R_lead
        # rescales every temperature in nearly the same way, and an Arrhenius
        # slope absorbs that -- so r^2 cannot choose between them, while phi and
        # T move a lot. Measured here: r^2 0.99807 -> 0.99766 across 0 to 0.30
        # ohm while phi went 4.12 -> 3.41 eV. That makes these derivatives, not
        # the fitted R_lead, the useful output: they are what turns an R_lead
        # measured on the I-V side into a temperature and a work function.
        sens = {}
        for delta in _SENS_DELTAS_OHM:
            lo_fit, hi_fit = line(max(0.0, r_lead - delta)), line(r_lead + delta)
            if lo_fit and hi_fit:
                d_phi = ((-hi_fit[1] * self._BOLTZMANN_EV_PER_K)
                         - (-lo_fit[1] * self._BOLTZMANN_EV_PER_K))
                lo_t = sum(r["T_K"] for r in lo_fit[3]) / len(lo_fit[3])
                hi_t = sum(r["T_K"] for r in hi_fit[3]) / len(hi_fit[3])
                # NOT `span` -- that name already holds the temperature
                # span used for the warnings above, and reusing it here
                # silently reported every fit as spanning 0 K.
                probe = (r_lead + delta) - max(0.0, r_lead - delta)
                sens = {"d_work_function_eV_per_ohm": round(d_phi / probe, 3),
                        "d_mean_T_K_per_ohm": round((hi_t - lo_t) / probe, 1),
                        "probe_delta_ohm": delta}

        return {"ok": True,
                "trustworthy": not warnings,
                "warnings": warnings,
                "dropped": weak,
                "sensitivity_to_r_lead": sens,
                "emission_field": field,
                "r_lead_ohm": round(r_lead, _R_DIGITS),
                "r_lead_fitted": fitted,
                "r_lead_plateau_ohm": plateau,
                "r_lead_at_edge": at_edge,
                "r_cold_ohm": r_cold_ohm,
                "work_function_eV": round(phi, 4),
                "richardson_a_eff_ma_per_k2": a_eff,
                "r_squared": round(r2, _R2_DIGITS),
                "temperature_span_K": round(span, 1),
                "n_points": len(rows),
                "points": rows,
                "scan": scan}
