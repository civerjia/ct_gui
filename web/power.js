/*
 * Direct power control — boards matrix (and, later, HV grid + ShV schedule).
 *
 * All commands target ONE selected controller (the "target" selector under the
 * divider). Board/HV/TPS/INA commands are built server-side by the WiFi GUI's
 * build_command_payload and proxied via POST /api/power-cmd {controller, command, …}.
 */

import { calApi, liveRefV, setLiveRefV, setPulseFrontend, peakToMa, PULSE_ARM_RATE_HZ } from './tests.js';
import { rigDefaults } from './defaults.js';
import { $ as $p, setMsg, clampNumberInputs } from './dom.js';
import { postJ, sleep } from './net.js';
import { state } from './state.js';
import { beat, MS_PER_S } from './liveness.js';
import { filamentToBoard, ringOfFid, userOfFid, onNumbers } from './numbering.js';
import { MVMA_PER_W, MUX_CHANNELS, MUX_POSITIONS_PER_CHANNEL } from './ct/constants.js';
import { noteFailure } from './failures.js';

// ---- constants (first half) ----
/** Smallest power at which V/I resistance (and the temperature from it) is above sense noise/offset. source: design choice. unit: W */
const R_MIN_POWER_W = 0.1;
/** Tungsten R(T)/R0 fit: quadratic coefficient. source: tungsten resistivity fit R(T)/R0 = -0.524 + 4.66e-3 T + 2.84e-7 T^2. unit: 1/K^2 */
const TUNGSTEN_R_QUAD_PER_K2 = 2.84e-7;
/** Tungsten R(T)/R0 fit: linear coefficient. source: tungsten resistivity fit (see TUNGSTEN_R_QUAD_PER_K2). unit: 1/K */
const TUNGSTEN_R_LIN_PER_K = 4.66e-3;
/** Tungsten R(T)/R0 fit: constant term. source: tungsten resistivity fit (see TUNGSTEN_R_QUAD_PER_K2). unit: ratio */
const TUNGSTEN_R_OFFSET = -0.524;
/** Mask of one register byte. source: TPS55289 8-bit registers. unit: bit mask */
const REG_BYTE_MASK = 0xFF;
/** IOUT_LIMIT (TPS reg 0x02) enable bit. source: TPS55289 datasheet IOUT_LIMIT register bit 7. unit: bit mask */
const IOUT_LIMIT_EN_MASK = 0x80;
/** IOUT_LIMIT (TPS reg 0x02) current-limit code field. source: TPS55289 datasheet IOUT_LIMIT register bits 6:0. unit: bit mask */
const IOUT_LIMIT_CODE_MASK = 0x7F;
/** VOUT_SR (TPS reg 0x03) OCP_DELAY[5:4] + SR[1:0] fields together. source: TPS55289 datasheet VOUT_SR register. unit: bit mask */
const VOUT_SR_FIELDS_MASK = 0x33;
/** VOUT_SR (TPS reg 0x03) OCP_DELAY field, bits 5:4. source: TPS55289 datasheet VOUT_SR register. unit: bit mask */
const VOUT_SR_OCP_DELAY_MASK = 0x30;
/** VOUT_SR (TPS reg 0x03) slew-rate field, bits 1:0 (also the 2-bit index mask after shifting OCP_DELAY down). source: TPS55289 datasheet VOUT_SR register. unit: bit mask */
const VOUT_SR_SLEW_MASK = 0x03;
/** Entries requested per CH_GET_INA219 page: one per board slot of a controller. source: backend page size = all boards of one controller. unit: entries */
const INA219_PAGE_MAX_ENTRIES = MUX_CHANNELS * MUX_POSITIONS_PER_CHANNEL;
/** Default arg-field value remembered for the IDLE state. source: GUI default. unit: mA */
const ARG_DEFAULT_IDLE_MA = 1000;
/** Default arg-field value remembered for the ACTIVE state. source: GUI default. unit: mA */
const ARG_DEFAULT_ACTIVE_MA = 3000;
/** Default arg-field value remembered for the VOLTAGE state. source: GUI default. unit: mV */
const ARG_DEFAULT_VOLTAGE_MV = 800;
/** Elapsed times below this show one decimal in the seconds readout. source: design choice. unit: ms */
const SECS_ONE_DECIMAL_BELOW_MS = 10000;
/** Lost-board names listed in the status line before an ellipsis. source: design choice. unit: boards */
const LOST_LIST_MAX = 8;
/** Filament impedance sweep: shortest allowed dwell per step. source: design choice. unit: ms */
const Z_DWELL_MIN_MS = 100;
/** Filament impedance sweep: dwell used when the field is empty. source: design choice (matches the field default). unit: s */
const Z_DWELL_DEFAULT_S = 3;
/** Filament impedance sweep: first voltage step. source: design choice (sweep 0.8 to 1.5 V). unit: mV */
const Z_START_MV = 800;
/** Filament impedance sweep: minimum span from start to end voltage. source: design choice. unit: mV */
const Z_MIN_SPAN_MV = 100;
/** Filament impedance sweep: end voltage used when the field is empty. source: design choice (matches the field default). unit: V */
const Z_END_DEFAULT_V = 1.5;
/** Filament impedance sweep: largest allowed voltage step. source: design choice. unit: mV */
const Z_STEP_MAX_MV = 1000;
/** Filament impedance sweep: smallest allowed voltage step. source: design choice. unit: mV */
const Z_STEP_MIN_MV = 10;
/** Filament impedance sweep: step used when the field is empty. source: design choice (matches the field default). unit: V */
const Z_STEP_DEFAULT_V = 0.1;
/** Impedance plot: padding left of and below the axes. source: design choice. unit: px */
const Z_PLOT_PAD_PX = 26;
/** Impedance plot: margin above the axes and right of the plot. source: design choice. unit: px */
const Z_PLOT_MARGIN_PX = 6;
/** Impedance plot: axis range headroom above the largest point. source: design choice. unit: ratio */
const Z_AXIS_HEADROOM = 1.1;
/** Impedance plot: "I (A)" label distance from the right edge. source: design choice. unit: px */
const Z_I_LABEL_RIGHT_PX = 34;
/** Impedance plot: "I (A)" label distance from the bottom edge. source: design choice. unit: px */
const Z_I_LABEL_BOTTOM_PX = 8;
/** Impedance plot: "V" label x position. source: design choice. unit: px */
const Z_V_LABEL_X_PX = 6;
/** Impedance plot: "V" label y position. source: design choice. unit: px */
const Z_V_LABEL_Y_PX = 14;
/** Impedance plot: fitted-curve line width. source: design choice. unit: px */
const Z_FIT_LINE_WIDTH_PX = 1.2;
/** Impedance plot: line segments used to draw the fitted curve. source: design choice. unit: segments */
const Z_FIT_SEGMENTS = 60;
/** Attempts for a DS3502 wiper set before giving up. source: design choice. unit: attempts */
const DS3502_SET_ATTEMPTS = 8;
/** Backoff between DS3502 wiper-set retries. source: design choice. unit: ms */
const DS3502_SET_RETRY_MS = 600;
/** Pause between transient-busy retries of a power command. source: design choice. unit: ms */
const POWER_CMD_RETRY_MS = 200;
/** Switches toggled between re-arms of the auto-expiring poll pause during the toggle test. source: design choice (one channel of boards). unit: switches */
const TOGGLE_TEST_REPAUSE_EVERY = 8;

let pwTarget = 1;                      // selected controller (1 or 2) — boards/HV-grid

// The STM32 (HV monitor/setpoints + ADC waveform/pulses) lives only on the MASTER
// controller; those calls route there regardless of the selected target.
const masterId = () => state.master || 1;
const masterConnected = () => !!connectedSet[masterId()];
// Board snapshot + HV grid refresh period. Fast (10 Hz) normally — the fast
// tick is a zero-I2C cached-current read (board_snapshot cached=1), cheap
// enough for that. Slower while a REAL hardware schedule is armed/running
// (state.scheduleRunning, set by app.js's run monitor): that already has its
// own dedicated status polling, so the boards matrix doesn't need to chase
// 10 Hz too and compete for the link with firing.
/** Fast board-poll period; faster would only re-read the same snapshot. source: backend MONITOR_PERIOD_S = 0.25 s (tools/ct_gui/ct/server/_monitor.py). unit: ms */
const POLL_MS_FAST = 250;
/** Board-poll period while a hardware schedule is armed/running. source: design choice. unit: ms */
const POLL_MS_RUN = 500;
const pollMs = () => (state.scheduleRunning ? POLL_MS_RUN : POLL_MS_FAST);
const pollHz = () => Math.round(MS_PER_S / pollMs());
const powerCmd = (command, extra) => postJ('/api/power-cmd', { controller: pwTarget, command, ...extra });

// ---- boards matrix ----------------------------------------------------------
// 64 placeholder boards so the 8×8 grid always renders, even disconnected.
function emptyBoards() {
  const out = [];
  for (let ch = 0; ch < MUX_CHANNELS; ch++) for (let mux = 0; mux < MUX_POSITIONS_PER_CHANNEL; mux++) {
    out.push({
      channel: ch, mux_port: mux, label: `CH${ch + 1}.${mux + 1}`,
      present: false, tps_present: false, ina_present: false,
      iso_enabled: false, tps_enabled: false, tps_fault: false, hv_overcurrent: false,
      bus_mV: 0, current_mA: 0,
    });
  }
  return out;
}
let boardCache = emptyBoards();         // 64 board objects from /api/board-snapshot
let boardPrimary = { channel: 0, mux_port: 0 };

// TPS register read-back: OCP threshold (reg 0x02) + VOUT_SR (reg 0x03).
/** OCP delay labels indexed by VOUT_SR OCP_DELAY[5:4]. source: TPS55289 datasheet. unit: us / ms (text) */
const OCP_DELAY_LABELS = ['128 µs', '3.07 ms', '6.14 ms', '12.3 ms'];
/** Output slew-rate labels indexed by VOUT_SR SR[1:0]. source: TPS55289 datasheet. unit: mV/us (text) */
const SLEW_LABELS = ['1.25', '2.5', '5', '10'];
/** IOUT_LIMIT current per register code: 0.5 mV LSB / 0.015 ohm sense = 33.3 mA/code. source: TPS55289 datasheet + board sense resistor. unit: mA/code */
const OCP_MA_PER_CODE = 0.5 / 0.015;
/** Highest voltage the current loop may command. source: firmware kCurrentLoopMaxMv. unit: mV */
const V_MAX_MV = 15000;
/** IOUT_LIMIT ceiling, about 4233 mA. source: TPS55289 7-bit IOUT_LIMIT code * OCP_MA_PER_CODE. unit: mA */
const OCP_MAX_MA = Math.round(IOUT_LIMIT_CODE_MASK * OCP_MA_PER_CODE);
/** Current capability = hardware ceiling 4233 mA. source: OCP_MAX_MA. unit: mA */
const I_MAX_MA = OCP_MAX_MA;

// power-state ladder (CH_SET_POWER_STATE arg = mA for Idle/Active, mV for Voltage)
/** Power-state codes of the CH_SET_POWER_STATE ladder. source: firmware power-state enum (STOP 1 .. VOLTAGE 6; see PS_NAME). unit: state code */
const STATE_STANDBY = 3, STATE_IDLE = 4, STATE_ACTIVE = 5, STATE_VOLTAGE = 6;
/** Power-state code -> name. source: firmware power-state enum. unit: state code */
const PS_NAME ={ 1: 'STOP', 2: 'SLEEP', 3: 'STANDBY', 4: 'IDLE', 5: 'ACTIVE', 6: 'VOLTAGE' };
let bmState = STATE_IDLE;
// Batch power-state selector (applies to every selected board), independent of
// the single-board one above — same UI reflection logic, parameterized (was
// two hand-duplicated copies differing only in element-id prefix).
let bmBatchState = STATE_IDLE;

// Reflects a power-state segmented-button selector's UI: which button is
// active, the value row's visibility/unit/max, and (single-board only) the
// impedance-sweep section, which is only meaningful in Voltage mode.
// current is clamped to the hardware capability (4233 mA). OCP is a separate,
// overwritable setting — NOT a limit on the current field. The row hides
// ONLY the value field (an inline label); the Apply button stays visible so
// Stop/Sleep/Standby (no setpoint) can still be applied.
function reflectStateArgFor(segSel, dataAttr, state, rowId, unitId, argId, extraId) {
  document.querySelectorAll(segSel).forEach((b) => b.classList.toggle('active', +b.dataset[dataAttr] === state));
  const row = document.getElementById(rowId), unit = document.getElementById(unitId);
  if (!row) return;
  const arg = document.getElementById(argId);
  if (state === STATE_VOLTAGE) { row.style.display = ''; unit.textContent = 'Voltage (mV)'; if (arg) arg.max = V_MAX_MV; }
  else if (state === STATE_IDLE || state === STATE_ACTIVE) { row.style.display = ''; unit.textContent = 'Current (mA)'; if (arg) arg.max = I_MAX_MA; }
  else { row.style.display = 'none'; }
  if (extraId) { const z = document.getElementById(extraId); if (z) z.style.display = state === STATE_VOLTAGE ? '' : 'none'; }
}
function reflectStateArg() {
  reflectStateArgFor('#bmStateSeg button', 'state', bmState, 'bmStateArgRow', 'bmArgUnit', 'bmStateArg', 'bmZSection');
}
function reflectBatchStateArg() {
  reflectStateArgFor('#bmBatchStateSeg button', 'bstate', bmBatchState, 'bmBatchStateArgRow', 'bmBatchArgUnit', 'bmBatchStateArg');
}

// Wires a power-state segmented-button selector: clicking a button saves the
// current arg-field value into that state's own memory (Idle/Active/Voltage
// each remember what the user last typed, independently), switches state,
// restores the new state's remembered value (or its default, first time),
// and reflects the UI. Shared by the single-board and batch selectors, each
// with its own state variable (via getState/setState) and its own memory.
function wireStateSeg(segSel, dataAttr, argId, getState, setState, reflect) {
  const memory = { [STATE_IDLE]: ARG_DEFAULT_IDLE_MA, [STATE_ACTIVE]: ARG_DEFAULT_ACTIVE_MA, [STATE_VOLTAGE]: ARG_DEFAULT_VOLTAGE_MV };
  document.querySelectorAll(segSel).forEach((b) =>
    b.addEventListener('click', () => {
      const prev = getState();
      const next = +b.dataset[dataAttr];
      setState(next);
      const arg = document.getElementById(argId);
      if (arg) {
        if (prev in memory) memory[prev] = +arg.value;
        if (next in memory) arg.value = memory[next];
      }
      reflect();
    }));
}
const boardSel = new Set(['0.0']);      // multi-select "ch.mux" keys
const bKey = (b) => `${b.channel}.${b.mux_port}`;
const keyTo = (k) => { const [c, m] = k.split('.').map(Number); return { channel: c, mux_port: m }; };

function boardMask() {
  const mask = [0, 0, 0, 0, 0, 0, 0, 0];
  for (const k of boardSel) { const { channel, mux_port } = keyTo(k); mask[channel] |= (1 << mux_port); }
  return mask;
}

// Channel-enable mask mirror. Single source of truth = state.channelMask,
// shared with the I²C-section control in app.js. Masked-off channels are
// dimmed + non-selectable in the grid and skipped by the select-all helpers.
const chEnabled = (ch) => !!((state.channelMask >> ch) & 1);

// Drop any selected boards (and move the single-board anchor off) channels the
// mask just disabled, so batch ops never reach a masked-off channel.
// Shared by the board and the HV-bit selections: `slot` names the anchor's
// position within its channel (mux_port / bit). Returns the (moved) anchor.
function pruneMasked(sel, primary, slot) {
  for (const k of [...sel]) if (!chEnabled(keyTo(k).channel)) sel.delete(k);
  if (chEnabled(primary.channel)) return primary;
  let ch = 0; while (ch < MUX_CHANNELS && !chEnabled(ch)) ch++;
  return { channel: ch < MUX_CHANNELS ? ch : 0, [slot]: 0 };
}
function pruneMaskedSelection() {
  boardPrimary = pruneMasked(boardSel, boardPrimary, 'mux_port');
}

// 8-bit channel-enable toggles. Rendered into the Boards card (#bmMaskBits),
// the HV grid (#hvMaskBits), and (imported by app.js) the I²C section
// (#i2cMaskBits) — all three mirror the shared state.channelMask.
export function renderMaskBits(containerId) {
  const el = $p(containerId); if (!el) return;
  el.innerHTML = '';
  for (let ch = 0; ch < MUX_CHANNELS; ch++) {
    const b = document.createElement('button');
    b.className = 'mask-bit' + (chEnabled(ch) ? ' on' : '');
    b.textContent = ch + 1;
    b.title = `Channel ${ch + 1} ${chEnabled(ch) ? 'enabled' : 'disabled'}`;
    b.addEventListener('click', () => {
      state.channelMask ^= (1 << ch);
      // state.maskChanged (app.js) re-renders every mirror and the I²C control;
      // fall back to a local refresh if app.js hasn't wired it yet.
      if (state.maskChanged) state.maskChanged();
      else { renderMaskBits(containerId); }
    });
    el.appendChild(b);
  }
}
function renderBoardMaskBits() { renderMaskBits('bmMaskBits'); }

// app.js calls this after any mask change (from any control) to keep the Boards
// card + HV grid mirrors and their grid grey-outs in sync.
state.renderBoardMask = () => {
  pruneMaskedSelection(); renderBoardMaskBits(); renderBoardGrid();
  pruneHvMaskedSelection(); renderMaskBits('hvMaskBits'); renderHvGrid();
};

/** Markup of the Boards card. source: design choice (DOM ids are wired in wireBoards). unit: HTML */
const BOARDS_HTML = `
  <div class="legend bm-legend">
    <span class="legend-item"><span class="dot on">P</span> present</span>
    <span class="legend-item"><span class="dot on">I</span> ISO</span>
    <span class="legend-item"><span class="dot on">T</span> TPS</span>
    <span class="legend-item"><span class="dot fault">F</span> fault</span>

    <span class="legend-item"><span class="dot absent">·</span> absent</span>
    <span class="legend-item"><span class="ps-chip ps-stop">STOP</span><span class="ps-chip ps-sleep">SLEEP</span><span class="ps-chip ps-standby">STBY</span><span class="ps-chip ps-idle">IDLE</span><span class="ps-chip ps-active">ACTIVE</span><span class="ps-chip ps-voltage">VOLT</span> power state</span>
    <span class="legend-item"><span class="ps-chip ps-dead">DEAD</span> marked dead (refused power)</span>
    <span class="legend-item"><span class="tile-fid legend-fid">#83</span> FID (physical filament number, what the dead list uses)</span>
    <span class="legend-item"><span class="tile-user legend-fid">U71</span> user number (scripts, ring position); <span class="tile-user moved legend-fid">yellow</span> = not the same as the FID</span>
    <span class="legend-item"><span class="ps-chip ps-lost">LOST</span> board stopped answering (retrying)</span>
    <span class="legend-item"><span class="ps-chip ps-dark">DARK</span> whole channel not answering</span>
    <span class="hint">Shift-click = block · Ctrl/Cmd-click = toggle</span>
  </div>
  <div class="row compact i2c-mask bm-mask" title="Host poll set — only enabled channels are read for INA219 V/I (and selectable). Set applies it host-side; enable CH7 to start polling it. The firmware always scans all 8 regardless. Shared with the I²C section below.">
    <span class="hint">channels enabled</span>
    <span id="bmMaskBits" class="i2c-mask-bits"></span>
    <button id="bmMaskGetBtn" class="xs mask-btn">Get</button>
    <button id="bmMaskSetBtn" class="xs mask-btn">Set</button>
  </div>
  <div class="row compact selection-toolbar">
    <span id="bmSelSummary" class="summary">1 selected</span>
    <button id="bmSelPresent" class="xs">All present</button>
    <button id="bmSelAll" class="xs" title="Select every board on enabled channels">All enabled</button>
    <button id="bmSelClear" class="xs">Clear</button>
  </div>
  <div id="bmGrid" class="board-grid"></div>

  <div class="batch-box">
    <div class="block-title">Batch (selected boards)</div>
    <div class="bm-btn-row">
      <button id="bmIsoOn" class="xs">ISO On</button>
      <button id="bmIsoOff" class="xs">ISO Off</button>
      <button id="bmTpsOn" class="xs">TPS On</button>
      <button id="bmTpsOff" class="xs">TPS Off</button>
      <button id="bmReadIna" class="xs">Read INA</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel">TPS mV <input id="bmTpsMv" type="number" min="0" max="15000" value="800" /></label>
      <button id="bmSetV" class="xs">Set V</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel">OCP mA <input id="bmOcp" type="number" min="0" max="4233" value="3200" /></label>
      <button id="bmSetOcp" class="xs">Set OCP</button>
    </div>
    <div class="block-title" style="margin-top:6px">Power state <span class="hint">Idle/Active → mA · Voltage → mV · applies to all selected</span></div>
    <div class="seg6" id="bmBatchStateSeg">
      <button data-bstate="1">Stop</button><button data-bstate="2">Sleep</button><button data-bstate="3">Standby</button>
      <button data-bstate="4">Idle</button><button data-bstate="5">Active</button><button data-bstate="6">Voltage</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel" id="bmBatchStateArgRow"><span id="bmBatchArgUnit">Current (mA)</span> <input id="bmBatchStateArg" type="number" min="0" value="1000" /></label>
      <button id="bmBatchApplyState" class="xs quick">Apply state (sel)</button>
    </div>
    <div class="block-title" style="margin-top:6px">Dead list <span class="hint">by FID · applies to all selected · a dead filament is refused any power</span></div>
    <div class="bm-set-row">
      <label class="numlabel bm-dead-reason">Reason <input id="bmDeadReason" type="text" placeholder="why (required to mark dead)" /></label>
    </div>
    <div class="bm-btn-row">
      <button id="bmDeadMark" class="xs" title="Mark every selected sub-board's filament DEAD (by FID), with the reason above">Mark dead (sel)</button>
      <button id="bmDeadClear" class="xs" title="Take every selected sub-board's filament off the dead list -- scripts and this GUI may then power it again">Clear dead (sel)</button>
    </div>
  </div>

  <div class="batch-box">
    <div class="block-title">Single board <span id="bmOneLabel" class="hint">CH1.1</span></div>
    <div class="bm-badges">
      <span>Present <span id="bmbPresent" class="b-badge">·</span></span>
      <span>TPS <span id="bmbTps" class="b-badge">·</span></span>
      <span>ISO <span id="bmbIso" class="b-badge">·</span></span>
      <span>Fault <span id="bmbFault" class="b-badge">·</span></span>
    </div>
    <div class="detail-top">
      <div class="metric"><span class="metric-label">Bus V</span><span id="bmOneV" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Current</span><span id="bmOneI" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Power</span><span id="bmOneP" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Load R</span><span id="bmOneR" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Temp · R/R0</span><span id="bmOneT" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">OCP</span><span id="bmOcpRead" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">OCP start</span><span id="bmStartOcpMetric" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">OCP delay</span><span id="bmDelayRead" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Slew</span><span id="bmSlewRead" class="metric-value">—</span></div>
    </div>
    <div class="bm-set-row" title="Filament resistance at room temperature (Ω). Temp is estimated from R(T)/R0 = −0.524 + 4.66e-3·T + 2.84e-7·T².">
      <label class="numlabel">R0 room Ω <input id="bmZR0" type="number" min="0.001" step="0.01" value="0.257" /></label>
      <span class="hint">used for the Temp estimate (K)</span>
    </div>
    <div class="bm-btn-row">
      <button id="bmOneIsoOn" class="xs">ISO On</button>
      <button id="bmOneIsoOff" class="xs">ISO Off</button>
      <button id="bmOneTpsOn" class="xs">TPS On</button>
      <button id="bmOneTpsOff" class="xs">TPS Off</button>
      <button id="bmOneReadIna" class="xs">Read INA</button>
    </div>
    <div class="block-title">Power state <span class="hint">Idle/Active → mA · Voltage → mV</span></div>
    <div class="seg6" id="bmStateSeg">
      <button data-state="1">Stop</button><button data-state="2">Sleep</button><button data-state="3">Standby</button>
      <button data-state="4">Idle</button><button data-state="5">Active</button><button data-state="6">Voltage</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel" id="bmStateArgRow"><span id="bmArgUnit">Current (mA)</span> <input id="bmStateArg" type="number" min="0" value="1000" /></label>
      <button id="bmApplyState" class="xs quick">Apply state</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel">OCP mA <input id="bmOneOcp" type="number" min="0" max="4233" value="1500" /></label>
      <button id="bmOneSetOcp" class="xs">Set OCP</button>
    </div>
    <div class="bm-set-row">
      <label class="numlabel">OCP delay
        <select id="bmOneOcpDelay"><option value="0">128 µs</option><option value="1">3.07 ms</option><option value="2">6.14 ms</option><option value="3">12.3 ms</option></select></label>
      <label class="numlabel">slew mV/µs
        <select id="bmOneSlew"><option value="0">1.25</option><option value="1" selected>2.5</option><option value="2">5</option><option value="3">10</option></select></label>
      <button id="bmOneVoutSr" class="xs">Apply VOUT_SR</button>
    </div>
    <div class="bm-set-row" title="ChStartupOcp 0x37 — OCP current floor applied at IDLE/ACTIVE turn-on. Global across the controller's channels.">
      <label class="numlabel">Startup OCP mA <input id="bmStartOcp" type="number" min="0" max="4233" value="4000" /></label>
      <button id="bmStartOcpSet" class="xs">Set</button>
      <button id="bmStartOcpGet" class="xs">Get</button>
      <span id="bmStartOcpRead" class="hint">—</span>
    </div>

    <div id="bmZSection">
      <div class="block-title">Impedance sweep</div>
      <div class="bm-set-row" title="Voltage-mode sweep from 0.8 V to End V in Step increments. Dwells at each step for thermal equilibrium, reads INA219, then fits + plots.">
        <label class="numlabel">end V <input id="bmZEndV" type="number" min="0.9" max="15" step="0.1" value="1.5" /></label>
        <label class="numlabel">step V <input id="bmZStepV" type="number" min="0.01" max="1" step="0.05" value="0.1" /></label>
        <label class="numlabel">dwell s <input id="bmZDwell" type="number" min="0.1" max="20" step="0.1" value="3" /></label>
        <button id="bmZMeasure" class="xs quick">Sweep</button>
      </div>
      <canvas id="bmZCanvas" class="adc-plot" width="320" height="170"></canvas>
      <div id="bmZFormula" class="z-formula"></div>
      <div id="bmZResult" class="summary"></div>
    </div>
  </div>
  <div id="bmStatus" class="summary"></div>`;

const bmMsg = (m) => setMsg('bmStatus', m);

// Shift-click rectangular block-select: given the drag anchor and the
// clicked cell (both {[rowKey]:_, [colKey]:_} shaped), selects every ENABLED
// row's cells in the rectangle between them into `sel` (a Set of "row.col"
// string keys), clearing any prior selection. Shared by the Boards matrix
// (channel × mux_port) and the HV grid (channel × bit) — same algorithm,
// different axis names; each grid's own ctrl-click/plain-click handling
// stays inline below since those genuinely differ (Boards selects + reads
// board info; HV grid's plain click doesn't select at all, it actuates the
// switch directly).
function selectRect(sel, anchor, cur, rowKey, colKey, isRowEnabled) {
  const r0 = Math.min(anchor[rowKey], cur[rowKey]), r1 = Math.max(anchor[rowKey], cur[rowKey]);
  const c0 = Math.min(anchor[colKey], cur[colKey]), c1 = Math.max(anchor[colKey], cur[colKey]);
  sel.clear();
  for (let r = r0; r <= r1; r++) { if (!isRowEnabled(r)) continue; for (let c = c0; c <= c1; c++) sel.add(`${r}.${c}`); }
}

// Tile DOM nodes, keyed by "channel.mux_port" -- created ONCE and updated in
// place on every subsequent render, never destroyed/recreated. This poll runs
// at 10 Hz; the previous version did grid.innerHTML='' + rebuild-from-scratch
// on every single call, which meant a click's mousedown/mouseup (routinely
// 50-150+ ms apart) had a real chance of straddling a rebuild -- the element
// under the cursor got swapped out mid-click and the browser drops the click
// entirely. That was the "selection often just doesn't work" bug. channel/
// mux_port are the tile's permanent identity (never change for a given grid
// position), so the click listener captures them once at creation and stays
// correct across every future content update.
const boardTiles = new Map();
// Builds one tile's fixed inner DOM structure ONCE (called only from the
// !tile branch below). Every sub-element referenced here is stored on the
// tile itself (tile._parts) so later renders update text/className in place
// -- see the innerHTML comment above renderBoardGrid() for why this has to
// go all the way down, not just at the outer tile level.
function buildTileParts(tile) {
  const head = document.createElement('span'); head.className = 'tile-head';
  const title = document.createElement('span'); title.className = 'tile-title';
  // FID = the physical filament number the backend (and the dead list) uses.
  const fid = document.createElement('span'); fid.className = 'tile-fid';
  const user = document.createElement('span'); user.className = 'tile-user';
  head.append(title, fid);
  const dots = document.createElement('span'); dots.className = 'tile-dots';
  const dotP = document.createElement('span'); dotP.className = 'dot';
  const dotI = document.createElement('span'); dotI.className = 'dot';
  const dotT = document.createElement('span'); dotT.className = 'dot';
  const dotF = document.createElement('span'); dotF.className = 'dot';
  dots.append(dotP, dotI, dotT, dotF);
  const measure = document.createElement('span'); measure.className = 'tile-measure';
  const dash = document.createElement('span'); dash.textContent = '—';
  const vSpan = document.createElement('span');
  const iSpan = document.createElement('span');
  measure.append(dash, vSpan, iSpan);
  const ps = document.createElement('span'); ps.className = 'ps-chip';
  tile.append(head, user, ps, dots, measure);
  tile._parts = { title, fid, user, ps, dotP, dotI, dotT, dotF, dash, vSpan, iSpan };
}

// Short power-state labels for the tile chip (full name in the tooltip).
/** Power-state name -> short label for the narrow board cells. source: design choice. unit: text */
const PS_SHORT = { STOP: 'STOP', SLEEP: 'SLEEP', STANDBY: 'STBY', IDLE: 'IDLE', 'IDLE(V)': 'IDLE V', ACTIVE: 'ACTIVE', VOLTAGE: 'VOLT' };

function renderBoardGrid() {
  const grid = $p('bmGrid'); if (!grid) return;
  let present = 0, tps = 0, iso = 0, fault = 0;
  // valid=false means that field's read failed (e.g. a board design with
  // the HV-current chip removed) -- the value itself is meaningless, so
  // render "unknown" (dashed/hatched), never a confident-looking off.
  const setDot = (el, on, ch, fa, valid = true) => {
    el.className = 'dot ' + (!valid ? 'unknown' : fa ? 'fault' : on ? 'on' : 'off');
    el.textContent = valid ? ch : '?';
  };
  for (const b of boardCache) {
    if (b.present) present++; if (b.tps_enabled) tps++; if (b.iso_enabled) iso++; if (b.tps_fault) fault++;
    const k = bKey(b);
    let tile = boardTiles.get(k);
    if (!tile) {
      tile = document.createElement('div');
      const channel = b.channel, muxPort = b.mux_port;   // fixed identity, captured once
      tile.addEventListener('click', (e) => {
        if (!chEnabled(channel)) return;                  // masked-off channel: non-selectable
        if (e.shiftKey) {
          // Rectangular block from the anchor (boardPrimary) to this cell —
          // selects every enabled board in channels [r0..r1] × ports [c0..c1].
          selectRect(boardSel, boardPrimary, { channel, mux_port: muxPort }, 'channel', 'mux_port', chEnabled);
          renderBoardGrid();                               // anchor stays put so the block can be re-dragged
        } else if (e.ctrlKey || e.metaKey) {
          if (boardSel.has(k)) boardSel.delete(k); else boardSel.add(k);
          boardPrimary = { channel, mux_port: muxPort };   // move anchor for the next shift-block
          renderBoardGrid();
        } else {
          boardSel.clear(); boardSel.add(k); boardPrimary = { channel, mux_port: muxPort };
          renderBoardGrid(); renderOneBoard(); readTpsRegs(); readStartupOcp();   // read OCP/delay/slew + startup OCP
        }
      });
      buildTileParts(tile);
      boardTiles.set(k, tile);
      grid.appendChild(tile);
    }
    // Dynamic failure (firmware 0x3E): a DARK channel and a LOST board are
    // not "absent" -- the firmware is probing them and will bring them back
    // to their commanded state. Say that, instead of blanking the cell.
    // Then: DEAD (backend dead mask -- refused any power, on purpose) is a
    // different thing from STOP (alive, just not started), so it gets its own
    // look; a live board is coloured by its power state.
    // A voltage IDLE: the firmware says VOLTAGE, the backend knows it is an
    // IDLE (b.idle_voltage) -- coloured as IDLE, named "IDLE(V)".
    const psName = b.power_state_name || null;
    const psClass = b.idle_voltage ? 'idle' : (psName ? psName.toLowerCase() : 'unknown');
    // UNREGULATED: the firmware lists it absent, but a direct read found its
    // output ON -- its real V/I are shown, never hidden behind "absent".
    const cls = b.gate_stuck ? 'gate-stuck' : b.channel_dark ? 'dark' : b.lost ? 'lost' : b.unregulated ? 'unregulated'
      : b.tps_fault ? 'fault' : b.dead ? 'dead'
      : b.present ? `present ps-${psClass}` : 'absent';
    tile.className = 'status-tile ' + cls + (boardSel.has(k) ? ' selected' : '')
      + (chEnabled(b.channel) ? '' : ' masked')
      + (b.channel === boardPrimary.channel && b.mux_port === boardPrimary.mux_port ? ' active' : '');
    const p = tile._parts;
    p.title.textContent = b.label;
    p.fid.textContent = b.fid == null ? '' : `#${b.fid}`;
    const user = b.fid == null ? null : userOfFid(b.fid);
    p.user.textContent = user == null ? '' : `U${user}`;
    p.user.classList.toggle('moved', user != null && user !== b.fid);
    p.ps.textContent = b.gate_stuck ? 'GATE ON' : b.channel_dark ? 'DARK' : b.lost ? 'LOST' : b.unregulated ? 'UNREG' : b.dead ? 'DEAD'
      : !b.present ? '' : (PS_SHORT[psName] || '?');
    p.ps.hidden = !b.gate_stuck && !b.channel_dark && !b.lost && !b.unregulated && !b.dead && !b.present;
    setDot(p.dotP, b.present, 'P');
    setDot(p.dotI, b.iso_enabled, 'I', false, b.iso_enabled_valid);
    setDot(p.dotT, b.tps_enabled, 'T', b.tps_fault, b.tps_enabled_valid);
    setDot(p.dotF, b.tps_fault, 'F', b.tps_fault, b.tps_fault_valid);
    // A lost/dark board's last V/I are not current -- show the failure instead.
    const showVi = (b.present || b.unregulated) && !b.lost && !b.channel_dark;
    p.dash.hidden = showVi; p.vSpan.hidden = !showVi; p.iSpan.hidden = !showVi;
    const secs = (ms) => (ms == null ? '?' : (ms / MS_PER_S).toFixed(ms < SECS_ONE_DECIMAL_BELOW_MS ? 1 : 0));
    p.dash.textContent = b.channel_dark ? 'dark' : b.lost ? `lost ${secs(b.lost_for_ms)}s` : '—';
    tile.title = b.gate_stuck
      ? `${b.label} (filament #${b.fid}): its MOSFET gate reads ON on BOTH feedback sources (165 Vg + TCA9554) `
        + 'with nothing commanded, across a force-open. '
        + (b.dead ? 'It is on the dead list, so it does not block HV (a pulled sub-board always reads ON).'
          : 'Emission/focus ON is refused until it reads off. If the sub-board is pulled, mark it dead.')
      : b.unregulated
      ? `${b.label} (filament #${b.fid}): the firmware lists it ABSENT, but a direct read finds its output ON `
        + `(${b.bus_mV} mV, ${b.current_mA} mA; commanded ${psName || '?'}). It is not being regulated -- `
        + 'the firmware rebuilds it to its commanded state; if this stays, STOP it.'
      : b.channel_dark
      ? `CH${b.channel + 1} is DARK: its mux stopped answering. The firmware probes it and restores every board when it returns.`
      : b.lost
        ? `${b.label} LOST for ${secs(b.lost_for_ms)} s (${b.probe_fails} failed probes, next in ${secs(b.next_probe_ms)} s). `
          + 'It is brought back to its commanded state when it answers.'
        : b.recovering ? `${b.label} recovering: back from a loss, returning to its commanded state (ACTIVE goes through IDLE first).`
        : b.dead ? `${b.label} (filament #${b.fid}) is marked DEAD${b.dead_reason ? `: ${b.dead_reason}` : ''}. `
          + 'The backend refuses to power it (STOP/SLEEP still allowed). Select it and press "Clear dead" (or use the dead-filament list) to use it again.'
        : b.present ? `${b.label} (filament #${b.fid}) — ${psName || 'power state unknown'}`
          + (b.power_state_src === 'backend' ? ' (last commanded; firmware did not report)' : '')
        : `${b.label}: no board answers here.`;
    tile.classList.toggle('recovering', !!b.recovering);
    if (showVi) {
      // null = not a reading (aged out / not measured) -- shown as a dash,
      // never as 0 V / 0 mA.
      p.vSpan.textContent = b.bus_mV == null ? '— V' : (b.bus_mV / MV_PER_V).toFixed(2) + ' V';
      p.iSpan.textContent = b.current_mA == null ? '— mA' : b.current_mA + ' mA';
    }
  }
  $p('bmSelSummary').textContent = `${boardSel.size} selected · ${present}P ${tps}T ${iso}I ${fault}F`;
}

onNumbers(renderBoardGrid);   // the user number on each tile

function renderOneBoard() {
  const b = boardCache.find((x) => x.channel === boardPrimary.channel && x.mux_port === boardPrimary.mux_port);
  $p('bmOneLabel').textContent = b ? b.label : `CH${boardPrimary.channel + 1}.${boardPrimary.mux_port + 1}`;
  const badge = (id, on, fault, valid = true) => {
    const e = $p(id); if (!e) return;
    e.className = 'b-badge ' + (!valid ? 'unknown' : fault ? 'fault' : on ? 'on' : 'off');
    e.textContent = !valid ? '?' : fault ? '!' : on ? '✓' : '·';
  };
  badge('bmbPresent', b && b.present);
  badge('bmbTps', b && b.tps_enabled, false, !b || b.tps_enabled_valid);
  badge('bmbIso', b && b.iso_enabled, false, !b || b.iso_enabled_valid);
  badge('bmbFault', b && b.tps_fault, b && b.tps_fault, !b || b.tps_fault_valid);
  const v = (b && b.present) ? b.bus_mV : null, i = (b && b.present) ? b.current_mA : null;
  $p('bmOneV').textContent = v != null ? (v / MV_PER_V).toFixed(3) + ' V' : '—';
  $p('bmOneI').textContent = i != null ? i + ' mA' : '—';
  const P = (v != null && i) ? (v * i / MVMA_PER_W) : null;                                     // P = V·I (W)
  $p('bmOneP').textContent = P != null ? P.toFixed(2) + ' W' : '—';
  // Below 0.1 W the V/I resistance (and the temperature derived from it) is
  // dominated by sense noise/offset, so report Load R and Temp as invalid.
  const R = (P != null && P >= R_MIN_POWER_W) ? (v / i) : null;                                          // R = V/I (Ω)
  $p('bmOneR').textContent = R != null ? R.toFixed(2) + ' Ω' : '—';
  const r0room = +$p('bmZR0').value;
  const T = R != null ? estimateTempK(R, r0room) : null;
  const ratio = (R != null && r0room > 0) ? R / r0room : null;
  $p('bmOneT').textContent = T != null ? `${Math.round(T)} K · ${ratio.toFixed(1)}` : '—';
}

// Tungsten filament temperature from R(T)/R0 = -0.524 + 4.66e-3·T + 2.84e-7·T²
// (T in K). Solve the quadratic for the positive root; R0 = room-temp resistance.
function estimateTempK(R, r0room) {
  if (!(R > 0) || !(r0room > 0)) return null;
  const ratio = R / r0room;
  const qa = TUNGSTEN_R_QUAD_PER_K2, qb = TUNGSTEN_R_LIN_PER_K, qc = TUNGSTEN_R_OFFSET - ratio;
  const disc = qb * qb - 4 * qa * qc;
  if (disc < 0) return null;
  const T = (-qb + Math.sqrt(disc)) / (2 * qa);
  return T > 0 ? T : null;
}

// Read the primary board's OCP threshold (reg 0x02) + VOUT_SR (reg 0x03) and
// display the OCP current, OCP delay, and slew rate the chip is actually using.
// Polled in the 2 s loop (silent=true → no "…" flash). On a failed/empty read we
// DON'T fall back to 0 (which would falsely show "off") — keep the last value
// while polling, or show "—" on an explicit (non-silent) read.
let tpsBusy = false;
async function readTpsRegs(silent) {
  if (!boardTargetConnected()) { for (const id of ['bmOcpRead', 'bmDelayRead', 'bmSlewRead']) $p(id).textContent = '—'; return; }
  if (tpsBusy) return;                  // never overlap (selection click vs poll)
  tpsBusy = true;
  try {
    if (!silent) for (const id of ['bmOcpRead', 'bmDelayRead', 'bmSlewRead']) { const e = $p(id); if (e) e.textContent = '…'; }
    const t = single();
    const ocp = await powerCmd('CH_READ_TPS_REGISTER', { ...t, reg: 0x02, width_bytes: 1 });
    const sr = await powerCmd('CH_READ_TPS_REGISTER', { ...t, reg: 0x03, width_bytes: 1 });
    const od = ocp.response && ocp.response.decoded, sd = sr.response && sr.response.decoded;
    if (od && od.value != null) {
      const ov = od.value & REG_BYTE_MASK;
      $p('bmOcpRead').textContent = (ov & IOUT_LIMIT_EN_MASK) ? Math.round((ov & IOUT_LIMIT_CODE_MASK) * OCP_MA_PER_CODE) + ' mA' : 'off';
    } else if (!silent) { $p('bmOcpRead').textContent = '—'; }
    if (sd && sd.value != null) {
      const sv = sd.value & REG_BYTE_MASK;
      $p('bmDelayRead').textContent = OCP_DELAY_LABELS[(sv >> 4) & VOUT_SR_SLEW_MASK];
      $p('bmSlewRead').textContent = SLEW_LABELS[sv & VOUT_SR_SLEW_MASK] + ' mV/µs';
    } else if (!silent) { $p('bmDelayRead').textContent = '—'; $p('bmSlewRead').textContent = '—'; }
  } finally { tpsBusy = false; }
}

// ---- filament impedance sweep ----------------------------------------------
// Voltage-mode scan 0.8→1.5 V (0.1 V step); dwell at each step for thermal
// equilibrium, read INA219, then least-squares fit V = a·I² + R0 and plot.
let zPoints = [], zFit = null;

// the fit model, typeset as MathML (native, offline LaTeX-quality). Symbolic
// when a/R0 are null, otherwise with the fitted values substituted.
function zMathML(a, R0) {
  const A = (a == null) ? '<mi>a</mi>' : `<mn>${a.toExponential(3)}</mn>`;
  const R = (R0 == null) ? '<msub><mi>R</mi><mn>0</mn></msub>' : `<mn>${R0.toFixed(3)}</mn>`;
  return `<math display="block"><mrow><mi>V</mi><mo>=</mo><mrow><mo>(</mo>`
    + `${A}<mo>&#8290;</mo><msup><mi>I</mi><mn>2</mn></msup><mo>+</mo>${R}<mo>)</mo></mrow>`
    + `<mo>&#8290;</mo><mi>I</mi></mrow></math>`;
}

function drawZ() {
  const c = $p('bmZCanvas'); if (!c) return;
  const ctx = c.getContext('2d'), W = c.width, H = c.height, pad = Z_PLOT_PAD_PX;
  ctx.clearRect(0, 0, W, H); ctx.fillStyle = '#070b0e'; ctx.fillRect(0, 0, W, H);
  if (!zPoints.length) return;
  const iMax = Math.max(...zPoints.map((p) => p.i)) * Z_AXIS_HEADROOM || 1;
  const vMax = Math.max(...zPoints.map((p) => p.v)) * Z_AXIS_HEADROOM || 1;
  const xPx = (i) => pad + (i / iMax) * (W - pad - Z_PLOT_MARGIN_PX);
  const yPx = (v) => H - pad - (v / vMax) * (H - pad - Z_PLOT_MARGIN_PX);
  ctx.strokeStyle = '#243038'; ctx.beginPath(); ctx.moveTo(pad, Z_PLOT_MARGIN_PX); ctx.lineTo(pad, H - pad); ctx.lineTo(W - Z_PLOT_MARGIN_PX, H - pad); ctx.stroke();
  ctx.fillStyle = '#8b97a0'; ctx.font = '9px monospace'; ctx.fillText('I (A)', W - Z_I_LABEL_RIGHT_PX, H - Z_I_LABEL_BOTTOM_PX); ctx.fillText('V', Z_V_LABEL_X_PX, Z_V_LABEL_Y_PX);
  if (zFit) {   // fitted curve V = (a·I² + R0)·I
    ctx.strokeStyle = '#f2c14e'; ctx.lineWidth = Z_FIT_LINE_WIDTH_PX; ctx.beginPath();
    for (let n = 0; n <= Z_FIT_SEGMENTS; n++) { const i = (n / Z_FIT_SEGMENTS) * iMax, v = (zFit.a * i * i + zFit.R0) * i; n ? ctx.lineTo(xPx(i), yPx(v)) : ctx.moveTo(xPx(i), yPx(v)); }
    ctx.stroke();
  }
  ctx.fillStyle = '#3fb6a0';
  for (const p of zPoints) { ctx.beginPath(); ctx.arc(xPx(p.i), yPx(p.v), 3, 0, 2 * Math.PI); ctx.fill(); }
}

async function measureImpedance() {
  if (!boardTargetConnected()) { $p('bmZResult').textContent = `Power ${pwTarget} not connected`; return; }
  const ch = boardPrimary.channel, mux = boardPrimary.mux_port;
  const dwell = Math.max(Z_DWELL_MIN_MS, Math.round((+$p('bmZDwell').value || Z_DWELL_DEFAULT_S) * MS_PER_S));   // seconds → ms
  const startMv = Z_START_MV;
  const endMv = Math.min(V_MAX_MV, Math.max(startMv + Z_MIN_SPAN_MV, Math.round((+$p('bmZEndV').value || Z_END_DEFAULT_V) * MV_PER_V)));
  const stepMv = Math.min(Z_STEP_MAX_MV, Math.max(Z_STEP_MIN_MV, Math.round((+$p('bmZStepV').value || Z_STEP_DEFAULT_V) * MV_PER_V)));   // step ≤ 1 V
  const setV = (mv) => postJ('/api/cmd', { controller: pwTarget, command: 'CH_SET_POWER_STATE', channel: ch, mux_port: mux, state: STATE_VOLTAGE, arg: mv });
  zPoints = []; zFit = null;
  $p('bmZMeasure').disabled = true;
  try {
    for (let mv = startMv; mv <= endMv; mv += stepMv) {
      await setV(mv);
      $p('bmZResult').textContent = `sweeping ${mv} mV… (dwell ${(dwell / MS_PER_S).toFixed(1)} s)`;
      await sleep(dwell);
      const r = await powerCmd('CH_GET_INA219', { target: 'single', channel: ch, mux_port: mux });
      const d = r.response && r.response.decoded;
      if (d && d.present && d.current_mA > 0) { zPoints.push({ v: d.bus_mV / MV_PER_V, i: d.current_mA / MA_PER_A }); drawZ(); }
    }
  } finally {
    // Back to STANDBY (the firmware's own 0.8 V detection floor) -- a ladder
    // state the backend tracks. Staying in VOLTAGE 800 mV looked the same on
    // the meter but was a manual mode nothing knew to clear.
    await postJ('/api/cmd', { controller: pwTarget, command: 'CH_SET_POWER_STATE', channel: ch, mux_port: mux, state: STATE_STANDBY, arg: 0 });
    $p('bmZMeasure').disabled = false;
  }
  if (zPoints.length < 3) { $p('bmZResult').textContent = `only ${zPoints.length} valid point(s) — enable ISO+TPS and check the board`; drawZ(); return; }
  // least-squares V = (a·I² + R0)·I — same fit as tests.js's calApi.fitR0
  // (the single-board Cal & Test panel below uses it directly); this sweep
  // predates that shared helper, kept its own inline copy until now.
  const n = zPoints.length;
  const { a, R0 } = calApi.fitR0(zPoints);
  zFit = { a, R0 };
  drawZ();
  $p('bmZFormula').innerHTML = zMathML(a, R0);
  $p('bmZResult').textContent = `R₀ ≈ ${R0.toFixed(3)} Ω · ${n} pts`;
}

// ChStartupOcp (0x37): host-configurable startup OCP current floor, applied at
// IDLE/ACTIVE turn-on. Global across the controller's channels. Firmware-ahead
// of build_command_payload, so routed via /api/cmd.
async function readStartupOcp() {
  if (!boardTargetConnected()) { $p('bmStartOcpRead').textContent = '—'; $p('bmStartOcpMetric').textContent = '—'; return; }
  const j = await postJ('/api/cmd', { controller: pwTarget, command: 'CH_STARTUP_OCP' });
  const raw = j.response && j.response.raw;
  if (raw && raw[0] === 0 && raw.length >= 3) {
    const ma = raw[1] | (raw[2] << BITS_PER_BYTE);
    $p('bmStartOcpRead').textContent = ma + ' mA';
    $p('bmStartOcpMetric').textContent = ma + ' mA';
    $p('bmStartOcp').value = ma;
  } else { $p('bmStartOcpRead').textContent = '—'; $p('bmStartOcpMetric').textContent = '—'; }
}

// fast=true → lightweight V/I-only read (?vi=1): MERGE the live bus_mV/current_mA/
// present into the existing cache instead of replacing it, so the numbers update
// at ~1 Hz without paying for the two bitmap round-trips (enable/fault/mux presence
// change rarely and come from the periodic full refresh). fast=false → full snapshot.
let boardGen = 0;   // bumped on every refresh + controller switch; stale responses drop
let lastKnownConn = false;   // debounces boardTargetConnected()'s transient reconnect blips
async function refreshBoards() {
  const conn = boardTargetConnected();
  if (!conn) {
    bmMsg(`Power ${pwTarget} not connected.`);
    // Only actually blank the matrix on a SUSTAINED disconnect (we were
    // connected as of the last call, now we're not) — boardTargetConnected()
    // flaps briefly on the RP2350 :3333 link's documented reconnect blip
    // (same root cause as the ok:false fix above), and blanking on every
    // blip was the real "whole row flickers" bug — this check ran before
    // board_snapshot() was even reached, so no amount of current_mA_valid/
    // present_valid/ok:false fixing downstream could ever have caught it.
    if (lastKnownConn) { boardCache = emptyBoards(); renderBoardGrid(); renderOneBoard(); }
    lastKnownConn = false;
    return;
  }
  lastKnownConn = true;
  const gen = ++boardGen, target = pwTarget;   // this call supersedes any in-flight one
  let j;
  // ONE source for the matrix and the ring: the backend's board monitor
  // (firmware 0x3D cache, no I2C, nothing sent while a run owns the board).
  // It already holds bitmap bits across a failed read, so this replaces the
  // cache wholesale -- no merging here, and no second request type.
  try { j = await (await fetch(`/api/board-snapshot?controller=${target}`)).json(); } catch (e) { noteFailure('power: refreshBoards', e); return; }
  // Drop the response if a newer refresh started or the user switched controllers
  // mid-flight — otherwise stale (e.g. Power 1) data lands after the switch to Power 2.
  if (gen !== boardGen || target !== pwTarget) return;
  // ok:false = no fresh data (monitor starting, link blip, or a run with the
  // push off): keep what is on screen and say why, rather than blanking.
  if (!j.ok) { bmMsg(j.error || 'snapshot failed'); return; }
  boardCache = (j.boards && j.boards.length) ? j.boards : emptyBoards();
  // heartbeat: snapshot age + the freshest board's own firmware age
  const bAges = boardCache.filter((b) => b.present && Number.isFinite(b.age_ms)).map((b) => b.age_ms);
  beat('boards', bAges.length ? (Number(j.age_ms) || 0) + Math.min(...bAges) : null);
  renderBoardGrid(); renderOneBoard();
  const lost = boardCache.filter((b) => b.lost).map((b) => b.label);
  const dark = j.dark_channels && j.dark_channels.length ? ` · DARK: CH${j.dark_channels.join(', CH')}` : '';
  bmMsg(`Power ${pwTarget} — ${boardCache.filter((b) => b.present).length}/64 present`
    + (lost.length ? ` · ⚠ ${lost.length} LOST (retrying): ${lost.slice(0, LOST_LIST_MAX).join(', ')}${lost.length > LOST_LIST_MAX ?' …' : ''}` : '')
    + dark + ` · current refresh ${pollHz()} Hz.`);
}
state.refreshBoards = refreshBoards;
// Resync the Emission/Focus enable buttons to the actual hardware state.
// Called by tests.js after any test run that may have changed HV state.
state.syncHvButtons = () => readHvStatus(true);

let connectedSet = {};
function boardTargetConnected() { return !!connectedSet[pwTarget]; }

const single = () => ({ target: 'single', channel: boardPrimary.channel, mux_port: boardPrimary.mux_port });
const batchExtra = () => ({ board_mask: boardMask() });

// VOUT_SR (TPS reg 0x03): read-modify-write OCP_DELAY[5:4] + slew[1:0] on one
// board. Register write is single-board only, so batch loops this per board.
async function voutSrOne({ channel, mux_port }, ocp, sr) {
  const rd = await powerCmd('CH_READ_TPS_REGISTER', { target: 'single', channel, mux_port, reg: 0x03, width_bytes: 1 });
  const cur = ((rd.response && rd.response.decoded && rd.response.decoded.value) || 0) & REG_BYTE_MASK;
  const next = (cur & ~VOUT_SR_FIELDS_MASK) | ((ocp << 4) & VOUT_SR_OCP_DELAY_MASK) | (sr & VOUT_SR_SLEW_MASK);
  const j = await powerCmd('CH_WRITE_TPS_REGISTER', { target: 'single', channel, mux_port, reg: 0x03, width_bytes: 1, value: next });
  return j.ok;
}

function wireBoards() {
  $p('boardsCard').innerHTML = BOARDS_HTML;
  clampNumberInputs($p('boardsCard'));
  // anchorFromSel: park the shift-block anchor on the lowest selected cell (or the
  // first enabled board) so a later shift-click starts from a real, visible origin.
  const anchorFromSel = () => {
    const ks = [...boardSel].sort();
    if (ks.length) { boardPrimary = keyTo(ks[0]); return; }
    let c = 0; while (c < MUX_CHANNELS && !chEnabled(c)) c++;
    boardPrimary = { channel: c < MUX_CHANNELS ? c : 0, mux_port: 0 };
  };
  $p('bmSelPresent').onclick = () => { boardSel.clear(); boardCache.forEach((b) => b.present && chEnabled(b.channel) && boardSel.add(bKey(b))); anchorFromSel(); renderBoardGrid(); };
  $p('bmSelAll').onclick = () => { boardSel.clear(); for (let c = 0; c < MUX_CHANNELS; c++) { if (!chEnabled(c)) continue; for (let m = 0; m < MUX_POSITIONS_PER_CHANNEL; m++) boardSel.add(`${c}.${m}`); } anchorFromSel(); renderBoardGrid(); };
  $p('bmSelClear').onclick = () => { boardSel.clear(); anchorFromSel(); renderBoardGrid(); };
  // Dead list from the matrix: the selected cells' FIDs (cells with no FID,
  // i.e. no filament mapped there, are left out and said so).
  const selectedFids = () => {
    const sel = boardCache.filter((b) => boardSel.has(bKey(b)));
    return { rows: sel.filter((b) => b.fid != null), unmapped: sel.filter((b) => b.fid == null).map((b) => b.label) };
  };
  // Ask the operator (one line per board), then POST the dead-list change for
  // those boards' FIDs. CANCELLED when they said no; otherwise postJ's reply.
  const cancelled = Symbol('cancelled');
  const confirmDeadChange = async (rows, body, line, question) => {
    const fids = rows.map((b) => b.fid).sort((a, b) => a - b);
    if (!confirm(question(fids.length, rows.map(line).join('\n')))) return cancelled;
    return postJ('/api/dead-fids', { ...body, fids });
  };
  const afterDeadChange = async () => {
    if (state.syncBackendDead) state.syncBackendDead();
    await refreshBoards();
  };
  $p('bmDeadMark').onclick = async () => {
    const { rows, unmapped } = selectedFids();
    if (!rows.length) { bmMsg('Mark dead: select one or more sub-boards first' + (unmapped.length ? ` (${unmapped.join(', ')} have no filament)` : '') + '.'); return; }
    const reason = $p('bmDeadReason').value.trim();
    if (!reason) { bmMsg('Mark dead: give a reason -- nothing clears a dead entry on its own, so it has to say why.'); return; }
    const r = await confirmDeadChange(rows, { op: 'add', reason },
      (b) => `${b.label} = FID ${b.fid}${b.dead ? ' (already dead)' : ''}`,
      (n, list) => `Mark ${n} filament(s) on P${pwTarget} DEAD?\n\n${list}\n\nReason: ${reason}\n\n`
        + 'The backend refuses any power to them until they are cleared.');
    if (r === cancelled) return;
    bmMsg(r && r.ok
      ? `Marked dead: ${r.added && r.added.length ? 'FID ' + r.added.join(', ') : 'nothing new (already dead)'}. Dead list: ${(r.dead || []).join(', ')}`
        + (unmapped.length ? ` · skipped (no filament): ${unmapped.join(', ')}` : '')
      : `Not marked: ${(r && r.error) || 'no reply'}`);
    if (r && r.ok) $p('bmDeadReason').value = '';
    await afterDeadChange();
  };
  $p('bmDeadClear').onclick = async () => {
    const { rows } = selectedFids();
    const dead = rows.filter((b) => b.dead);
    if (!dead.length) { bmMsg('Clear dead: none of the selected sub-boards is marked dead.'); return; }
    const r = await confirmDeadChange(dead, { op: 'remove' },
      (b) => `${b.label} = FID ${b.fid}: ${b.dead_reason || '(no reason recorded)'}`,
      (n, list) => `Clear ${n} filament(s) on P${pwTarget} from the dead list?\n\n${list}\n\n`
        + 'Every script and this GUI may then power them again.');
    if (r === cancelled) return;
    bmMsg(r && r.ok
      ? `Cleared: ${r.removed && r.removed.length ? 'FID ' + r.removed.join(', ') : 'nothing (already clear)'}. Dead list: ${(r.dead || []).join(', ') || 'empty'}`
      : `Not cleared: ${(r && r.error) || 'no reply'}`);
    await afterDeadChange();
  };
  // Channel-enable mask (mirror of the I²C-section control). Get = present scan
  // (its response reflects channel_mask back via app.js); Set = push the mask.
  renderBoardMaskBits();
  $p('bmMaskGetBtn').onclick = () => { if (state.i2cGetMask) state.i2cGetMask(); else refreshBoards(); };
  $p('bmMaskSetBtn').onclick = async () => {
    if (state.i2cSetMask) { state.i2cSetMask(); return; }
    const j = await postJ('/api/channel-mask', { mask: state.channelMask });
    bmMsg(j.ok === false ? (j.error || 'set mask failed') : 'channel mask set');
  };
  const run = async (p) => { const j = await p; bmMsg(j.ok ? 'ok' : (j.error || 'failed')); refreshBoards(); };
  // The matrix now shows the firmware's board cache for EVERY board (not only
  // CC-regulated ones), refreshed about once a second, so a live read needs no
  // special refresh path any more.
  const runLive = run;
  $p('bmIsoOn').onclick = () => run(powerCmd('CH_SET_ISO_ENABLE', { ...batchExtra(), enable: true }));
  $p('bmIsoOff').onclick = () => run(powerCmd('CH_SET_ISO_ENABLE', { ...batchExtra(), enable: false }));
  $p('bmTpsOn').onclick = () => run(powerCmd('CH_SET_TPS_ENABLE', { ...batchExtra(), enable: true }));
  $p('bmTpsOff').onclick = () => run(powerCmd('CH_SET_TPS_ENABLE', { ...batchExtra(), enable: false }));
  $p('bmReadIna').onclick = () => runLive(powerCmd('CH_GET_INA219', { ...batchExtra(), page_start: 0, max_entries: INA219_PAGE_MAX_ENTRIES }));
  $p('bmSetV').onclick = () => run(powerCmd('CH_SET_TPS_VOLTAGE', { ...batchExtra(), millivolts: Math.min(V_MAX_MV, +$p('bmTpsMv').value), enable_after_set: true }));
  $p('bmSetOcp').onclick = () => run(powerCmd('CH_SET_TPS_OCP_THRESHOLD', { ...batchExtra(), threshold_mA: Math.min(OCP_MAX_MA, +$p('bmOcp').value) }));
  $p('bmOneIsoOn').onclick = () => run(powerCmd('CH_SET_ISO_ENABLE', { ...single(), enable: true }));
  $p('bmOneIsoOff').onclick = () => run(powerCmd('CH_SET_ISO_ENABLE', { ...single(), enable: false }));
  $p('bmOneTpsOn').onclick = () => run(powerCmd('CH_SET_TPS_ENABLE', { ...single(), enable: true }));
  $p('bmOneTpsOff').onclick = () => run(powerCmd('CH_SET_TPS_ENABLE', { ...single(), enable: false }));
  $p('bmOneReadIna').onclick = () => runLive(powerCmd('CH_GET_INA219', single()));
  $p('bmOneSetOcp').onclick = async () => { await run(powerCmd('CH_SET_TPS_OCP_THRESHOLD', { ...single(), threshold_mA: Math.min(OCP_MAX_MA, +$p('bmOneOcp').value) })); readTpsRegs(); };
  // Power state (CH_SET_POWER_STATE 0x35) — routed via /api/cmd (firmware-ahead
  // of build_command_payload). Idle/Active carry mA; Voltage carries mV.
  wireStateSeg('#bmStateSeg button', 'state', 'bmStateArg',
    () => bmState, (v) => { bmState = v; }, reflectStateArg);
  $p('bmApplyState').onclick = async () => {
    const cap = bmState === STATE_VOLTAGE ? V_MAX_MV : I_MAX_MA;
    const arg = (bmState === STATE_IDLE || bmState === STATE_ACTIVE || bmState === STATE_VOLTAGE)
      ? Math.min(cap, Math.max(0, +$p('bmStateArg').value)) : 0;
    const j = await postJ('/api/cmd', { controller: pwTarget, command: 'CH_SET_POWER_STATE', channel: boardPrimary.channel, mux_port: boardPrimary.mux_port, state: bmState, arg });
    bmMsg(j.ok ? `${PS_NAME[bmState]}${arg ? ' @ ' + arg : ''} set` : (j.error || `${PS_NAME[bmState]} failed`));
    refreshBoards();
  };
  reflectStateArg();
  // Batch power state — one board-masked CH_SET_POWER_STATE for the selection.
  // The backend leaves dead boards out and sends the rest (reply: warning /
  // dead_skipped); it refuses the whole command if a board may not go to
  // ACTIVE (not at IDLE), and says which.
  wireStateSeg('#bmBatchStateSeg button', 'bstate', 'bmBatchStateArg',
    () => bmBatchState, (v) => { bmBatchState = v; }, reflectBatchStateArg);
  $p('bmBatchApplyState').onclick = async () => {
    const keys = [...boardSel];
    if (!keys.length) { bmMsg('no boards selected'); return; }
    const energising = bmBatchState === STATE_IDLE || bmBatchState === STATE_ACTIVE || bmBatchState === STATE_VOLTAGE;
    const cap = bmBatchState === STATE_VOLTAGE ? V_MAX_MV : I_MAX_MA;
    const arg = energising ? Math.min(cap, Math.max(0, +$p('bmBatchStateArg').value)) : 0;
    // Energising many boards at once can draw a lot of current — confirm.
    if (energising && keys.length > 1 &&
        !confirm(`Apply state ${bmBatchState}${arg ? ' @ ' + arg + (bmBatchState === STATE_VOLTAGE ? ' mV' : ' mA') : ''} to ${keys.length} boards on P${pwTarget}?`)) return;
    const btn = $p('bmBatchApplyState'); if (btn) btn.disabled = true;
    // One masked CH_SET_POWER_STATE for the whole selection (firmware loops the
    // mask internally) — one round-trip instead of one command per board.
    const j = await postJ('/api/cmd', { controller: pwTarget, command: 'CH_SET_POWER_STATE', board_mask: boardMask(), state: bmBatchState, arg });
    if (btn) btn.disabled = false;
    const sent = keys.length - (j.dead_skipped ? j.dead_skipped.length : 0);
    bmMsg(j.ok ? `${PS_NAME[bmBatchState]}${arg ? ' @ ' + arg : ''} → ${sent} board(s)` +
                 (j.warning ? ` · ${j.warning}` : '')
              : (j.error || `${PS_NAME[bmBatchState]} failed`));
    refreshBoards();
  };
  reflectBatchStateArg();
  $p('bmOneVoutSr').onclick = async () => {
    const ocp = (+$p('bmOneOcpDelay').value) & 0x03, sr = (+$p('bmOneSlew').value) & 0x03;
    const okv = await voutSrOne({ channel: boardPrimary.channel, mux_port: boardPrimary.mux_port }, ocp, sr);
    bmMsg(okv ? `VOUT_SR ← OCP delay ${ocp}, slew ${sr}` : 'VOUT_SR failed');
    readTpsRegs();
  };
  $p('bmStartOcpSet').onclick = async () => {
    const j = await postJ('/api/cmd', { controller: pwTarget, command: 'CH_STARTUP_OCP', set: true, threshold_mA: Math.min(OCP_MAX_MA, +$p('bmStartOcp').value) });
    bmMsg(j.ok ? 'startup OCP set' : (j.error || 'startup OCP failed')); readStartupOcp();
  };
  $p('bmStartOcpGet').onclick = readStartupOcp;
  $p('bmZMeasure').onclick = measureImpedance;
  $p('bmZR0').addEventListener('input', renderOneBoard);   // recompute Temp on R₀ change
  $p('bmZFormula').innerHTML = zMathML(null, null);   // symbolic until a sweep fits it
  renderBoardGrid();
}

// ---- HV card: grid + setpoint + monitor -------------------------------------
let hvDesired = [0, 0, 0, 0, 0, 0, 0, 0];
let hvFeedback = [0, 0, 0, 0, 0, 0, 0, 0];
const hvSel = new Set(['0.0']);
let hvPrimary = { channel: 0, bit: 0 };   // shift-block anchor (like boardPrimary)
let hvTest = null;   // Map "ch.b" → bool pass, from the last Toggle test switch-verify run
let hvTestAbort = false;   // set by the Quit button to stop a running Toggle test
const hvBit = (m, ch, b) => (m[ch] >> b) & 1;
// Drop selected HV bits (and move the anchor off) channels the mask just disabled.
function pruneHvMaskedSelection() {
  hvPrimary = pruneMasked(hvSel, hvPrimary, 'bit');
}

// Setpoint rows + enable buttons, rendered twice: the Direct Power Control HV
// card (suffix='') and index.html's "HV Control & Monitor" card (suffix='2').
// One template and one set of handlers (HV_SUFFIXES) -- only the ids differ.
/** Element-id suffixes of the two HV cards (Direct Power Control '' and index.html's '2'). source: index.html element ids. unit: id suffix */
const HV_SUFFIXES = ['', '2'];
function hvSetpointRowsHtml(suffix) {
  return `
    <div class="bm-set-row hv-set" title="Enter the magnitude — 70 sets −70 V (the output is negative). Set V maps the target through the calibrated LUT to a DS3502 wiper and writes it directly (no closed loop, no drift). Cal sweeps the wiper 0→127 and reads the measured V at each step to (re)build the LUT — enable Emission HV first.">
      <label class="numlabel"><span class="cap">Emission −V</span><input id="emVset${suffix}" type="number" min="0" max="350" value="0" /></label>
      <span id="emVmeas${suffix}" class="pot-est">—</span>
      <button id="emVsetBtn${suffix}" class="xs">Set V</button>
      <button id="emVcalBtn${suffix}" class="xs">Cal</button>
    </div>
    <div class="bm-set-row hv-set" title="Enter the magnitude — 70 sets −70 V (the output is negative). Set V maps the target through the calibrated LUT to a DS3502 wiper and writes it directly (no closed loop, no drift). Cal sweeps the wiper 0→127 and reads the measured V at each step to (re)build the LUT — enable Focus HV first.">
      <label class="numlabel"><span class="cap">Focus −V</span><input id="focVset${suffix}" type="number" min="0" max="495" value="0" /></label>
      <span id="focVmeas${suffix}" class="pot-est">—</span>
      <button id="focVsetBtn${suffix}" class="xs">Set V</button>
      <button id="focVcalBtn${suffix}" class="xs">Cal</button>
    </div>
    <div class="bm-set-row hv-set">
      <label class="numlabel" title="Emission current limit in mA (0–85.7). Written as the nearest DS3502 wiper step (~0.67 mA each); the step actually set is shown alongside."><span class="cap">Emission I mA</span><input id="dsEi${suffix}" type="number" min="0" max="85.7" step="0.1" value="0" /></label>
      <span id="dsEiEst${suffix}" class="pot-est">0.0 mA</span>
      <button id="dsSet${suffix}" class="xs">Set I</button>
      <button id="dsRead${suffix}" class="xs">Read</button>
    </div>`;
}
function hvEnableRowHtml(suffix) {
  return `
    <div class="hv-row">
      <span class="hv-en-group">
        <button id="hvEnEmOn${suffix}" class="xs hv-en-btn on-btn">Emission ON</button>
        <button id="hvEnEmOff${suffix}" class="xs hv-en-btn off-btn">Emission OFF</button>
      </span>
      <span class="hv-en-group">
        <button id="hvEnFocOn${suffix}" class="xs hv-en-btn on-btn">Focus ON</button>
        <button id="hvEnFocOff${suffix}" class="xs hv-en-btn off-btn">Focus OFF</button>
      </span>
    </div>
    <div id="dsStatus${suffix}" class="summary"></div>`;
}

/** Markup of the HV card. source: design choice (DOM ids are wired in wireHv). unit: HTML */
const HV_HTML = `
  <div class="batch-box">
    <div class="block-title">HV grid <button id="hvMonitor" class="xs">Monitor: ON</button> <span class="hint">click=toggle · shift/ctrl=multi</span></div>
    <div class="legend bm-legend">
      <span class="legend-item"><span class="dot on">1</span> on+verified</span>
      <span class="legend-item"><span class="dot off">0</span> off</span>
      <span class="legend-item"><span class="dot fault">!</span> mismatch</span>
      <span class="legend-item"><span class="hv-test pass">✓</span>/<span class="hv-test fail">✗</span> switch test</span>
      <span class="hint">click=toggle · shift=block · ctrl=multi</span>
    </div>
    <div class="row compact i2c-mask bm-mask" title="Host poll set — disabled channels are dimmed, non-selectable, and skipped by the Toggle test. Shared with the Boards matrix + I²C section. (Firmware always scans all 8; this is a host-side filter.)">
      <span class="hint">channels enabled</span>
      <span id="hvMaskBits" class="i2c-mask-bits"></span>
      <button id="hvMaskGetBtn" class="xs mask-btn">Get</button>
      <button id="hvMaskSetBtn" class="xs mask-btn">Set</button>
    </div>
    <div class="hv-row">
      <button id="hvSelTest" class="xs" title="HV switch toggle test — auto-tests EVERY bit on all ENABLED channels: toggle each switch ON with HV_SET_BIT verify → firmware reads the switch feedback back → ✓ pass / ✗ FAIL (dead/non-actuating switch), then back OFF. Masked channels are skipped. Run with HV voltage at 0 (this exercises the switch, not emission). (Tests the SWITCH; use I²C diagnostics 'Chip test' for the expander chip.)">Toggle test</button>
      <button id="hvSelTestStop" class="xs danger" title="Abort the running Toggle test (finishes the current switch, then stops)." disabled>Quit</button>
      <button id="hvTestClear" class="xs" title="Clear the Toggle test ✓/✗ marks from the grid.">Clear</button>
    </div>
    <div id="hvGrid" class="board-grid"></div>
    <div class="hv-row">
      <button id="hvSelOn" class="xs">Sel ON</button>
      <button id="hvSelOff" class="xs">Sel OFF</button>
      <button id="hvAllOff" class="xs">All OFF</button>
      <button id="hvRefresh" class="xs">Refresh</button>
      <label class="hw-override" title="Force mode: send force=true instead of verify=true when toggling bits. Use when the switch feedback is unreliable or the filament is shorted."><input type="checkbox" id="hvForce" /> Force</label>
    </div>
    <div class="hv-row" title="Software-timed pulse (RP2350 delayMicroseconds) — NOT the hardware-clocked PIO engine the Simple HV schedule card below uses. Its envelope is not precisely aligned to the real switch transition, so don't use this to time/measure pulse current — use Simple HV schedule + the STM32 per-pulse detector for that.">
      <label class="numlabel">Pulse µs <input id="hvPulseUs" type="number" min="1" value="100" /></label>
      <label class="numlabel" title="PostOnly: fire, no readback check. Pre+Post / Pre+Post+Level: reads the switch feedback before AND after the pulse and reports the actually-measured width + any bit that didn't actuate as commanded.">verify
        <select id="hvPulseVerify"><option value="0">PostOnly</option><option value="1">Pre+Post</option><option value="2">Pre+Post+Level</option></select>
      </label>
      <button id="hvPulse" class="xs">Fire pulse</button>
    </div>
    <div class="hv-row" title="Pulse-INDEPENDENT ADC ground truth: the STM32 sums N samples on-chip over the window and returns mean/min/max/rms/std over UART (no SPI, no pulse needed). At 1 MSPS, 1 ms = 1000 samples. Arms the ADC if idle.">
      <label class="numlabel">Window ms <input id="adcWinMs" type="number" min="0.1" max="100" step="0.1" value="1" /></label>
      <button id="adcWinBtn" class="xs">ADC summary</button>
    </div>
    <div id="hvStatus" class="summary"></div>
    <div id="adcWinStatus" class="summary"></div>
  </div>

  <div class="batch-box">
    <div class="block-title">HV setpoints <span class="hint">— LUT wiper (no drift)</span></div>
    ${hvSetpointRowsHtml('')}
    <div class="block-title" style="margin-top:6px">Direct wiper <span class="hint">— raw DS3502, debug (skips the LUT)</span></div>
    <div class="bm-set-row hv-set" title="Write the DS3502 wiper directly (0–127), skipping the calibrated LUT — for checking the pot and the HV supply. Watch the monitor's Emission V.">
      <label class="numlabel"><span class="cap">Em-V wiper</span><input id="evWiper" type="number" min="0" max="127" value="0" /></label>
      <span id="evWiperEst" class="pot-est">—</span>
      <button id="evWiperSet" class="xs">Set</button>
      <button id="evWiperGet" class="xs">Read</button>
    </div>
    <div class="bm-set-row hv-set" title="Write the DS3502 wiper directly (0–127), skipping the calibrated LUT. Watch the monitor's Focus V.">
      <label class="numlabel"><span class="cap">Foc-V wiper</span><input id="fvWiper" type="number" min="0" max="127" value="0" /></label>
      <span id="fvWiperEst" class="pot-est">—</span>
      <button id="fvWiperSet" class="xs">Set</button>
      <button id="fvWiperGet" class="xs">Read</button>
    </div>
    <div class="bm-set-row hv-set" title="Write the emission-current DS3502 wiper directly (0–127); the mA it corresponds to is shown alongside. HV setpoints above takes the value in mA.">
      <label class="numlabel"><span class="cap">Em-I wiper</span><input id="eiWiper" type="number" min="0" max="127" value="0" /></label>
      <span id="eiWiperEst" class="pot-est">—</span>
      <button id="eiWiperSet" class="xs">Set</button>
      <button id="eiWiperGet" class="xs">Read</button>
    </div>
    ${hvEnableRowHtml('')}
  </div>

  <div class="batch-box">
    <div class="block-title">HV monitor <span class="hint">— ADS1115</span></div>
    <div class="row wrap">
      <button id="adsRead" class="xs">Read</button>
      <label class="chk"><input id="adsAuto" type="checkbox" checked data-nostick /> Auto 10 Hz (2 Hz while a run is on)</label>
    </div>
    <div class="detail-top">
      <div class="metric"><span class="metric-label">1.2V ref</span><span id="adsRef" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Focus V</span><span id="adsFocus" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Emission I</span><span id="adsEmI" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Emission V</span><span id="adsEmV" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Emission HV</span><span id="hvEmStatus" class="metric-value">—</span></div>
      <div class="metric"><span class="metric-label">Focus HV</span><span id="hvFocStatus" class="metric-value">—</span></div>
      <div class="metric" title="Spellman output voltage (read-only, control2)"><span class="metric-label">Spellman V</span><span id="spKv" class="metric-value">—</span></div>
      <div class="metric" title="Spellman output current (read-only, control2)"><span class="metric-label">Spellman I</span><span id="spMa" class="metric-value">—</span></div>
      <div class="metric" title="Lesker gauge via raspberrypi5 / control2. Over the limit, or no reading: HV ON and ACTIVE/VOLTAGE are refused."><span class="metric-label">Vacuum</span><span id="vacP" class="metric-value">—</span></div>
      <div class="metric" title="GMC-300S Geiger counter (raspberrypi5:8771, read-only)"><span class="metric-label">Radiation</span><span id="gmcCpm" class="metric-value">—</span></div>
      <div class="metric" title="HV guard: STM32 (ms) + backend. Tripped = HV off and latched."><span class="metric-label">HV guard</span><span id="hvGuardState" class="metric-value">—</span></div>
    </div>
    <div id="hvGuardMsg" class="hw-status bad" hidden></div>
    <button id="hvGuardClear" class="xs" hidden title="The switch / vacuum was dealt with: clear the latch (HV stays off; turn it on again yourself)">Clear HV guard latch</button>
    <label class="chk vac-debug" title="Debug mode for the vacuum gauge. On: a MISSING reading is ignored (HV ON / ACTIVE allowed, no trip) -- only while you know the vacuum is good. Off: no reading for 10 s = HV off, all heating to SLEEP, latched. A reading over the limit trips either way. Saved on the backend."><input autocomplete="off" type="checkbox" id="vacDebug" data-nostick /> Vacuum debug (ignore a missing reading)</label>
    <div id="adsStatus" class="summary"></div>
  </div>

  <div class="batch-box sb-test">
    <div class="block-title" title="Runs a calibration/test on ONE chosen board — pick the Power controller and channel.position below. Per-board version of the Calibration & Test suite.">Single-board Cal &amp; Test <span class="hint">ⓘ</span></div>
    <div class="row compact sb-target">
      <span class="hint">Power</span>
      <div class="seg sm" id="sbCtrlSeg">
        <button class="seg-btn active" data-sbctrl="1">P1</button>
        <button class="seg-btn" data-sbctrl="2">P2</button>
      </div>
      <label class="numlabel">CH<select id="sbCh">${[1, 2, 3, 4, 5, 6, 7, 8].map((n) => `<option>${n}</option>`).join('')}</select></label>
      <span class="sb-dot">.</span>
      <label class="numlabel">pos<select id="sbPos">${[1, 2, 3, 4, 5, 6, 7, 8].map((n) => `<option>${n}</option>`).join('')}</select></label>
    </div>
    <div class="seg sm" id="sbSeg">
      <button class="seg-btn active" data-sb="2" title="Emission current — fire one pulse on the selected board and read the per-pulse measurement (net Ie = plateau − bg — the plateau MEAN, not the single-sample peak, which is noise). Set heating current + emission voltage manually first.">Emis I</button>
      <button class="seg-btn" data-sb="3" title="Emission calibration — sweep heating voltage (mV), read per-pulse emission current at each step, plot + save the curve. Set emission V manually first.">Calib</button>
      <button class="seg-btn" data-sb="4" title="Impedance sweep — voltage sweep, plots V-I, fit R₀">Imped</button>
    </div>
    <div class="sb-params" id="sbP2">
      <label class="numlabel">pulse µs<input id="sb2Width" type="number" min="1" max="100000" value="1000" /></label>
      <span class="hint">set heat mA + emission V manually first</span>
    </div>
    <div class="sb-params" id="sbP3" hidden>
      <label class="numlabel">from mV<input id="sb3From" type="number" min="0" max="15000" step="100" value="800" /></label>
      <label class="numlabel">to mV<input id="sb3To" type="number" min="0" max="15000" step="100" value="3000" /></label>
      <label class="numlabel">step mV<input id="sb3Step" type="number" min="10" max="5000" step="50" value="100" /></label>
      <label class="numlabel">settle ms<input id="sb3Settle" type="number" min="0" max="5000" value="200" /></label>
      <span class="hint">set emission V manually first</span>
    </div>
    <div class="sb-params" id="sbP4" hidden>
      <label class="numlabel">end mV<input id="sb4End" type="number" min="900" max="15000" step="50" value="1500" /></label>
      <label class="numlabel">step mV<input id="sb4Step" type="number" min="20" max="2000" step="20" value="100" /></label>
      <label class="numlabel">dwell s<input id="sb4Dwell" type="number" min="0.1" max="20" step="0.1" value="1.5" /></label>
    </div>
    <div class="hv-row">
      <button id="sbRun" class="xs quick">Run</button>
      <button id="sbAbort" class="xs" disabled>Abort</button>
    </div>
    <canvas id="sbPlot" class="adc-plot" width="320" height="140" hidden></canvas>
    <div id="sbResult" class="summary"></div>
  </div>`;

// A DS3502 write can come back HTTP 502 (the STM32's UART/I2C momentarily busy,
// e.g. with an ADS1115 monitor read). Retry with backoff instead of surfacing
// the transient.
async function ds3502SetRetry(ch, wiper, label) {
  let j;
  for (let i = 0; i < DS3502_SET_ATTEMPTS; i++) {
    j = await postJ('/api/stm32/ds3502-set', { controller: masterId(), ch, wiper });
    if (j.ok || j.status !== HTTP_STATUS_BAD_GATEWAY) return j;     // only retry the busy-bus 502
    hvFb(`${label}: HV loop busy on I²C, retrying ${i + 1}/${DS3502_SET_ATTEMPTS}…`);
    await sleep(DS3502_SET_RETRY_MS);
  }
  return j;
}

function renderHvGrid() {
  const grid = $p('hvGrid'); if (!grid) return;
  grid.innerHTML = '';
  let on = 0, mm = 0;
  for (let ch = 0; ch < MUX_CHANNELS; ch++) for (let b = 0; b < MUX_POSITIONS_PER_CHANNEL; b++) {
    const d = hvBit(hvDesired, ch, b), f = hvBit(hvFeedback, ch, b), mis = d !== f;
    if (d) on++; if (mis && chEnabled(ch)) mm++;
    const k = `${ch}.${b}`;
    const tile = document.createElement('div');
    const tested = hvTest && hvTest.has(k);
    const mark = tested ? hvTest.get(k) : undefined;     // true=pass · false=real fail · 'err'=inconclusive
    const testPass = mark === true, testErr = mark === 'err', testStuck = mark === 'stuck';
    // A switch that will not release must never carry the pass tick: that tile
    // also shows "!" for its desired/feedback mismatch, and ✓ beside ! reads as
    // "tested fine" for the worse of the two failures.
    const glyph = testPass ? '✓' : testStuck ? '⭘' : testErr ? '⚠' : '✗';
    const word = testPass ? 'OK'
      : testStuck ? 'STUCK ON — actuated but did not release; the grid is still connected'
      : testErr ? 'INCONCLUSIVE (link busy/timeout — re-run)' : 'FAILED (did not actuate)';
    tile.className = 'status-tile ' + (mis ? 'fault' : d ? 'present' : 'absent') + (hvSel.has(k) ? ' selected' : '')
      + (chEnabled(ch) ? '' : ' masked')
      + (mark === false || testStuck ? ' test-fail' : testErr ? ' test-err' : '');
    tile.innerHTML = `<span class="tile-title">C${ch + 1}.${b + 1}</span><span class="hv-state">${mis ? '!' : d}</span>`
      + (tested ? `<span class="hv-test ${testPass ? 'pass' : testErr ? 'err' : 'fail'}" title="switch verify ${word}">${glyph}</span>` : '');
    tile.title = `CH${ch + 1} bit ${b + 1} — desired ${d}, feedback ${f}`
      + (tested ? ` · switch test ${testPass ? 'PASS' : testStuck ? 'STUCK ON (did not release)'
                                     : testErr ? 'INCONCLUSIVE' : 'FAIL (did not actuate)'}` : '');
    tile.addEventListener('click', (e) => {
      if (!chEnabled(ch)) return;                        // masked channel: non-interactive
      if (e.shiftKey) {
        // rectangular block from the anchor to this cell (enabled channels only)
        selectRect(hvSel, hvPrimary, { channel: ch, bit: b }, 'channel', 'bit', chEnabled);
        renderHvGrid();
      } else if (e.ctrlKey || e.metaKey) {
        hvSel.has(k) ? hvSel.delete(k) : hvSel.add(k);
        hvPrimary = { channel: ch, bit: b };
        renderHvGrid();
      } else {
        hvPrimary = { channel: ch, bit: b };
        hvSetBit(ch, b, !d);                             // plain click still actuates the switch
      }
    });
    grid.appendChild(tile);
  }
  // HV grid refreshes once every POLL_PHASES base ticks (see pollPower), not every tick.
  const hvRefreshS = ((pollMs() * POLL_PHASES) / MS_PER_S).toFixed(1) + ' s';
  const s = $p('hvStatus'); if (s) s.textContent = `${on}/64 on · ${mm} mismatch${hvMonitorOn ? ' · refresh ' + hvRefreshS : ' · monitor off'}`;
}

// Monitor gates the periodic HV feedback read — OFF = no SCK/LOAD activity from
// the GUI (so a scope sees a quiet bus). A manual Refresh still forces a read.
let hvMonitorOn = true;
// Suppress periodic (non-forced) refreshHv calls while an optimistic force-write
// is in flight, so the stale server snapshot doesn't flicker the tile back.
let hvForcePending = 0;
async function refreshHv(force) {
  if (!boardTargetConnected() || (!hvMonitorOn && !force)) { return; }
  if (!force && hvForcePending > 0) { return; }   // optimistic write in flight — skip
  let j; try { j = await (await fetch(`/api/hv-snapshot?controller=${pwTarget}`)).json(); } catch (e) { noteFailure('power: refreshHv', e); return; }
  if (j.ok) { hvDesired = j.desired; hvFeedback = j.feedback; renderHvGrid(); }
}
function hvForceChecked() { const el = $p('hvForce'); return !!(el && el.checked); }
async function hvSetBit(ch, b, val) {
  const force = hvForceChecked();
  const extra = force ? { channel: ch, bit: b, value: val, force: true }
                      : { channel: ch, bit: b, value: val, verify: true };
  if (force) {
    // Optimistic update: flip the local desired bit and re-render immediately.
    // Suppress periodic refreshHv until the command lands and we re-sync.
    if (val) hvDesired[ch] |=  (1 << b);
    else     hvDesired[ch] &= ~(1 << b);
    renderHvGrid();
    hvForcePending++;
    powerCmd('HV_SET_BIT', extra).then(() => refreshHv(true)).finally(() => { hvForcePending = Math.max(0, hvForcePending - 1); });
  } else {
    await powerCmd('HV_SET_BIT', extra);
    await refreshHv(true);
  }
}
function hvSelMask() { const m = [0, 0, 0, 0, 0, 0, 0, 0]; for (const k of hvSel) { const [c, b] = k.split('.').map(Number); m[c] |= (1 << b); } return m; }
async function hvSelSet(val) {
  const force = hvForceChecked();
  if (force) {
    // Optimistic update for all selected bits at once, then send commands serially.
    for (const k of hvSel) {
      const [c, b] = k.split('.').map(Number);
      if (val) hvDesired[c] |=  (1 << b);
      else     hvDesired[c] &= ~(1 << b);
    }
    renderHvGrid();
    hvForcePending++;
    try {
      for (const k of hvSel) {
        const [c, b] = k.split('.').map(Number);
        await powerCmd('HV_SET_BIT', { channel: c, bit: b, value: val, force: true });
      }
      await refreshHv(true);
    } finally { hvForcePending = Math.max(0, hvForcePending - 1); }
  } else {
    for (const k of hvSel) {
      const [c, b] = k.split('.').map(Number);
      await powerCmd('HV_SET_BIT', { channel: c, bit: b, value: val, verify: true });
    }
    await refreshHv(true);
  }
}
// Pause/resume the target controller's background PING. The toggle test fires
// ~2 round-trips per switch on the shared bridge socket; without this they'd
// queue behind the 1 Hz PING (and its slow replies), so per-bit latency jitters.
const pollPause = (paused) => postJ('/api/poll-pause', { controller: pwTarget, paused });

// A transient (retryable) failure is a transport timeout or the device-busy
// mailbox status — NOT a real VERIFY_FAIL. VERIFY_FAIL means the switch didn't
// actuate (a genuine dead chip), which must be marked ✗ immediately, never
// retried away. No decoded status ⇒ the request timed out at the transport.
function hvCmdTransient(r) {
  if (r.ok) return false;
  const st = r.response && r.response.status;
  if (!st) return true;            // no status frame ⇒ transport timeout/error
  return st === 'BUSY';            // device mailbox momentarily busy
}

// Retry a power command ONLY on the transient busy/timeout (up to 4×, 200 ms
// apart). A real device status (VERIFY_FAIL, etc.) returns on the first try.
async function powerCmdRetry(command, extra) {
  let r;
  for (let i = 0; i < 4; i++) {
    r = await powerCmd(command, extra);
    if (!hvCmdTransient(r)) break;
    await sleep(POWER_CMD_RETRY_MS);
  }
  return r;
}

// Deterministic switch read. The firmware's own HV_SET_BIT verify reads the 165
// switch-SENSE line the instant after latching the 595, racing the switch's
// physical settling — so a marginal switch verifies differently run-to-run. We
// can't add the settle in firmware (it lives in the core-1 verify chain on a
// tight stack), so we do it on the HOST: force-write the bit (write-mode 2 — no
// firmware verify, no fault/clear), wait HV_SETTLE_MS, then force a FRESH 165
// read and fetch the byte. Returns the read-back bit (0/1), or null on a
// transport error or when the settle time (ct/defaults.py HV_SETTLE_MS, via
// /api/defaults) cannot be read (→ inconclusive).
async function hvForceReadBit(c, b, value) {
  const d = await rigDefaults();
  if (!d || !Number.isFinite(d.hv_settle_ms)) return null;
  const w = await powerCmdRetry('HV_SET_BIT', { channel: c, bit: b, value, force: true });
  if (!w.ok) return null;
  await sleep(d.hv_settle_ms);                            // host-side settle the firmware lacks
  const rf = await powerCmdRetry('HV_REFRESH_FEEDBACK', { channel: c });  // fresh 165 read
  if (!rf.ok) return null;
  const g = await powerCmdRetry('HV_GET_ALL_BYTES', {});
  const fb = g.ok && g.response && g.response.decoded && g.response.decoded.feedback;
  if (!fb) return null;
  return (fb[c] >> b) & 1;
}

// Switch-verify test: auto-test EVERY bit on all ENABLED channels. For each
// switch we force it ON and read the 165 sense back TWICE after a host settle
// (hvForceReadBit), then restore it OFF. A switch is ✓ only if both settled
// reads say "actuated", ✗ if both say "not actuated" (a real dead switch), and
// ⚠ inconclusive if the two reads disagree (genuinely flaky/marginal) or a
// transport error prevented a read. The PING is paused for the run. No firmware
// change — the settle that the firmware verify lacks is applied host-side.
async function hvSwitchTest() {
  if (!boardTargetConnected()) { $p('hvStatus').textContent = 'connect the target controller first'; return; }
  const keys = [];
  for (let c = 0; c < MUX_CHANNELS; c++) { if (!chEnabled(c)) continue; for (let b = 0; b < MUX_POSITIONS_PER_CHANNEL; b++) keys.push(`${c}.${b}`); }
  if (!keys.length) { $p('hvStatus').textContent = 'all channels masked off — enable a channel first'; return; }
  const nch = keys.length / MUX_POSITIONS_PER_CHANNEL;
  if (!confirm(`Toggle test exercises every HV switch on ${nch} enabled channel(s) of P${pwTarget} (${keys.length} switches, ON→settled read-back→OFF). Best run with HV voltage at 0. Continue?`)) return;
  hvTest = new Map();
  hvTestAbort = false;
  const btn = $p('hvSelTest'); if (btn) btn.disabled = true;
  const stop = $p('hvSelTestStop'); if (stop) stop.disabled = false;
  const fails = [], inconc = [], stuck = [];
  let aborted = false, allOff = null;
  await pollPause(true);
  try {
    let i = 0;
    for (const k of keys) {
      if (hvTestAbort) { aborted = true; break; }
      if (i++ % TOGGLE_TEST_REPAUSE_EVERY === 0) pollPause(true);                 // re-arm the auto-expiring pause on long runs
      const [c, b] = k.split('.').map(Number);
      $p('hvStatus').textContent = `toggle test CH${c + 1}.${b + 1}… (${hvTest.size + 1}/${keys.length})`;
      const s1 = await hvForceReadBit(c, b, true);       // settled read #1
      const s2 = await hvForceReadBit(c, b, true);       // settled read #2 (must agree)
      // Restore off AND CHECK IT LANDED. This return used to be discarded, so a
      // switch that actuates ON reliably but will not RELEASE scored a clean ✓
      // -- while the same tile showed "!" for its desired/feedback mismatch,
      // because the switch was still closed. Tick plus warning on one tile, and
      // the tick is the one people read. Not releasing is the worse failure of
      // the two: it leaves the grid connected.
      const off = await hvForceReadBit(c, b, false);
      let mark;   // true=pass · false=real dead · 'stuck'=won't release · 'err'=inconclusive
      if (s1 === null || s2 === null) { mark = 'err'; inconc.push(`CH${c + 1}.${b + 1}`); }
      else if (s1 === 1 && s2 === 1) {                   // actuated — did it release?
        if (off === 0) mark = true;
        else if (off === 1) { mark = 'stuck'; stuck.push(`CH${c + 1}.${b + 1}`); }
        else { mark = 'err'; inconc.push(`CH${c + 1}.${b + 1}`); }   // release unconfirmed
      }
      else if (s1 === 0 && s2 === 0) { mark = false; fails.push(`CH${c + 1}.${b + 1}`); }  // consistently dead
      else { mark = 'err'; inconc.push(`CH${c + 1}.${b + 1}`); }   // reads disagree → flaky/marginal
      hvTest.set(k, mark);
      renderHvGrid();
    }
  } finally {
    // Whatever happened above (abort, a lost reply mid-toggle): every switch on
    // this controller open, confirmed from the 165 read-back.
    allOff = await postJ('/api/hv-all-off', { controllers: [pwTarget], reason: 'toggle test end' });
    await pollPause(false);                              // always resume the PING
  }
  if (btn) btn.disabled = false;
  if (stop) stop.disabled = true;
  await refreshHv(true);
  const done = hvTest.size;
  const ok = done - fails.length - inconc.length - stuck.length;
  const parts = [];
  // STUCK first: a switch that will not release leaves the grid connected, so
  // it outranks one that never closed.
  if (stuck.length) parts.push(`STUCK ON ${stuck.join(' ')} (actuated but did NOT release — grid still connected)`);
  if (fails.length) parts.push(`FAILED ${fails.join(' ')} (did not actuate)`);
  if (inconc.length) parts.push(`INCONCLUSIVE ${inconc.join(' ')} (link busy or flaky switch — re-run)`);
  if (!(allOff && allOff.ok)) parts.unshift(`⚠ switches NOT confirmed OFF at the end: ${(allOff && allOff.error) || 'no reply'}`);
  $p('hvStatus').textContent = aborted
    ? `toggle test ABORTED at ${done}/${keys.length}${parts.length ? ' · ' + parts.join(' · ') : ''}`
    : parts.length
      ? `toggle test: ${ok}/${done} ok · ${parts.join(' · ')}`
      : `toggle test: all ${keys.length} switch(es) verified ✓`;
}

// ---- constants (second half) ----
import { MV_PER_V, US_PER_MS, HEX_RADIX, DS3502_WIPER_MAX, SHV_NO_FILAMENT, SHV_VERIFY_MISMATCH_US } from './ct/constants.js';
import { BITS_PER_BYTE, MA_PER_A } from './shared_constants.js';
/** ms per second, for s <-> ms conversions in this half. source: SI. unit: ms/s */
const HV_MS_PER_S = 1000;
/** STM32 ADC window sample rate: 1 MSPS = 1000 samples per ms. source: STM32 hsadc config (1 MSPS). unit: samples/ms */
const ADC_SAMPLES_PER_MS = 1000;
/** Smallest ADC window the field accepts. source: design choice. unit: ms */
const ADC_WIN_MIN_MS = 0.1;
/** HTTP status the backend returns when the STM32 UART is busy. source: backend /api/stm32/hv-enable busy-bus reply. unit: HTTP status */
const HTTP_STATUS_BAD_GATEWAY = 502;
/** Wait between hv-enable retries; one STM32 firmware ACK window. source: STM32 firmware ACK window (250 ms). unit: ms */
const HV_ENABLE_RETRY_MS = 250;
/** ADS auto-read period while no schedule runs. source: design choice. unit: ms */
const ADS_AUTO_POLL_MS = 100;
/** Per-board test: longest wait for an HV setpoint to settle. source: design choice. unit: ms */
const SB_HV_WAIT_TIMEOUT_MS = 8000;
/** Per-board test: HV settle pause after writing the LUT wiper. source: design choice. unit: ms */
const SB_HV_SETTLE_MS = 600;
/** Per-board test: default steady-state wait timeout. source: design choice. unit: ms */
const SB_STEADY_TIMEOUT_MS = 12000;
/** Emission-voltage gate: minimum tolerance. source: design choice. unit: V */
const SB_EMV_TOL_MIN_V = 8;
/** Gate tolerance as a fraction of the target (emission V and heating mA). source: design choice. unit: fraction of target */
const SB_TOL_FRAC = 0.05;
/** Emission-voltage gate: minimum plateau band. source: design choice. unit: V */
const SB_EMV_BAND_MIN_V = 3;
/** Emission-voltage gate: plateau band as a fraction of the target. source: design choice. unit: fraction of target */
const SB_EMV_BAND_FRAC = 0.02;
/** Emission-voltage gate timeout (HV ramps take seconds). source: design choice. unit: ms */
const SB_EMV_TIMEOUT_MS = 15000;
/** Heating-current gate: minimum tolerance. source: design choice. unit: mA */
const SB_HEAT_TOL_MIN_MA = 15;
/** Heating-current gate: minimum plateau band. source: design choice. unit: mA */
const SB_HEAT_BAND_MIN_MA = 8;
/** Heating-current gate: plateau band as a fraction of the target. source: design choice. unit: fraction of target */
const SB_HEAT_BAND_FRAC = 0.03;
/** Heating-current gate timeout. source: design choice. unit: ms */
const SB_HEAT_TIMEOUT_MS = 10000;
/** Default pulse width for the per-board emission/calibration shots. source: design choice. unit: us */
const SB_PULSE_WIDTH_DEFAULT_US = 1000;
/** Calibration sweep default start voltage. source: design choice. unit: mV */
const SB_CALIB_FROM_MV_DEFAULT = 800;
/** Calibration sweep default end voltage. source: design choice. unit: mV */
const SB_CALIB_TO_MV_DEFAULT = 3000;
/** Calibration sweep default step. source: design choice. unit: mV */
const SB_CALIB_STEP_MV_DEFAULT = 100;
/** Calibration sweep default settle time per level. source: design choice. unit: ms */
const SB_CALIB_SETTLE_MS_DEFAULT = 200;
/** Float slack so the sweep's last level is included. source: design choice. unit: mV */
const SB_SWEEP_EPS_MV = 1e-6;
/** Impedance sweep start voltage. source: design choice. unit: mV */
const SB_IMP_START_MV = 800;
/** Impedance sweep default end voltage. source: design choice. unit: mV */
const SB_IMP_END_MV_DEFAULT = 1500;
/** Impedance sweep default step. source: design choice. unit: mV */
const SB_IMP_STEP_MV_DEFAULT = 100;
/** Impedance sweep shortest allowed dwell. source: design choice. unit: ms */
const SB_IMP_DWELL_MIN_MS = 100;
/** Impedance sweep default dwell per step. source: design choice. unit: s */
const SB_IMP_DWELL_S_DEFAULT = 1.5;
/** LUT calibration: number of wiper steps. source: design choice. unit: steps */
const HV_LUT_CAL_STEPS = 10;
/** LUT calibration: settle time per step. source: design choice. unit: ms */
const HV_LUT_CAL_SETTLE_MS = 700;
/** Max pulse events kept in the GUI list. source: design choice. unit: events */
const PULSE_LIST_MAX = 4096;
/** Shot-site label recompute period. source: design choice. unit: ms */
const SHOT_SITE_REFRESH_MS = 2000;
/** Shot status poll period. source: design choice. unit: ms */
const SHOT_POLL_MS = 700;
/** Default pulses count of a new ShV schedule row. source: design choice. unit: pulses */
const SHV_ENTRY_PULSES_DEFAULT = 5;
/** Default width of a new ShV schedule row. source: design choice. unit: us */
const SHV_ENTRY_WIDTH_DEFAULT_US = 1000;
/** ShV simulate status poll period. source: design choice. unit: ms */
const SHV_SIM_POLL_MS = 400;
/** Default width of the first capability-test row. source: design choice. unit: us */
const SHV_CAP_WIDTH_FIRST_US = 500;
/** Default width of the second capability-test row. source: design choice. unit: us */
const SHV_CAP_WIDTH_SECOND_US = 1500;
/** Sync card refresh period while open. source: design choice. unit: ms */
const SYNC_REFRESH_MS = 1000;
/** Main poll loop period. source: design choice. unit: ms */
const MAIN_LOOP_MS = 1000;

function wireHv() {
  $p('hvCard').innerHTML = HV_HTML;
  clampNumberInputs($p('hvCard'));
  // index.html's "HV Control & Monitor" card (below Hardware Run) shows the
  // same setpoints/enables on purpose, next to the run. Same markup and the
  // same handlers (HV_SUFFIXES loop below); only the element ids differ.
  const hvMirror = $p('hvMirrorSetpoints');
  if (hvMirror) { hvMirror.innerHTML = hvSetpointRowsHtml('2') + hvEnableRowHtml('2'); clampNumberInputs(hvMirror); }
  renderHvGrid();
  // channel-enable mask mirror (shared state.channelMask) — same control as
  // the Boards matrix; masked channels are greyed out + skipped by Toggle test.
  renderMaskBits('hvMaskBits');
  $p('hvMaskGetBtn').onclick = () => { if (state.i2cGetMask) state.i2cGetMask(); else refreshHv(true); };
  $p('hvMaskSetBtn').onclick = async () => {
    if (state.i2cSetMask) { state.i2cSetMask(); return; }
    const j = await postJ('/api/channel-mask', { mask: state.channelMask });
    $p('hvStatus').textContent = j.ok === false ? (j.error || 'set mask failed') : 'channel mask set';
  };
  $p('hvSelOn').onclick = () => hvSelSet(true);
  $p('hvSelOff').onclick = () => hvSelSet(false);
  $p('hvSelTest').onclick = () => hvSwitchTest();
  $p('hvSelTestStop').onclick = () => { hvTestAbort = true; $p('hvStatus').textContent = 'aborting toggle test…'; };
  $p('hvTestClear').onclick = () => { hvTest = null; renderHvGrid(); $p('hvStatus').textContent = 'toggle test marks cleared'; };
  // All OFF: every switch on this controller, whatever the (possibly stale)
  // hvDesired cache says. The backend retries, escalates to SHV_DISARM, and only
  // answers ok once the 165 read-back shows every switch open.
  $p('hvAllOff').onclick = async () => {
    $p('hvStatus').textContent = 'all OFF…';
    const r = await postJ('/api/hv-all-off', { controllers: [pwTarget], reason: 'GUI All OFF' });
    $p('hvStatus').textContent = (r && r.ok) ? 'all switches confirmed OFF'
      : `⚠ NOT confirmed OFF: ${(r && r.error) || 'no reply'}`;
    refreshHv(true);
  };
  $p('hvRefresh').onclick = () => refreshHv(true);
  $p('hvMonitor').onclick = () => {
    hvMonitorOn = !hvMonitorOn;
    $p('hvMonitor').textContent = `Monitor: ${hvMonitorOn ? 'ON' : 'OFF'}`;
    $p('hvMonitor').classList.toggle('off', !hvMonitorOn);
    if (hvMonitorOn) refreshHv(true);
  };
  $p('hvPulse').onclick = async () => {
    const widthUs = +$p('hvPulseUs').value, verifyMode = +$p('hvPulseVerify').value;
    const j = await powerCmd('HV_PULSE', { hv_mask: hvSelMask(), width_us: widthUs, verify_mode: verifyMode });
    if (!j.ok) { $p('hvStatus').textContent = j.error || 'pulse failed'; refreshHv(); return; }
    // decoded.measured_width_us/on_error_mask/off_error_mask only come back
    // non-trivial for verify_mode Pre+Post(1)/Pre+Post+Level(2) — see
    // HvScheduleEngine::manualPulse on the RP2350; PostOnly never measures.
    const d = j.response && j.response.decoded;
    const parts = ['pulse fired'];
    if (d && verifyMode > 0) {
      parts.push(`measured ${d.measured_width_us} µs (requested ${widthUs})`);
      const bad = (mask) => (mask || []).some((b) => b !== 0);
      const onErr = bad(d.on_error_mask), offErr = bad(d.off_error_mask);
      if (onErr || offErr) parts.push(`⚠ switch didn't actuate as commanded (${[onErr && 'ON', offErr && 'OFF'].filter(Boolean).join('+')} phase)`);
    }
    $p('hvStatus').textContent = parts.join(' · ');
    refreshHv();
  };
  // Non-pulse ADC summary: STM32 sums N samples on-chip over the window and returns
  // mean/min/max/rms/std over UART (ground truth, no SPI, no pulse).
  //
  // The arm-if-idle retry lives in the BACKEND now (/api/stm32/adc-window arms
  // the detector and retries once). It used to be here as well, and both layers
  // firing meant one click produced two abort->config->arm rounds at the STM32 —
  // each arm starts with an abort, so the second round tore down what the first
  // had just set up. One click, one arm.
  // Emission current from raw ADC count — tests.js's peakToMa() is THE
  // conversion (imported, not re-derived here); affine, so mean/min/max
  // map directly and pk-pk/σ scale by the slope (the DC offset cancels in
  // a difference/spread).
  const emiMaPerCount = peakToMa(1) - peakToMa(0);
  $p('adcWinBtn').onclick = async () => {
    const ms = Math.max(ADC_WIN_MIN_MS, parseFloat($p('adcWinMs').value) || 1);
    const n = Math.max(1, Math.round(ms * ADC_SAMPLES_PER_MS));   // 1 MSPS → samples
    const st = $p('adcWinStatus');
    const measure = async () => { try { return await (await fetch(`/api/stm32/adc-window?n=${n}`)).json(); } catch (e) { return { ok: false, error: String(e) }; } };
    st.textContent = 'measuring…';
    const j = await measure();         // backend arms the ADC itself if it's idle
    if (!j.ok) { st.textContent = `ADC summary failed: ${j.error || 'is the ADC/STM32 up?'}`; return; }
    const meanMa = peakToMa(j.mean), minMa = peakToMa(j.min), maxMa = peakToMa(j.max);
    const ppMa = j.pp * emiMaPerCount, stdMa = j.std * emiMaPerCount;
    st.textContent =
      `${ms} ms · ${j.n} samp — Ie mean ${meanMa.toFixed(2)} mA · σ ${stdMa.toFixed(2)} mA · ` +
      `min ${minMa.toFixed(2)} · max ${maxMa.toFixed(2)} · pk-pk ${ppMa.toFixed(2)} mA ` +
      `(raw mean ${Number(j.mean).toFixed(0)} cnt)`;
  };
  // LUT voltage: Emission/Focus target (V) → wiper via the calibrated LUT, then
  // written directly to the DS3502 (no closed loop, no drift). Cal (re)builds it.
  // Emission I — entered in mA, written as the nearest DS3502 wiper step.
  // A read updates every copy of the field.
  const setAllEi = (ma) => forMirrored('dsEi', (e) => { e.value = ma; });
  for (const sx of HV_SUFFIXES) {
    if (!$p('emVsetBtn' + sx)) continue;   // that card is not on the page
    $p('emVsetBtn' + sx).onclick = () => hvLutSet('emission', 'emVset' + sx);
    $p('emVcalBtn' + sx).onclick = () => hvLutCalibrate('emission');
    $p('focVsetBtn' + sx).onclick = () => hvLutSet('focus', 'focVset' + sx);
    $p('focVcalBtn' + sx).onclick = () => hvLutCalibrate('focus');
    $p('dsEi' + sx).addEventListener('input', updatePotEsts);
    $p('dsSet' + sx).onclick = async () => {
      if (!hvConnGuard()) return;
      const w = eiMaToWiper(+$p('dsEi' + sx).value);
      hvFb('Em-I: setting …');
      const j = await ds3502SetRetry('ei', w, 'Em-I');
      if (j.ok) { setAllEi(eiWiperToMa(w).toFixed(1)); updatePotEsts(); }   // keep both cards in step
      hvFb(j.ok ? `Em-I limit set to ${eiWiperToMa(w).toFixed(1)} mA` : `Em-I ${hvErr(j)}`, j.ok ? 'ok' : 'bad');
    };
    $p('dsRead' + sx).onclick = async () => {
      if (!hvConnGuard()) return;
      hvFb('reading …');
      let j;
      try { j = await (await fetch(`/api/stm32/ds3502?controller=${masterId()}&ch=ei`)).json(); }
      catch (e) { hvFb(`Em-I read error — ${String((e && e.message) || e)}`, 'bad'); return; }
      if (j.ok && j.wiper != null) { setAllEi(eiWiperToMa(j.wiper).toFixed(1)); updatePotEsts(); }
      hvFb(j.ok ? `Em-I limit = ${eiWiperToMa(j.wiper).toFixed(1)} mA` : `read ${hvErr(j)}`, j.ok ? 'ok' : 'bad');
    };
  }
  updatePotEsts();
  // Direct DS3502 wiper for the V channels (debug) — writes the wiper raw,
  // skipping the calibrated LUT: set a wiper, watch the monitor's
  // Emission/Focus V respond.
  const wireWiper = (chan, inId, estId, setId, getId, label) => {
    const est = () => { const e = $p(estId); if (e) e.textContent = potEstText(chan, +$p(inId).value); };
    $p(inId).addEventListener('input', est); est();
    $p(setId).onclick = async () => {
      if (!hvConnGuard()) return;
      hvFb(`${label}: wiper ${+$p(inId).value} …`);
      const j = await ds3502SetRetry(chan, +$p(inId).value, label);
      hvFb(j.ok ? `${label} wiper ${+$p(inId).value} set (raw, LUT skipped)` : `${label} ${hvErr(j)}`, j.ok ? 'ok' : 'bad');
    };
    $p(getId).onclick = async () => {
      if (!hvConnGuard()) return;
      let j; try { j = await (await fetch(`/api/stm32/ds3502?controller=${masterId()}&ch=${chan}`)).json(); }
      catch (e) { hvFb(`${label} read error — ${String((e && e.message) || e)}`, 'bad'); return; }
      if (j.ok && j.wiper != null) { $p(inId).value = j.wiper; est(); }
      hvFb(j.ok ? `${label} wiper = ${j.wiper}` : `read ${hvErr(j)}`, j.ok ? 'ok' : 'bad');
    };
  };
  wireWiper('ev', 'evWiper', 'evWiperEst', 'evWiperSet', 'evWiperGet', 'Em-V');
  wireWiper('fv', 'fvWiper', 'fvWiperEst', 'fvWiperSet', 'fvWiperGet', 'Foc-V');
  wireWiper('ei', 'eiWiper', 'eiWiperEst', 'eiWiperSet', 'eiWiperGet', 'Em-I');
  // Enable buttons = two EXPLICIT, ABSOLUTE commands per channel (ON / OFF) —
  // not a toggle. Each click always sends that exact state via hv-enable,
  // regardless of whatever the buttons currently show. The clicked button
  // highlights immediately (optimistic) and only reverts if the command
  // FAILS. The ACTUAL live pin level is the monitor's "Emission HV / Focus
  // HV" tiles (H·On / L·Off). readHvStatus(true) syncs the highlighted
  // button to reality once, on (re)connect / target-switch.
  const hvEnClick = async (chan, prefix, label, want) => {
    if (!hvConnGuard()) return;
    const onBtn = $p(prefix + 'On');
    const prev = onBtn.dataset.commanded;   // '1' / '0' / '' (unknown), for revert-on-failure
    setHvEnBtn(prefix, label, want);        // highlight immediately — no waiting for the round-trip
    hvFb(`${label}: turning ${want ? 'ON' : 'OFF'} …`);
    // The hv_enable command shares the single STM32 UART with the 2 Hz ads/hv_status
    // poll; a click that lands while the STM32 is mid-transaction misses the firmware's
    // 250 ms ACK window and the device returns HTTP 502 (UART busy). Retry the transient
    // busy-502 (same pattern as ds3502SetRetry) instead of surfacing it to the user.
    let j;
    for (let i = 0; i < 4; i++) {
      j = await postJ('/api/stm32/hv-enable', { controller: masterId(), ch: chan, on: want });
      if (j.ok || j.status !== HTTP_STATUS_BAD_GATEWAY) break;     // only retry the busy-bus 502
      hvFb(`${label}: STM32 link busy, retrying ${i + 1}/4…`);
      await sleep(HV_ENABLE_RETRY_MS);
    }
    if (!j.ok) setHvEnBtn(prefix, label, prev === '' ? null : prev === '1');   // command failed → undo the optimistic highlight
    hvFb(j.ok ? `${label} ${want ? 'ON' : 'OFF'}` : `${label} ${hvErr(j)}`, j.ok ? 'ok' : 'bad');
  };
  for (const sx of HV_SUFFIXES) {
    if (!$p('hvEnEmOn' + sx)) continue;
    $p('hvEnEmOn' + sx).onclick   = () => hvEnClick('emission', 'hvEnEm', 'Emission', true);
    $p('hvEnEmOff' + sx).onclick  = () => hvEnClick('emission', 'hvEnEm', 'Emission', false);
    $p('hvEnFocOn' + sx).onclick  = () => hvEnClick('focus', 'hvEnFoc', 'Focus', true);
    $p('hvEnFocOff' + sx).onclick = () => hvEnClick('focus', 'hvEnFoc', 'Focus', false);
  }
  setHvEnBtn('hvEnEm', 'Emission', false);   // start OFF (boot-safe) — updates primary + mirror
  setHvEnBtn('hvEnFoc', 'Focus', false);
  // ADS1115 monitor + DS3502 wiper readout — 2 Hz auto-poll, on by default.
  // adsRead()/readHvStatus() each guard against overlapping themselves, but
  // the ESP32's onboard HTTP server (config_portal) is a legacy single-
  // threaded WebServer that only ever services ONE client at a time and
  // shares its Arduino loop() with the RP2350 :3333 relay -- firing BOTH
  // calls concurrently at 100ms (a prior session tightened this from 500ms
  // without accounting for that) piled up concurrent requests faster than
  // it could drain them, stalling loop() for hundreds of ms per cycle and
  // taking the RP2350 command latency down with it. 500ms restores the
  // margin that made the per-call guards sufficient again; also serialize
  // the two calls (await adsRead() before starting readHvStatus()) so this
  // tick never has more than one request in flight against that server.
  let adsTimer = null;
  const tick = async () => { await adsRead(); await readHvStatus(false); };   // tiles live; buttons stay on the commanded state (poll must not yank a toggle)
  // Load both HV LUTs once at wire time and show their status next to Set V.
  refreshLutStatus('emission'); refreshLutStatus('focus');
  // 10 Hz idle (was cut to 500 ms when every tab hit the ESP32 separately).
  // The backend now shares these reads across all tabs (shared_read,
  // SHARED_TTL_STM32_S = 0.1 s), so the ESP32 sees <= 10 Hz whatever the tab
  // count. Measured 2026-09-24, 2 tabs: ~7 Hz achieved (one ADS read is ~94 ms
  // on the ESP32/STM32), all OK -- but the ESP32 serves HTTP from the loop()
  // that relays the RP2350, so RP2350 command p95 rose 30 -> 146 ms. A run
  // needs that link quiet: 2 Hz while a schedule is running.
  // Self-rescheduling (not setInterval) so the rate follows the run state, and
  // the next tick is only scheduled once this one's requests are done.
  const adsAutoMs = ADS_AUTO_POLL_MS, adsAutoRunMs = POLL_MS_RUN;
  let adsAutoOn = false;
  const adsLoop = async () => {
    if (!adsAutoOn) return;
    try { await tick(); } catch (e) { noteFailure('power: adsLoop', e); /* keep polling */ }
    if (adsAutoOn) adsTimer = setTimeout(adsLoop, state.scheduleRunning ? adsAutoRunMs : adsAutoMs);

  };
  const adsAutoApply = (on) => {
    clearTimeout(adsTimer); adsTimer = null; adsAutoOn = on;
    if (on) adsLoop();
  };
  $p('adsRead').onclick = tick;
  $p('adsAuto').onchange = (e) => adsAutoApply(e.target.checked);
  adsAutoApply($p('adsAuto').checked);
  wireSingleBoardTests();
  wireSupplyMonitor();
}

// ---- single-board calibration & test (selected board on the target controller)
// Per-board mirror of the all-filament suite (tests.js); reuses calApi primitives.
let sbBusy = false, sbAbort = false, sbSel = 2, sbCtrl = 1;
const sbMsg = (m) => setMsg('sbResult', m);
function sbSetRunning(on) { sbBusy = on; $p('sbRun').disabled = on; $p('sbAbort').disabled = !on; }
async function sbWaitHv(chan, magV, timeoutMs = SB_HV_WAIT_TIMEOUT_MS) {
  // LUT setpoint (no closed loop): map V→wiper, write it, let it settle. Returns
  // false only if there's no LUT or the target is outside its calibrated range.
  const r = await calApi.lutSetV(chan, magV);
  if (!r.ok) { sbMsg(`HV ${chan}: ${r.error || 'set failed'} — calibrate the LUT first.`); return false; }
  await calApi.tSleep(Math.min(timeoutMs, SB_HV_SETTLE_MS));
  return !r.clamped;
}
async function sbFilamentIndex(ctrl, ch, pos) {
  const m = await calApi.loadFilMap();
  for (const [f, b] of Object.entries(m)) if (b.ctrl === ctrl && b.ch === ch && b.pos === pos) return +f;
  return null;
}
async function sbInaR(ctrl, ch, pos) {
  const r = await calApi.inaSingle(ctrl, ch, pos), d = r && r.response && r.response.decoded;
  if (!d || !d.present) return null;
  const mA = d.current_mA || 0, V = (d.bus_mV || 0) / MV_PER_V;
  return { V, mA, R: mA > 0 ? V / (mA / MA_PER_A) : Infinity };
}
// Gate primitive: poll `read()` until the value is STEADY (plateaued) — `need`
// consecutive samples within `band` of each other — THEN judge it against target.
// The old gates returned ready on the first sample to cross the line, which fires
// mid-ramp (HV still climbing, filament still heating). Steadiness adapts the wait
// to the real ramp and distinguishes three outcomes:
//   ok:true,  steady:true  → settled AT/above target → safe to fire
//   ok:false, steady:true  → plateaued BELOW target (supply/regulator can't reach it)
//   ok:false, steady:false → never settled before timeout (still moving)
async function sbWaitSteady(read, target, { tol, band, need = 3, pollMs = POLL_MS_FAST, timeoutMs = SB_STEADY_TIMEOUT_MS }) {
  const t0 = Date.now();
  let last = NaN, prev = NaN, stable = 0;
  while (Date.now() - t0 < timeoutMs) {
    if (sbAbort) return { ok: false, steady: false, v: last };
    const v = await read();
    if (v != null && isFinite(v)) {
      last = v;
      stable = (isFinite(prev) && Math.abs(v - prev) <= band) ? stable + 1 : 0;
      prev = v;
      if (stable >= need) return { ok: v >= target - tol, steady: true, v };
    }
    await calApi.tSleep(pollMs);
  }
  return { ok: false, steady: false, v: last };
}
// Gate: emission HV (ADS1115 readback) must settle STEADY at target before firing.
// HV ramps can take several seconds — give it room rather than a tight timeout.
async function sbWaitEmV(targetV) {
  return sbWaitSteady(async () => {
    const j = await calApi.readAds();
    return (j && j.ok && j.emiss_v != null) ? Math.abs(+j.emiss_v) : null;
  }, targetV, { tol: Math.max(SB_EMV_TOL_MIN_V, targetV * SB_TOL_FRAC), band: Math.max(SB_EMV_BAND_MIN_V, targetV * SB_EMV_BAND_FRAC), timeoutMs: SB_EMV_TIMEOUT_MS });
}
// Gate: heating current (filament INA219) must settle STEADY at the commanded target.
async function sbWaitHeat(ctrl, ch, pos, targetMa) {
  const r = await sbWaitSteady(async () => {
    const x = await sbInaR(ctrl, ch, pos);
    return x ? x.mA : null;
  }, targetMa, { tol: Math.max(SB_HEAT_TOL_MIN_MA, targetMa * SB_TOL_FRAC), band: Math.max(SB_HEAT_BAND_MIN_MA, targetMa * SB_HEAT_BAND_FRAC), timeoutMs: SB_HEAT_TIMEOUT_MS });
  return { ...r, mA: r.v };   // callers read .mA
}

// Emission HV is set by DIRECT DS3502 wiper (via the calibrated LUT), not a closed
// loop. The old firmware closed loop drifted and left the wiper parked on teardown,
// so the next run started mid-range and diverged → emission V never reached → no
// pulse. A LUT-derived wiper is deterministic every click and we zero it on teardown.
async function sbEmission(ctrl, ch, pos) {
  // Minimal: the user sets heating current + emission voltage MANUALLY beforehand.
  // This just arms the detector (it free-runs), fires one pulse on the selected
  // board, and reports the per-pulse measurement. No HV/heat setup, no gating.
  const w = +$p('sb2Width').value || SB_PULSE_WIDTH_DEFAULT_US;
  await calApi.pulseArm();                       // ensure the STM32 detector is running
  const cur = { id: await calApi.pulseCursor() };
  sbMsg(`firing ${w} µs HV pulse on CH${ch + 1}.${pos + 1}…`);
  const r = await calApi.fireAndMeasure(cur, ctrl, ch, pos, w);
  // fireAndMeasure always returns an object; `unusable` is set instead of a
  // current whenever no trustworthy one exists. Say which of the two it was —
  // "no event at all" and "an event whose background was never measured" send
  // you to completely different places (link/detector vs. pulse spacing).
  sbMsg(r.unusable === 'no background'
    ? 'pulse measured but its current is REFUSED — the STM32 averaged 0 background samples (background_n 0), so bg is 0 for want of a measurement, not because the baseline is at zero. Subtracting it would report ~32 mA too much.'
    : r.unusable
      ? 'no pulse measured (no EVT_PULSE — set heat + emission V, or arm the detector)'
      : `net Ie ${r.netMa.toFixed(1)} mA · peak ${r.peakMa.toFixed(1)} − bg ${r.bgMa.toFixed(1)} · high ${r.plateauMa.toFixed(1)} mA`);
}

async function sbCalib(ctrl, ch, pos) {
  // Sweep the filament HEATING VOLTAGE (mV) and read the per-pulse emission
  // current at each step. Emission voltage is set MANUALLY by the user, not here.
  const from = +$p('sb3From').value || SB_CALIB_FROM_MV_DEFAULT, to = +$p('sb3To').value || SB_CALIB_TO_MV_DEFAULT, step = Math.max(1, +$p('sb3Step').value || SB_CALIB_STEP_MV_DEFAULT);
  const settle = +$p('sb3Settle').value || SB_CALIB_SETTLE_MS_DEFAULT;
  const fil = await sbFilamentIndex(ctrl, ch, pos);
  if (fil == null) { sbMsg('board not mapped to a filament — cannot save curve'); return; }
  const levels = []; for (let mv = from; mv <= to + SB_SWEEP_EPS_MV; mv += step) levels.push(Math.round(mv));
  const pts = [], curve = [], cur = { id: await calApi.pulseCursor() };
  let sbSkipped = 0;
  await calApi.pulseArm();
  try {
    for (let i = 0; i < levels.length; i++) {
      if (sbAbort) break;
      const mv = levels[i];
      sbMsg(`F${fil} @ ${mv} mV (${i + 1}/${levels.length})…`);
      await calApi.setState(ctrl, ch, pos, STATE_VOLTAGE, mv);                 // VOLTAGE mode = manual heating voltage
      await calApi.tSleep(settle);
      const r = await calApi.fireAndMeasure(cur, ctrl, ch, pos, SB_PULSE_WIDTH_DEFAULT_US);
      // An unmeasurable point goes into the curve as null with the reason, and
      // is NOT plotted. It used to become 0 mA, which draws as a real "no
      // emission at this heating voltage" datum and is then fitted as one.
      if (r.unusable) {
        curve.push({ heatMv: mv, mA: null, peak: r.peak, unmeasured: r.unusable });
        sbSkipped++;
        continue;
      }
      const mA = r.netMa;
      pts.push({ x: mv, y: Math.max(0, mA) });
      curve.push({ heatMv: mv, mA: +mA.toFixed(2), peak: r.peak });
      calApi.drawCurve('sbPlot', pts, { xMax: to, yLabel: `Ie (mA) · F${fil}`, xUnit: 'mV' });
    }
  } finally {
    await calApi.setState(ctrl, ch, pos, 1, 0);                    // heating OFF (STOP)
  }
  if (curve.length) {
    const s = await calApi.saveCalibration('emission_calibration_sb', { params: { fromMv: from, toMv: to, stepMv: step, settleMs: settle, board: `P${ctrl}.CH${ch + 1}.${pos + 1}` }, curves: { [fil]: curve } });
    const skipNote = sbSkipped ? ` · ⚠ ${sbSkipped}/${curve.length} point(s) unmeasured (saved as blank, not 0)` : '';
    sbMsg(s.ok ? `✓ saved F${fil} curve — ${s.csv}${skipNote}` : `save failed: ${s.error || ''}${skipNote}`);
  }
}

async function sbImpedance(ctrl, ch, pos) {
  const startMv = SB_IMP_START_MV, endMv = Math.round(+$p('sb4End').value || SB_IMP_END_MV_DEFAULT);
  const stepMv = Math.max(1, Math.round(+$p('sb4Step').value || SB_IMP_STEP_MV_DEFAULT)), dwell = Math.max(SB_IMP_DWELL_MIN_MS, (+$p('sb4Dwell').value || SB_IMP_DWELL_S_DEFAULT) * HV_MS_PER_S);
  const fil = await sbFilamentIndex(ctrl, ch, pos);
  const pts = [], curve = [];
  try {
    for (let mv = startMv; mv <= endMv && !sbAbort; mv += stepMv) {
      sbMsg(`sweep ${mv} mV…`);
      await calApi.setState(ctrl, ch, pos, STATE_VOLTAGE, mv); await calApi.tSleep(dwell);
      const r = await sbInaR(ctrl, ch, pos);
      if (r && r.mA > 0) { pts.push({ x: r.mA, y: r.V * MV_PER_V }); curve.push({ v: +r.V.toFixed(4), i: +(r.mA / MA_PER_A).toFixed(4) }); calApi.drawCurve('sbPlot', pts, { yLabel: 'mV', xUnit: 'mA' }); }
    }
    await calApi.setState(ctrl, ch, pos, 2, 0);
  } finally { await calApi.setState(ctrl, ch, pos, 2, 0); }
  const fit = calApi.fitR0(curve);
  const R0 = fit ? fit.R0 : null;
  sbMsg(R0 == null ? `${curve.length} pts — need ≥3 to fit` : `R₀ = ${R0.toFixed(3)} Ω (${curve.length} pts)`);
  if (curve.length >= 3 && fil != null) await calApi.saveCalibration('impedance_sweep_sb', { params: { startMv, endMv, stepMv, dwellMs: dwell }, curves: { [fil]: curve }, r0: { [fil]: R0 } });
}

function wireSingleBoardTests() {
  document.querySelectorAll('#sbCtrlSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => {
      sbCtrl = +b.dataset.sbctrl;
      document.querySelectorAll('#sbCtrlSeg .seg-btn').forEach((x) => x.classList.toggle('active', x === b));
    }));
  document.querySelectorAll('#sbSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => {
      sbSel = +b.dataset.sb;
      document.querySelectorAll('#sbSeg .seg-btn').forEach((x) => x.classList.toggle('active', x === b));
      for (let i = 2; i <= 4; i++) { const p = $p('sbP' + i); if (p) p.hidden = i !== sbSel; }
      $p('sbPlot').hidden = sbSel === 2;   // Emis I is a single reading — no plot
    }));
  $p('sbAbort').onclick = () => { sbAbort = true; sbMsg('Aborting…'); };
  $p('sbRun').onclick = async () => {
    if (sbBusy) return;
    if (!connectedSet[sbCtrl]) { sbMsg(`Power ${sbCtrl} not connected.`); return; }
    if (await calApi.anyRunning()) { sbMsg('A schedule is running — disarm first.'); return; }
    const ctrl = sbCtrl, ch = (+$p('sbCh').value || 1) - 1, pos = (+$p('sbPos').value || 1) - 1;
    const fn = { 2: sbEmission, 3: sbCalib, 4: sbImpedance }[sbSel];
    const needHv = sbSel === 3;   // Emis I just fires (user sets HV/heat manually); Calib energises
    if (needHv && !confirm('This test ENERGISES HV and fires pulses on the selected board. Continue?')) return;
    sbAbort = false; sbSetRunning(true);
    // Pause the GUI's background pollers (board snapshot, ADS, HV) so they don't
    // pile concurrent load on the master ESP32 while the test streams + fires.
    state.testRunning = true;
    try { await fn(ctrl, ch, pos); }
    catch (e) { sbMsg('error: ' + ((e && e.message) || e)); }
    finally { state.testRunning = false; sbSetRunning(false); if (state.syncHvButtons) state.syncHvButtons(); }
  };
}
// DS3502 wiper (0–127) → estimated HV output (HV design doc / ds3502 scaling memo).
/** Estimated full-scale HV output at wiper 127 per DS3502 channel (ev emission V, ei emission I, fv focus V). source: tools/ct_gui/ct/hw_scale.py EM_I_FULL_MA (85.7) and the HV design doc (-350 V emission, -495 V focus). unit: V or mA (per unit field) */
const POT_EST = { ev: { full: -350, unit: 'V' }, ei: { full: 85.7, unit: 'mA' }, fv: { full: -495, unit: 'V' } };
function potEstText(ch, wiper) {
  const s = POT_EST[ch];
  const w = Number.isFinite(wiper) ? Math.min(DS3502_WIPER_MAX, Math.max(0, wiper)) : 0;
  return `~${((w / DS3502_WIPER_MAX) * s.full).toFixed(s.unit === 'mA' ? 1 : 0)} ${s.unit}`;
}
// Emission-I is entered in mA; the DS3502 only has 128 steps, so show the step
// that will actually be written rather than pretend the typed value is exact.
function eiMaToWiper(ma) {
  const v = Number.isFinite(ma) ? ma : 0;
  return Math.min(DS3502_WIPER_MAX, Math.max(0, Math.round((v / POT_EST.ei.full) * DS3502_WIPER_MAX)));
}
function eiWiperToMa(w) { return (Math.min(DS3502_WIPER_MAX, Math.max(0, +w || 0)) / DS3502_WIPER_MAX) * POT_EST.ei.full; }
function eiEstText(ma) {
  const w = eiMaToWiper(ma);
  const real = eiWiperToMa(w);
  const clamped = Number.isFinite(ma) && (ma < 0 || ma > POT_EST.ei.full);
  return `${clamped ? 'max ' : ''}${real.toFixed(1)} mA`;
}
function updatePotEsts() {
  for (const sx of HV_SUFFIXES) {
    const inp = $p('dsEi' + sx), est = $p('dsEiEst' + sx);
    if (inp && est) est.textContent = eiEstText(+inp.value);
  }
}

// prominent, immediate feedback for every HV-setpoint action
function hvFb(msg, kind) { forMirrored('dsStatus', (e) => { e.textContent = msg; e.className = 'summary hv-fb ' + (kind || ''); }); }
function hvConnGuard() {
  if (masterConnected()) return true;
  hvFb(`Master (Power ${masterId()}) not connected — Scan & Connect it first.`, 'bad'); return false;
}
const hvErr = (j) => `${j.error || j.message || 'failed'}${j.status ? ' [HTTP ' + j.status + ']' : ''}`;

// ---- HV setpoint via LUT (host-side; replaces the firmware closed loop) -----
// The STM32 closed loop walked the DS3502 toward an ADS target and drifted /
// never settled. Instead: Cal calibrates a wiper→measured-V LUT once, and Set V
// interpolates it to a wiper that's written directly. Stable, repeatable, no drift.
async function hvLutSet(chan, inputId) {
  if (!hvConnGuard()) return;
  const mag = Math.abs(+$p(inputId).value);
  if (!calApi.lutGet(chan)) await calApi.lutLoad(chan);
  if (!calApi.lutGet(chan)) { hvFb(`${chan}: no LUT — press Cal to build it (enable HV first)`, 'bad'); return; }
  hvFb(`${chan}: setting −${mag} V …`);
  const r = await calApi.lutSetV(chan, mag);
  if (!r.ok) { hvFb(`${chan} set ${hvErr(r)}`, 'bad'); return; }
  const warn = r.clamped ? ' ⚠ outside LUT range (clamped)' : '';
  hvFb(`${chan} → −${mag} V · wiper ${r.wiper} (≈${Math.round(r.expectV)} V)${warn}`, r.clamped ? 'bad' : 'ok');
  refreshLutStatus(chan);
}
// Cal: sweep the wiper 0→127 in 10 steps, read measured V at each, save the LUT.
// Requires HV already on (the sweep won't silently energise); confirms first.
let hvCalBusy = false;
async function hvLutCalibrate(chan) {
  if (!hvConnGuard() || hvCalBusy) return;
  if (!confirm(`Calibrate the ${chan} HV LUT?\n\nThis sweeps the DS3502 wiper 0→127 with HV ENERGISED and records the measured voltage at each step. Enable ${chan} HV first — the sweep will not energise it for you. The wiper is zeroed when done.`)) return;
  hvCalBusy = true; state.testRunning = true;   // pause background pollers during the sweep
  try {
    hvFb(`${chan}: calibrating LUT …`);
    const r = await calApi.lutCalibrate(chan, {
      steps: HV_LUT_CAL_STEPS, settleMs: HV_LUT_CAL_SETTLE_MS,
      onStep: (i, n, w, v) => hvFb(`${chan} cal ${i}/${n}: wiper ${w} → ${v == null ? '—' : v.toFixed(1) + ' V'}`),
    });
    if (!r.ok) { hvFb(`${chan} cal ${hvErr(r)}`, 'bad'); return; }
    hvFb(`${chan} LUT saved — ${r.points.length} pts, range ≤ −${r.max_mag} V`, 'ok');
    refreshLutStatus(chan);
  } finally { hvCalBusy = false; state.testRunning = false; if (state.syncHvButtons) state.syncHvButtons(); }
}
// Applies fn to $p(id) and its mirror-panel twin $p(id+'2') (the "HV
// Control & Monitor" card below Hardware Run) — skips cleanly if either is
// absent. The one place that knows about the '2' mirror-id convention.
function forMirrored(id, fn) {
  for (const e of [$p(id), $p(id + '2')]) if (e) fn(e);
}

// Inline LUT status next to Set V (emVmeas/focVmeas + mirror). Loads on demand.
async function refreshLutStatus(chan) {
  const id = chan === 'focus' ? 'focVmeas' : 'emVmeas';
  let lut = calApi.lutGet(chan);
  if (!lut) lut = await calApi.lutLoad(chan);
  const txt = lut ? `LUT ${lut.points.length}pt ≤−${lut.max_mag}V` : 'no LUT — Cal';
  const title = lut
    ? `Calibrated ${lut.ts || ''} · ${lut.points.length} points, max −${lut.max_mag} V. Set V interpolates this LUT.`
    : 'No LUT yet — enable HV, then press Cal to build the wiper→voltage table.';
  forMirrored(id, (e) => { e.textContent = txt; e.title = title; });
}

let adsBusy = false;
// Blank every monitor field. Called on any failed read so stale HV numbers are
// never left on screen looking live — a safety monitor must read '—', not lie.
function blankAds(msg, kind) {
  for (const id of ['adsRef', 'adsFocus', 'adsEmI', 'adsEmV']) forMirrored(id, (e) => { e.textContent = '—'; });
  for (const id of ['ctHvEmV', 'ctHvEmI', 'ctHvFocV']) { const e = $p(id); if (e) e.textContent = '—'; }
  // hvEmStatus/hvFocStatus are owned by readHvStatus() (hv_status pin level) — not blanked here.
  const s = $p('adsStatus'); if (s) { s.textContent = msg; s.className = 'summary ' + (kind || ''); }
}
async function adsRead() {
  if (state.testRunning) return;             // a Cal & Test owns the master — don't add load
  if (adsBusy || !masterConnected()) return;   // never overlap / flood the bridge (STM32 on master)
  adsBusy = true;
  try {
    const j = await (await fetch(`/api/stm32/ads1115?controller=${masterId()}`)).json();
    if (!j.ok) { blankAds(j.error || 'read failed', 'bad'); return; }
    const f = (v, u) => (v == null ? '—' : (+v).toFixed(2) + u);
    const setM = (id, v) => forMirrored(id, (e) => { e.textContent = v; });
    // ref_mv is a LIVE measurement of the external differential circuit's
    // reference (nominally ~1.2V, board-to-board and drift can move it) --
    // peakToMa() (tests.js) reads liveRefV instead of a hardcoded constant
    // so the current conversion tracks the real reference.
    setLiveRefV(j.ref_mv);
    setPulseFrontend(j.pulse_frontend);
    setM('adsRef', f(j.ref_mv, ' mV'));
    setM('adsFocus', f(j.focus_v, ' V'));
    setM('adsEmI', f(j.emiss_i_ma, ' mA'));
    setM('adsEmV', f(j.emiss_v, ' V'));
    // mirror onto the CT-geometry overlay (top-right of the plot)
    const co = (id, v) => { const e = $p(id); if (e) e.textContent = v; };
    co('ctHvEmV', f(j.emiss_v, ' V')); co('ctHvEmI', f(j.emiss_i_ma, ' mA')); co('ctHvFocV', f(j.focus_v, ' V'));
    // NOTE: the Emission/Focus pin On/Off tiles are driven by readHvStatus()
    // (hv_status pin level), NOT the ADS1115 safety flags — those had emission/
    // focus polarity written wrong in firmware.
    // name which safety flag tripped instead of a vague "alert/diag"
    const warn = [j.ads1115_alert && 'ADS alert', j.amc3301_diag && 'AMC diag'].filter(Boolean).join(' · ');
    const s = $p('adsStatus'); if (s) { s.textContent = warn ? '⚠ ' + warn : 'ok'; s.className = 'summary' + (warn ? ' bad' : ''); }
  } catch (e) {
    noteFailure('power: ADS monitor read', e); blankAds('monitor read error — link down?', 'bad');   // surface it; don't silently keep stale values
  } finally { adsBusy = false; }
}


// Emission/Focus enable = two separate, always-clickable buttons (ON / OFF) per
// channel — each sends an absolute state, never a toggle. `on` here is the
// COMMANDED (believed) state, used only to highlight which of the two buttons
// matches it; it never changes what a click sends. The live REAL pin level is
// the "Emission HV / Focus HV" monitor tiles (setHvPin, H·On / L·Off).
function setHvEnBtn(prefix, label, on) {
  const commanded = on == null ? '' : on ? '1' : '0';
  const known = on == null ? 'unknown' : on ? 'commanded ON (energized)' : 'commanded OFF';
  // active = filled/highlighted (matches the commanded state); the other
  // button stays a plain outline — always clickable, never disabled.
  forMirrored(prefix + 'On', (e) => {
    e.dataset.commanded = commanded;
    e.className = 'xs hv-en-btn on-btn' + (on === true ? ' active' : '');
    e.title = `${label}: ${known} — click to command ON`;
  });
  forMirrored(prefix + 'Off', (e) => {
    e.dataset.commanded = commanded;
    e.className = 'xs hv-en-btn off-btn' + (on === false ? ' active' : '');
    e.title = `${label}: ${known} — click to command OFF`;
  });
}
// HV monitor tile = the ACTUAL emission/focus pin level read by the STM32
// (hv_status emission_on/focus_on). H → On, L → Off. This is the trustworthy
// source: the ADS1115 safety-flag bits had emission/focus polarity written wrong
// in firmware, so the tiles are driven from here — the same field the Emission /
// Focus buttons command — instead of the ADS flags. on==null ⇒ unknown ('—').
function setHvPin(id, on) {
  forMirrored(id, (e) => {
    if (on == null) { e.textContent = '—'; e.className = 'metric-value'; return; }
    e.textContent = on ? 'H · On' : 'L · Off';            // raw pin level + meaning
    e.className = 'metric-value ' + (on ? 'st-on' : 'st-off');
  });
}
// hv_status emission_on/focus_on are now correct in firmware (the earlier reversed
// polarity is fixed), so we consume them straight. If a future firmware regresses,
// flip HV_STATUS_POLARITY_REVERSED to true to invert here again.
/** Invert hv_status emission_on/focus_on if a firmware regresses to the old reversed polarity. source: design choice (firmware polarity is correct now). unit: boolean */
const HV_STATUS_POLARITY_REVERSED = false;
const hvFix = (v) => (v == null ? null : (HV_STATUS_POLARITY_REVERSED ? !v : v));
// Reads hv_status and updates the monitor tiles every call. syncButtons=true ALSO
// pulls the enable BUTTONS to the real pin state — done only on (re)connect /
// target-switch; the 2 Hz monitor poll passes false so it never yanks a button
// out from under the user's click.
let hvStatusBusy = false;
async function readHvStatus(syncButtons) {
  const blank = () => {
    setHvPin('hvEmStatus', null); setHvPin('hvFocStatus', null);
    if (syncButtons) { setHvEnBtn('hvEnEm', 'Emission', null); setHvEnBtn('hvEnFoc', 'Focus', null); }
  };
  if (!masterConnected()) { blank(); return; }
  if (hvStatusBusy) return;   // never overlap / flood the bridge (STM32 on master) — an
                              // unguarded 10 Hz tick piled up concurrent requests on the
                              // ESP32's single-threaded onboard HTTP server and stalled
                              // its main loop (and with it the RP2350 :3333 relay) for
                              // hundreds of ms per cycle once a few had queued up.
  hvStatusBusy = true;
  try {
    let j;
    try { j = await (await fetch(`/api/stm32/hv-status?controller=${masterId()}`)).json(); }
    catch (e) { noteFailure('power: blank', e); blank(); return; }
    const em = hvFix(j.ok ? j.emission_on : null), fo = hvFix(j.ok ? j.focus_on : null);
    setHvPin('hvEmStatus', em); setHvPin('hvFocStatus', fo);
    if (syncButtons) { setHvEnBtn('hvEnEm', 'Emission', em); setHvEnBtn('hvEnFoc', 'Focus', fo); }
  } finally { hvStatusBusy = false; }
}

// ---- Dynamic-row table editor -----------------------------------------------
// Replaces free-text "comma per line" entry (the old ShV table + capability-
// test pairs) with one bounded <input type=number min max> per field, so an
// out-of-range value can be flagged (row-invalid, live) and can't survive to
// Upload/Run (clamped on blur) — text parsing had no such guard.
function rowTableHtml(id, cols) {
  const hasResolve = cols.some((c) => c.resolve);
  return `<table class="row-table" id="${id}"><thead><tr>`
    + cols.map((c) => `<th title="${c.title || ''}">${c.label}</th>`).join('')
    + (hasResolve ? '<th>resolves to</th>' : '') + '<th></th></tr></thead>'
    + `<tbody id="${id}Body"></tbody></table>`;
}
function rowTableAddRow(id, cols, vals) {
  const tbody = $p(id + 'Body'); if (!tbody) return;
  const hasResolve = cols.some((c) => c.resolve);
  const tr = document.createElement('tr');
  // min/max/def/vals are all in STORED (wire) units. An optional `offset`
  // shifts only what's DISPLAYED, e.g. offset:1 shows a 0-7 wire value as
  // 1-8 -- this GUI shows channels/bits 1-based everywhere else
  // (CH${channel+1}, per bmOneLabel/hvSwitchTest), so a raw 0-based number
  // here would be the one place that broke that convention.
  tr.innerHTML = cols.map((c, i) => {
    const off = c.offset || 0;
    const v = (vals && vals[i] != null) ? vals[i] : c.def;
    return `<td><input type="number" min="${c.min + off}" max="${c.max + off}" step="1" value="${v + off}" data-col="${c.key}" /></td>`;
  }).join('') + (hasResolve ? '<td class="row-resolve hint" data-resolve-cell></td>' : '')
    + '<td><button type="button" class="xs shv-rm" title="Remove this row">×</button></td>';
  // "resolves to" live-translates a raw filament index to the 1-based board
  // label (P${controller}.CH${channel+1}.${mux+1}) the rest of this GUI
  // shows, so it doesn't have to be mentally converted either.
  const updateResolve = () => {
    if (!hasResolve) return;
    const cell = tr.querySelector('[data-resolve-cell]');
    cell.textContent = cols.filter((c) => c.resolve)
      .map((c) => c.resolve(+tr.querySelector(`[data-col="${c.key}"]`).value - (c.offset || 0))).join(' · ');
  };
  cols.forEach((c) => {
    const off = c.offset || 0;
    const inp = tr.querySelector(`[data-col="${c.key}"]`);
    const invalid = () => { const n = +inp.value; return inp.value === '' || !Number.isFinite(n) || n < c.min + off || n > c.max + off; };
    inp.addEventListener('input', () => { inp.classList.toggle('row-invalid', invalid()); updateResolve(); });
    inp.addEventListener('blur', () => {
      let n = Math.round(+inp.value);
      if (!Number.isFinite(n)) n = c.def + off;
      inp.value = Math.min(c.max + off, Math.max(c.min + off, n));
      inp.classList.remove('row-invalid');
      updateResolve();
    });
  });
  updateResolve();
  tr.querySelector('.shv-rm').onclick = () => tr.remove();
  tbody.appendChild(tr);
}
function rowTableValues(id, cols) {
  const tbody = $p(id + 'Body'); if (!tbody) return [];
  return [...tbody.querySelectorAll('tr')].map((tr) => {
    const row = {};
    cols.forEach((c) => { row[c.key] = +tr.querySelector(`[data-col="${c.key}"]`).value - (c.offset || 0); });
    return row;
  });
}
// filament is the only 0-based machine value a human types directly here —
// live-resolve it to the 1-based board label everything else in this GUI
// uses (CH${channel+1}.${mux+1}, per bmOneLabel/hvSwitchTest elsewhere) so
// "filament 0" doesn't have to be mentally translated to "P1.CH1.1".
const resolveFilament = (f) => {
  const b = filamentToBoard(f);
  if (!b) return '→ unassigned (no board slot)';
  const mismatch = b.controller !== pwTarget ? ` ⚠ not target P${pwTarget}` : '';
  return `→ P${b.controller}.CH${b.channel + 1}.${b.mux + 1}${mismatch}`;
};
/** Column spec of the ShV schedule entry table (filament, pulses, width). source: firmware ShvSetEntries field ranges (filament 0-95, pulses 1-255, width 1-65535 us). unit: per column */
const SHV_ENTRY_COLS = [
  { key: 'filament', label: 'filament', min: 0, max: 95, def: 0, title: 'Global filament index 0-95 — see Filament → Power for its board.', resolve: resolveFilament },
  { key: 'numPulses', label: 'pulses', min: 1, max: 255, def: 5, title: 'How many pulses to fire on this filament.' },
  { key: 'width', label: 'µs', min: 1, max: 65535, def: 1000, title: 'Pulse width, microseconds.' },
];
/** Column spec of the ShV capability-test table (switch bit 1-8 shown, width). source: firmware ShvCapabilityTest (0x7B) fields (bit 0-7, width 1-65535 us). unit: per column */
const SHV_CAP_COLS = [
  { key: 'bit', label: 'bit', min: 0, max: 7, def: 0, offset: 1, title: 'HV switch bit within the channel — shown 1-8 to match the rest of this GUI; sent to the board as 0-7.' },
  { key: 'width', label: 'µs', min: 1, max: 65535, def: 500, title: 'Pulse width, microseconds.' },
];

// ---- Emission & Schedule card: per-pulse + ShV -------------------------------
/** HTML template of the Emission & Schedule card. source: design choice. unit: HTML */
const EMI_HTML = `
  <div class="batch-box shot-panel">
    <div class="block-title shot-panel-title">Single shot <span class="hint">— fire_single_pulse in the backend: heat → fire (simulated trigger) → measure → back to IDLE</span></div>
    <div class="hint" style="margin:2px 0 6px">The same call a script makes. The filament must be at IDLE; it is heated only after the arm and dropped back to the IDLE current as soon as the pulses are done. Set the emission rail in High Voltage first — this panel does not touch HV.</div>
    <div class="bm-set-row">
      <label class="numlabel" title="PHYSICAL filament (FID, 0-95) -- NOT the number drawn on the CT Geometry ring (that is the ring position). The board and the ring position it sits at are shown beside it.">filament FID <input id="shotFil" type="number" min="0" max="95" value="0" /></label>
      <span id="shotSite" class="hint"></span>
    </div>
    <div class="bm-set-row">
      <label class="numlabel" title="Current: ACTIVE at this current (firmware current loop). Voltage: VOLTAGE at this LOAD voltage (firmware voltage loop, ±150 mV). Either must ARRIVE within the heat timeout or nothing is fired. The heating commands are sent by the host; the firmware loops regulate them and the schedule fires and records.">heat
        <select id="shotMode"><option value="ma">current mA</option><option value="mv">voltage mV</option></select></label>
      <input id="shotHeat" type="number" min="0" max="9500" value="2700" style="width:72px" title="ACTIVE current, mA (current mode) or output voltage, mV (voltage mode, max 9500 = the rig's voltage cap)." />
      <label class="numlabel" title="IDLE current to drop back to after the shot (default = the rig default from the backend).">idle mA <input id="shotIdle" type="number" min="0" max="4000" value="" /></label>
    </div>
    <div class="bm-set-row">
      <label class="numlabel" title="Pulses to fire, 1-255.">pulses <input id="shotN" type="number" min="1" max="255" value="10" /></label>
      <label class="numlabel" title="Pulse width, microseconds (1-65535, and within 40 ms).">width µs <input id="shotW" type="number" min="1" max="40000" value="1000" /></label>
      <label class="numlabel" title="Spacing of the simulated triggers, ms (10 ms minimum).">every ms <input id="shotGap" type="number" min="10" max="60000" value="100" /></label>
    </div>
    <div class="bm-set-row">
      <label class="numlabel" title="How long the heating must STAY arrived (ACTIVE current converged, or voltage within ±150 mV) before the trigger, timed by the RP2350 (needs fw with the arrival settle time). Empty = fire at arrival.">settle ms <input id="shotSettle" type="number" min="0" max="60000" value="" placeholder="—" /></label>
      <label class="numlabel" title="Longest wait for the heating to ARRIVE before firing (s): the ACTIVE current (current mode) or the measured load voltage within ±150 mV (voltage mode, needs the RP2350 voltage loop). Not arrived = not fired.">heat timeout s <input id="shotHeatS" type="number" min="0.5" max="30" step="0.5" value="6" /></label>
      <button id="shotFire" class="xs danger">Fire</button>
    </div>
    <div id="shotStatus" class="summary" style="white-space:pre-line">idle</div>
    <div class="pulse-wrap"><table class="pulse-table"><thead><tr><th>#</th><th title="ms from the first trigger">t ms</th><th title="Heating current measured nearest this pulse's trigger">heat mA</th><th title="Commanded heating current (— in voltage mode: no current target)">target</th><th title="Measured heating voltage (INA219 bus)">heat mV</th><th title="Commanded output voltage">cmd mV</th><th title="When the heating reading was taken, ms relative to the trigger (− before, + after). 'cache' = not the pulse-watch read but the CC loop / guardian cache. Needs RP2350 fw with 24-byte pulse records.">read at</th><th title="Emission current: net of the background AND of the sub-board's diode path">emission mA</th><th title="plateau − background (diode path still in it)">net mA</th><th title="Emission charge, mA·ms">mA·ms</th><th>flags</th></tr></thead><tbody id="shotBody"></tbody></table></div>
  </div>

  <div class="batch-box">
    <div class="block-title">Per-pulse measurements <span class="hint">— STM32 pulse detector (master) · Stream arms it; one event per detected pulse, no raw waveform</span></div>
    <div class="row wrap">
      <button id="pulseStream" class="xs">Stream</button>
      <button id="pulseClear" class="xs">Clear</button>
      <span id="pulseSummary" class="hint">no events</span>
    </div>
    <div class="row compact"><input id="pulseSlider" type="range" min="0" max="0" value="0" title="Scroll through the pulse history (drag right = newest = auto-follow)" style="flex:1" /></div>
    <div class="pulse-wrap"><table class="pulse-table"><thead><tr><th>#</th><th>t µs</th><th>ON µs</th><th title="Emission current = plateau − background − the sub-board's diode-path current (converted by the library, pulse_events_ma). — when the rail could not be read or the path did not conduct.">emission mA</th><th title="plateau − background: what this pulse added. The diode path is still in it.">net mA</th><th title="The background level that was subtracted, ± its sigma (ABSOLUTE).">bg±σ mA</th><th title="Emission charge, mA·ms (background and diode path removed).">mA·ms</th><th title="Samples that backed the background mean / settle gap before the rise. n=0 = NO background: nothing net is shown.">bg n/gap</th><th>flags</th></tr></thead><tbody id="pulseBody"></tbody></table></div>
  </div>


  <details class="batch-box" id="syncDetails">
    <summary class="block-title">ESP32 Sync I/O <span class="hint">— trigger lines (the debug table below fires on SyncIn)</span></summary>
    <div id="syncLines" class="summary">lines: —</div>
    <div class="bm-set-row">
      <label class="numlabel">SyncOut edge <select id="syncOutEdge"><option value="rising">rising</option><option value="falling">falling</option></select></label>
      <label class="numlabel">width µs <input id="syncWidth" type="number" min="0" max="100000" value="5" /></label>
    </div>
    <div class="bm-set-row">
      <label class="numlabel">Ready active <select id="syncReady"><option value="high">high</option><option value="low">low</option></select></label>
      <label class="numlabel">Ext edge <select id="syncExtEdge"><option value="rising">rising</option><option value="falling">falling</option></select></label>
    </div>
    <div class="hv-row">
      <button id="syncConfig" class="xs">Apply</button>
      <button id="syncFire" class="xs quick">Fire SyncOut</button>
      <button id="syncAbort" class="xs">Abort</button>
    </div>
    <div id="syncStatus" class="summary"></div>
  </details>

  <details class="batch-box">
    <summary class="block-title">Debug — manual schedule table <span class="hint">— raw ShV 0x70–0x7B, no heating, no measurement</span></summary>
    <div class="hint" style="margin:2px 0 8px">Low-level: what Single shot above does for you, step by step and without heating or measuring. Fires on THIS target controller only (independent of the main CT scan): <b>1</b> push the mapping so the board knows which power slot is which filament, <b>2</b> set timeouts, <b>3</b> build the table of what to fire, <b>4</b> Arm then trigger it (external SyncIn, or Simulate below). <b>5</b> is a separate bypass that fires HV immediately, for testing one switch — it does not use the table or need Arm.</div>

    <div class="shv-group">
      <div class="shv-grouplabel">1. Active list <span class="hint">— mapping → power slots</span></div>
      <div class="hv-row">
        <button id="shvPushList" class="xs" title="Push the host filament→power mapping (64-byte ShvSetActiveList) to this target controller. Edit it in the Filament → Power card.">Push mapping</button>
        <button id="shvGetList" class="xs" title="Read this controller's active list and count how many of its 64 power slots map to a filament.">Read</button>
      </div>
    </div>

    <div class="shv-group">
      <div class="shv-grouplabel">2. Config — timeouts</div>
      <div class="bm-set-row">
        <label class="numlabel" title="Trigger timeout (firmware interPulseMs): the longest wait for the NEXT SyncIn trigger before the run faults (InterPulseTimeout). Not the pulse spacing -- the trigger source sets that. 1 .. 4294967295 ms.">trigger timeout ms <input id="shvInter" type="number" min="1" value="3000" /></label>
        <label class="numlabel" title="Longest a single pulse is allowed to stay on before the schedule force-stops it.">maxOn ms <input id="shvMaxOn" type="number" min="1" value="40" /></label>
      </div>
      <div class="bm-set-row">
        <label class="numlabel" title="Whole-run timeout from Arm to completion (TotalTimeout).">total ms <input id="shvTotal" type="number" min="1" value="60000" /></label>
        <label class="numlabel" title="Edge of the SyncIn trigger the schedule fires on. Match this to the ESP32 Sync I/O 'Ext edge' above.">trig edge
          <select id="shvTrigEdge"><option value="rising">rising</option><option value="falling">falling</option></select></label>
        <button id="shvSetCfg" class="xs">Set cfg</button>
      </div>
      <div class="bm-set-row">
        <label class="numlabel" title="Delay from the SyncIn trigger edge to when the pulse actually starts. A separate setting from the timeouts above — Get/Set it independently. Some firing modes (e.g. bit-bang fallback) can't honour a nonzero delay; Get/Set both report whether it currently applies.">trigger delay µs <input id="shvTrigDelay" type="number" min="0" value="0" /></label>
        <button id="shvTrigDelayGet" class="xs">Get</button>
        <button id="shvTrigDelaySet" class="xs">Set</button>
      </div>
    </div>

    <div class="shv-group">
      <div class="shv-grouplabel">3. Schedule table <span class="hint">— one row per firing step</span></div>
      <div class="hint" style="margin-bottom:4px">Each row fires <b>pulses</b> pulses of <b>µs</b> width on one <b>filament</b>, in row order. Upload sends the table to this controller; Arm (step 4) then waits for a trigger to run it start to finish.</div>
      ${rowTableHtml('shvEntries', SHV_ENTRY_COLS)}
      <div class="hv-row">
        <button id="shvAddRow" type="button" class="xs">+ Add row</button>
        <button id="shvUpload" class="xs">Upload</button>
        <button id="shvClear" class="xs" title="Clears the TABLE ON THE CONTROLLER (SHV_CLEAR_TABLE) — not just this editor.">Clear device table</button>
        <button id="shvInfo" class="xs">Info</button>
        <button id="shvHeatInfo" class="xs">Heat info</button>
      </div>
    </div>

    <div class="shv-group">
      <div class="shv-grouplabel">4. Run <span class="hint">— fires on SyncIn</span></div>
      <div class="hv-row">
        <button id="shvArm" class="xs quick">Arm</button>
        <button id="shvDisarm" class="xs">Disarm</button>
        <button id="shvStatus" class="xs">Status</button>
        <button id="shvLog" class="xs">Log</button>
      </div>
      <div class="shv-grouplabel" style="margin-top:6px">Simulate SyncIn <span class="hint">— ESP32 SyncOut burst, for bench-testing without a real external trigger</span></div>
      <div class="shv-row-entry">
        <input id="shvSimCount" class="shv-pulses" type="number" min="1" value="5" title="Total SyncOut pulses to fire (auto-filled from the table's pulse total)" style="flex:1">
        <span class="shv-row-unit">pulses</span>
        <input id="shvSimInterval" class="shv-pulses" type="number" min="1" value="500" title="Interval between pulses (ms)" style="flex:1">
        <span class="shv-row-unit">ms</span>
        <button id="shvSimStart" class="xs quick shv-rm">Fire</button>
        <button id="shvSimStop" class="xs shv-rm" disabled>Stop</button>
      </div>
      <div id="shvSimStatus" class="summary" style="font-size:10px;min-height:1.2em"></div>
    </div>

    <div class="shv-group">
      <div class="shv-grouplabel shv-warn">5. ⚠ Capability test — FIRES HV NOW</div>
      <div class="hint" style="margin-bottom:4px">Bypasses the table and Arm above — pulses one channel's HV switch bits immediately, for bench-testing a switch without building a schedule.</div>
      <label class="numlabel">channel <input id="shvCapCh" type="number" min="1" max="8" value="1" title="HV channel whose switch bits this pulses — shown 1-8 to match the rest of this GUI; sent to the board as 0-7." /></label>
      ${rowTableHtml('shvCapPairs', SHV_CAP_COLS)}
      <div class="hv-row">
        <button id="shvCapAddRow" type="button" class="xs">+ Add row</button>
        <button id="shvCapRun" class="xs danger">Run</button>
      </div>
    </div>

    <pre id="shvResult" class="summary shv-result"></pre>
  </details>`;

let pulseList = [], pulseSince = 0, pulseTimer = null, pulseArmed = false;

/** Pulse rows shown at once. source: design choice. unit: rows */
const PULSE_WIN = 50;
let pulseFollow = true;      // auto-track the newest pulses (slider pinned right)
// Background measurement, in SAMPLES. ONE symmetric pair applied to BOTH sides
// of the envelope: settle for `gap`, then average `window` —
//   <- gap 200 -><- win 50 ->| envelope |<- win 50 -><- gap 200 ->
//         (pre: SUBTRACTED)                 (post: reference)
// The pre side is the one that matters: integral = Σx − (F−R)·mean_bg, so an
// error in the PRE background biases the charge IN PROPORTION TO PULSE WIDTH
// and arrives as a perfectly plausible number. These are the STM32's defaults;
// Stream arms through /api/adc/pulse-arm, which sends no pair, so a full-length
// background looks exactly like this. Used ONLY to tell "the window was short"
// from "the window was full" — if a (gap, window) pair ever becomes settable
// from this card, compare against the REQUEST instead of these.
/** Background averaging window on each side of the envelope. source: STM32 pulse-detector default (background window). unit: samples */
const PULSE_BG_WINDOW = 50;
/** Background settle gap before each averaging window. source: STM32 pulse-detector default (background gap). unit: samples */
const PULSE_BG_GAP = 200;
// Top-level background_windowing from the last /api/pulse-events response:
// true = this firmware windows the background exactly, false = it does not,
// null = it does not say (fw_build < 0x00030000). null and false are different
// answers — "unknown" must never be shown as "no" — so the reported flag and
// "have we asked yet" are tracked separately.
let pulseBgWindowing = null, pulseBgWindowingKnown = false;
function renderPulses() {
  const body = $p('pulseBody'); if (!body) return;
  const sl = $p('pulseSlider'), n = pulseList.length;
  const maxOff = Math.max(0, n - PULSE_WIN);
  if (sl) {
    sl.max = maxOff;
    if (pulseFollow) sl.value = maxOff;       // pinned to newest while following
  }
  const off = sl ? Math.min(+sl.value, maxOff) : maxOff;
  const rows = pulseList.slice(off, off + PULSE_WIN);
  // Converted by the LIBRARY (GET /api/pulse-events-ma → pulse_events_ma):
  // emission_ma = plateau − bg − the sub-board's diode path; plateau_net_ma =
  // plateau − bg; emission_mams = the charge. A field the library could not
  // produce is ABSENT and shows "—" -- never a number computed here. (This
  // table used to convert raw ADC counts itself, a second copy of the formula
  // without the diode path.)
  //   background_n 0 → NO background: nothing net exists, the row is red.
  //   background_n short of the default → thinner background, amber.
  const f = (v, d = 2) => (v == null ? '—' : Number(v).toFixed(d));
  body.innerHTML = rows.map((p) => {
    const bn = p.background_n, bgap = p.background_gap;
    const noBg = bn === 0;
    const partial = bn > 0 && (bn < PULSE_BG_WINDOW || (bgap != null && bgap < PULSE_BG_GAP));
    const rowStyle = noBg ? ' style="color:var(--danger)"' : partial ? ' style="color:var(--warn)"' : '';
    const flags = [];
    if (p.empty_envelope) flags.push('<span title="Zero-length envelope: a PA4 glitch, not a pulse">empty</span>');
    if (p.path_conducted === false) flags.push('<span title="Net current under half the diode path: the switch did not close (or the path is open)">no current</span>');
    if (noBg) flags.push('<span title="NO background was measured (background_n 0): no net current, no charge">no bg</span>');
    const bg = p.bg_ma == null ? '—' : `${f(p.bg_ma)}${p.bg_sigma_ma != null ? '±' + f(p.bg_sigma_ma) : ''}`;
    return `<tr${rowStyle}><td>${p.id}</td><td>${p.t_us}</td><td>${p.on_us}</td>`
      + `<td>${f(p.emission_ma)}</td><td>${f(p.plateau_net_ma)}</td><td>${bg}</td>`
      + `<td>${f(p.emission_mams)}</td>`
      + `<td>${bn == null ? '?' : bn}/${bgap == null ? '?' : bgap}</td>`
      + `<td>${flags.join(' ') || '—'}</td></tr>`;
  }).join('');
  const span = rows.length ? `${off + 1}–${off + rows.length}` : '0';
  // Count over the WHOLE history, not the visible window: a run whose charges
  // are unusable must say so even when the offending rows are scrolled away.
  const noBgN = pulseList.reduce((a, p) => a + (p.background_n === 0 ? 1 : 0), 0);
  $p('pulseSummary').textContent = `${n} events · showing ${span}${pulseFollow ? ' · live' : ' · held'}`
    + (noBgN ? ` · ⚠ ${noBgN} with NO background — their ∫ is not a charge` : '')
    + (!pulseBgWindowingKnown ? ''
      : pulseBgWindowing === true ? ''
      : pulseBgWindowing === false ? ' · ⚠ this firmware does not window the background exactly — bg is approximate'
      : ' · background windowing not reported by this firmware (unknown, not off)');
}
async function pulseTick() {
  if (!masterConnected()) { $p('pulseSummary').textContent = `master (Power ${masterId()}) not connected`; return; }
  let j; try { j = await (await fetch(`/api/pulse-events-ma?since=${pulseSince}`)).json(); } catch (e) { noteFailure('power: pulseTick', e); return; }
  if (j && j.ok === false) { $p('pulseSummary').textContent = `pulse read failed — ${j.error || j.message || ''}`; return; }
  if (j.ok) {
    // Top-level (not per event). Absent → null, i.e. "this firmware doesn't
    // say"; never coerce that to false, which would claim the firmware windows
    // badly when in fact we have no idea.
    const was = pulseBgWindowingKnown ? pulseBgWindowing : 'unasked';
    pulseBgWindowingKnown = true;
    pulseBgWindowing = (j.background_windowing === undefined) ? null : j.background_windowing;
    // Redraw on the first answer / a change so the caveat appears without
    // waiting for the next pulse — but not while the table is still empty,
    // where it would wipe the "armed — waiting for pulses…" line.
    if (was !== pulseBgWindowing && pulseList.length) renderPulses();
  }
  if (j.ok && j.events && j.events.length) {
    pulseList.push(...j.events); if (pulseList.length > PULSE_LIST_MAX) pulseList = pulseList.slice(-PULSE_LIST_MAX);
    pulseSince = j.events[j.events.length - 1].id; renderPulses();
  }
}
const shv = (op, extra) => postJ('/api/shv', { controller: pwTarget, op, ...extra });
// names from the current firmware (simple_hv_schedule.h enums)
/** ShV run-state names, indexed by the firmware state code. source: firmware simple_hv_schedule.h state enum. unit: names by code */
const SHV_STATE = ['Idle', 'Armed', 'Running', 'Complete', 'Fault'];
/** ShV stop-reason names, indexed by the firmware stop code. source: firmware simple_hv_schedule.h stop enum. unit: names by code */
const SHV_STOP = ['None', 'Complete', 'Mismatch', 'InterPulseTimeout', 'TotalTimeout', 'Fault', 'Disarmed'];
// index 0 (no rejection) means something different per op: "armed and
// waiting for a trigger" for arm(), but "fired, no rejection" for the
// capability test -- keep the bare name here and append the op-specific
// gloss only where it actually applies (see the two call sites below).
/** ShV reject-reason names, indexed by the firmware reject code. source: firmware simple_hv_schedule.h reject enum. unit: names by code */
const SHV_REJECT = ['None', 'IndexOutOfWindow', 'WidthTooLarge', 'EmptyTable', 'TpsDisabled', 'TpsFault', 'IsoOff', 'NotReady', 'StateConflict'];
const nm = (arr, i) => (i == null ? '?' : (arr[i] || i));

const shvMsg = (t) => setMsg('shvResult', t);
function shvShow(j, label) {
  const lab = label || 'op';
  let t;
  if (j && j.status) {
    const s = j.status;
    t = `state ${nm(SHV_STATE, s.state)} · stop ${nm(SHV_STOP, s.stopReason)}\n`
      + `entry ${s.entryIndex}/${s.entryCount} · filament ${s.filamentIndex === SHV_NO_FILAMENT ?'—' : s.filamentIndex} · pulses ${s.totalPulsesDone}/${s.totalPulsesTarget}\n`
      + `elapsed ${s.elapsedMs} ms` + (s.faultFilament !== SHV_NO_FILAMENT ? ` · fault fil ${s.faultFilament}` : '');
  } else if (j && j.reject != null && j.results) {            // capability test (0xFFFF = 165 verify mismatch)
    // r.bit comes back over the wire 0-based; +1 to match the 1-based input above.
    t = `reject: ${nm(SHV_REJECT, j.reject)}\n` + j.results.map((r) => `  bit ${r.bit + 1}: ${r.measuredUs === SHV_VERIFY_MISMATCH_US ? 'verify MISMATCH' : 'measured ' + r.measuredUs + ' µs'}`).join('\n');
  } else if (j && j.reject != null) {                          // arm
    t = `${j.ok ? '✓ armed' : '✗ arm rejected'} — ${nm(SHV_REJECT, j.reject)}${j.reject === 0 ? ' (armed, waiting for trigger)' : ''}`;
  } else if (j && j.records) {                                 // pulse log
    // One line per pulse with the heating reading the firmware paired with it
    // (24-byte records also say when it was read, and whether from the pulse
    // watch or the cache). n/a(reason) = no reading, never a number.
    const v = (x, why) => (x == null ? `n/a(${why || '?'})` : x);
    t = `${j.records.length}/${j.total} records (${j.record_bytes || '?'}-byte)\n` + j.records.map((r) => {
      const fl = [r.on_mismatch && 'ON-MISMATCH', r.hv_stuck_on && 'STUCK-ON', r.unverified && 'unverified'].filter(Boolean).join(' ');
      const at = r.heat_meas_dt_ms == null ? '' : ` @${r.heat_meas_dt_ms >= 0 ? '+' : ''}${r.heat_meas_dt_ms}ms${r.trigger_time_approx ? '~' : ''}${r.heat_from_cache ? ' cache' : ''}`;
      return `  fil ${r.filament} #${r.seq} t ${(r.tOnUs / US_PER_MS).toFixed(1)}ms ${r.durationUs}µs · heat ${v(r.heat_meas_mA, r.heat_meas_unavailable)}/${v(r.heat_target_mA, r.heat_target_unavailable)} mA`
        + ` ${v(r.heat_bus_mV, r.heat_bus_unavailable)}/${v(r.heat_cmd_mV, r.heat_cmd_unavailable)} mV${at}${fl ? ' · ' + fl : ''}`;
    }).join('\n');
  } else if (j && j.entryCount != null) {                      // table info
    t = `✓ table: ${j.entryCount} entries · crc 0x${(j.crc >>> 0).toString(HEX_RADIX).toUpperCase()}`;
  } else if (j && j.heatCount != null) {                       // heat-table info
    t = `✓ heat entries ${j.heatCount}/${j.maxHeatEntries}`;
  } else if (j && j.interPulseMs != null) {                    // get config
    t = `trigger timeout ${j.interPulseMs} ms · maxOn ${j.maxOnMs} ms · total ${j.totalMs} ms · edge ${j.triggerEdge ? 'falling' : 'rising'}`;
  } else if (j && j.delayUs != null) {                         // trigger delay get/set
    t = `trigger delay ${j.delayUs} µs` + (j.applies ? '' : ' — ⚠ NOT honoured by the current firing mode (e.g. bit-bang fallback)');
  } else if (j && j.mapped != null) {                          // active-list read
    t = `✓ active list: ${j.mapped}/64 power slots mapped`;
  } else if (j && j.count != null) {                           // set_entries (upload)
    const res = j.resolved && j.resolved.length
      ? ' → fil [' + j.resolved.map((f) => f === SHV_NO_FILAMENT ? '?' : f).join(', ') + ']' : '';
    t = `${j.ok ? '✓' : '✗'} ${lab} — ${j.count} entr${j.count === 1 ? 'y' : 'ies'}${res}`;
  } else {
    t = (j && j.ok) ? `✓ ${lab}` : `✗ ${lab} failed${j && j.error ? ': ' + j.error : ''}`;
  }
  $p('shvResult').textContent = t;
}
// In-progress + labelled result wrapper so every ShV button gives feedback.
async function shvDo(label, op, extra) { shvMsg(label + '…'); shvShow(await shv(op, extra), label); }
function parseShvEntries() { return rowTableValues('shvEntries', SHV_ENTRY_COLS); }

// ---- Single shot panel: POST /api/shot runs ct.fire_single_pulse() ------------
let shotTimer = null;
function shotSite() {
  const fid = +$p('shotFil').value, b = filamentToBoard && filamentToBoard(fid);
  $p('shotSite').textContent = b
    ? `P${b.controller} CH${b.channel + 1}.${(b.mux ?? b.mux_port ?? 0) + 1} · user ${ringOfFid(fid)}`
    : '(no board mapped)';
}
function renderShot(r) {
  const body = $p('shotBody'); if (!body) return;
  const recs = (r && r.records) || [], meas = (r && r.measured) || [];
  const paired = meas.length === recs.length;
  const f = (x, d = 0) => (x == null ? '—' : Number(x).toFixed(d));
  const na = (x, why, d = 0) => (x == null ? `<span title="${why || 'no reading'}">—</span>` : Number(x).toFixed(d));
  body.innerHTML = recs.map((rec, i) => {
    const e = paired ? (meas[i] || {}) : {};
    const fl = [rec.on_mismatch && 'ON-MISMATCH', rec.hv_stuck_on && 'STUCK-ON', rec.unverified && 'unverified',
      e.path_conducted === false && 'no current'].filter(Boolean).join(' ');
    const at = rec.heat_meas_dt_ms == null ? '—'
      : `${rec.heat_meas_dt_ms >= 0 ? '+' : ''}${rec.heat_meas_dt_ms.toFixed(1)}${rec.trigger_time_approx ? '~' : ''}${rec.heat_from_cache ? ' cache' : ''}`;
    return `<tr${fl ? ' style="color:var(--danger)"' : ''}><td>${i + 1}</td><td>${f(rec.tOnUs / US_PER_MS, 1)}</td>`
      + `<td>${na(rec.heat_meas_mA, rec.heat_meas_unavailable)}</td><td>${na(rec.heat_target_mA, rec.heat_target_unavailable)}</td>`
      + `<td>${na(rec.heat_bus_mV, rec.heat_bus_unavailable)}</td><td>${na(rec.heat_cmd_mV, rec.heat_cmd_unavailable)}</td>`
      + `<td>${at}</td><td>${paired ? f(e.emission_ma, 2) : '—'}</td><td>${paired ? f(e.plateau_net_ma, 2) : '—'}</td>`
      + `<td>${paired ? f(e.emission_mams, 2) : '—'}</td><td>${fl || '—'}</td></tr>`;
  }).join('');
}
function shotSummary(j) {
  if (j.running) return `running — filament ${j.params && j.params.filament}…`;
  if (j.error) return `✗ ${j.error}`;
  const r = j.result; if (!r) return 'idle';
  const p = j.params || {};
  const heat = (r.heating || {}).active || {};
  const h = heat.heating || {};
  const how = p.active_mv != null
    ? `voltage ${p.active_mv} mV → ${h.measured_ma != null ? h.measured_ma + ' mA' : 'current unread'}`
    : `ACTIVE ${p.active_ma} mA → ${h.measured_ma != null ? h.measured_ma + ' mA' : '?'}${h.elapsed_s != null ? ' in ' + Number(h.elapsed_s).toFixed(1) + ' s' : ''}`;
  const head = `${r.ok ? '✓' : '✗'} filament ${p.filament} (user #${r.user_filament}) · fired ${r.fired ?? 0}/${p.num_pulses} · measured ${(r.measured || []).length} · ${how}`;
  const msg = r.error || r.warning;
  const timing = r.settle_ms != null ? `\nsettle: fired after the heating held arrival ${r.settle_ms} ms (firmware-timed)` : '';
  return head + (msg ? `\n${r.ok ? '⚠ ' : ''}${msg}` : '') + (r.detail ? `\ndetail: ${r.detail}` : '') + timing;
}
function wireShot() {
  $p('shotFil').addEventListener('input', shotSite); shotSite();
  // The mapping and the filament order arrive after start-up and can change:
  // recompute the label (local only, no request) instead of keeping the first one.
  setInterval(shotSite, SHOT_SITE_REFRESH_MS);
  fetch('/api/defaults').then((r) => r.json()).then((d) => { if (d && d.idle_ma != null && !$p('shotIdle').value) $p('shotIdle').value = d.idle_ma; }).catch((e) => noteFailure('power: /api/defaults for the shot panel', e));

  $p('shotFire').onclick = async () => {
    const fid = +$p('shotFil').value, mode = $p('shotMode').value, heat = +$p('shotHeat').value;
    const idle = $p('shotIdle').value === '' ? null : +$p('shotIdle').value;
    const body = { filament: fid, num_pulses: +$p('shotN').value, width_us: +$p('shotW').value,
      pulse_interval_ms: +$p('shotGap').value, idle_ma: idle };
    const hs = +$p('shotHeatS').value;
    body.heat_timeout_s = hs;
    if ($p('shotSettle').value !== '') body.settle_ms = +$p('shotSettle').value;
    if (mode === 'mv') body.active_mv = heat; else body.active_ma = heat;
    if (idle == null) { $p('shotStatus').textContent = '✗ set the IDLE current to drop back to'; return; }
    if (!confirm(`Heat filament ${fid} (${$p('shotSite').textContent}) to ${mode === 'mv' ? 'VOLTAGE ' + heat + ' mV' : 'ACTIVE ' + heat + ' mA'}, `
      + `fire ${body.num_pulses} × ${body.width_us} µs every ${body.pulse_interval_ms} ms, then back to IDLE ${idle} mA. Continue?`)) return;
    const j = await postJ('/api/shot', body);
    if (!j.ok) { $p('shotStatus').textContent = `✗ ${j.error || 'not started'}`; return; }
    $p('shotFire').disabled = true; $p('shotBody').innerHTML = '';
    clearInterval(shotTimer);
    shotTimer = setInterval(async () => {
      let st; try { st = await (await fetch('/api/shot')).json(); } catch (e) { noteFailure('power: wireShot', e); return; }
      $p('shotStatus').textContent = shotSummary(st);
      if (!st.running) { clearInterval(shotTimer); shotTimer = null; $p('shotFire').disabled = false; renderShot(st.result); }
    }, SHOT_POLL_MS);
  };
}

function wireEmission() {
  $p('emissionCard').innerHTML = EMI_HTML;
  clampNumberInputs($p('emissionCard'));
  $p('pulseStream').onclick = async () => {
    if (pulseTimer) {
      clearInterval(pulseTimer); pulseTimer = null; $p('pulseStream').classList.remove('danger');
      if (pulseArmed) {
        // detector_arm/disarm (backend) is reference-counted between its users
        // -- if another (e.g. a running shot) still holds it, this just
        // releases Stream's claim without actually disarming the STM32.
        const j = await postJ('/api/adc/pulse-disarm', { controller: pwTarget });
        pulseArmed = false;
        if (j.still_armed_for) $p('pulseSummary').textContent = `stream stopped (detector still armed for: ${j.still_armed_for.join(', ')})`;
      }
      return;
    }
    // The STM32 only emits EVT_PULSE while its ADC is armed (detector mode).
    $p('pulseSummary').textContent = 'arming STM32 detector…';
    // The rate this card ARMS at. Named rather than inlined because the pulse
    // table no longer assumes it -- each row converts with the rate its own
    // event reports, so changing this does not silently rescale the display.
    const j = await postJ('/api/adc/pulse-arm', { controller: pwTarget, rate: PULSE_ARM_RATE_HZ });
    if (!j.ok) { $p('pulseSummary').textContent = `can't arm STM32 — ${j.error || j.message || 'arm failed'}`; return; }
    pulseArmed = true;
    pulseTimer = setInterval(pulseTick, POLL_MS_RUN); $p('pulseStream').classList.add('danger'); pulseTick();
    if (j.shared) $p('pulseSummary').textContent = `armed — sharing the detector with: ${(j.other_users || []).join(', ')}`;
    else if (!pulseList.length) $p('pulseSummary').textContent = 'armed — waiting for pulses…';
  };
  $p('pulseClear').onclick = async () => {
    // Empty the display AND advance the cursor to the server's latest id, so the
    // next poll fetches only NEW pulses. (The old code reset pulseSince=0, which
    // made pulseTick re-fetch every historical pulse → "Clear cleared nothing".)
    pulseList = []; pulseFollow = true;
    try {
      const j = await (await fetch(`/api/pulse-events?controller=${masterId()}&since=2000000000`)).json();
      if (j && j.last_id != null) pulseSince = j.last_id;
    } catch (e) { noteFailure('power: wireEmission', e); /* keep current cursor */ }
    renderPulses();
  };
  $p('pulseSlider').addEventListener('input', () => {
    const sl = $p('pulseSlider');
    pulseFollow = (+sl.value >= +sl.max);   // dragged to the far right ⇒ resume live-follow
    renderPulses();
  });
  wireShot();
  $p('shvPushList').onclick = () => shvDo('mapping pushed', 'push_active_list');
  $p('shvGetList').onclick = () => shvDo('read active list', 'get_active_list');
  $p('shvSetCfg').onclick = () => shvDo('config set', 'set_config', {
    interPulseMs: +$p('shvInter').value, maxOnMs: +$p('shvMaxOn').value, totalMs: +$p('shvTotal').value,
    triggerEdge: $p('shvTrigEdge').value === 'falling' ? 1 : 0 });
  $p('shvTrigDelayGet').onclick = async () => {
    const j = await shv('trigger_delay', {});
    if (j.ok) $p('shvTrigDelay').value = j.delayUs;
    shvShow(j, 'trigger delay');
  };
  $p('shvTrigDelaySet').onclick = async () => {
    const j = await shv('trigger_delay', { delay_us: +$p('shvTrigDelay').value });
    if (j.ok) $p('shvTrigDelay').value = j.delayUs;
    shvShow(j, 'trigger delay set');
  };
  rowTableAddRow('shvEntries', SHV_ENTRY_COLS, [0, SHV_ENTRY_PULSES_DEFAULT, SHV_ENTRY_WIDTH_DEFAULT_US]);
  $p('shvAddRow').onclick = () => rowTableAddRow('shvEntries', SHV_ENTRY_COLS);
  $p('shvUpload').onclick = () => shvDo('uploaded', 'set_entries', { entries: parseShvEntries() });
  $p('shvClear').onclick = () => shvDo('device table cleared', 'clear_table');
  $p('shvInfo').onclick = () => shvDo('table info', 'table_info');
  $p('shvHeatInfo').onclick = () => shvDo('heat info', 'heat_info');
  $p('shvArm').onclick = () => shvDo('armed', 'arm', { repeats: 1 });
  $p('shvDisarm').onclick = () => shvDo('disarmed', 'disarm');
  $p('shvStatus').onclick = () => shvDo('status', 'status');
  $p('shvLog').onclick = () => shvDo('pulse log', 'pulse_log', { start: 0 });

  let shvSimTimer = null;
  function shvSimSetRunning(on) {
    $p('shvSimStart').disabled = on;
    $p('shvSimStop').disabled = !on;
  }
  function shvSimPoll() {
    fetch('/api/sync/simulate-status').then((r) => r.json()).then((j) => {
      if (!j.ok) return;
      const el = $p('shvSimStatus'); if (!el) return;
      if (j.running) {
        el.textContent = `running — ${j.fired}/${j.count} pulses fired`;
      } else {
        el.textContent = j.fired > 0 ? `done — ${j.fired} pulses sent` : 'idle';
        clearInterval(shvSimTimer); shvSimTimer = null;
        shvSimSetRunning(false);
      }
    }).catch((e) => noteFailure('power: shot panel follow-up', e));
  }
  $p('shvSimStart').onclick = async () => {
    // Auto-fill count from table rows if the field hasn't been edited.
    const tableTotal = parseShvEntries().reduce((s, e) => s + (e.numPulses || 0), 0);
    if (tableTotal > 0) $p('shvSimCount').value = tableTotal;
    const count = Math.max(1, +$p('shvSimCount').value);
    const intervalMs = Math.max(1, +$p('shvSimInterval').value);
    $p('shvSimStatus').textContent = 'starting…';
    const j = await postJ('/api/sync/simulate', { controller: pwTarget, count, interval_ms: intervalMs });
    if (!j.ok) { $p('shvSimStatus').textContent = 'failed: ' + (j.error || 'unknown'); return; }
    $p('shvSimStatus').textContent = `running — 0/${count} pulses fired`;
    shvSimSetRunning(true);
    if (shvSimTimer) clearInterval(shvSimTimer);
    shvSimTimer = setInterval(shvSimPoll, SHV_SIM_POLL_MS);
  };
  $p('shvSimStop').onclick = async () => {
    await postJ('/api/sync/simulate-stop', {});
    $p('shvSimStatus').textContent = 'stopping…';
  };
  // capability test (ShvCapabilityTest 0x7B) — FIRES HV
  rowTableAddRow('shvCapPairs', SHV_CAP_COLS, [0, SHV_CAP_WIDTH_FIRST_US]);
  rowTableAddRow('shvCapPairs', SHV_CAP_COLS, [1, SHV_CAP_WIDTH_SECOND_US]);
  $p('shvCapAddRow').onclick = () => rowTableAddRow('shvCapPairs', SHV_CAP_COLS);
  $p('shvCapRun').onclick = async () => {
    // Guard against a double-click (or an impatient repeat click while the
    // first request is still in flight) firing two overlapping capability
    // tests -- the schedule engine only allows one at a time, so a second
    // request landing mid-flight gets rejected with StateConflict even
    // though nothing is actually wrong. The button has no other reason to
    // be clickable again before the first request resolves.
    const btn = $p('shvCapRun');
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const pairs = rowTableValues('shvCapPairs', SHV_CAP_COLS);
      await shvDo('capability test', 'capability', { channel: +$p('shvCapCh').value - 1, pairs });
    } finally {
      btn.disabled = false;
    }
  };

  // ESP32 Sync I/O
  $p('syncConfig').onclick = async () => {
    const j = await postJ('/api/sync/config', { controller: pwTarget,
      sync_out_edge: $p('syncOutEdge').value, sync_out_width_us: +$p('syncWidth').value,
      ready_active: $p('syncReady').value, ext_trig_edge: $p('syncExtEdge').value });
    $p('syncStatus').textContent = j.ok ? 'config applied' : (j.error || 'config failed'); syncRefresh();
  };
  $p('syncFire').onclick = async () => {
    const j = await postJ('/api/sync/fire', { controller: pwTarget });
    $p('syncStatus').textContent = j.ok ? `fired SyncOut${j.message ? ' (' + j.message + ')' : ''}` : (j.error || j.message || 'fire failed');
  };
  $p('syncAbort').onclick = async () => { const j = await postJ('/api/sync/abort', { controller: pwTarget }); $p('syncStatus').textContent = j.ok ? 'aborted' : (j.error || 'abort failed'); };
  // poll the line status at 1 Hz only while the section is open
  let syncTimer = null;
  $p('syncDetails').addEventListener('toggle', (e) => {
    clearInterval(syncTimer); syncTimer = null;
    if (e.target.open) { syncRefresh(); syncTimer = setInterval(syncRefresh, SYNC_REFRESH_MS); }
  });
}

async function syncRefresh() {
  if (!boardTargetConnected()) { $p('syncLines').textContent = 'lines: not connected'; return; }
  let d; try { d = await (await fetch(`/api/sync/status?controller=${pwTarget}`)).json(); } catch (e) { noteFailure('power: syncRefresh', e); return; }
  const L = d.lines || d;
  $p('syncLines').textContent = d.ok === false ? `lines: ${d.error || '?'}`
    : `SyncOut ${L.sync_out} · SyncIn ${L.sync_in} · ReadyOut ${L.ready_out} · ReadyIn ${L.ready_in} · out ${d.sync_out_edge}/${d.sync_out_width_us}µs · ext ${d.ext_trig_edge}`;
}

// ---- target selector + gantt fold + lifecycle -------------------------------
// Spellman HV supply + vacuum + HV guard, 1 Hz from /api/safety: all three
// are the backend's cached state (the Spellman/vacuum reader listens to
// control2; the guard is the backend's latch) -- this adds no request to the
// ESP32/STM32. A reading the backend calls stale comes back null and is shown
// as "no data", never as the last value.
function wireSupplyMonitor() {
  // Every element exists twice (this card's id, and id + '2' in the HV
  // Control & Monitor card above the run) -- forMirrored() writes both.
  const set = (ids, text, cls, title) => {
    for (const id of ids) forMirrored(id, (e) => {
      e.textContent = text;
      e.classList.remove('bad', 'stale', 'warn');
      if (cls) e.classList.add(cls);
      if (title !== undefined) e.title = title;
    });
  };
  const tick = async () => {
    const r = await getSafety();
    if (!r || !r.ok) { set(['spKv', 'spMa', 'vacP', 'gmcCpm', 'hvGuardState'], '—', 'stale', 'backend unreachable'); return; }
    const g = r.hv_guard || {}, v = g.vacuum || {}, h = g.hv_supply || {};
    const why = (x) => (x.connected ? '' : 'not connected to ' + (x.source || 'control2') + (x.error ? ': ' + x.error : ''));
    // Spellman
    if (h.kv == null) set(['spKv'], 'no data', 'stale', why(h) || 'no kV reading from control2 (its reply was empty)');
    else set(['spKv'], (+h.kv).toFixed(2) + ' kV', null, `${h.kv_age_s ?? '?'} s old`);
    if (h.ma == null) set(['spMa'], 'no data', 'stale', why(h) || 'no mA reading from control2 (its reply was empty)');
    else set(['spMa'], (+h.ma).toFixed(3) + ' mA', null, `${h.ma_age_s ?? '?'} s old`);
    // Vacuum
    const byp = v.debug || v.bypass_missing_s;
    forMirrored('vacDebug', (c) => {
      if (document.activeElement !== c) c.checked = !!v.debug;
      c.parentElement.classList.toggle('on', !!v.debug);
    });
    if (v.pressure_torr == null) {
      set(['vacP'], byp ? 'no data · DEBUG' : 'no data', byp ? 'warn' : 'bad',
          (why(v) || `no reading for ${v.age_s ?? 'ever'} s`) +
          (byp ? ' -- debug mode: ignored' :
           (v.interlock ? ' -- no reading: HV off, heating SLEEP, latched' : '')));
    } else {
      const over = v.within_limit === false;
      set(['vacP'], (+v.pressure_torr).toExponential(2) + ' Torr', over ? 'bad' : null,
          `limit ${(+v.limit_torr).toExponential(1)} Torr · ${v.age_s} s old` + (v.interlock ? '' : ' · interlock OFF'));
    }
    // Radiation (Geiger counter): no data, never the last count
    const rad = g.radiation || {}, ctr = rad.counter || {};
    if (rad.cpm == null) {
      set(['gmcCpm'], 'no data', 'stale', why(rad) ||
          (ctr.connected === false ? `counter: ${ctr.status || 'not connected'}` : `no reading for ${rad.age_s ?? 'ever'} s`));
    } else {
      set(['gmcCpm'], `${Math.round(rad.cpm)} cpm` + (rad.usvh != null ? ` · ${(+rad.usvh).toFixed(3)} µSv/h` : ''), null,
          `${ctr.version || 'GMC'} · ${ctr.status || rad.source || ''} · ${rad.age_s} s old` +
          (rad.delta_cpm != null ? ` · Δ ${rad.delta_cpm >= 0 ? '+' : ''}${rad.delta_cpm} cpm` : ''));
    }
    // HV guard
    const t = g.tripped;
    if (t) {
      const auto = !!t.auto_recover;
      set(['hvGuardState'], (auto ? 'HV off · waiting for Spellman · ' : 'TRIPPED · ') + (t.source || 'host'), auto ? 'warn' : 'bad');
      forMirrored('hvGuardMsg', (e) => {
        e.hidden = false;
        e.textContent = (t.at ? t.at + ' — ' : '') + (t.message || 'HV guard tripped') +
          (auto && t.waiting_for ? ` (waiting: ${t.waiting_for})` : '');
      });
      forMirrored('hvGuardClear', (e) => { e.hidden = false; });
    } else {
      const sp = g.spellman || {}, lm = g.load_model;
      const arcs = (sp.arcs_10min || 0) + (sp.big_arcs_10min || 0);
      const tip = [lm ? `emission ${(+lm.measured_ma).toFixed(2)} mA, loads draw ${(+lm.expected_ma).toFixed(2)} mA ` +
                        `at ${lm.emiss_v} V (${lm.excess_ma >= 0 ? '+' : ''}${(+lm.excess_ma).toFixed(2)} mA; one switch = ` +
                        `${(+lm.switch_ma).toFixed(2)} mA)` : 'emission rail off',
                   `Spellman ${sp.baseline_ma ?? '?'} ± ${sp.sigma_ma ?? '?'} mA, trips over ${sp.threshold_ma ?? '?'} mA (mean + ${sp.k ?? '?'}σ) held ${sp.hold_s ?? 1} s`,
                   `Spellman HV ${sp.hv_on == null ? '?' : (sp.hv_on ? 'on' : 'off')}, alarms: ${(sp.alarms || []).join(', ') || 'none'}`,
                   arcs ? `${arcs} arc(s) in 10 min; last ${sp.last_arc ? sp.last_arc.kv_before + ' → ' + sp.last_arc.min_kv + ' kV, ' + sp.last_arc.age_s + ' s ago' : ''}` : 'no arc in 10 min'].join('\n');
      set(['hvGuardState'], g.enabled === false ? 'off' : ('armed' + (arcs ? ` · ${arcs} arc${arcs > 1 ? 's' : ''}/10 min` : '')),
          g.enabled === false ? 'stale' : (arcs ? 'warn' : null), tip);
      forMirrored('hvGuardMsg', (e) => { e.hidden = true; });
      forMirrored('hvGuardClear', (e) => { e.hidden = true; });
    }
  };
  forMirrored('hvGuardClear', (b) => {
    b.onclick = async () => {
      if (!confirm('Clear the HV guard latch?\n\nOnly after the cause was dealt with. HV stays OFF; turn it on again yourself.')) return;
      const r = await postJ('/api/hv-guard', { clear: true });
      if (!r.ok) {
        forMirrored('hvGuardMsg', (e) => { e.hidden = false; e.textContent = 'Clear failed: ' + (r.error || 'unknown error'); });
        return;
      }
      tick();
    };
  });
  forMirrored('vacDebug', (c) => {
    c.onchange = async () => {
      const on = c.checked;
      if (on && !confirm('Vacuum debug mode ON?\n\nA MISSING vacuum reading is then ignored: HV ON and ACTIVE / VOLTAGE ' +
                         'are allowed and nothing trips. Only while you know the vacuum is good. A reading over the limit still trips.')) {
        c.checked = false; return;
      }
      if (!on && !confirm('Vacuum debug mode OFF?\n\nFrom now on, no vacuum reading for 10 s = HV off, ALL heating to SLEEP (IDLE too), ' +
                          'latched until cleared by hand. If the gauge is not reading right now, that happens at once.')) {
        c.checked = true; return;
      }
      const r = await postJ('/api/vacuum', { debug: on });
      if (!r.ok) {
        c.checked = !on;
        forMirrored('hvGuardMsg', (e) => { e.hidden = false; e.textContent = 'Vacuum debug: ' + (r.error || 'failed'); });
      }
      c.blur();
      tick();
    };
  });
  const loop = async () => { try { await tick(); } catch (e) { noteFailure('power: loop', e); /* keep polling */ } setTimeout(loop, MAIN_LOOP_MS); };

  loop();
}

const getSafety = async () => {
  try { return await (await fetch('/api/safety')).json(); } catch (e) { noteFailure('power: getSafety', e); return null; }
};

export function initPower() {
  wireBoards();
  wireHv();
  wireEmission();

  // fold/unfold heating gantt — when opened, the canvas needs a (re)draw
  const gd = $p('ganttDetails');
  if (gd) gd.addEventListener('toggle', () => { if (gd.open && state.redrawGantt) state.redrawGantt(); });

  // target-controller selector
  document.querySelectorAll('#pwTargetSeg .seg-btn').forEach((b) =>
    b.addEventListener('click', () => selectController(+b.dataset.ctrl, b)));

  // poll connection state + board snapshot. Self-rescheduling (not
  // setInterval) so the rate can follow pollMs()'s fast/run split above —
  // picked fresh before each call, not fixed at wire-up time.
  (function scheduleNextPoll() {
    setTimeout(async () => { await pollPower(); scheduleNextPoll(); }, pollMs());
  })();
  pollPower();
}

// Controller switch: clear the matrix immediately (so the click visibly registers),
// bump boardGen to drop any in-flight Power-1 response, force the next periodic poll
// to be a full snapshot, then refresh the boards FIRST (awaited) so the matrix fills
// fast, before the heavier HV/TPS reads queue behind it on the single-client link.
async function selectController(n, btn) {
  if (n === pwTarget && btn && btn.classList.contains('active')) return;
  pwTarget = n;
  document.querySelectorAll('#pwTargetSeg .seg-btn').forEach((x) => x.classList.toggle('active', x === btn));
  hvTest = null;               // stale switch-test marks belong to the previous controller
  boardGen++;                  // supersede any in-flight refresh for the old controller
  boardCache = emptyBoards(); renderBoardGrid(); renderOneBoard();
  pollTick = 0;                // next periodic poll does a full snapshot
  updateTargetStatus();
  if (pollBusy) return;        // a sweep is running; it'll target the new controller on its next tick
  pollBusy = true;
  try {
    await refreshBoards();        // monitor snapshot first → matrix fills immediately
    await refreshHv(true);
    await readHvStatus(true);
    await readTpsRegs(true);
    await readStartupOcp();
  } catch (e) { noteFailure('power: selectController', e); /* keep last */ } finally { pollBusy = false; }
}

let pollBusy = false;
let prevConn = false;
let pollTick = 0;
/** Poll tick cycle length; the HV grid bits are read every POLL_PHASES-th tick. source: design choice. unit: ticks */
const POLL_PHASES = 5;
// True only when the matrix is actually on screen. When it's not (different tab /
// backgrounded), skip its reads so the single-client link stays free for the CT
// geometry live view. Robust check: checkVisibility() where available, else box size.
function powerPanelVisible() {
  if (document.hidden) return false;
  const el = document.getElementById('bmGrid');
  if (!el) return true;
  if (el.checkVisibility) return el.checkVisibility({ visibilityProperty: true, contentVisibilityAuto: true });
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}
// Every tick reads /api/board-snapshot, which the backend serves from its
// board monitor -- the SAME snapshot the CT ring shows (/api/telemetry), read
// from the firmware's no-I2C board cache (0x3D). So this poll puts nothing on
// the RP2350 link; the old full snapshot (CH_GET_PRESENT + a live INA sweep
// every 5th tick) that competed with the ring and the CC loop is gone. The HV
// grid bits (cached on the RP2350, no bus) still refresh every POLL_PHASES
// ticks. While a schedule is armed/running the backend sends nothing but a
// 1 Hz status read -- a run is deterministic -- and the matrix shows the
// firmware's telemetry push if it is on, otherwise its last values age out.
async function pollPower() {
  if (pollBusy) return;          // never overlap — reads serialize on the single link
  if (state.testRunning) { updateTargetStatus(); return; }   // pause during a Cal & Test
  if (document.hidden) return;   // tab backgrounded → nothing to draw
  pollBusy = true;
  try {
    const st = await (await fetch('/api/status')).json();   // cheap: local connection flags, no bridge round-trip
    connectedSet = {};
    for (const [k, c] of Object.entries(st.controllers || {})) connectedSet[+k] = c.connected;
    updateTargetStatus();
    const conn = boardTargetConnected();
    if (!conn) { prevConn = false; return; }
    if (!prevConn) await readHvStatus(true);   // sync enable buttons ONCE on (re)connect
    prevConn = conn;
    if (!powerPanelVisible()) return;          // matrix off-screen → yield the link to geometry
    const phase = pollTick++ % POLL_PHASES;
    await refreshBoards();                     // backend monitor snapshot: no link traffic of its own
    if (phase === 2) await refreshHv();        // HV grid on its own tick (bits change on action, not continuously)
  } catch (e) { noteFailure('power: pollPower', e); /* keep last */ } finally { pollBusy = false; }
}

function updateTargetStatus() {
  const el = $p('pwTargetStatus');
  if (el) el.textContent = boardTargetConnected() ? `Power ${pwTarget} connected` : `Power ${pwTarget} — not connected`;
}
