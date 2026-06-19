"""Shared pytest fixtures for the backend test suite.

Everything here is designed so the suite runs deterministically and WITHOUT a
live llama.cpp/Ollama server (Requirement 20):

* ``seeded_db``   — an isolated in-memory SQLite ``Session`` seeded by the real
                    ``app.seed`` routine (R20.1, R20.4: catalogue/executor and
                    DB-backed handlers are exercisable against real seed data).
* ``stub_llm``    — monkeypatches the agent's model-call function so no network
                    request is ever made; returns a fixed OpenAI-compatible
                    response structure (R20.1, R20.3).
* ``notifier_spy``— records ``push_*`` calls made by the (future) notifier so
                    push paths can be asserted without WebSockets (R20.2).

NOTE ON FUTURE DEPENDENCIES (this is the scaffolding task, 1.1):
  - ``stub_llm`` targets ``app.services.agent._call_llm``, the name the agent
    module will expose after the rename in task 6.1. Today the module still
    defines ``_call_ollama``; the fixture patches whichever of the two exists
    (preferring ``_call_llm``) and is a no-op if neither is present, so importing
    this conftest never fails.
  - ``notifier_spy`` imports ``app.services.notifier`` lazily; that module does
    not exist until task 8.1. If it (or its ``push_*`` functions) is absent the
    fixture simply records nothing and patches nothing — it never errors.
"""
from __future__ import annotations

import importlib
from collections.abc import Generator
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

# ── A fixed, network-free model response ────────────────────────────────────
# Shape mirrors the llama.cpp / Ollama OpenAI-compatible chat-completion JSON
# that ``run_agent`` consumes (``choices[0].message`` with ``content`` and an
# optional ``tool_calls`` list). Tests may override the message via the
# ``stub_llm`` fixture's setter.
DEFAULT_STUB_RESPONSE: dict[str, Any] = {
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "This is a stubbed model response.",
                "tool_calls": [],
            },
            "finish_reason": "stop",
        }
    ],
    "model": "stub-model",
}


# ── In-memory database seeded with the real seeder ──────────────────────────
@pytest.fixture
def seeded_db(monkeypatch: pytest.MonkeyPatch) -> Generator[Session, None, None]:
    """Yield a SQLAlchemy ``Session`` backed by a fresh in-memory SQLite DB
    that has been seeded by the real ``app.seed.seed`` routine.

    A ``StaticPool`` keeps a single underlying connection alive for the whole
    fixture so the in-memory schema/data persist across the multiple sessions
    the seeder opens. We point the seeder (and ``app.db.session``) at this
    isolated engine via monkeypatch so the developer's real database is never
    touched.
    """
    from app.db.base import Base
    import app.db.session as db_session
    import app.seed as seed_module

    # Importing the seeder pulls in every ORM model, so Base.metadata is fully
    # populated before we create the schema.
    test_engine = create_engine(
        "sqlite://",  # in-memory
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    TestSession = sessionmaker(
        bind=test_engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
        class_=Session,
    )

    # Redirect both the session module and the seeder at the isolated engine.
    monkeypatch.setattr(db_session, "engine", test_engine, raising=False)
    monkeypatch.setattr(db_session, "SessionLocal", TestSession, raising=False)
    monkeypatch.setattr(seed_module, "engine", test_engine, raising=False)
    monkeypatch.setattr(seed_module, "session_scope", lambda: TestSession(), raising=False)

    Base.metadata.create_all(test_engine)
    seed_module.seed()

    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(test_engine)
        test_engine.dispose()


# ── Stubbed language model (no network) ─────────────────────────────────────
class _StubLLM:
    """Captures outbound calls and returns a configurable fixed response."""

    def __init__(self) -> None:
        self.response: dict[str, Any] = {
            "choices": [dict(c) for c in DEFAULT_STUB_RESPONSE["choices"]],
            "model": DEFAULT_STUB_RESPONSE["model"],
        }
        self.calls: list[dict[str, Any]] = []

    def set_response(self, response: dict[str, Any]) -> None:
        """Override the response the stubbed model returns."""
        self.response = response

    def set_message(self, message: dict[str, Any], finish_reason: str = "stop") -> None:
        """Convenience: wrap a single assistant ``message`` in the standard
        chat-completion envelope."""
        self.response = {
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "model": "stub-model",
        }

    async def __call__(self, messages: Any, use_tools: bool = True) -> dict[str, Any]:
        self.calls.append({"messages": messages, "use_tools": use_tools})
        return self.response


@pytest.fixture
def stub_llm(monkeypatch: pytest.MonkeyPatch) -> _StubLLM:
    """Monkeypatch the agent's model-call function so it never hits the network.

    Depends on task 6.1 (the rename of ``_call_ollama`` -> ``_call_llm``). To
    stay importable and useful before and after that rename, this patches
    ``_call_llm`` if it exists, otherwise ``_call_ollama`` if it exists, and is a
    harmless no-op if neither is defined yet. The returned ``_StubLLM`` exposes
    ``set_response`` / ``set_message`` to script the model and ``.calls`` to
    inspect the captured payloads.
    """
    stub = _StubLLM()
    agent = importlib.import_module("app.services.agent")
    for attr in ("_call_llm", "_call_ollama"):
        if hasattr(agent, attr):
            monkeypatch.setattr(agent, attr, stub, raising=False)
    return stub


# ── Notifier spy (records push_* calls) ─────────────────────────────────────
class _NotifierSpy:
    """Records every ``push_*`` call routed through the notifier."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.calls.append({"name": name, "args": args, "kwargs": kwargs})

    def calls_for(self, name: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["name"] == name]

    @property
    def count(self) -> int:
        return len(self.calls)


# The push_* surface the notifier module will expose (task 8.1). Listed here so
# the spy can patch whichever functions already exist without needing the module.
_PUSH_FUNCTIONS = (
    "push_class_update",
    "push_class_notification",
    "push_all_update",
    "push_all_notification",
    "push_bell_ring",
    "push_bell_stop",
    "push_bell_update",
)


@pytest.fixture
def notifier_spy(monkeypatch: pytest.MonkeyPatch) -> _NotifierSpy:
    """Record ``push_*`` calls without delivering them.

    The notifier module (``app.services.notifier``) does not exist until task
    8.1. This fixture imports it lazily and patches only the ``push_*``
    functions that are actually present; if the module or a given function is
    missing it simply skips it. That means the spy returns cleanly today (it
    will record nothing) and starts capturing real calls automatically once the
    notifier lands.
    """
    spy = _NotifierSpy()
    try:
        notifier = importlib.import_module("app.services.notifier")
    except ModuleNotFoundError:
        return spy

    def _make_recorder(fn_name: str):
        def _recorder(*args: Any, **kwargs: Any) -> bool:
            spy.record(fn_name, args, kwargs)
            return True

        return _recorder

    for fn_name in _PUSH_FUNCTIONS:
        if hasattr(notifier, fn_name):
            monkeypatch.setattr(notifier, fn_name, _make_recorder(fn_name), raising=False)

    return spy
