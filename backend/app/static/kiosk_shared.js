/**
 * kiosk_shared.js — shared pure functions for the SmartBell kiosk pages.
 *
 * Pure logic only: NO DOM access, NO Web Audio side effects, NO templates.
 * This module merely *describes* the status→color mapping and the bell ring
 * patterns. Rendering lives in `templates/display.html` (task 12.1) and the
 * actual audio playback lives in `templates/bell_monitor.html` (task 13.1).
 *
 * Exports:
 *   - statusColorClass(status): map every PeriodStatus to exactly one CSS class
 *     (Requirements 17.1–17.5, Property 18).
 *   - RING_PATTERNS: map each BellPattern to a deterministic tone sequence
 *     (Requirements 19.1, 19.2).
 *   - selectRingPattern(name): return exactly the named pattern's sequence
 *     (Requirement 19.1, Property 19).
 *
 * Authoritative vocabularies (kept in sync with backend/app/models/enums.py):
 *   PeriodStatus: NORMAL, POSTPONED, CANCELLED, SWAPPED, EXTENDED, SHORTENED,
 *                 SELF_STUDY, SUBSTITUTE
 *   BellPattern:  SINGLE, DOUBLE, LONG, MELODY, CONTINUOUS
 */

/**
 * Neutral default color-state class.
 *
 * Returned for the NORMAL status and for any unknown/empty input so callers
 * always receive a single, safe, mutually-exclusive class name. It is its own
 * dedicated class and is never reused as another status's designated class.
 * @type {string}
 */
const NEUTRAL_STATUS_CLASS = "status-normal";

/**
 * SINGLE SOURCE OF TRUTH: PeriodStatus value -> exactly one CSS class name.
 *
 * Every value is distinct, so no status can ever map to another status's
 * designated class (Property 18 / R17.1–R17.5). Color styling for each class
 * is defined later in task 12.1's stylesheet.
 * @type {Readonly<Record<string, string>>}
 */
const STATUS_CLASS_MAP = Object.freeze({
  NORMAL: NEUTRAL_STATUS_CLASS,        // baseline / unchanged period
  POSTPONED: "status-postponed",       // R17.1 (yellow)
  CANCELLED: "status-cancelled",       // R17.2 (red)
  SWAPPED: "status-swapped",           // R17.3 (blue)
  SUBSTITUTE: "status-substitute",     // R17.4 (purple)
  EXTENDED: "status-extended",         // R17.5 (own distinct class)
  SHORTENED: "status-shortened",       // R17.5 (own distinct class)
  SELF_STUDY: "status-self-study",     // R17.5 (own distinct class)
});

/**
 * Return the CSS color-state class for a period status.
 *
 * Pure function backed by the single {@link STATUS_CLASS_MAP}. Returns exactly
 * the designated class for the given status and never a class designated for a
 * different status. Unknown, empty, null, or non-string input yields the
 * neutral default class (graceful handling).
 *
 * @param {string} status - a PeriodStatus value (e.g. "POSTPONED").
 * @returns {string} a single CSS class name.
 */
export function statusColorClass(status) {
  if (typeof status !== "string") {
    return NEUTRAL_STATUS_CLASS;
  }
  return Object.prototype.hasOwnProperty.call(STATUS_CLASS_MAP, status)
    ? STATUS_CLASS_MAP[status]
    : NEUTRAL_STATUS_CLASS;
}

/**
 * @typedef {Object} ToneStep
 * @property {number} freq       - tone frequency in Hz.
 * @property {number} durationMs - how long the tone sounds, in milliseconds.
 * @property {number} gapMs      - silence after the tone before the next step, in milliseconds.
 */

/**
 * @typedef {Object} RingPattern
 * @property {ToneStep[]} steps - deterministic ordered tone sequence.
 * @property {boolean} [loop]   - when true, the sequence repeats until stopped
 *                                (used by CONTINUOUS / emergency).
 */

/**
 * SINGLE SOURCE OF TRUTH: BellPattern name -> deterministic ring pattern.
 *
 * Frequencies/durations follow the project bell-pattern spec (steering tech.md):
 *   SINGLE     880Hz for 3s
 *   DOUBLE     1047Hz x2 (1.5s, gap, 1.5s)
 *   LONG       660Hz for 5s
 *   MELODY     C5 -> E5 -> G5 -> C6 ascending (~8s total)
 *   CONTINUOUS alternating ~1200/800Hz, loops until stopped (emergency)
 *
 * Each pattern also carries a `timbre` so the playback layer can synthesise a
 * sound that is recognisably a school bell rather than a plain beep (work item
 * H):
 *   - "electric_bell": a ringing tone amplitude-modulated by a fast tremolo
 *     (the classic "brrring" of an electric school bell). Used by SINGLE,
 *     DOUBLE, LONG and CONTINUOUS. `tremoloHz` sets the tremolo rate.
 *   - "chime": a struck metal chime built from inharmonic partials with
 *     individual exponential decays (a bell/gong). Used by MELODY (assembly).
 *
 * Each pattern's `steps` sequence is distinct. CONTINUOUS carries `loop: true`
 * so the playback layer (task 13.1) knows to repeat until a Stop control fires.
 * Frozen so the lookup table cannot be mutated at runtime (determinism).
 * @type {Readonly<Record<string, RingPattern>>}
 */
export const RING_PATTERNS = Object.freeze({
  // Period start/end — one clear tone.
  SINGLE: Object.freeze({
    timbre: "electric_bell",
    tremoloHz: 40,
    steps: Object.freeze([
      Object.freeze({ freq: 880, durationMs: 3000, gapMs: 0 }),
    ]),
  }),

  // Break — two tones separated by a short gap.
  DOUBLE: Object.freeze({
    timbre: "electric_bell",
    tremoloHz: 40,
    steps: Object.freeze([
      Object.freeze({ freq: 1047, durationMs: 1500, gapMs: 300 }),
      Object.freeze({ freq: 1047, durationMs: 1500, gapMs: 0 }),
    ]),
  }),

  // Lunch — one long low tone.
  LONG: Object.freeze({
    timbre: "electric_bell",
    tremoloHz: 35,
    steps: Object.freeze([
      Object.freeze({ freq: 660, durationMs: 5000, gapMs: 0 }),
    ]),
  }),

  // Assembly — ascending C major arpeggio C5 -> E5 -> G5 -> C6 (struck chimes).
  MELODY: Object.freeze({
    timbre: "chime",
    steps: Object.freeze([
      Object.freeze({ freq: 523.25, durationMs: 2000, gapMs: 0 }), // C5
      Object.freeze({ freq: 659.25, durationMs: 2000, gapMs: 0 }), // E5
      Object.freeze({ freq: 783.99, durationMs: 2000, gapMs: 0 }), // G5
      Object.freeze({ freq: 1046.5, durationMs: 2000, gapMs: 0 }), // C6
    ]),
  }),

  // Emergency — alternating high/low tones that loop until stopped.
  CONTINUOUS: Object.freeze({
    loop: true,
    timbre: "electric_bell",
    tremoloHz: 50,
    steps: Object.freeze([
      Object.freeze({ freq: 1200, durationMs: 500, gapMs: 100 }),
      Object.freeze({ freq: 800, durationMs: 500, gapMs: 100 }),
    ]),
  }),
});

/**
 * Inharmonic partial ratios (relative to the fundamental) and their relative
 * gains for the struck-chime timbre. These ratios are characteristic of a
 * struck metal bell and are what make the assembly chime sound like a bell
 * rather than a pure tone. Exported so the playback layer and tests share one
 * source of truth.
 * @type {ReadonlyArray<{ratio: number, gain: number}>}
 */
export const CHIME_PARTIALS = Object.freeze([
  Object.freeze({ ratio: 0.56, gain: 0.6 }),
  Object.freeze({ ratio: 0.92, gain: 0.5 }),
  Object.freeze({ ratio: 1.0, gain: 1.0 }),
  Object.freeze({ ratio: 1.19, gain: 0.5 }),
  Object.freeze({ ratio: 1.71, gain: 0.32 }),
  Object.freeze({ ratio: 2.0, gain: 0.3 }),
  Object.freeze({ ratio: 2.74, gain: 0.2 }),
  Object.freeze({ ratio: 3.0, gain: 0.18 }),
  Object.freeze({ ratio: 3.76, gain: 0.12 }),
]);

/**
 * Return the timbre name for a bell pattern ("electric_bell" or "chime"), or
 * ``undefined`` for an unknown pattern. Pure lookup.
 * @param {string} name - a BellPattern value.
 * @returns {string | undefined}
 */
export function bellTimbre(name) {
  const p = selectRingPattern(name);
  return p ? p.timbre : undefined;
}

/**
 * Look up the ring pattern for a named bell pattern.
 *
 * Pure lookup against the single {@link RING_PATTERNS} table. Returns exactly
 * the named pattern (its own deterministic tone sequence) and never another
 * pattern's sequence (Property 19 / R19.1). Returns `undefined` for unknown,
 * empty, null, or non-string names.
 *
 * @param {string} name - a BellPattern value (e.g. "MELODY").
 * @returns {RingPattern | undefined} the named pattern, or undefined if unknown.
 */
export function selectRingPattern(name) {
  if (typeof name !== "string") {
    return undefined;
  }
  return Object.prototype.hasOwnProperty.call(RING_PATTERNS, name)
    ? RING_PATTERNS[name]
    : undefined;
}
