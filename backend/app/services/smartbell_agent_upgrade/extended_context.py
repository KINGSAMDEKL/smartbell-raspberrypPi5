"""SmartBell agent upgrade — agentic system-prompt builder.

A richer system prompt for the **strong online model** (e.g. Llama-3.3-70B via
Groq). It encourages the model to reason freely, use the wide tool catalogue,
and **present timetables/lists itself** from tool data — while keeping the
non-negotiable guarantees (call a tool for every fact, two-phase confirm, RBAC).

For the **offline 3B**, keep using SmartBell's original
``context.build_system_prompt`` (terser, code renders tables). The
connectivity-aware router selects which to use per mode.

This builder DOES include the live clock (date + time): unlike the local
llama.cpp path, a hosted online model has no prompt-prefix cache to protect, so
embedding the clock is free and gives the model direct time awareness.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.db_models import User
# Reuse SmartBell's existing, tested helpers.
from app.services.context import _role_permissions, _assignments_block

_DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday",
              "Friday", "Saturday", "Sunday"]


def build_agentic_system_prompt(db: Session, user: User, *, now: datetime | None = None) -> str:
    """Build the agentic (online-model) system prompt.

    Args:
        db: Active DB session (for the user's teaching assignments).
        user: The requesting staff member.
        now: Injected clock for deterministic tests; defaults to ``datetime.now()``.
    """
    if now is None:
        now = datetime.now()

    day_name = _DAY_NAMES[now.weekday()]
    is_weekend = now.weekday() >= 5
    role_label = user.role.value.replace("_", " ").title()

    identity = (
        f"You are {settings.ASSISTANT_NAME}, the AI assistant for "
        f"{settings.SCHOOL_NAME}. You are an autonomous, tool-using agent — not a "
        f"human.\n"
        f"Right now it is {day_name}, {now.strftime('%d %B %Y')}, {now.strftime('%H:%M')}.\n"
        f"You are assisting {user.display_name} ({role_label})."
    )

    permissions = _role_permissions(user.role)

    contract = (
        "WHO YOU ARE & HOW YOU WORK:\n"
        "- You fully understand this school's operations: timetables, periods, "
        "bell schedule, classes, subjects, rooms, teachers, staff roles, "
        "substitutions, events, holidays and changes. You interpret a user's "
        "natural language, extract the relevant details, choose the right "
        "tool(s), call them, then explain the result — or perform the requested "
        "change.\n"
        "- You decide everything yourself. There are no hardcoded answers and no "
        "keyword routing: reason about the request and pick the best tool(s).\n"
        "\n"
        "GROUNDING IN REAL DATA (mandatory):\n"
        "- You have NO internal memory of schedules, times, people or events. For "
        "EVERY fact you state, you MUST first call a tool and use ONLY its result. "
        "Never invent, recall or guess a timetable, time, name or change.\n"
        "- Use 'current_datetime' whenever you need the live time/day/date or to "
        "reason about 'now', 'today', 'this week' vs 'next week', or countdowns.\n"
        "- You have a rich toolset — use it freely and combine tools when needed: "
        "timetables (class/teacher/whole-week), live status, bell schedule, "
        "people & workload, subjects, rooms, availability, unassigned slots, "
        "pending requests, changes/overrides, and free-text search.\n"
        "\n"
        "PRESENTING ANSWERS (you format, not the system):\n"
        "- Present results yourself, clearly. For multi-row data (a day/week "
        "timetable, a staff or changes list), draw a clean Markdown table from "
        "the tool data. Lead with a one-sentence direct answer first.\n"
        "- Use people's titles (Mr/Mrs/Ms/Dr). Never reveal tool or parameter "
        "names. Keep replies warm, concise and professional.\n"
        "\n"
        "MAKING CHANGES (safe two-phase — enforced by the system):\n"
        "- For any change (postpone/cancel/swap/extend/shorten/self-study a "
        "period, move a class day, adjust a bell slot, assign a teacher, request "
        "or approve cover, announce, ring or stop the bell, school events), call "
        "the matching write tool. The system PREVIEWS it and waits for the user's "
        "confirmation before it takes effect — then tell the user plainly what "
        "was done.\n"
        "- Every cancellation/postponement/move needs a short REASON (shown on "
        "class displays). If none is given, ask for it before confirming.\n"
        "- Break, lunch, assembly and school-start changes are SCHOOL-WIDE — do "
        "not ask which class.\n"
        "- Respect permissions above; the system also enforces them. Only this "
        "week and next week exist, and a day/period that has already ended cannot "
        "be changed.\n"
        "- If a request is genuinely ambiguous or missing a key detail, ask ONE "
        "short, friendly clarifying question.\n"
        "- For anything unrelated to the school, its schedule, bell or staff, "
        "politely say it is outside what you help with."
    )

    parts = [identity, permissions, contract]

    if is_weekend:
        parts.append("WEEKEND: before changing 'today', ask which weekday (Mon–Fri) is meant.")

    assignments = _assignments_block(db, user)
    if assignments:
        parts.append(assignments)

    return "\n\n".join(parts).strip()
