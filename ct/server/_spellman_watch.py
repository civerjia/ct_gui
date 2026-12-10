"""backend: the Spellman 60 kV supply's arcs and over-current, from its
read-only stream. Pure logic -- no I/O, no hardware; the HV guard acts on
what it returns.

control2's spellman_backend broadcasts GetStatus / GetkVMonitor /
GetmAMonitor about 4 times a second (measured 2026-10-29: 0.22 s median).
Nothing is ever sent to the supply: other programs drive it.

What it looks like (2026-10-29 11:01-11:12, 60-65 kV, 22 arcs in 11 min):
  ordinary arc   ONE reading with the kV at 2-40 kV and/or the mA at
                 0.5-2.4 mA, the next reading back at the set voltage. The
                 supply recovers by itself, so does this: it is recorded,
                 nothing is switched.
  big arc        the kV NOT back within BIG_ARC_S (5 s) and not climbing
                 (low and flat, or no readings at all), or System Fault. HV Ray On stays 1 through
                 those, so the status cannot tell one. HV guard trip; our HV
                 comes back once the Spellman is stable.
  over-current   the mA over mean + k sigma of its quiet readings for more than HOLD_S
                 while nothing is pulsing: something is emitting that should
                 not be (a grid switch on, a hot filament) -- HV guard trip.
A ramp-down is not an arc: an arc opens only on a drop of more than 10 %
AND ARC_KV_MIN_DROP kV between two consecutive readings.

The mA baseline is learned all the time from quiet readings (no pulse, no
arc) over BASE_WINDOW_S, never above BASE_CAP_MA: a fault present from the
start may not be learned as normal.
"""
from __future__ import annotations

import collections
import statistics
import threading

ARC_KV_FRAC = 0.90
"""a reading under this fraction of the one before = an arc starts ...
source: Spellman arcs 2026-10-29. unit: fraction of the previous kV."""
ARC_KV_MIN_DROP = 3.0
"""... and at least this many kV under it (a ramp near 0 kV
falls 10 % per step; the 10-29 arcs fell 20-63 kV)"""
ARC_BACK_FRAC = 0.95
"""back to this fraction of the kV before it = recovered
source: Spellman arcs 2026-10-29. unit: fraction of the kV before the arc."""
BIG_ARC_KV_FRAC = 0.50
"""still under this fraction after BIG_ARC_S = big arc"""
BIG_ARC_S = 5.0
"""kV not back to ARC_BACK_FRAC this long after the drop, and not rising = a
big arc. source: the user, 2026-12-09 ("an arc the kV comes back from is a
small arc, ignore it; stop only when it is not back after 5 s and not
climbing either"); was 2.0 s. unit: s."""
BIG_ARC_MAX_S = 60.0
"""Still climbing but not back after this long = a big arc all the same.
source: design choice (a conditioning ramp back takes ~17 s, 2026-10-29). unit: s."""
RISE_WINDOW_S = 1.5
""""Rising": the kV readings of the last RISE_WINDOW_S ... source: design
choice (several status reads at ~0.3 s). unit: s."""
RISE_MIN_KV = 0.5
"""... climbed by at least this much, the newest one fresh (GAP_S).
source: design choice (above the readings' noise). unit: kV."""
# Every ordinary arc on 2026-10-29 was back in 0.2-0.65 s; 2026-12-09 17:23:51
# 60.2 -> 0.44 kV was back in 0.52 s. The 2026-10-29 12:24:24 big one: 61.5 ->
# 0.3 kV, NO reading for 7.8 s (the monitor pauses while conditioning handles an
# arc), 13 kV decaying to 7.9, ramp back, 61.5 at 12:24:41 -- HV Ray On 1
# throughout, so the status cannot tell it; a shot fired at 38 kV.
ARC_SAME_S = 3.0
"""conditioning's arc flag this soon after an arc is that arc"""
KV_ON = 5.0
"""under this the supply is off: no arcs to see
source: design choice. unit: kV."""
HOLD_S = 1.0
"""over-current: over the threshold this long"""
GAP_S = 2.0
"""readings further apart than this are not "continuous" """
BASE_WINDOW_S = 60.0
"""Window of quiet readings the over-current baseline is learned from. source: design choice, measured 2026-10-29. unit: s."""
BASE_CAP_MA = 0.2
"""the learned baseline is never taken above this
source: design choice. unit: mA."""
# Over-current threshold = mean + k * sigma of the quiet readings over
# BASE_WINDOW_S. Measured 2026-10-29 at 60-65 kV: mean 0.034-0.037 mA, sigma
# 0.036-0.043 mA in every 60 s window (readings in 0.0098 mA steps, skewed:
# median 0.02, p99 0.13 -- 3 sigma is about the 1 % point, hence k = 5).
TRIP_SIGMA_DEFAULT = 5.0
"""Default k of the over-current threshold mean + k * sigma. source: measured 2026-10-29 at 60-65 kV (3 sigma is about the 1 % point). unit: sigma."""
TRIP_SIGMA_RANGE = (2.0, 20.0)
"""Allowed range of k. source: design choice. unit: sigma."""
SIGMA_FLOOR_MA = 0.02
"""~2 steps: all-zero readings (low kV) must not make sigma 0
source: measured 2026-10-29 (readings in 0.0098 mA steps). unit: mA."""
SIGMA_CAP_MA = 0.1
"""a noisy fault may not widen the threshold past this
source: design choice. unit: mA."""
MIN_BASE_N = 20
"""fewer quiet readings: the floor sigma, baseline 0
source: design choice. unit: readings."""
ARCS_KEPT = 500
"""Arc events kept in memory. source: design choice. unit: events."""

# GetStatus: 17 bits, in the order control2's spellman.html labels them.
ARCS_SNAPSHOT_S = 600.0
"""Arcs newer than this are listed in snapshot(). source: design choice. unit: s."""
STATUS_NAMES = ("power_on", "hv_on", "arc", "interlock_closed", "over_current", "over_power",
                "over_voltage", "voltage_control", "system_fault", "regulation_error",
                "current_control", "over_temperature", "power_control", "ac_fault",
                "remote_mode", "lvps_fault", "hv_inhibit")
"""The 17 GetStatus bits, in the order control2's spellman.html labels them."""
# The ones that mean something went wrong (recorded on every change).
ALARMS = ("arc", "over_current", "over_power", "over_voltage", "system_fault",
          "regulation_error", "over_temperature", "ac_fault", "lvps_fault", "hv_inhibit")
"""The status bits that mean something went wrong (recorded on every change)."""
STATUS_FRESH_S = 3.0
"""a GetStatus older than this says nothing about now"""
STABLE_S = 1.0
""""stable again": this long with no arc, no alarm, HV on, kV steady --
back as soon as the arc is over (the user, 2026-10-29)"""
STABLE_MIN_READINGS = 3
"""Readings needed to call the kV stable. source: design choice. unit: readings."""
STABLE_KV_SPREAD = 0.02
"""... kV within this fraction over that time
source: design choice. unit: fraction."""


def status_flags(bits, names=ALARMS) -> list[str]:
    """Names of the bits set in a GetStatus list (alarms only by default)."""
    if not isinstance(bits, (list, tuple)):
        return []
    return [n for i, n in enumerate(STATUS_NAMES) if n in names and i < len(bits) and bits[i]]


def status_bit(bits, name):
    """True / False, or None when the list is too short to say."""
    i = STATUS_NAMES.index(name)
    return bool(bits[i]) if isinstance(bits, (list, tuple)) and i < len(bits) else None


class SpellmanWatch:
    """Feed it readings in arrival order (monotonic seconds); each feed
    returns the events it closed: dicts with "kind" "arc" | "big_arc" |
    "over_current". Thread-safe."""

    def __init__(self, trip_sigma: float = TRIP_SIGMA_DEFAULT):
        self.trip_sigma = float(trip_sigma)
        self._lock = threading.Lock()
        self._base = collections.deque()          # (t, mA) quiet, no arc
        self._arcs = collections.deque(maxlen=ARCS_KEPT)
        self._arc = None                          # the open arc, or None
        self._kv = None                           # (t, kV) last reading
        self._ma = None                           # (t, mA) last reading
        self._over_since = None
        self._over_fired = False
        self._last_ma_t = None
        self._status_flags = []
        self._hv_on = None                        # (t, bool) the supply's HV Ray On bit
        self._kv_hist = collections.deque()       # (t, kV), the last STABLE_S * 2
        self._last_bad_status_t = None            # last GetStatus with an alarm or HV off

    # ── readings ────────────────────────────────────────────────────────────
    def feed_kv(self, t: float, kv: float) -> list[dict]:
        with self._lock:
            prev = self._kv
            self._kv = (t, kv)
            self._kv_hist.append((t, kv))
            while self._kv_hist and t - self._kv_hist[0][0] > 2 * STABLE_S:
                self._kv_hist.popleft()
            out = self._advance(t)
            if self._arc is not None:
                a = self._arc
                a["min_kv"] = min(a["min_kv"], kv)
                if kv >= ARC_BACK_FRAC * a["kv_before"]:
                    out.append(self._close(t, "arc"))
                return out
            if prev is not None and prev[1] >= KV_ON and kv < ARC_KV_FRAC * prev[1] \
                    and prev[1] - kv >= ARC_KV_MIN_DROP and t - prev[0] <= GAP_S:
                self._open(t, "kv", kv_before=prev[1], min_kv=kv)
            if kv < KV_ON:
                self._base.clear()                # off: a new baseline when it is back
            return out

    def feed_ma(self, t: float, ma: float, quiet: bool) -> list[dict]:
        with self._lock:
            gap = self._last_ma_t is not None and t - self._last_ma_t > GAP_S
            self._last_ma_t = t
            self._ma = (t, ma)                    # first: it is what closes an mA spike
            out = self._advance(t)
            base, sigma = self._stats(t)
            thr = base + self.trip_sigma * sigma
            if self._arc is not None:
                self._arc["peak_ma"] = max(self._arc["peak_ma"], ma)
                self._over_since, self._over_fired = None, False   # an arc's mA is the arc's
                return out
            if not quiet or gap:
                self._over_since, self._over_fired = None, False   # a pulse is not over-current
                if not quiet:
                    return out
            # A single mA spike is NOT an arc: a normal pulse makes one too
            # (the user, 2026-10-29). Arcs come from the Arc bit, or a kV dip.
            if ma > thr:
                if self._over_since is None:
                    self._over_since = t
                if t - self._over_since >= HOLD_S and not self._over_fired:
                    self._over_fired = True
                    out.append({"kind": "over_current", "t": t, "ma": round(ma, 4),
                                "baseline_ma": round(base, 4), "sigma_ma": round(sigma, 4),
                                "k": self.trip_sigma, "threshold_ma": round(thr, 4),
                                "over_s": round(t - self._over_since, 2),
                                "kv": None if self._kv is None else round(self._kv[1], 2)})
                return out
            self._over_since, self._over_fired = None, False
            self._base.append((t, ma))
            while self._base and t - self._base[0][0] > BASE_WINDOW_S:
                self._base.popleft()
            return out

    def feed_status(self, t: float, bits) -> list[dict]:
        flags = status_flags(bits)
        with self._lock:
            out = self._advance(t)
            was = self._status_flags
            rose = "arc" in flags and "arc" not in was    # an edge, not a level
            self._status_flags = flags
            hv = status_bit(bits, "hv_on")
            hv_was = None if self._hv_on is None else self._hv_on[1]
            if hv is not None:
                self._hv_on = (t, hv)
            if flags or hv is False:
                self._last_bad_status_t = t
            kv = None if self._kv is None else round(self._kv[1], 2)
            if flags != was or (hv is not None and hv_was is not None and hv != hv_was):
                out.append({"kind": "status", "t": t, "set": [f for f in flags if f not in was],
                            "cleared": [f for f in was if f not in flags], "alarms": flags,
                            "hv_on": hv, "kv": kv})
            if "system_fault" in flags and "system_fault" not in was:
                # The supply says it faulted: act now, whatever the kV says.
                out.append({"kind": "system_fault", "t": t, "alarms": flags, "hv_on": hv, "kv": kv,
                            "kv_before": None if self._arc is None else round(self._arc["kv_before"], 2)})
            if self._arc is not None:
                for f in flags:
                    if f not in self._arc["status"]:
                        self._arc["status"].append(f)
            elif rose and self._kv is not None and self._kv[1] >= KV_ON:
                self._open(t, "status", kv_before=self._kv[1], min_kv=self._kv[1])
                self._arc["status"] = flags
            return out

    def feed_arc_flag(self, t: float) -> list[dict]:
        """spellman_backend's conditioning says "arc" (its own status read):
        an arc, nothing more -- not a GetStatus, so no HV On / alarm change."""
        with self._lock:
            out = self._advance(t)
            # Conditioning re-reports an arc the GetStatus bit already showed,
            # 1-2 s later (12:22:02 / 12:22:03.8 on 2026-10-29): the same arc.
            recent = self._arcs and t - self._arcs[-1]["t"] <= ARC_SAME_S
            if self._arc is None and not recent and self._kv is not None and self._kv[1] >= KV_ON:
                self._open(t, "status", kv_before=self._kv[1], min_kv=self._kv[1])
                self._arc["status"] = ["arc"]
            return out

    def over_dismiss(self) -> None:
        """The host judged an over-current not a fault (a run was firing):
        start the count again, so a current that stays over is judged anew
        HOLD_S later instead of never again."""
        with self._lock:
            self._over_since, self._over_fired = None, False

    def poll(self, now: float) -> list[dict]:
        """Close what time alone closes (a big arc with the readings stopped)."""
        with self._lock:
            return self._advance(now)

    # ── internals (lock held) ───────────────────────────────────────────────
    def _open(self, t, via, kv_before, min_kv, peak_ma=None):
        self._arc = {"t0": t, "via": via, "kv_before": kv_before, "min_kv": min_kv,
                     "peak_ma": peak_ma if peak_ma is not None else (self._ma[1] if self._ma else 0.0),
                     "status": []}

    def _close(self, t, kind, unknown=None):
        a, self._arc = self._arc, None
        ev = {"kind": kind, "t": a["t0"], "via": a["via"], "kv_before": round(a["kv_before"], 2),
              "min_kv": round(a["min_kv"], 2), "peak_ma": round(a["peak_ma"], 4),
              "status": a["status"]}
        if unknown:
            ev["unknown"] = unknown
        if kind == "arc":
            ev["recovered_s"] = round(t - a["t0"], 2)
            kv_now = self._kv[1] if self._kv else None
            if kv_now is not None and kv_now < ARC_BACK_FRAC * a["kv_before"]:
                ev["settled_kv"] = round(kv_now, 2)
        else:
            ev["down_s"] = round(t - a["t0"], 2)
            ev["kv_now"] = None if self._kv is None else round(self._kv[1], 2)
        self._arcs.append(ev)
        return ev

    def _advance(self, t):
        a = self._arc
        if a is None:
            return []
        if a["via"] == "status" and self._kv is not None and self._kv[0] > a["t0"] \
                and self._kv[1] >= ARC_BACK_FRAC * a["kv_before"]:
            return [self._close(t, "arc")]
        if t - a["t0"] < BIG_ARC_S:
            return []
        # Not back within BIG_ARC_S -- low readings, or none at all (the
        # monitor pausing is itself the conditioning handling an arc). The
        # one exception: the supply says its HV is OFF with no arc and no
        # fault -- somebody switched it off.
        if (self._hv_on is not None and self._hv_on[1] is False and t - self._hv_on[0] <= STATUS_FRESH_S
                and "arc" not in a["status"] and "system_fault" not in a["status"]):
            return [self._close(t, "hv_off")]
        stale = self._kv is None or self._kv[0] <= a["t0"]
        if not stale and t - a["t0"] < BIG_ARC_MAX_S and self._rising(t):
            return []                     # coming back: wait for it
        return [self._close(t, "big_arc", unknown="no kV reading since the drop" if stale else None)]

    def _rising(self, t):
        """The kV is climbing: readings over the last RISE_WINDOW_S went up by
        RISE_MIN_KV or more, and the newest is fresh."""
        kvs = [(tt, kv) for tt, kv in self._kv_hist if t - tt <= RISE_WINDOW_S]
        if len(kvs) < 2 or t - kvs[-1][0] > GAP_S:
            return False
        return kvs[-1][1] - min(kv for _, kv in kvs[:-1]) >= RISE_MIN_KV

    def arc_ended_within(self, now: float, window_s: float):
        """The last ordinary (closed, kV back) arc that ENDED within window_s
        before now, or None."""
        with self._lock:
            for ev in reversed(self._arcs):
                if ev.get("kind") != "arc":
                    continue
                end = ev["t"] + float(ev.get("recovered_s") or 0.0)
                return dict(ev) if now - end <= window_s else None
        return None

    def _stats(self, t):
        """(baseline mean, sigma) of the quiet readings, both bounded."""
        vals = [m for tt, m in self._base if t - tt <= BASE_WINDOW_S]
        if len(vals) < MIN_BASE_N:
            return (min(statistics.mean(vals), BASE_CAP_MA) if vals else 0.0), SIGMA_FLOOR_MA
        return (min(statistics.mean(vals), BASE_CAP_MA),
                min(max(statistics.pstdev(vals), SIGMA_FLOOR_MA), SIGMA_CAP_MA))

    def _baseline(self, t):
        return self._stats(t)[0]

    # ── queries ─────────────────────────────────────────────────────────────
    def arc_near(self, t_from: float, t_to: float):
        """The first arc that started in [t_from, t_to] (open or closed), or None."""
        with self._lock:
            if self._arc is not None and t_from <= self._arc["t0"] <= t_to:
                return dict(self._arc, kind="arc (open)")
            for ev in self._arcs:
                if t_from <= ev["t"] <= t_to:
                    return dict(ev)
        return None

    def stable(self, now: float, hold_s: float = STABLE_S):
        """None if the supply has been stable for hold_s (no arc open or within
        hold_s, no alarm bit, HV Ray On, kV readings covering the whole time
        within STABLE_KV_SPREAD), else why not (a short text)."""
        with self._lock:
            if self._arc is not None:
                return "an arc is still open"
            if self._status_flags:
                return "alarm bit(s) set: " + ", ".join(self._status_flags)
            if self._hv_on is None or now - self._hv_on[0] > STATUS_FRESH_S:
                return "no fresh GetStatus"
            if not self._hv_on[1]:
                return "the Spellman HV is off"
            if self._last_bad_status_t is not None and now - self._last_bad_status_t < hold_s:
                return f"alarm / HV off {now - self._last_bad_status_t:.1f} s ago"
            if self._arcs and now - self._arcs[-1]["t"] < hold_s:
                return f"an arc {now - self._arcs[-1]['t']:.1f} s ago"
            kvs = [(t, kv) for t, kv in self._kv_hist if now - t <= hold_s]
            if len(kvs) < STABLE_MIN_READINGS or now - kvs[-1][0] > GAP_S:
                return f"too few kV readings in the last {hold_s:g} s"
            lo, hi = min(kv for _, kv in kvs), max(kv for _, kv in kvs)
            if lo < KV_ON:
                return f"kV {lo:.1f} (supply not up)"
            if hi - lo > STABLE_KV_SPREAD * hi:
                return f"kV not steady ({lo:.1f}-{hi:.1f})"
            return None

    def reset_over(self):
        with self._lock:
            self._over_since, self._over_fired = None, False

    def snapshot(self, now: float) -> dict:
        with self._lock:
            arcs = [ev for ev in self._arcs if now - ev["t"] <= ARCS_SNAPSHOT_S]
            base, sigma = self._stats(now)
            return {"baseline_ma": round(base, 4), "sigma_ma": round(sigma, 4), "k": self.trip_sigma,
                    "threshold_ma": round(base + self.trip_sigma * sigma, 4),
                    "hold_s": HOLD_S, "over_s": None if self._over_since is None
                    else round(now - self._over_since, 2),
                    "arc_open": self._arc is not None, "alarms": list(self._status_flags),
                    "hv_on": None if self._hv_on is None else self._hv_on[1],
                    "arcs_10min": sum(1 for ev in arcs if ev["kind"] == "arc"),
                    "big_arcs_10min": sum(1 for ev in arcs if ev["kind"] == "big_arc"),
                    "last_arc": dict(self._arcs[-1], age_s=round(now - self._arcs[-1]["t"], 1))
                    if self._arcs else None}
