"""Agent-loop tests for the redesigned, pure model-driven engine.

Covers OPTIONAL spec tasks:

* 6.2 — Property 13: model calls always use the currently configured model.
* 6.4 — agent-loop example tests (model stubbed): content-only streaming,
        tool-call dispatch, the iteration-cap single-error path, and the two
        distinct model-error messages (overflow vs generic).
* 6.5 — fallback-removed + config smoke: the keyword-fallback helpers are gone,
        `run_agent` has no retry branch, the default model is a Qwen 2.5 3B
        Instruct family value, and the outbound payload uses
        `settings.LLM_TEMPERATURE`.

Everything runs WITHOUT a live model/server (Requirement 20): the LLM is stubbed
via the `stub_llm` fixture or a direct `_call_llm` monkeypatch, and the only HTTP
seam is `httpx.AsyncClient.post`, which is patched to capture the outbound
payload and return a canned 200 response.
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from hypothesis import given, settings as hyp_settings, strategies as st
from sqlalchemy import select

from app.core.config import Settings
from app.models.db_models import User
from app.services import agent


# ── helpers ─────────────────────────────────────────────────────────────────
async def _collect(gen) -> list[agent.StreamEvent]:
    """Drain an async generator of StreamEvents into a list."""
    return [ev async for ev in gen]


def _any_user(db) -> User:
    """Return any seeded user (the agent loop is user-agnostic for queries)."""
    return db.scalars(select(User)).first()


class _FakeResponse:
    """Minimal stand-in for an httpx.Response (status 200, OpenAI-shaped body)."""

    status_code = 200
    text = ""

    def json(self) -> dict[str, Any]:
        return {
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok", "tool_calls": []}, "finish_reason": "stop"}
            ],
            "model": "fake",
        }


# ════════════════════════════════════════════════════════════════════════════
#  6.2 — Property 13
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 13: Model calls always use the
# currently configured model — for any value of settings.LLM_MODEL in effect at
# call time, the outbound model-call payload's "model" field equals that value.
# Validates: Requirements 10.1, 10.4
#
# Seam used: we patch `httpx.AsyncClient.post` (the single HTTP call site inside
# the real `_call_llm`) to capture the `json=` payload and return a canned 200
# response. We vary `agent.settings.LLM_MODEL` (the same object `_call_llm` reads
# at call time) across random strings and assert the captured payload's "model"
# equals the value in effect for that call. No live server is contacted.
def test_property13_payload_model_matches_configured_model():
    captured: dict[str, Any] = {}

    async def _fake_post(self, url, json=None, **kwargs):
        captured["payload"] = json
        return _FakeResponse()

    @hyp_settings(max_examples=100, deadline=None)
    @given(model=st.text(min_size=1, max_size=80))
    def _check(model: str) -> None:
        original = agent.settings.LLM_MODEL
        agent.settings.LLM_MODEL = model
        try:
            with patch.object(httpx.AsyncClient, "post", _fake_post):
                asyncio.run(agent._call_llm([{"role": "user", "content": "hi"}], use_tools=False))
            # The payload's model must equal the model in effect at call time.
            assert captured["payload"]["model"] == model
            assert captured["payload"]["model"] == agent.settings.LLM_MODEL
        finally:
            agent.settings.LLM_MODEL = original

    _check()


# ════════════════════════════════════════════════════════════════════════════
#  6.4 — agent-loop example tests (model stubbed)
# ════════════════════════════════════════════════════════════════════════════
async def test_content_only_streams_tokens_and_done_no_tool_call(seeded_db, stub_llm):
    """R1.3 — a content-only model response streams token events and ends with
    `done`, emitting no `tool_call` event."""
    stub_llm.set_message({"role": "assistant", "content": "Hello there friend", "tool_calls": []})
    user = _any_user(seeded_db)

    events = await _collect(agent.run_agent(seeded_db, user, "hi"))
    types = [e.type for e in events]

    assert "tool_call" not in types
    assert types[-1] == "done"
    tokens = [e.content for e in events if e.type == "token"]
    assert tokens, "expected at least one token event"
    assert "".join(tokens) == "Hello there friend"


async def test_tool_call_then_content_dispatches_executor(seeded_db, monkeypatch):
    """R1.4 — a tool-call response is dispatched through `execute_tool`; the loop
    feeds the tool result back and the follow-up content-only response finishes
    with `done`."""
    # Script two model turns: first a tool call, then a plain content answer.
    tool_turn = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "call_1", "type": "function",
                         "function": {"name": "school_status", "arguments": "{}"}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    content_turn = {
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "All good.", "tool_calls": []},
             "finish_reason": "stop"}
        ]
    }
    responses = iter([tool_turn, content_turn])

    async def _scripted(messages, use_tools=True):
        return next(responses)

    monkeypatch.setattr(agent, "_call_llm", _scripted, raising=False)

    # Spy on execute_tool while still running the real dispatcher.
    real_execute = agent.execute_tool
    dispatched: list[str] = []

    def _spy_execute(db, user, tool_name, args, **kwargs):
        dispatched.append(tool_name)
        return real_execute(db, user, tool_name, args, **kwargs)

    monkeypatch.setattr(agent, "execute_tool", _spy_execute, raising=False)

    user = _any_user(seeded_db)
    events = await _collect(agent.run_agent(seeded_db, user, "what's happening?"))
    types = [e.type for e in events]

    assert dispatched == ["school_status"], "execute_tool should be dispatched once for the tool call"
    assert "tool_call" in types
    assert "tool_result" in types
    assert types[-1] == "done"
    tool_call_evs = [e for e in events if e.type == "tool_call"]
    assert tool_call_evs[0].tool_name == "school_status"


async def test_always_tool_calling_hits_cap_with_single_error(seeded_db, stub_llm, monkeypatch):
    """R4.1, R4.2 — if every model turn calls a tool, the loop reaches
    LLM_MAX_TOOL_ITERATIONS and yields EXACTLY ONE error event (no done)."""
    # school_status returns a weekend "message" that would short-circuit the
    # loop; pin "today" to this week's Monday so the loop runs to the cap
    # regardless of the day the suite runs.
    import app.services.timetable_ops as _tt
    from datetime import date as _date, timedelta as _td
    _mon = _date.today() - _td(days=_date.today().weekday())

    class _FixedDate(_date):
        @classmethod
        def today(cls):
            return _mon

    monkeypatch.setattr(_tt, "date", _FixedDate)
    stub_llm.set_message(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "school_status", "arguments": "{}"}}
            ],
        },
        finish_reason="tool_calls",
    )
    user = _any_user(seeded_db)

    events = await _collect(agent.run_agent(seeded_db, user, "loop forever"))
    error_events = [e for e in events if e.type == "error"]
    types = [e.type for e in events]

    assert len(error_events) == 1, f"expected exactly one error event, got {types}"
    assert "done" not in types
    # The loop dispatched a tool on every one of the capped iterations.
    assert types.count("tool_call") == agent.settings.LLM_MAX_TOOL_ITERATIONS


async def test_context_overflow_yields_single_distinct_error(seeded_db, monkeypatch):
    """R4.3 — a ContextOverflowError from the model call maps to the
    'Conversation too long...' error event."""
    async def _raise_overflow(messages, use_tools=True):
        raise agent.ContextOverflowError("n_ctx exceeded")

    monkeypatch.setattr(agent, "_call_llm", _raise_overflow, raising=False)
    user = _any_user(seeded_db)

    events = await _collect(agent.run_agent(seeded_db, user, "huge prompt"))
    error_events = [e for e in events if e.type == "error"]

    assert len(error_events) == 1
    assert error_events[0].content.startswith("Conversation too long")
    assert "done" not in [e.type for e in events]


async def test_generic_model_error_yields_single_distinct_error(seeded_db, monkeypatch):
    """R4.4 — a generic Exception from the model call maps to the
    'Could not reach the language model...' error event."""
    async def _raise_generic(messages, use_tools=True):
        raise Exception("connection refused")

    monkeypatch.setattr(agent, "_call_llm", _raise_generic, raising=False)
    user = _any_user(seeded_db)

    events = await _collect(agent.run_agent(seeded_db, user, "anything"))
    error_events = [e for e in events if e.type == "error"]

    assert len(error_events) == 1
    assert error_events[0].content.startswith("Could not reach the language model")
    assert "done" not in [e.type for e in events]


# ════════════════════════════════════════════════════════════════════════════
#  6.5 — fallback-removed + config smoke tests
# ════════════════════════════════════════════════════════════════════════════
def test_keyword_fallback_helpers_removed():
    """R1.1, R1.2 — the keyword-fallback machinery no longer exists."""
    assert not hasattr(agent, "_detect_fallback_tool")
    assert not hasattr(agent, "_extract_day")


def test_run_agent_has_no_retry_branch():
    """R4.6 — `run_agent` makes a single model call site per iteration with no
    retry/self-correction: error branches return instead of re-calling the model."""
    source = inspect.getsource(agent.run_agent)
    # Exactly one model call site — a retry-on-failure branch would add another.
    assert source.count("await _call_llm") == 1
    # Both distinct error messages are present and each error branch returns.
    assert "Conversation too long" in source
    assert "Could not reach the language model" in source


def test_default_model_is_qwen25_3b_instruct_family():
    """R10.2 — the default `settings.LLM_MODEL` is a Qwen 2.5 3B Instruct family
    value (case-insensitive 'qwen2.5' + '3b')."""
    default_model = Settings.model_fields["LLM_MODEL"].default
    low = default_model.lower()
    assert "qwen2.5" in low
    assert "3b" in low


def test_payload_uses_configured_temperature_and_model():
    """R10.3 — the outbound payload carries `settings.LLM_TEMPERATURE` (and the
    configured model), read at call time."""
    captured: dict[str, Any] = {}

    async def _fake_post(self, url, json=None, **kwargs):
        captured["payload"] = json
        return _FakeResponse()

    with patch.object(httpx.AsyncClient, "post", _fake_post):
        asyncio.run(agent._call_llm([{"role": "user", "content": "hi"}], use_tools=False))

    assert captured["payload"]["temperature"] == agent.settings.LLM_TEMPERATURE
    assert captured["payload"]["model"] == agent.settings.LLM_MODEL
