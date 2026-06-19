/**
 * kiosk_display.test.js — DOM/behavior example tests for the class display
 * (templates/display.html, task 12.1).
 *
 * Approach (option A, per task 12.2): exercise the REAL inline template script
 * by reading templates/display.html, substituting the Jinja placeholders,
 * injecting the body markup into jsdom, stripping the server-absolute
 * `import { statusColorClass } from "/static/kiosk_shared.js"` line and
 * evaluating the script body with the REAL statusColorClass passed in. The
 * template file itself is NOT modified.
 *
 * Coverage (all executable): R15.1-15.4, R16.1-16.5, R17.6, R18.3-18.5.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { statusColorClass } from "./kiosk_shared.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const TEMPLATE_PATH = path.resolve(__dirname, "../templates/display.html");

const REFRESH_INTERVAL = 5000; //  must match the template's fallback interval (R15.4, item E)
const RECONNECT_MS = 3000; //      must match the template's reconnect interval (R15.3)

// ── Fake WebSocket: captures constructed URL and lets tests drive callbacks ──
class FakeWebSocket {
  static instances = [];
  static reset() {
    FakeWebSocket.instances = [];
  }
  constructor(url) {
    this.url = url;
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    this.closed = false;
    FakeWebSocket.instances.push(this);
  }
  close() {
    this.closed = true;
  }
  emitOpen() {
    this.onopen && this.onopen({});
  }
  emitMessage(obj) {
    this.onmessage && this.onmessage({ data: JSON.stringify(obj) });
  }
  emitClose() {
    this.onclose && this.onclose({});
  }
}

function makeData(overrides = {}) {
  return {
    is_school_day: true,
    day: "Monday",
    current_period: { label: "Mathematics" },
    minutes_remaining: 5,
    next_event: null,
    periods: [
      {
        period: 1,
        subject: "Mathematics",
        teacher: "Mr A",
        start: "08:00",
        end: "08:40",
        status: "normal",
        type: "lesson",
      },
      {
        period: 2,
        subject: "English",
        teacher: "Ms B",
        start: "09:00",
        end: "09:40",
        status: "postponed",
        type: "lesson",
        original_time: "08:40–09:20",
        reason: "Teacher meeting",
      },
    ],
    ...overrides,
  };
}

let currentData;
let fetchSpy;
let wakeLockRequest;
let fullscreenSpy;
let docListeners;
let realAddEventListener;

function loadTemplateHtml() {
  let html = fs.readFileSync(TEMPLATE_PATH, "utf8");
  html = html
    .replace(/\{\{\s*class_name\s*\}\}/g, "Form 1A")
    .replace(/\{\{\s*school_name\s*\}\}/g, "Test");
  return html;
}

function extractBodyMarkup(html) {
  const m = html.match(/<body>([\s\S]*?)<script type="module">/);
  if (!m) throw new Error("Could not locate <body> markup in template");
  return m[1];
}

function extractScriptBody(html) {
  const m = html.match(/<script type="module">([\s\S]*?)<\/script>/);
  if (!m) throw new Error("Could not locate inline module script in template");
  return m[1].replace(
    /import\s*\{[^}]*\}\s*from\s*["'][^"']*kiosk_shared\.js["'];?/,
    ""
  );
}

function bootDisplay() {
  const html = loadTemplateHtml();
  document.body.innerHTML = extractBodyMarkup(html);
  const scriptBody = extractScriptBody(html);
  // eslint-disable-next-line no-new-func
  const run = new Function("statusColorClass", scriptBody);
  run(statusColorClass);
}

async function flush() {
  for (let i = 0; i < 12; i++) {
    await Promise.resolve();
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2024-01-15T08:05:00"));

  docListeners = [];
  realAddEventListener = document.addEventListener.bind(document);
  document.addEventListener = (type, handler, opts) => {
    docListeners.push([type, handler, opts]);
    return realAddEventListener(type, handler, opts);
  };

  currentData = makeData();

  fetchSpy = vi.fn(() =>
    Promise.resolve({
      ok: true,
      json: () => Promise.resolve(currentData),
    })
  );
  vi.stubGlobal("fetch", fetchSpy);

  FakeWebSocket.reset();
  vi.stubGlobal("WebSocket", FakeWebSocket);

  wakeLockRequest = vi.fn(() =>
    Promise.resolve({ addEventListener: vi.fn(), release: vi.fn() })
  );
  Object.defineProperty(navigator, "wakeLock", {
    configurable: true,
    value: { request: wakeLockRequest },
  });

  fullscreenSpy = vi.fn();
  document.documentElement.requestFullscreen = fullscreenSpy;
});

afterEach(() => {
  for (const [type, handler, opts] of docListeners) {
    document.removeEventListener(type, handler, opts);
  }
  document.addEventListener = realAddEventListener;
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("R15 push-driven refresh", () => {
  it("WS update push re-fetches the latest timetable (R15.1)", async () => {
    bootDisplay();
    await flush();
    const callsAfterBoot = fetchSpy.mock.calls.length;
    expect(callsAfterBoot).toBeGreaterThanOrEqual(1);

    const ws = FakeWebSocket.instances.at(-1);
    expect(ws).toBeTruthy();
    ws.emitMessage({ type: "update" });
    await flush();

    expect(fetchSpy.mock.calls.length).toBe(callsAfterBoot + 1);
  });

  it("WS notification push shows the banner message text (R15.2)", async () => {
    bootDisplay();
    await flush();

    const ws = FakeWebSocket.instances.at(-1);
    ws.emitMessage({
      type: "notification",
      message: "School closing early",
      emergency: false,
    });
    await flush();

    const banner = document.getElementById("notification");
    expect(banner.classList.contains("show")).toBe(true);
    expect(document.getElementById("notifText").textContent).toBe(
      "School closing early"
    );
  });

  it("WS close schedules a reconnect on a fixed interval (R15.3)", async () => {
    bootDisplay();
    await flush();
    expect(FakeWebSocket.instances.length).toBe(1);

    const ws = FakeWebSocket.instances.at(-1);
    ws.emitClose();

    await vi.advanceTimersByTimeAsync(RECONNECT_MS - 1);
    expect(FakeWebSocket.instances.length).toBe(1);

    await vi.advanceTimersByTimeAsync(1);
    expect(FakeWebSocket.instances.length).toBe(2);
    expect(FakeWebSocket.instances.at(-1).url).toContain(
      "/ws/display/Form%201A"
    );
  });

  it("periodic fetch interval refreshes as a fallback (R15.4)", async () => {
    bootDisplay();
    await flush();
    const callsAfterBoot = fetchSpy.mock.calls.length;

    await vi.advanceTimersByTimeAsync(REFRESH_INTERVAL);
    await flush();

    expect(fetchSpy.mock.calls.length).toBeGreaterThan(callsAfterBoot);
  });
});

describe("R16 render + animation + countdown", () => {
  it("renders current period, periods, clock, and date (R16.1)", async () => {
    bootDisplay();
    await flush();

    const currentInfo = document.getElementById("currentInfo");
    expect(currentInfo.style.display).toBe("flex");
    expect(document.getElementById("currentSubject").textContent).toBe(
      "Mathematics"
    );

    const rows = document.querySelectorAll("#timetable .period-row");
    expect(rows.length).toBe(2);
    expect(rows[0].textContent).toContain("Mathematics");
    expect(rows[1].textContent).toContain("English");
    expect(rows[0].classList.contains("current")).toBe(true);

    expect(document.getElementById("timeDisplay").textContent).toMatch(
      /^\d{2}:\d{2}:\d{2}$/
    );
    expect(document.getElementById("dateDisplay").textContent).toBe(
      "15 Jan 2024"
    );
    expect(document.getElementById("dayDisplay").textContent).toBe("Monday");
  });

  it("applies the changed class to a row whose data changed between renders (R16.2)", async () => {
    bootDisplay();
    await flush();

    currentData = makeData();
    currentData.periods[1].status = "cancelled";

    const ws = FakeWebSocket.instances.at(-1);
    ws.emitMessage({ type: "update" });
    await flush();

    const rows = document.querySelectorAll("#timetable .period-row");
    expect(rows[1].classList.contains("changed")).toBe(true);
    expect(rows[0].classList.contains("changed")).toBe(false);
  });

  it("adds the board pulse animation class on a push update (R16.3)", async () => {
    bootDisplay();
    await flush();

    const ws = FakeWebSocket.instances.at(-1);
    ws.emitMessage({ type: "update" });
    await flush();

    expect(
      document.getElementById("timetable").classList.contains("pulse")
    ).toBe(true);
  });

  it("countdown decrements each second (R16.4)", async () => {
    currentData = makeData({ minutes_remaining: 5 });
    bootDisplay();
    await flush();

    const el = document.getElementById("countdownTime");
    expect(el.textContent).toBe("05:00");

    await vi.advanceTimersByTimeAsync(1000);
    expect(el.textContent).toBe("04:59");

    await vi.advanceTimersByTimeAsync(1000);
    expect(el.textContent).toBe("04:58");
  });

  it("countdown clamps to 00:00 when remaining time reaches zero (R16.5)", async () => {
    currentData = makeData({ minutes_remaining: 0.2 });
    bootDisplay();
    await flush();

    // The period ends: subsequent fallback polls (every 5s) report it as over,
    // so the anchored countdown reaches and clamps at zero.
    currentData = makeData({ minutes_remaining: 0 });
    await vi.advanceTimersByTimeAsync(20000);
    expect(document.getElementById("countdownTime").textContent).toBe("00:00");
  });
});

describe("R17.6 original-vs-new time", () => {
  it("shows the struck-through original time beside the new time (R17.6)", async () => {
    bootDisplay();
    await flush();

    const rows = document.querySelectorAll("#timetable .period-row");
    const changedRow = rows[1];
    const orig = changedRow.querySelector(".period-time .orig");
    expect(orig).toBeTruthy();
    expect(orig.textContent).toBe("08:40–09:20");
    expect(changedRow.querySelector(".period-time").textContent).toContain(
      "09:00–09:40"
    );
  });
});

describe("R18 kiosk controls", () => {
  it("requests a screen wake lock on load (R18.3)", async () => {
    bootDisplay();
    await flush();

    expect(wakeLockRequest).toHaveBeenCalledWith("screen");
  });

  it("re-requests the wake lock when the page becomes visible (R18.4)", async () => {
    bootDisplay();
    await flush();
    const callsAfterLoad = wakeLockRequest.mock.calls.length;

    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "visible",
    });
    document.dispatchEvent(new Event("visibilitychange"));
    await flush();

    expect(wakeLockRequest.mock.calls.length).toBe(callsAfterLoad + 1);
  });

  it("fullscreen button triggers requestFullscreen (R18.5)", async () => {
    bootDisplay();
    await flush();

    document.getElementById("fullscreenBtn").click();

    expect(fullscreenSpy).toHaveBeenCalledTimes(1);
  });
});
