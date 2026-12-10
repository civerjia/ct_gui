import { MV_PER_V, DS3502_WIPER_MAX, US_PER_MS } from '../shared_constants.js';
export { MV_PER_V, DS3502_WIPER_MAX, US_PER_MS };
/*
 * Shared CT machine constants + math helpers.
 *
 * World coordinates (mm): origin = iso-center, +x right, +y up (screen y is
 * flipped on draw), angles in degrees, 0° = +x, 90° = +y, CCW positive.
 */

/** Machine geometry of the CT drawing. source: CT hardware design (ring diameters, filament count, collimator coverage, detector panel) plus visual choices for the band layout. unit: mm unless noted per field */
export const CT = {
  /** Filaments on the source ring. source: CT hardware design. unit: count */
  N_FILAMENTS: 96,
  /** Source-ring radius = diameter 436 / 2 = 218.0 mm (mutable). source: CT hardware design. unit: mm */
  R_SOURCE: 436 / 2,
  /** Detector-ring radius = diameter 308 / 2 = 154.0 mm (mutable). source: CT hardware design. unit: mm */
  R_DETECTOR: 308 / 2,
  /** Filaments under the collimator. source: CT hardware design. unit: count */
  COVERAGE: 35,
  /** Detector panel pixels per side. source: CT hardware design. unit: pixels */
  DET_PIXELS: 256,
  /** Detector pixel pitch (-> 25.6 mm panel). source: CT hardware design. unit: mm */
  DET_PIXEL_MM: 0.1,
  get DET_WIDTH() { return this.DET_PIXELS * this.DET_PIXEL_MM; },
  /** Angular step between neighbouring filaments (3.75 deg). source: 360 / N_FILAMENTS. unit: deg */
  get STEP_DEG() { return DEG_PER_TURN / this.N_FILAMENTS; },
  /** Scan field-of-view radius, visual. source: design choice. unit: mm */
  R_FOV: 50,
  /** Gap from the source ring to the mAs band. source: design choice. unit: mm */
  MAS_GAP: 6,
  /** mAs band depth. source: design choice. unit: mm */
  MAS_LEN: 24,
  /** Gap between the mAs and V/I bands. source: design choice. unit: mm */
  BAND_GAP: 10,
  /** V/I band depth. source: design choice. unit: mm */
  VI_LEN: 30,
};

/** Degrees in one full turn. source: geometry. unit: deg */
export const DEG_PER_TURN = 360;
/** Degrees in a half turn (opposite side of the ring; denominator of deg->rad). source: geometry. unit: deg */
export const HALF_TURN_DEG = 180;
/** Angle of filament 0 at the gantry home, straight up (+y). source: CT hardware design (filament 0 -> +y, index increases CW). unit: deg */
export const FILAMENT0_ANGLE_DEG = 90;
/** mV x mA per watt (1 mV * 1 mA = 1e-6 W). source: SI. unit: mV*mA/W */
export const MVMA_PER_W = 1e6;

/** Degrees to radians. source: pi / 180. unit: rad/deg */
export const D2R = Math.PI / 180;
export const mod = (n, m) => ((n % m) + m) % m;
export const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);

// nominal (gantry = 0) angle of filament i. Filament 0 -> +y; index increases CW.
export const filamentBaseAngle = (i) => FILAMENT0_ANGLE_DEG - i * CT.STEP_DEG;
/** Simple-HV-schedule "no filament" marker in status/resolve replies (filamentIndex, faultFilament, unresolved). source: firmware simple_hv_schedule enums via /api/shv. unit: filament index (none) */
export const SHV_NO_FILAMENT = 255;
/** Simple-HV-schedule capability-test measuredUs value meaning the 165 read-back verify mismatched. source: firmware ShvCapabilityTest (0x7B) reply via /api/shv. unit: us (sentinel) */
export const SHV_VERIFY_MISMATCH_US = 0xFFFF;
/** Mux channels (CH1-CH8) of one RP2350 power controller. source: hardware, tools/ct_gui/ct/protocol.py default mask [0xFF]*8 / numbering.js CHANNELS_PER_CONTROLLER. unit: channels */
export const MUX_CHANNELS = 8;
/** Board positions (mux ports) on one channel. source: hardware, numbering.js POSITIONS_PER_CHANNEL. unit: positions */
export const MUX_POSITIONS_PER_CHANNEL = 8;
/** Channel-mask byte with every channel bit set. source: tools/ct_gui/ct/protocol.py (mask & 0xFF). unit: bit mask */
export const CHANNEL_MASK_ALL = 0xFF;
/** ShvArm reject reason: TPS fault (index into the reject-name table). source: firmware ShvArm reject enum, shown by app.js SHV_REJECT. unit: reason code */
export const SHV_REJECT_TPS_FAULT = 5;
/** ShvArm reject reason: IsoOff = a participating filament is at STOP. source: firmware ShvArm reject enum, app.js SHV_REJECT. unit: reason code */
export const SHV_REJECT_ISO_OFF = 6;
/** ShvArm reject reason: NotReady = channel/expander unreadable. source: firmware ShvArm reject enum, app.js SHV_REJECT. unit: reason code */
export const SHV_REJECT_NOT_READY = 7;
/** ShvArm reject reason: StateConflict. source: firmware ShvArm reject enum, app.js SHV_REJECT. unit: reason code */
export const SHV_REJECT_STATE_CONFLICT = 8;
/** Radix for hexadecimal number formatting. source: number system. unit: radix */
export const HEX_RADIX = 16;

/** Radix for parseInt of a decimal field. source: decimal notation. unit: none. */
export const DECIMAL_RADIX = 10;
/** Default gantry sweep span. source: design choice (GUI default). unit: deg. */
export const GANTRY_MAX_DEFAULT_DEG = 10;
