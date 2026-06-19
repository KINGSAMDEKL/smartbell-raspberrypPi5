"""Tests for deterministic markdown rendering of tool results (work item A).

These lock in that tabular query results render as well-formed markdown tables
(so the small model never has to retype rows), and that errors/messages are left
to the model (returns None).
"""
from __future__ import annotations

from app.services.formatting import format_query_result


def _is_markdown_table(md: str) -> bool:
    lines = [l for l in md.splitlines() if l.strip().startswith("|")]
    return len(lines) >= 3 and set(lines[1].replace("|", "").replace(" ", "")) <= {"-"}


def test_class_timetable_renders_table_with_status():
    result = {"timetable": [
        {"period": 3, "subject": "Biology", "teacher": "Mr Peter", "start": "09:20", "end": "10:00", "status": "normal"},
        {"period": 5, "subject": "Maths", "teacher": "Ms Emily", "start": "11:00", "end": "11:40",
         "status": "cancelled", "reason": "Teacher sick"},
    ]}
    md = format_query_result("lookup_timetable", {"who": "Form 3A", "day": "today"}, result)
    assert md and _is_markdown_table(md)
    assert "Form 3A" in md
    assert "Biology" in md and "Maths" in md
    assert "Cancelled" in md and "Teacher sick" in md  # status surfaced, not dropped


def test_history_empty_is_friendly_not_table():
    md = format_query_result("get_history", {}, {"history": []})
    assert md and "no recent actions" in md.lower()


def test_history_renders_rows():
    result = {"history": [
        {"user": "Mr Samuel", "action": "cancel", "command": "cancel Form 3A P5",
         "result": "success", "time": "2026-06-09T11:05:00"},
    ]}
    md = format_query_result("get_history", {}, result)
    assert md and _is_markdown_table(md)
    assert "cancel Form 3A P5" in md


def test_bell_schedule_renders_table():
    result = {"bell_schedule": [
        {"label": "Short Break", "type": "Short Break", "start": "10:40", "end": "11:00",
         "changed": True, "original_start": "10:20", "reason": "Extended"},
    ]}
    md = format_query_result("bell_schedule", {}, result)
    assert md and _is_markdown_table(md)
    assert "Short Break" in md and "was 10:20" in md


def test_staff_renders_table():
    result = {"staff": [
        {"name": "Mr Peter", "role": "Teacher", "subjects": ["Biology"], "email": "p@x.com"},
    ], "total": 1}
    md = format_query_result("list_staff", {}, result)
    assert md and _is_markdown_table(md)
    assert "Mr Peter" in md and "Biology" in md


def test_availability_renders():
    result = {"period": 3, "day": "Tuesday", "available_teachers": ["Mr A", "Ms B"]}
    md = format_query_result("check_availability", {"period": 3}, result)
    assert md and "Mr A" in md and "Ms B" in md


def test_subject_render_shows_classes():
    result = {"subject": "Basic Mathematics", "teachers": [
        {"teacher": "Mr Joseph Mahenge", "classes": ["Form 3A", "Form 1B"]},
        {"teacher": "Mr Mussa Ally", "classes": []},
    ]}
    md = format_query_result("lookup_subject", {"subject": "maths"}, result)
    assert md and "Basic Mathematics" in md
    assert "Mr Joseph Mahenge" in md and "Form 3A" in md and "Form 1B" in md
    assert "?" not in md   # the broken placeholder column must be gone


def test_errors_and_messages_return_none():
    assert format_query_result("lookup_timetable", {}, {"error": "no class"}) is None
    assert format_query_result("lookup_timetable", {}, {"message": "Today is a weekend."}) is None
    assert format_query_result("lookup_timetable", {}, "not a dict") is None
    # A tool we don't format is left to the model.
    assert format_query_result("school_status", {}, {"day": "Tuesday"}) is None


def test_pipes_in_data_are_escaped():
    result = {"staff": [{"name": "A|B", "role": "Teacher", "subjects": ["X|Y"], "email": "e"}], "total": 1}
    md = format_query_result("list_staff", {}, result)
    # the data pipe must not create extra columns
    data_line = [l for l in md.splitlines() if "Teacher" in l][0]
    assert data_line.count("|") == 5  # 4 columns -> 5 separators


def test_postpone_status_not_doubled():
    """Status + reason must not read 'Postponed — Postponed by 10 minutes'."""
    result = {"timetable": [
        {"period": 9, "subject": "English", "teacher": "Mrs Neema", "start": "14:50", "end": "15:30",
         "status": "postponed", "reason": "Postponed by 10 minutes"},
    ]}
    md = format_query_result("lookup_timetable", {"who": "Form 3A"}, result)
    assert "Postponed by 10 minutes" in md
    assert "Postponed — Postponed" not in md


def test_strip_history_tables_replaces_table_blocks():
    from app.services.agent import _strip_history_tables
    content = (
        "Here is the timetable for Form 3A (today):\n\n"
        "| # | Subject | Teacher |\n| --- | --- | --- |\n"
        "| P1 | Chemistry | Mr Peter |\n| P2 | Physics | Mr Mussa |\n\n"
        "Anything else?"
    )
    out = _strip_history_tables(content)
    assert "|" not in out                       # no table rows survive
    assert "[" not in out                        # no copyable placeholder marker
    assert "Here is the timetable" in out and "Anything else?" in out


def test_strip_history_tables_noop_without_table():
    from app.services.agent import _strip_history_tables
    assert _strip_history_tables("Just a sentence.") == "Just a sentence."


# ── Pointed questions render as a natural sentence, NOT a table ──────────────
def test_subject_in_class_is_a_sentence_not_table():
    result = {"subject": "Basic Mathematics",
              "teachers": [{"teacher": "Mr Joseph Mahenge", "class": "Form 3A"}], "total": 1}
    md = format_query_result("lookup_subject", {"subject": "maths", "class_name": "Form 3A"}, result)
    assert md and "|" not in md
    assert "Mr Joseph Mahenge" in md and "Form 3A" in md


def test_class_subjects_is_a_sentence_not_table():
    result = {"class": "Form 1A",
              "subjects": [{"subject": "Biology"}, {"subject": "Physics"}], "total": 2}
    md = format_query_result("search_info", {"class_name": "Form 1A"}, result)
    assert md and "|" not in md
    assert "Form 1A" in md and "Biology" in md and "Physics" in md


def test_subject_lookup_in_timetable_is_a_sentence_not_table():
    result = {"timetable": [
        {"period": 7, "subject": "Physics", "teacher": "Mr Mussa Ally", "start": "12:20", "end": "13:00", "status": "normal"},
    ], "subject_query": "physics"}
    md = format_query_result("lookup_timetable", {"who": "Form 1A", "day": "mon", "subject": "physics"}, result)
    assert md and "|" not in md
    assert md.startswith("Yes") and "Physics" in md and "Period 7" in md


def test_single_period_lookup_is_a_sentence_not_table():
    result = {"timetable": [
        {"period": 2, "subject": "Biology", "teacher": "Mr Daniel Komba", "start": "08:40", "end": "09:20", "status": "normal"},
    ]}
    md = format_query_result("lookup_timetable", {"who": "Form 1B", "day": "mon", "period": 2}, result)
    assert md and "|" not in md
    assert "Period 2" in md and "Biology" in md


# ── Per-class "right now" status renders as a sentence ──────────────────────
def test_class_status_current_lesson_is_a_sentence():
    result = {"class": "Form 3A", "day": "Wednesday", "time_now": "09:30",
              "current": {"label": "Period 3", "type": "LESSON", "period_number": 3,
                          "subject": "Physics", "teacher": "Mr Mussa Ally",
                          "start": "09:20", "end": "10:00", "minutes_remaining": 12},
              "next": {"label": "Period 4", "type": "LESSON", "period_number": 4,
                       "subject": "Religion", "start": "10:00"}}
    md = format_query_result("school_status", {"class_name": "Form 3A"}, result)
    assert md and "|" not in md
    assert "Form 3A" in md and "Physics" in md and "Period 3" in md and "12 minute" in md


def test_class_status_ended_is_a_sentence():
    result = {"class": "Form 1B", "day": "Wednesday", "time_now": "16:00", "status": "ended"}
    md = format_query_result("school_status", {"class_name": "Form 1B"}, result)
    assert md and "finished" in md.lower()


def test_school_wide_status_left_to_model():
    # No class_name → school-wide dict → formatter returns None (model narrates).
    assert format_query_result("school_status", {}, {"date": "2026-06-10", "day": "Wednesday"}) is None
