"""Tasks 5.2–5.5 — property and example tests for the system-prompt builder.

These exercise ``app.services.context.build_system_prompt`` (re-engineered in
Thrust 1.C) directly. The builder takes an injectable ``now`` clock so every
test is fully deterministic — no wall-clock, no network, no model. Token budget
is measured with the same ``estimate_tokens`` helper the builder uses, so the
budget property is checked against the production measure (design Property 4).

Covered tasks / properties:
  * 5.2 — Property 4: System prompt stays within the token budget (R3.4, R3.6, R3.7)
  * 5.3 — Property 5: System prompt content coverage (R3.1, R3.2)
  * 5.4 — Property 6: System prompt determinism (R20.3)
  * 5.5 — Prompt example tests: behavioral contract + catalogue-exact names (R3.3, R3.5)
"""
from __future__ import annotations

from datetime import date, datetime, time

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from app.models.db_models import User
from app.models.enums import Role
from app.services import agent
from app.services.context import (
    MAX_PROMPT_TOKENS,
    _DAY_NAMES,
    _role_permissions,
    build_system_prompt,
    estimate_tokens,
)
from app.core.config import settings as app_settings


# ── Helpers ─────────────────────────────────────────────────────────────────
def _users_by_role(db) -> dict[Role, User]:
    """One representative seeded user per role (first found)."""
    out: dict[Role, User] = {}
    for u in db.scalars(select(User)).all():
        out.setdefault(u.role, u)
    return out


def _is_weekend(d: datetime) -> bool:
    return d.weekday() >= 5


# Hypothesis settings shared by the prompt PBTs. The seeded_db fixture is
# function-scoped and intentionally reused (read-only) across generated
# examples, so we suppress that health check; building the prompt is pure with
# respect to the DB so reuse is safe. Deadlines are disabled because the first
# example pays a one-off tokenizer-probe / DB warm-up cost.
_PBT = settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

# A date range spanning several years guarantees coverage of all five weekdays
# AND both weekend days.
_DATES = st.dates(min_value=date(2024, 1, 1), max_value=date(2027, 12, 31))
_TIMES = st.times()


# ════════════════════════════════════════════════════════════════════════════
# 5.2 — Property 4: System prompt stays within the token budget (R3.4, R3.6, R3.7)
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 4: For any requesting user role
# and any current weekday (including weekends and maximal teaching assignments),
# the system prompt is at most 1200 tokens as measured by the shared
# estimate_tokens function; and the weekend instruction is present on weekend
# days exactly when it fits within the budget and is otherwise omitted.
@_PBT
@given(role=st.sampled_from(list(Role)), d=_DATES, t=_TIMES)
def test_property4_prompt_within_token_budget(seeded_db, role, d, t):
    users = _users_by_role(seeded_db)
    user = users.get(role)
    assume(user is not None)

    now = datetime.combine(d, t)
    prompt = build_system_prompt(seeded_db, user, now=now)

    # Core budget invariant (R3.6): never exceed 1200 tokens.
    assert estimate_tokens(prompt) <= MAX_PROMPT_TOKENS

    # Weekend-rule presence (R3.4, R3.7). The assembled prompt sits well under
    # budget for every seeded user, so the weekend rule must be present on
    # Sat/Sun and absent on weekdays. We also assert the budget still holds
    # whichever branch we are in (it is the same invariant, re-checked per the
    # property's "while the core prompt remains within budget" clause).
    if _is_weekend(now):
        assert "WEEKEND" in prompt
        assert estimate_tokens(prompt) <= MAX_PROMPT_TOKENS
    else:
        assert "WEEKEND" not in prompt


def test_property4_weekend_rule_present_on_saturday_and_sunday(seeded_db):
    """Concrete witnesses for the weekend branch with injected clocks."""
    users = _users_by_role(seeded_db)
    user = next(iter(users.values()))

    saturday = datetime(2026, 6, 13, 12, 0)   # Saturday
    sunday = datetime(2026, 6, 14, 9, 30)     # Sunday
    weekday = datetime(2026, 6, 8, 9, 15)     # Monday

    sat_prompt = build_system_prompt(seeded_db, user, now=saturday)
    sun_prompt = build_system_prompt(seeded_db, user, now=sunday)
    mon_prompt = build_system_prompt(seeded_db, user, now=weekday)

    assert "WEEKEND" in sat_prompt
    assert "ask which weekday" in sat_prompt
    assert "WEEKEND" in sun_prompt
    assert "WEEKEND" not in mon_prompt

    for p in (sat_prompt, sun_prompt, mon_prompt):
        assert estimate_tokens(p) <= MAX_PROMPT_TOKENS


# ════════════════════════════════════════════════════════════════════════════
# 5.3 — Property 5: System prompt content coverage (R3.1, R3.2)
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 5: For any requesting user and
# any date, the system prompt contains the assistant identity, the current date,
# the current day name, the user's display name, the user's role label, and the
# permission-scope text designated for that user's role.
@_PBT
@given(role=st.sampled_from(list(Role)), d=_DATES, t=_TIMES)
def test_property5_prompt_content_coverage(seeded_db, role, d, t):
    users = _users_by_role(seeded_db)
    user = users.get(role)
    assume(user is not None)

    now = datetime.combine(d, t)
    prompt = build_system_prompt(seeded_db, user, now=now)

    day_name = _DAY_NAMES[now.weekday()]
    current_date = now.strftime("%d %B %Y")
    role_label = user.role.value.replace("_", " ").title()

    # Assistant identity (R3.1).
    assert app_settings.ASSISTANT_NAME in prompt
    # Current date + current day name (R3.1).
    assert current_date in prompt
    assert day_name in prompt
    # User display name + role label (R3.1).
    assert user.display_name in prompt
    assert role_label in prompt
    # Permission-scope text for that role (R3.2).
    assert _role_permissions(user.role) in prompt


# ════════════════════════════════════════════════════════════════════════════
# 5.4 — Property 6: System prompt determinism (R20.3)
# ════════════════════════════════════════════════════════════════════════════
# Feature: agentic-assistant-upgrade, Property 6: For any fixed user, role, and
# date, building the system prompt twice produces identical (byte-for-byte) output.
@_PBT
@given(role=st.sampled_from(list(Role)), d=_DATES, t=_TIMES)
def test_property6_prompt_determinism(seeded_db, role, d, t):
    users = _users_by_role(seeded_db)
    user = users.get(role)
    assume(user is not None)

    now = datetime.combine(d, t)
    first = build_system_prompt(seeded_db, user, now=now)
    second = build_system_prompt(seeded_db, user, now=now)

    assert first == second
    # Byte-identical, not merely equal-after-normalization.
    assert first.encode("utf-8") == second.encode("utf-8")


def test_property6_determinism_fixed_clock_example(seeded_db):
    """Concrete fixed-clock witness (weekday and weekend)."""
    user = next(iter(_users_by_role(seeded_db).values()))
    for now in (datetime(2026, 6, 8, 9, 15), datetime(2026, 6, 13, 12, 0)):
        a = build_system_prompt(seeded_db, user, now=now)
        b = build_system_prompt(seeded_db, user, now=now)
        assert a == b


# ════════════════════════════════════════════════════════════════════════════
# 5.5 — Prompt example tests: behavioral contract + catalogue-exact names
#       (R3.3, R3.5)
# ════════════════════════════════════════════════════════════════════════════
_WEEKDAY_NOW = datetime(2026, 6, 8, 9, 15)  # Monday


def test_behavioral_contract_text_present(seeded_db):
    """R3.3 — the prompt states run-queries-immediately and preview/confirm."""
    user = next(iter(_users_by_role(seeded_db).values()))
    prompt = build_system_prompt(seeded_db, user, now=_WEEKDAY_NOW)

    lowered = prompt.lower()
    # Run query tools immediately.
    assert "immediately" in lowered
    # Preview-and-confirm wording for writes.
    assert "preview" in lowered
    assert "confirm" in lowered


def test_prompt_tool_names_match_catalogue(seeded_db):
    """R3.5 — every tool name referenced in the prompt exists in the agent
    catalogue exactly (no drift between prompt and TOOLS)."""
    user = next(iter(_users_by_role(seeded_db).values()))
    prompt = build_system_prompt(seeded_db, user, now=_WEEKDAY_NOW)

    catalogue = {t["function"]["name"] for t in agent.TOOLS}

    # Names the prompt is expected to reference verbatim.
    referenced = {
        "lookup_timetable",
        "lookup_person",
        "lookup_subject",
        "school_status",
        "bell_schedule",
        "list_staff",
        "search_info",
        "check_availability",
        "get_history",
        "modify_period",
        "notify_class",
        "school_event",
    }
    for name in referenced:
        assert name in prompt, f"prompt should reference {name}"
        assert name in catalogue, f"{name} drifted from the agent catalogue"


def test_prompt_parameter_names_match_catalogue(seeded_db):
    """R3.5 — referenced parameter/enum values match the catalogue exactly:
    modify_period.action ∈ {postpone,cancel,swap}; notify_class type=late;
    school_event event_type=modify_bell."""
    user = next(iter(_users_by_role(seeded_db).values()))
    prompt = build_system_prompt(seeded_db, user, now=_WEEKDAY_NOW)

    specs = {t["function"]["name"]: t["function"]["parameters"] for t in agent.TOOLS}

    # modify_period action enum matches the catalogue.
    modify_actions = specs["modify_period"]["properties"]["action"]["enum"]
    assert set(modify_actions) == {"postpone", "cancel", "swap", "extend", "shorten", "self_study"}
    for action in ("postpone", "cancel", "swap"):
        assert f'action="{action}"' in prompt

    # notify_class type=late is in the catalogue and referenced in the prompt.
    notify_types = specs["notify_class"]["properties"]["type"]["enum"]
    assert "late" in notify_types
    assert 'type="late"' in prompt

    # school_event event_type=modify_bell is in the catalogue; the prompt
    # references a school_event example (cancel_assembly) verbatim.
    event_types = specs["school_event"]["properties"]["event_type"]["enum"]
    assert "modify_bell" in event_types
    assert 'event_type="cancel_assembly"' in prompt
