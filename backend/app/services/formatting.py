"""Deterministic markdown rendering of tool results (work item A).

A small model (Qwen 2.5 3B) reliably *chooses* tools but is NOT reliable at
transcribing a multi-row timetable / staff list / history back into text — it
drops rows, scrambles subjects, or invents "No recent actions". So instead of
feeding raw rows back for the model to narrate, the agent renders tabular query
results into GitHub-style markdown tables HERE, in code, and shows them verbatim
with a short natural intro. The chat UI already renders markdown tables
(Marked.js), so they display cleanly and, crucially, CORRECTLY.

``format_query_result(tool_name, args, result, user)`` returns a complete
markdown string (a one-line natural intro followed by a table), or ``None`` when
the result is not tabular display data (an error / message / a shape better left
to the model). The agent short-circuits the second LLM round-trip when this
returns a string, which also keeps responses fast.
"""
from __future__ import annotations

from typing import Any, Optional


def _esc(value: Any) -> str:
    """Escape a cell for a markdown table (pipes/newlines would break the row)."""
    s = "" if value is None else str(value)
    return s.replace("|", "/").replace("\n", " ").strip()


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    """Build a GitHub-style markdown table from headers + rows."""
    head = "| " + " | ".join(_esc(h) for h in headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    body = [
        "| " + " | ".join(_esc(c) for c in row) + " |"
        for row in rows
    ]
    return "\n".join([head, sep, *body])


def _join_names(items: list[str]) -> str:
    """Join names for prose: 'A', 'A and B', 'A, B and C'."""
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _status_label(status: str) -> str:
    """Human-friendly status label, empty for a normal/unchanged period."""
    s = (status or "normal").lower()
    if s in ("normal", ""):
        return ""
    return s.replace("_", " ").title()


def _lifecycle_label(lc: str) -> str:
    """Friendly clock-relative label for a period (upcoming/ongoing/ended)."""
    return {"ongoing": "On now", "ended": "Ended", "upcoming": "Upcoming"}.get(
        (lc or "").lower(), ""
    )


def _when_label(args: dict) -> str:
    """Resolve the day/week the answer is about into a friendly phrase.

    Fixes the old bug where a named day ('tomorrow', 'Monday') was still labelled
    'today'. Falls back to 'today'/'next week' when no specific day is named.
    """
    day = (args.get("day") or "").strip().lower()
    nextw = (args.get("week") or "").lower() == "next"
    if day == "tomorrow":
        return "tomorrow"
    days = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday",
            "thu": "Thursday", "fri": "Friday"}
    for k, v in days.items():
        if day.startswith(k):
            return f"{v} next week" if nextw else v
    return "next week" if nextw else "today"


def _time_cell(row: dict) -> str:
    """Time range, noting the original time when the period was shifted."""
    span = f"{row.get('start', '?')}–{row.get('end', '?')}"
    if row.get("original_time"):
        span += f" (was {row['original_time']})"
    return span


# ── per-tool renderers ───────────────────────────────────────────────────────

def _render_class_timetable(args: dict, rows: list[dict]) -> str:
    who = (args.get("who") or "the class").strip()
    when = _when_label(args)
    header = [r for r in rows if not r.get("error")]
    if not header:
        return ""
    when_phrase = when if when in ("today", "tomorrow") else f"on {when}"

    # ── Pointed questions → a natural sentence, NO table ──────────────────────
    subject_q = (args.get("subject") or "").strip()
    period_arg = args.get("period")
    if subject_q:
        named = [r for r in rows if isinstance(r.get("period"), int)]
        if not named:
            return ""
        subj_name = named[0].get("subject") or subject_q
        parts = []
        for r in named:
            with_t = f" with {r['teacher']}" if r.get("teacher") and r["teacher"] != "—" else ""
            parts.append(f"Period {r['period']} ({r.get('start', '?')}–{r.get('end', '?')}){with_t}")
        return f"Yes — **{who}** has **{subj_name}** {when_phrase}: " + "; ".join(parts) + "."
    if period_arg not in (None, ""):
        r = next((x for x in rows if isinstance(x.get("period"), int)), None)
        if r is None:
            return ""
        with_t = f" with {r['teacher']}" if r.get("teacher") and r["teacher"] != "—" else ""
        return (f"**{who}** Period {r['period']} {when_phrase} is **{r.get('subject', '?')}**"
                f"{with_t} ({r.get('start', '?')}–{r.get('end', '?')}).")

    # ── Full day → a descriptive summary + a table ───────────────────────────
    table_rows = []
    changed_any = False
    lessons: list[dict] = []          # numbered teaching periods only
    changes: list[str] = []           # human labels of changed periods
    for r in rows:
        if r.get("error"):
            continue
        period = r.get("period")
        is_lesson = isinstance(period, int) or (isinstance(period, str) and str(period).isdigit())
        period_lbl = f"P{period}" if is_lesson else "•"
        status = _status_label(r.get("status", ""))
        if status:
            changed_any = True
            if is_lesson:
                changes.append(f"Period {period} ({status.lower()})")
        if is_lesson:
            lessons.append(r)
        note = status
        if r.get("reason"):
            reason = r["reason"]
            # Avoid "Postponed — Postponed by 10 minutes": if the reason already
            # restates the status, show the reason alone.
            if status and reason.lower().startswith(status.lower()):
                note = reason
            elif status:
                note = f"{status} — {reason}"
            else:
                note = reason
        table_rows.append([
            period_lbl,
            r.get("subject", "?"),
            r.get("teacher", "—"),
            _time_cell(r),
            note or _lifecycle_label(r.get("lifecycle", "")) or "—",
        ])
    table = _table(["#", "Subject", "Teacher", "Time", "Status"], table_rows)

    # Build a friendly, code-written description of the day (never a bare table).
    n = len(lessons)
    if n:
        first, last = lessons[0], lessons[-1]
        intro = (
            f"**{who}** has {n} lesson{'s' if n != 1 else ''} {when_phrase} — "
            f"starting with {first.get('subject', '?')} at {first.get('start', '?')} "
            f"and ending with {last.get('subject', '?')} at {last.get('end', '?')}."
        )
    else:
        intro = f"Here is the schedule for **{who}** {when_phrase}."
    if changes:
        intro += (
            f" {len(changes)} period{'s have' if len(changes) != 1 else ' has'} changed: "
            + _join_names(changes) + "."
        )
    return f"{intro}\n\n{table}"


def _render_teacher_day(args: dict, rows: list[dict]) -> str:
    when = _when_label(args)
    n = len(rows)
    if n == 0:
        return f"You have no periods scheduled {when}."
    table_rows = []
    for r in rows:
        chg = _status_label(r.get("status", ""))
        st = chg or _lifecycle_label(r.get("lifecycle", "")) or "—"
        table_rows.append([
            f"P{r.get('period')}", r.get("class", "?"), r.get("subject", "?"),
            f"{r.get('start', '?')}–{r.get('end', '?')}", st,
        ])
    first = rows[0]
    # Mention the live state in the lead when looking at today.
    ongoing = next((r for r in rows if (r.get("lifecycle") or "") == "ongoing"), None)
    if ongoing is not None:
        live = (f" Right now you're in {ongoing.get('subject', '?')} with "
                f"{ongoing.get('class', '?')} ({ongoing.get('start', '?')}–{ongoing.get('end', '?')}).")
    else:
        live = ""
    lead = (
        f"You have {n} period{'s' if n != 1 else ''} {when} — "
        f"first is {first.get('subject', '?')} with {first.get('class', '?')} "
        f"at {first.get('start', '?')}.{live}"
    )
    table = _table(["#", "Class", "Subject", "Time", "Status"], table_rows)
    return f"{lead}\n\n{table}"


def _render_teacher_week(args: dict, weekly: dict) -> str:
    table_rows = []
    total = 0
    for day, periods in weekly.items():
        for r in periods:
            total += 1
            chg = _status_label(r.get("status", ""))
            st = chg or _lifecycle_label(r.get("lifecycle", "")) or "—"
            table_rows.append([
                day, f"P{r.get('period')}", r.get("class", "?"),
                r.get("subject", "?"), f"{r.get('start', '?')}–{r.get('end', '?')}", st,
            ])
    when = "next week" if (args.get("week") or "").lower() == "next" else "this week"
    if not table_rows:
        return f"You have no periods scheduled {when}."
    days = len(weekly)
    lead = (
        f"You have {total} period{'s' if total != 1 else ''} {when} "
        f"across {days} day{'s' if days != 1 else ''}:"
    )
    table = _table(["Day", "#", "Class", "Subject", "Time", "Status"], table_rows)
    return f"{lead}\n\n{table}"


def _render_bell_schedule(args: dict, result: dict) -> str:
    rows = result.get("bell_schedule") or []
    if not rows:
        return ""
    table_rows = []
    adjusted = 0
    for r in rows:
        time_cell = f"{r.get('start', '?')}–{r.get('end', '?')}"
        if r.get("changed") and r.get("original_start"):
            time_cell += f" (was {r['original_start']})"
            adjusted += 1
        note = r.get("reason", "") or ""
        table_rows.append([time_cell, r.get("label", "?"), r.get("type", "?"), note or "—"])
    table = _table(["Time", "Event", "Type", "Note"], table_rows)
    when = "next week" if (args.get("week") or "").lower() == "next" else "today"
    day = args.get("day")
    if day and day != "today":
        when = day.title() if (args.get("week") or "").lower() != "next" else f"{day.title()} next week"
    runs = f"{rows[0].get('start', '?')}–{rows[-1].get('end', '?')}"
    intro = (
        f"There are {len(rows)} bell events {when} — the day runs {runs}."
    )
    if adjusted:
        intro += f" {adjusted} slot{'s have' if adjusted != 1 else ' has'} been adjusted."
    return f"{intro}\n\n{table}"


def _render_changes(args: dict, result: dict) -> str:
    rows = result.get("changes") or []
    scope = "next week" if (args.get("week") or "").lower() == "next" else "this week"
    if args.get("day"):
        scope = str(args["day"]).title()
    who = args.get("class_name")
    where = f" for **{who}**" if who else ""
    if not rows:
        return f"There are no schedule changes or events{where} {scope}."
    table_rows = []
    for r in rows:
        table_rows.append([
            r.get("day", "") or r.get("date", ""),
            r.get("class", "—"),
            (f"P{r['period']}" if isinstance(r.get("period"), int) else "—"),
            r.get("type", "Change"),
            r.get("status", ""),
            r.get("detail", "") or "—",
        ])
    table = _table(["Day", "Class", "#", "Change", "Status", "Detail"], table_rows)
    return f"Here are the schedule changes{where} {scope}:\n\n{table}"


def _render_staff(result: dict) -> str:
    rows = result.get("staff") or []
    if not rows:
        return ""
    table_rows = []
    for r in rows:
        subjects = ", ".join(r.get("subjects") or []) or "—"
        table_rows.append([r.get("name", "?"), r.get("role", "?"), subjects, r.get("email", "—")])
    table = _table(["Name", "Role", "Subjects", "Email"], table_rows)
    total = result.get("total", len(rows))
    teaching = sum(1 for r in rows if "teacher" in (r.get("role") or "").lower())
    extra = f", {teaching} of them teaching staff" if teaching else ""
    verb = "is" if total == 1 else "are"
    return f"There {verb} {total} staff member{'s' if total != 1 else ''}{extra}:\n\n{table}"


def _render_availability(args: dict, result: dict) -> str:
    available = result.get("available_teachers") or []
    period = result.get("period", args.get("period", "?"))
    day = result.get("day", "today")
    if not available:
        return f"No teachers are free in Period {period} on {day}."
    table = _table(["Available Teachers"], [[name] for name in available])
    return f"These teachers are free in **Period {period}** on **{day}**:\n\n{table}"


def _render_history(result: dict) -> str:
    rows = result.get("history") or []
    if not rows:
        return "There are no recent actions on record yet."
    table_rows = []
    for r in rows:
        when = (r.get("time") or "").replace("T", " ")[:16]
        table_rows.append([
            when, r.get("user", "?"),
            (r.get("command") or r.get("action") or "?"),
            (r.get("result") or "?").title(),
        ])
    table = _table(["When", "By", "Action", "Result"], table_rows)
    latest = rows[0]
    latest_act = latest.get("command") or latest.get("action") or "an action"
    by = latest.get("user")
    tail = f" — the latest was “{latest_act}”" + (f" by {by}" if by else "") + "."
    head = "Here is the most recent action" if len(rows) == 1 else f"Here are the {len(rows)} most recent actions"
    return f"{head}{tail}\n\n{table}"


def _render_class_status(result: dict) -> str:
    """Natural-language 'right now' answer for one class."""
    cls = result.get("class", "The class")
    cur = result.get("current")
    nxt = result.get("next")
    if cur:
        if cur.get("type") == "LESSON" or cur.get("subject"):
            with_t = f" with {cur['teacher']}" if cur.get("teacher") and cur["teacher"] != "—" else ""
            line = (f"Right now **{cls}** is in Period {cur.get('period_number')} — "
                    f"**{cur.get('subject', '?')}**{with_t} ({cur.get('start')}–{cur.get('end')})")
        else:
            line = f"Right now **{cls}** is in **{cur.get('label')}** ({cur.get('start')}–{cur.get('end')})"
        mr = cur.get("minutes_remaining")
        if mr is not None:
            line += f", about {mr} minute{'s' if mr != 1 else ''} left"
        line += "."
        if nxt:
            ns = nxt.get("subject") or nxt.get("label")
            line += f" Next: {ns} at {nxt.get('start')}."
        return line
    status = result.get("status")
    if status == "not_started":
        if nxt:
            ns = nxt.get("subject") or nxt.get("label")
            return f"**{cls}** has not started yet today; first up is {ns} at {nxt.get('start')}."
        return f"**{cls}** has not started yet today."
    if status == "ended":
        return f"**{cls}** has finished for today."
    return ""


def _render_class_subjects(result: dict) -> str:
    rows = result.get("subjects") or []
    if not rows:
        return ""
    cls = result.get("class", "The class")
    names = [r.get("subject", "?") for r in rows]
    return f"**{cls}** takes {len(names)} subjects: " + ", ".join(names) + "."


def _render_subject(args: dict, result: dict) -> str:
    teachers = result.get("teachers")
    if not isinstance(teachers, list) or not teachers:
        return ""
    subj = result.get("subject", "this subject")
    cls = (args.get("class_name") or args.get("class") or "").strip()
    if cls:
        # "Who teaches X in <class>" → just the teacher name(s).
        names = [t.get("teacher", "?") for t in teachers]
        return f"**{subj}** in **{cls}** is taught by {_join_names(names)}."
    # School-wide "who teaches X" → name(s) with the classes each covers.
    parts = []
    for t in teachers:
        classes = t.get("classes")
        if isinstance(classes, list) and classes:
            cls_str = ", ".join(classes)
        else:
            cls_str = t.get("class") or ""
        name = t.get("teacher", "?")
        parts.append(f"{name} ({cls_str})" if cls_str else name)
    return f"**{subj}** is taught by {_join_names(parts)}."


# ── dispatcher ────────────────────────────────────────────────────────────────

def format_query_result(
    tool_name: str,
    args: dict,
    result: Any,
    user: Optional[Any] = None,
) -> Optional[str]:
    """Render a tabular query result as markdown, or return None.

    Returns None for errors, plain ``message`` dicts, and non-tabular shapes so
    the agent lets the model respond naturally (e.g. to apologise or ask a
    follow-up). When a string is returned the agent shows it verbatim and skips
    the model's (unreliable) re-narration of the rows.
    """
    if not isinstance(result, dict):
        return None
    # Never override an error/clarification — let the model handle it warmly.
    if result.get("error") or (result.get("message") and len(result) <= 2):
        return None

    try:
        if tool_name == "lookup_timetable":
            if isinstance(result.get("timetable"), list):
                return _render_class_timetable(args, result["timetable"]) or None
            if isinstance(result.get("schedule"), list):
                return _render_teacher_day(args, result["schedule"]) or None
            if isinstance(result.get("weekly"), dict):
                return _render_teacher_week(args, result["weekly"]) or None
            return None
        if tool_name == "bell_schedule":
            return _render_bell_schedule(args, result) or None
        if tool_name == "school_status":
            if result.get("class") and ("current" in result or result.get("status") in ("not_started", "ended")):
                return _render_class_status(result) or None
            return None
        if tool_name == "list_staff":
            return _render_staff(result) or None
        if tool_name == "check_availability":
            return _render_availability(args, result) or None
        if tool_name == "get_history":
            return _render_history(result)
        if tool_name == "list_changes":
            return _render_changes(args, result)
        if tool_name == "lookup_subject":
            if isinstance(result.get("subjects"), list) and result.get("class"):
                return _render_class_subjects(result) or None
            return _render_subject(args, result) or None
        if tool_name == "search_info":
            if isinstance(result.get("subjects"), list) and result.get("class"):
                return _render_class_subjects(result) or None
            return None
    except Exception:
        return None
    return None
