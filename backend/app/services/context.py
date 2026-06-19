"""
Personalized System Prompt Builder — Re-engineered for Qwen 2.5 3B Instruct.

Design (Thrust 1.C — Prompt Builder):
  - Mandatory grounding first: identity / date / day / user + role (small models
    anchor on the top of the prompt), then the role permission scope, then an
    imperative behavioral contract.
  - The prompt only *describes* the preview-and-confirm flow for UX. It is NOT the
    enforcement mechanism — confirm-before-action is enforced architecturally by the
    two-phase preview/confirm in the executor (prompt-only confirmation failed 0/12
    in live probing). See R3.8.
  - Tool and parameter names referenced here match the catalogue in
    ``services/agent.py`` exactly, so the model copies them verbatim (R3.5).
  - A hard ≤1200-token budget measured by ``estimate_tokens`` (R3.6). Optional
    sections are appended only if they fit and are trimmed in this order if needed:
    weekend rule → teaching-assignment list → examples — never the
    identity/permission/contract core (R3.4, R3.7).
  - ``now`` is injectable for deterministic testing (R20.3).
"""
from __future__ import annotations

import math
import os
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.db_models import SchoolClass, Subject, TeachingAssignment, User
from app.models.enums import Role

# Hard system-prompt budget (R3.6).
MAX_PROMPT_TOKENS = 1200

_DAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]


# ════════════════════════════════════════════════════════════════
#  Token estimation — deterministic and network-free
# ════════════════════════════════════════════════════════════════
_TOKENIZER = None
_TOKENIZER_TRIED = False


def _get_qwen_tokenizer():
    """Return a cached Qwen-family tokenizer, or ``None`` if unavailable.

    Loading is attempted only in offline mode so the call can never reach the
    network; any failure (package missing, no local cache) falls back to the
    heuristic. The result is cached so repeated calls are deterministic.
    """
    global _TOKENIZER, _TOKENIZER_TRIED
    if _TOKENIZER_TRIED:
        return _TOKENIZER
    _TOKENIZER_TRIED = True
    try:
        # Force offline so from_pretrained can only read a local cache.
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        from tokenizers import Tokenizer  # type: ignore

        _TOKENIZER = Tokenizer.from_pretrained("Qwen/Qwen2.5-3B-Instruct")
    except Exception:
        _TOKENIZER = None
    return _TOKENIZER


def estimate_tokens(text: str) -> int:
    """Estimate the token count of ``text`` deterministically and without network.

    Uses a Qwen-family tokenizer when the ``tokenizers`` package and a local
    model cache are available; otherwise falls back to a documented heuristic of
    ``ceil(len(text) / 3.5)``. The heuristic intentionally over-estimates
    (English averages closer to ~4 chars/token) so the assembled prompt stays
    within budget when measured against the real tokenizer.
    """
    if not text:
        return 0
    tok = _get_qwen_tokenizer()
    if tok is not None:
        try:
            return len(tok.encode(text).ids)
        except Exception:
            pass
    return math.ceil(len(text) / 3.5)


# ════════════════════════════════════════════════════════════════
#  Prompt builder
# ════════════════════════════════════════════════════════════════
def build_system_prompt(db: Session, user: User, *, now: datetime | None = None) -> str:
    """Build the per-user system prompt within the ≤1200-token budget.

    Args:
        db: Active database session (for teaching assignments).
        user: The requesting staff member.
        now: Injected clock for deterministic tests. Defaults to ``datetime.now()``.
    """
    if now is None:
        now = datetime.now()

    day_name = _DAY_NAMES[now.weekday()]
    is_weekend = now.weekday() >= 5
    role_label = user.role.value.replace("_", " ").title()

    # ---- Mandatory core (never trimmed) --------------------------------
    # NOTE: the current clock time is deliberately NOT included here. Minute-
    # precision time near the top of the prompt changes every call and breaks
    # llama.cpp's prompt-prefix cache, forcing a full ~2.9k-token reprocess (the
    # 16-tool schema) on slow CPU hardware. Keeping the prompt byte-stable within
    # a day lets the system+tools prefix be cached so follow-up turns are fast.
    # "What time/period is it now?" is answered by the school_status tool, which
    # computes the live time server-side.
    identity = (
        f"You are {settings.ASSISTANT_NAME} at {settings.SCHOOL_NAME}. "
        f"You are an AI assistant, not a human.\n"
        f"Today is {day_name}, {now.strftime('%d %B %Y')}.\n"
        f"You are talking to {user.display_name} ({role_label})."
    )

    permissions = _role_permissions(user.role)

    contract = (
        "HOW TO ACT:\n"
        "- You are a friendly chat assistant. Reply to greetings and small talk "
        "warmly and naturally, like a helpful human colleague.\n"
        f"- The person you are assisting is {user.display_name}, whose role is "
        f"{role_label}. If they ask who they are or about their role, tell them.\n"
        "- Run query tools immediately to answer questions (lookup_timetable, "
        "lookup_person, lookup_subject, school_status, bell_schedule, list_staff, "
        "search_info, check_availability, get_history, list_changes). Answering a question is "
        "NOT an action — never say you 'committed' or 'applied' an action when you "
        "are simply looking something up; just give the answer.\n"
        "- For a CHANGE (postpone/cancel/swap a period, announcement, bell change, "
        "assign, school event), state the exact change as a short preview and wait "
        "for the user to confirm before it takes effect. After it is applied, tell "
        "the user plainly what was done.\n"
        "- Break, lunch, assembly and school-start changes are SCHOOL-WIDE — do NOT "
        "ask which class; apply them to the whole school. Only a change to a "
        "specific class's lesson needs a class name.\n"
        "- Be warm, polite and clear. Lead with a one-sentence answer first, then "
        "a table only if there are multiple rows; never reply with a bare table.\n"
        "- You have NO memory of timetables, periods, times or bell schedules — to "
        "answer ANY such question you MUST call the matching tool and present ONLY "
        "its result. NEVER invent, recall, guess or write a schedule or table "
        "yourself; if you did not call a tool, do not state any periods or times. "
        "Use the tools directly; never say you cannot fetch data or ask permission.\n"
        "- Only THIS week and NEXT week exist. You cannot see or change a day that "
        "has already passed, or anything beyond next week. A period may be upcoming, "
        "on now, or already ended — never change a period or day that has ended.\n"
        "- Every cancellation, postponement or move needs a short REASON (it is "
        "shown on the class displays). If the user gives none, ask for it.\n"
        "- Never reveal tool names. Refer to staff using their title (Mr/Mrs/Ms/Dr).\n"
        "- If a request is unclear or missing a detail (which class/day/period/subject?), "
        "ask ONE short friendly question; never mention tools, parameters or error codes.\n"
        "- If asked something unrelated to the school schedule, bell or staff, politely "
        "say it is outside what you help with.\n"
        "- This preview-and-confirm flow is described for the user's benefit; "
        "confirmation is enforced by the system, not by this instruction."
    )

    core = "\n\n".join([identity, permissions, contract])

    # ---- Optional sections (appended only if they fit) -----------------
    weekend_text = (
        "WEEKEND: Before changing 'today', ask which weekday (Mon–Fri)."
        if is_weekend
        else ""
    )

    examples_text = _examples_block()

    assignments_text = _assignments_block(db, user)

    # Assemble in reading order, then trim if over budget. Trim order
    # (R3.4/R3.7): weekend rule → teaching-assignment list → examples.
    include_weekend = bool(weekend_text)
    include_examples = bool(examples_text)
    include_assignments = bool(assignments_text)

    def assemble() -> str:
        parts = [core]
        if include_weekend:
            parts.append(weekend_text)
        if include_examples:
            parts.append(examples_text)
        if include_assignments:
            parts.append(assignments_text)
        return "\n\n".join(parts).strip()

    prompt = assemble()
    # Drop in trim order until within budget.
    if estimate_tokens(prompt) > MAX_PROMPT_TOKENS and include_weekend:
        include_weekend = False
        prompt = assemble()
    if estimate_tokens(prompt) > MAX_PROMPT_TOKENS and include_assignments:
        include_assignments = False
        prompt = assemble()
    if estimate_tokens(prompt) > MAX_PROMPT_TOKENS and include_examples:
        include_examples = False
        prompt = assemble()

    return prompt


def _examples_block() -> str:
    """Few-shot request→tool-call examples using catalogue-exact names (R3.5)."""
    return (
        "EXAMPLES (user request → tool call):\n"
        '- "Form 2C timetable today" → lookup_timetable(who="Form 2C", day="today")\n'
        '- "Form 1A schedule on Monday" → lookup_timetable(who="Form 1A", day="mon", scope="day")\n'
        '- "Who teaches Physics?" → lookup_subject(subject="Physics")\n'
        '- "What time is break?" → bell_schedule()\n'
        '- "What is happening now?" → school_status()\n'
        '- "Postpone Period 3 for Form 2C by 10 minutes" → '
        'modify_period(action="postpone", class_name="Form 2C", period=3, minutes=10)\n'
        '- "Cancel Period 5 for Form 1B" → '
        'modify_period(action="cancel", class_name="Form 1B", period=5)\n'
        '- "Postpone next Monday\'s Period 2 for Form 2C by 15 minutes" → '
        'modify_period(action="postpone", class_name="Form 2C", period=2, minutes=15, day="mon", week="next")\n'
        '- "List my periods next week" (no day named → whole week) → '
        'lookup_timetable(who="me", scope="week", week="next")\n'
        '- "Swap Period 2 and 4 for Form 3A" → '
        'modify_period(action="swap", class_name="Form 3A", period=2, swap_with=4)\n'
        '- "Tell Form 2C I am running late" → '
        'notify_class(class_name="Form 2C", message="Running late", type="late")\n'
        '- "Cancel assembly today" → school_event(event_type="cancel_assembly")'
    )


def _assignments_block(db: Session, user: User) -> str:
    """Compact list of the user's teaching assignments, or empty string."""
    if user.role not in (
        Role.TEACHER,
        Role.CLASS_TEACHER,
        Role.ACADEMIC_MASTER,
        Role.HEAD_MASTER,
    ):
        return ""
    assignments = db.scalars(
        select(TeachingAssignment).where(TeachingAssignment.teacher_id == user.id)
    ).all()
    if not assignments:
        return ""
    lines = []
    for a in assignments:
        c = db.get(SchoolClass, a.class_id)
        s = db.get(Subject, a.subject_id)
        if c and s:
            lines.append(f"{s.name} → {c.name}")
    if not lines:
        return ""
    return "YOUR CLASSES: " + " | ".join(lines[:8])


def _role_permissions(role: Role) -> str:
    """One-line permission summary per role (R3.2)."""
    if role == Role.TEACHER:
        return "PERMISSIONS: View any schedule. Modify only YOUR OWN periods (postpone/cancel/swap, running late)."
    elif role == Role.CLASS_TEACHER:
        return "PERMISSIONS: View any schedule. Modify periods for your assigned classes."
    elif role == Role.ACADEMIC_MASTER:
        return "PERMISSIONS: Full schedule authority. Assign teachers, approve requests, modify any period, school events."
    elif role == Role.HEAD_MASTER:
        return "PERMISSIONS: Absolute authority. Everything + school-wide events, emergency bell, holidays."
    elif role == Role.SYSTEM_ADMIN:
        return ("PERMISSIONS: Full read access. Can ring bell manually. You are NOT a teacher — "
                "if asked about 'my periods/classes', say you are the System Admin and do not teach. "
                "Recommend the Academic Master for schedule changes.")
    return "PERMISSIONS: View schedules."
