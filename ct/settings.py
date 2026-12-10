"""Every CT_* setting of the backend and the client -- its name, default and meaning,
defined ONCE, and the one place the code reads them.

Where a value comes from (unchanged): the rig's state/rig_env.toml [env],
applied to the process environment at start-up by ct/rig_env.py (the file
wins), or the environment the backend was started with. Until 2026-12-10 ~50
places read os.environ themselves and repeated the defaults (the port 8770
eight times, the pulse shunt 4.7 ohm in the client and in the server).

get() returns the TEXT, exactly what os.environ.get(name, default) returned
before -- callers keep their own conversion and comparisons ("1" / "0") --
so moving a read here changes no behaviour. A name that is not registered is
refused: a typo must not silently read nothing.
"""
from __future__ import annotations

import os

_UNSET = object()
"""Marker: get() was not given a fallback."""

REGISTRY: dict[str, tuple[str | None, str]] = {
    # name: (default text, or None = unset; meaning)
    # -- where the backend listens / what it reaches ------------------------
    "CT_GUI_HOST": ("0.0.0.0", "Interface the backend binds (0.0.0.0 = all; 127.0.0.1 = this machine only)."),
    "CT_GUI_PORT": ("8770", "The backend's HTTP port. control2 sets 8780: 8770 there is the Spellman backend."),
    "CT_SPELLMAN_WS": ("ws://control2:8770", "Spellman V/I + vacuum relay (read-only websocket)."),
    "CT_LESKER_WS": ("ws://raspberrypi5:8769", "Lesker vacuum gauge on the Pi (read-only websocket)."),
    "CT_GMC_WS": ("ws://raspberrypi5:8771", "GMC Geiger counter on the Pi (read-only websocket)."),
    "CT_STATE_DIR": (None, "Directory of the backend's state files; unset = <repo>/state."),
    # -- board constants (set per rig in state/rig_env.toml) ------------------
    "CT_PULSE_R_SENSE_OHM": ("4.7", "Pulse current shunt: 4.7 ohm old HV board, 2.55 ohm v3 (2x 5.1 in parallel). unit: ohm."),
    "CT_PULSE_ADC_VREF_V": ("3.3", "STM32 ADC reference (VREF+): 3.3 V VDDA, 2.048 V once VREFBUF drives it. unit: V."),
    "CT_HV_LOAD_BOARDS": ("12", "Sub-boards whose 204 k load the emission rail feeds (HV guard baseline). unit: boards."),
    "CT_VG_FEEDBACK_CONTROLLERS": ("", "Controllers (comma list, 1-based) whose second 165 carries MOSFET Vg feedback."),
    "CT_VCAP_MV": ("9500", "Voltage cap the backend keeps on every board (the user's choice 2026-10-27). unit: mV."),
    "CT_IDLE_MA": ("1200", "IDLE heating current the GUI starts with (Heating 'idle A', Idle all). unit: mA."),
    # -- download pipeline ----------------------------------------------------
    "CT_DL_WINDOW": ("8", "Schedule download: frames in flight. unit: frames."),
    "CT_DL_TIMEOUT": ("2.5", "Schedule download: per-frame timeout. unit: s."),
    "CT_DL_PIPELINE": (None, "Set (any value) to force the pipelined download path."),
    # -- guards ---------------------------------------------------------------
    "CT_HV_GUARD": ("1", "HV guard on (1) / off (0)."),
    "CT_GRID_SWEEP_S": ("1.0", "Grid-switch sweep period. unit: s."),
    "CT_SPELLMAN_TRIP_SIGMA": (None, "Spellman over-current threshold in sigmas; unset = the watch's default."),
    "CT_VACUUM_INTERLOCK": ("1", "Vacuum interlock on (1) / off (0)."),
    "CT_VACUUM_LIMIT_TORR": ("2.5e-5", "Vacuum limit when none was set from the GUI. unit: Torr."),
    "CT_VACUUM_MISSING_TRIP_S": ("10", "No vacuum reading this long counts as over the limit. unit: s."),
    "CT_SLEW_PCT": (None, "Voltage-ramp slew as % of every ceiling; unset = the rig's SLEW_RIG."),
    "CT_SLEW_KEEP": (None, "0 = do not write the slew rates back to the controllers."),
    # -- logs kept on disk ----------------------------------------------------
    "CT_SERIES_RAW_HOURS": ("168", "Raw series CSVs kept this long (one week). unit: h."),
    "CT_POWER_KEEP_HOURS": ("168", "Power logs kept this long (one week). unit: h."),
    # -- update / restart -----------------------------------------------------
    "CT_UPDATE_REPO": ("civerjia/ct_gui", "GitHub repository the backend updates from."),
    "CT_UPDATE_BRANCH": ("main", "Branch it updates from."),
    "CT_UPDATE_CHECK_S": ("420", "Between GitHub update checks. unit: s."),
    "CT_AUTO_UPDATE": ("1", "Apply a published update by itself once the rig is quiet (1) or not (0)."),
    "CT_AUTO_UPDATE_QUIET_S": ("300", "The rig must have been quiet this long before an automatic update. unit: s."),
    "CT_NO_AUTO_UPDATE": (None, "Set to skip the update check (tests, a development copy)."),
    "CT_NO_AUTO_INSTALL": (None, "Set to skip installing missing Python packages at start-up."),
    "CT_NO_AUTO_CONNECT": (None, "Set to skip connecting to the controllers at start-up (tests)."),
    # -- figures ------------------------------------------------------------
    "CT_PLOT_DPI": ("160", "Resolution of the saved emission plots. unit: dpi."),
    # -- process flags (set by the backend for the process it starts) --------
    "CT_AUTOUPDATE_TRIED": (None, "Process flag: this start already restarted once for an update."),
    "CT_RESTART_CHILD": (None, "Process flag: this process is the child of the one that owns the window."),
    "CT_RESTART_AS_CHILD": (None, "Take the Windows restart-as-child path on any OS (tests)."),
    "CT_CLIENT_LOCAL": (None, "1 = CTClient runs in this process instead of as a proxy to the backend."),
}
"""Every CT_* setting: default text (None = unset) and what it does."""


def get(name: str, fallback=_UNSET) -> str | None:
    """The setting's text: the environment (rig_env.toml is applied to it at
    start-up), else `fallback` if given, else the registered default. Same
    value as os.environ.get(name, default) was."""
    if name not in REGISTRY:
        raise KeyError(f"{name} is not a registered ct setting (ct/settings.py REGISTRY)")
    # codegate: allow settings-in-code -- the one reader: rig_env.toml reaches the code through the environment (ct/rig_env.py), as do the launcher's and the backend's own process flags
    value = os.environ.get(name)
    if value is not None:
        return value
    return REGISTRY[name][0] if fallback is _UNSET else fallback
