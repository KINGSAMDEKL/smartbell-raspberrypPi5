"""Tool catalogue + executor tests for the agentic-assistant-upgrade.

Covers spec tasks 2.2, 2.4, 2.5, 2.6 (all OPTIONAL test sub-tasks) against the
single-source tool catalogue and the total executor in
``app.services.agent``.  Everything here runs WITHOUT a live language model
(Requirement 20): the catalogue is inspected as plain data and ``execute_tool``
is driven with constructed names/args.

Property tests use Hypothesis with a minimum of 100 examples each. Each property
test carries the canonical
``# Feature: agentic-assistant-upgrade, Property N: <text>`` tag comment.

  * 2.2 — Property 1: Tool catalogue structural integrity (R2.4, R2.5)
  * 2.4 — Property 2: Executor rejects unknown tools and missing required params (R2.6, R2.7)
  * 2.5 — Property 3: Executor converts handler exceptions into structured errors (R4.5)
  * 2.6 — catalogue-coverage example tests (R2.1, R2.2, R2.3)
"""
from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.models.enums import BellPattern
from app.services import agent
from app.services.agent import TOOL_DEFS, TOOL_SPECS, TOOLS, execute_tool


# ─────────────────────────────────────────────────────────────────────────────
# Helpers / shared catalogue facts
# ─────────────────────────────────────────────────────────────────────────────

# Names projected into the model-facing catalogue.
_CATALOGUE_NAMES: list[str] = [t["function"]["name"] for t in TOOLS]

# Every declared parameter name across all tools (used to build realistic args).
_ALL_PARAM_NAMES: list[str] = sorted(
    {
        param
        for t in TOOLS
        for param in t["function"]["parameters"].get("properties", {})
    }
)


def _fn(name: str) -> dict[str, Any]:
    """Return the model-facing ``function`` object for a tool by name."""
    for t in TOOLS:
        if t["function"]["name"] == name:
            return t["function"]
    raise AssertionError(f"tool {name!r} not present in TOOLS")


def _params(name: str) -> dict[str, Any]:
    return _fn(name)["parameters"]


def _enum_of(name: str, param: str) -> list[Any]:
    return _params(name)["properties"][param]["enum"]


# ─────────────────────────────────────────────────────────────────────────────
# 2.2 — Property 1: Tool catalogue structural integrity
# Feature: agentic-assistant-upgrade, Property 1: Tool catalogue structural integrity
# Validates: Requirements 2.4, 2.5
# ─────────────────────────────────────────────────────────────────────────────
def test_property1_catalogue_structural_integrity() -> None:
    """For every tool: every declared parameter has an explicit JSON-Schema
    ``type``, and the advertised ``required`` list (TOOLS) is exactly equal to
    the ``required`` list the executor validates against (TOOL_SPECS) — no drift.

    Exhaustive over all tools in the catalogue (allowed by the task in place of a
    100-example PBT; the catalogue is finite and fully enumerated here).
    """
    assert TOOLS, "catalogue must not be empty"

    for tool in TOOLS:
        fn = tool["function"]
        name = fn["name"]
        params = fn["parameters"]

        # The parameter object itself is a JSON-Schema object.
        assert params.get("type") == "object", f"{name}: parameters must be an object schema"

        # Every declared parameter must carry an explicit JSON-Schema "type" (R2.5).
        for param_name, schema in params.get("properties", {}).items():
            assert "type" in schema, f"{name}.{param_name} is missing an explicit 'type'"
            assert isinstance(schema["type"], str) and schema["type"], (
                f"{name}.{param_name} 'type' must be a non-empty string"
            )

        # Advertised required must equal the executor-validated required (R2.4).
        advertised_required = params.get("required", [])
        validated_required = TOOL_SPECS[name]["required"]
        assert advertised_required == validated_required, (
            f"{name}: advertised required {advertised_required} != "
            f"validated required {validated_required}"
        )

        # Every required param must actually be a declared property.
        for req in advertised_required:
            assert req in params.get("properties", {}), (
                f"{name}: required param {req!r} is not declared in properties"
            )

    # The set of names projected to TOOLS and to TOOL_SPECS must match exactly.
    assert set(_CATALOGUE_NAMES) == set(TOOL_SPECS), "TOOLS and TOOL_SPECS names diverge"


# ─────────────────────────────────────────────────────────────────────────────
# 2.4 — Property 2: Executor rejects unknown tools and missing required params
# Feature: agentic-assistant-upgrade, Property 2: Executor rejects unknown tools and missing required parameters
# Validates: Requirements 2.6, 2.7
# ─────────────────────────────────────────────────────────────────────────────
@st.composite
def _name_and_args(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    """Generate a tool name (mix of in/out of catalogue) and an arg dict whose
    required keys are frequently absent (i.e. "required keys removed")."""
    name = draw(
        st.one_of(
            st.sampled_from(_CATALOGUE_NAMES),
            st.text(min_size=1, max_size=12).filter(lambda s: s not in TOOL_SPECS),
        )
    )
    args = draw(
        st.dictionaries(
            keys=st.one_of(
                st.sampled_from(_ALL_PARAM_NAMES) if _ALL_PARAM_NAMES else st.text(),
                st.text(max_size=6),
            ),
            values=st.one_of(
                st.none(),
                st.just(""),
                st.text(max_size=8),
                st.integers(),
            ),
            max_size=6,
        )
    )
    return name, args


@settings(max_examples=200)
@given(_name_and_args())
def test_property2_unknown_and_missing_parameter(payload: tuple[str, dict[str, Any]]) -> None:
    """execute_tool returns the correct structured error and NEVER raises.

    - Unknown tool name             -> {"error": "unknown_tool", ...}      (R2.6)
    - Known tool, required missing   -> {"error": "missing_parameter", ...} (R2.7)
    db/user are ``None``: the unknown-tool and missing-parameter guards run
    before any handler dispatch, so no real DB is needed.
    """
    name, args = payload

    # Must never raise on any input path (totality).
    result = execute_tool(None, None, name, args)
    assert isinstance(result, dict)

    if name not in TOOL_SPECS:
        assert result.get("error") == "unknown_tool", result
        assert result.get("tool") == name
        return

    required = TOOL_SPECS[name]["required"]
    missing = [p for p in required if args.get(p) in (None, "")]
    if missing:
        assert result.get("error") == "missing_parameter", result
        assert result.get("tool") == name
        # The reported missing list must be exactly the genuinely-missing params.
        assert set(result.get("missing", [])) == set(missing), result
    # else: all required were present, so the handler ran. The only guarantee we
    # assert for that path here is "returns a dict / never raises" (checked above).


# ─────────────────────────────────────────────────────────────────────────────
# 2.5 — Property 3: Executor converts handler exceptions into structured errors
# Feature: agentic-assistant-upgrade, Property 3: Executor converts handler exceptions into structured errors
# Validates: Requirements 4.5
# ─────────────────────────────────────────────────────────────────────────────
class _CustomBoom(Exception):
    """A bespoke exception type to prove arbitrary exception classes are caught."""


_EXCEPTION_TYPES = [
    ValueError,
    KeyError,
    RuntimeError,
    TypeError,
    ZeroDivisionError,
    AttributeError,
    IndexError,
    _CustomBoom,
]

_THROWAWAY_NAME = "__pbt_throwaway_tool__"


@settings(max_examples=150)
@given(exc_type=st.sampled_from(_EXCEPTION_TYPES), message=st.text(max_size=20))
def test_property3_handler_exception_becomes_structured_error(
    exc_type: type[BaseException], message: str
) -> None:
    """A handler that raises any exception type is converted into a structured
    ``tool_exception`` result; the exception never propagates (R4.5)."""

    def _raising_handler(db: Any, user: Any, args: dict[str, Any]) -> dict[str, Any]:
        raise exc_type(message)

    # Register a throwaway spec directly in TOOL_SPECS (execute_tool dispatches
    # via TOOL_SPECS). It carries no "commit" slot, so it is treated as a plain
    # (non-write) handler. Restored in `finally` to keep the catalogue pristine.
    original = TOOL_SPECS.get(_THROWAWAY_NAME)
    TOOL_SPECS[_THROWAWAY_NAME] = {"required": [], "handler": _raising_handler}
    try:
        result = execute_tool(None, None, _THROWAWAY_NAME, {})
    finally:
        if original is None:
            TOOL_SPECS.pop(_THROWAWAY_NAME, None)
        else:
            TOOL_SPECS[_THROWAWAY_NAME] = original

    assert isinstance(result, dict)
    assert result.get("error") == "tool_exception", result
    assert result.get("tool") == _THROWAWAY_NAME


def test_property3_monkeypatched_existing_handler_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same guarantee via the alternate route: monkeypatch an *existing* tool's
    handler so it raises, and assert execute_tool returns ``tool_exception``.
    Restored automatically by the monkeypatch fixture."""

    def _boom(db: Any, user: Any, args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("kaboom")

    # school_status has no required params, so the handler is reached directly.
    patched = dict(TOOL_SPECS["school_status"])
    patched["handler"] = _boom
    monkeypatch.setitem(TOOL_SPECS, "school_status", patched)

    result = execute_tool(None, None, "school_status", {})
    assert result.get("error") == "tool_exception"
    assert result.get("tool") == "school_status"


# ─────────────────────────────────────────────────────────────────────────────
# 2.6 — catalogue-coverage example tests
# Validates: Requirements 2.1, 2.2, 2.3
# ─────────────────────────────────────────────────────────────────────────────

# Capabilities of Requirements 5 (queries) and 6 (writes) map onto these tools.
_REQUIRED_QUERY_TOOLS = [
    "lookup_timetable",   # R5.1 class/teacher timetable
    "lookup_person",      # R5.2 staff profile
    "lookup_subject",     # R5.3 who teaches a subject
    "school_status",      # R5.4 current status
    "bell_schedule",      # R5.5 bell timing
    "list_staff",         # R5.6 staff list
    "search_info",        # R5.7 general info
    "check_availability", # R5.8 who is available
    "get_history",        # R5.9 action history
]
_REQUIRED_WRITE_TOOLS = [
    "modify_period",   # R6.1 postpone/cancel/swap
    "notify_class",    # R6.1 running-late + R6.2 announcement/late notice
    "ring_bell",       # R6.3 manual ring
    "manage_request",  # R6.4 substitute request/approve
    "assign_teacher",  # R6.5 assign teacher
    "school_event",    # R6.6 school-wide events
]


def test_r21_every_capability_maps_to_a_catalogue_tool() -> None:
    """R2.1 — every capability in Requirements 5–6 is exposed by at least one
    catalogue tool (asserting the expected tool names are present)."""
    present = set(_CATALOGUE_NAMES)
    for name in _REQUIRED_QUERY_TOOLS + _REQUIRED_WRITE_TOOLS:
        assert name in present, f"capability tool {name!r} missing from catalogue"
    # The Phase-2 commit control tool must also exist.
    assert "confirm_action" in present


def test_r22_every_tool_description_states_purpose_and_when_to_select() -> None:
    """R2.2 — every tool has a non-empty description with purpose/when-to-select
    text."""
    for tool in TOOLS:
        fn = tool["function"]
        desc = fn.get("description", "")
        assert isinstance(desc, str) and desc.strip(), f"{fn['name']}: empty description"
        # A purpose + when-to-select description is more than a bare label.
        assert len(desc.split()) >= 4, f"{fn['name']}: description too terse to convey purpose"


def test_r23_fixed_value_params_carry_enums() -> None:
    """R2.3 — each known fixed-value parameter declares a JSON-Schema ``enum``."""
    # modify_period.action == {postpone, cancel, swap, extend, shorten, self_study}, NO "late".
    action_enum = _enum_of("modify_period", "action")
    assert set(action_enum) == {"postpone", "cancel", "swap", "extend", "shorten", "self_study"}, action_enum
    assert "late" not in action_enum

    # notify_class.type includes "late" (sole owner of running-late).
    notify_type_enum = _enum_of("notify_class", "type")
    assert "late" in notify_type_enum, notify_type_enum

    # ring_bell.pattern carries exactly the five BellPatterns.
    pattern_enum = _enum_of("ring_bell", "pattern")
    assert set(pattern_enum) == {p.value for p in BellPattern}, pattern_enum
    assert set(pattern_enum) == {"SINGLE", "DOUBLE", "LONG", "MELODY", "CONTINUOUS"}

    # Remaining fixed-value params must each declare an enum.
    assert _enum_of("lookup_timetable", "day"), "lookup_timetable.day enum missing"
    assert _enum_of("lookup_timetable", "scope"), "lookup_timetable.scope enum missing"
    assert _enum_of("check_availability", "day"), "check_availability.day enum missing"
    assert _enum_of("list_staff", "role_filter"), "list_staff.role_filter enum missing"
    assert _enum_of("search_info", "query"), "search_info.query enum missing"
    assert _enum_of("school_event", "event_type"), "school_event.event_type enum missing"
    assert _enum_of("manage_request", "action"), "manage_request.action enum missing"


def test_r23_ambiguity_fix_modify_period_description() -> None:
    """R2.3 / ambiguity fix — modify_period's description disambiguates it from
    bell-slot edits and from running-late."""
    desc = _fn("modify_period")["description"].lower()
    # Routes break/lunch/assembly to school_event, and running-late to notify_class.
    assert "school_event" in desc, desc
    assert "notify_class" in desc, desc
    assert "late" in desc, desc
    # Scopes itself to a numbered teaching period.
    assert "period" in desc, desc


def test_r23_ambiguity_fix_school_event_description() -> None:
    """R2.3 / ambiguity fix — school_event's description owns bell-slot durations
    (break/lunch/assembly) and points away from modify_period."""
    desc = _fn("school_event")["description"].lower()
    assert "modify_bell" in desc, desc
    assert "modify_period" in desc, desc
    # Explicit break/lunch/assembly cues live here.
    assert "break" in desc and "lunch" in desc and "assembly" in desc, desc


def test_r23_ambiguity_fix_manage_request_vs_check_availability() -> None:
    """R2.3 / ambiguity fix — manage_request owns arranging cover and points the
    'who is free' case at check_availability."""
    manage_desc = _fn("manage_request")["description"].lower()
    assert "check_availability" in manage_desc, manage_desc
    avail_desc = _fn("check_availability")["description"].lower()
    assert "manage_request" in avail_desc, avail_desc
