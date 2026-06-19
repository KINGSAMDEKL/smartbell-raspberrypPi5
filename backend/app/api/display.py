"""
Display API — serves live timetable data for per-class displays and bell monitor.

No authentication required (displays are public kiosk screens on the LAN).

  GET  /api/display/{class_name}     → JSON timetable for today
  GET  /api/display/{class_name}/week → JSON full week status
  GET  /api/bell-monitor             → JSON bell queue + current status
  WS   /ws/display/{class_name}      → real-time update notifications
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.db.session import session_scope
from app.services.timetable_ops import get_class_timetable, get_bell_schedule, get_current_period
# Single source of truth for connection registries + senders lives in the
# notifier module (Thrust 2.A/2.C). Re-exported here so existing imports of
# these names from ``app.api.display`` keep working.
from app.services.notifier import (  # noqa: F401  (re-exported for compatibility)
    bell_monitor_connections,
    display_connections,
    notify_all_displays,
    notify_bell_monitors,
    notify_class_display,
    register_bell_monitor,
    register_display,
    unregister_bell_monitor,
    unregister_display,
)

router = APIRouter(prefix="/api/display", tags=["display"])


@router.get("/{class_name}")
def get_display_data(class_name: str):
    """Return today's timetable for the class display."""
    db = session_scope()
    try:
        today = date.today()
        weekday = today.weekday()
        day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

        # Get timetable from active week
        periods = get_class_timetable(db, class_name, today)

        # Get current period info
        current_info = get_current_period(db)

        return {
            "class": class_name,
            "date": today.isoformat(),
            "day": day_names[weekday] if weekday < 7 else "?",
            "time_now": datetime.now().strftime("%H:%M:%S"),
            "is_school_day": weekday < 5,
            "current_period": current_info.get("current"),
            "next_event": current_info.get("next"),
            "minutes_remaining": current_info.get("minutes_remaining"),
            "periods": periods,
        }
    finally:
        db.close()


@router.get("/{class_name}/week")
def get_display_week(class_name: str):
    """Return full week overview for the class display."""
    db = session_scope()
    try:
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

        week_data = {}
        for i in range(5):
            day_date = week_start + timedelta(days=i)
            periods = get_class_timetable(db, class_name, day_date)
            week_data[day_names[i]] = {
                "date": day_date.isoformat(),
                "periods": periods,
                "is_today": day_date == today,
            }

        return {
            "class": class_name,
            "week_start": week_start.isoformat(),
            "days": week_data,
        }
    finally:
        db.close()


@router.get("/bell-status/live")
def get_bell_monitor_data():
    """Return live bell queue status for the bell monitor page."""
    db = session_scope()
    try:
        today = date.today()
        weekday = today.weekday()
        now = datetime.now()
        day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

        bell_data = get_bell_schedule(db)
        current_info = get_current_period(db)

        # Calculate next ring time
        next_ring = None
        if "bell_schedule" in bell_data:
            for slot in bell_data["bell_schedule"]:
                slot_start = datetime.strptime(slot["start"], "%H:%M").time()
                if slot_start > now.time():
                    time_to_ring = datetime.combine(today, slot_start) - now
                    next_ring = {
                        "label": slot["label"],
                        "time": slot["start"],
                        "seconds_until": int(time_to_ring.total_seconds()),
                    }
                    break

        return {
            "date": today.isoformat(),
            "day": day_names[weekday],
            "time_now": now.strftime("%H:%M:%S"),
            "is_school_day": weekday < 5,
            "current_period": current_info.get("current"),
            "next_event": current_info.get("next"),
            "minutes_remaining": current_info.get("minutes_remaining"),
            "next_ring": next_ring,
            "bell_schedule": bell_data.get("bell_schedule", []),
        }
    finally:
        db.close()


# ═══════════════════════════════════════════════════════════════
#  WEBSOCKET: Class Display real-time updates
# ═══════════════════════════════════════════════════════════════

async def display_websocket(websocket: WebSocket, class_name: str):
    """
    WebSocket for real-time display updates.
    Displays connect here; when any override is created for their class,
    we send an "update" signal so they refresh.
    """
    await websocket.accept()
    register_display(class_name, websocket)
    try:
        while True:
            await asyncio.sleep(30)
            try:
                await websocket.send_json({"type": "ping"})
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        unregister_display(class_name, websocket)


async def bell_monitor_websocket(websocket: WebSocket):
    """WebSocket for bell monitor page — receives bell ring events in real-time."""
    await websocket.accept()
    register_bell_monitor(websocket)
    try:
        while True:
            await asyncio.sleep(30)
            try:
                await websocket.send_json({"type": "ping"})
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        unregister_bell_monitor(websocket)


# ═══════════════════════════════════════════════════════════════
#  NOTIFICATION HELPERS
# ═══════════════════════════════════════════════════════════════
# notify_class_display / notify_all_displays / notify_bell_monitors now live in
# app.services.notifier (single source of truth) and are re-exported at the top
# of this module for backward-compatible imports.



# ═══════════════════════════════════════════════════════════════
#  EMERGENCY OVERRIDE  (hardware panic button → instant alarm)
# ═══════════════════════════════════════════════════════════════
# Localhost trigger for the physical Emergency Override coordinator
# (src/emergency_override). Unauthenticated by design: it is invoked by a GPIO
# panic button on the SAME appliance, so bind the server to localhost/LAN
# accordingly. Rings the CONTINUOUS emergency pattern on every bell monitor
# (incl. the Pi bell player) and broadcasts an emergency notice to all displays.
from fastapi import Body  # noqa: E402
from app.services import notifier as _notifier  # noqa: E402


@router.post("/emergency")
def trigger_emergency(payload: dict = Body(default={})):
    message = (payload or {}).get("message") or "EMERGENCY — follow staff instructions"
    _notifier.push_bell_ring("CONTINUOUS")
    _notifier.push_all_notification(message, emergency=True)
    return {"ok": True, "state": "active"}


@router.post("/emergency/clear")
def clear_emergency(payload: dict = Body(default={})):
    _notifier.push_bell_stop()
    _notifier.push_all_notification(
        (payload or {}).get("message") or "Emergency cleared.", emergency=False
    )
    return {"ok": True, "state": "cleared"}
