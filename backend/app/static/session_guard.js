/**
 * session_guard.js — activity-based session management for authenticated pages.
 *
 * Goals (per requirements):
 *   1. While the user is ACTIVE, the session never expires — even when chatting
 *      only over the WebSocket (which makes no HTTP requests). A lightweight
 *      heartbeat to /api/auth/me renews the JWT cookie via the server's
 *      SessionRenewalMiddleware.
 *   2. After 10 MINUTES of NO activity, the session ends and the user is sent
 *      to the login page immediately (not on the next click).
 *   3. Any 401 (cookie already gone/expired) redirects to login at once.
 *
 * Include ONLY on authenticated pages (chat, admin, settings) — never on the
 * public display / bell-monitor kiosks.
 */
(function () {
  "use strict";

  var IDLE_MS = 10 * 60 * 1000;     // hard inactivity limit → logout
  var HEARTBEAT_MS = 4 * 60 * 1000; // renew the cookie at most this often while active
  var CHECK_MS = 20 * 1000;         // how often we evaluate idle/heartbeat

  var lastActivity = Date.now();
  var lastHeartbeat = Date.now();
  var endedFlag = false;

  function markActivity() { lastActivity = Date.now(); }

  // Any of these count as the user being present.
  ["mousemove", "mousedown", "keydown", "touchstart", "scroll", "click", "wheel"]
    .forEach(function (evt) {
      window.addEventListener(evt, markActivity, { passive: true });
    });

  // Let app code (e.g. sending a chat message over the WebSocket) signal activity.
  window.markSessionActivity = markActivity;

  function goToLogin(reason) {
    if (endedFlag) return;
    endedFlag = true;
    try { fetch("/api/auth/logout", { method: "POST" }); } catch (e) { /* best effort */ }
    window.location.href = "/login" + (reason ? "?reason=" + reason : "");
  }

  async function heartbeat() {
    try {
      var r = await fetch("/api/auth/me", { cache: "no-store" });
      if (r.status === 401) { goToLogin("expired"); return false; }
      lastHeartbeat = Date.now();
      return true;
    } catch (e) {
      return false; // network blip — try again next tick, don't log the user out
    }
  }

  async function tick() {
    if (endedFlag) return;
    var idle = Date.now() - lastActivity;
    if (idle >= IDLE_MS) {           // inactive too long → end the session now
      goToLogin("timeout");
      return;
    }
    // The user has been active recently; keep the cookie fresh so a WS-only
    // chat session does not silently expire.
    if (Date.now() - lastHeartbeat >= HEARTBEAT_MS) {
      heartbeat();
    }
  }

  setInterval(tick, CHECK_MS);

  // Expose a manual end-session for the logout button.
  window.endSession = function () { goToLogin(); };
})();
