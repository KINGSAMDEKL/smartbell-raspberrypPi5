"""Typed model of the SmartBell display payload.

Parses the JSON returned by ``GET /api/display/{class_name}`` into a clean
``DisplayState`` the renderer can consume without knowing the wire format.

Reference payload (from SmartBell ``app/api/display.py`` + ``timetable_ops.py``)::

    {
      "class": "Form 1A",
      "date": "2026-06-19",
      "day": "Friday",
      "time_now": "09:42:13",
      "is_school_day": true,
      "current_period": {"label": "Period 3", "type": "lesson",
                         "period_number": 3, "ends_at": "10:20"} | null,
      "next_event":     {"label": "Break", "type": "break",
                         "period_number": null, "starts_at": "10:20"} | null,
      "minutes_remaining": 12 | null,
      "periods": [
         {"period": 3, "type": "lesson", "subject": "Mathematics",
          "teacher": "Mr. Mushi", "start": "09:40", "end": "10:20",
          "status": "normal", "lifecycle": "ongoing",
          "original_time": "09:40-10:20", "reason": "..."}, ...
      ]
    }

Note: ``current_period`` carries no subject/teacher; we resolve those by
matching ``current_period.period_number`` against the ``periods`` list.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class Period:
    number: Optional[int]
    type: str
    subject: str
    teacher: str
    start: str
    end: str
    status: str
    lifecycle: str = ""
    original_time: Optional[str] = None
    reason: Optional[str] = None

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Period":
        return cls(
            number=d.get("period"),
            type=str(d.get("type", "")),
            subject=str(d.get("subject", "")),
            teacher=str(d.get("teacher", "")),
            start=str(d.get("start", "")),
            end=str(d.get("end", "")),
            status=str(d.get("status", "normal")).lower(),
            lifecycle=str(d.get("lifecycle", "")),
            original_time=d.get("original_time"),
            reason=d.get("reason"),
        )


@dataclass
class DisplayState:
    class_name: str = "—"
    day: str = ""
    date: str = ""
    time_now: str = "--:--:--"
    is_school_day: bool = True

    # "now" block
    current_label: Optional[str] = None      # e.g. "Period 3" or "Break"
    current_type: Optional[str] = None        # lesson | break | lunch | assembly | ...
    current_number: Optional[int] = None
    current_ends_at: Optional[str] = None
    current_subject: Optional[str] = None     # resolved from periods[]
    current_teacher: Optional[str] = None     # resolved from periods[]
    current_status: str = "normal"            # resolved from periods[]
    current_reason: Optional[str] = None

    # "next" block
    next_label: Optional[str] = None
    next_type: Optional[str] = None
    next_starts_at: Optional[str] = None

    minutes_remaining: Optional[int] = None

    # idle/off-hours message ("School day has ended", etc.)
    message: Optional[str] = None

    periods: list[Period] = field(default_factory=list)

    # client-side meta (not from the API)
    connected: bool = False
    last_update: str = ""
    error: Optional[str] = None
    alarm: bool = False               # emergency alarm currently ringing
    alarm_message: Optional[str] = None

    @property
    def in_session(self) -> bool:
        return self.current_label is not None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DisplayState":
        periods = [Period.from_json(p) for p in data.get("periods", []) if "error" not in p]

        state = cls(
            class_name=str(data.get("class", "—")),
            day=str(data.get("day", "")),
            date=str(data.get("date", "")),
            time_now=str(data.get("time_now", "--:--:--")),
            is_school_day=bool(data.get("is_school_day", True)),
            minutes_remaining=data.get("minutes_remaining"),
            periods=periods,
        )

        cur = data.get("current_period")
        if cur:
            state.current_label = cur.get("label")
            state.current_type = cur.get("type")
            state.current_number = cur.get("period_number")
            state.current_ends_at = cur.get("ends_at")
            # Resolve subject/teacher/status from the matching period row.
            match = next((p for p in periods if p.number == state.current_number
                          and state.current_number is not None), None)
            if match:
                state.current_subject = match.subject
                state.current_teacher = match.teacher
                state.current_status = match.status
                state.current_reason = match.reason

        nxt = data.get("next_event")
        if nxt:
            state.next_label = nxt.get("label")
            state.next_type = nxt.get("type")
            state.next_starts_at = nxt.get("starts_at")

        # Off-hours / weekend message surfaced by the API (best-effort).
        if not cur:
            state.message = data.get("status") or data.get("message")
            if state.message is None:
                if not state.is_school_day:
                    state.message = "No classes today"
                elif state.next_label:
                    state.message = "Between periods"
                else:
                    state.message = "School day has ended"

        return state

    def headline_title(self) -> str:
        """The big primary line shown in the NOW block."""
        if self.current_subject:
            return self.current_subject
        if self.current_label:
            return self.current_label
        return self.message or "—"

    def headline_subtitle(self) -> str:
        """Secondary line under the headline."""
        if self.current_label and self.current_subject:
            extra = f" · {self.current_teacher}" if self.current_teacher and self.current_teacher != "—" else ""
            return f"{self.current_label}{extra}"
        if self.current_label and not self.current_subject:
            # break / lunch / assembly etc.
            rng = ""
            if self.current_ends_at:
                rng = f"until {self.current_ends_at}"
            return rng
        return ""
