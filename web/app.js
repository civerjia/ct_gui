/*
 * CT GUI — scan state machine + per-filament power/telemetry model + wiring.
 *
 * Two scan modes (the motion controls only drive the animation):
 *   Stationary: gantry fixed. Fire the 35 covered filaments, then step the
 *     collimator+detector to the next filament center. 96 ring steps.
 *   Precision: at each collimator position sweep the gantry across ±max in N
 *     steps, firing all 35 at every angle; at an extreme advance the collimator
 *     and reverse the sweep (boustrophedon).
 *
 * Power model mirrors the RP2350B firmware PowerState enum
 *   (Stop=1, Sleep=2, Standby=3, Idle=4, Active=5). V/I come from INA219
 *   (bus_mV / current_mA). mAs is NOT in firmware — we integrate it host-side.
 * Until the two ESP32 bridges are wired, telemetry is simulated so the ring is
 * live; real /api telemetry will drop into ingestTelemetry() unchanged.
 */

// First import: it installs the fetch wrapper that stamps this tab's client id
// on every /api call, so no module can issue an unidentified request.
import { lock } from './client.js';
import { rigDefaults as fetchRigDefaults } from './defaults.js';
import { CT, mod as ctMod, filamentBaseAngle as ctFilamentBaseAngle, MV_PER_V, MVMA_PER_W as MV_MA_PER_W, HALF_TURN_DEG, DEG_PER_TURN as FULL_TURN_DEG, FILAMENT0_ANGLE_DEG as RING_ORIGIN_DEG } from './ct/constants.js';
import { CTGeometry } from './ct/renderer.js';
import { initControllers } from './controllers.js';
import { initScheduleTable } from './schedule.js';
import { ScheduleGantt } from './gantt.js';
import { initPower, renderMaskBits } from './power.js';
import { initTrends } from './trends.js';
import { initMapping } from './mapping.js';
import { initTests } from './tests.js';
import { initFilaments } from './filaments.js';
import { initNumbering, numbers, onNumbers, reloadNumbers, fidOfRing, ringOfFid, orderKnown, orderArray, orderChanges, filamentToBoard } from './numbering.js';
import { initBake } from './bake.js';
import { initLiveness, beat } from './liveness.js';
import { initSticky } from './sticky.js';
import { $, setMsg, clampNumberInputs } from './dom.js';
import { postJ as postJSON } from './net.js';
// aliased: this file's own `state` (below) is unrelated CT-geometry sim state
import { state as ctState } from './state.js';
import { noteFailure } from './failures.js';
import { MS_PER_S, MA_PER_A, US_PER_S, PERCENT, GANTRY_STEPS_DEFAULT, SETTLE_EPS_MS, US_PER_MS } from './shared_constants.js';
import { DECIMAL_RADIX, GANTRY_MAX_DEFAULT_DEG } from './ct/constants.js';

const setStatus = (msg) => setMsg('statusBar', msg);
let half = (CT.COVERAGE - 1) / 2; // window half-width (# active = 2·half+1)
/** Number of filaments on the ring (one per ring position). source: ct/constants.js CT.N_FILAMENTS. unit: filaments */
const N = CT.N_FILAMENTS;

// ---- constants (first half) ----
/** Watts per kilowatt (W <-> kW). source: SI. unit: W/kW */
const W_PER_KW = 1000;
/** Bias that makes ((a + bias) % 360) - 180 wrap an angle into [-180, 180). source: FULL_TURN_DEG + HALF_TURN_DEG. unit: deg */
const ANGLE_WRAP_BIAS_DEG = FULL_TURN_DEG + HALF_TURN_DEG;
/** Per-board OCP default shown in the debug popup (firmware default 4 A). source: RP2350b firmware default OCP limit. unit: mA */
const OCP_DEFAULT_MA = 4000;
/** Demo current used to integrate mAs for a simulated shot. source: design choice (demo only). unit: mA */
const DEMO_SHOT_MA = 1150;
/** Floor of the mAs normaliser so a bar scale is never zero. source: design choice. unit: mAs */
const MAS_SCALE_FLOOR = 1e-6;
/** Gantry angle match tolerance when re-syncing the schedule row. source: design choice. unit: deg */
const GANTRY_MATCH_TOL_DEG = 0.01;
/** Default play speed when the speed input is empty. source: design choice. unit: frames/s */
const DEFAULT_PLAY_FPS = 12;
/** Shortest dry-run step. source: design choice. unit: ms */
const DRYRUN_STEP_MIN_MS = 40;
/** Longest dry-run step. source: design choice. unit: ms */
const DRYRUN_STEP_MAX_MS = 600;
/** Minimum raw length of a CH_GET_POWER_STATE reply (state at [3], fault at [4]). source: RP2350b protocol CH_GET_POWER_STATE reply layout. unit: bytes */
const POWER_STATE_REPLY_MIN_LEN = 5;
/** Heating voltage shown in the popup when the board reads 0 V (Standby detection voltage). source: RP2350b firmware Standby 0.8 V detection. unit: V */
const STANDBY_DETECT_V = 0.8;
/** Fallback popup width before it is laid out. source: design choice. unit: px */
const POPUP_FALLBACK_W_PX = 250;
/** Fallback popup height before it is laid out. source: design choice. unit: px */
const POPUP_FALLBACK_H_PX = 380;
/** Popup margin from the window edge. source: design choice. unit: px */
const POPUP_MARGIN_PX = 8;
/** Debug popup state poll period. source: design choice. unit: ms */
const HEAT_POLL_MS = 1000;
/** Inner radius of the collimator hit area as a fraction of the source radius. source: design choice. unit: fraction of R_SOURCE */
const COLL_HIT_INNER_FRAC = 0.86;
/** Outer radius of the collimator hit area (start of the gantry hit area) as a fraction of the source radius. source: design choice. unit: fraction of R_SOURCE */
const COLL_HIT_OUTER_FRAC = 0.985;
/** Radial half-tolerance of the detector hit area. source: design choice. unit: mm */
const DET_HIT_RADIAL_MM = 22;
/** Angular half-width of the detector hit area. source: design choice. unit: deg */
const DET_HIT_HALF_DEG = 16;
/** Hover/click margin inside the source ring. source: design choice. unit: mm */
const RING_HIT_INNER_MM = 8;

// ---- firmware PowerState mirror --------------------------------------------
/** Firmware PowerState enum mirror. source: RP2350b firmware PowerState. unit: enum code */
const STATE = { STOP: 1, SLEEP: 2, STANDBY: 3, IDLE: 4, ACTIVE: 5, VOLTAGE: 6 };
/** Display name per PowerState code. source: RP2350b firmware PowerState. unit: label */
const STATE_NAME = { 1: 'Stop', 2: 'Sleep', 3: 'Standby', 4: 'Idle', 5: 'Active', 6: 'Voltage' };
/** Display colour per PowerState code. source: design choice. unit: CSS colour */
const STATE_COLOR = {
  1: '#3b444c', // Stop    — dark, fully off
  2: '#4d6fae', // Sleep   — cool blue, INA only
  3: '#c79a3a', // Standby — amber, 0.8 V detection
  4: '#3fb6a0', // Idle    — teal, ~1 A closed-loop CC
  5: '#ff5d5d', // Active  — red, ~3 A closed-loop CC
  6: '#9a6ed2', // Voltage — violet, manual mV
};
/** Display name per power-fault code. source: RP2350b firmware fault code. unit: label */
const FAULT_NAME = { 0: 'none', 1: 'open', 2: 'OCP' };
/** Full-scale of the outward voltage bar. source: design choice. unit: mV */
const V_MAX = 5000;
/** Full-scale of the outward current bar (heating is at most about 3 A). source: design choice. unit: mA */
const I_MAX = 3500;
// Scan-schedule UI shows V/A (firmware payloads stay mV/mA). Trim trailing zeros.
const maToA = (ma) => (ma / MA_PER_A).toFixed(3).replace(/\.?0+$/, '') + ' A';
const mvToV = (mv) => (mv / MV_PER_V).toFixed(3).replace(/\.?0+$/, '') + ' V';
/** Demo dwell per fired filament for mAs integration. source: design choice (demo only). unit: s */
const SHOT_S = 0.0005;

// ---- hardware topology ------------------------------------------------------
// 2 power controllers (ESP32 bridges). 6 of 8 channels used per controller,
// 8 boards/channel = 48 filaments each. Filaments 0-47 -> power1, 48-95 -> power2.
/** Channels used per controller (of 8; CH7/CH8 never used). source: hardware topology. unit: channels */
const CH_USED = 6;
// RING POSITION <-> PHYSICAL FILAMENT (FID). The backend's filament order
// (/api/filament-order, set by the scripts: order[userIndex] = FID) says where
// each physical board sits on the ring: the user index IS the ring position
// (user, 2026-10-26). The live view draws by ring position; everything the
// backend sends or takes is a FID, so it is translated at these edges.
// Identity until the order is read (and when none is set).
// The order and its lookups live in numbering.js, the one reader of
// /api/filament-order (reloadNumbers). Here: what a CHANGE of it invalidates.
let seenOrderChanges = 0;
function onOrderChange() {
  const n = orderChanges();
  if (n === seenOrderChanges) return;
  const changed = seenOrderChanges !== 0;   // not the first read
  seenOrderChanges = n;
  // The firmware holds a table built under the OLD order: arming it would idle
  // and fire other boards. Make the user download again.
  if (changed && typeof invalidateRun === 'function') {
    invalidateRun();
    if (typeof hwMsg === 'function') hwMsg('Filament order changed -- download the schedule again before arming.');
  }
  if (typeof syncBackendDead === 'function') syncBackendDead();
}
const syncBackendOrder = () => reloadNumbers();
// The board a RING POSITION's filament sits on, from the live mapping (the
// same filamentToBoard the HUD and the backend use), or null when it has no
// board. It used to assume fixed wiring (FID < 48 -> P1, channel = FID%48 / 8),
// which disagrees with the backend's alternating groups of 12: the Debug popup
// then sent state / OCP / Fire / DC HV to another board (2026-10-28).
function filamentToHw(ring) {
  const b = filamentToBoard(fidOfRing(ring));
  if (!b) return null;
  return { ...b, label: `P${b.controller} · CH${b.channel + 1}.${b.mux + 1}` };
}

// filamentToBoard: numbering.js (the live ACTIVE-LIST mapping).

// ---- per-filament telemetry + per-filament pulse/heating plan ---------------
/** Default pulses per filament. source: design choice. unit: pulses */
const DEFAULT_PULSES = 1;
/** Default pulse duration (1 ms, shown in us). source: design choice. unit: us */
const DEFAULT_DUR_US = 1000;
const filaments = Array.from({ length: N }, () => ({
  state: STATE.STOP, voltage_mV: 0, current_mA: 0, mAs: 0,
  pulses: DEFAULT_PULSES, durationUs: DEFAULT_DUR_US,
  idleA: null, activeA: 3,   // cathode heating currents (A); idleA from the backend (loadRigDefaults)
  ocp: OCP_DEFAULT_MA, dcHv: false, // debug: per-board OCP (mA, firmware default 4 A), DC HV bit
  dead: false,            // disabled filament — omitted from the schedule (§8.4)
  noHv: false,            // heats normally but fires no HV pulse (excluded from emission schedule)
  noHeat: false,          // fires HV pulse but receives no heating deltas (always at idle current)
}));

// Heating plan — bound to the emission schedule. Per the firmware design
// (docs/heating_schedule_design.md): all filaments rest at IDLE; each is
// promoted to ACTIVE T_settle (a trigger lead) before its emission window and
// demoted after, with a per-controller power cap. idle/active currents are the
// per-filament defaults; the rest are plan-wide.
// holdMs = stay ACTIVE this long after the last pulse before demoting to IDLE.
// activeCount = max filaments allowed ACTIVE at once (the hot-band cap).
/** Heating-plan defaults: tSettleMs lead before emission, rotationMs per rotation, holdMs ACTIVE hold after last pulse, activeCount hot-band cap. source: docs/heating_schedule_design.md. unit: ms (count for activeCount) */
const HEATING_SCHEDULE = { tSettleMs: 4000, rotationMs: 30000, holdMs: 200, activeCount: 43 };
// per-filament power for the PLAN total-power estimate (W). Live mode uses the
// real measured P = V·I instead.
/** Per-filament power estimate for the plan total (idle / active). source: design estimate. unit: W */
const POWER_EST = { idleW: 1.8, activeW: 32 };

// view mode: 'live' (hardware position + sensors), 'plan' (edit + play sim),
// 'debug' (per-filament heating / debug pulses, right-click to edit power)
let viewMode = 'live';

const state = {
  mode: 'stationary',
  collimatorCenter: 0,
  windowPos: half,
  collimatorDir: +1,    // +1 CCW collimator ring step, -1 CW
  filamentDir: +1,      // +1 CCW gantry rotation, -1 CW
  gantryMax: GANTRY_MAX_DEFAULT_DEG,
  gantrySteps: GANTRY_STEPS_DEFAULT,
  gantryIndex: 0,
  sweepDir: +1,
  gantryAngle: 0,
  ringStep: 0,
  get activeFilament() {
    return ctMod(this.collimatorCenter - half + this.windowPos, N);
  },
};

let geo;
let playTimer = null;
let hoverFil = -1; // filament under the cursor, or -1

// ---- gantry angle list ------------------------------------------------------
function gantryAngles() {
  const n = 2 * state.gantrySteps + 1, out = [];
  for (let k = 0; k < n; k++) out.push(-state.gantryMax + 2 * state.gantryMax * (k / (n - 1)));
  return out;
}
function applyGantryFromIndex() {
  if (state.mode !== 'precision') return;
  const a = gantryAngles();
  state.gantryIndex = Math.min(state.gantryIndex, a.length - 1);
  state.gantryAngle = a[state.gantryIndex];
}


// ---- power model ------------------------------------------------------------
// During a scan the collimator-covered 35 sit at Idle by default. The current
// filament fires (Active) and the next PREHEAT filaments in scan order are also
// held Active to pre-heat their cathodes; already-scanned filaments fall back to
// Idle. Everything outside the window sleeps. Real telemetry replaces this in
// ingestTelemetry().
function refreshStates() {
  // Only the Plan view (design + Dry run) simulates the heating band from the plan.
  // Live reflects REAL hardware: per-filament state/V/I come from INA219 telemetry
  // (startLiveTelemetry) and the firing filament from ShvGetStatus (pollRunStatus).
  // Never paint plan estimates over a live run — that's fake data.
  if (viewMode !== 'plan') return;
  // Bound-schedule heating: every filament rests at IDLE (warm pool); the
  // derived plan promotes the hot band (collimator window + T_settle lead) to
  // ACTIVE at the current pulse trigger. The firing filament emits.
  // Deterministic design values (NOT fake telemetry): the planned operating
  // point implied by the per-filament currents + configured power.
  const t = currentTrigger();
  for (let i = 0; i < N; i++) {
    const f = filaments[i];
    f.absent = false;
    if (f.dead) { f.state = STATE.STOP; f.voltage_mV = 0; f.current_mA = 0; continue; }
    if (isActiveAt(i, t)) {
      f.state = STATE.ACTIVE;
      f.current_mA = f.activeA * MA_PER_A;
      f.voltage_mV = f.activeA > 0 ? POWER_EST.activeW / f.activeA * MV_PER_V : 0; // V·I = activeW
    } else {
      f.state = STATE.IDLE;       // warm pool — ready to promote
      f.current_mA = f.idleA * MA_PER_A;
      f.voltage_mV = f.idleA > 0 ? POWER_EST.idleW / f.idleA * MV_PER_V : 0;       // V·I = idleW
    }
  }
}

// integrate mAs for one fired filament
function fireFilament(i) {
  filaments[i].mAs += (DEMO_SHOT_MA / MA_PER_A) * SHOT_S * MA_PER_A; // mA·s -> mAs (scaled for demo)
}

function maxMAs() {
  let m = 0;
  for (const f of filaments) if (f.mAs > m) m = f.mAs;
  return Math.max(MAS_SCALE_FLOOR, m);
}

// hook for real telemetry later: ingestTelemetry([{index, state, bus_mV, current_mA}])
function ingestTelemetry(rows) {
  for (const r of rows) {
    const f = filaments[r.index];
    if (!f) continue;
    // absent = positively no reading this poll: no board in the slot, or its
    // controller is not connected. Blank it -- the last known numbers of a
    // board that is not there are ghosts (2026-11-20: C2 offline for 84 min
    // still showed its 8 boards on the ring).
    if (r.absent) { f.absent = true; f.voltage_mV = 0; f.current_mA = 0; f.vi_live = false; f.lost = false; continue; }
    f.absent = false;
    f.unregulated = !!r.unregulated;
    if (r.state != null) f.state = r.state;
    if (r.bus_mV != null) f.voltage_mV = r.bus_mV;
    if (r.current_mA != null) f.current_mA = r.current_mA;
    // Live power counts only boards with BOTH numbers in THIS poll: the last
    // known values are kept for the drawing, but a board that stopped reporting
    // must not add an old (or Plan-estimated) V*I to the total.
    f.vi_live = r.bus_mV != null && r.current_mA != null;
    if (r.lost !== undefined) f.lost = !!r.lost;
  }
  sync();
}
window.ingestTelemetry = ingestTelemetry;

// ---- scan schedule ----------------------------------------------------------
// The schedule is the materialized full scan (one row per firing). The geometry
// IS the schedule's current row, so Play/Step/row-click all keep them in sync.
/** Firmware schedule row cap. source: RP2350b firmware schedule table size. unit: rows */
const MAX_ROWS = 8192;
let schedule = [];
let totalTriggers = 0;           // total SyncIn pulses in one rotation
// (The GUI's own ring-position order is gone: the backend's filament order is
// the one mapping, for scripts and GUI alike -- see numbering.js (fidOfRing / ringOfFid).)
let liveSeq = 0;
// the pulse-trigger position of the current scan row
function currentTrigger() { return schedule[liveSeq] ? schedule[liveSeq].trigger : 0; }
let scheduleTruncated = false;
let scheduleTable = null;

function gantryAnglesCfg(gantryMax, gantrySteps) {
  const n = 2 * gantrySteps + 1, out = [];
  for (let k = 0; k < n; k++) out.push(-gantryMax + 2 * gantryMax * (k / (n - 1)));
  return out;
}

// advance a sim state by one firing — identical logic to the live scan
function stepScan(st, cfg, angles) {
  st.windowPos++;
  if (st.windowPos >= CT.COVERAGE) {
    st.windowPos = 0;
    if (cfg.mode === 'stationary') {
      st.collimatorCenter = ctMod(st.collimatorCenter + cfg.collimatorDir, N);
      st.ringStep++;
    } else {
      const next = st.gantryIndex + st.sweepDir;
      if (next < 0 || next >= angles.length) {
        st.sweepDir *= -1;
        st.collimatorCenter = ctMod(st.collimatorCenter + cfg.collimatorDir, N);
        st.ringStep++;
      } else st.gantryIndex = next;
      st.gantryAngle = angles[st.gantryIndex];
    }
  }
}

// generate the full scan from the current geometry as origin (capped at 8192)
function buildSchedule() {
  const cfg = { mode: state.mode, collimatorDir: state.collimatorDir };
  const angles = gantryAnglesCfg(state.gantryMax, state.gantrySteps);
  const startIdx = state.filamentDir > 0 ? 0 : angles.length - 1;
  const sim = {
    windowPos: 0,
    collimatorCenter: state.collimatorCenter,
    gantryIndex: startIdx,
    sweepDir: state.filamentDir,
    ringStep: 0,
    gantryAngle: state.mode === 'precision' ? angles[startIdx] : (state.gantryAngle || 0),
  };
  const rows = [];
  scheduleTruncated = false;
  let trig = 0; // pulse-indexed trigger timeline (a burst spans `pulses` triggers)
  while (sim.ringStep < N) {
    if (rows.length >= MAX_ROWS) { scheduleTruncated = true; break; }
    const logPos = ctMod(sim.collimatorCenter - half + sim.windowPos, N);
    const fil = logPos;   // ring position; buildPlan() maps it to the physical filament
    if (!filaments[fil].dead && !filaments[fil].noHv) { // dead/noHv fire nothing
      const burstLen = Math.max(1, filaments[fil].pulses);
      rows.push({
        seq: rows.length,
        trigger: trig,                        // start pulse of this burst
        burstLen,                             // # pulses in this burst
        filament: fil,
        pulses: burstLen,
        duration: filaments[fil].durationUs,  // per-filament duration (µs)
        coll: sim.collimatorCenter, gantry: sim.gantryAngle,
        windowPos: sim.windowPos, ringStep: sim.ringStep,
      });
      trig += burstLen;
    }
    stepScan(sim, cfg, angles);
  }
  totalTriggers = trig;
  return rows;
}

function updateScheduleHeader() {
  if (typeof updateScanSummary === 'function') updateScanSummary();   // step-7 derived scan line
  const lbl = $('schGanttLabel'); if (lbl) lbl.textContent = `${schedule.length} emit · ${heatRows.length} heat`;
  if (scheduleView === 'heating') { $('schCount').textContent = `${heatRows.length} state changes`; return; }
  $('schCount').textContent = scheduleTruncated
    ? `${schedule.length} / 8192 (capped)` : `${schedule.length} emission rows`;
}

let scheduleView = 'emission';
let gantt = null;

function rebuildSchedule() {
  schedule = buildSchedule();
  planHeating();           // derive + validate the bound heating layer
  applyScheduleView();     // (re)populate the active view
  updateScheduleHeader();
  gotoSeq(0, false);
  if (typeof invalidateRun === 'function') invalidateRun();   // a changed schedule must be re-downloaded
}

function applyScheduleView() {
  drawGantt();   // always redraw Gantt when plan or view changes (heating params, schedule rebuild, view toggle)
  if (!scheduleTable) return;
  if (scheduleView === 'heating') {
    scheduleTable.setColumns(['Trigger', 'Filament', '→ State', 'Current'],
      (r) => [r.seq, r.filament, STATE_NAME[r.state], maToA(r.arg)]);
    scheduleTable.setRows(heatRows);
  } else {
    scheduleTable.setColumns(['Seq Idx', 'Filament Idx', '# Pulses', 'Pulse Duration'],
      (r) => [r.seq, r.filament, r.pulses, r.duration + ' µs']);
    scheduleTable.setRows(schedule);
  }
  updateTableActive();
}

// the top Gantt is always live (not a toggle view). X axis = pulse triggers.
function drawGantt() {
  if (!gantt || !heatingPlan) return;
  gantt.update({ len: heatingPlan.len, intervals: heatingPlan.intervals, emissions: schedule, liveSeq: currentTrigger() });
}

// reflect the live trigger: top Gantt playhead + the middle list highlight
function updateTableActive() {
  drawGantt();
  if (!scheduleTable) return;
  if (scheduleView === 'heating') {
    const t = currentTrigger();
    let idx = -1;
    for (let i = 0; i < heatRows.length; i++) { if (heatRows[i].seq <= t) idx = i; else break; }
    scheduleTable.setActive(idx);
  } else {
    scheduleTable.setActive(liveSeq);
  }
}

function setScheduleView(view) {
  scheduleView = view;
  document.querySelectorAll('#schViewSeg .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
  applyScheduleView();
  updateScheduleHeader();
}

// ---- bound heating plan (derived from the emission schedule) ----------------
// One bound schedule: each filament is promoted ACTIVE a trigger-lead before its
// emission run and demoted IDLE after (cyclic), then validated for power/settle.
let heatingPlan = null;

// peak filaments ACTIVE at once for a given pre-heat lead (cyclic diff sweep).
// Monotonic non-decreasing in `lead`, so we can binary-search a target peak.
function peakForLead(runs, len, lead, hold) {
  const diff = new Array(len + 1).fill(0);
  for (const run of runs) {
    const promote = ctMod(run.firstStart - lead, len);
    const demote = ctMod(run.lastEnd + hold, len);
    const span = ctMod(demote - promote, len) || len;
    if (promote + span <= len) { diff[promote]++; diff[promote + span]--; }
    else { diff[promote]++; diff[len]--; diff[0]++; diff[promote + span - len]--; }
  }
  let cur = 0, peak = 0;
  for (let t = 0; t < len; t++) { cur += diff[t]; if (cur > peak) peak = cur; }
  return peak;
}

function planHeating() {
  const len = totalTriggers;   // timeline is in pulses, not bursts
  if (!schedule.length || !len) { heatingPlan = null; renderValidation(); return; }
  const pulseMs = HEATING_SCHEDULE.rotationMs / len;
  const triggersPerAngle = len / N;
  const holdBursts = Math.max(1, Math.ceil(HEATING_SCHEDULE.holdMs / pulseMs));

  // emission bursts per filament, in pulse-trigger units {start, end}
  const burstsByFil = new Map();
  for (const r of schedule) {
    if (filaments[r.filament].noHeat) continue; // noHeat filaments fire but get no heating deltas
    let a = burstsByFil.get(r.filament);
    if (!a) burstsByFil.set(r.filament, (a = []));
    a.push({ start: r.trigger, end: r.trigger + r.burstLen });
  }
  // each filament's window run = the arc complementary to its largest dark gap
  // (lead-independent: just the first/last pulse of the run)
  const runs = [];
  for (const [fil, bursts] of burstsByFil) {
    bursts.sort((a, b) => a.start - b.start);
    let maxGap = -1, gapAt = 0;
    for (let i = 0; i < bursts.length; i++) {
      const next = bursts[(i + 1) % bursts.length];
      const gap = ctMod(next.start - bursts[i].end, len); // dark pulses between bursts
      if (gap > maxGap) { maxGap = gap; gapAt = i; }
    }
    runs.push({
      fil,
      lastEnd: bursts[gapAt].end,                          // end of run (last pulse)
      firstStart: bursts[(gapAt + 1) % bursts.length].start, // start of run
    });
  }

  // Solve for the pre-heat lead so the ACTUAL peak ACTIVE count lands on
  // `# active`: binary-search the largest lead whose computed peak ≤ # active.
  let lo = 0, hi = len, leadBursts = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (peakForLead(runs, len, mid, holdBursts) <= HEATING_SCHEDULE.activeCount) { leadBursts = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  const leadAngles = leadBursts / triggersPerAngle;

  const intervals = new Map();
  const deltas = [];
  for (const run of runs) {
    const promote = ctMod(run.firstStart - leadBursts, len);
    const demote = ctMod(run.lastEnd + holdBursts, len); // hold ACTIVE holdMs after last pulse
    intervals.set(run.fil, { promote, demote });
    // arg16 = CC target current (mA) carried in the heating delta -> downloaded
    deltas.push({ seq: promote, filament: run.fil, state: STATE.ACTIVE, arg: Math.round(filaments[run.fil].activeA * MA_PER_A) });
    deltas.push({ seq: demote, filament: run.fil, state: STATE.IDLE, arg: Math.round(filaments[run.fil].idleA * MA_PER_A) });
  }
  deltas.sort((a, b) => a.seq - b.seq);
  heatingPlan = { len, leadBursts, leadAngles, holdBursts, runs, intervals, deltas };
  buildHeatRows();
  validatePlan();
}

// display rows for the Heating view (the state-change timeline)
let heatRows = [];
function buildHeatRows() {
  heatRows = (heatingPlan ? heatingPlan.deltas : []).map((d) => ({
    seq: d.seq, filament: d.filament, state: d.state, arg: d.arg,
  }));
}

// active if the live trigger sits inside the filament's [promote, demote) arc
function isActiveAt(fil, t) {
  const iv = heatingPlan && heatingPlan.intervals.get(fil);
  if (!iv) return false;
  const len = heatingPlan.len;
  const span = ctMod(iv.demote - iv.promote, len) || len;
  return ctMod(t - iv.promote, len) < span;
}

// the only validation that matters: is every emission preceded by its filament
// reaching ACTIVE ≥ T_settle earlier? We promote `leadBursts` before each run,
// so the worst-case actual lead = min over filaments. It fails only if T_settle
// can't fit in a rotation, or a filament's emission run leaves no room.
function validatePlan() {
  const len = heatingPlan.len;
  const pulseMs = HEATING_SCHEDULE.rotationMs / len;
  const leadMs = heatingPlan.leadBursts * pulseMs;        // pre-heat time before firing
  const settleOk = leadMs + SETTLE_EPS_MS >= HEATING_SCHEDULE.tSettleMs;

  // the actual peak ACTIVE at once for the chosen lead (== what the ring shows)
  const peak = peakForLead(heatingPlan.runs, len, heatingPlan.leadBursts, heatingPlan.holdBursts);

  // decompose the REAL peak into window + lead + hold so the breakdown always
  // adds up: window is the collimator coverage, hold the post-fire tail, and the
  // pre-heat lead is whatever remains.
  const msPerAngle = HEATING_SCHEDULE.rotationMs / N;
  const holdAngles = Math.max(1, Math.ceil(HEATING_SCHEDULE.holdMs / msPerAngle));
  const windowN = Math.min(CT.COVERAGE, peak);
  const holdN = Math.max(0, Math.min(holdAngles, peak - windowN));
  const leadN = peak - windowN - holdN;   // window + lead + hold === peak by construction

  heatingPlan.validation = { leadMs, peak, windowN, leadN, holdN, settleOk, ok: settleOk };
  renderValidation();
}

function renderValidation() {
  const el = $('planVerdict');
  if (!el) return;
  const v = heatingPlan && heatingPlan.validation;
  if (!v) { el.textContent = ''; el.className = 'plan-verdict'; return; }
  const A = HEATING_SCHEDULE.activeCount, cov = CT.COVERAGE, tSettle = HEATING_SCHEDULE.tSettleMs;
  const underwindow = A < cov;
  el.className = 'plan-verdict ' + (underwindow ? 'bad' : v.ok ? 'ok' : 'bad');
  el.title = '# active is the target hot-band size. The pre-heat lead is solved so the actual ' +
    'peak ACTIVE count lands on it = collimator window + filaments pre-heated ahead + post-fire hold tail.';
  if (underwindow) {
    let hint = '';
    if (A > 1) {
      const minRotS = Math.ceil(tSettle * N / (A - 1) / MS_PER_S);
      hint = ` Dev: set coverage=1, rotation ≥ <b>${minRotS} s</b>.`;
    }
    el.innerHTML = `<div><b>⚠ # active (${A}) &lt; coverage (${cov})</b> — ` +
      `window has ${cov} filaments; reduce coverage to ≤ ${A} for this hot-band target.${hint}</div>`;
    return;
  }
  const tgt = v.peak === A ? '' : ` (target ${A})`;
  let settleHint = '';
  if (!v.settleOk) {
    const lb = heatingPlan.leadBursts, len = heatingPlan.len;
    if (lb > 0) {
      const minRotS = Math.ceil(tSettle * len / lb / MS_PER_S);
      settleHint = ` Increase rotation to ≥ <b>${minRotS} s</b>, or raise # active.`;
    } else {
      settleHint = ' No lead slots (coverage=# active). Raise # active above coverage, or reduce coverage.';
    }
  }
  el.innerHTML =
    `<div>Hot band <b>${v.peak}</b> ACTIVE${tgt} = ${v.windowN} window + ${v.leadN} lead + ${v.holdN} hold.</div>` +
    `<div><b>${v.settleOk ? '✓ settle OK' : '✗ settle short'}</b> — pre-heat ` +
    `<b>${Math.round(v.leadMs)} ms</b> ${v.settleOk ? '≥' : '<'} ${tSettle} ms tSettle settle` +
    (v.settleOk ? '.' : settleHint) + `</div>`;
}

// move the geometry to schedule[seq]; fire its filament when stepping
function gotoSeq(seq, fire) {
  if (!schedule.length) return;
  liveSeq = ctMod(seq, schedule.length);
  const row = schedule[liveSeq];
  state.collimatorCenter = row.coll;
  state.gantryAngle = row.gantry;
  state.windowPos = row.windowPos;
  state.ringStep = row.ringStep;
  if (fire) fireFilament(row.filament);
  updateTableActive();
  sync();
}

// after a manual geometry change, re-point the live row (or rebuild if off-plan)
function resyncSchedule() {
  for (let i = 0; i < schedule.length; i++) {
    const r = schedule[i];
    if (r.coll === state.collimatorCenter && r.windowPos === state.windowPos &&
        Math.abs(r.gantry - state.gantryAngle) < GANTRY_MATCH_TOL_DEG) {
      liveSeq = i;
      updateTableActive(); // moves the Gantt playhead + list highlight together
      return;
    }
  }
  rebuildSchedule();
}

function advance() {
  if (!schedule.length) { rebuildSchedule(); return; }
  // Step by ring-step, not by schedule row, so the animation moves at 1 ring step
  // per frame regardless of how many window positions (coverage) each step contains.
  const curRing = schedule[liveSeq] ? schedule[liveSeq].ringStep : -1;
  let next = liveSeq + 1;
  while (next < schedule.length && schedule[next].ringStep === curRing) next++;
  if (next >= schedule.length) next = 0;
  gotoSeq(next, true);
}

function reset() {
  stopPlay();
  stopRunMonitor();
  // Clear all filament simulation state.
  for (const f of filaments) { f.mAs = 0; f.state = STATE.STOP; f.voltage_mV = 0; f.current_mA = 0; }
  // Reset scan position so the rebuilt schedule and gotoSeq(0) start from filament 0.
  state.collimatorCenter = 0;
  state.windowPos = 0;
  state.ringStep = 0;
  state.gantryAngle = 0;
  state.gantryIndex = state.filamentDir > 0 ? 0 : 2 * state.gantrySteps;
  state.sweepDir = state.filamentDir;
  setViewMode('plan');   // switch to plan so simulated states are rendered, not stale live data
  rebuildSchedule();
}

// ---- derived readouts -------------------------------------------------------
function detectorCenterAngle() { return ctFilamentBaseAngle(state.collimatorCenter) + HALF_TURN_DEG; }
function sourceToDetectorMM() {
  const fa = (ctFilamentBaseAngle(state.activeFilament) + state.gantryAngle) * Math.PI / HALF_TURN_DEG;
  const da = detectorCenterAngle() * Math.PI / HALF_TURN_DEG;
  const sx = CT.R_SOURCE * Math.cos(fa), sy = CT.R_SOURCE * Math.sin(fa);
  const dx = CT.R_DETECTOR * Math.cos(da), dy = CT.R_DETECTOR * Math.sin(da);
  return Math.hypot(sx - dx, sy - dy);
}

// ---- render -----------------------------------------------------------------
function sync() {
  refreshStates();
  geo.update({
    collimatorCenter: state.collimatorCenter,
    activeFilament: state.activeFilament,
    gantryAngle: state.gantryAngle,
    gantryMax: state.gantryMax,
    collimatorDir: state.collimatorDir,
    filamentDir: state.filamentDir,
    filaments, vMax: V_MAX, iMax: I_MAX, mAsMax: maxMAs(),
    stateColor: STATE_COLOR,
    hover: hoverFil,
    numbersOf: (r) => { const t = numbers(); return t ? t.user[r] : null; },   // {fid, user, board}, null until read
    hwMap: (r) => filamentToBoard(fidOfRing(r)),   // ring position -> its board (active-list {controller, channel, mux}) for the HUD
  });

  $('collimatorSlider').value = state.collimatorCenter;
  $('collimatorVal').textContent = state.collimatorCenter;
  $('windowSlider').value = state.windowPos;
  $('activeVal').textContent = state.activeFilament;
  $('gantrySlider').value = state.gantryAngle.toFixed(2);
  $('gantryVal').textContent = state.gantryAngle.toFixed(2) + '°';
  $('windowRange').textContent =
    `${ctMod(state.collimatorCenter - half, N)}…${ctMod(state.collimatorCenter + half, N)}`;

  const famAngle = ctFilamentBaseAngle(state.activeFilament) + state.gantryAngle;
  $('roActive').textContent = state.activeFilament;
  $('roAngle').textContent = famAngle.toFixed(2) + '°';
  $('roColl').textContent = state.collimatorCenter;
  $('roDet').textContent = ((detectorCenterAngle() + ANGLE_WRAP_BIAS_DEG) % FULL_TURN_DEG - HALF_TURN_DEG).toFixed(2) + '°';
  $('roGantry').textContent = state.gantryAngle.toFixed(2) + '°';
  $('roScan').textContent = `${state.windowPos + 1} / ${CT.COVERAGE}`;
  $('roRing').textContent = `${state.ringStep + 1} / ${N}`;
  $('roSdd').textContent = sourceToDetectorMM().toFixed(1) + ' mm';

  $('geoSummary').textContent = `filament ${state.activeFilament} @ ${famAngle.toFixed(1)}°`;
  renderPower();

  $('modeBadge').textContent = 'Mode: ' + (state.mode === 'precision' ? 'Precision' : 'Stationary');
  const pct = Math.round((state.ringStep / N) * PERCENT);
  const pb = $('progressBadge');
  if (dryRunActive) {
    const dp = schedule.length > 1 ? Math.round((liveSeq / (schedule.length - 1)) * PERCENT) : 0;
    pb.textContent = `Dry run… ${dp}%`; pb.className = 'badge heartbeat-alive';
  } else if (playTimer) { pb.textContent = `Scanning… ring ${pct}%`; pb.className = 'badge heartbeat-alive'; }
  else { pb.textContent = `ring ${pct}%`; pb.className = 'badge heartbeat-idle'; }
}

// total heating power, split by state.
//  · Plan  — ESTIMATE: per-filament configured power (POWER_EST.idleW/activeW)
//            × the number of filaments in each state (no STANDBY estimate).
//  · Live  — MEASURED: real P = V·I (voltage_mV × current_mA / 1e6) for every
//            board whose output is on -- STANDBY (0.8 V, ~0.6 A each) and
//            VOLTAGE included, each with its own readout. Only
//            ACTIVE/IDLE were summed before, so a rig at STANDBY read 0 W
//            (90 boards ≈ 49 W measured, 2026-10-23).
function renderPower() {
  let active = 0, idle = 0, standby = 0, volt = 0, p1 = 0, p2 = 0;
  const live = viewMode === 'live';
  const getCtrl = ctState.filamentController;   // filament idx -> 0 (P1) / 1 (P2) / other
  for (let i = 0; i < filaments.length; i++) {
    const f = filaments[i];
    if (!f || f.dead) continue;
    const vi = live ? (f.vi_live ? (f.voltage_mV * f.current_mA) / MV_MA_PER_W : 0) : null;
    let w = 0;
    if (f.state === STATE.ACTIVE) { w = live ? vi : POWER_EST.activeW; active += w; }
    else if (f.state === STATE.VOLTAGE) { w = live ? vi : 0; volt += w; }
    else if (f.state === STATE.IDLE) { w = live ? vi : POWER_EST.idleW; idle += w; }
    else if (f.state === STATE.STANDBY) { w = live ? vi : 0; standby += w; }
    else continue;
    const c = getCtrl ? getCtrl(fidOfRing(i)) : -1;   // filamentController takes a FID   // split heating power by the controller that drives it
    if (c === 0) p1 += w; else if (c === 1) p2 += w;
  }
  const fmt = (w) => (w >= W_PER_KW ? (w / W_PER_KW).toFixed(2) + ' kW' : w.toFixed(1) + ' W');
  $('pwTotal').textContent = fmt(active + idle + standby + volt);
  $('pwActive').textContent = fmt(active);
  $('pwIdle').textContent = fmt(idle);
  if ($('pwStandby')) $('pwStandby').textContent = fmt(standby);
  if ($('pwVolt')) $('pwVolt').textContent = fmt(volt);
  if ($('pwP1')) $('pwP1').textContent = fmt(p1);
  if ($('pwP2')) $('pwP2').textContent = fmt(p2);
}

// ---- play loop --------------------------------------------------------------
function startPlay() {
  if (playTimer) return;
  if (viewMode !== 'plan') setViewMode('plan');
  if (!schedule.length) rebuildSchedule();
  const fps = parseInt($('speedInput').value, DECIMAL_RADIX) || DEFAULT_PLAY_FPS;
  playTimer = setInterval(advance, MS_PER_S / fps);
  $('playBtn').textContent = '⏸ Pause';
  $('playBtn').classList.add('playing');
  sync();
}
function stopPlay() {
  if (!playTimer) return;
  clearInterval(playTimer); playTimer = null;
  $('playBtn').textContent = '▶ Play';
  $('playBtn').classList.remove('playing');
  sync();
}
function togglePlay() { playTimer ? stopPlay() : startPlay(); }

// ---- dry run: play the built schedule ONCE, locally, at the plan's real pace ---
// No hardware — a pure visualization to verify the plan (heating band sweep + ring +
// progress) before arming. Complements Hardware Run → Simulate Scan (which needs the
// real controllers). Runs in Plan view so refreshStates() colors the ACTIVE band.
let dryRunTimer = null, dryRunActive = false;
function startDryRun() {
  stopPlay(); stopDryRun();
  setViewMode('plan');
  if (!schedule.length) rebuildSchedule();
  if (!schedule.length) { setStatus('No schedule to dry-run — build one first.'); return; }
  gotoSeq(0, false);
  dryRunActive = true;
  // spread the plan's rotation time across the schedule rows, clamped so it's watchable
  const stepMs = Math.min(DRYRUN_STEP_MAX_MS, Math.max(DRYRUN_STEP_MIN_MS,HEATING_SCHEDULE.rotationMs / Math.max(1, schedule.length)));
  const btn = $('dryRunBtn'); if (btn) { btn.textContent = '⏹ Stop'; btn.classList.add('playing'); }
  dryRunTimer = setInterval(() => {
    if (liveSeq + 1 >= schedule.length) { stopDryRun(); return; }   // one rotation → done
    gotoSeq(liveSeq + 1, false);
  }, stepMs);
  sync();
}
function stopDryRun() {
  if (dryRunTimer) { clearInterval(dryRunTimer); dryRunTimer = null; }
  if (!dryRunActive) return;
  dryRunActive = false;
  const btn = $('dryRunBtn'); if (btn) { btn.textContent = '⤳ Dry run'; btn.classList.remove('playing'); }
  sync();
}
function toggleDryRun() { dryRunActive ? stopDryRun() : startDryRun(); }

// ---- view mode (live / plan / debug) ---------------------------------------
function setViewMode(mode) {
  viewMode = mode;
  stopPlay();
  hideHeatPopup();
  document.body.setAttribute('data-view', mode);
  document.querySelectorAll('#viewModeSeg .seg-btn').forEach((b) =>
    b.classList.toggle('active', b.dataset.view === mode));
  // only Plan can simulate-and-play and edit the motion/schedule
  const plan = mode === 'plan';
  if (!plan) stopDryRun();   // a dry run only makes sense in Plan view
  // dryRunBtn still requires plan mode (it auto-switches); play/step/reset auto-switch themselves
  const dryBtn = $('dryRunBtn'); if (dryBtn) dryBtn.disabled = false;
  // schSync rebuilds the schedule from the live geometry (Plan-only). Apply-all only
  // edits the plan's per-filament currents/pulses (they download with the schedule),
  // so it must work in ANY view — that's how you set idle/active currents for a run.
  { const s = $('schSyncBtn'); if (s) s.disabled = !plan; }
  { const a = $('schApplyBtn'); if (a) a.disabled = false; }
  setStatus(mode === 'live'
    ? 'Live — reflects the actual gantry position and INA219 sensor data from the controllers.'
    : mode === 'debug'
      ? 'Debug — pick any filament to set heating / fire pulses. Right-click the V·I or mAs rings to edit heating power.'
      : 'Plan — edit the scan schedule and Play it. Right-click a filament: Enable / No HV (heat-only) / No heat / Disable.');
  if (plan) refreshStates();
  else clearLiveData();   // plan placeholder V/I must NOT carry into live/debug
  if (mode === 'live') startLiveTelemetry(); else stopLiveTelemetry();
  sync();
}

// blank all telemetry-derived fields — real hardware data fills them in Live,
// per-board reads in Debug. Prevents Plan's design values from lingering.
function clearLiveData() {
  for (const f of filaments) {
    f.lost = false; f.absent = false;
    if (f.dead) continue;
    f.state = STATE.STOP; f.voltage_mV = 0; f.current_mA = 0;
  }
}

// ---- live telemetry: drive the ring from real hardware ----------------------
// Batch INA219 V/I per controller + the live firing filament from ShvGetStatus.
// There is no batch power-state read, so each filament's state is INFERRED from
// its measured heating current (relative to its configured idle/active target).
let liveTelemetryTimer = null;
let liveTelemetryStop = false;
let lastRunActive = false;   // set by pollTelemetry from the run state
// Adaptive cadence: while a schedule is RUNNING the firmware PUSHES cached
// currents (~20 fps, no I2C, no request), and the backend serves them from the
// received stream — so we poll at 50 ms (20 fps) to SEE the power sequence
// advance smoothly. Idle reads the backend's board monitor (the same snapshot
// as the boards matrix, no link traffic of its own) at 1 s.
/** Live-telemetry tick while a transition is animating. source: design choice. unit: ms */
const TELE_FAST_MS = 50;
/** Live-telemetry tick when idle (backend board-monitor snapshot). source: design choice. unit: ms */
const TELE_IDLE_MS = 1000;
let liveTelemetryGen = 0;   // a tick of an older start() exits instead of rescheduling
function startLiveTelemetry() {
  if (liveTelemetryTimer || liveTelemetryStop === 'running') return;
  liveTelemetryStop = false;
  const gen = ++liveTelemetryGen;
  const tick = async () => {
    if (gen !== liveTelemetryGen || liveTelemetryStop || viewMode !== 'live') { if (gen === liveTelemetryGen) liveTelemetryTimer = null; return; }
    const t0 = performance.now();
    await pollTelemetry();
    if (gen !== liveTelemetryGen || liveTelemetryStop || viewMode !== 'live') { if (gen === liveTelemetryGen) liveTelemetryTimer = null; return; }
    // The period counts from the START of the poll: waiting a full 50 ms AFTER
    // a ~60 ms request made it ~110 ms (9 fps, measured 2026-10-26).
    const period = lastRunActive ? TELE_FAST_MS : TELE_IDLE_MS;
    liveTelemetryTimer = setTimeout(tick, Math.max(0, period - (performance.now() - t0)));
  };
  liveTelemetryTimer = setTimeout(tick, 0);
}
function stopLiveTelemetry() {
  liveTelemetryStop = true;
  liveTelemetryGen++;
  if (liveTelemetryTimer) { clearTimeout(liveTelemetryTimer); liveTelemetryTimer = null; }
}

async function pollTelemetry() {
  if (viewMode !== 'live') return;
  let data;
  try { data = await (await fetch('/api/telemetry')).json(); } catch (e) { noteFailure('app: pollTelemetry', e); return; }
  const tele = data.telemetry || [];
  // heartbeat: the newest board reading's own age (firmware cache), not this poll's
  const ages = tele.filter((t) => t.present && Number.isFinite(t.age_ms)).map((t) => t.age_ms);
  beat('boards', ages.length ? Math.min(...ages) : null);
  const running = Object.values(data.run || {}).some((s) => s && s.state === 2);
  lastRunActive = running;   // drives the adaptive telemetry cadence
  if (!tele.length && !running) { setStatus('Live — no telemetry (controllers disconnected or bridge slot busy).'); return; }
  const present = tele.filter((t) => t.present).length;
  const rows = tele.map((t) => {
    const ring = ringOfFid(t.index);
    const f = filaments[ring]; if (!f) return null;
    // current_mA === null means the backend had no trustworthy reading for this
    // board (stale cache, unreadable, or absent — see backend _cached_entry /
    // read_pushed_telemetry). ingestTelemetry already refuses to draw a null
    // current, but state was still being re-derived FROM that null, so an ACTIVE
    // board with one untrusted sample flickered to STOP. Pass state:null instead
    // and ingestTelemetry keeps the last known state — don't infer from a value
    // we didn't measure. Firing rows below still override to ACTIVE regardless.
    // The state is the firmware's own report (0x3D, via the backend), never a
    // guess from the current: a guess painted every cold IDLE as STOP. null =
    // not reported -> ingestTelemetry keeps the last known state.
    const state = t.power_state || null;
    if (!t.present && !t.lost && !t.channel_dark && !t.unregulated) return { index: ring, absent: true };
    return { index: ring, state, bus_mV: t.bus_mV, current_mA: t.current_mA,
             lost: !!(t.lost || t.channel_dark), unregulated: !!t.unregulated };
  }).filter(Boolean);
  // A disconnected controller sends no rows at all: its filaments are absent,
  // not "last known". (Push mode sends only the boards it heard from, so a
  // missing row alone is not proof -- only a missing controller is.)
  if (Array.isArray(data.connected)) {
    const conn = new Set(data.connected), seen = new Set(rows.map((r) => r.index));
    const getCtrl = ctState.filamentController;
    for (let i = 0; i < filaments.length; i++) {
      if (seen.has(i)) continue;
      const c = getCtrl ? getCtrl(fidOfRing(i)) : undefined;
      if (!conn.has(c)) rows.push({ index: i, absent: true });
    }
  }
  // the firmware-reported firing filament(s) are authoritative ACTIVE
  const firing = (data.firing || []).map(ringOfFid);
  for (const fi of firing) { const r = rows.find((x) => x.index === fi); if (r) r.state = STATE.ACTIVE; }
  // The beam (red line) follows what is FIRING when the backend says so
  // (scan_view): its schedule is not the GUI's, so the run-status playhead,
  // which indexes the GUI's own table, cannot place it. Inside the current
  // collimator window only the window position moves; outside, the collimator
  // is centred on it.
  // scan_view says which filament the detector faces in this view: the
  // collimator goes there (detector opposite), the beam moves inside it.
  if (data.view && data.view.center != null) state.collimatorCenter = ctMod(ringOfFid(data.view.center), N);
  if (firing.length) {
    const fi = firing[0];
    const off = ctMod(fi - (state.collimatorCenter - half), N);
    if (off <= 2 * half) state.windowPos = off;
    else { state.collimatorCenter = ctMod(fi, N); state.windowPos = half; }
  }
  // NOTE: do not assign state.activeFilament — it's a derived getter (no setter),
  // and writing it throws in strict mode (ES module), aborting the poll. The
  // firing rows are already marked ACTIVE above; the live active pointer is
  // driven through geometry by gotoSeq()/pollRunStatus().
  ingestTelemetry(rows);   // calls sync()
  // A dead filament's stuck gate does not block HV (a pulled board always
  // reads ON): its tile says GATE ON, this alarm is for the ones that do.
  const stuck = tele.filter((t) => t.gate_stuck && !(filaments[ringOfFid(t.index)] || {}).hwDead).map((t) => t.index);
  if (stuck.length) {
    setStatus(`⚠ GATE STUCK ON: FID ${stuck.join(', ')} -- its MOSFET gate reads ON on both feedback sources `
      + '(165 Vg + TCA9554) with nothing commanded. Emission/focus ON is refused until it reads off.');
    return;
  }
  const unreg = tele.filter((t) => t.unregulated).map((t) => t.index);
  if (unreg.length) {
    setStatus(`⚠ NOT REGULATED: FID ${unreg.join(', ')} -- listed absent by the firmware, but its output is ON `
      + '(real V/I on the ring, magenta ring). The firmware rebuilds it to its commanded state; if it stays, STOP it.');
    return;
  }
  setStatus(present === 0 && !running
    ? `Live — connected, but 0/${tele.length} boards present (no filament daughter-boards detected). Run I2C Self-Test to check the controller chips.`
    : `Live — ${present}/${tele.length} boards present${firing.length ? `, firing ${firing.join(',')}` : ''}.`);
}

// ---- debug power/pulse editor: wired to the real RP2350B commands ----------
// Each field is a separate command (heating V = CH_SET_TPS_VOLTAGE, OCP =
// CH_SET_TPS_OCP_THRESHOLD, heating I is measured via CH_GET_INA219, DC HV =
// HV bit, Fire = HV_PULSE). Filament index -> (controller, channel, mux).
let heatTarget = -1;

async function cmd(fil, command, extra) {
  const hw = filamentToHw(fil);
  if (!hw) return { ok: false, error: `ring ${fil} has no board in the current mapping -- nothing sent` };
  const body = { controller: hw.controller, command, target: 'single', channel: hw.channel, mux_port: hw.mux, ...extra };
  const r = await fetch('/api/cmd', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  return r.json();
}
const heatMsg = (m) => setMsg('heatStatus', m);
// /api/cmd says ok once the frame went out; the firmware's own status byte
// (response.raw[0], 0 = OK; response.status is its name) says whether it was
// applied. No reply byte = not known to be applied.
function fwOk(j) {
  if (!j || !j.ok) return j;
  const raw = j.response && j.response.raw;
  if (!raw || !raw.length) return { ...j, ok: false, error: 'no status from the firmware' };
  if (raw[0] !== 0) return { ...j, ok: false, error: `firmware refused it (${j.response.status || 'status ' + raw[0]})` };
  return j;
}
function highlightState(st) {
  document.querySelectorAll('#heatStateSeg button').forEach((b) => b.classList.toggle('active', +b.dataset.state === st));
  // Active/Idle expose the CC current; Voltage exposes the manual mV.
  $('heatIField').hidden = !(st === STATE.IDLE || st === STATE.ACTIVE);
  $('heatVField').hidden = st !== STATE.VOLTAGE;
}

// Set PowerState. IDLE/ACTIVE carry the heating-current (mA) target, VOLTAGE
// a manual mV; others arg=0. The backend enforces the dead mask and the
// STOP→SLEEP→STANDBY→IDLE→ACTIVE ladder; nothing is shown as changed until it
// accepts -- the live telemetry then shows the state the firmware reports.
async function dbgSetState(i, st) {
  // UI is in A / V; the firmware arg is mA (Idle/Active) or mV (Voltage).
  let arg = 0;
  if (st === STATE.IDLE || st === STATE.ACTIVE) arg = Math.round(Math.max(0, parseFloat($('heatI').value) || 0) * MA_PER_A);
  else if (st === STATE.VOLTAGE) arg = Math.round(Math.max(0, parseFloat($('heatV').value) || 0) * MV_PER_V);
  if ((st === STATE.IDLE || st === STATE.ACTIVE) && !(arg > 0)) { heatMsg('Set the current (A) first -- nothing sent.'); return; }
  const j = fwOk(await cmd(i, 'CH_SET_POWER_STATE', { state: st, arg }));
  const argTxt = st === STATE.VOLTAGE ? mvToV(arg) : (st === STATE.IDLE || st === STATE.ACTIVE) ? maToA(arg) : '';
  if (j.ok) { filaments[i].state = st; highlightState(st); sync(); }
  heatMsg(j.ok ? `${STATE_NAME[st]}${arg ? ' @ ' + argTxt : ''} set.` : `${STATE_NAME[st] || 'State'} not set — ${j.error}`);
}
// "Set" the CC heating current: re-issue the power state carrying heatI. Keep
// Idle if already Idle, else apply as Active.
async function dbgSetI(i) {
  await dbgSetState(i, filaments[i].state === STATE.IDLE ? STATE.IDLE : STATE.ACTIVE);
}
// "Set" the manual voltage: switch the channel to Voltage state with heatV.
async function dbgSetV(i) { await dbgSetState(i, STATE.VOLTAGE); }
async function dbgSetOcp(i) {
  const ma = Math.round(Math.max(0, parseFloat($('heatOcp').value) || 0) * MA_PER_A);   // A → mA
  const j = fwOk(await cmd(i, 'CH_SET_TPS_OCP_THRESHOLD', { threshold_mA: ma }));
  if (j.ok) filaments[i].ocp = ma;   // only once the board took it
  heatMsg(j.ok ? `OCP set to ${maToA(ma)}.` : `OCP: ${j.error}`);
}
async function dbgReadState(i) {
  const j = await cmd(i, 'CH_GET_POWER_STATE', {});
  const raw = j.ok && j.response && (j.response.raw || (j.response.decoded && j.response.decoded.raw));
  if (raw && raw.length >= POWER_STATE_REPLY_MIN_LEN) {
    const st = raw[3], fault = raw[4];
    filaments[i].state = st; highlightState(st); sync();
    $('heatStateNow').textContent = `${STATE_NAME[st] || st} · fault ${FAULT_NAME[fault] || fault}`;
  } else $('heatStateNow').textContent = j.ok ? '— · fault —' : `(${j.error})`;
}
async function dbgFire(i) {
  const f = filaments[i];
  f.durationUs = Math.max(1, parseInt($('heatPw').value, DECIMAL_RADIX) || 1);
  const hw = filamentToHw(i);
  if (!hw) { heatMsg(`Fire: ring ${i} has no board -- nothing sent`); return; }
  const j = await cmd(i, 'HV_PULSE', { channel: hw.channel, bit: hw.mux, width_us: f.durationUs, verify_mode: 0 });
  if (j.ok) { f.mAs += f.activeA * (f.durationUs / US_PER_S) * MA_PER_A; sync(); }
  heatMsg(j.ok ? `Pulsed ${f.durationUs} µs.` : `Fire: ${j.error}`);
}
let popupBusy = false;
async function popupRefresh(i) {
  if (popupBusy) return;           // never stack requests on a slow link
  popupBusy = true;
  try {
    const hw = filamentToHw(i);
    const [t, h] = await Promise.all([
      fetch('/api/telemetry').then((r) => r.json()).catch((e) => { noteFailure('app: telemetry poll', e); return null; }),
      hw ? fetch(`/api/hv-snapshot?controller=${hw.controller}`).then((r) => r.json()).catch((e) => { noteFailure('app: hv snapshot poll', e); return null; }) : null,
    ]);
    if (heatTarget !== i) return;  // popup moved on while this was in flight
    const row = t && (t.telemetry || []).find((x) => x.index === fidOfRing(i));
    if (!row) {
      $('heatImeas').textContent = '— A'; $('heatVmeas').textContent = '— V';
    } else if (!row.present) {
      $('heatImeas').textContent = 'absent'; $('heatVmeas').textContent = '—';
    } else {
      // null = no trustworthy reading: a dash, never 0
      $('heatImeas').textContent = row.current_mA == null ? '— A' : maToA(row.current_mA);
      $('heatVmeas').textContent = row.bus_mV == null ? '— V' : mvToV(row.bus_mV);
      if (row.power_state) {
        const st = row.power_state;
        $('heatStateNow').textContent = `${STATE_NAME[st] || st}`
          + (row.dead ? ` · DEAD${row.dead_reason ? ': ' + row.dead_reason : ''}` : '');
      }
    }
    if (hw && h && h.ok && h.feedback) setHvButton(i, !!(h.feedback[hw.channel] & (1 << hw.mux)));
    else setHvButton(i, null);
  } finally { popupBusy = false; }
}
async function dbgToggleHv(i) {
  const next = !filaments[i].dcHv;
  const hw = filamentToHw(i);
  if (!hw) { heatMsg(`HV: ring ${i} has no board -- nothing sent`); return; }
  const j = await cmd(i, 'HV_SET_BIT', { channel: hw.channel, bit: hw.mux, value: next, verify: true });
  if (j.ok) setHvButton(i, next);
  heatMsg(j.ok ? `DC HV ${next ? 'ON' : 'off'}.` : `HV: ${j.error}`);
}
function setHvButton(i, on) {
  filaments[i].dcHv = !!on;
  const b = $('heatHv');
  b.className = 'sm hv-btn ' + (on == null ? 'unknown' : on ? 'on' : 'off');
  b.textContent = on == null ? 'DC HV …' : on ? 'DC HV ON — click to turn off' : 'DC HV off — click to turn on';
}

function showHeatPopup(clientX, clientY, fil) {
  heatTarget = fil;
  const f = filaments[fil], hw = filamentToHw(fil);
  $('heatFil').textContent = fil;
  $('heatAddr').textContent = hw ? hw.label : 'no board';
  // inputs in A / V (model stays mV/mA). The current field feeds BOTH Idle and
  // Active; prefilled with the measured current, else the IDLE target -- the
  // active one made the Idle button send 3 A (2026-10-28). Empty when unknown.
  const iPre = f.current_mA ? f.current_mA / MA_PER_A : f.idleA;
  $('heatI').value = iPre == null ? '' : +iPre.toFixed(2);
  $('heatV').value = +((f.voltage_mV > 0 ? f.voltage_mV / MV_PER_V : STANDBY_DETECT_V)).toFixed(2);
  $('heatOcp').value = +(f.ocp / MA_PER_A).toFixed(2);
  $('heatPw').value = f.durationUs;
  $('heatImeas').textContent = f.current_mA ? maToA(f.current_mA) : '— A';
  $('heatVmeas').textContent = f.voltage_mV ? mvToV(f.voltage_mV) : '— V';
  $('heatStateNow').textContent = `${STATE_NAME[f.state]} · fault —`;
  highlightState(f.state);
  setHvButton(fil, f.dcHv);
  heatMsg('');
  const p = $('heatPopup');
  p.hidden = false;
  const w = p.offsetWidth || POPUP_FALLBACK_W_PX, h = p.offsetHeight || POPUP_FALLBACK_H_PX;
  p.style.left = Math.max(POPUP_MARGIN_PX, Math.min(clientX, window.innerWidth - w - POPUP_MARGIN_PX)) + 'px';
  p.style.top = Math.max(POPUP_MARGIN_PX, Math.min(clientY, window.innerHeight - h - POPUP_MARGIN_PX)) + 'px';
  dbgReadState(fil); // pull live power-state + fault
  // Live V/I/state + DC HV while the popup is open -- from the backend's board
  // monitor (/api/telemetry, the matrix's own source) and the shared HV
  // snapshot cache. No per-board I2C: a 1 s single-board read here competed
  // with the matrix on the one RP2350 link. The Read buttons stay as explicit
  // one-off live reads.
  if (heatPollTimer) clearInterval(heatPollTimer);
  const poll = () => { if (heatTarget >= 0) popupRefresh(heatTarget); };
  poll();
  heatPollTimer = setInterval(poll, HEAT_POLL_MS);
}
let heatPollTimer = null;
function hideHeatPopup() {
  $('heatPopup').hidden = true; heatTarget = -1;
  if (heatPollTimer) { clearInterval(heatPollTimer); heatPollTimer = null; }
}

// ---- mode -------------------------------------------------------------------
function setMode(mode) {
  state.mode = mode;
  document.querySelectorAll('#modeSeg .seg-btn').forEach((b) =>
    b.classList.toggle('active', b.dataset.mode === mode));
  const precision = mode === 'precision';
  $('gantryBlock').classList.toggle('mode-precision', precision);
  $('gantrySlider').disabled = precision;
  $('modeHelp').textContent = precision
    ? 'Sweep the gantry across ±max in N steps, firing all 35 filaments at each angle; ' +
      'on reaching an extreme, advance the collimator and reverse the sweep.'
    : 'Gantry fixed. Scan the 35 covered filaments, then step the collimator+detector ' +
      'to the next filament center — 96 steps around the ring.';
  reset();
}

function setCollimatorDir(d) {
  state.collimatorDir = d;
  $('dirCcwBtn').classList.toggle('active', d === +1);
  $('dirCwBtn').classList.toggle('active', d === -1);
  sync();
}
function setFilamentDir(d) {
  state.filamentDir = d;
  $('filCcwBtn').classList.toggle('active', d === +1);
  $('filCwBtn').classList.toggle('active', d === -1);
  if (state.mode === 'precision') {
    state.sweepDir = d;
    state.gantryIndex = d > 0 ? 0 : 2 * state.gantrySteps;
    applyGantryFromIndex();
  }
  sync();
}

// ---- direct manipulation on the plot ---------------------------------------
// drag the beam      -> switch the collimated (active) filament
// drag a filament    -> rotate the gantry
// drag collimator/det-> move the detector (rotate the collimator+detector ring)
/** Angular pitch of one ring position. source: FULL_TURN_DEG / N_FILAMENTS (CT.STEP_DEG). unit: deg */
const STEP = FULL_TURN_DEG / N;
let winHalfDeg = half * STEP; // half-span of the collimator window (deg)
let drag = null;
const angDist = (a, b) => Math.abs(((a - b + ANGLE_WRAP_BIAS_DEG) % FULL_TURN_DEG) - HALF_TURN_DEG);
// The whole assembly rocks by gantryAngle, so a screen angle maps back to a
// filament by removing that offset first.
const filFromAngle = (angDeg) => ctMod(Math.round((RING_ORIGIN_DEG - (angDeg - state.gantryAngle)) / STEP), N);

// Decide what the click grabbed. Collimator and detector are bounded to their
// actual footprints so a click elsewhere doesn't accidentally move the ring.
function dragModeAt(p) {
  const rs = CT.R_SOURCE, rd = CT.R_DETECTOR;
  const collA = ctFilamentBaseAngle(state.collimatorCenter) + state.gantryAngle; // rocked
  // collimator block: just inside the source ring, within the 35-window arc
  if (p.r >= rs * COLL_HIT_INNER_FRAC && p.r < rs * COLL_HIT_OUTER_FRAC && angDist(p.ang, collA) <= winHalfDeg + 2) return 'collimator';
  // detector panel: near the detector ring, opposite the collimator center
  if (Math.abs(p.r - rd) <= DET_HIT_RADIAL_MM && angDist(p.ang, collA + HALF_TURN_DEG) <= DET_HIT_HALF_DEG) return 'detector';
  // filament ring + spectrum bars (outside the ring): rotate the gantry
  if (p.r >= rs * COLL_HIT_OUTER_FRAC) return 'gantry';
  // inner region along the beam: switch the collimated (active) filament
  return 'beam';
}

function applyDrag(p) {
  if (!drag) return;
  if (drag.mode === 'gantry') {
    const delta = ((p.ang - drag.startAng + ANGLE_WRAP_BIAS_DEG) % FULL_TURN_DEG) - HALF_TURN_DEG;
    state.gantryAngle = Math.max(-state.gantryMax, Math.min(state.gantryMax, drag.startGantry + delta));
    if (state.mode === 'stationary') $('gantrySlider').value = state.gantryAngle.toFixed(2);
  } else if (drag.mode === 'collimator') {
    state.collimatorCenter = filFromAngle(p.ang);          // collimator follows the cursor
  } else if (drag.mode === 'detector') {
    state.collimatorCenter = filFromAngle(p.ang + HALF_TURN_DEG);    // detector is opposite the center
  } else { // beam -> nearest covered filament (try both sides of iso-center)
    const base = state.collimatorCenter - half;
    let wp = ctMod(filFromAngle(p.ang) - base, N);
    if (wp > CT.COVERAGE - 1) {
      const wp2 = ctMod(filFromAngle(p.ang + HALF_TURN_DEG) - base, N);
      if (wp2 <= CT.COVERAGE - 1) wp = wp2;
    }
    if (wp <= CT.COVERAGE - 1) state.windowPos = wp;
  }
  sync();
}

// The ring HUD's folded state, per browser (a viewing preference).
/** localStorage key for the ring HUD folded state. source: design choice. unit: key */
const HUD_FOLD_KEY ='ct.hudCollapsed';

function attachPlotDrag(cv) {
  const at = (e) => {
    const rect = cv.getBoundingClientRect();
    return geo.screenToWorld(e.clientX - rect.left, e.clientY - rect.top);
  };
  cv.addEventListener('mousedown', (e) => {
    if (e.button === 0) {
      const rect = cv.getBoundingClientRect();
      if (geo.hudToggleAt(e.clientX - rect.left, e.clientY - rect.top)) {
        const on = !geo.opts.hudCollapsed;
        geo.setHudCollapsed(on);
        try { localStorage.setItem(HUD_FOLD_KEY, on ? '1' : '0'); } catch (e) { noteFailure('app: at', e); /* private window */ }
        e.preventDefault();
        return;                                          // a fold click, not a drag
      }
    }
    if (e.button !== 0 || viewMode === 'live') return; // live is hardware-driven
    stopPlay();
    const p = at(e);
    drag = { mode: dragModeAt(p) };
    if (drag.mode === 'gantry') { drag.startAng = p.ang; drag.startGantry = state.gantryAngle; }
    applyDrag(p);
    cv.style.cursor = 'grabbing';
    e.preventDefault();
  });
  // Right-click a filament: Plan = disable/enable (dead), Debug = power editor.
  cv.addEventListener('contextmenu', (e) => {
    if (viewMode === 'live') return;
    const p = at(e);
    if (p.r < CT.R_SOURCE - RING_HIT_INNER_MM || p.r > geo._bands().outer + 4) return; // on/near the ring
    const rect = cv.getBoundingClientRect();
    const i = geo.hitTest(e.clientX - rect.left, e.clientY - rect.top);
    const fil = i >= 0 ? i : filFromAngle(p.ang);
    e.preventDefault();
    if (viewMode === 'debug') showHeatPopup(e.clientX, e.clientY, fil);
    else showFilMenu(e.clientX, e.clientY, fil); // plan mode: 4-state menu
  });
  cv.addEventListener('mousemove', (e) => {
    const rect = cv.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    if (drag) { applyDrag(geo.screenToWorld(mx, my)); return; }
    const i = geo.hitTest(mx, my);
    if (i !== hoverFil) { hoverFil = i; sync(); }
    cv.style.cursor = geo.hudToggleAt(mx, my) ? 'pointer' : i >= 0 ? 'grab' : 'crosshair';
  });
  window.addEventListener('mouseup', () => { if (drag) { drag = null; cv.style.cursor = 'crosshair'; resyncSchedule(); } });
  cv.addEventListener('mouseleave', () => { if (!drag && hoverFil !== -1) { hoverFil = -1; sync(); } });
}

// Collimator coverage = how many filaments the collimator covers (geometry).
// Kept odd so the window centers on a filament. Re-derives scan + geometry.
function setCoverage(n) {
  half = Math.round((Math.max(1, Math.min(N - 1, n | 0)) - 1) / 2); // nearest odd
  CT.COVERAGE = 2 * half + 1;
  winHalfDeg = half * STEP;
  $('covInput').value = CT.COVERAGE;
  $('windowSlider').max = CT.COVERAGE - 1;
  rebuildSchedule();
}

// Plan mode: disable/enable a filament. Dead filaments are omitted from the
// emission schedule (and so from the heating plan) — a known projection gap.
async function detectPresent() {
  setStatus('Enabling isolation power & scanning board presence (boards → Sleep)…');
  try {
    const j = await (await fetch('/api/present-filaments')).json();
    const present = new Set(j.present || []);
    if (!present.size) { setStatus('No present boards detected — check the controller connection / I²C (nothing changed).'); return; }
    // Full sync: the scan is authoritative — present → live, absent → dead. This
    // links the detected hardware to the plan (✕ marks) and the schedule.
    let alive = 0, dead = 0;
    for (let i = 0; i < N; i++) {
      const shouldDie = !present.has(fidOfRing(i)) || !!filaments[i].hwDead;   // present = FIDs   // backend-dead stays dead
      if (filaments[i].dead !== shouldDie) {
        filaments[i].dead = shouldDie;
        if (shouldDie) { filaments[i].state = STATE.STOP; filaments[i].mAs = 0; }
      }
      filaments[i].dead ? dead++ : alive++;
    }
    rebuildSchedule();   // → gotoSeq → sync redraws the plan (✕); schedule excludes dead
    setStatus(`Detected ${present.size} present board(s) → ${alive} live / ${dead} dead. Plan + schedule updated. (Manually disable any present-but-bad board.)`);
  } catch (e) { setStatus('Detect present failed: ' + e); }
}

// The backend's dead mask (/api/dead-fids, FID = this ring's filament index)
// is the one that is ENFORCED -- the backend refuses to power those. The plan's
// own `dead` (absent board, or a user omitting a filament) is plan-only. Keep
// both visible and distinct: hwDead is drawn as a red ✕, plan-dead as grey.
let backendDeadOk = false;
async function syncBackendDead() {
  let j;
  try { j = await (await fetch('/api/dead-fids')).json(); } catch (e) { noteFailure('app: syncBackendDead', e); return; }
  if (!j || !j.ok || !j.dead) return;
  backendDeadOk = true;
  let changed = false;
  for (let i = 0; i < N; i++) {
    const f = filaments[i], e = j.dead[String(fidOfRing(i))];
    f.hwDead = !!e;
    f.hwDeadReason = e ? (e.reason || '') : '';
    if (f.hwDead && !f.dead) { f.dead = true; f.deadFromBackend = true; f.state = STATE.STOP; f.mAs = 0; changed = true; }
    else if (!f.hwDead && f.deadFromBackend) { f.dead = false; f.deadFromBackend = false; changed = true; }
  }
  if (changed) { refreshFilList(); rebuildSchedule(); } else sync();
}
ctState.syncBackendDead = syncBackendDead;   // the Filaments card, after a change
function refuseHwDead(i) {
  const f = filaments[i];
  if (!f.hwDead) return false;
  setStatus(`Filament ${i} is marked DEAD in the backend${f.hwDeadReason ? ` (${f.hwDeadReason})` : ''} — `
    + 'it cannot be enabled here. Clear it from the dead-filament list first.');
  return true;
}

// "Update available on GitHub" badge. The backend checks GitHub every few
// minutes (/api/version .update); applying it is a backend restart, which
// /api/restart refuses during a run or while someone else holds the lease.
let updateRunning = null;   // commit the backend runs, to spot the restarted one
let lastUpdateProblem = null;   // shown in the status bar once per new failure

// ---- constants (second half) ----
import {
  SHV_NO_FILAMENT, MUX_CHANNELS, MUX_POSITIONS_PER_CHANNEL, CHANNEL_MASK_ALL,
  SHV_REJECT_TPS_FAULT, SHV_REJECT_ISO_OFF, SHV_REJECT_NOT_READY, SHV_REJECT_STATE_CONFLICT,
} from './ct/constants.js';
/** Radix for hex formatting of masks and CRCs. source: JavaScript toString. unit: radix */
const RADIX_HEX = 16;
/** Max polls while waiting for the restarted backend to answer. source: design choice. unit: polls */
const UPDATE_WAIT_MAX_POLLS = 90;
/** Interval between polls while waiting for the restarted backend. source: design choice. unit: ms */
const UPDATE_WAIT_POLL_MS = 2000;
/** Max polls while waiting for an RP2350 reset to finish. source: design choice. unit: polls */
const RP2350_RESET_WAIT_MAX_POLLS = 90;
/** Interval between polls while waiting for an RP2350 reset. source: design choice. unit: ms */
const RP2350_RESET_WAIT_POLL_MS = 2000;
/** Filament context-menu width used before it has been laid out. source: design choice. unit: px */
const FIL_MENU_FALLBACK_W_PX = 140;
/** Filament context-menu height used before it has been laid out. source: design choice. unit: px */
const FIL_MENU_FALLBACK_H_PX = 100;
/** Debounce before the schedule is rebuilt after an edit. source: design choice. unit: ms */
const REBUILD_DEBOUNCE_MS = 250;
/** Lower bound of the firmware inter-pulse timeout sent on arm. source: design choice. unit: ms */
const HW_MIN_INTER_PULSE_MS = 3000;
/** Lower bound of the firmware max-on time sent on arm. source: design choice. unit: ms */
const HW_MIN_MAX_ON_MS = 40;
/** Lower bound of the firmware total-run timeout sent on arm. source: design choice. unit: ms */
const HW_MIN_TOTAL_MS = 60000;
/** Download-progress poll interval. source: design choice. unit: ms */
const DOWNLOAD_PROGRESS_POLL_MS = 400;
/** Max failed filament indices listed per controller in the message. source: design choice. unit: entries */
const FAILED_LIST_MAX = 6;
/** Max faulted slots listed per controller in the message. source: design choice. unit: entries */
const FAULT_SLOTS_LIST_MAX = 12;
/** Floor of the active-current estimate used when no filament sets one. source: design choice (typical active heating). unit: A */
const ACTIVE_CURRENT_FLOOR_A = 2.9;
/** Delay before the first run-monitor poll. source: design choice. unit: ms */
const RUN_MONITOR_FIRST_TICK_MS = 100;
/** Run-monitor poll interval while a scan playhead is interpolated. source: design choice. unit: ms */
const RUN_MONITOR_INTERP_TICK_MS = 200;
/** Run-monitor poll interval otherwise. source: design choice. unit: ms */
const RUN_MONITOR_TICK_MS = 500;
/** No RP2350 heartbeat for this long means dead/hung. source: design choice. unit: ms */
const HEARTBEAT_STALE_MS = 6000;
/** Min poll spacing for a pulse-rate estimate to be trusted. source: design choice. unit: ms */
const RATE_MIN_DT_MS = 50;
/** Min rotation time accepted in the heating-schedule input. source: design choice. unit: ms */
const MIN_ROTATION_MS = 500;
/** Active-filament count used when the input is not a number. source: design choice. unit: filaments */
const ACTIVE_COUNT_FALLBACK = 40;
/** Poll interval for the backend dead-filament list. source: design choice. unit: ms */
const BACKEND_DEAD_POLL_MS = 10000;
/** Poll interval for the update badge. source: design choice. unit: ms */
const UPDATE_STATUS_POLL_MS = 60000;
/** Delay at load before probing for an already-running firmware. source: design choice. unit: ms */
const RUN_STATUS_PROBE_DELAY_MS = 2500;

async function pollUpdateStatus() {
  let j;
  try { j = await (await fetch('/api/version')).json(); } catch (e) { noteFailure('app: pollUpdateStatus', e); return; }
  const u = (j && j.update) || {};
  updateRunning = j && j.commit;
  const b = $('updateBadge');
  if (!b || b.disabled) return;
  // A failed update is shown even when nothing newer is waiting: the backend
  // may be running code that cannot work here (e.g. a missing package).
  b.hidden = !u.available && !u.problem;
  b.classList.toggle('failed', !!u.problem);
  if (b.hidden) return;
  b.textContent = u.problem ? `Update FAILED — ${u.current || '?'} still running` : `Update available: ${u.latest}`;
  b.title = u.problem
    ? `${u.problem}\n\nFix that (the message says how), then click to restart and try again.`
    : `GitHub has ${u.latest}; this backend runs ${u.current || 'an unknown version'}`
      + ` (checked ${u.checked_at || '?'}). Click to restart the backend and update — `
      + 'refused while a schedule is armed/running or another client holds the lease.';
  if (u.problem && u.problem !== lastUpdateProblem) setStatus('Update failed: ' + u.problem);
  lastUpdateProblem = u.problem || null;
}
async function applyUpdate() {
  const b = $('updateBadge');
  if (!confirm(`${b.textContent}.\n\nRestart the backend now to update? Controller connections `
    + 'drop for a few seconds and are re-opened. Scripts reconnect on their own.')) return;
  b.disabled = true; b.textContent = 'Restarting…';
  const updateFrom = updateRunning;
  let j;
  try {
    j = await (await fetch('/api/restart', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client: 'gui' }) })).json();
  } catch (e) { j = { ok: false, error: String((e && e.message) || e) }; }
  if (!j.ok) {
    b.disabled = false;
    setStatus(`Update not applied — ${j.error || 'restart failed'}`);
    pollUpdateStatus();
    return;
  }
  setStatus('Backend restarting to update — the page reloads when it is back.');
  // Wait for the NEW process (the old one answers for a moment after
  // replying), then reload so the page runs the new GUI too: back = it was
  // seen down once, or it reports a different start time / commit.
  let sawDown = false;
  for (let k = 0; k < UPDATE_WAIT_MAX_POLLS; k++) {
    await new Promise((r) => setTimeout(r, UPDATE_WAIT_POLL_MS));
    try {
      const v = await (await fetch('/api/version', { cache: 'no-store' })).json();
      if (sawDown || (v && v.commit && v.commit !== updateFrom)) { location.reload(); return; }
    } catch (e) { noteFailure('app: applyUpdate', e); sawDown = true; }
  }
  b.disabled = false; setStatus('Backend did not come back within 3 min — check its window/log.');
}

// "Check for updates": ask GitHub now instead of waiting for the backend's
// next periodic check. A newer version shows the update badge as usual.
async function checkUpdateNow() {
  const b = $('updateCheckBtn');
  b.disabled = true; b.textContent = 'Checking…';
  let j;
  try {
    j = await (await fetch('/api/update-check', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client: 'gui' }) })).json();
  } catch (e) { j = { ok: false, update: { error: String((e && e.message) || e) } }; }
  b.disabled = false; b.textContent = 'Check for updates';
  const u = (j && j.update) || {};
  if (u.error && !u.latest) {
    setStatus(`Update check failed: ${u.error}`);
  } else if (u.dev_copy) {
    setStatus('Update check: this backend runs the development copy -- nothing to compare with GitHub.');
  } else if (u.available) {
    const wait = !u.auto ? ' Auto-update is off on this backend --'
      : (j.busy || []).length ? ` It is applied automatically once the rig is quiet (now: ${j.busy.join('; ')}),`
      : ' The rig is quiet: it is applied automatically within ~20 s,';
    setStatus(`Update available: ${u.latest} (running ${u.current || '?'}).${wait} or click the badge to restart now.`);
  } else {
    setStatus(`Up to date: running ${u.current || j.commit || '?'}, GitHub has ${u.latest || '?'} (checked ${u.checked_at || 'now'}).`
      + (u.error ? ` Last check error: ${u.error}` : ''));
  }
  pollUpdateStatus();
}

function toggleDead(i) {
  if (filaments[i].dead && refuseHwDead(i)) return;
  filaments[i].dead = !filaments[i].dead;
  if (filaments[i].dead) { filaments[i].state = STATE.STOP; filaments[i].mAs = 0; }
  rebuildSchedule();
  setStatus(`Filament ${i} ${filaments[i].dead ? 'disabled (dead) — omitted from the schedule' : 'enabled'}.`);
}

// Quick scan-subset: mark every nth non-dead filament as noHv=false, rest noHv=true.
// n=0 or n>=N clears all noHv flags (= full scan).
function applyScanSubset(n) {
  if (!n || n >= N) {
    for (const f of filaments) f.noHv = false;
    setStatus('Scan subset cleared — all filaments in emission schedule.');
  } else {
    const step = Math.max(1, Math.round(N / n));
    for (let i = 0; i < N; i++) {
      if (filaments[i].dead) continue;
      filaments[i].noHv = (i % step !== 0);
    }
    const active = filaments.filter((f) => !f.dead && !f.noHv).length;
    setStatus(`Scan subset: ${active} filaments will fire (every ${step} positions). Others heat-only.`);
  }
  refreshFilList(); rebuildSchedule();
}

// ---- filament right-click context menu (plan mode) --------------------------
let filMenuTarget = -1;
function setFilState(i, dead, noHv, noHeat) {
  const f = filaments[i];
  if (!dead && refuseHwDead(i)) { hideFilMenu(); return; }
  f.dead = dead; f.noHv = noHv; f.noHeat = noHeat;
  if (dead) { f.state = STATE.STOP; f.mAs = 0; }
  hideFilMenu(); refreshFilList(); rebuildSchedule();
  const label = dead ? 'disabled' : noHv ? 'heat-only (no HV)' : noHeat ? 'fires cold (no heat)' : 'enabled';
  setStatus(`Filament ${i} → ${label}.`);
}
function showFilMenu(clientX, clientY, fil) {
  filMenuTarget = fil;
  $('filMenuIdx').textContent = fil;
  const m = $('filMenu'); m.hidden = false;
  const w = m.offsetWidth || FIL_MENU_FALLBACK_W_PX, h = m.offsetHeight || FIL_MENU_FALLBACK_H_PX;
  m.style.left = Math.max(4, Math.min(clientX, window.innerWidth - w - 4)) + 'px';
  m.style.top  = Math.max(4, Math.min(clientY, window.innerHeight - h - 4)) + 'px';
}
function hideFilMenu() { $('filMenu').hidden = true; filMenuTarget = -1; }

function resetGantry() {
  state.gantryAngle = 0;
  state.gantryIndex = state.filamentDir > 0 ? 0 : 2 * state.gantrySteps;
  state.sweepDir = state.filamentDir;
  $('gantrySlider').value = '0.00';
  rebuildSchedule();
}

// ---- wiring -----------------------------------------------------------------
// ---- per-filament settings list (collapsed, lazy-built) ---------------------
let rebuildTimer = null;
function scheduleRebuildDebounced() {
  if (rebuildTimer) clearTimeout(rebuildTimer);
  rebuildTimer = setTimeout(() => { rebuildTimer = null; rebuildSchedule(); }, REBUILD_DEBOUNCE_MS);
}
function buildFilList() {
  const el = $('filList');
  if (el.dataset.built) return;
  el.dataset.built = '1';
  const frag = document.createDocumentFragment();
  for (let i = 0; i < N; i++) {
    const f = filaments[i];
    const row = document.createElement('div');
    row.className = 'fil-row';
    row.innerHTML = `<span>${i}</span>` +
      `<input data-i="${i}" data-k="pulses" type="number" min="1" value="${f.pulses}">` +
      `<input data-i="${i}" data-k="durationUs" type="number" min="1" value="${f.durationUs}">` +
      `<input data-i="${i}" data-k="idleA" type="number" min="0" step="0.1" value="${f.idleA}">` +
      `<input data-i="${i}" data-k="activeA" type="number" min="0" step="0.1" value="${f.activeA}">` +
      `<input data-i="${i}" data-k="noHv" type="checkbox" title="Heat only — no HV pulse" ${f.noHv ? 'checked' : ''}>` +
      `<input data-i="${i}" data-k="noHeat" type="checkbox" title="Fire cold — no heating deltas" ${f.noHeat ? 'checked' : ''}>`;
    frag.appendChild(row);
  }
  el.appendChild(frag);
  el.addEventListener('input', (e) => {
    const inp = e.target;
    if (inp.tagName !== 'INPUT') return;
    const i = +inp.dataset.i, k = inp.dataset.k;
    const boolK = (k === 'noHv' || k === 'noHeat');
    const intK  = (k === 'pulses' || k === 'durationUs');
    filaments[i][k] = boolK ? inp.checked : intK ? Math.max(1, parseInt(inp.value, DECIMAL_RADIX) || 1) : Math.max(0, parseFloat(inp.value) || 0);
    scheduleRebuildDebounced();
  });
}
function refreshFilList() {
  const el = $('filList');
  if (!el.dataset.built) return;
  el.querySelectorAll('input').forEach((inp) => {
    const v = filaments[+inp.dataset.i][inp.dataset.k];
    if (inp.type === 'checkbox') inp.checked = !!v; else inp.value = v;
  });
}

// Rig defaults come from the backend (ct/defaults.py via GET /api/defaults);
// the GUI carries no numbers of its own for them.
let rigDefaults = null;
async function loadRigDefaults() {
  // Backend unreachable: null -- idleA stays unset and Idle all refuses.
  rigDefaults = await fetchRigDefaults();
  if (rigDefaults) {
    const idleA = rigDefaults.idle_ma / MA_PER_A;
    $('hsIdleA').value = idleA;
    for (const f of filaments) if (f.idleA == null) f.idleA = idleA;
  }
  return rigDefaults;
}

/** localStorage key of the host-side per-filament plan (pulses / duration / currents). source: design choice. unit: key */
const FIL_STORE = 'ct_fil_settings';
/**
 * localStorage key of the IDLE default in force when the settings were saved: a
 * saved value equal to it was the default, not a choice, and follows a later
 * default change. source: design choice. unit: key
 */
const FIL_STORE_DEFAULT = 'ct_fil_settings_default_idle_ma';
function saveFilSettings() {
  const data = filaments.map((f) => ({ pulses: f.pulses, durationUs: f.durationUs, idleA: f.idleA, activeA: f.activeA, noHv: f.noHv, noHeat: f.noHeat }));
  try {
    localStorage.setItem(FIL_STORE, JSON.stringify(data));
    if (rigDefaults) localStorage.setItem(FIL_STORE_DEFAULT, String(rigDefaults.idle_ma));
    $('schStatus').textContent = 'Saved per-filament settings to host.';
  }
  catch (e) { $('schStatus').textContent = 'Save failed: ' + e; }
}
function loadFilSettings(quiet) {
  let data;
  try { data = JSON.parse(localStorage.getItem(FIL_STORE) || 'null'); } catch (e) { noteFailure('app: loadFilSettings', e); data = null; }
  if (!data) { if (!quiet) $('schStatus').textContent = 'No saved settings on host.'; return false; }
  data.forEach((d, i) => { if (filaments[i]) Object.assign(filaments[i], d); });
  if (rigDefaults) {
    // Saved before the default changed: move the values that WERE the default.
    let saved = null;
    try { saved = localStorage.getItem(FIL_STORE_DEFAULT); } catch (e) { noteFailure('app: loadFilSettings', e); /* storage off */ }
    const was = saved != null ? [Number(saved)] : (rigDefaults.retired_idle_ma || []);
    const now = rigDefaults.idle_ma;
    let moved = 0;
    for (const f of filaments) {
      const ma = f.idleA == null ? null : Math.round(f.idleA * MA_PER_A);
      if (ma == null || (ma !== now && was.includes(ma))) { f.idleA = now / MA_PER_A; moved++; }
    }
    try { localStorage.setItem(FIL_STORE_DEFAULT, String(now)); } catch (e) { noteFailure('app: loadFilSettings', e); /* storage off */ }
    if (moved && !quiet) $('schStatus').textContent = `Loaded; ${moved} filament(s) moved to the IDLE default ${now} mA.`;
  }
  refreshFilList(); rebuildSchedule();
  if (!quiet) $('schStatus').textContent = 'Loaded per-filament settings from host.';
  return true;
}

async function uploadSchedule() {
  const st = $('schStatus');
  st.textContent = `Uploading ${schedule.length} rows…`;
  try {
    const rows = schedule.map((r) => ({
      seq: r.seq, filament: r.filament, pulses: r.pulses, duration: r.duration,
      idleA: filaments[r.filament].idleA, activeA: filaments[r.filament].activeA,
    }));
    // bound schedule: emission rows + derived heating deltas (promote/demote)
    const heating = heatingPlan ? heatingPlan.deltas.map((d) => ({ seq: d.seq, filament: d.filament, state: d.state, arg: d.arg })) : [];
    const v = heatingPlan && heatingPlan.validation;
    if (v && !v.ok && !confirm('Settle time is NOT satisfied for this schedule. Upload anyway?')) { st.textContent = 'Upload cancelled (settle not satisfied).'; return; }
    const res = await fetch('/api/schedule', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rows, heating, settle: { tSettleMs: HEATING_SCHEDULE.tSettleMs, leadBursts: heatingPlan && heatingPlan.leadBursts } }),
    });
    const j = await res.json();
    st.textContent = j.ok ? `Staged ${j.rows} emission + ${heating.length} heating deltas.` : `Upload failed: ${j.error || '?'}`;
  } catch (e) {
    st.textContent = 'Upload failed: ' + e;
  }
}

// ---- real-hardware bound schedule: download / arm / trigger / monitor -------
// html:true — status lines here are built from internally generated HTML
// fragments (`<br>`-joined per-controller results, `<b>` emphasis).
const hwMsg = (m) => setMsg('hwRunStatus', m, { html: true });

// ---- guided run-sequence gating --------------------------------------------
// Each step unlocks the next; later actions stay disabled until prerequisites
// pass. Hard gates use only state app.js fully owns — schedule (scanReady),
// operator ack (hwChecked), and RUN_STATE (download/verify/prep/arm) — so they
// can't be wrong. Connection is a live indicator chip fed by controllers.js.
/** Hard-gate flags of the run flow (check / download / verify / prep / arm / override). source: design choice. unit: flags */
const RUN_STATE = { hwChecked: false, downloaded: false, verified: false, prepActive: false, armed: false, override: false };
const scanReady = () => schedule.length > 0;
const settleOk = () => !!(heatingPlan && heatingPlan.validation && heatingPlan.validation.ok);
const hwConnected = () => { const c = ctState.connected || {}; return !!(c[1] || c[2]); };
function setGate(id, ok, text) {
  const e = $(id); if (!e) return;
  e.classList.toggle('ok', !!ok);
  if (text != null && e.childNodes[0]) e.childNodes[0].nodeValue = text;
}
function enableBtn(id, on) { const e = $(id); if (e) e.disabled = !on; }
function lockStep(id, locked) { const e = $(id); if (e) e.classList.toggle('locked', !!locked); }
function refreshRunGate() {
  const conn = hwConnected();
  setGate('hwGateConn', conn, conn ? '① Connected ' : '① Connect ');
  setGate('hwGateHw', RUN_STATE.hwChecked, RUN_STATE.hwChecked ? '② Hardware OK ' : '② Hardware ');
  setGate('hwGateSched', scanReady(), scanReady() ? `③ Schedule ${schedule.length}${settleOk() ? '' : ' ⚠'} ` : '③ Schedule ');
  // Verify is the gate for Arm, NOT Download. The schedule may already be in the
  // firmware from a prior session — verify it matches the plan, then arm. Download
  // is only needed when Verify fails (or you changed the plan, which clears
  // `verified` via invalidateRun). Prep is power-states only — independent of both.
  // Override unlocks every step regardless of order (testing / bring-up). It only
  // relaxes the GUI gate — the firmware still enforces its own arm safety.
  const ovr = !!RUN_STATE.override;
  // `conn` (hwConnected) already computed above for the gate chips — reuse it:
  // no bridge => nothing to download/verify/prep/arm.
  const canDownload = ovr || (conn && scanReady());
  const canVerify = ovr || (conn && scanReady());
  const canPrep = ovr || (conn && scanReady());
  const canArm = ovr || (conn && RUN_STATE.verified && RUN_STATE.hwChecked && scanReady());
  enableBtn('hwDownloadBtn', canDownload);
  enableBtn('hwVerifyBtn', canVerify);
  ['hwPrepStop', 'hwPrepSleep', 'hwPrepStandby', 'hwPrepIdle', 'hwPrepActive'].forEach((id) => enableBtn(id, canPrep));
  enableBtn('hwArmBtn', canArm && !RUN_STATE.armed);
  // Disarm is an abort/quit — always available when connected, even after a
  // rejected arm or an out-of-band armed state, so there's always a way out.
  enableBtn('hwDisarmBtn', hwConnected());
  enableBtn('hwTrigBtn', ovr || RUN_STATE.armed);
  enableBtn('hwSimBtn', ovr || RUN_STATE.armed);   // Simulate Scan: same gate as manual trigger
  lockStep('hwStepDownload', !canDownload);
  lockStep('hwStepPrep', !canPrep);
  lockStep('hwStepArm', !(canArm || RUN_STATE.armed));
  lockStep('hwStepTrig', !(ovr || RUN_STATE.armed));
  // baseline arm-state badge (pollRunStatus refines it to Running/Complete/Fault)
  if (!RUN_STATE.armed) setArmState('idle', 'idle');
  else if ($('hwArmState') && /idle/.test($('hwArmState').className)) setArmState('● armed', 'armed');
}
function setArmState(label, cls) {
  const e = $('hwArmState'); if (!e) return;
  e.textContent = label;
  e.className = 'hw-armstate ' + cls;
}
ctState.refreshRunGate = refreshRunGate;
// A changed/rebuilt schedule (or lost connection) invalidates a prior download.
function invalidateRun() { RUN_STATE.downloaded = RUN_STATE.verified = RUN_STATE.prepActive = RUN_STATE.armed = false; refreshRunGate(); }
// Called by controllers.js on a connected->disconnected transition: a reboot can
// clear the firmware schedule table, so also drop the hardware-check + arm gate so
// the operator must re-verify (or Override) before arming again.
ctState.invalidateRun = () => { RUN_STATE.hwChecked = false; invalidateRun(); };

// Translate the GUI's bound schedule into the host plan (logical filament 0-95;
// the backend maps to global 0-127 + per-controller split).
function buildPlan() {
  // The schedule is in RING positions; the hardware takes physical filaments
  // (FID) -- through the backend's order, the one mapping there is. Not read
  // yet: refuse, never send ring positions as FIDs (10-08: heated 60, fired 61).
  if (!orderKnown()) throw new Error('the filament order has not been read from the backend yet -- nothing sent; try again in a few seconds');
  const emission = schedule.map((r) => ({
    filament: fidOfRing(r.filament), numPulses: r.burstLen, widthUs: Math.round(r.duration),
  }));
  const heating = (heatingPlan ? heatingPlan.deltas : []).map((d) => ({
    filament: fidOfRing(d.filament), triggerIndex: d.seq, state: d.state, milliamps: d.arg,
  }));
  const currents = {};
  filaments.forEach((f, i) => {
    if (f.dead || f.noHeat) return;
    currents[fidOfRing(i)] = { idle_mA: Math.round(f.idleA * MA_PER_A), active_mA: Math.round(f.activeA * MA_PER_A) };
  });
  // Derive the firmware config from the actual schedule instead of hardcoding:
  //  - maxOnMs MUST exceed the widest pulse or arm() rejects WidthTooLarge.
  //  - interPulseMs / totalMs scale with the rotation so a long/slow scan doesn't
  //    trip InterPulseTimeout / TotalTimeout mid-run.
  //  - triggerEdge 0 = rising; match this to the target's Sync I/O 'Ext edge'.
  const maxWidthUs = emission.reduce((m, e) => Math.max(m, e.widthUs), 0);
  const rotationMs = HEATING_SCHEDULE.rotationMs || 0;
  const repeats = Math.max(1, parseInt(($('hwRepeats') || {}).value, DECIMAL_RADIX) || 1);
  const pulses = totalTriggers || emission.reduce((s, e) => s + e.numPulses, 0) || 1;
  const pulseMs = rotationMs ? rotationMs / pulses : 0;
  const config = {
    interPulseMs: Math.max(HW_MIN_INTER_PULSE_MS, Math.ceil(pulseMs * 4)),
    maxOnMs: Math.max(HW_MIN_MAX_ON_MS, Math.ceil(maxWidthUs / US_PER_MS) + 1),
    totalMs: Math.max(HW_MIN_TOTAL_MS, Math.ceil(rotationMs * repeats * 2)),
    triggerEdge: 0,
  };
  return { emission, heating, currents, config };
}

// A heated filament with no IDLE current would go out as IDLE 0 mA.
function idleUnknown() {
  return filaments.some((f) => !f.dead && !f.noHeat && f.idleA == null);
}
async function hwDownload() {
  if (!schedule.length) { hwMsg('No schedule to download — build one first.'); return; }
  if (idleUnknown()) { hwMsg('IDLE current unknown: /api/defaults could not be read -- set "idle A" first. Nothing downloaded.'); return; }
  const v = heatingPlan && heatingPlan.validation;
  if (v && !v.ok && !confirm('Settle time is NOT satisfied. Download anyway?')) { hwMsg('Download cancelled.'); return; }
  hwMsg(`Downloading ${schedule.length} emission + ${heatRows.length} heating…`);
  // /api/download blocks for the whole transfer, so poll a live progress endpoint
  // (separate request, runs concurrently) to show phase + frames done while it runs.
  let progDone = false;   // guards against a late poll overwriting the final result
  let progTimer = setInterval(async () => {
    if (progDone) return;
    try {
      const p = await (await fetch('/api/download-progress')).json();
      if (progDone) return;   // re-check: the download may have finished mid-fetch
      const parts = Object.entries(p.controllers || {})
        .map(([k, s]) => `P${k} ${s.phase} ${s.done}/${s.total}`);
      if (parts.length) hwMsg(`Downloading… ${parts.join(' · ')}`);
    } catch (e) { noteFailure('app: hwDownload', e); /* keep the bar alive */ }
  }, DOWNLOAD_PROGRESS_POLL_MS);

  try {
    // ~108 frames per controller must land back-to-back — hold the write lease
    // so another program on the shared API can't interleave a write mid-transfer.
    const j = await lock.hold('schedule download',
      () => postJSON('/api/download', { plan: buildPlan() }));
    progDone = true; clearInterval(progTimer); progTimer = null;
    if (!j.ok && j.error) { hwMsg(`Download failed: ${j.error}`); return; }
    const s = (ms) => ((ms || 0) / MS_PER_S).toFixed(1) + 's';
    const parts = (j.results || []).map((r) => {
      const t = r.timing || {};
      const perf = (t.total && r.frames) ? ` · ${Math.round(t.total / r.frames)} ms/frame` : '';
      const cacheInfo = r.curCached > 0 ? ` · ${r.curCached} cur cached` : '';
      const failInfo = r.fails ? ` · ${r.fails} failed: ${(r.failLabels || []).join(', ') || '?'}` : '';
      const breakdown = t.total != null
        ? `<br>&nbsp;&nbsp;<span class="hint">${r.frames} frames in ${s(t.total)}${perf}${cacheInfo}${failInfo}</span>`
        : '';
      return `P${r.controller + 1}: ${r.ok ? '✓' : '✗'} ${r.emit} emit / ${r.heat} heat${breakdown}`;
    });
    hwMsg(`${j.ok ? '✓ Downloaded' : '✗ Partial'} — ${parts.join('<br>')}`);
    RUN_STATE.downloaded = !!j.ok; RUN_STATE.verified = false; RUN_STATE.armed = false; refreshRunGate();
  } catch (e) { hwMsg('Download failed: ' + e); }
  finally { progDone = true; if (progTimer) clearInterval(progTimer); }
}

// Read the schedule back out of firmware (ShvGetTableInfo 0x74 + ShvHeatGetInfo
// 0x7E per controller) and compare entry counts to the loaded plan — this is the
// answer to "did the download actually land in firmware?".
async function hwVerify() {
  if (!schedule.length) { hwMsg('No plan loaded to verify against — build & download one first.'); return; }
  hwMsg('Verifying firmware tables…');
  try {
    const j = await postJSON('/api/verify-schedule', { plan: buildPlan() });
    if (!j.ok && j.error) { hwMsg(`Verify failed: ${j.error}`); return; }
    const parts = Object.entries(j.results || {}).map(([k, r]) =>
      r.error ? `P${k}: ${r.error}`
        : `P${k}: ${r.match ? '✓' : '✗'} emit ${r.emit}/${r.emitExpected} · heat ${r.heat}/${r.heatExpected}`
          + (r.crc != null ? ` · crc 0x${(r.crc >>> 0).toString(RADIX_HEX).toUpperCase()}` : ''));
    hwMsg(`${j.ok ? '✓ Firmware matches plan' : '✗ Mismatch — re-download'} — ${parts.join(' · ')}`);
    RUN_STATE.verified = !!j.ok; refreshRunGate();
  } catch (e) { hwMsg('Verify failed: ' + e); }
}

async function hwArm() {
  const repeats = Math.max(1, parseInt($('hwRepeats').value, DECIMAL_RADIX) || 1);
  if (idleUnknown()) { hwMsg('IDLE current unknown: /api/defaults could not be read -- set "idle A" first. Not armed.'); return; }
  if (!RUN_STATE.override && !RUN_STATE.prepActive && !confirm('Pre-heat (Active first batch) has not been run — the lead filaments may fire cold. Arm anyway?')) return;
  // The firmware arm gate requires every participating filament at PowerState
  // >= Sleep (isolated-12V on); a board left in Stop => IsoOff. So bring the
  // schedule's filaments UP to Idle here first — but NEVER demote the ones already
  // pre-heated ACTIVE by "Active first batch" (the cold-start band). Those already
  // satisfy the gate (iso on); idling them here was the bug that dropped the
  // just-warmed lead filaments back to Idle on Arm.
  const firstBatch = new Set(firstBatchFilaments() || []);
  const parts0 = [...new Set(schedule.map((r) => r.filament)
    .filter((f) => f != null && f !== SHV_NO_FILAMENT && !firstBatch.has(f)))];
  if (parts0.length) {
    hwMsg(`Idling ${parts0.length} participating filament(s) (arm prerequisite; keeping ${firstBatch.size} pre-heated Active)…`);
    try {
      // Pass the per-filament idleA setpoints so arm-prerequisite idling lands on
      // the plan's currents (the backend applies currents[idx] only to `filaments`).
      const jp = await postJSON('/api/filament-prep', { state: STATE.IDLE, filaments: prepFids(parts0), currents: prepCurrents('idleA') });
      if (!jp.ok) hwMsg(`⚠ Idle prep partial (applied ${jp.applied || 0}/${parts0.length}) — arming anyway…`);
    } catch (e) { hwMsg('Idle prep failed: ' + e + ' — aborting arm.'); return; }
  }
  // Re-send ShvSetConfig with the current rotation × repeats so totalMs is always
  // consistent with what is actually being armed — even if repeats changed since download.
  const armConfig = buildPlan().config;
  // Both must land on every CONNECTED controller, or the run would use the
  // previous run's totalMs / fault policy: their results used to be dropped.
  const conn = [1, 2].filter((c) => (ctState.connected || {})[c]);
  const faultBoard    = $('hwFaultContBoard')    && $('hwFaultContBoard').checked    ? 1 : 0;
  const faultMismatch = $('hwFaultContMismatch') && $('hwFaultContMismatch').checked ? 1 : 0;
  for (const [what, body] of [['set_config', { op: 'set_config', ...armConfig }],
                              ['fault_policy', { op: 'fault_policy', board: faultBoard, mismatch: faultMismatch }]]) {
    const res = await Promise.all(conn.map((c) => postJSON('/api/shv', { controller: c, ...body })));
    const bad = conn.filter((c, k) => !(res[k] && res[k].ok));
    if (bad.length) {
      hwMsg(`✗ Not armed: ${what} failed on ${bad.map((c) => 'P' + c).join(', ')} -- `
        + bad.map((c) => res[conn.indexOf(c)].error || 'no reason given').join('; '));
      return;
    }
  }
  hwMsg('Arming…');
  try {
    const j = await postJSON('/api/arm', { repeats });
    const parts = Object.entries(j.results || {}).map(([k, r]) => `P${k}: ${r.ok ? 'armed' : (r.error || 'reject ' + (SHV_REJECT[r.reject] || r.reject))}`);
    RUN_STATE.armed = !!j.ok; refreshRunGate();
    if (j.ok) {
      hwMsg(`✓ Armed (×${repeats}) — ${parts.join(' · ')} — waiting for SyncIn.`);
      setViewMode('live'); startRunMonitor();   // watch the run: plot tracks the firing filament
    } else {
      // it's NOT armed/waiting — surface why, with a fix hint for the common rejects
      const reasons = Object.values(j.results || {}).map((r) => r.reject);
      const hint = reasons.includes(SHV_REJECT_ISO_OFF) ? ' — a participating filament is still in Stop (its isolated-12V is off). Run Prep → Idle first.'
        : reasons.includes(4) ? ' — TPS/HV supply is disabled; enable it.'
        : reasons.includes(3) ? ' — schedule table is empty; download first.'
        : reasons.includes(SHV_REJECT_TPS_FAULT) ? ' — TPS fault; clear it then retry.'
        : reasons.includes(SHV_REJECT_NOT_READY) ? ' — controller not ready.'
        : reasons.includes(SHV_REJECT_STATE_CONFLICT) ? ' — state conflict; Disarm then retry.' : '';
      hwMsg(`✗ Arm rejected — ${parts.join(' · ')}${hint}`);
    }
  } catch (e) { hwMsg('Arm failed: ' + e); }
}

async function hwDisarm() {
  try { await postJSON('/api/disarm', {}); hwMsg('Disarmed — participants → IDLE.'); }
  catch (e) { hwMsg('Disarm failed: ' + e); }
  RUN_STATE.armed = false; refreshRunGate();
  stopRunMonitor();
}

// Manual bench step: fire ONE SyncIn pulse (advance the armed schedule one trigger).
async function hwTrigger() {
  try {
    const j = await postJSON('/api/trigger', { count: 1 });
    hwMsg(`Fired ${j.fired}/1 SyncIn pulse${j.ok ? ' (stepped one trigger).' : ' — ' + ((j.last && j.last.message) || j.error || 'stalled')}`);
  } catch (e) { hwMsg('Step failed: ' + e); }
}

// The scan the simulation runs is fully DERIVED from the plan — nothing to enter:
//   triggers = the schedule's total pulse count (totalTriggers) × repeats
//   duration = the heating-plan rotation time (HEATING_SCHEDULE.rotationMs) × repeats
// (rotationMs is the same "rotation … ms" field that drives the heating layer, so
// the sim paces exactly like the real gantry.) Keeps step 7 in sync with the plan.
function scanSimParams() {
  const repeats = Math.max(1, parseInt($('hwRepeats').value, DECIMAL_RADIX) || 1);
  const triggers = Math.max(0, totalTriggers) * repeats;
  const durationS = (HEATING_SCHEDULE.rotationMs / MS_PER_S) * repeats;
  return { repeats, triggers, durationS };
}
function updateScanSummary() {
  const el = $('hwScanSummary'); if (!el) return;
  const { repeats, triggers, durationS } = scanSimParams();
  el.textContent = triggers
    ? `Full scan: ${triggers} triggers · ${durationS.toFixed(1)} s${repeats > 1 ? ` · ×${repeats}` : ''}`
    : 'Build a schedule first';
}

// Simulate the ENTIRE scan: auto-generate the full sync-pulse train, paced over the
// plan's real duration, in the backend (non-blocking). Fires P1 (the sync-chain
// head) — the RP2350 chain (P1 SyncOut -> P2 SyncIn) drives the other power. The CT
// geometry plot + run-status line track the schedule advancing (viewMode=live).
async function hwSimulateScan() {
  // A sim train fired at an un-armed schedule just clocks past an empty window —
  // require Arm (or Override) so the simulation actually exercises the run.
  if (!RUN_STATE.armed && !RUN_STATE.override) {
    hwMsg('Arm the schedule before simulating a scan (or enable Override).');
    return;
  }
  const { triggers, durationS } = scanSimParams();
  // Prefer the firmware's armed target (authoritative post-arm), fall back to the
  // plan-derived trigger count if the status read fails.
  let count = 0;
  try {
    const rs = await (await fetch('/api/run-status')).json();
    for (const c of Object.values(rs.controllers || {})) {
      const t = c.status && c.status.totalPulsesTarget;
      if (t) count = Math.max(count, t);
    }
  } catch (e) { noteFailure('app: hwSimulateScan', e); /* fall through to the plan-derived count */ }
  if (!count) count = triggers;
  if (!count) { hwMsg('No schedule to simulate — build & download one first.'); return; }
  // The scheduled filament set + a nominal active target, so the run recorder can
  // flag any filament that was scheduled to fire but never reached ACTIVE current.
  const expect = [...new Set(schedule.map((r) => fidOfRing(r.filament)))];   // FIDs, as telemetry
  const activeMa = Math.round(Math.max(...filaments.map((f) => f.activeA || 0), ACTIVE_CURRENT_FLOOR_A) * MA_PER_A);
  try {
    // No controller: the backend fires the current MASTER, the head of the
    // chain, which forwards to the other board. A fixed P1 stops being the
    // head the moment the master moves.
    const j = await postJSON('/api/sync/simulate', { count, duration_s: durationS, expect, active_mA: activeMa });
    if (!j.ok) { hwMsg('Simulate Scan failed: ' + (j.error || '?')); return; }
    hwMsg(`Simulating scan: ${count} triggers over ${durationS.toFixed(1)}s (fired at chain head P${j.controller}) — watch the CT plot & run status.`);
    setViewMode('live'); startRunMonitor();   // track the schedule advancing
  } catch (e) { hwMsg('Simulate Scan failed: ' + e); }
}

async function hwSimStopScan() {
  try { await postJSON('/api/sync/simulate-stop', {}); hwMsg('Scan simulation stopped.'); }
  catch (e) { hwMsg('Stop failed: ' + e); }
}

// ---- CT-scan prep ladder: batch PowerState across BOTH controllers ----------
// Stop → Sleep → Standby → Idle warms every filament up to the schedule's rest
// state; "Active first batch" then pre-heats the cold-start band so the lead
// filaments are already hot when the first trigger fires.
async function hwPrep(state, label, opts) {
  hwMsg(`⏳ ${label} — applying…`);   // explicit in-progress (present continuous)
  try {
    const j = await postJSON('/api/filament-prep', { state, ...(opts || {}) });
    if (!j.ok && j.error) { hwMsg(`✗ ${label} failed — ${j.error}`); return; }
    const parts = Object.entries(j.results || {}).map(([k, r]) => {
      const total = r.total != null ? r.total : (r.applied || 0) + (r.failed ? r.failed.length : 0);
      const nf = r.failed ? r.failed.length : 0;
      return `P${k}: ${r.applied || 0}/${total}` + (nf ? ` · ${nf} failed (${r.failed.slice(0, FAILED_LIST_MAX).join(',')})` : '');
    });
    hwMsg(`${j.ok ? '✓ done' : '⚠ partial'} — ${label}: ${parts.join(' · ')}`);
    if (j.ok && state === STATE.ACTIVE) { RUN_STATE.prepActive = true; refreshRunGate(); }
  } catch (e) { hwMsg(`✗ ${label} failed — ` + e); }
}
// per-filament CC current (mA) so Idle/Active land on the right setpoint.
// Keyed by FID: `filaments` is indexed by RING POSITION, the backend takes FIDs.
function prepCurrents(field) {
  const out = {};
  filaments.forEach((f, i) => { if (!f.dead && !f.noHeat) out[fidOfRing(i)] = Math.round(f[field] * MA_PER_A); });
  return out;
}
// Ring positions -> the FIDs /api/filament-prep takes. Sending ring positions
// as FIDs left out the board whose ring slot was dead (P1 CH5.5, FID 72, at
// ring 71, while ring 72 = FID 50 is dead) and powered the wrong boards
// whenever the filament order is not the identity (2026-10-28).
const prepFids = (rings) => rings.map(fidOfRing);
// Filaments that participate in heating: neither dead nor noHeat.
// Used to exclude disabled/emission-only filaments from prep commands.
function heatedFilaments() {
  const out = [];
  filaments.forEach((f, i) => { if (!f.dead && !f.noHeat) out.push(i); });
  return out;
}
// the schedule's cold-start band = filaments the heating plan has ACTIVE at trigger 0
function firstBatchFilaments() {
  if (!heatingPlan) return null;
  const fils = [];
  for (let f = 0; f < N; f++) if (isActiveAt(f, 0)) fils.push(f);
  return fils;
}

// Poll ShvGetStatus: totalPulsesDone → schedule playhead, firmware filament/state.
let runMonitorTimer = null;
/** Firmware simple-HV-schedule state code -> name. source: firmware ShvGetStatus state enum. unit: state code */
const SHV_STATE_NAME = { 0: 'Idle', 1: 'Armed', 2: 'Running', 3: 'Complete', 4: 'Fault' };
/** Firmware stop-reason code -> name (index = code). source: firmware ShvGetStatus stop-reason enum. unit: stop code */
const SHV_STOP_NAME  = ['None', 'Complete', 'Mismatch(HC165)', 'InterPulseTimeout', 'TotalTimeout', 'Fault(HW)', 'Disarmed'];
/** ShvArm reject code -> name (index = code). source: firmware ShvArm reject enum. unit: reject code */
const SHV_REJECT = ['None (armed)', 'IndexOutOfWindow', 'WidthTooLarge', 'EmptyTable', 'TpsDisabled', 'TpsFault', 'IsoOff', 'NotReady', 'StateConflict'];
// Scan interpolation: after each poll, rAF-drives the geometry playhead smoothly
// between polls using the measured pulses/ms rate. Only active during a live scan.
// The schedule row the run has reached after `pulses` global pulses (the
// pulse cursor wraps every rotation of totalTriggers); -1 before the first row.
function _scheduleRowAt(pulses) {
  const rotPos = totalTriggers > 0 ? ((pulses - 1) % totalTriggers) + 1 : pulses;
  let idx = -1;
  for (let i = 0; i < schedule.length; i++) { if (schedule[i].trigger <= rotPos) idx = i; else break; }
  return idx;
}
let _scanInterp = null; // { pulsesDone, pulsesTarget, pulsesPerMs, ts, raf }
function _scanInterpFrame() {
  if (!_scanInterp) return;
  const elapsed = performance.now() - _scanInterp.ts;
  const est = Math.min(_scanInterp.pulsesTarget, Math.round(_scanInterp.pulsesDone + elapsed * _scanInterp.pulsesPerMs));
  if (viewMode === 'live' && schedule.length && est > 0) {
    const idx = _scheduleRowAt(est);
    if (idx >= 0 && idx !== liveSeq) { liveSeq = idx; sync(); }
  }
  _scanInterp.raf = requestAnimationFrame(_scanInterpFrame);
}
function _stopScanInterp() {
  if (_scanInterp) { cancelAnimationFrame(_scanInterp.raf); _scanInterp = null; }
}

let _runMonitorGen = 0;
function startRunMonitor() {
  if (runMonitorTimer) return;
  runMonitorTimer = setTimeout(_runMonitorTick, RUN_MONITOR_FIRST_TICK_MS);
  pollRunStatus();
}
function stopRunMonitor() {
  if (runMonitorTimer) { clearTimeout(runMonitorTimer); runMonitorTimer = null; }
  _runMonitorGen++;   // invalidates any in-flight tick
  _stopScanInterp();
  ctState.scheduleRunning = false;   // power.js's fast board-poll can resume 10 Hz
}
function _runMonitorTick() {
  runMonitorTimer = null;
  const gen = _runMonitorGen;
  pollRunStatus().then(() => {
    if (_runMonitorGen !== gen) return; // stopRunMonitor called during poll
    runMonitorTimer = setTimeout(_runMonitorTick, _scanInterp ? RUN_MONITOR_INTERP_TICK_MS : RUN_MONITOR_TICK_MS);
  });
}

async function pollRunStatus() {
  let data;
  try { data = await (await fetch('/api/run-status')).json(); } catch (e) { noteFailure('app: pollRunStatus', e); return; }
  const ctrls = data.controllers || {};
  let cursor = null, anyRunning = false, fault = null, statePieces = [], firingFil = null;
  let anyArmed = false, anyComplete = false, anyDead = false;
  let doneMax = 0, targetMax = 0;   // for the scan progress bar
  const heartbeatStaleMs = HEARTBEAT_STALE_MS;   // no RP2350 heartbeat this long => dead/hung
  for (const [k, c] of Object.entries(ctrls)) {
    if (!c.connected) { anyDead = true; statePieces.push(`P${k}: ⚠ DISCONNECTED (bridge down)`); continue; }
    // Connected bridge but the RP2350 behind it is unresponsive: the status poll
    // errored, or the heartbeat has gone stale. Surface it — never skip silently.
    const stale = (c.rp_age_ms != null && c.rp_age_ms > heartbeatStaleMs);
    if (!c.status) {
      // The status poll itself FAILED -> genuinely unresponsive (bridge up, RP2350
      // not answering). A stale heartbeat ALONE does NOT mean dead: under heavy scan
      // load the 1 Hz heartbeat can lag while the poll still succeeds, so it must not
      // override a working poll (that would false-flag a running power mid-scan).
      anyDead = true;
      const age = c.rp_age_ms != null ? ` — heartbeat ${(c.rp_age_ms / MS_PER_S).toFixed(0)}s ago` : '';
      statePieces.push(`P${k}: ⚠ RP2350 UNRESPONSIVE${age}`);
      continue;
    }
    const s = c.status;
    doneMax = Math.max(doneMax, s.totalPulsesDone || 0);
    targetMax = Math.max(targetMax, s.totalPulsesTarget || 0);
    if (cursor == null) cursor = s.totalPulsesDone;
    if (s.state === 1) anyArmed = true;
    if (s.state === 2) anyRunning = true;
    if (s.state === 3) anyComplete = true;
    if (s.state === 4) fault = { ctrl: k, fil: s.faultFilament, reason: s.stopReason };
    // firmware-reported live firing filament (255 = none/idle)
    if (s.filamentIndex != null && s.filamentIndex !== SHV_NO_FILAMENT) firingFil = ringOfFid(s.filamentIndex);
    // Both numbers: the ring draws ring positions, the firmware reports FIDs.
    const fil = (s.filamentIndex == null || s.filamentIndex === SHV_NO_FILAMENT) ? '—'
      : `ring ${ringOfFid(s.filamentIndex)} (FID ${s.filamentIndex})`;
    // Poll succeeded => responsive. A stale heartbeat here is just a soft note.
    const hb = stale ? ' · ⚠hb-stale' : '';
    statePieces.push(`P${k}: ${SHV_STATE_NAME[s.state] || s.state} · firing fil ${fil} · pulse ${s.totalPulsesDone}/${s.totalPulsesTarget || '?'}${hb}`);
  }
  // A real hardware schedule is actually running -> power.js's board-matrix
  // poll backs off from 10 Hz (this run-status poll already covers progress).
  ctState.scheduleRunning = anyRunning;
  // ---- track the schedule playhead on the CT plot (live view) ----
  // Follow the pulse CURSOR (global pulses done) → the schedule row at that trigger.
  // This advances SEQUENTIALLY with the run; do NOT jump to a firing filament's first
  // schedule occurrence (that yanks the ring around whenever a filament repeats).
  if (viewMode === 'live' && schedule.length && doneMax > 0) {
    const idx = _scheduleRowAt(doneMax);
    if (idx >= 0) { gotoSeq(idx, false); updateTableActive(); }
  }
  // Start/update rAF interpolation while running so geometry moves smoothly between polls.
  if (anyRunning && targetMax > 0 && doneMax > 0) {
    const prevDone = _scanInterp ? _scanInterp.pulsesDone : 0;
    const prevTs   = _scanInterp ? _scanInterp.ts : performance.now();
    const dtMs = performance.now() - prevTs;
    const rate = dtMs > RATE_MIN_DT_MS ? (doneMax - prevDone) / dtMs : (_scanInterp ? _scanInterp.pulsesPerMs : 0);
    if (!_scanInterp) { _scanInterp = { pulsesDone: doneMax, pulsesTarget: targetMax, pulsesPerMs: rate, ts: performance.now(), raf: 0 }; requestAnimationFrame(_scanInterpFrame); }
    else { _scanInterp.pulsesDone = doneMax; _scanInterp.pulsesTarget = targetMax; _scanInterp.pulsesPerMs = rate; _scanInterp.ts = performance.now(); }
  } else { _stopScanInterp(); }
  // Sync the GUI's armed flag to FIRMWARE truth (survives a page reload): if the
  // firmware is armed/running/faulted, reflect it so the gate offers Disarm rather
  // than a re-Arm that would StateConflict, and Simulate stays enabled. Idle/Complete
  // release it so a fresh run can be armed.
  const fwArmed = anyArmed || anyRunning || !!fault;
  if (fwArmed !== RUN_STATE.armed) {
    RUN_STATE.armed = fwArmed;
    if (fwArmed) RUN_STATE.verified = true;   // firmware only arms a verified table
    refreshRunGate();
  }
  // arm-state badge (firmware-authoritative). A dead/unresponsive RP2350 is the
  // most critical state — surface it above run state so it can't be missed.
  if (anyDead) setArmState('✗ RP2350 unresponsive', 'fault');
  else if (fault) setArmState(`✗ fault ${fault.fil == null || fault.fil === SHV_NO_FILAMENT ? 'fil —' : `ring ${ringOfFid(fault.fil)} (FID ${fault.fil})`} · ${SHV_STOP_NAME[fault.reason] || fault.reason}`, 'fault');
  else if (anyRunning) setArmState('● running', 'running');
  else if (anyArmed) setArmState('● armed', 'armed');
  else if (anyComplete) setArmState('✓ complete', 'complete');
  else setArmState('idle', 'idle');
  const f = fault ? ` — ⚠ FAULT P${fault.ctrl} fil ${fault.fil} · ${SHV_STOP_NAME[fault.reason] || ('stop=' + fault.reason)}` : '';
  hwMsg(`${statePieces.join(' · ') || 'no controller'}${f}`);
  // live scan progress bar — firmware pulses done / target (0 while merely armed)
  const prog = $('hwProgress');
  if (prog) {
    const active = anyRunning || anyArmed || (anyComplete && !anyDead);
    prog.hidden = !active;
    if (active) {
      const pct = targetMax > 0 ? Math.min(PERCENT, Math.round((doneMax / targetMax) * PERCENT)) : 0;
      const fill = $('hwProgressFill');
      fill.style.width = pct + '%';
      fill.className = 'hw-progress-fill' + (fault ? ' fault' : (anyComplete && !anyRunning) ? ' done' : '');
      $('hwProgressLabel').textContent = (anyComplete && !anyRunning)
        ? `✓ complete · ${doneMax}/${targetMax} pulses`
        : `${pct}% · ${doneMax}/${targetMax || '?'} pulses`;
    }
  }
  // When the run ends (complete or fault), stop the SyncIn pulse generator so it
  // doesn't auto-start the next arm. Done for both paths — firmware stopped but the
  // ESP32 pulse task keeps running until explicitly told to stop.
  const runEnded = (anyComplete || fault) && !anyRunning && !anyArmed;
  if (runEnded) {
    fetch('/api/sync/simulate-stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
      .catch((e) => noteFailure('app: run status follow-up', e));
  }
  // Stop polling on clean Complete; for Fault keep the monitor alive so the badge
  // stays updated but poll at the slow rate (no interp).
  if (anyComplete && !anyRunning && !anyArmed && !fault && !anyDead) {
    stopRunMonitor();
    showRunReport();
  } else if (fault && !anyRunning) {
    stopRunMonitor();
  }
}

// After a run: fetch the power-state verification report and surface whether every
// filament that fired actually reached ACTIVE current (proof the scan wasn't blind).
// Also reads back ShvFaultPolicy (0x81) to show faulted slots from this run.
async function showRunReport() {
  // Read faulted slots from both controllers (only when "Continue on fault" was set,
  // so the firmware recorded them rather than stopping at the first fault).
  const faultContinue = ($('hwFaultContBoard') && $('hwFaultContBoard').checked) ||
                        ($('hwFaultContMismatch') && $('hwFaultContMismatch').checked);
  if (faultContinue) {
    try {
      // Query each connected controller for its faulted slots bitmask.
      const [fp1, fp2] = await Promise.all([
        postJSON('/api/shv', { controller: 1, op: 'fault_policy' }),
        postJSON('/api/shv', { controller: 2, op: 'fault_policy' }),
      ]);
      const faultLines = [];
      for (const [label, fp] of [['P1', fp1], ['P2', fp2]]) {
        if (!fp || !fp.ok) continue;
        // Map faulted power slots to global filament indices via MAPPING.
        // slot i on this controller → filament = active_list[i] (returned by get_active_list).
        const slots = fp.faultedSlots || [];
        const extra = fp.mismatchCount > 0 ? ` · ${fp.mismatchCount} HC165 mismatch(es)` : '';
        faultLines.push(`${label}: ${slots.length ? `${slots.length} faulted slot(s): ${slots.slice(0, FAULT_SLOTS_LIST_MAX).join(',')}${slots.length > FAULT_SLOTS_LIST_MAX ? '…' : ''}` : 'no faulted slots'}${extra}`);
      }
      if (faultLines.length) hwMsg(`Fault report — ${faultLines.join(' · ')}`);
    } catch (e) { noteFailure('app: showRunReport', e); /* non-fatal */ }
  }
  let d;
  try { d = await (await fetch('/api/run-report')).json(); } catch (e) { noteFailure('app: showRunReport', e); return; }
  const rep = d && d.report;
  if (!rep || !rep.n_active) return;
  const miss = rep.missing || [];
  const verdict = miss.length === 0
    ? `✓ all ${rep.n_active} fired filaments confirmed at ACTIVE current`
    : `⚠ ${rep.n_confirmed}/${rep.n_active} confirmed — NEVER reached ACTIVE: ${miss.join(', ')}`;
  hwMsg(`Run report — ${verdict} · ${rep.samples} telemetry samples over ${rep.duration_s}s · saved to run_reports/`);
}

// ---- I2C self-test / channel mask / diagnosis (ported from wifi_gui) ---------
const i2cMsg = (m) => setMsg('i2cResult', m, { html: true });

// channel enable mask — 8 toggle bits (default 0x3F = first 6 channels).
// Single source of truth lives in state.js so the Boards-matrix card mirror
// (power.js) stays in sync with this I²C-section control. Rendering is
// power.js's renderMaskBits() (same 8-bit-toggle markup it uses for the
// Boards card + HV grid) — was a hand-duplicated copy here.
function buildMaskBits() { renderMaskBits('i2cMaskBits'); }
// Re-render this control AND the Boards-matrix mirror (+ its grid grey-out) so
// a toggle in either place is reflected in both.
function maskChanged() { buildMaskBits(); if (ctState.renderBoardMask) ctState.renderBoardMask(); }
ctState.maskChanged = maskChanged;
function reflectMask(mask) { if (mask != null) { ctState.channelMask = mask & CHANNEL_MASK_ALL; maskChanged(); } }

// Per-controller diagnostic caches, keyed by controller id (string). Holds the
// raw present masks, the deep-diagnosis map, the TCA9554 register read, and the
// pin-toggle self-test — each action merges into here, then we re-render.
const i2cState = {};
const i2cCtx = (cid) => (i2cState[cid] ||= {});

/** Chip-state ordering (best = highest) used to pick the best state of a channel. source: design choice. unit: rank */
const STATE_RANK = { op: 3, reg: 2, addr: 1, missing: 0, na: -1 };
/** TCA9554 IO-pin kind -> diagnostic read key, test key and direction. source: RP2350 I2C diagnostics reply keys. unit: key map */
const TCA_READ_MAP = {
  enable_io: { readKey: 'enable', testKey: 'enable_toggle', kind: 'out' },
  fault_io:  { readKey: 'fault',  testKey: 'fault_live',   kind: 'in' },
  iso_io:    { readKey: 'iso',    testKey: 'iso_toggle',   kind: 'out' },
  hv_io:     { readKey: 'hv',     testKey: 'hv_live',      kind: 'in' },
};
function chipDotForState(s) {
  switch (s) {
    case 'op':      return { cls: 'chip-cell op',      glyph: '●' };
    case 'reg':     return { cls: 'chip-cell ok',      glyph: '◉' };
    case 'addr':    return { cls: 'chip-cell addr',    glyph: '◐' };
    case 'missing': return { cls: 'chip-cell missing', glyph: '○' };
    default:        return { cls: 'chip-cell na',      glyph: '·' };
  }
}
// mux + 4× TCA9554 are channel-scoped (one chip per channel): collapse the 8
// per-port diagnosis results into the best state seen. Fall back to the present
// mask (addr-level) when no deep scan is cached.
function channelChipState(ctx, channel, chipKey, maskByte) {
  if (ctx.diag) {
    let best = 'missing';
    for (let p = 0; p < MUX_POSITIONS_PER_CHANNEL; p++) {
      const e = ctx.diag.get(`${channel}.${p}`);
      const s = e ? e[`${chipKey}_state`] : 'missing';
      if ((STATE_RANK[s] ?? -1) > (STATE_RANK[best] ?? -1)) best = s;
    }
    return best;
  }
  return (maskByte || 0) !== 0 ? 'addr' : 'missing';
}
function boardChipState(ctx, channel, port, chipKey, maskByte) {
  if (ctx.diag) {
    const e = ctx.diag.get(`${channel}.${port}`);
    return e ? e[`${chipKey}_state`] : 'missing';
  }
  return ((maskByte || 0) & (1 << port)) ? 'addr' : 'missing';
}
// TPS + INA are the only per-board chips → the true board-presence signal.
function boardPresence(ctx, channel, port, tpsByte, inaByte) {
  const tps = boardChipState(ctx, channel, port, 'tps', tpsByte);
  const ina = boardChipState(ctx, channel, port, 'ina', inaByte);
  const at = tps !== 'missing' && tps !== 'na', ai = ina !== 'missing' && ina !== 'na';
  if (!at && !ai) return 'empty';
  return (at && ai) ? 'ok' : 'fault';
}
// 3-row mini-table (status / dir / level) for one TCA9554 across its 8 boards.
// Driven by the full register dump (CH_READ_TCA9554 0x61) when available:
//   status ← per-pin I²C ACK (✓ read OK / ✗ NACK), else diagnosis dot (0x2E)
//   dir    ← config register (1=Input, 0=Output); warn if an output pin reads I
//   level  ← input register (live GPIO) for inputs, output latch for outputs
function tcaBitCell(ctx, channel, chipKey, maskByte) {
  const map = TCA_READ_MAP[chipKey];
  const rch = map && ctx.read && ctx.read[channel] && ctx.read[channel].chips && ctx.read[channel].chips[map.readKey];
  const col = { ok: '#2c7a6b', fail: '#c0392b', warn: '#b8860b', dim: '#9aa0a6', mute: '#bdbdbd' };
  // Pin-toggle self-test (CH_TCA9554_SELF_TEST 0x60): per-chip polarity round-trip
  // = expander alive on I²C. map.readKey ('enable'/'fault'/'iso'/'hv') indexes the
  // per-channel result. Shown as a "pol ✓/✗" header above the per-pin rows so a
  // dead expander (e.g. a non-responding HV chip) is obvious.
  let polRow = '';
  if (ctx.test && map) {
    const t = ctx.test.get(channel);
    const pass = t ? t[map.readKey] : undefined;
    const g = pass === true ? 'pol ✓' : pass === false ? 'pol ✗' : 'pol ·';
    const pc = pass === true ? col.ok : pass === false ? col.fail : col.mute;
    const tip = pass === true ? 'polarity round-trip OK — expander alive on I²C'
      : pass === false ? 'polarity round-trip FAILED — dead/unresponsive expander chip'
      : 'self-test not run (Pin toggle)';
    polRow = `<div class="tca-pol" style="color:${pc}" title="${tip}">${g}</div>`;
  }
  const sRow = [], dRow = [], lRow = [];
  for (let b = 0; b < MUX_POSITIONS_PER_CHANNEL; b++) {
    const tip = [`CH${channel + 1} board ${b + 1} · ${map ? map.readKey : chipKey}`];
    let dir = '·', dc = col.mute, lvl = '·', lc = col.mute, status = '·', sc = col.mute;
    const readOk = !!rch && (rch.ok || 0) !== 0;
    const readNack = !!rch && (rch.ok || 0) === 0;
    if (readOk) {
      const ok = rch.ok, c = (rch.config >> b) & 1, o = (rch.output >> b) & 1, i = (rch.input >> b) & 1;
      if (ok & 0x01) { dir = c ? 'I' : 'O'; dc = (map.kind === 'out' && c === 1) ? col.warn : col.dim; }
      const bitVal = map.kind === 'out' ? ((ok & 0x04) ? o : null) : ((ok & 0x02) ? i : null);
      if (bitVal !== null) { lvl = bitVal ? 'H' : 'L'; lc = bitVal ? col.ok : col.dim; }
      status = '✓'; sc = col.ok;
      tip.push(`dir=${dir} pin=${(ok & 0x02) ? (i ? 'H' : 'L') : '?'} drive=${(ok & 0x04) ? (o ? 'H' : 'L') : '?'}`);
    } else if (readNack) {
      status = '✗'; sc = col.fail; tip.push('no I²C response (NACK)');
    } else {
      const s = boardChipState(ctx, channel, b, chipKey, maskByte);
      status = chipDotForState(s).glyph;
      sc = (s === 'op' || s === 'reg') ? col.ok : s === 'addr' ? col.warn : s === 'missing' ? col.fail : col.mute;
      tip.push(`diagnosis: ${s} (Read TCA9554 for live regs)`);
    }
    const t = tip.join(' · ');
    sRow.push(`<td style="color:${sc}" title="${t}">${status}</td>`);
    dRow.push(`<td style="color:${dc}" title="${t}">${dir}</td>`);
    lRow.push(`<td style="color:${lc};font-weight:bold" title="${t}">${lvl}</td>`);
  }
  return polRow + `<table class="tca-bits"><tbody><tr>${sRow.join('')}</tr><tr>${dRow.join('')}</tr><tr>${lRow.join('')}</tr></tbody></table>`;
}
function chipHealthTable(cid, ctx) {
  const pm = ctx.masks || {};
  const maskOf = (k) => pm[k] || [0, 0, 0, 0, 0, 0, 0, 0];
  const mux = maskOf('mux_present_mask'), en = maskOf('enable_io_present_mask'), ft = maskOf('fault_io_present_mask');
  const iso = maskOf('iso_io_present_mask'), hv = maskOf('hv_io_present_mask'), tps = maskOf('tps_present_mask'), ina = maskOf('ina_present_mask');
  const chanMaskOf = { enable_io: en, fault_io: ft, iso_io: iso, hv_io: hv };
  const goodRank = ctx.diag ? STATE_RANK.reg : STATE_RANK.addr;
  let channelsGood = 0, boardsPresent = 0, boardFaults = 0;
  const boardCell = (ch, chipKey, byte) => {
    const parts = [];
    for (let p = 0; p < MUX_POSITIONS_PER_CHANNEL; p++) {
      if (boardPresence(ctx, ch, p, tps[ch], ina[ch]) === 'empty') { parts.push('<span class="chip-cell missing" title="no board">○</span>'); continue; }
      const st = boardChipState(ctx, ch, p, chipKey, byte), { cls, glyph } = chipDotForState(st);
      parts.push(`<span class="${cls}" title="port ${p + 1}: ${chipKey} ${st}">${glyph}</span>`);
    }
    return `<span class="chip-row">${parts.join('')}</span>`;
  };
  let rows = '';
  for (let ch = 0; ch < MUX_CHANNELS; ch++) {
    const muxState = channelChipState(ctx, ch, 'mux', mux[ch]);
    const muxLive = muxState !== 'missing' && muxState !== 'na';
    let channelOk = (STATE_RANK[muxState] ?? -1) >= goodRank;
    let tca = '';
    for (const k of ['enable_io', 'fault_io', 'iso_io', 'hv_io']) {
      tca += `<td>${tcaBitCell(ctx, ch, k, chanMaskOf[k][ch])}</td>`;
      if ((STATE_RANK[channelChipState(ctx, ch, k, chanMaskOf[k][ch])] ?? -1) < goodRank) channelOk = false;
    }
    if (channelOk) channelsGood++;
    const muxTag = muxLive ? '<span class="summary">✓</span>' : '<span class="bad">✗</span>';
    const tpsCell = muxLive ? boardCell(ch, 'tps', tps[ch]) : '<span class="chip-cell na" title="mux dead">·</span>';
    const inaCell = muxLive ? boardCell(ch, 'ina', ina[ch]) : '<span class="chip-cell na" title="mux dead">·</span>';
    if (muxLive) for (let p = 0; p < MUX_POSITIONS_PER_CHANNEL; p++) { const pr = boardPresence(ctx, ch, p, tps[ch], ina[ch]); if (pr === 'ok') boardsPresent++; else if (pr === 'fault') { boardsPresent++; boardFaults++; } }
    rows += `<tr><td><b>CH${ch + 1}</b></td><td>${muxTag} ${chipDotForState(muxState).glyph}</td>${tca}<td>${tpsCell}</td><td>${inaCell}</td></tr>`;
  }
  const err = ctx.present_error || ctx.error || ctx.selftest_error || ctx.tca_error;
  const maskTag = ctx.channel_mask != null ? `mask 0x${ctx.channel_mask.toString(RADIX_HEX).toUpperCase().padStart(2, '0')}` : '';
  const summary = err ? `<span class="bad">${err}</span>`
    : `<span class="summary">channels good ${channelsGood}/8 · boards ${boardsPresent}/64 · faults ${boardFaults}</span>`;
  return `<div class="i2c-ctrl"><b>Power ${cid}</b> <span class="hint">${maskTag}</span> ${summary}`
    + `<div class="table-wrap"><table class="data-table chip-health"><thead><tr>`
    + '<th>Ch</th><th>mux</th><th>enable</th><th>fault</th><th>ISO</th><th>HV</th><th>TPS</th><th>INA</th>'
    + `</tr></thead><tbody>${rows}</tbody></table></div></div>`;
}
function renderI2C() {
  const host = $('i2cHealthHost'); if (!host) return;
  const cids = Object.keys(i2cState);
  host.innerHTML = cids.length ? cids.map((cid) => chipHealthTable(cid, i2cState[cid])).join('') : '';
}
// merge an /api endpoint's {controllers:{cid:{...}}} response into the caches
function mergeI2C(data) {
  const ctrls = (data && data.controllers) || {};
  const keys = Object.keys(ctrls);
  if (!keys.length) { i2cMsg('No controller connected.'); return false; }
  for (const k of keys) {
    const c = ctrls[k], ctx = i2cCtx(k);
    if (c.channel_mask != null) { ctx.channel_mask = c.channel_mask; reflectMask(c.channel_mask); }
    if (c.present_masks) { ctx.masks = c.present_masks; ctx.present_error = null; }
    if (c.present_error) ctx.present_error = c.present_error;
    if (c.error) ctx.error = c.error;
    if (c.diagnosis_bits) ctx.diag = new Map(c.diagnosis_bits.map((e) => [`${e.channel}.${e.mux_port}`, e]));
    if (c.tca9554_channels) { ctx.read = c.tca9554_channels; ctx.tca_error = null; }
    if (c.tca9554_error) ctx.tca_error = c.tca9554_error;
    if (c.selftest_chips) ctx.test = new Map(c.selftest_chips.map((r) => [r.channel, r]));   // channel → {enable,fault,iso,hv} chip-alive pass/fail
    if (c.selftest_method) ctx.test_method = c.selftest_method;   // 'polarity' (0x60) | 'read_ack' (0x61 fallback)
    if (c.selftest_error) ctx.selftest_error = c.selftest_error;
  }
  renderI2C();
  return true;
}

async function i2cPresent() {
  i2cMsg('Scanning I²C bus…');
  try { if (mergeI2C(await postJSON('/api/present', {}))) i2cMsg('I²C scan done. <b>Run diagnosis</b> + <b>Read TCA9554</b> for per-chip detail.'); }
  catch (e) { i2cMsg('Scan failed: ' + e); }
}
async function i2cDiagnose() {
  i2cMsg('Running deep I²C diagnosis… ~300 ms');
  try { if (mergeI2C(await postJSON('/api/diagnosis', {}))) i2cMsg('Diagnosis complete — per-chip states shown.'); }
  catch (e) { i2cMsg('Diagnosis failed: ' + e); }
}
async function i2cTcaRead() {
  i2cMsg('Reading TCA9554 registers (per channel, 0x61)…');
  try { if (mergeI2C(await postJSON('/api/tca9554-read', {}))) i2cMsg('TCA9554 read — status/dir/level rows updated (config/input/output regs).'); }
  catch (e) { i2cMsg('TCA9554 read failed: ' + e); }
}
async function i2cSelftest() {
  i2cMsg('Running TCA9554 self-test…');
  try {
    const j = await postJSON('/api/selftest', {});
    if (mergeI2C(j)) {
      const fellBack = Object.values(j.controllers || {}).some((c) => c && c.selftest_method === 'read_ack');
      const via = fellBack ? ' <span class="hint">(via 0x61 read-ACK — firmware lacks the 0x60 polarity test; reflash the RP2350b for the stronger write+read test)</span>' : '';
      i2cMsg('Self-test complete — per-chip <b>pol ✓/✗</b> in the matrix (✗ = dead/unresponsive expander).' + via);
    }
  } catch (e) { i2cMsg('Self-test failed: ' + e); }
}
async function i2cSetMask() {
  try {
    const j = await postJSON('/api/channel-mask', { mask: ctState.channelMask });
    const en = [];
    for (let c = 0; c < MUX_CHANNELS; c++) if ((ctState.channelMask >> c) & 1) en.push('CH' + (c + 1));
    i2cMsg('Polling ' + (en.join(', ') || 'no channels') + ' (host scan set, 0x'
      + (ctState.channelMask & CHANNEL_MASK_ALL).toString(RADIX_HEX).toUpperCase().padStart(2, '0') + '). Refreshing boards…');
    if (ctState.refreshBoards) ctState.refreshBoards();
  } catch (e) { i2cMsg('Set mask failed: ' + e); }
}
async function i2cMuxReset() {
  if (!confirm('Reset all TCA9548A muxes? This pulses the shared reset line and CUTS POWER to every board (outputs drop low). Continue?')) return;
  i2cMsg('Resetting muxes…');
  try {
    const j = await postJSON('/api/mux-reset', {});
    for (const k of Object.keys(i2cState)) { i2cState[k].diag = null; i2cState[k].read = null; i2cState[k].test = null; }  // stale after reset
    const parts = Object.entries(j.controllers || {}).map(([k, r]) => `P${k}: ${r.ok ? '✓ reset' : (r.error || '✗')}`);
    i2cMsg('Mux reset — ' + (parts.join(' · ') || 'no controller') + '. Re-scanning…');
    i2cPresent();
  } catch (e) { i2cMsg('Mux reset failed: ' + e); }
}

// Full-chip RP2350 reset via its ESP32 (RUN pin), then the backend restores
// every filament's heating. Progress comes from GET /api/rp2350-reset.
async function rpReset(cid) {
  if (!confirm(`Reset Power ${cid}'s RP2350?\n\nEvery board on Power ${cid} drops to STOP for a few seconds; `
    + 'the backend then brings each filament back to its previous state (SLEEP → STANDBY → IDLE). '
    + 'Refused while emission/focus HV is on or a schedule is armed.')) return;
  i2cMsg(`Power ${cid}: resetting the RP2350…`);
  let j;
  try { j = await postJSON('/api/rp2350-reset', { controller: cid, restore: true }); }
  catch (e) { i2cMsg(`Power ${cid} RP2350 reset failed: ${e}`); return; }
  if (!j.ok) { i2cMsg(`Power ${cid} RP2350 reset refused: ${j.error}`); return; }
  for (let i = 0; i < RP2350_RESET_WAIT_MAX_POLLS; i++) {
    await new Promise((r) => setTimeout(r, RP2350_RESET_WAIT_POLL_MS));
    let s;
    try { s = await (await fetch('/api/rp2350-reset')).json(); } catch (e) { noteFailure('app: rpReset', e); continue; }
    const job = (s.jobs || {})[String(cid)];
    if (!job) continue;
    const last = (job.log || []).slice(-1)[0] || '';
    i2cMsg(`Power ${cid} RP2350 reset — ${job.phase}: ${last}`);
    if (!job.running) {
      i2cMsg(`Power ${cid} RP2350 reset — ${job.phase}${job.error ? ': ' + job.error : ''}`
        + (job.failed && job.failed.length ? ` · FAILED filaments ${job.failed.join(', ')}` : '')
        + ` · ${(job.log || []).slice(-3).join(' | ')}`);
      if (ctState.refreshBoards) ctState.refreshBoards();
      return;
    }
  }
  i2cMsg(`Power ${cid} RP2350 reset: still running after 3 min — see the backend log.`);
}

function init() {
  geo = new CTGeometry($('ctCanvas'));
  try { if (localStorage.getItem(HUD_FOLD_KEY) === '1') geo.opts.hudCollapsed = true; } catch (e) { noteFailure('app: init', e); /* private window */ }
  // One panel failing to set up must not leave the rest of the GUI (and the
  // ring, drawn by sync() at the end of init) dead.
  for (const [name, fn] of [['controllers', initControllers], ['power', initPower],
                            ['trends', initTrends], ['mapping', initMapping], ['tests', initTests],
                            ['filament numbers', initNumbering], ['filaments', initFilaments], ['bake', initBake],
                            ['liveness', initLiveness]]) {
    try { fn(); } catch (e) { console.error(`init ${name} failed:`, e); setStatus(`⚠ the ${name} panel failed to start: ${e && e.message || e}`); }
  }

  // scan schedule
  scheduleTable = initScheduleTable({
    body: $('schBody'), head: $('schHead'),
    onRowClick: (row) => { stopPlay(); gotoSeq(row.seq, false); },
  });
  gantt = new ScheduleGantt($('schGantt'));
  ctState.redrawGantt = () => { try { gantt._resize(); drawGantt(); } catch (e) { noteFailure('app: redraw gantt', e); } };
  document.querySelectorAll('#schViewSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => setScheduleView(b.dataset.view)));
  $('filSaveBtn').addEventListener('click', saveFilSettings);
  $('filLoadBtn').addEventListener('click', () => loadFilSettings(false));
  $('schDetectPresent').addEventListener('click', detectPresent);
  // schPulses / schDuration are committed to every filament by the Apply button
  // below (no live `input` handler — the old one referenced an undefined
  // `scheduleDefaults` and threw on every keystroke).
  $('schSyncBtn').addEventListener('click', () => rebuildSchedule());
  $('schUploadBtn').addEventListener('click', uploadSchedule);
  buildMaskBits();
  $('i2cPresentBtn').addEventListener('click', i2cPresent);
  $('i2cDiagnoseBtn').addEventListener('click', i2cDiagnose);
  $('i2cTcaReadBtn').addEventListener('click', i2cTcaRead);
  $('i2cSelftestBtn').addEventListener('click', i2cSelftest);
  $('i2cMuxResetBtn').addEventListener('click', i2cMuxReset);
  $('rpReset1Btn').addEventListener('click', () => rpReset(1));
  $('rpReset2Btn').addEventListener('click', () => rpReset(2));
  $('i2cMaskGetBtn').addEventListener('click', i2cPresent);
  $('i2cMaskSetBtn').addEventListener('click', i2cSetMask);
  // Let the Boards-matrix card (power.js) reuse the same get (present scan,
  // which reflects channel_mask back) and set handlers.
  ctState.i2cGetMask = i2cPresent;
  ctState.i2cSetMask = i2cSetMask;
  $('hwDownloadBtn').addEventListener('click', hwDownload);
  $('hwVerifyBtn').addEventListener('click', hwVerify);
  $('hwArmBtn').addEventListener('click', hwArm);
  $('hwDisarmBtn').addEventListener('click', hwDisarm);
  $('hwTrigBtn').addEventListener('click', hwTrigger);
  $('hwSimBtn').addEventListener('click', hwSimulateScan);
  $('hwSimStop').addEventListener('click', hwSimStopScan);
  $('hwRepeats').addEventListener('input', updateScanSummary);   // ×repeats reshapes the derived scan
  updateScanSummary();
  $('hwCheckBtn').addEventListener('click', () => { RUN_STATE.hwChecked = !RUN_STATE.hwChecked; refreshRunGate(); });
  $('hwOverride').addEventListener('change', (e) => {
    RUN_STATE.override = e.target.checked;
    const note = $('hwOverrideNote'); if (note) note.hidden = !RUN_STATE.override;
    $('hwOverrideLbl').classList.toggle('active', RUN_STATE.override);
    refreshRunGate();
  });
  refreshRunGate();   // initial gate/lock state
  $('hwPrepStop').addEventListener('click', () => hwPrep(STATE.STOP, 'Stop all'));
  $('hwPrepSleep').addEventListener('click', () => hwPrep(STATE.SLEEP, 'Sleep all'));
  $('hwPrepStandby').addEventListener('click', () => { const f = heatedFilaments(); hwPrep(STATE.STANDBY, `Standby heated (${f.length})`, { filaments: prepFids(f) }); });
  $('hwPrepIdle').addEventListener('click', () => {
    const f = heatedFilaments();
    if (f.some((i) => filaments[i].idleA == null)) {
      hwMsg && hwMsg('IDLE current unknown: the backend default (/api/defaults) could not be read -- set "idle A" first.');
      return;
    }
    hwPrep(STATE.IDLE, `Idle heated (${f.length})`, { filaments: prepFids(f), currents: prepCurrents('idleA') });
  });
  $('hwPrepActive').addEventListener('click', () => {
    const fils = firstBatchFilaments();
    if (!fils || !fils.length) { hwMsg('No heating plan — build a schedule first.'); return; }
    hwPrep(STATE.ACTIVE, `Active first batch (${fils.length})`, { filaments: prepFids(fils), currents: prepCurrents('activeA') });
  });
  $('schApplyBtn').addEventListener('click', () => {
    const pulses = Math.max(1, parseInt($('schPulses').value, DECIMAL_RADIX) || 1);
    const dur = Math.max(1, parseInt($('schDuration').value, DECIMAL_RADIX) || 1);
    const idleA = Math.max(0, parseFloat($('hsIdleA').value) || 0);
    const activeA = Math.max(0, parseFloat($('hsActiveA').value) || 0);
    for (const f of filaments) { f.pulses = pulses; f.durationUs = dur; f.idleA = idleA; f.activeA = activeA; }
    refreshFilList(); rebuildSchedule();
  });
  // Idle/active current apply to ALL filaments the moment the field is committed
  // (Enter or blur) — so changing the current in the GUI actually takes effect
  // without needing the separate "Apply all" click. The firmware default (1.5 A)
  // is only a fallback; the GUI value is authoritative once set + downloaded.
  // (Re-Download to push the new setpoints to the hardware.)
  $('hsIdleA').addEventListener('change', () => {
    const v = Math.max(0, parseFloat($('hsIdleA').value) || 0);
    for (const f of filaments) f.idleA = v;
    refreshFilList(); rebuildSchedule();
    hwMsg && hwMsg(`Idle current set to ${v} A for all filaments — Download to apply on hardware.`);
  });
  $('hsActiveA').addEventListener('change', () => {
    const v = Math.max(0, parseFloat($('hsActiveA').value) || 0);
    for (const f of filaments) f.activeA = v;
    refreshFilList(); rebuildSchedule();
    hwMsg && hwMsg(`Active current set to ${v} A for all filaments — Download to apply on hardware.`);
  });

  $('filListDetails').addEventListener('toggle', (e) => { if (e.target.open) buildFilList(); });

  // Filament order = the BACKEND's order (order[ring position] = physical
  // filament), shared with every script. Shown when opened; Apply/Reset write it.
  const showOrder = () => { const o = orderArray(); $('filOrderInput').value = o ? o.join(', ') : ''; };
  $('filOrderDetails').addEventListener('toggle', (e) => { if (e.target.open) syncBackendOrder().then(showOrder); });
  const putOrder = async (order) => {
    const status = $('filOrderStatus');
    let j;
    try { j = await postJSON('/api/filament-order', { order }); } catch (err) { j = { ok: false, error: String(err) }; }
    if (!j || !j.ok) { status.textContent = `✗ ${(j && j.error) || 'not accepted'}`; return; }
    await syncBackendOrder();
    showOrder();
    status.textContent = order ? '✓ Backend order set (scripts use it too).' : '✓ Backend order back to natural.';
    rebuildSchedule();
  };
  $('filOrderApply').addEventListener('click', () => {
    const raw = $('filOrderInput').value.trim();
    const status = $('filOrderStatus');
    if (!raw) { putOrder(null); return; }
    const nums = raw.split(/[\s,]+/).filter(Boolean).map(Number);
    if (nums.length !== N || nums.some(n => !Number.isInteger(n) || n < 0 || n >= N)) {
      status.textContent = `✗ Give all ${N} positions: integers 0–${N - 1}.`; return;
    }
    if (new Set(nums).size !== N) { status.textContent = '✗ Each filament exactly once.'; return; }
    putOrder(nums);
  });
  $('filOrderReset').addEventListener('click', () => putOrder(null));

  // filament context menu (plan mode right-click)
  $('filMenuEnable').addEventListener('click', () => { if (filMenuTarget >= 0) setFilState(filMenuTarget, false, false, false); });
  $('filMenuNoHv').addEventListener('click',   () => { if (filMenuTarget >= 0) setFilState(filMenuTarget, false, true,  false); });
  $('filMenuNoHeat').addEventListener('click', () => { if (filMenuTarget >= 0) setFilState(filMenuTarget, false, false, true);  });
  $('filMenuDead').addEventListener('click',   () => { if (filMenuTarget >= 0) setFilState(filMenuTarget, true,  false, false); });
  document.addEventListener('mousedown', (e) => {
    if (!$('filMenu').hidden && !$('filMenu').contains(e.target)) hideFilMenu();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideFilMenu(); });

  // heating-plan parameters: re-derive the bound heating layer on change
  const onPlanParam = (id, key) => $(id).addEventListener('input', (e) => {
    HEATING_SCHEDULE[key] = Math.max(0, parseInt(e.target.value, DECIMAL_RADIX) || 0);
    planHeating(); applyScheduleView(); updateScheduleHeader(); sync();
  });
  onPlanParam('hsSettle', 'tSettleMs');
  onPlanParam('hsHold', 'holdMs');
  // hsRot is in seconds (user-facing); rotationMs stored in ms internally
  $('hsRotS').addEventListener('input', (e) => {
    HEATING_SCHEDULE.rotationMs = Math.max(MIN_ROTATION_MS, Math.round((parseFloat(e.target.value) || 0) * MS_PER_S));
    planHeating(); applyScheduleView(); updateScheduleHeader(); sync();
  });
  $('hsActive').addEventListener('input', (e) => {
    HEATING_SCHEDULE.activeCount = Math.max(1, parseInt(e.target.value, DECIMAL_RADIX) || ACTIVE_COUNT_FALLBACK);
    planHeating(); applyScheduleView(); updateScheduleHeader(); sync();
  });
  const onPowerW = (id, key) => $(id).addEventListener('input', (e) => {
    POWER_EST[key] = Math.max(0, parseFloat(e.target.value) || 0); sync();
  });
  onPowerW('pwActiveW', 'activeW');
  onPowerW('pwIdleW', 'idleW');

  // view mode (live / plan / debug)
  document.querySelectorAll('#viewModeSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => setViewMode(b.dataset.view)));

  // debug popup — power-state ladder + per-field commands
  document.querySelectorAll('#heatStateSeg button').forEach((b) =>
    b.addEventListener('click', () => { if (heatTarget >= 0) dbgSetState(heatTarget, +b.dataset.state); }));
  $('heatSetI').addEventListener('click', () => { if (heatTarget >= 0) dbgSetI(heatTarget); });
  $('heatSetV').addEventListener('click', () => { if (heatTarget >= 0) dbgSetV(heatTarget); });
  $('heatSetOcp').addEventListener('click', () => { if (heatTarget >= 0) dbgSetOcp(heatTarget); });
  $('heatPulse').addEventListener('click', () => { if (heatTarget >= 0) dbgFire(heatTarget); });
  $('heatHv').addEventListener('click', () => { if (heatTarget >= 0) dbgToggleHv(heatTarget); });
  $('heatClose').addEventListener('click', hideHeatPopup);
  document.addEventListener('mousedown', (e) => {
    const p = $('heatPopup');
    if (!p.hidden && !p.contains(e.target) && e.target.id !== 'ctCanvas') hideHeatPopup();
  });

  document.querySelectorAll('#modeSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => setMode(b.dataset.mode)));

  $('collimatorSlider').addEventListener('input', (e) => {
    state.collimatorCenter = parseInt(e.target.value, DECIMAL_RADIX); resyncSchedule(); sync();
  });
  $('dirCcwBtn').addEventListener('click', () => { setCollimatorDir(+1); rebuildSchedule(); });
  $('dirCwBtn').addEventListener('click', () => { setCollimatorDir(-1); rebuildSchedule(); });
  $('filCcwBtn').addEventListener('click', () => { setFilamentDir(+1); rebuildSchedule(); });
  $('filCwBtn').addEventListener('click', () => { setFilamentDir(-1); rebuildSchedule(); });

  $('windowSlider').addEventListener('input', (e) => {
    state.windowPos = parseInt(e.target.value, DECIMAL_RADIX); resyncSchedule(); sync();
  });

  $('gantrySlider').addEventListener('input', (e) => {
    if (state.mode === 'stationary') { state.gantryAngle = parseFloat(e.target.value); rebuildSchedule(); }
  });
  $('gantryMaxInput').addEventListener('input', (e) => {
    state.gantryMax = Math.max(1, parseFloat(e.target.value) || GANTRY_MAX_DEFAULT_DEG);
    $('gantrySlider').min = -state.gantryMax;
    $('gantrySlider').max = state.gantryMax;
    rebuildSchedule();
  });
  $('gantryStepsInput').addEventListener('input', (e) => {
    state.gantrySteps = Math.max(1, parseInt(e.target.value, DECIMAL_RADIX) || GANTRY_STEPS_DEFAULT);
    rebuildSchedule();
  });

  $('playBtn').addEventListener('click', togglePlay);
  $('stepBtn').addEventListener('click', () => { stopPlay(); if (viewMode !== 'plan') setViewMode('plan'); advance(); });
  $('dryRunBtn').addEventListener('click', toggleDryRun);
  $('resetBtn').addEventListener('click', reset);
  $('speedInput').addEventListener('input', (e) => {
    $('speedVal').textContent = `${e.target.value} fil/s`;
    if (playTimer) { stopPlay(); startPlay(); }
  });

  // geometry diameters (mm) — rescale the canvas on change
  $('sourceDiaInput').addEventListener('input', (e) => {
    const d = parseFloat(e.target.value);
    if (d > 0) { CT.R_SOURCE = d / 2; geo._resize(); sync(); }
  });
  $('detDiaInput').addEventListener('input', (e) => {
    const d = parseFloat(e.target.value);
    if (d > 0) { CT.R_DETECTOR = d / 2; geo._resize(); sync(); }
  });
  $('covInput').addEventListener('change', (e) => setCoverage(parseInt(e.target.value, DECIMAL_RADIX) || CT.COVERAGE));

  $('showBeamChk').addEventListener('change', (e) => geo.setOptions({ beam: e.target.checked }));
  $('ringNumSeg').addEventListener('click', (e) => {
    const b = e.target.closest('[data-num]'); if (!b) return;
    $('ringNumSeg').querySelectorAll('.seg-btn').forEach((x) => x.classList.toggle('active', x === b));
    geo.setOptions({ labelKind: b.dataset.num });
  });
  onNumbers(() => geo.draw());
  $('showIndexChk').addEventListener('change', (e) => geo.setOptions({ indices: e.target.checked }));
  $('showWindowChk').addEventListener('change', (e) => geo.setOptions({ wedge: e.target.checked }));
  $('showDetGridChk').addEventListener('change', (e) => geo.setOptions({ detGrid: e.target.checked }));

  // direct manipulation + hover on the plot
  attachPlotDrag($('ctCanvas'));
  $('resetGantryBtn').addEventListener('click', resetGantry);

  document.addEventListener('keydown', (e) => {
    if (e.target.tagName === 'INPUT' || viewMode !== 'plan') return;
    if (e.code === 'Space') { e.preventDefault(); togglePlay(); }
    else if (e.code === 'ArrowRight') { e.preventDefault(); stopPlay(); advance(); }
  });

  $('gantrySlider').min = -state.gantryMax;
  $('gantrySlider').max = state.gantryMax;
  // Put back every field's last value BEFORE the schedule is (re)built — the
  // restored plan parameters must be in the DOM when rebuildSchedule reads them.
  // Runs last in the wiring order so the synthetic input/change events land on
  // handlers that are already attached.
  initSticky();
  // Catches every plain number input NOT already wired by a card's own
  // render function (index.html's own static inputs — the ones injected
  // later via power.js/tests.js's *_HTML templates wire themselves at
  // render time, since they don't exist in the DOM yet when this runs).
  clampNumberInputs(document);
  // Defaults first: restoring saved settings decides per filament against them.
  loadRigDefaults().then(() => { if (!loadFilSettings(true)) rebuildSchedule(); });
  setViewMode('live');  // start on real hardware — no simulated data until Plan is chosen
  onNumbers(onOrderChange);   // ring <-> FID: numbering.js reads it (initNumbering: every 10 s)
  syncBackendOrder();
  syncBackendDead(); setInterval(syncBackendDead, BACKEND_DEAD_POLL_MS);   // file read on the backend, no hardware
  $('updateBadge').addEventListener('click', applyUpdate);
  $('updateCheckBtn').addEventListener('click', checkUpdateNow);
  pollUpdateStatus(); setInterval(pollUpdateStatus, UPDATE_STATUS_POLL_MS);   // the backend does the GitHub check
  // On load, detect a firmware that's already armed/running/faulted (e.g. after a
  // page reload mid-run) and start the run monitor, so the GUI reflects it — Arm
  // stays disabled (no StateConflict re-arm), Disarm is available, Simulate works.
  setTimeout(async () => {
    try {
      const d = await (await fetch('/api/run-status')).json();
      const active = Object.values(d.controllers || {}).some(
        (c) => c.status && [1, 2, 4].includes(c.status.state));  // Armed/Running/Fault
      if (active && !runMonitorTimer) { setViewMode('live'); startRunMonitor(); }
    } catch (e) { noteFailure('app: onPowerW', e); /* not connected yet — the next arm/sim starts the monitor */ }
  }, RUN_STATUS_PROBE_DELAY_MS);

}

document.addEventListener('DOMContentLoaded', init);
