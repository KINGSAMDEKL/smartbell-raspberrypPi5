"""Notifier tests — tasks 8.2, 8.3, 8.5 (`services/notifier.py`).

Covers the sync→async push bridge and the prune-and-continue async senders:

* 8.2 — Property 16: push scheduling never blocks or breaks the write (R14.3).
* 8.3 — Property 17: the notifier prunes only failed connections and tolerates
        an empty connection set (R14.5, R14.6).
* 8.5 — Bridge cross-thread delivery (R14.4), non-blocking delivery (R14.2), and
        kiosk pages served without auth (R18.1, R18.2).

The notifier owns MODULE-LEVEL state (`_loop`, `display_connections`,
`bell_monitor_connections`). The autouse `_notifier_state` fixture snapshots and
restores all three so tests never leak into each other or into the real app.
Property tests reset the registries at the START of every Hypothesis example as
well, because a function-scoped fixture only runs once per test.

No live model and no real server are used (Requirement 20).
"""
from __future__ import annotations

import asyncio
import threading

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.services import notifier


# ── Module-state guard ──────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _notifier_state():
    """Snapshot/restore the notifier's module-level state around every test."""
    saved_display = {k: list(v) for k, v in notifier.display_connections.items()}
    saved_bell = list(notifier.bell_monitor_connections)
    saved_loop = notifier._loop

    notifier.display_connections.clear()
    notifier.bell_monitor_connections.clear()
    notifier._loop = None
    try:
        yield
    finally:
        notifier.display_connections.clear()
        for k, v in saved_display.items():
            notifier.display_connections[k] = v
        notifier.bell_monitor_connections.clear()
        notifier.bell_monitor_connections.extend(saved_bell)
        notifier._loop = saved_loop


# ── Test doubles ────────────────────────────────────────────────────────────
class FakeWS:
    """A WebSocket double whose async ``send_json`` records payloads and can be
    told to raise (to exercise the prune path)."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.received: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        if self.fail:
            raise RuntimeError("simulated send failure")
        self.received.append(payload)


class EventWS:
    """Records the payload and sets a threading.Event so another thread can
    wait for cross-thread delivery."""

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.delivered = threading.Event()

    async def send_json(self, payload: dict) -> None:
        self.received.append(payload)
        self.delivered.set()


class BlockingWS:
    """Blocks inside ``send_json`` until ``release`` is set, recording when
    delivery actually completes. Used to prove ``push_*`` returns before the
    coroutine finishes sending."""

    def __init__(self, release: threading.Event) -> None:
        self.release = release
        self.delivered = threading.Event()

    async def send_json(self, payload: dict) -> None:
        self.release.wait()
        self.delivered.set()


class RaisingLoop:
    """A loop stub whose ``call_soon_threadsafe`` raises RuntimeError, mimicking
    a closed/closing loop (R14.3)."""

    def call_soon_threadsafe(self, *_args, **_kwargs):
        raise RuntimeError("event loop is closed")


# Every sync wrapper paired with representative args.
_PUSH_CALLS = [
    ("push_class_update", ("Form 1A",), {}),
    ("push_class_notification", ("Form 1A", "Period 3 postponed"), {}),
    ("push_all_update", (), {}),
    ("push_all_notification", ("School closing early",), {}),
    ("push_bell_ring", ("SINGLE",), {}),
]


# ════════════════════════════════════════════════════════════════════════════
#  8.2 — Property 16: push scheduling never blocks or breaks the write (R14.3)
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 16: Push scheduling never blocks
# or breaks the write. For any state of the event-loop binding (bound, unbound,
# or raising on schedule), the synchronous push_* wrapper returns promptly
# without raising, so the producing write action still returns its result.
@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    loop_state=st.sampled_from(["unbound", "bound", "raising"]),
    call_index=st.integers(min_value=0, max_value=len(_PUSH_CALLS) - 1),
)
def test_property16_push_never_blocks_or_raises(loop_state, call_index):
    fn_name, args, kwargs = _PUSH_CALLS[call_index]
    fn = getattr(notifier, fn_name)

    # Reset per-example state (the autouse fixture only runs once per test).
    notifier._loop = None

    real_loop = None
    try:
        if loop_state == "unbound":
            notifier._loop = None
            expected = False
        elif loop_state == "bound":
            # A real, open loop. call_soon_threadsafe only queues — the loop is
            # never run, so the queued coroutine factory is never invoked.
            real_loop = asyncio.new_event_loop()
            notifier.bind_event_loop(real_loop)
            expected = True
        else:  # raising
            notifier.bind_event_loop(RaisingLoop())
            expected = False

        # Must never raise, and must return the documented boolean promptly.
        result = fn(*args, **kwargs)
        assert result is expected
    finally:
        notifier._loop = None
        if real_loop is not None:
            real_loop.close()


# ════════════════════════════════════════════════════════════════════════════
#  8.3 — Property 17: prune only failed connections, tolerate empty set
#         (R14.5, R14.6)
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 17: Notifier prunes only failed
# connections and tolerates an empty set. For any set of display connections in
# which an arbitrary subset fails on send, after a push every non-failing
# connection received the message, exactly the failing ones are removed from the
# registry, no exception propagates, and the empty-set case completes cleanly.
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(fails=st.lists(st.booleans(), min_size=0, max_size=8))
def test_property17_class_display_prunes_only_failed(fails):
    class_name = "Form 1A"
    notifier.display_connections.clear()

    conns = [FakeWS(fail=f) for f in fails]
    for ws in conns:
        notifier.register_display(class_name, ws)

    payload = {"type": "notification", "message": "hi", "emergency": False}

    # Must complete with no exception, even when fails is empty (N=0, R14.6).
    asyncio.run(notifier.notify_class_display(class_name, message="hi"))

    # Non-failing connections each received exactly the payload; failing none.
    for ws, f in zip(conns, fails):
        if f:
            assert ws.received == []
        else:
            assert ws.received == [payload]

    # Exactly the failing connections were pruned; survivors stay registered.
    remaining = notifier.display_connections.get(class_name, [])
    assert all(not ws.fail for ws in remaining)
    assert len(remaining) == sum(1 for f in fails if not f)
    assert set(id(ws) for ws in remaining) == set(
        id(ws) for ws, f in zip(conns, fails) if not f
    )


# Feature: agentic-assistant-upgrade, Property 17: Notifier prunes only failed
# connections and tolerates an empty set (bell-monitor sender variant).
@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(fails=st.lists(st.booleans(), min_size=0, max_size=8))
def test_property17_bell_monitors_prunes_only_failed(fails):
    notifier.bell_monitor_connections.clear()

    conns = [FakeWS(fail=f) for f in fails]
    for ws in conns:
        notifier.register_bell_monitor(ws)

    event = {"type": "ring", "pattern": "SINGLE"}

    asyncio.run(notifier.notify_bell_monitors(event))

    for ws, f in zip(conns, fails):
        if f:
            assert ws.received == []
        else:
            assert ws.received == [event]

    remaining = notifier.bell_monitor_connections
    assert all(not ws.fail for ws in remaining)
    assert len(remaining) == sum(1 for f in fails if not f)


# ════════════════════════════════════════════════════════════════════════════
#  8.5 — Bridge cross-thread + non-blocking + kiosk-access example tests
# ════════════════════════════════════════════════════════════════════════════
def _run_loop_in_thread() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    """Start a real asyncio loop in a daemon background thread and return it."""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner():
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    ready.wait(timeout=5)
    return loop, thread


def _stop_loop(loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def test_cross_thread_push_reaches_monitor():
    """R14.4: a push_bell_ring issued from the MAIN thread is marshalled onto
    the bound background loop and reaches a fake bell monitor."""
    loop, thread = _run_loop_in_thread()
    try:
        notifier.bind_event_loop(loop)
        ws = EventWS()
        notifier.register_bell_monitor(ws)

        scheduled = notifier.push_bell_ring("SINGLE")
        assert scheduled is True

        assert ws.delivered.wait(timeout=5), "bell event never delivered"
        assert ws.received == [{"type": "ring", "pattern": "SINGLE"}]
    finally:
        _stop_loop(loop, thread)


def test_push_returns_before_delivery_completes():
    """R14.2: the sync push_* wrapper returns immediately while delivery is
    still pending (it does not block on send_json)."""
    loop, thread = _run_loop_in_thread()
    release = threading.Event()
    try:
        notifier.bind_event_loop(loop)
        ws = BlockingWS(release)
        notifier.register_bell_monitor(ws)

        scheduled = notifier.push_bell_ring("SINGLE")
        assert scheduled is True
        # Delivery is blocked inside send_json; push must already have returned.
        assert not ws.delivered.is_set()

        # Release and confirm delivery does eventually complete.
        release.set()
        assert ws.delivered.wait(timeout=5)
    finally:
        release.set()
        _stop_loop(loop, thread)


def test_kiosk_pages_served_without_auth():
    """R18.1: the class display page returns HTTP 200 with no authentication
    cookie (public kiosk).

    The bell monitor page is admin-only (same rule as the Admin Panel), so an
    unauthenticated request is redirected to /login rather than served.
    """
    from fastapi.testclient import TestClient
    from app.main import app

    client = TestClient(app, follow_redirects=False)

    resp_display = client.get("/display/Form%201A")
    assert resp_display.status_code == 200

    # Bell monitor now requires an admin session: no cookie → redirect to login.
    resp_monitor = client.get("/bell-monitor")
    assert resp_monitor.status_code == 302
    assert resp_monitor.headers["location"] == "/login"
