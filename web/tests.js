/*
 * Calibration & Test suite (frontend-driven, like the impedance sweep).
 *
 * 1. Filament Resistance   — all → STANDBY (0.8 V), read INA219, R = V/I.
 * 2. Emission short scan    — cold (SLEEP), emission −30 V @ 30 mA, pulse/filament.
 * 3. Focus leak scan        — cold (SLEEP), emission −30 V @ 20 mA, focus OFF; close each
 *                             grid MOSFET, a focus reading near emission V = leak.
 * 4. Emission path R_eq     — cold (SLEEP) MOSFET test at n >= 3 emission voltages;
 *                             a line fit of I vs V per filament gives R_eq and Vf.
 * 5. Emission current calibration — per filament, sweep heating 1.0→2.5 A (0.25 A
 *                             step, 200 ms settle), record the emission-current
 *                             curve, save to host disk.
 *
 * HV (STM32) routes to the master server-side; per-filament heat/pulse use the
 * filament's own controller from /api/mapping. HV is always torn down in finally.
 */

import { lock } from './client.js';
import { $ as $t, setMsg, clampNumberInputs } from './dom.js';
import { postJ as tPostJ, getJ as tGetJ, sleep as tSleep } from './net.js';
import { state } from './state.js';
import { CT, DS3502_WIPER_MAX, MV_PER_V, US_PER_MS } from './ct/constants.js';
import { MS_PER_S, MA_PER_A, PERCENT, T6_START_MV } from './shared_constants.js';
import { DECIMAL_RADIX } from './ct/constants.js';

// ---- test-suite constants ---------------------------------------------------
/** HTTP status the backend answers while the STM32 I2C bus is busy. source: backend /api/stm32/ds3502-set. unit: HTTP status */
const HTTP_BAD_GATEWAY = 502;
/** Fallback reference of the external differential current circuit before the first ADS read (drifts board to board). source: measured, ADS1115 "1.2V ref" channel. unit: V */
const LIVE_REF_V_DEFAULT = 1.227;
/** Default shunt resistance before the backend reports pulse_frontend (old HV board). source: backend CT_PULSE_R_SENSE_OHM default (ct/rig_env.py). unit: ohm */
const PULSE_R_SENSE_OHM_DEFAULT = 4.7;
/** Default STM32 ADC reference before the backend reports pulse_frontend. source: backend CT_PULSE_ADC_VREF_V (ct/rig_env.py). unit: V */
const PULSE_ADC_VREF_V_DEFAULT = 3.3;
/** Full-scale code of the STM32's 12-bit ADC. source: STM32G431 ADC resolution. unit: counts */
const STM32_ADC_FULL_COUNT = 4095;
/** Gain of the AMC3301 isolated amplifier in the pulse current front end. source: board design (AMC3301, G = 8.2). unit: V/V */
const PULSE_AMP_GAIN = 8.2;
/** Mirror of the firmware PowerState VOLTAGE (fixed heating voltage). source: RP2350 firmware PowerState enum (same as app.js STATE.VOLTAGE). unit: enum */
const STATE_VOLTAGE = 6;
/** Number of test blocks (Test 1..7) in the pane. source: design choice. unit: blocks */
const TEST_BLOCK_COUNT = 7;
/** Pause between retried DS3502 writes on a busy bus. source: design choice. unit: ms */
const DS_RETRY_DELAY_MS = 500;
/** Gap between ADS1115 samples when averaging a rail. source: design choice. unit: ms */
const ADS_SAMPLE_GAP_MS = 80;
/** Default number of wiper steps in a LUT calibration sweep. source: design choice. unit: steps */
const LUT_DEFAULT_STEPS = 10;
/** Default settle time per LUT calibration step. source: design choice. unit: ms */
const LUT_DEFAULT_SETTLE_MS = 700;
/** Default timeout accepted by setHvAndWait (kept for callers; the direct wiper settles faster). source: design choice. unit: ms */
const HV_SET_TIMEOUT_MS = 8000;
/** Settle after a direct wiper write. source: measured (direct wiper settles fast). unit: ms */
const HV_WIPER_SETTLE_MS = 600;
/** Settle after switching a rail on, before reading it. source: design choice. unit: ms */
const HV_RAIL_SETTLE_MS = 500;
/** Settle after switching emission on in test 2. source: design choice. unit: ms */
const EMISSION_SETTLE_MS = 200;
/** Settle after arming the STM32 pulse detector. source: design choice. unit: ms */
const PULSE_ARM_SETTLE_MS = 150;
/** Lower bound of the pulse-event wait. source: design choice. unit: ms */
const PULSE_EVENT_MIN_WAIT_MS = 60;
/** Margin added to the pulse width when waiting for its event. source: design choice. unit: ms */
const PULSE_EVENT_MARGIN_MS = 120;
/** Extra deadline beyond the settle time for a slow EVT_PULSE. source: design choice. unit: ms */
const PULSE_EVENT_EXTRA_MS = 400;
/** Poll interval while waiting for a pulse event. source: design choice. unit: ms */
const PULSE_EVENT_POLL_MS = 60;
/** Minimum per-grid settle time in tests 2 and 3. source: design choice. unit: ms */
const MIN_SETTLE_MS = 30;
/** Lower acceptance of a read-back rail versus its target. source: design choice. unit: fraction */
const HV_RAIL_TOL_LOW = 0.9;
/** Upper acceptance of a read-back rail versus its target. source: design choice. unit: fraction */
const HV_RAIL_TOL_HIGH = 1.1;
/** Y-axis headroom of the focus plots over the emission/rail voltage. source: design choice. unit: ratio */
const FOCUS_PLOT_HEADROOM = 1.1;
/** Number of flagged filaments listed before "+N more". source: design choice. unit: filaments */
const FLAGGED_LIST_MAX = 30;
/** Countdown step while settling at standby. source: design choice. unit: ms */
const STANDBY_COUNTDOWN_STEP_MS = 500;
// -- plots
/** Canvas width when the element has no layout width. source: design choice. unit: px */
const PLOT_DEFAULT_W_PX = 680;
/** Canvas height of the test plots. source: design choice. unit: px */
const PLOT_H_PX = 132;
/** Plot left padding (y-axis labels). source: design choice. unit: px */
const PLOT_PAD_LEFT_PX = 38;
/** Plot bottom padding (x-axis labels). source: design choice. unit: px */
const PLOT_PAD_BOTTOM_PX = 16;
/** Plot top padding. source: design choice. unit: px */
const PLOT_PAD_TOP_PX = 8;
/** Plot right padding. source: design choice. unit: px */
const PLOT_PAD_RIGHT_PX = 6;
/** Offset of the y-axis title below the plot top. source: design choice. unit: px */
const PLOT_LABEL_DY_PX = 8;
/** Offset of the top y tick label below the plot top. source: design choice. unit: px */
const PLOT_YTOP_LABEL_DY_PX = 6;
/** Offset of x-axis labels above the canvas bottom. source: design choice. unit: px */
const PLOT_XLABEL_DY_PX = 5;
/** Inset of the x-max label from the canvas right edge. source: design choice. unit: px */
const PLOT_XMAX_LABEL_INSET_PX = 22;
/** Smallest axis span, so an all-zero plot still scales. source: design choice. unit: data units */
const PLOT_MIN_SPAN = 0.001;
/** Y-axis headroom over the data maximum. source: design choice. unit: ratio */
const PLOT_Y_HEADROOM = 1.15;
/** X-axis headroom over the data maximum. source: design choice. unit: ratio */
const PLOT_X_HEADROOM = 1.05;
/** Y maximum below which the top tick is printed with 2 decimals. source: design choice. unit: data units */
const PLOT_Y_2DP_BELOW = 10;
/** X maximum from which x labels are printed as integers. source: design choice. unit: data units */
const PLOT_X_INT_FROM = 100;
/** Horizontal gap between bars. source: design choice. unit: px */
const BAR_GAP_PX = 0.6;
/** Filament spacing of the bar chart's x tick labels. source: design choice. unit: filaments */
const BAR_TICK_STEP_F = 12;
/** Curve line width. source: design choice. unit: px */
const CURVE_LINE_PX = 1.4;
/** Curve point radius. source: design choice. unit: px */
const CURVE_DOT_RADIUS_PX = 2.5;
/** End angle of the curve point arc (just over 2*pi: a full circle). source: design choice. unit: rad */
const CURVE_DOT_ARC_END_RAD = 7;
// -- per-test form defaults and thresholds
/** Test 1 default short threshold. source: design choice. unit: ohm */
const T1_SHORT_R_DEFAULT_OHM = 0.05;
/** Test 1 default open threshold (current below this is open). source: design choice. unit: mA */
const T1_OPEN_MA_DEFAULT_MA = 10;
/** Test 2 default emission voltage. source: design choice. unit: V */
const T2_V_DEFAULT_V = 30;
/** Test 2 default emission current limit. source: design choice. unit: mA */
const T2_LIMIT_DEFAULT_MA = 30;
/** Test 2 default settle per grid. source: design choice. unit: ms */
const T2_SETTLE_DEFAULT_MS = 60;
/** Test 2 default short threshold on the emission current. source: design choice. unit: mA */
const T2_THR_DEFAULT_MA = 5;
/** Test 3 default emission voltage. source: design choice. unit: V */
const T3_V_DEFAULT_V = 30;
/** Test 3 default settle per grid. source: design choice. unit: ms */
const T3_SETTLE_DEFAULT_MS = 200;
/** Test 3 default leak threshold, share of the way to emission. source: design choice. unit: % */
const T3_LEAK_THR_DEFAULT_PCT = 80;
/** Test 3 smallest allowed leak fraction. source: design choice. unit: fraction */
const T3_FRAC_MIN = 0.05;
/** Test 3 default emission current limit. source: design choice. unit: mA */
const T3_LIMIT_DEFAULT_MA = 20;
/** Test 3 gap between grids. source: design choice. unit: ms */
const T3_GRID_GAP_MS = 60;
/** Test 3 smallest focus rise a full leak would add, below which the check is invalid. source: design choice. unit: V */
const T3_MIN_SPAN_V = 5;
/** Test 3 baseline drift allowed as a fraction of the expected span. source: design choice. unit: fraction */
const T3_DRIFT_FRAC = 0.25;
/** Test 3 floor of the drift span. source: design choice. unit: V */
const T3_DRIFT_FLOOR_V = 5;
/** Test 4 default first voltage. source: design choice. unit: V */
const T4_VSTART_DEFAULT_V = 50;
/** Test 4 default voltage step. source: design choice. unit: V */
const T4_VSTEP_DEFAULT_V = 10;
/** Test 4 default emission current limit. source: design choice. unit: mA */
const T4_LIMIT_DEFAULT_MA = 30;
/** Test 4 default pulse width. source: design choice. unit: us */
const T4_WIDTH_DEFAULT_US = 1000;
/** Test 4 default nominal path resistance. source: board design (12 x 204k loads). unit: kohm */
const T4_RNOM_DEFAULT_KOHM = 100;
/** Test 4 default tolerance around the nominal resistance. source: design choice. unit: % */
const T4_TOL_DEFAULT_PCT = 35;
/** Test 4 diode forward drop subtracted from the top voltage for the expected current. source: design choice (fit offset). unit: V */
const T4_DIODE_DROP_V = 1.4;
/** Test 4 open if the fitted R exceeds this multiple of nominal. source: design choice. unit: ratio */
const T4_OPEN_R_FACTOR = 5;
/** Test 4 open if the top current is below this fraction of the expected one. source: design choice. unit: fraction */
const T4_OPEN_I_FRAC = 0.2;
/** Test 4 minimum fit R^2 for an OK path. source: design choice. unit: none */
const T4_MIN_R2 = 0.9;
/** Test 5 default start heating current. source: design choice. unit: mA */
const T5_FROM_DEFAULT_MA = 1800;
/** Test 5 default end heating current. source: design choice. unit: mA */
const T5_TO_DEFAULT_MA = 2500;
/** Test 5 default pulses per step. source: design choice. unit: pulses */
const T5_SHOTS_DEFAULT = 40;
/** Test 5 default gap between pulses. source: design choice. unit: ms */
const T5_GAP_DEFAULT_MS = 100;
/** Test 5 default pulse width. source: design choice. unit: us */
const T5_WIDTH_DEFAULT_US = 1000;
/** Test 5 default emission voltage. source: design choice. unit: V */
const T5_V_DEFAULT_V = 200;
/** Test 5 default emission current limit. source: design choice. unit: mA */
const T5_LIMIT_DEFAULT_MA = 55;
/** Test 5 default IDLE heating current. source: design choice. unit: mA */
const T5_IDLE_DEFAULT_MA = 1200;
/** Test 5 progress poll interval. source: design choice. unit: ms */
const T5_POLL_MS = 1000;
/** Test 5 x-axis margin around the heating-current range. source: design choice. unit: mA */
const T5_PLOT_MARGIN_MA = 100;
/** Test 6 largest allowed end voltage. source: design choice. unit: V */
const T6_END_MAX_V = 15;
/** Test 6 smallest allowed end voltage. source: design choice. unit: V */
const T6_END_MIN_V = 0.9;
/** Test 6 default end voltage. source: design choice. unit: V */
const T6_END_DEFAULT_V = 1.5;
/** Test 6 smallest allowed voltage step. source: design choice. unit: V */
const T6_STEP_MIN_V = 0.02;
/** Test 6 default voltage step. source: design choice. unit: V */
const T6_STEP_DEFAULT_V = 0.1;
/** Test 6 smallest allowed dwell per step. source: design choice. unit: ms */
const T6_DWELL_MIN_MS = 100;
/** Test 6 default dwell per step. source: design choice. unit: s */
const T6_DWELL_DEFAULT_S = 1.5;
/** Test 6 default short threshold. source: design choice. unit: ohm */
const T6_SHORT_R_DEFAULT_OHM = 0.02;
/** Test 6 plot y maximum. source: design choice. unit: ohm */
const T6_PLOT_YMAX_OHM = 0.6;
/** Test 7 default heating current. source: design choice. unit: mA */
const T7_MA_DEFAULT_MA = 1300;
/** Test 7 default duration. source: design choice. unit: s */
const T7_SECS_DEFAULT_S = 8;
/** Test 7 default emission voltage. source: design choice. unit: V */
const T7_EMV_DEFAULT_V = 200;
/** Test 7 default focus voltage. source: design choice. unit: V */
const T7_FOV_DEFAULT_V = 350;
/** Test 7 default emission current limit. source: design choice. unit: mA */
const T7_LIMIT_DEFAULT_MA = 55;
/** Test 7 progress poll interval. source: design choice. unit: ms */
const T7_POLL_MS = 1000;

// ---- scaling ----------------------------------------------------------------
/** ADS1115 millivolts per count at its +/-6.144 V full scale (32768 counts). source: ADS1115 datasheet, PGA 6.144 V. unit: mV/count */
const ADS_MV_PER_COUNT = 6144 / 32768;
/**
 * Rail magnitude at wiper DS3502_WIPER_MAX: the no-LUT fallback only. Focus clips near 495 V, not 1000.
 * source: backend _HV_FULL_V (ct/hw_scale.py family) / memory ds3502-hv-setpoint-scaling (emission 350 V, focus 495 V). unit: V
 */
const HV_FULL_V = { emission: 350, focus: 495 };
/**
 * ADS pin volts per HV volt. Focus: Vpin = -V_focus * 0.009008 (the ESP32 focus_v uses the same); emission 5 V at 350 V.
 * source: HV divider hardware. unit: V/V
 */
const ADS_V_PER_HV_V = { emission: 5 / 350, focus: 0.009008 };
const voltToCount = (chan, magV) => Math.round((Math.abs(magV) * ADS_V_PER_HV_V[chan] * MV_PER_V) / ADS_MV_PER_COUNT);
// THE single conversion from a raw STM32 ADC count to emission mA --
// power.js's emissionMa is a plain alias of this (import it, don't
// redefine it), and ct_simple_control.py's pulse_ma() is a Python port.
// This exact formula was independently duplicated 3+ times before and
// drifted out of sync once already — see git history. Change the
// R_sense/gain constants HERE ONLY (and in pulse_ma() on the Python side).
// raw is the STM32's own 12-bit ADC code (VDDA≈3.3V ref, no VREFBUF), not
// an ESP32 ADC_ATTEN_12 reading; R_sense=4.7Ω, G=8.2 (AMC3301).
// liveRefV is the external differential circuit's reference, a real
// measured voltage (ADS1115's "1.2V ref" channel, currently ~1.227V,
// drifts board-to-board/with temperature) -- NOT a fixed constant. Lives
// here (not power.js) so both modules read the same value without a
// circular import; power.js's adsRead() keeps it fresh via setLiveRefV()
// every ADS1115 poll. 1.227 is only the fallback before the first read.
export let liveRefV = LIVE_REF_V_DEFAULT;
export function setLiveRefV(refMv) { if (refMv != null) liveRefV = refMv / MV_PER_V; }
// Shunt and ADC reference are BOARD constants (old HV board 4.7 ohm; the
// 200V400V_V3 board 5.1||5.1 = 2.55 ohm). The backend sends them with every
// ADS read (pulse_frontend, from CT_PULSE_R_SENSE_OHM / CT_PULSE_ADC_VREF_V);
// 4.7 / 3.3 are only the defaults before the first read.
export let pulseRSenseOhm = PULSE_R_SENSE_OHM_DEFAULT;
export let pulseAdcVrefV = PULSE_ADC_VREF_V_DEFAULT;
export function setPulseFrontend(fe) {
  if (!fe) return;
  if (fe.r_sense_ohm > 0) pulseRSenseOhm = +fe.r_sense_ohm;
  if (fe.adc_vref_v > 0) pulseAdcVrefV = +fe.adc_vref_v;
}
export const peakToMa = (peak) =>
  2 * (peak * pulseAdcVrefV / STM32_ADC_FULL_COUNT - 0.5 * liveRefV) / pulseRSenseOhm / PULSE_AMP_GAIN * MA_PER_A;

// ---- hardware helpers -------------------------------------------------------
// Filaments marked DEAD in the backend are left out, unless "Include dead
// filaments" is ticked: then they are tested too, and every power request is
// sent with allow_dead so the backend lets it through (and logs that it did).
// Without that flag the backend refuses to power them, so a test step on one
// could only fail.
let includeDead = false;
const withDead = (body) => (includeDead ? { ...body, allow_dead: true } : body);
const prepPost = (body) => tPostJ('/api/filament-prep', withDead(body));
async function loadFilMap() {
  const [j, d] = await Promise.all([tGetJ('/api/mapping'), tGetJ('/api/dead-fids')]);
  const dead = new Set(Object.keys((d && d.dead) || {}).map(Number));
  const map = {};
  (j && j.mapping && j.mapping.filaments || []).forEach((r) => {
    if (dead.has(r.filament) && !includeDead) return;
    if (r.controller === 0 || r.controller === 1) map[r.filament] = { ctrl: r.controller + 1, ch: r.channel, pos: r.position };
  });
  return map;
}
async function anyRunning() {
  const j = await tGetJ('/api/run-status');
  return Object.values((j && j.controllers) || {}).some((c) => c && c.status && c.status.state === 2);
}
// Resolve a filament's mapped power slot to a human label "P1·CH2.7" so scan
// results show which channel/board a flagged filament drives (the F# alone is
// the global 0-95 index — opaque without the active-list mapping). ch/pos are
// 0-based from /api/mapping; the UI is 1-based (CH1.1 = ch0/pos0).
const filBoard = (m) => (m ? `P${m.ctrl}·CH${m.ch + 1}.${m.pos + 1}` : '?');
const setState = (ctrl, ch, pos, state, arg) =>
  tPostJ('/api/cmd', withDead({ controller: ctrl, command: 'CH_SET_POWER_STATE', channel: ch, mux_port: pos, state, arg: arg || 0 }));
const firePulse = (ctrl, ch, pos, widthUs) =>
  tPostJ('/api/cmd', { controller: ctrl, command: 'HV_PULSE', channel: ch, bit: pos, width_us: widthUs });
// Every test that closes grid switches ends here: open EVERY switch on these
// controllers and confirm it from the 165 read-back (backend force_grid_off).
const hvAllOff = (ctrls, reason) => tPostJ('/api/hv-all-off', { controllers: [...new Set(ctrls)], reason });
// An OFF that is not confirmed is not an OFF. When the plain write fails the
// backend has already forced the switch open and checked it; here we say so, and
// stop the test outright when even that could not confirm it.
async function hvOffChecked(ctrl, ch, pos) {
  const r = await tPostJ('/api/cmd', { controller: ctrl, command: 'HV_SET_BIT', channel: ch, bit: pos, value: 0, force: true });
  if (r && r.ok) return;
  const at = `P${ctrl}·CH${ch + 1}.${pos + 1}`;
  if (r && r.forced_off && r.forced_off.ok) { tMsg(`${at}: OFF failed once — forced open and confirmed`, 'bad'); return; }
  throw new Error(`${at}: switch could NOT be confirmed OFF — ${(r && r.error) || 'no reply'}. Turn emission and focus off.`);
}
// The finally-block half: all off, and a loud message if that failed.
async function hvAllOffOrWarn(ctrls, reason) {
  if (!ctrls.length) return;
  const r = await hvAllOff(ctrls, reason);
  if (!r || !r.ok) tMsg(`⚠ HV switches NOT confirmed open: ${(r && r.error) || 'no reply'} — turn emission and focus off`, 'bad');
}
// Per-pulse tests only need the STM32 detector armed (EVT_PULSE over UART), NOT
// the ESP32 continuous SPI ring read — the ring's 20 MHz read competes with WiFi
// and drops the link mid-test. pulse-arm arms the STM32 ADC alone.
// Detector sample rate these tests arm at. Any charge/width derived from an
// event must use that EVENT's own rate_hz, not this -- the two can differ if
// something else armed the detector, and a wrong rate rescales the result
// silently rather than failing.
/** Detector sample rate the GUI arms the STM32 pulse detector at. source: design choice (STM32 detector arm rate). unit: Hz */
export const PULSE_ARM_RATE_HZ = 1000000;
const pulseArm = () => tPostJ('/api/adc/pulse-arm', { rate: PULSE_ARM_RATE_HZ });
const pulseDisarm = () => tPostJ('/api/adc/pulse-disarm', {});
const hvEnable = (chan, on) => tPostJ('/api/stm32/hv-enable', { ch: chan, on });
// Is the channel's HV output currently energised? (hv_status pin level, same
// source the Power-view On/Off tiles use.) Lets a test respect a pre-existing
// HV state instead of unconditionally toggling it.
const hvIsOn = async (chan) => {
  const st = await tGetJ('/api/stm32/hv-status');
  return !!(st && st.ok && (chan === 'focus' ? st.focus_on : st.emission_on));
};
// The backend converts mA to the "ei" wiper with its one copy of the scale
// (ct/hw_scale.py); the GUI keeps none of its own.
const setEmiLimit = (mA) => tPostJ('/api/hv/set-i', { ma: mA });
const readAds = () => tGetJ('/api/stm32/ads1115');
// Read a DS3502 wiper (0-127) — used to capture/restore a pre-existing HV setpoint
// exactly (the measured voltage is too coarse/unreliable to round-trip).
const readWiper = async (ds) => { const j = await tGetJ(`/api/stm32/ds3502?ch=${ds}`); return (j && j.ok && j.wiper != null) ? j.wiper : null; };

// ---- HV setpoint LUT --------------------------------------------------------
// The firmware closed loop (hv_set_target) walks the DS3502 toward an ADS target
// and drifts / never settles reliably. Instead we calibrate once: sweep the
// wiper, read the measured ADS voltage at each step, and store a wiper→V LUT.
// Setting a voltage then becomes a stable, repeatable direct wiper write — no
// loop, no drift. The LUT lives on the host (backend /api/hv-lut), keyed by the
// master controller + channel.
/** Per HV channel: DS3502 channel name (wiper) and ADS1115 voltage field. source: STM32 API channel names. unit: none */
const HV_V_CH = {
  emission: { ds: 'ev', ads: 'emiss_v' },
  focus:    { ds: 'fv', ads: 'focus_v' },
};
const lutCache = { emission: null, focus: null };          // {points:[{wiper,v}], max_mag, ts}
const lutLoad = async (chan) => {
  const j = await tGetJ(`/api/hv-lut?chan=${chan}`);
  lutCache[chan] = (j && j.ok && Array.isArray(j.points) && j.points.length >= 2) ? j : null;
  return lutCache[chan];
};
const lutSave = (chan, points, maxMag) => tPostJ('/api/hv-lut/save', { chan, points, max_mag: maxMag });
// Direct DS3502 wiper write (loop bypassed). One quick retry on the busy-bus 502.
async function dsWrite(ch, wiper) {
  let j = await tPostJ('/api/stm32/ds3502-set', { ch, wiper: Math.max(0, Math.min(DS3502_WIPER_MAX, Math.round(wiper))) });
  if (!j.ok && j.status === HTTP_BAD_GATEWAY) { await tSleep(DS_RETRY_DELAY_MS); j = await tPostJ('/api/stm32/ds3502-set', { ch, wiper: Math.max(0, Math.min(DS3502_WIPER_MAX, Math.round(wiper))) }); }
  return j;
}
// Interpolate a target magnitude (V, positive) → wiper using the cached LUT.
// Points are (wiper, signed-V); we work in magnitudes which rise with the wiper.
// Returns {wiper, expectV (signed), clamped}. null if no LUT.
function lutWiperForV(chan, magV) {
  const lut = lutCache[chan]; if (!lut) return null;
  const sign = (lut.points.find((p) => p.v !== 0) || { v: -1 }).v < 0 ? -1 : 1;
  // Sort by wiper index (sweep order), then keep only monotonically increasing
  // magnitudes. A glitched sample at the top of the sweep (e.g. wiper=127 → 4V
  // after wiper=114 → 365V) would otherwise sort to pts[0] and corrupt
  // interpolation for low target voltages.
  const raw = lut.points.map((p) => ({ w: p.wiper, m: Math.abs(p.v) }))
    .sort((a, b) => a.w - b.w);
  const pts = []; let maxSeen = -1;
  for (const p of raw) { if (p.m >= maxSeen) { pts.push(p); maxSeen = p.m; } }
  const targetV = Math.abs(magV);
  if (targetV <= pts[0].m) return { wiper: pts[0].w, expectV: sign * pts[0].m, clamped: targetV < pts[0].m && pts[0].m > 0 };
  const last = pts[pts.length - 1];
  if (targetV >= last.m) return { wiper: last.w, expectV: sign * last.m, clamped: targetV > last.m };
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (targetV >= a.m && targetV <= b.m) {
      const f = (b.m === a.m) ? 0 : (targetV - a.m) / (b.m - a.m);
      return { wiper: Math.round(a.w + f * (b.w - a.w)), expectV: sign * targetV, clamped: false };
    }
  }
  return { wiper: last.w, expectV: sign * last.m, clamped: true };
}
// Linear wiper estimate, used ONLY when there is no LUT at all:
// wiper ≈ |V| / full-scale × 127. Approximate — gets HV into the right ballpark.
const hardcodedWiper = (chan, magV) => Math.max(0, Math.min(DS3502_WIPER_MAX, Math.round(Math.abs(magV) / HV_FULL_V[chan] * DS3502_WIPER_MAX)));
// Set a channel to a target magnitude from the calibrated LUT. A request outside
// the LUT's range is CLAMPED to its end (above the top -> the top wiper, the
// most the rail was measured to reach) and reported (clamped: true) -- the same
// as the backend's /api/hv/set-v. The linear formula is used only with no LUT.
// Returns {ok, wiper, expectV, clamped, method} — method 'lut' | 'lut(clamped)' | 'formula(no-LUT)'.
async function lutSetV(chan, magV) {
  if (!lutCache[chan]) await lutLoad(chan);
  const hit = lutWiperForV(chan, magV);
  if (hit) {
    const j = await dsWrite(HV_V_CH[chan].ds, hit.wiper);
    return { ...j, ok: j.ok, wiper: hit.wiper, expectV: hit.expectV, clamped: hit.clamped,
             method: hit.clamped ? 'lut(clamped)' : 'lut' };
  }
  const w = hardcodedWiper(chan, magV);
  const j = await dsWrite(HV_V_CH[chan].ds, w);
  return { ...j, ok: j.ok, wiper: w, expectV: -(w / DS3502_WIPER_MAX * HV_FULL_V[chan]), clamped: false,
           method: 'formula(no-LUT)' };
}
// Safe teardown: zero the voltage wiper (replaces the old hv-clear-target).
const lutZeroV = (chan) => dsWrite(HV_V_CH[chan].ds, 0);
// Read the measured channel voltage (signed V), averaged over a few samples.
async function lutMeasV(chan, samples = 3) {
  let sum = 0, n = 0;
  for (let i = 0; i < samples; i++) {
    const a = await readAds();
    const v = a && a.ok ? a[HV_V_CH[chan].ads] : null;
    if (v != null) { sum += +v; n++; }
    await tSleep(ADS_SAMPLE_GAP_MS);
  }
  return n ? sum / n : null;
}
// Sweep the wiper in `steps` even increments across 0..127, read the measured
// voltage at each, and build + save the LUT. Requires HV already enabled on the
// channel (we refuse to silently energise). onStep(i, total, wiper, v) for UI.
async function lutCalibrate(chan, opts = {}) {
  const steps = Math.max(2, opts.steps || LUT_DEFAULT_STEPS);
  const settleMs = opts.settleMs || LUT_DEFAULT_SETTLE_MS;
  const onStep = opts.onStep || (() => {});
  const isAbort = opts.isAbort || (() => false);
  const st = await tGetJ(`/api/stm32/hv-status`);
  const on = st && st.ok && (chan === 'focus' ? st.focus_on : st.emission_on);
  if (!on) return { ok: false, error: `enable ${chan} HV first (sweep won't energise it)` };
  const wipers = [];
  for (let i = 0; i <= steps; i++) wipers.push(Math.round((i / steps) * DS3502_WIPER_MAX));
  const points = [];
  try {
    for (let i = 0; i < wipers.length; i++) {
      if (isAbort()) return { ok: false, error: 'aborted', points };
      const w = wipers[i];
      const dw = await dsWrite(HV_V_CH[chan].ds, w);
      if (!dw.ok) return { ok: false, error: `wiper ${w} write failed: ${dw.error || dw.status}`, points };
      await tSleep(settleMs);
      const v = await lutMeasV(chan);
      points.push({ wiper: w, v: v == null ? 0 : +v.toFixed(2) });
      onStep(i + 1, wipers.length, w, v);
    }
  } finally {
    await lutZeroV(chan);                                    // leave it safe
  }
  const maxMag = points.length ? Math.max(...points.map((p) => Math.abs(p.v))) : 0;
  if (maxMag < 1) return { ok: false, error: 'calibration captured no voltage (all readings ~0) — check HV enable / ADS wiring', points };
  const save = await lutSave(chan, points, +maxMag.toFixed(1));
  if (save.ok) { lutCache[chan] = { points, max_mag: +maxMag.toFixed(1), ts: save.ts }; }
  return { ok: save.ok, error: save.error, points, max_mag: +maxMag.toFixed(1) };
}

// Set a channel via the LUT and let it settle (replaces the closed-loop wait).
// Set HV (LUT or formula fallback) and let it settle. Returns true if the wiper
// write succeeded (via either path) — callers MUST check this before enabling HV
// or firing, so a failed DS3502 write never leaves HV at an unknown setpoint.
async function setHvAndWait(chan, magV, timeoutMs = HV_SET_TIMEOUT_MS) {
  const r = await lutSetV(chan, magV);
  if (!r.ok) { tMsg(`HV ${chan} not set — DS3502 wiper write failed (${r.error || r.status || '?'}).`, 'bad'); return false; }
  if (r.clamped) {
    tMsg(`⚠ ${chan} −${Math.abs(magV)} V is outside the LUT range — set to ≈${Math.round(r.expectV)} V (wiper ${r.wiper}).`, 'bad');
  } else if (r.method !== 'lut') {
    tMsg(`⚠ ${chan} −${Math.abs(magV)} V set via formula (wiper ${r.wiper}) — no LUT; Calibrate for accuracy.`, 'bad');
  }
  await tSleep(Math.min(timeoutMs, HV_WIPER_SETTLE_MS));                    // direct wiper settles fast
  return true;
}
async function pulseCursor() { const j = await tGetJ('/api/pulse-events?since=0'); return (j && j.last_id) || 0; }
// Fire one pulse and return its measurement. ALWAYS returns an object, never
// null: `unusable` is a short reason string whenever there is no trustworthy
// current, and `mA`/`netMa` are then null rather than 0. Callers must branch on
// `unusable` — a failed measurement that comes back as 0 mA is indistinguishable
// from a filament that really emitted nothing, and gets averaged, plotted,
// classified and saved as if it were a reading.
async function fireAndMeasure(cur, ctrl, ch, pos, widthUs) {
  await firePulse(ctrl, ch, pos, widthUs);
  // Poll until a NEW event (id > cursor) lands rather than a single fixed wait —
  // a slow EVT_PULSE would otherwise read 0 mA and look like "no emission".
  const settle = Math.max(PULSE_EVENT_MIN_WAIT_MS, widthUs / US_PER_MS + PULSE_EVENT_MARGIN_MS);
  const deadline = Date.now() + settle + PULSE_EVENT_EXTRA_MS;
  let evs = [];
  do {
    await tSleep(PULSE_EVENT_POLL_MS);
    const j = await tGetJ(`/api/pulse-events?since=${cur.id}`);
    evs = (j && j.events) || [];
    if (evs.length) { cur.id = (j.last_id != null) ? j.last_id : evs[evs.length - 1].id; break; }
  } while (Date.now() < deadline);
  if (!evs.length) return { unusable: 'no event', mA: null, netMa: null, peak: null, plateau: null, bg: null };
  const e = evs[evs.length - 1];
  // background_n = samples that actually backed `bg`. 0 means the STM32
  // measured NO background for this pulse: `bg` is 0 because nothing was
  // averaged, not because the baseline was at zero. peakToMa is affine with a
  // large negative offset (peakToMa(0) ≈ −32 mA), so plateauMa − peakToMa(0)
  // would hand back a current tens of mA too high — a legal-looking number
  // with nothing behind it. Refuse it rather than average it into a result.
  // Checked BEFORE anything else about bg: with no background, bg_sigma4 is 0
  // too, and reading that first files a missing background as a dead front end
  // and sends someone to check an analog path that is fine.
  // null (old firmware that does not report the field) is NOT 0 — it falls
  // through and is measured as before, which is all that firmware can offer.
  if (e.background_n === 0) {
    return { unusable: 'no background', mA: null, netMa: null, peak: e.peak, plateau: e.plateau, bg: null,
             id: e.id, background_n: 0, background_gap: e.background_gap };
  }
  // Per-pulse summary carries raw ADC counts: peak (highest single sample),
  // plateau (arithmetic MEAN of the envelope samples: plateau_sum/plateau_n over
  // (rise + plateau_margin, fall]). plateau_margin is 0 in everything this repo
  // ships, so it is the mean over the WHOLE envelope, rise and fall ramps
  // INCLUDED — not "the steady region with edges excluded", as this comment
  // used to claim. That makes it a systematic UNDER-read of the flat top, by
  // roughly the ramp fraction of the pulse: negligible on a 5 ms shot, not on a
  // short one. There is also no trailing margin in the firmware at all, so the
  // falling ramp is always in the average even if plateau_margin is set.
  // bg (baseline). peakToMa is affine,
  // so (plateau − bg) → net emission current. Use the plateau-mean (NOT peak) as
  // the emission current: peak is noise-biased high (~2–3σ above the mean), while
  // the plateau-mean agrees with the steady-state ADC summary. Clamped ≥ 0.
  const peakMa = peakToMa(e.peak);
  const bgMa = (e.bg != null) ? peakToMa(e.bg) : 0;
  const plateauMa = (e.plateau != null) ? peakToMa(e.plateau) : peakMa;
  return {
    unusable: null,
    peak: e.peak, plateau: e.plateau, bg: e.bg,
    mA: Math.max(0, plateauMa - bgMa),
    peakMa, plateauMa, bgMa, netMa: plateauMa - bgMa,
    // Passed through so a caller can see a THIN background (short history) even
    // though it was good enough to subtract. null on firmware that doesn't say.
    background_n: e.background_n == null ? null : e.background_n,
    background_gap: e.background_gap == null ? null : e.background_gap,
  };
}

// ---- run lifecycle ----------------------------------------------------------
let testBusy = false, abortFlag = false;
const tMsg = (m, cls) => setMsg('testStatus', m, { cls: 'summary' + (cls ? ' ' + cls : '') });
function setRunning(on) {
  testBusy = on;
  // Pause the GUI's background pollers so they don't pile load on the master
  // ESP32 while a (HV-energising, ring-streaming) test runs.
  state.testRunning = on;
  document.querySelectorAll('.test-run').forEach((b) => { b.disabled = on; });
  const ab = $t('testAbort'); if (ab) ab.disabled = !on;
  // Re-sync the Emission/Focus enable buttons after the test — tests drive HV
  // directly (calApi) without touching the button state, so prevConn stays true
  // and the normal pollPower re-sync path never fires after the test ends.
  if (!on && state.syncHvButtons) state.syncHvButtons();
}
async function guard(needHv) {
  if (testBusy) return false;
  if (await anyRunning()) { tMsg('A schedule is running — disarm before testing.', 'bad'); return false; }
  if (needHv && !confirm('This test ENERGISES HV and fires pulses. Continue?')) return false;
  return true;
}
async function runTest(fn, needHv) {
  if (!(await guard(needHv))) return;
  abortFlag = false; setRunning(true);
  // A calibration run drives HV + heating over many steps and must not have
  // another program's writes land between them — hold the shared write lease
  // for the whole test (auto-renewed, always released, self-expiring).
  try { await lock.hold('cal & test run', fn); }
  catch (e) { tMsg('Test error: ' + ((e && e.message) || e), 'bad'); }
  finally { setRunning(false); }
}

// ---- plots ------------------------------------------------------------------
/** Bar colours per classification (ok/short/open/leak/skip/none). source: design choice. unit: CSS colour */
const BAR_COLOR = { ok: '#3fb6a0', short: '#ff5d5d', open: '#f2c14e', leak: '#b07ce8', skip: '#5a6470', none: '#2a343c' };
function drawBars(canvasId, items, opt) {
  const c = $t(canvasId); if (!c) return;
  const wPx = c.width = c.clientWidth || PLOT_DEFAULT_W_PX, hPx = c.height = PLOT_H_PX, ctx = c.getContext('2d');
  ctx.clearRect(0, 0, wPx, hPx); ctx.fillStyle = '#070b0e'; ctx.fillRect(0, 0, wPx, hPx);
  const padL = PLOT_PAD_LEFT_PX, padB = PLOT_PAD_BOTTOM_PX, padT = PLOT_PAD_TOP_PX;
  const finite = items.filter((b) => isFinite(b.value)).map((b) => b.value);
  const yMax = opt.yMax || Math.max(PLOT_MIN_SPAN, ...finite) * PLOT_Y_HEADROOM || 1;
  const x0 = padL, y0 = hPx - padB, plotW = wPx - padL - PLOT_PAD_RIGHT_PX, plotH = hPx - padB - padT;
  ctx.strokeStyle = '#243038'; ctx.beginPath(); ctx.moveTo(x0, padT); ctx.lineTo(x0, y0); ctx.lineTo(wPx - 4, y0); ctx.stroke();
  ctx.fillStyle = '#8b97a0'; ctx.font = '9px monospace'; ctx.textAlign = 'right';
  for (let t = 0; t <= 2; t++) {
    const v = yMax * t / 2, y = y0 - (v / yMax) * plotH;
    ctx.fillText(opt.fmt ? opt.fmt(v) : v.toFixed(2), x0 - 3, y + 3);
    if (t) { ctx.strokeStyle = '#141c22'; ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(wPx - 4, y); ctx.stroke(); }
  }
  ctx.textAlign = 'left'; ctx.fillText(opt.yLabel || '', x0 + 2, padT + PLOT_LABEL_DY_PX);
  const bw = plotW / CT.N_FILAMENTS;
  for (const b of items) {
    const open = !isFinite(b.value), v = open ? yMax : Math.min(b.value, yMax);
    const h = Math.max(open || b.cls === 'short' ? 3 : 1, (v / yMax) * plotH);
    ctx.fillStyle = BAR_COLOR[b.cls] || BAR_COLOR.none;
    ctx.fillRect(x0 + b.f * bw + 0.5, y0 - h, Math.max(1, bw - BAR_GAP_PX), h);
  }
  ctx.fillStyle = '#566069'; ctx.textAlign = 'center';
  for (let f = 0; f <= CT.N_FILAMENTS - 1; f += BAR_TICK_STEP_F) ctx.fillText(String(f), x0 + (f + 0.5) * bw, hPx - PLOT_XLABEL_DY_PX);
}
// line plot for a live x/y curve (calibration: Ie vs heat A; impedance: V vs I)
function drawCurve(canvasId, pts, opt) {
  const c = $t(canvasId); if (!c) return;
  const wPx = c.width = c.clientWidth || PLOT_DEFAULT_W_PX, hPx = c.height = PLOT_H_PX, ctx = c.getContext('2d');
  ctx.clearRect(0, 0, wPx, hPx); ctx.fillStyle = '#070b0e'; ctx.fillRect(0, 0, wPx, hPx);
  const padL = PLOT_PAD_LEFT_PX, padB = PLOT_PAD_BOTTOM_PX, padT = PLOT_PAD_TOP_PX, x0 = padL, y0 = hPx - padB, plotW = wPx - padL - PLOT_PAD_RIGHT_PX, plotH = hPx - padB - padT;
  const xMin = opt.xMin || 0;
  const xMax = opt.xMax || Math.max(PLOT_MIN_SPAN, ...pts.map((p) => p.x)) * PLOT_X_HEADROOM;
  const yMax = Math.max(PLOT_MIN_SPAN, ...pts.map((p) => p.y)) * PLOT_Y_HEADROOM;
  ctx.strokeStyle = '#243038'; ctx.beginPath(); ctx.moveTo(x0, padT); ctx.lineTo(x0, y0); ctx.lineTo(wPx - 4, y0); ctx.stroke();
  ctx.fillStyle = '#8b97a0'; ctx.font = '9px monospace';
  ctx.textAlign = 'right'; ctx.fillText(yMax.toFixed(yMax < PLOT_Y_2DP_BELOW ? 2 : 0), x0 - 3, padT + PLOT_YTOP_LABEL_DY_PX); ctx.fillText('0', x0 - 3, y0);
  ctx.textAlign = 'left'; ctx.fillText(opt.yLabel || '', x0 + 2, padT + PLOT_LABEL_DY_PX);
  const xFmt = (v) => (xMax >= PLOT_X_INT_FROM ? v.toFixed(0) : v.toFixed(2));
  ctx.textAlign = 'center'; ctx.fillText(xFmt(xMax) + ' ' + (opt.xUnit || 'A'), wPx - PLOT_XMAX_LABEL_INSET_PX, hPx - PLOT_XLABEL_DY_PX);
  if (xMin) { ctx.textAlign = 'left'; ctx.fillText(xFmt(xMin), x0 + 2, hPx - PLOT_XLABEL_DY_PX); }
  const xPx = (x) => x0 + ((x - xMin) / (xMax - xMin)) * plotW, yPx = (y) => y0 - (y / yMax) * plotH;
  ctx.strokeStyle = '#3fb6a0'; ctx.lineWidth = CURVE_LINE_PX; ctx.beginPath();
  pts.forEach((p, i) => { i ? ctx.lineTo(xPx(p.x), yPx(p.y)) : ctx.moveTo(xPx(p.x), yPx(p.y)); });
  ctx.stroke();
  ctx.fillStyle = '#f2c14e';
  for (const p of pts) { ctx.beginPath(); ctx.arc(xPx(p.x), yPx(p.y), CURVE_DOT_RADIUS_PX, 0, CURVE_DOT_ARC_END_RAD); ctx.fill(); }
}

// least-squares fit V = (a·I² + R0)·I = a·I³ + R0·I → R0 = cold resistance (Ω),
// a = the I²-coefficient (self-heating term; power.js's measureImpedance also
// needs this one for its on-screen formula, hence returning both instead of
// just R0). curve = [{v(volts), i(amps)}]. The one and only implementation —
// this used to also be copy-pasted inline in power.js.
function fitR0(curve) {
  if (!curve || curve.length < 3) return null;
  let sI6 = 0, sI4 = 0, sI2 = 0, sI3V = 0, sIV = 0;
  for (const p of curve) { const i = p.i, i2 = i * i, i3 = i2 * i; sI6 += i3 * i3; sI4 += i2 * i2; sI2 += i2; sI3V += i3 * p.v; sIV += i * p.v; }
  const det = sI6 * sI2 - sI4 * sI4;
  let a = det ? (sI3V * sI2 - sI4 * sIV) / det : 0;
  let R0 = det ? (sI6 * sIV - sI4 * sI3V) / det : 0;
  if (R0 < 0) { R0 = 0; a = sI6 ? sI3V / sI6 : 0; }
  return { a, R0 };
}

// =========================================================================
// 1 — Filament resistance
// =========================================================================
// ---- unified test-result renderer -------------------------------------------
// Every test reports the same way: a verdict badge (PASS/FAIL/DONE) + count
// chips + an optional note + a flagged-item list. opts = { title, pass:
// true|false|null (null = neutral DONE), counts:[{n,label,bad?}], note?,
// flagged?:[str] }.
function testResult(elId, opts) {
  const el = $t(elId); if (!el) return;
  const badge = opts.pass == null ? '<span class="tr-badge done">DONE</span>'
    : opts.pass ? '<span class="tr-badge ok">PASS</span>' : '<span class="tr-badge fail">FAIL</span>';
  const counts = (opts.counts || []).map((c) =>
    `<span class="tr-count${c.bad ? ' bad' : ''}">${c.n} ${c.label}</span>`).join('');
  const flag = (opts.flagged && opts.flagged.length)
    ? `<div class="tr-flagged">${opts.flagged.slice(0, FLAGGED_LIST_MAX).join(' · ')}${opts.flagged.length > FLAGGED_LIST_MAX ? ` · +${opts.flagged.length - FLAGGED_LIST_MAX} more` : ''}</div>`
    : '';
  el.className = 'summary tr' + (opts.pass === false ? ' bad' : '');
  el.innerHTML = `<div class="tr-head">${badge} <b>${opts.title}</b> ${counts}</div>`
    + (opts.note ? `<div class="tr-note">${opts.note}</div>` : '') + flag;
}

async function test1() {
  const settle = Math.max(0, parseInt($t('t1Settle').value, DECIMAL_RADIX) || 3) * MS_PER_S;
  const shortR = parseFloat($t('t1Short').value) || T1_SHORT_R_DEFAULT_OHM, openMa = parseFloat($t('t1OpenMa').value) || T1_OPEN_MA_DEFAULT_MA;
  tMsg('Setting all filaments to STANDBY (0.8 V)…');
  const p = await prepPost({ state: 3 });
  // STANDBY can fail per-filament when a power channel is bad. Don't abort the
  // whole test — skip the failed filaments, flag them in the report, and measure
  // the rest. Only bail if NOTHING could be put to standby (no link / all bad).
  const prepFailed = new Set((p.failed || []).map(Number));
  const applied = p.applied != null ? p.applied
    : (p.results ? Object.values(p.results).reduce((a, r) => a + (r.applied || 0), 0) : 0);
  if (applied === 0) {
    const why = p.error || (p.results ? Object.values(p.results).map((r) => r.error).filter(Boolean).join('; ') : '') || 'check power';
    tMsg(`Standby failed on all filaments — ${why}.`, 'bad'); return;
  }
  if (prepFailed.size) tMsg(`⚠ Standby failed on ${prepFailed.size} filament(s) — skipping, will report. Settling…`, 'bad');
  for (let s = settle; s > 0 && !abortFlag; s -= STANDBY_COUNTDOWN_STEP_MS) { tMsg(`Settling at standby… ${(s / MS_PER_S).toFixed(1)} s`); await tSleep(Math.min(STANDBY_COUNTDOWN_STEP_MS, s)); }
  if (abortFlag) { tMsg('Aborted.'); return; }
  tMsg('Reading INA219 V/I…');
  const fmap = await loadFilMap(); const items = []; const bad = []; const skipped = []; let okN = 0;
  for (const cid of [1, 2]) {
    const j = await tGetJ(`/api/board-snapshot?controller=${cid}`); if (!j.ok) continue;
    const byBoard = {}; (j.boards || []).forEach((b) => { byBoard[`${b.channel}.${b.mux_port}`] = b; });
    for (let f = 0; f < CT.N_FILAMENTS; f++) {
      const m = fmap[f]; if (!m || m.ctrl !== cid) continue;
      if (prepFailed.has(f)) { items.push({ f, value: 0, cls: 'skip' }); skipped.push(`F${f}`); continue; }
      const b = byBoard[`${m.ch}.${m.pos}`]; if (!b || !b.present) continue;
      // The snapshot is the firmware's board cache: a value can be missing
      // (null) or older than the standby itself. Neither is a measurement of
      // this standby -- skip it rather than read null as 0 V (= a "short").
      if (b.bus_mV == null || b.current_mA == null || b.age_ms == null || b.age_ms > settle) {
        items.push({ f, value: 0, cls: 'skip' }); skipped.push(`F${f} (no fresh reading)`); continue;
      }
      const mA = b.current_mA, V = b.bus_mV / MV_PER_V, R = mA > 0 ? V / (mA / MA_PER_A) : Infinity;
      let cls;
      if (b.tps_fault || R < shortR) { cls = 'short'; bad.push(`F${f}: SHORT`); }
      else if (mA < openMa) { cls = 'open'; bad.push(`F${f}: OPEN`); }
      else { cls = 'ok'; okN++; }
      items.push({ f, value: cls === 'short' ? (isFinite(R) ? R : 0) : R, cls });
    }
  }
  drawBars('t1Plot', items, { yLabel: 'R (Ω)', yMax: 1.0, fmt: (v) => v.toFixed(2) });
  const shortN = bad.filter((s) => s.includes('SHORT')).length;
  const openN = bad.filter((s) => s.includes('OPEN')).length;
  testResult('t1Result', {
    title: 'Filament resistance',
    pass: bad.length === 0 && skipped.length === 0,
    counts: [{ n: okN, label: 'ok' }, { n: shortN, label: 'short', bad: shortN > 0 },
      { n: openN, label: 'open', bad: openN > 0 }, { n: skipped.length, label: 'standby-fail', bad: skipped.length > 0 }],
    flagged: bad.concat(skipped.map((s) => `${s} standby-fail`)),
  });
  tMsg(`Resistance done — ${okN} ok, ${bad.length} flagged, ${skipped.length} standby-fail (skipped).`, (bad.length || skipped.length) ? 'bad' : '');
}

// =========================================================================
// 2 — Emission short scan (no heating)
// =========================================================================
// Two-phase ADS1115 scan. Phase 1: turn on all bits in a channel at once,
// read ADS1115 — 12 scans total. Phase 2: per-bit scan on any suspect channel.
// HV-on window per measurement ≈ settleMs + one ADS1115 read (~100 ms total).
async function test2() {
  const magV = Math.abs(parseFloat($t('t2V').value) || T2_V_DEFAULT_V);
  const limMa = parseFloat($t('t2Lim').value) || T2_LIMIT_DEFAULT_MA;
  const settleMs = Math.max(MIN_SETTLE_MS, parseInt($t('t2Width').value, DECIMAL_RADIX) || T2_SETTLE_DEFAULT_MS);
  const thr = parseFloat($t('t2Thr').value) || T2_THR_DEFAULT_MA;

  const fmap = await loadFilMap();

  // Group filaments by controller + channel
  const chanMap = {};
  for (const [fs, m] of Object.entries(fmap)) {
    const key = `${m.ctrl}-${m.ch}`;
    if (!chanMap[key]) chanMap[key] = { ctrl: m.ctrl, ch: m.ch, bits: [] };
    chanMap[key].bits.push({ f: +fs, pos: m.pos });
  }
  const chanList = Object.values(chanMap).sort((a, b) => a.ctrl - b.ctrl || a.ch - b.ch);

  const hvBit = (ctrl, ch, bit, val) =>
    tPostJ('/api/cmd', { controller: ctrl, command: 'HV_SET_BIT', channel: ch, bit, value: val, force: true });

  const bitOn  = (ctrl, ch, pos) => hvBit(ctrl, ch, pos, 1);
  const bitOff = (ctrl, ch, pos) => hvOffChecked(ctrl, ch, pos);

  const emWasOn = await hvIsOn('emission');
  let priorWiper = null;
  if (emWasOn) priorWiper = await readWiper('ev');

  const filResult = {};   // filament → {mA, cls}
  const shorts = [];

  try {
    tMsg('All filaments → SLEEP…');
    const p = await prepPost({ state: 2 });
    if (!p.ok) { tMsg('Sleep failed: ' + (p.error || ''), 'bad'); return; }

    tMsg(`Emission → −${magV} V @ ${limMa} mA…`);
    if (!(await setHvAndWait('emission', magV))) return;
    await setEmiLimit(limMa);
    if (!emWasOn) await hvEnable('emission', true);
    await tSleep(EMISSION_SETTLE_MS);

    // ── Phase 1: channel scan (all bits on simultaneously) ──────────────────
    tMsg(`Phase 1 — ${chanList.length} channel scans…`);
    const suspectChans = [];
    for (let ci = 0; ci < chanList.length; ci++) {
      if (abortFlag) { tMsg('Aborted.'); return; }
      const chan = chanList[ci];
      tMsg(`Channel ${ci + 1}/${chanList.length}: P${chan.ctrl}·CH${chan.ch + 1} (${chan.bits.length} bits)…`);

      await Promise.all(chan.bits.map(({ pos }) => bitOn(chan.ctrl, chan.ch, pos)));
      await tSleep(settleMs);
      const ads = await readAds();
      await Promise.all(chan.bits.map(({ pos }) => bitOff(chan.ctrl, chan.ch, pos)));

      const iMa = (ads && ads.ok) ? Math.abs(ads.emiss_i_ma) : 0;
      if (iMa > thr) {
        suspectChans.push(chan);
        tMsg(`  ↑ P${chan.ctrl}·CH${chan.ch + 1}: ${iMa.toFixed(1)} mA — suspect, queued for bit scan`);
      } else {
        // Whole channel clean — mark all its filaments ok at 0 mA
        for (const { f } of chan.bits) filResult[f] = { mA: 0, cls: 'ok' };
      }
    }

    // ── Phase 2: per-bit scan on suspect channels ────────────────────────────
    for (const chan of suspectChans) {
      if (abortFlag) { tMsg('Aborted.'); return; }
      tMsg(`Phase 2 — P${chan.ctrl}·CH${chan.ch + 1}: scanning ${chan.bits.length} bits…`);
      for (const { f, pos } of chan.bits) {
        if (abortFlag) { tMsg('Aborted.'); return; }
        await bitOn(chan.ctrl, chan.ch, pos);
        await tSleep(settleMs);
        const ads = await readAds();
        await bitOff(chan.ctrl, chan.ch, pos);

        const iMa = (ads && ads.ok) ? Math.abs(ads.emiss_i_ma) : 0;
        const isShort = iMa > thr;
        filResult[f] = { mA: iMa, cls: isShort ? 'short' : 'ok' };
        if (isShort) shorts.push(`F${f} (P${chan.ctrl}·CH${chan.ch + 1}.${pos + 1}): ${iMa.toFixed(1)} mA`);
      }
    }

    const items = Object.entries(filResult)
      .map(([fs, r]) => ({ f: +fs, value: r.mA, cls: r.cls }))
      .sort((a, b) => a.f - b.f);
    drawBars('t2Plot', items, { yLabel: 'Ie (mA)', yMax: Math.max(limMa, thr * 2), fmt: (v) => v.toFixed(0) });
    const suspectLabels = suspectChans.map((c) => `P${c.ctrl}·CH${c.ch + 1}`);
    testResult('t2Result', {
      title: 'Emission short scan',
      pass: shorts.length === 0,
      counts: [
        { n: chanList.length, label: 'channels' },
        { n: suspectChans.length, label: 'suspect', bad: suspectChans.length > 0 },
        { n: shorts.length, label: 'short', bad: shorts.length > 0 },
      ],
      note: suspectLabels.length ? 'suspects: ' + suspectLabels.join(', ') : undefined,
      flagged: shorts,
    });
    tMsg(`Scan done — ${shorts.length ? shorts.length + ' short' : 'all green'}.`, shorts.length ? 'bad' : '');

  } finally {
    // Every switch on every controller scanned, not just the ones we think are
    // on: a command that never came back may have closed one we never recorded.
    await hvAllOffOrWarn(chanList.map((c) => c.ctrl), 'emission short scan end');
    if (emWasOn) {
      if (priorWiper != null) await dsWrite('ev', priorWiper);
    } else {
      await hvEnable('emission', false); await lutZeroV('emission');
    }
  }
}

// =========================================================================
// 3 — Focus leak scan (emission ON, focus OFF, read focus V per filament)
// =========================================================================
// No heating (every filament at SLEEP: iso rail on, cold). Emission ON at
// −V with a 20 mA limit, focus OFF (wiper 0). Per filament: close its grid
// MOSFET, read the ADS1115 focus voltage, open it. A filament whose focus side
// is connected to its emission side (a leak) pulls the focus reading up to
// about the emission voltage; a healthy one leaves focus at its baseline.
// The baseline (focus with every switch open) is read before the scan and
// again after it: the focus reading at rest is not 0 V, so each filament is
// judged by how far it moved focus from that baseline toward the emission
// voltage -- leak if it covered at least `leak %` of the distance.
async function test3() {
  const emV = Math.abs(parseFloat($t('t3V').value) || T3_V_DEFAULT_V);
  const settleMs = Math.max(MIN_SETTLE_MS, parseInt($t('t3Width').value, DECIMAL_RADIX) || T3_SETTLE_DEFAULT_MS);
  const frac = Math.min(1, Math.max(T3_FRAC_MIN, (parseFloat($t('t3VThr').value) || T3_LEAK_THR_DEFAULT_PCT) / PERCENT));
  const limitMa = Math.max(1, parseFloat($t('t3Limit').value) || T3_LIMIT_DEFAULT_MA);
  if (emV > HV_FULL_V.emission) { tMsg(`emission ${emV} V is above the 350 V rail`, 'bad'); return; }
  // Never write a setpoint over a rail someone else left live.
  if (await hvIsOn('emission')) { tMsg('Emission is already ON — turn it off first; this test sets its own voltage.', 'bad'); return; }
  if (await hvIsOn('focus')) { tMsg('Focus is ON — turn it off first; this test needs focus OFF.', 'bad'); return; }
  if (await anyRunning()) { tMsg('A schedule is running — not testing now.', 'bad'); return; }
  const st = await tGetJ('/api/status');
  const conn = new Set(Object.entries((st && st.controllers) || {}).filter(([, c]) => c && c.connected).map(([k]) => +k));
  const fmap = await loadFilMap();
  let fils = Object.keys(fmap).map(Number).filter((f) => conn.has(fmap[f].ctrl)).sort((a, b) => a - b);

  const hvBit = (ctrl, ch, bit, val) =>
    tPostJ('/api/cmd', { controller: ctrl, command: 'HV_SET_BIT', channel: ch, bit, value: val, force: true });
  // Focus and emission magnitudes, averaged over n ADS reads; null if none read.
  const readBoth = async (n) => {
    let sf = 0, se = 0, k = 0;
    for (let i = 0; i < n; i++) {
      const a = await readAds();
      if (a && a.ok && a.focus_v != null && a.emiss_v != null) { sf += Math.abs(+a.focus_v); se += Math.abs(+a.emiss_v); k++; }
      if (i < n - 1) await tSleep(T3_GRID_GAP_MS);
    }
    return k ? { foc: sf / k, em: se / k } : null;
  };

  let prepped = [];
  const items = [], leaks = [], results = {};
  let base0 = null, base1 = null, railRead = null, nLeak = 0, nOk = 0, nSkip = 0;
  drawBars('t3Plot', [], { yLabel: 'Vfocus (V)', yMax: emV * FOCUS_PLOT_HEADROOM, fmt: (v) => v.toFixed(1) });

  try {
    // Cold, on the iso rail: STOP then SLEEP (never skip a step). No heating.
    tMsg(`Focus leak scan: SLEEP ${fils.length} filaments (cold)…`);
    await prepPost({ state: 1, filaments: fils });
    const sl = await prepPost({ state: 2, filaments: fils });
    if (!sl.ok) { tMsg('SLEEP failed: ' + (sl.error || ''), 'bad'); return; }
    const skipped = new Set([...(sl.dead_skipped || [])]);
    fils = fils.filter((f) => !skipped.has(f));
    prepped = fils.slice();

    await lutZeroV('focus');                                   // focus stays OFF, wiper 0
    await setEmiLimit(limitMa);
    tMsg(`Emission → −${emV} V (limit ${limitMa} mA), focus OFF…`);
    if (!(await setHvAndWait('emission', emV))) return;
    await hvEnable('emission', true);
    await tSleep(HV_RAIL_SETTLE_MS);
    railRead = await lutMeasV('emission', 3);
    if (railRead == null || Math.abs(railRead) < HV_RAIL_TOL_LOW * emV || Math.abs(railRead) > HV_RAIL_TOL_HIGH * emV) {
      tMsg(`Emission rail did not reach −${emV} V (read ${railRead == null ? 'nothing' : railRead.toFixed(1) + ' V'}) — not scanning. `
        + 'Check the emission current limit and the HV LUT.', 'bad');
      return;
    }
    base0 = await readBoth(3);
    if (!base0) { tMsg('ADS1115 read failed — cannot read the focus baseline; not scanning.', 'bad'); return; }
    tMsg(`Baseline (all switches open): focus ${base0.foc.toFixed(1)} V, emission ${base0.em.toFixed(1)} V. Scanning ${fils.length} filaments…`);

    for (let i = 0; i < fils.length; i++) {
      if (abortFlag) { tMsg('Aborted.'); break; }
      const f = fils[i], m = fmap[f];
      tMsg(`Focus leak: ${i + 1}/${fils.length} (F${f} · ${filBoard(m)})…`);
      const on = await hvBit(m.ctrl, m.ch, m.pos, 1);
      await tSleep(settleMs);
      const r = (on && on.ok) ? await readBoth(2) : null;
      await hvOffChecked(m.ctrl, m.ch, m.pos);
      const span = r ? r.em - base0.foc : 0;           // what a full leak would add
      if (!on || !on.ok || !r || span < T3_MIN_SPAN_V) {
        const why = !on || !on.ok ? `switch command failed (${(on && on.error) || 'no reply'})`
          : !r ? 'ADS1115 read failed' : `emission ${r.em.toFixed(1)} V too close to the focus baseline to judge`;
        results[f] = { verdict: 'unmeasured', reason: why };
        items.push({ f, value: 0, cls: 'skip' }); nSkip++;
        tMsg(`F${f} (${filBoard(m)}): unmeasured — ${why}`, 'bad');
      } else {
        const ratio = (r.foc - base0.foc) / span;
        const leak = ratio >= frac;
        results[f] = { focus_v: +r.foc.toFixed(1), emission_v: +r.em.toFixed(1), ratio: +ratio.toFixed(3), verdict: leak ? 'leak' : 'ok' };
        items.push({ f, value: r.foc, cls: leak ? 'leak' : 'ok' });
        if (leak) { nLeak++; leaks.push(`F${f} (${filBoard(m)}): focus ${r.foc.toFixed(1)} V vs emission ${r.em.toFixed(1)} V (${Math.round(ratio * PERCENT)}%)`); }
        else nOk++;
      }
      drawBars('t3Plot', items, { yLabel: 'Vfocus (V)', yMax: emV * FOCUS_PLOT_HEADROOM, fmt: (v) => v.toFixed(1) });
    }
    base1 = await readBoth(3);
  } finally {
    await hvAllOffOrWarn(fils.map((f) => fmap[f].ctrl), 'focus leak scan end');
    // HV comes down FIRST, then the filaments.
    await hvEnable('emission', false); await lutZeroV('emission');
    if (prepped.length) await prepPost({ state: 1, filaments: prepped });
  }
  if (!base0) return;
  // A focus reading that did not come back to its baseline after the scan means
  // the per-filament readings were riding on something else: say so.
  const drift = base1 ? base1.foc - base0.foc : null;
  const driftBad = drift == null || Math.abs(drift) > T3_DRIFT_FRAC * Math.max(T3_DRIFT_FLOOR_V, (railRead ? Math.abs(railRead) : emV) - base0.foc);
  testResult('t3Result', {
    title: 'Focus leak scan', pass: nLeak === 0 && nSkip === 0 && !driftBad && fils.length > 0,
    counts: [{ n: fils.length, label: 'tested' }, { n: nOk, label: 'ok' },
             { n: nLeak, label: 'leak', bad: nLeak > 0 }, { n: nSkip, label: 'unmeasured', bad: nSkip > 0 }],
    note: `emission −${emV} V (read ${railRead == null ? '?' : Math.abs(railRead).toFixed(1)} V) @ ${limitMa} mA · focus baseline `
      + `${base0.foc.toFixed(1)} → ${base1 ? base1.foc.toFixed(1) : '?'} V after · leak ≥ ${Math.round(frac * PERCENT)}% of the way to emission`
      + (driftBad ? ' · ⚠ focus baseline did not return — results unreliable' : ''),
    flagged: leaks,
  });
  const save = await tPostJ('/api/calibration/save', { name: 'focus_leak_scan',
    data: { params: { emissionV: -emV, limitMa, settleMs, leakFrac: frac }, rail_v: railRead,
            baseline: { before: base0, after: base1 }, results } });
  tMsg(`Focus leak scan done — ${nLeak} leak, ${nOk} ok, ${nSkip} unmeasured`
    + (driftBad ? ' · focus baseline drifted' : '') + (save && save.ok ? ' · saved' : ' · NOT saved'),
  (nLeak || nSkip || driftBad) ? 'bad' : '');
}

// =========================================================================
// 4 — Emission path R_eq sweep (cold MOSFET test at n emission voltages)
// =========================================================================
// Every filament COLD (SLEEP: iso rail on, no heating), so the only path for
// emission current is the sub-board's two diodes + its resistor through the
// grid MOSFET: I = (V − Vf) / R. One voltage cannot tell a healthy path from a
// front-end offset (a −0.4 mA offset reads as "dead" at 16 V), so the rail is
// stepped through n ≥ 3 voltages and each filament's I–V points are fitted to a
// line: the SLOPE gives R_eq, the intercept gives Vf, and an offset moves only
// the intercept. The rail is read back at every step and the sweep stops if it
// is not where it was set -- a rail that did not come up must not be measured.
function fitLine(pts) {
  const n = pts.length; if (n < 2) return null;
  let sx = 0, sy = 0, sxx = 0, sxy = 0, syy = 0;
  for (const [x, y] of pts) { sx += x; sy += y; sxx += x * x; sxy += x * y; syy += y * y; }
  const d = n * sxx - sx * sx; if (!d) return null;
  const a = (n * sxy - sx * sy) / d, b = (sy - a * sx) / n;
  const ssTot = syy - sy * sy / n, ssRes = pts.reduce((t, [x, y]) => t + (y - a * x - b) ** 2, 0);
  return { a, b, r2: ssTot > 0 ? 1 - ssRes / ssTot : 0 };
}
async function test4() {
  const vStart = Math.abs(parseFloat($t('t4VStart').value) || T4_VSTART_DEFAULT_V);
  const vStep = Math.abs(parseFloat($t('t4VStep').value) || T4_VSTEP_DEFAULT_V);
  const nV = Math.max(3, parseInt($t('t4N').value, DECIMAL_RADIX) || 4);
  const limitMa = Math.max(1, parseFloat($t('t4Limit').value) || T4_LIMIT_DEFAULT_MA);
  const widthUs = parseInt($t('t4Width').value, DECIMAL_RADIX) || T4_WIDTH_DEFAULT_US;
  const shots = Math.max(1, parseInt($t('t4Shots').value, DECIMAL_RADIX) || 3);
  const rNom = parseFloat($t('t4RNom').value) || T4_RNOM_DEFAULT_KOHM;      // kΩ
  const tol = (parseFloat($t('t4Tol').value) || T4_TOL_DEFAULT_PCT) / PERCENT;
  const volts = Array.from({ length: nV }, (_, i) => vStart + i * vStep);
  if (volts[volts.length - 1] > HV_FULL_V.emission) { tMsg(`top voltage ${volts[volts.length - 1]} V is above the 350 V rail`, 'bad'); return; }
  // Never write a setpoint over a rail someone else left live.
  if (await hvIsOn('emission')) { tMsg('Emission is already ON — turn it off first; this test sets its own voltages.', 'bad'); return; }
  if (await anyRunning()) { tMsg('A schedule is running — not testing now.', 'bad'); return; }
  // Only filaments on CONNECTED controllers: an unconnected one can only fail,
  // slowly, and would read as "inconclusive" for a reason unrelated to it.
  const st = await tGetJ('/api/status');
  const conn = new Set(Object.entries((st && st.controllers) || {}).filter(([, c]) => c && c.connected).map(([k]) => +k));
  const fmap = await loadFilMap();
  let fils = Object.keys(fmap).map(Number).filter((f) => conn.has(fmap[f].ctrl)).sort((a, b) => a - b);
  const pts = {}, railV = [];
  const items = [], cur = { id: await pulseCursor() };
  let prepped = [];
  try {
    // Cold, on the iso rail: STOP then SLEEP (never skip a step).
    tMsg(`Emission path R_eq sweep: SLEEP ${fils.length} filaments (cold)…`);
    await prepPost({ state: 1, filaments: fils });
    const sl = await prepPost({ state: 2, filaments: fils });
    const skipped = new Set([...(sl.dead_skipped || [])]);
    fils = fils.filter((f) => !skipped.has(f));
    prepped = fils.slice();
    for (const f of fils) pts[f] = [];
    await setEmiLimit(limitMa);
    await pulseArm(); await tSleep(PULSE_ARM_SETTLE_MS);
    for (let vi = 0; vi < volts.length; vi++) {
      if (abortFlag) { tMsg('Aborted.'); break; }
      const v = volts[vi];
      tMsg(`Emission → −${v} V (limit ${limitMa} mA)…`);
      if (!(await setHvAndWait('emission', v))) return;
      if (vi === 0) { await hvEnable('emission', true); await tSleep(HV_RAIL_SETTLE_MS); }
      const meas = await lutMeasV('emission', 3);
      railV.push({ set: v, read: meas });
      if (meas == null || Math.abs(meas) < HV_RAIL_TOL_LOW * v || Math.abs(meas) > HV_RAIL_TOL_HIGH * v) {
        tMsg(`Rail did not reach −${v} V (read ${meas == null ? 'nothing' : meas.toFixed(1) + ' V'}) — stopping the sweep. `
          + 'Check the emission current limit and the HV LUT.', 'bad');
        break;
      }
      const vAbs = Math.abs(meas);
      items.length = 0;
      for (let i = 0; i < fils.length; i++) {
        if (abortFlag) break;
        const f = fils[i], m = fmap[f];
        tMsg(`−${v} V (${vi + 1}/${nV}) · F${f} ${filBoard(m)} (${i + 1}/${fils.length})…`);
        const nets = [];
        for (let k = 0; k < shots; k++) {
          const r = await fireAndMeasure(cur, m.ctrl, m.ch, m.pos, widthUs);
          if (!r.unusable && r.netMa != null) nets.push(r.netMa);   // SIGNED: the fit takes the offset
        }
        if (nets.length) pts[f].push([vAbs, nets.reduce((a, b) => a + b, 0) / nets.length]);
        const last = pts[f].length ? pts[f][pts[f].length - 1][1] : 0;
        items.push({ f, value: Math.max(0, last), cls: nets.length ? 'ok' : 'skip' });
        drawBars('t4Plot', items, { yLabel: `I @ −${v} V (mA)`, fmt: (x) => x.toFixed(2) });
      }
    }
  } finally {
    // HV comes down FIRST, then the filaments: a rail left on while a slow
    // teardown runs is exposure with nothing being measured.
    await hvEnable('emission', false); await lutZeroV('emission'); await pulseDisarm();
    if (prepped.length) await prepPost({ state: 1, filaments: prepped });
  }
  // Fit and judge.
  const bars = [], flagged = [], fits = {};
  let nOk = 0, nDead = 0, nOdd = 0, nSkip = 0;
  for (const f of fils) {
    const p = pts[f] || [], m = fmap[f];
    const fit = p.length >= 3 ? fitLine(p) : null;
    let cls = 'skip', note = `${p.length} of ${nV} points`, rK = null, vf = null;
    if (fit) {
      rK = fit.a > 0 ? 1 / fit.a : Infinity;            // mA/V -> kΩ
      vf = fit.a > 0 ? -fit.b / fit.a : null;
      const iTop = p[p.length - 1][1], iExp = (p[p.length - 1][0] - T4_DIODE_DROP_V) / rNom;
      if (!(fit.a > 0) || rK > T4_OPEN_R_FACTOR * rNom || iTop < T4_OPEN_I_FRAC * iExp) { cls = 'open'; note = 'not conducting'; nDead++; }
      else if (Math.abs(rK - rNom) <= tol * rNom && fit.r2 >= T4_MIN_R2) { cls = 'ok'; note = null; nOk++; }
      else { cls = rK < rNom ? 'short' : 'open'; note = `R ${rK.toFixed(0)} kΩ, r² ${fit.r2.toFixed(2)}`; nOdd++; }
    } else nSkip++;
    fits[f] = { points: p, r_kohm: rK != null && isFinite(rK) ? +rK.toFixed(1) : null,
                vf_v: vf != null ? +vf.toFixed(2) : null, r2: fit ? +fit.r2.toFixed(3) : null, verdict: cls, note };
    bars.push({ f, value: rK != null && isFinite(rK) ? Math.min(rK, 3 * rNom) : 0, cls });
    if (cls !== 'ok') flagged.push(`F${f} ${filBoard(m)}: ${cls === 'skip' ? 'unmeasured' : cls === 'open' && note === 'not conducting' ? 'NOT conducting' : note}`);
  }
  drawBars('t4Plot', bars, { yLabel: 'R_eq (kΩ)', yMax: 3 * rNom, fmt: (x) => x.toFixed(0) });
  testResult('t4Result', {
    title: 'Emission path R_eq', pass: nOk === fils.length && fils.length > 0,
    counts: [{ n: fils.length, label: 'tested' }, { n: nOk, label: 'ok' },
             { n: nDead, label: 'not conducting', bad: nDead > 0 }, { n: nOdd, label: 'R off', bad: nOdd > 0 },
             { n: nSkip, label: 'unmeasured', bad: nSkip > 0 }],
    note: `${volts.join('/')} V · nominal ${rNom} kΩ ±${Math.round(tol * PERCENT)}% · rail read ${railV.map((r) => r.read == null ? '?' : Math.abs(r.read).toFixed(0)).join('/')} V`,
    flagged,
  });
  const save = await tPostJ('/api/calibration/save', { name: 'emission_path_req',
    data: { params: { volts, limitMa, widthUs, shots, rNom, tol }, rail: railV, fits } });
  tMsg(`R_eq sweep done — ${nOk} ok, ${nDead} not conducting, ${nOdd} R off, ${nSkip} unmeasured`
    + (save && save.ok ? ' · saved' : ' · NOT saved'), (nDead || nOdd || nSkip) ? 'bad' : '');
}

// =========================================================================
// 5 — Emission current calibration (heat sweep per filament → curve → disk)
// =========================================================================
async function test5() {
  if (!(await guard(false))) return;
  const num = (id) => { const v = $t(id).value.trim(); return v === '' ? null : Number(v); };
  const body = {
    action: 'start', first: num('t5First'), last: num('t5Last'),
    start_ma: num('t5From') ?? T5_FROM_DEFAULT_MA, end_ma: num('t5To') || T5_TO_DEFAULT_MA,
    pulses: num('t5Shots') || T5_SHOTS_DEFAULT, pulse_gap_ms: num('t5Gap') || T5_GAP_DEFAULT_MS, width_us: num('t5Width') || T5_WIDTH_DEFAULT_US,
    emission_v: Math.abs(num('t5V') || T5_V_DEFAULT_V), limit_ma: num('t5Limit') || T5_LIMIT_DEFAULT_MA, idle_ma: num('t5Idle') ?? T5_IDLE_DEFAULT_MA,
    focus_on: $t('t5FocusOn').checked, focus_v: Math.abs(num('t5FocusV') || 0),
  };
  const range = body.first == null && body.last == null ? 'every live filament'
    : `filaments ${body.first ?? 'first'}–${body.last ?? 'last'}`;
  if (!confirm(`Emission calibration on ${range}: emission −${body.emission_v} V ON (limit ${body.limit_ma} mA), `
    + `focus ${body.focus_on ? '−' + body.focus_v + ' V ON' : 'OFF'}, each filament ACTIVE ${body.start_ma} mA until stable, `
    + `then ACTIVE ${body.end_ma} mA with ${body.pulses} pulses ${body.pulse_gap_ms} ms apart fired through the climb, `
    + `left at IDLE ${body.idle_ma} mA. Continue?`)) return;
  abortFlag = false; setRunning(true);
  let abortSent = false;
  try {
    const st = await tPostJ('/api/tests/emission-cal', body);
    if (!st || !st.ok) { tMsg('Calibration not started: ' + ((st && st.error) || 'no reply'), 'bad'); return; }
    tMsg('Calibration: emission rail coming up…');
    let j = null;
    for (;;) {
      await tSleep(T5_POLL_MS);
      if (abortFlag && !abortSent) { abortSent = true; await tPostJ('/api/tests/emission-cal', { action: 'abort' }); }
      j = await tGetJ('/api/tests/emission-cal');
      if (!j || !j.ok) continue;
      const shots = j.shots || [];
      const f = shots.length ? shots[shots.length - 1].filament : null;
      if (f != null) {
        const pts = shots.filter((p) => p.filament === f && p.usable && p.heat_mA != null && p.emission_ma != null)
          .map((p) => ({ x: p.heat_mA, y: Math.max(0, p.emission_ma) })).sort((a, b) => a.x - b.x);
        drawCurve('t5Plot', pts, { xMin: Math.max(0, body.start_ma - T5_PLOT_MARGIN_MA), xMax: body.end_ma + T5_PLOT_MARGIN_MA, xUnit: 'mA',
          yLabel: `Ie (mA) · F${f}` });
      }
      if (!j.running) break;
      const lastF = j.done[j.done.length - 1];
      tMsg(`Calibration: ${j.done.length} filament(s) done`
        + (lastF ? ` · F${lastF.filament}: ${lastF.fired || 0} pulses, ${lastF.active_s ?? '?'} s at ACTIVE, ${lastF.end}` : '')
        + (abortSent ? ' · aborting after this filament…' : ''));
    }
    const res = (j && j.result) || {};
    const done = (j && j.done) || [];
    const bad = done.filter((d) => d.error);
    const cut = done.filter((d) => !d.error && d.stop_reason && d.stop_reason !== 'aborted');
    const saved = res.saved || {};
    testResult('t5Result', {
      title: 'Emission calibration', pass: j && j.error ? false : !!res.ok,
      counts: [{ n: done.length, label: 'filaments' }, { n: bad.length, label: 'STOPPED (error)', bad: bad.length > 0 },
               { n: cut.length, label: 'ended early', bad: cut.length > 0 },
               { n: ((j && j.shots) || []).length, label: 'pulses measured' }],
      note: j && j.error ? 'error: ' + j.error
        : (saved.ok ? `saved · ${saved.csv || saved.json || 'calibration/'}` : (res.saved ? `NOT saved: ${saved.error || ''}` : 'nothing saved'))
          + (res.params && res.params.emission_v_read != null ? ` · rail read ${res.params.emission_v_read} V` : ''),
      flagged: [...(res.notes || []), ...(res.problems || []),
        ...cut.map((d) => `F${d.filament}: ${d.stop_reason}`)],
    });
    tMsg(`Calibration done — ${done.length} filament(s)` + (res.aborted ? ' (aborted)' : '')
      + (saved.ok ? ', saved' : ''), (j && j.error) || bad.length ? 'bad' : '');
  } finally { setRunning(false); }
}

// =========================================================================
// 6 — Impedance sweep per filament (reuses power.js measureImpedance + fit)
// =========================================================================
async function test6() {
  const startMv = T6_START_MV;
  const endMv = Math.round(Math.min(T6_END_MAX_V, Math.max(T6_END_MIN_V, parseFloat($t('t6End').value) || T6_END_DEFAULT_V)) * MV_PER_V);
  const stepMv = Math.round(Math.min(2, Math.max(T6_STEP_MIN_V, parseFloat($t('t6Step').value) || T6_STEP_DEFAULT_V)) * MV_PER_V);
  const dwell = Math.max(T6_DWELL_MIN_MS, Math.round((parseFloat($t('t6Dwell').value) || T6_DWELL_DEFAULT_S) * MS_PER_S));
  const shortR = parseFloat($t('t6Short').value) || T6_SHORT_R_DEFAULT_OHM;
  const fmap = await loadFilMap(), fils = Object.keys(fmap).map(Number).sort((a, b) => a - b);
  const curves = {}, r0s = {}, bars = []; let done = 0;
  const params = { startMv, endMv, stepMv, dwellMs: dwell };
  try {
    for (let i = 0; i < fils.length; i++) {
      if (abortFlag) { tMsg('Aborted — saving partial…'); break; }
      const f = fils[i], m = fmap[f]; const pts = []; curves[f] = [];
      for (let mv = startMv; mv <= endMv && !abortFlag; mv += stepMv) {
        tMsg(`Impedance: F${f} (${i + 1}/${fils.length}) @ ${mv} mV…`);
        await setState(m.ctrl, m.ch, m.pos, STATE_VOLTAGE, mv);
        await tSleep(dwell);
        const r = await tPostJ('/api/cmd', { controller: m.ctrl, command: 'CH_GET_INA219', channel: m.ch, mux_port: m.pos });
        const d = r && r.response && r.response.decoded;
        if (d && d.present && d.current_mA > 0) {
          const v = d.bus_mV / MV_PER_V, iA = d.current_mA / MA_PER_A;
          pts.push({ x: iA, y: v }); curves[f].push({ v: +v.toFixed(4), i: +iA.toFixed(4) });
          drawCurve('t6Curve', pts, { yLabel: `V · F${f}`, xUnit: 'A' });
        }
      }
      await setState(m.ctrl, m.ch, m.pos, 2, 0);                   // SLEEP (heating off) before next
      const fit = fitR0(curves[f]); const R0 = fit ? fit.R0 : null; r0s[f] = R0; done++;
      bars.push({ f, value: R0 == null ? Infinity : R0, cls: R0 == null ? 'open' : (R0 < shortR ? 'short' : 'ok') });
      drawBars('t6Plot', bars, { yLabel: 'R₀ (Ω)', yMax: T6_PLOT_YMAX_OHM, fmt: (v) => v.toFixed(2) });
    }
  } finally {
    for (const f of Object.keys(curves).map(Number)) { const m = fmap[f]; if (m) await setState(m.ctrl, m.ch, m.pos, 2, 0); }
  }
  if (done) {
    const save = await tPostJ('/api/calibration/save', { name: 'impedance_sweep', data: { params, curves, r0: r0s } });
    const r0vals = Object.values(r0s).filter((x) => x != null);
    const lo = r0vals.length ? Math.min(...r0vals) : 0, hi = r0vals.length ? Math.max(...r0vals) : 0;
    testResult('t6Result', {
      title: 'Impedance sweep', pass: save.ok ? null : false,
      counts: [{ n: done, label: 'swept' }],
      note: `R₀ ${lo.toFixed(3)}–${hi.toFixed(3)} Ω${save.ok ? (save.csv ? ' · ' + save.csv : ' · saved') : ' · save failed'}`,
    });
    tMsg(`Impedance sweep done — ${done} filaments ${save.ok ? 'saved to disk' : 'NOT saved'}.`, save.ok ? '' : 'bad');
  } else { tMsg('Impedance sweep produced no data.', 'bad'); }
}

// ---- markup (descriptions live in the title tooltip, not on-screen) ---------
/** Markup of the whole test suite pane (innerHTML template; descriptions live in title tooltips). source: design choice. unit: HTML */
const TESTS_HTML = `
  <div class="dead-box">
    <div class="block-title" title="Filaments the backend refuses to power. Mark, clear and annotate them in the Filaments card.">Dead filaments <span class="hint">— managed in the Filaments card</span></div>
    <label class="chk dead-force" title="Run the tests on the dead filaments too, e.g. to re-check one before clearing it. Every power command is then sent with allow_dead, and the backend logs each one. The ACTIVE ladder still applies. Resets when the page reloads."><input type="checkbox" id="tIncludeDead" data-nostick /> Include dead filaments in the tests (force)</label>
    <div id="deadMsg" class="summary"></div>
  </div>
  <div class="seg sm test-seg" id="testSeg">
    <button class="seg-btn active" data-test="1" title="Filament Resistance">Resist</button>
    <button class="seg-btn" data-test="2" title="Emission short scan">E-short</button>
    <button class="seg-btn" data-test="3" title="Focus leak scan">Focus</button>
    <button class="seg-btn" data-test="4" title="Emission current test">Emis I</button>
    <button class="seg-btn" data-test="5" title="Emission current calibration">Calib</button>
    <button class="seg-btn" data-test="6" title="Impedance sweep (per filament)">Imped</button>
    <button class="seg-btn" data-test="7" title="Heat-short test: does a hot filament short focus to emission?">Heat-S</button>
  </div>
  <div class="test-block show" id="testBlock1">
    <div class="block-title" title="Drives every filament to STANDBY (0.8 V), settles, then reads each board's INA219 V/I and computes R = V/I. Near-zero R or an OCP trip = short; no current = open.">1 · Filament Resistance <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">settle s<input id="t1Settle" type="number" min="0" max="60" value="3" /></label>
      <label class="numlabel">short Ω<input id="t1Short" type="number" min="0" step="0.01" value="0.05" /></label>
      <label class="numlabel">open mA<input id="t1OpenMa" type="number" min="0" value="10" /></label>
      <button class="xs quick test-run" id="t1Run">Run</button>
    </div>
    <canvas id="t1Plot" class="test-plot"></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>normal</span><span><i class="sw short"></i>short</span><span><i class="sw open"></i>open</span></div>
    <div id="t1Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock2">
    <div class="block-title" title="Phase 1: all bits on per channel (12 scans), read ADS1115. Phase 2: per-bit on suspect channels. ADS1115 measures total emission current — a shorted filament draws mA, a cold one draws nothing.">2 · Emission short scan <span class="hint">— no heating · ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">emis −V<input id="t2V" type="number" min="0" max="350" value="30" /></label>
      <label class="numlabel">limit mA<input id="t2Lim" type="number" min="0" max="85" value="30" /></label>
      <label class="numlabel">settle ms<input id="t2Width" type="number" min="30" max="500" value="60" /></label>
      <label class="numlabel">short mA<input id="t2Thr" type="number" min="0" value="5" /></label>
      <button class="xs quick test-run" id="t2Run">Run</button>
    </div>
    <canvas id="t2Plot" class="test-plot"></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>ok</span><span><i class="sw short"></i>short</span></div>
    <div id="t2Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock3">
    <div class="block-title" title="No heating (filaments SLEEP). Emission ON at −V with the current limit, focus OFF. Per filament: close its grid MOSFET, read the ADS1115 focus voltage, open it. A leak pulls focus up to about the emission voltage; judged against the focus baseline read with every switch open (before and after the scan). HV off first — the test refuses to start with emission or focus on.">3 · Focus leak scan <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">emission −V<input id="t3V" type="number" min="0" max="350" value="30" /></label>
      <label class="numlabel">limit mA<input id="t3Limit" type="number" min="1" max="85" value="20" /></label>
      <label class="numlabel">settle ms<input id="t3Width" type="number" min="30" max="1000" value="200" /></label>
      <label class="numlabel">leak %<input id="t3VThr" type="number" min="5" max="100" value="80" /></label>
      <button class="xs quick test-run" id="t3Run">Run</button>
    </div>
    <canvas id="t3Plot" class="test-plot"></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>ok</span><span><i class="sw leak"></i>leak</span></div>
    <div id="t3Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock4">
    <div class="block-title" title="Cold MOSFET test at n emission voltages: every filament at SLEEP (no heating), the rail stepped start, start+step, … (n ≥ 3 points, read back at each), N pulses per filament per step. A line fit of I against V per filament gives R_eq (slope) and Vf (intercept), so a fixed front-end offset cannot fake a dead or a good MOSFET. HV off first on teardown.">4 · Emission path R_eq (MOSFET sweep) <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">from −V<input id="t4VStart" type="number" min="10" max="350" step="10" value="50" /></label>
      <label class="numlabel">step V<input id="t4VStep" type="number" min="1" max="100" value="10" /></label>
      <label class="numlabel">n ≥3<input id="t4N" type="number" min="3" max="20" value="4" /></label>
      <label class="numlabel">limit mA<input id="t4Limit" type="number" min="1" max="85" value="30" /></label>
      <label class="numlabel">pulse µs<input id="t4Width" type="number" min="1" max="100000" value="1000" /></label>
      <label class="numlabel">shots<input id="t4Shots" type="number" min="1" max="10" value="3" /></label>
      <label class="numlabel">R kΩ<input id="t4RNom" type="number" min="1" value="100" /></label>
      <label class="numlabel">tol %<input id="t4Tol" type="number" min="1" max="100" value="35" /></label>
      <button class="xs quick test-run" id="t4Run">Run</button>
    </div>
    <canvas id="t4Plot" class="test-plot"></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>R ok</span><span><i class="sw open"></i>not conducting / R high</span><span><i class="sw short"></i>R low</span><span><i class="sw skip"></i>unmeasured</span></div>
    <div id="t4Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock5">
    <div class="block-title" title="Runs in the BACKEND (ct.emission_calibration -- the same code a script calls); closing this page does not stop it. Sets its own starting conditions (emission on at −V and focus as chosen, both read back; filaments brought up, never cooled if already warm). Per filament, all at ACTIVE: ACTIVE start mA held until stable, then ACTIVE end mA commanded in one go and the pulse train fired straight through the climb, nothing stopping in between; each pulse is paired with the heating current recorded at that pulse. Back to IDLE as soon as the train ends, results read after. STOP only on a heating fault or an exception. Emission and focus OFF at the end. Saves JSON + CSV to calibration/.">5 · Emission current calibration <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel" title="first filament (USER_INDEX); blank = lowest">F from<input id="t5First" type="number" min="0" max="95" placeholder="all" /></label>
      <label class="numlabel" title="last filament, inclusive; blank = highest">F to<input id="t5Last" type="number" min="0" max="95" placeholder="all" /></label>
      <label class="numlabel" title="ACTIVE current held until stable before the train (≥ 1500)">start mA<input id="t5From" type="number" min="1500" max="3200" step="50" value="1800" /></label>
      <label class="numlabel" title="ACTIVE, commanded in one go as the train starts">end mA<input id="t5To" type="number" min="1500" max="3200" step="50" value="2500" /></label>
      <label class="numlabel" title="pulses in the train (≤ 255) — make it last longer than the climb">pulses<input id="t5Shots" type="number" min="1" max="255" value="40" /></label>
      <label class="numlabel" title="pulse spacing (raised to pulse width + 5 ms if shorter)">gap ms<input id="t5Gap" type="number" min="10" max="5000" value="100" /></label>
      <label class="numlabel" title="pulse width, ≤ 65535 µs (the schedule's 16-bit field); the gap is raised to width + 5 ms if shorter">pulse µs<input id="t5Width" type="number" min="1" max="65535" value="1000" /></label>
      <label class="numlabel">emis −V<input id="t5V" type="number" min="0" max="350" value="200" /></label>
      <label class="numlabel" title="emission supply current limit">limit mA<input id="t5Limit" type="number" min="1" max="85" value="55" /></label>
      <label class="numlabel" title="focus ON at −V during the calibration (unchecked = focus OFF)"><input id="t5FocusOn" type="checkbox" /> focus −V<input id="t5FocusV" type="number" min="0" max="1000" value="350" /></label>
      <label class="numlabel" title="IDLE rung a cold filament passes through before ACTIVE, and where every filament is left">idle mA<input id="t5Idle" type="number" min="0" max="2000" step="50" value="1200" /></label>
      <button class="xs quick test-run" id="t5Run">Run</button>
    </div>
    <canvas id="t5Plot" class="test-plot"></canvas>
    <div class="hint">Plot = the last filament done: every pulse, emission mA (pedestal subtracted) vs the heating current recorded at that pulse. Saved to <code>calibration/</code>.</div>
    <div id="t5Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock6">
    <div class="block-title" title="Per filament, voltage-mode sweep from 0.8 V to End V (dwell at each step for thermal equilibrium), reads INA219, and least-squares fits V = a·I² + R₀ to get the cold resistance R₀. Reuses the single-board impedance sweep. Slow. Saves V-I curves + R₀ to disk.">6 · Impedance sweep <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">end V<input id="t6End" type="number" min="0.9" max="15" step="0.1" value="1.5" /></label>
      <label class="numlabel">step V<input id="t6Step" type="number" min="0.02" max="2" step="0.05" value="0.1" /></label>
      <label class="numlabel">dwell s<input id="t6Dwell" type="number" min="0.1" max="20" step="0.1" value="1.5" /></label>
      <label class="numlabel">short Ω<input id="t6Short" type="number" min="0" step="0.01" value="0.02" /></label>
      <button class="xs quick test-run" id="t6Run">Run</button>
    </div>
    <canvas id="t6Curve" class="test-plot" title="Live V-I curve of the filament being swept."></canvas>
    <canvas id="t6Plot" class="test-plot" title="Fitted cold resistance R₀ per filament."></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>R₀ ok</span><span><i class="sw short"></i>short</span><span><i class="sw open"></i>no fit</span></div>
    <div id="t6Result" class="summary"></div>
  </div>

  <div class="test-block" id="testBlock7">
    <div class="block-title" title="Emission −V and focus −V up and read back; every filament cold (STANDBY) except the one under test, which is heated at IDLE for the set time while focus is watched. Focus falling from its own cold baseline by more than max(20 V, 10 %) = SHORT (never compared with emission: focus below emission is a legal setting): that filament goes to SLEEP at once and the test waits for focus to come back. No grid switch is closed, nothing is fired. Runs in the backend (also ct.heat_short_test()); refuses to start with emission or focus on.">7 · Heat-short test <span class="hint">ⓘ</span></div>
    <div class="test-params">
      <label class="numlabel">heat mA<input id="t7Ma" type="number" min="100" max="3000" step="50" value="1300" /></label>
      <label class="numlabel">heat s<input id="t7S" type="number" min="1" max="120" step="1" value="8" /></label>
      <label class="numlabel">emission −V<input id="t7EmV" type="number" min="50" max="350" value="200" /></label>
      <label class="numlabel">limit mA<input id="t7Limit" type="number" min="1" max="85" value="55" /></label>
      <label class="numlabel">focus −V<input id="t7FoV" type="number" min="0" max="495" value="350" /></label>
      <label class="numlabel" title="Stop at the first short instead of testing every filament"><input id="t7Stop" type="checkbox" /> stop at 1st</label>
      <button class="xs quick test-run" id="t7Run">Run</button>
    </div>
    <canvas id="t7Plot" class="test-plot" title="Lowest |focus| seen while each filament was hot."></canvas>
    <div class="test-legend"><span><i class="sw ok"></i>ok</span><span><i class="sw short"></i>focus shorted to emission</span><span><i class="sw skip"></i>unmeasured</span></div>
    <div id="t7Result" class="summary"></div>
  </div>

  <div class="row compact test-foot">
    <button class="xs" id="testAbort" disabled title="Stop after the current step and tear down HV (calibration saves the partial set).">Abort</button>
    <span id="testStatus" class="summary"></span>
  </div>`;

// 7 — Heat-short test. Runs in the BACKEND (POST /api/tests/heat-short, the
// same code as ct.heat_short_test()): it takes minutes and holds its own write
// lease, so this page only starts it, polls, and can abort it -- it must NOT
// wrap it in runTest's lease, or the backend job could not take one.
async function test7() {
  if (!(await guard(false))) return;
  const ma = parseFloat($t('t7Ma').value) || T7_MA_DEFAULT_MA, secs = parseFloat($t('t7S').value) || T7_SECS_DEFAULT_S;
  const emV = parseFloat($t('t7EmV').value) || T7_EMV_DEFAULT_V, foV = parseFloat($t('t7FoV').value) || T7_FOV_DEFAULT_V;
  if (!confirm(`Heat-short test: emission −${emV} V and focus −${foV} V ON, then every filament `
    + `heated one at a time at ${ma} mA for ${secs} s. Continue?`)) return;
  abortFlag = false; setRunning(true);
  let abortSent = false;
  try {
    const st = await tPostJ('/api/tests/heat-short', {
      action: 'start', heat_ma: ma, heat_s: secs, emission_v: emV, focus_v: foV,
      limit_ma: parseFloat($t('t7Limit').value) || T7_LIMIT_DEFAULT_MA, stop_on_short: $t('t7Stop').checked });
    if (!st || !st.ok) { tMsg('Heat-short test not started: ' + ((st && st.error) || 'no reply'), 'bad'); return; }
    tMsg('Heat-short test: rails coming up…');
    let j = null;
    for (;;) {
      await tSleep(T7_POLL_MS);
      if (abortFlag && !abortSent) { abortSent = true; await tPostJ('/api/tests/heat-short', { action: 'abort' }); }
      j = await tGetJ('/api/tests/heat-short');
      if (!j || !j.ok) continue;
      const rows = j.rows || [];
      drawBars('t7Plot', rows.map((r) => ({ f: r.filament, value: Math.abs(r.focus_v_min || 0),
        cls: r.verdict === 'short' ? 'short' : r.verdict === 'ok' ? 'ok' : 'skip' })),
      { yLabel: '|focus| min (V)', yMax: foV * FOCUS_PLOT_HEADROOM, fmt: (v) => v.toFixed(0) });
      const last = rows[rows.length - 1];
      if (j.running) {
        tMsg(`Heat-short: ${rows.length} done${last ? ` · last F${last.filament} ${last.verdict}` : ''}`
          + (abortSent ? ' · aborting after this filament…' : ''));
        continue;
      }
      break;
    }
    const res = (j && j.result) || {};
    const counts = res.counts || {};
    const shorts = Object.entries(res.results || {}).filter(([, r]) => r.verdict === 'short')
      .map(([f, r]) => `F${f}: ${r.note}`);
    testResult('t7Result', {
      title: 'Heat-short test', pass: !!res.ok,
      counts: [{ n: counts.ok || 0, label: 'ok' }, { n: counts.short || 0, label: 'short', bad: (counts.short || 0) > 0 },
               { n: counts.unmeasured || 0, label: 'unmeasured', bad: (counts.unmeasured || 0) > 0 }],
      note: j && j.error ? 'test error: ' + j.error
        : (res.baseline ? `cold: focus ${res.baseline.focus_v} V, emission ${res.baseline.emission_v} V, `
           + `${res.baseline.emission_i_ma} mA · ${ma} mA × ${secs} s each` : undefined),
      flagged: shorts.length ? shorts : (res.problems || []),
    });
    tMsg(`Heat-short test done — ${counts.short || 0} short` + (j && j.error ? ' · ERROR' : '') + ' · saved to calibration/',
      (counts.short || (j && j.error)) ? 'bad' : '');
  } finally { setRunning(false); }
}

function showTest(n) {
  for (let i = 1; i <= TEST_BLOCK_COUNT; i++) { const b = $t('testBlock' + i); if (b) b.classList.toggle('show', i === n); }
  document.querySelectorAll('#testSeg .seg-btn').forEach((x) => x.classList.toggle('active', +x.dataset.test === n));
}

// Reusable primitives for the single-board Cal & Test panel (power.js). Stateless
// (no shared abort) — the single-board caller runs its own short loops.
export const calApi = {
  tSleep, voltToCount, peakToMa, fitR0, drawCurve, drawBars,
  setState, firePulse, pulseArm, pulseDisarm, hvEnable, setEmiLimit, readAds,
  pulseCursor, fireAndMeasure, loadFilMap,
  inaSingle: (ctrl, ch, pos) => tPostJ('/api/cmd', { controller: ctrl, command: 'CH_GET_INA219', channel: ch, mux_port: pos }),
  // HV setpoint via host LUT (replaces the unstable firmware closed loop).
  lutLoad, lutSave, lutSetV, lutZeroV, lutCalibrate, lutWiperForV,
  lutGet: (chan) => lutCache[chan],
  setHvAndWait,
  saveCalibration: (name, data) => tPostJ('/api/calibration/save', { name, data }),
  anyRunning,
};

// ── dead filament list: view, mark, clear ──────────────────────────────────
// Physical filament numbers (FID), the backend's own. A script that calls
// set_dead() at start-up (combined_backend does) puts its list back.
const deadMsg = (m, kind) => { const e = $t('deadMsg'); if (e) { e.textContent = m; e.className = 'summary ' + (kind || ''); } };
async function toggleIncludeDead(e) {
  if (!e.target.checked) { includeDead = false; deadMsg('Tests skip dead filaments again.'); return; }
  const d = await tGetJ('/api/dead-fids');
  const ids = Object.keys((d && d.dead) || {}).map(Number).sort((a, b) => a - b);
  if (ids.length && !confirm(`The tests will ALSO power the ${ids.length} dead filament(s): ${ids.join(', ')}.\n\n`
    + 'Each power command is logged by the backend. Continue?')) { e.target.checked = false; return; }
  includeDead = true;
  deadMsg(ids.length ? `Tests include the dead filaments (${ids.join(', ')}).` : 'No dead filaments — nothing changes.', 'warn');
}

export function initTests() {
  const host = $t('testsCard'); if (!host) return;
  host.innerHTML = TESTS_HTML;
  clampNumberInputs(host);
  document.querySelectorAll('#testSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => showTest(+b.dataset.test)));
  showTest(1);
  $t('t1Run').onclick = () => runTest(test1, false);
  $t('t2Run').onclick = () => runTest(test2, true);
  $t('t3Run').onclick = () => runTest(test3, true);
  $t('t4Run').onclick = () => runTest(test4, true);
  // Like test7: the backend job holds its own lease, so NOT wrapped in runTest's.
  $t('t5Run').onclick = () => test5().catch((e) => tMsg('Test error: ' + ((e && e.message) || e), 'bad'));
  $t('t6Run').onclick = () => runTest(test6, false);   // voltage-mode, no HV
  $t('t7Run').onclick = () => test7();
  $t('testAbort').onclick = () => { abortFlag = true; tMsg('Aborting after the current step…'); };
  $t('tIncludeDead').addEventListener('change', toggleIncludeDead);
}
