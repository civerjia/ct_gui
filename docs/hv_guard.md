# HV guard

The HV guard takes the HV down when current flows that should not: a grid switch that will not turn off, or a Spellman arc or over-current.

Only two things need a person, and they stay latched until one clears them:

- a MOSFET that stays on;
- Spellman current high for a long time.

Arcs are normal transients, including big ones and a System Fault. The HV comes down, then goes back on by itself as soon as the arc is over (Spellman stable 1 s). Stable means no arc, no alarm bit and no HV-off read in that time, HV Ray On, and the kV steady within 2 %.

The vacuum interlock stays latched. Current flowing *during* a pulse is not judged.

Vacuum over its limit (two new readings in a row), or no vacuum reading at all (stale for 10 s, `CT_VACUUM_MISSING_TRIP_S`; counted from the last reading, or from start-up) while vacuum debug mode is off:
- emission and focus are switched off and the HV guard latches;
- every filament not at STOP/SLEEP goes to SLEEP, IDLE included, and timed ACTIVEs are dropped;
- a separate vacuum latch, saved in `state/vacuum_latch.json`, refuses all heating (STANDBY, IDLE, ACTIVE, VOLTAGE) until a person clears it. It survives a backend restart and does not clear itself when the vacuum recovers. Clear HV guard latch (`POST /api/hv-guard {"clear": true}`) clears it only while a fresh reading is within the limit; otherwise the reply says why it was kept;
- if the HV guard was already latched for another reason, the heating still goes to SLEEP (event `vacuum_sleep`, an incident); a Spellman arc waiting to recover is turned into a vacuum trip, so the HV does not come back;
- while the vacuum latch is set, HV ON is refused too;
- vacuum debug mode (the GUI checkbox "Vacuum debug", `POST /api/vacuum {"debug": true|false}`, saved in `state/vacuum_debug.json`) ignores a missing reading: no trip, no refusal, and a person may clear the latch without a reading. A reading over the limit trips either way;
- IDLE is brought back by hand.

When the guard trips:

- every grid switch is forced open;
- emission and focus are switched off at the STM32;
- heating drops (STOP or IDLE, see the table below);
- the guard latches, so HV ON is refused until a person clears it with `POST /api/hv-guard {"clear": true}` or the GUI button.

## 1. The emission rail: what the loads draw

The baseline is not learned. It is computed from the loads on the emission rail. The diode and LED drops below were measured with a meter on its diode range (2026-10-29).

| load | where | parts | drop |
|---|---|---|---|
| per channel board (12 on the rig) | rail → board | 4 × 51 kΩ + 1N4007 + green LED (NCD0805G1) | 0.6 + 2.3 = 2.9 V |
| per sub-board whose MOSFET conducts | rail → sub-board | 100 kΩ + 1N4007 + red LED (NCD0805R1) | 0.6 + 1.75 = 2.35 V |

```
expected  = offset + 12 × (|V| − 2.9) / 204 kΩ
one switch on        =   (|V| − 2.35) / 100 kΩ        (1.95 mA at 197.8 V)
```

The offset is what the ADS reads with the rail off (about 0.10 mA). It is learned while the rail is off.

Measured 2026-10-29:

| rail | measured | model |
|---|---|---|
| 197.8 V | 11.60 mA | 11.56 mA |
| 17.2 V | 0.88 mA | 0.94 mA |
| 4.8 V | 0.23 mA | 0.21 mA |

Focus on or off makes no difference.

### Why the baseline is not learned

- A learned baseline cannot see a switch that was already on when the rail came up: it learns the fault as normal. This happened at 08:31 and 08:39 on 2026-10-27.
- The STM32's learned baseline wandered by 115 counts (about 2 switches) in one morning.

### When it acts

The check runs only between pulses. That means no sim train or its tail, no switch the host closed, and no external-trigger run armed. With the ADS read at about 1 Hz:

| reading for 2 s | action |
|---|---|
| over the model by more than half a switch | Force every switch open. If the current comes back down, it is cleared (a 595 flipped). If it is still over, a MOSFET nothing can open: HV off, filaments hot within 15 s to STOP, latched. |
| under the model by more than half a board | Warning once: a board load is missing, or `CT_HV_LOAD_BOARDS` is wrong. |

### The STM32's fast guard

The STM32 guard (firmware `hv_guard.c`) still trips in milliseconds on a rise over its own learned baseline: 36 counts for 5 ms.

The backend then:

1. forces every switch open;
2. drops hot filaments to IDLE;
3. puts the HV back on;
4. judges by the ADS against the same model.

Back within half a switch means recovered. Still over means latched.

There is **no latch by count**: every trip is checked by current, and only "still over with every switch forced open" (a MOSFET that stays on) latches. More than 3 flips in 10 min adds a warning about the 595s. This changed on 2026-10-29: at 12:51:12 a 4th trip in 10 min latched unchecked. A trip that comes within about 4 s after a Spellman arc is the arc's, and is not counted as a flip. An STM32 trip while the emission rail is already off (for example a latch left over from before a restart) is not checked and does not latch: nothing can conduct, so the STM32 latch is cleared and the HV stays off. Whoever turns it on next is watched by the load model.

## 2. The Spellman (read-only)

control2's `spellman_backend` broadcasts kV, mA and GetStatus about 4 times a second. Nothing is ever sent to the supply.

| event | what it looks like | action |
|---|---|---|
| ordinary arc | the GetStatus Arc bit rises (fallback: a kV drop of more than 10 % and 3 kV between two readings) and the kV comes back to 95 % (within 5 s, or later while it keeps climbing). Every ordinary arc on 2026-10-29 was back in 0.2–0.65 s; 2026-12-09 17:23:51 (60.2 → 0.44 kV) in 0.52 s. A single mA spike alone is not an arc, since a normal pulse makes one too. | Recorded in `logs/arcs.jsonl` and in the backend log. Nothing is switched. If the STM32 guard cut the HV on it (an STM32 trip within 3 s of the arc ending), the STM32 latch is cleared and the rails go back on at once, with no force-open, heating untouched and the trip count unchanged, so a running scan goes on (`hv_guard_arc_ride_through`; pulses while the HV was down carry no current). Since 2026-12-09, by the user's rule. |
| big arc (auto-recovers) | the kV is **not back within 5 s and not climbing** (no rise of 0.5 kV over the last 1.5 s of readings, or no readings at all: `spellman_backend` pauses its monitor while its conditioning handles an arc, about 7.8 s), or still not back after 60 s, or System Fault. Until 2026-12-09 this was 2 s, climbing or not. HV Ray On stays 1 through these, so GetStatus cannot tell one. 12:24:24: 61.5 → 0.3 kV, 7.8 s without readings, ramp back by 12:24:41; a shot fired at 38 kV during the ramp. | Trip: switches open, HV off, hot filaments to IDLE. Back on by itself as soon as the arc is over (Spellman stable 1 s). Heating stays at IDLE. If the STM32 tripped on the arc, its check waits until the arc is decided. |
| over-current | between pulses, the mA is over mean + 5σ of its quiet readings for more than 1 s. "Between pulses" means no run is armed: the board monitor's status, and an arm whose status the monitor has not read yet (up to 30 s) also counts as a run. | First a check: every connected RP2350 is asked for its schedule status right then. If one is armed or running, the current is the run's own pulses: no trip, recorded as `spellman_over_current_in_run`, and judged again if it is still over 1 s later. An unreadable controller does not count as running. Otherwise trip, latched: switches open, HV off, hot filaments back to their IDLE (IDLE keeps the vacuum; nothing is set to STOP, since 2026-12-09). |

### GetStatus

Its 17 bits, in the order of control2's `spellman.html`:

| bit | meaning | bit | meaning |
|---|---|---|---|
| 0 | Power On | 9 | Regulation Error |
| **1** | **HV Ray On** | 10 | Current Control Mode |
| **2** | **Arc** | 11 | Over Temperature |
| 3 | Interlock Closed | 12 | Power Control Mode |
| 4 | Over Current | 13 | AC Fault |
| 5 | Over Power | 14 | Local/Remote Mode |
| 6 | Over Voltage | 15 | LVPS Fault |
| 7 | Voltage Control Mode | 16 | HV Inhibit |
| **8** | **System Fault** | | |

- **System Fault** rising: trip at once, whatever the kV reads. Switches are opened, HV goes off, hot filaments go to IDLE. Once the supply is stable again for 1 s, the rails that were on come back by themselves. Heating stays at IDLE. If the STM32 tripped on the same arc, its own current check restores the rails instead.
- **Arc** rising: an arc. Only the edge counts; the bit can stay set across several reads.
- **HV Ray On**: the kV not back within 5 s (and not climbing), with this bit 0 (read within 3 s) and neither Arc nor System Fault, means somebody switched the supply off. That is recorded as `hv_off`, with no trip. During an arc, even a big one, the bit stays 1.
- Every change of an alarm bit or of HV Ray On is written to `logs/arcs.jsonl` as `kind: status`. The alarm bits are Arc, Over Current/Power/Voltage, System Fault, Regulation Error, Over Temperature, AC/LVPS Fault and HV Inhibit.

A ramp-down (about 1 kV per reading) is never an arc. The GetStatus arc bit counts on its rising edge only.

The mA baseline is the median of quiet readings over the last 60 s, with arcs and pulses left out. It is capped at 0.2 mA, so a fault present from the start is not learned as normal.

The over-current threshold is statistical: **mean + k·σ** of the quiet readings over the last 60 s. Quiet means no arc and no pulse.

- k defaults to 5. Set it with `CT_SPELLMAN_TRIP_SIGMA` or `POST /api/hv-guard {"spellman_trip_sigma": k}` (range 2–20); it is kept across restarts.
- Measured 2026-10-29 at 60–65 kV: mean 0.034–0.037 mA, σ 0.036–0.043 mA in every 60 s window, so the threshold is about 0.24 mA.
- The readings come in 0.0098 mA steps and are skewed (median 0.02 mA, p99 0.13 mA). 3σ is about the 1 % point, so k = 3 would be too tight.
- σ has a floor of 0.02 mA, so all-zero readings at low kV cannot make the threshold zero, and a cap of 0.1 mA. The mean is capped at 0.2 mA.
- Over readings are never learned. A current already high when the watch starts trips after 1 s.

Replayed on 1 h 20 min of real readings: no false over-current.

Replay of 2026-10-29 11:01–11:12 (60–65 kV): 22 arcs, all ordinary, no over-current.

## 3. What to read

`GET /api/hv-guard` returns:

- `load_model`: measured, expected, excess, `switches_on`;
- `spellman`: baseline, threshold, arcs in the last 10 min, the last arc;
- `tripped`: the full record and the message.

The GUI's HV guard tile shows the arc count. Its tooltip shows the model and the Spellman baseline.

## 4. Trend data on disk

Every plotted reading goes to disk: Spellman kV and mA, vacuum, emission V and I. Two series are recorded without being plotted: `fo_v`, the focus rail in V, and `sp_st`, the Spellman GetStatus bits as one integer (bit k is the k-th bit).

| file | content | kept |
|---|---|---|
| `logs/series/raw_<date>T<hour>.csv` | `unix_t,name,value`, full rate, about 13 rows/s | `CT_SERIES_RAW_HOURS`, default 1 week |
| `logs/power/power_<date>T<hour>.csv[.gz]` | every board-monitor reading: `unix_t,controller,channel,mux,fid,power_state,current_mA,bus_mV,age_ms,source`; gzipped once its hour is over | `CT_POWER_KEEP_HOURS`, default 1 week, then deleted |
| `logs/series/summary_<date>.csv` | `minute,name,n,min,max,mean` | for good |

When a raw hour falls outside the kept window, it is compacted into the summary and deleted. A restart reads the last hour back into the plot.

The trend plot zooms and pans over the last 24 h: the wheel zooms around the cursor, a drag pans, a double-click goes back to live. `GET /api/series?from=<epoch s>&to=<epoch s>&buckets=<n>` serves it with at most two points per bucket, the lowest and highest, so a one-sample spike shows at any zoom. A bucket shorter than 10 s uses the raw readings, from memory or from the hour files. A longer bucket uses a 10 s min/max envelope kept in memory for 24 h, rebuilt from the raw files at start-up.

### Incident evidence

A big incident keeps its own copy of the data at full resolution. Nothing ever deletes it, unlike the one-week raw files.

Only big incidents count, the ones that need a person:
- a latched HV-guard trip: a grid switch that cannot be turned off, Spellman over-current, vacuum;
- a grid switch closed with no command that could not be opened;
- hot filaments the safety fallback could not walk back.

Trips that recover by themselves (arcs, big arcs, System Fault), recovered guard actions and warnings are not incidents. They remain in the week of raw data, `arcs.jsonl` and `backend.log`.

The capture covers 15 min before the incident to 2 min after it. Another incident inside that window joins the same capture and moves its end. A capture is cut at 30 min. When the window has passed, `logs/incidents/<date>T<time>_<kinds>/` is written:

| file | content |
|---|---|
| `incident.jsonl` | the triggering events, one per line |
| `series.csv` | `unix_t,name,value`, every reading as received, nothing thinned |
| `power.csv` | `unix_t,controller,channel,mux,fid,power_state,current_mA,bus_mV,age_ms,source`, every board-monitor reading: 4 Hz when idle; during a run, the 1 Hz cache read plus the telemetry push. An absent value is empty, never 0 |
| `arcs.jsonl`, `backend.log`, `client.jsonl` | the lines of those logs inside the window; `client.jsonl` holds every scan's per-pulse records |

If the backend stops while a capture is open, it writes what it has.

## 5. Shots while the HV is off

While the guard has the HV down, it **refuses to heat any filament to ACTIVE or VOLTAGE**.

- A shot then would measure 0 mA, and a tuner reads that as "heat more". This happened on 2026-10-29 between 13:17 and 14:51: `liuxing_api.py` raised ten filaments, and #86 reached 9563 mV, past the 9.5 V cap. From then on every #86 shot was refused.
- The refusal names the trip, and says whether the HV comes back by itself or needs a person.

`fire_single_pulse(measure=True)` handles the HV-off case on the client side:

| situation | what happens |
|---|---|
| guard tripped: a big arc (HV comes back by itself) or a latch that needs a person | refuses at once (`hv_off: True`), not waited out: the ~15 s outlasts the heating (2026-10-30). `scan_view` stops on it the same way |
| small arc (the kV comes back) | never stops anything: logged in `arcs.jsonl`; an STM32 trip on it is ridden through |
| guard acted during the shot (counted by `trips` in `GET /api/hv-guard`) | returns `ok=False`, `hv_off: True` |

The emission and focus rails themselves are the operator's: neither `fire_single_pulse` nor `scan_view` checks or switches them (2026-10-30). With them off a measured pulse reads ~0 mA.
