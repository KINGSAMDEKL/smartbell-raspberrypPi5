/**
 * kiosk_shared.test.js — fast-check property tests for the SmartBell kiosk
 * pure functions in `kiosk_shared.js`.
 *
 * Covers the two frontend property-based tests from the design:
 *   - Property 18: Period status color state is exclusive (R17.1–R17.5)
 *   - Property 19: Software bell plays exactly the pushed pattern (R19.1)
 *
 * No DOM, no model, no live server — these exercise the extracted pure logic.
 */

import { describe, test, expect } from "vitest";
import fc from "fast-check";
import { statusColorClass, RING_PATTERNS, selectRingPattern, bellTimbre, CHIME_PARTIALS } from "./kiosk_shared.js";

// ---------------------------------------------------------------------------
// Property 18: Period status color state is exclusive
// Feature: agentic-assistant-upgrade, Property 18: Period status color state is exclusive
// Validates: Requirements 17.1, 17.2, 17.3, 17.4, 17.5
// ---------------------------------------------------------------------------

// Authoritative PeriodStatus vocabulary (mirrors backend/app/models/enums.py).
const PERIOD_STATUSES = [
  "NORMAL",
  "POSTPONED",
  "CANCELLED",
  "SWAPPED",
  "EXTENDED",
  "SHORTENED",
  "SELF_STUDY",
  "SUBSTITUTE",
];

// Expected status -> CSS class mapping, built independently in the test as the
// source of truth to mirror kiosk_shared.js. NORMAL is the neutral default.
const EXPECTED_STATUS_CLASS = {
  NORMAL: "status-normal",
  POSTPONED: "status-postponed",
  CANCELLED: "status-cancelled",
  SWAPPED: "status-swapped",
  SUBSTITUTE: "status-substitute",
  EXTENDED: "status-extended",
  SHORTENED: "status-shortened",
  SELF_STUDY: "status-self-study",
};

const NEUTRAL_DEFAULT_CLASS = "status-normal";

// Every distinct class designated to some status — used to assert exclusivity
// for unknown inputs (must never collide with a non-NORMAL status's class).
const ALL_DESIGNATED_CLASSES = Object.values(EXPECTED_STATUS_CLASS);

describe("Property 18: Period status color state is exclusive", () => {
  test("each known status maps to exactly its own class and never another's", () => {
    fc.assert(
      fc.property(fc.constantFrom(...PERIOD_STATUSES), (status) => {
        const result = statusColorClass(status);

        // 1) result is exactly the designated class for this status
        expect(result).toBe(EXPECTED_STATUS_CLASS[status]);

        // 2) result is never a class designated for a different status
        for (const other of PERIOD_STATUSES) {
          if (other !== status && EXPECTED_STATUS_CLASS[other] !== EXPECTED_STATUS_CLASS[status]) {
            expect(result).not.toBe(EXPECTED_STATUS_CLASS[other]);
          }
        }
      }),
      { numRuns: 200 }
    );
  });

  test("unknown / non-status strings return the neutral default and never another status's class", () => {
    const known = new Set(PERIOD_STATUSES);
    fc.assert(
      fc.property(
        fc.string().filter((s) => !known.has(s)),
        (unknown) => {
          const result = statusColorClass(unknown);

          // unknown input always yields the neutral default
          expect(result).toBe(NEUTRAL_DEFAULT_CLASS);

          // and never a class designated for a non-NORMAL status
          for (const cls of ALL_DESIGNATED_CLASSES) {
            if (cls !== NEUTRAL_DEFAULT_CLASS) {
              expect(result).not.toBe(cls);
            }
          }
        }
      ),
      { numRuns: 200 }
    );
  });
});

// ---------------------------------------------------------------------------
// Property 19: Software bell plays exactly the pushed pattern
// Feature: agentic-assistant-upgrade, Property 19: Software bell plays exactly the pushed pattern
// Validates: Requirements 19.1
// ---------------------------------------------------------------------------

// Authoritative BellPattern vocabulary (mirrors backend/app/models/enums.py).
const BELL_PATTERNS = ["SINGLE", "DOUBLE", "LONG", "MELODY", "CONTINUOUS"];

describe("Property 19: Software bell plays exactly the pushed pattern", () => {
  test("each known pattern returns exactly its own sequence and not any other's", () => {
    fc.assert(
      fc.property(fc.constantFrom(...BELL_PATTERNS), (name) => {
        const result = selectRingPattern(name);

        // 1) exactly the named pattern's sequence (identity + deep equality)
        expect(result).toBe(RING_PATTERNS[name]);
        expect(result).toEqual(RING_PATTERNS[name]);

        // 2) never another pattern's sequence
        for (const other of BELL_PATTERNS) {
          if (other !== name) {
            expect(result).not.toBe(RING_PATTERNS[other]);
            expect(result).not.toEqual(RING_PATTERNS[other]);
          }
        }
      }),
      { numRuns: 200 }
    );
  });

  test("unknown / non-pattern names return undefined", () => {
    const known = new Set(BELL_PATTERNS);
    fc.assert(
      fc.property(
        fc.string().filter((s) => !known.has(s)),
        (unknown) => {
          expect(selectRingPattern(unknown)).toBeUndefined();
        }
      ),
      { numRuns: 200 }
    );
  });
});

// ---------------------------------------------------------------------------
// Realistic bell timbre metadata (work item H)
// ---------------------------------------------------------------------------
describe("Realistic bell timbres", () => {
  test("every pattern carries a known timbre", () => {
    for (const name of BELL_PATTERNS) {
      const t = bellTimbre(name);
      expect(["electric_bell", "chime"]).toContain(t);
    }
  });

  test("assembly (MELODY) is a struck chime; the rest are electric bells", () => {
    expect(bellTimbre("MELODY")).toBe("chime");
    for (const name of ["SINGLE", "DOUBLE", "LONG", "CONTINUOUS"]) {
      expect(bellTimbre(name)).toBe("electric_bell");
    }
  });

  test("electric-bell patterns define a positive tremolo rate", () => {
    for (const name of ["SINGLE", "DOUBLE", "LONG", "CONTINUOUS"]) {
      expect(RING_PATTERNS[name].tremoloHz).toBeGreaterThan(0);
    }
  });

  test("bellTimbre returns undefined for unknown patterns", () => {
    expect(bellTimbre("NOPE")).toBeUndefined();
    expect(bellTimbre(null)).toBeUndefined();
  });

  test("CHIME_PARTIALS are inharmonic with a present fundamental", () => {
    expect(CHIME_PARTIALS.length).toBeGreaterThanOrEqual(5);
    const ratios = CHIME_PARTIALS.map((p) => p.ratio);
    expect(ratios).toContain(1.0);                 // fundamental present
    expect(ratios.some((r) => r < 1)).toBe(true);  // sub-fundamental partial
    expect(ratios.some((r) => Math.abs(r - Math.round(r)) > 0.05)).toBe(true); // inharmonic
    for (const p of CHIME_PARTIALS) {
      expect(p.gain).toBeGreaterThan(0);
    }
  });
});
