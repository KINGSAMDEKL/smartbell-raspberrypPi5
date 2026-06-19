/**
 * kiosk_bell_monitor.test.js — DOM/behavior tests for the bell monitor kiosk.
 * Task 13.2 (Feature: agentic-assistant-upgrade). Vitest + jsdom.
 *
 * ── HONEST TESTING APPROACH (read me) ───────────────────────────────────────
 * The software-bell client logic in `templates/bell_monitor.html` lives INSIDE
 * a Jinja2 `<script type="module">` block, not in an importable JS module. That
 * inline script imports `/static/kiosk_shared.js` (a server path), uses the Web
 * Audio API, and references Jinja vars like `{{ school_name }}`, so it cannot be
 * `import`-ed and executed directly in a unit test without a running server.
 *
 * Rather than test a *copy* of that logic (which proves nothing about the real
 * template), these tests approximate DOM-level behavioral testing two ways:
 *
 *   (a) IMPORTABLE SHARED-MODULE assertions — `RING_PATTERNS` and
 *       `selectRingPattern` are real exports from kiosk_shared.js. We assert all
 *       five patterns exist with non-empty step sequences and that CONTINUOUS
 *       carries `loop: true` (R19.2) — the data the playback layer consumes.
 *
 *   (b) TEMPLATE-STRUCTURE assertions — we read templates/bell_monitor.html as
 *       text and assert the required wiring/hooks exist (ringing overlay, Stop
 *       controls, next-ring countdown, push-driven WS `ring` handling, the
 *       shared-module import, the five pattern buttons). Deterministic; no server.
 *
 * FULLER behavioral testing (driving a WS `ring` message and asserting audio
 * playback + overlay) would require extracting the inline `<script type="module">`
 * into an importable ES module AND a Web Audio mock — a possible future refactor.
 * Each assertion is mapped to its R-number.
 * ────────────────────────────────────────────────────────────────────────────
 */

import { describe, it, expect, beforeAll } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { RING_PATTERNS, selectRingPattern } from "./kiosk_shared.js";

// jsdom overrides the global URL, so resolve from the import.meta.url string.
const __dirname = dirname(fileURLToPath(import.meta.url));
const TEMPLATE_PATH = join(__dirname, "..", "templates", "bell_monitor.html");
let html = "";
beforeAll(() => {
  html = readFileSync(TEMPLATE_PATH, "utf8");
});

const ALL_PATTERNS = ["SINGLE", "DOUBLE", "LONG", "MELODY", "CONTINUOUS"];

// ─────────────────────────────────────────────────────────────────────────────
//  (a) IMPORTABLE SHARED-MODULE assertions on the ring-pattern table the
//      monitor's playPattern() consumes.
// ─────────────────────────────────────────────────────────────────────────────
describe("RING_PATTERNS table the bell monitor plays (importable)", () => {
  // R19.2 — all five patterns present, each with a non-empty step sequence.
  it("contains all five bell patterns, each with a non-empty step sequence (R19.2)", () => {
    expect(Object.keys(RING_PATTERNS).sort()).toEqual([...ALL_PATTERNS].sort());
    for (const name of ALL_PATTERNS) {
      const pattern = RING_PATTERNS[name];
      expect(pattern).toBeTruthy();
      expect(Array.isArray(pattern.steps)).toBe(true);
      expect(pattern.steps.length).toBeGreaterThan(0);
      // each step is a usable tone descriptor
      for (const step of pattern.steps) {
        expect(typeof step.freq).toBe("number");
        expect(step.freq).toBeGreaterThan(0);
        expect(typeof step.durationMs).toBe("number");
        expect(step.durationMs).toBeGreaterThan(0);
      }
    }
  });

  // R19.4 — CONTINUOUS loops until stopped; finite patterns do not loop.
  it("marks CONTINUOUS as looping and the finite patterns as non-looping (R19.4)", () => {
    expect(RING_PATTERNS.CONTINUOUS.loop).toBe(true);
    for (const name of ["SINGLE", "DOUBLE", "LONG", "MELODY"]) {
      expect(RING_PATTERNS[name].loop).not.toBe(true);
    }
  });

  // R19.1 — selectRingPattern returns exactly the named pattern, never another.
  it("selectRingPattern returns exactly the named pattern (R19.1)", () => {
    for (const name of ALL_PATTERNS) {
      expect(selectRingPattern(name)).toBe(RING_PATTERNS[name]);
    }
    expect(selectRingPattern("NOPE")).toBeUndefined();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
//  (b) TEMPLATE-STRUCTURE assertions against templates/bell_monitor.html text.
// ─────────────────────────────────────────────────────────────────────────────
describe("bell_monitor.html template wiring (structure)", () => {
  it("imports RING_PATTERNS/selectRingPattern from the shared kiosk module", () => {
    expect(html).toMatch(
      /import\s*\{[^}]*RING_PATTERNS[^}]*selectRingPattern[^}]*\}\s*from\s*["']\/static\/kiosk_shared\.js["']/
    );
  });

  // R19.2 — the five pattern controls are present and wired to playPattern.
  it("exposes a control for each of the five patterns wired to playPattern (R19.2)", () => {
    for (const name of ALL_PATTERNS) {
      expect(html).toMatch(new RegExp(`data-pattern=["']${name}["']`));
    }
    expect(html).toMatch(/function\s+playPattern/);
    expect(html).toMatch(/playPattern\(\s*btn\.dataset\.pattern\s*\)/);
  });

  // R19.3 — a visible ringing overlay is shown while playing.
  it("has a ringing overlay element shown while playing (R19.3)", () => {
    expect(html).toMatch(/id=["']ringOverlay["']/);
    expect(html).toMatch(/class=["']ring-indicator["']/);
    expect(html).toMatch(/function\s+showRingOverlay/);
    // overlay is made visible via the .active class
    expect(html).toMatch(/\.add\(\s*["']active["']\s*\)/);
    expect(html).toMatch(/ring-indicator\.active/);
  });

  // R19.4 — CONTINUOUS loops until a working Stop control fires.
  it("provides Stop controls that halt playback (R19.4)", () => {
    expect(html).toMatch(/id=["']stopBtn["']/);
    expect(html).toMatch(/id=["']overlayStopBtn["']/);
    expect(html).toMatch(/function\s+stopPlayback/);
    expect(html).toMatch(/getElementById\(\s*["']stopBtn["']\s*\)\.addEventListener\(\s*["']click["']\s*,\s*stopPlayback/);
    expect(html).toMatch(/getElementById\(\s*["']overlayStopBtn["']\s*\)\.addEventListener\(\s*["']click["']\s*,\s*stopPlayback/);
    // CONTINUOUS keeps looping while playing (the loop branch is present)
    expect(html).toMatch(/pattern\.loop/);
  });

  // R19.5 — live countdown to the next scheduled ring (display-only).
  it("shows a live next-ring countdown sourced from the bell-status API (R19.5)", () => {
    expect(html).toMatch(/id=["']countdown["']/);
    expect(html).toMatch(/function\s+updateCountdown/);
    expect(html).toMatch(/setInterval\(\s*updateCountdown\s*,\s*1000\s*\)/);
    expect(html).toMatch(/nextRingSeconds/);
    expect(html).toMatch(/\/api\/display\/bell-status\/live/);
    // clamp marker at zero
    expect(html).toMatch(/["']00:00["']/);
  });

  // R19.1 / push-driven — WS "ring" event triggers playPattern; "stop"/"update" handled.
  it("rings via push on the WS 'ring' event (R19.1, push-driven)", () => {
    expect(html).toMatch(/\/ws\/bell-monitor/);
    expect(html).toMatch(/case\s+["']ring["']\s*:/);
    expect(html).toMatch(/playPattern\(\s*data\.pattern/);
    expect(html).toMatch(/case\s+["']stop["']\s*:/);
    expect(html).toMatch(/case\s+["']update["']\s*:/);
    // reconnect-on-close mirrors the display
    expect(html).toMatch(/onclose\s*=\s*scheduleReconnect/);
  });
});
