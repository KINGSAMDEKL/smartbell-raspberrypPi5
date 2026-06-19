"""
Bell Scheduler Daemon — deterministic, LLM-independent.

This runs inside the FastAPI process (via APScheduler) and:
  1. At startup, reads the BellSlot table and schedules ring events for today.
  2. Every day at midnight, rebuilds the schedule for the new day.
  3. At each scheduled time, fires a "ring" event via MQTT (to ESP32 hardware)
     and logs the event.
  4. Respects school-wide overrides (early closure, late start, holiday, mute).

The bell is ALWAYS deterministic — it rings by the clock, not by the LLM.
Dynamic per-class changes do NOT affect the bell (only the displays).

For demo/development: if MQTT is disabled, it logs to console instead.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.core.config import settings
from app.models.db_models import BellSlot, ScheduleOverride
from app.models.enums import BellPattern, EventType, OverrideStatus, PeriodKind
from app.services import notifier

logger = logging.getLogger("smartbell.scheduler")

# Global scheduler instance
scheduler: BackgroundScheduler | None = None

# MQTT client (optional)
mqtt_client = None


def start_scheduler():
    """Initialize and start the bell scheduler."""
    global scheduler

    if not settings.SCHEDULER_ENABLED:
        logger.info("Bell scheduler disabled by config.")
        return

    scheduler = BackgroundScheduler(timezone=settings.TIMEZONE)

    # Schedule daily rebuild at midnight
    scheduler.add_job(
        rebuild_daily_schedule,
        trigger=CronTrigger(hour=0, minute=0, second=5, timezone=settings.TIMEZONE),
        id="daily_rebuild",
        name="Rebuild bell schedule",
        replace_existing=True,
    )

    # Build today's schedule now
    rebuild_daily_schedule()

    # Connect MQTT if enabled
    if settings.MQTT_ENABLED:
        _connect_mqtt()

    scheduler.start()
    logger.info("Bell scheduler started.")


def stop_scheduler():
    """Gracefully stop the scheduler."""
    global scheduler
    if scheduler:
        scheduler.shutdown(wait=False)
        scheduler = None
        logger.info("Bell scheduler stopped.")


def reschedule_today() -> bool:
    """Rebuild today's ring jobs immediately from the LIVE ``ActiveBellQueue``.

    Called after a mid-day bell change (modify_bell / cancel_assembly / a
    school-wide cancellation) so the new times take effect at once instead of
    waiting for the midnight cron rebuild (work item F). It is a thin, safe
    wrapper over ``rebuild_daily_schedule``: when the scheduler is not running
    (e.g. ``SCHEDULER_ENABLED`` off, or under tests) it is a no-op and returns
    ``False`` rather than raising, so callers can fire-and-forget.
    """
    if not scheduler:
        return False
    try:
        rebuild_daily_schedule()
        logger.info("Bell schedule rebuilt mid-day after a live change.")
        return True
    except Exception:
        logger.exception("Mid-day bell reschedule failed.")
        return False


def rebuild_daily_schedule():
    """
    Read from ActiveBellQueue and schedule ring events for today.
    This reads the LIVE bell queue (which may have been modified by admin).
    """
    global scheduler
    if not scheduler:
        return

    from app.db.session import session_scope
    from app.models.db_models import ActiveBellQueue

    # Remove all existing bell ring jobs
    existing_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("bell_")]
    for job in existing_jobs:
        scheduler.remove_job(job.id)

    db = session_scope()
    try:
        today = date.today()
        weekday = today.weekday()

        if weekday > 4:
            logger.info("Weekend — no bells scheduled.")
            return

        # Check for school-wide overrides (holiday/mute)
        school_wide = db.scalars(
            select(ScheduleOverride).where(
                ScheduleOverride.target_date == today,
                ScheduleOverride.status == OverrideStatus.APPLIED,
                ScheduleOverride.event_type.in_([EventType.DECLARE_HOLIDAY, EventType.MUTE]),
                ScheduleOverride.class_id == None,
            )
        ).all()

        if school_wide:
            logger.info(f"School-wide override active ({school_wide[0].event_type.value}) — no bells today.")
            return

        # Calculate week start for this week
        week_start = today - timedelta(days=weekday)

        # Read from ActiveBellQueue (LIVE times, may be modified)
        slots = db.scalars(
            select(ActiveBellQueue).where(
                ActiveBellQueue.week_start_date == week_start,
                ActiveBellQueue.weekday == weekday,
                ActiveBellQueue.is_active == True,
            ).order_by(ActiveBellQueue.sequence)
        ).all()

        # Fallback to base BellSlot if active queue doesn't exist
        if not slots:
            base_slots = db.scalars(select(BellSlot).order_by(BellSlot.sequence)).all()
            logger.info(f"No active bell queue found — using base bell slots ({len(base_slots)} entries).")
            now = datetime.now()
            scheduled_count = 0
            for slot in base_slots:
                if not slot.rings:
                    continue
                ring_dt = datetime.combine(today, slot.start_time)
                if ring_dt <= now:
                    continue
                job_id = f"bell_{slot.sequence}_{slot.label.replace(' ', '_')}"
                scheduler.add_job(ring_bell, trigger=CronTrigger(
                    hour=slot.start_time.hour, minute=slot.start_time.minute, second=0, timezone=settings.TIMEZONE),
                    id=job_id, name=f"Ring: {slot.label} ({slot.start_time.strftime('%H:%M')})",
                    replace_existing=True, kwargs={"slot_label": slot.label, "pattern": slot.ring_pattern.value, "kind": slot.kind.value})
                scheduled_count += 1
            logger.info(f"Bell schedule (base fallback): {scheduled_count} events for {today}.")
            return

        # Schedule from ActiveBellQueue (LIVE)
        now = datetime.now()
        scheduled_count = 0

        for slot in slots:
            ring_time = slot.actual_start  # Use ACTUAL time (may differ from original)
            ring_dt = datetime.combine(today, ring_time)

            if ring_dt <= now:
                continue

            job_id = f"bell_{slot.sequence}_{slot.label.replace(' ', '_')}"
            scheduler.add_job(
                ring_bell,
                trigger=CronTrigger(
                    hour=ring_time.hour, minute=ring_time.minute, second=0, timezone=settings.TIMEZONE),
                id=job_id,
                name=f"Ring: {slot.label} ({ring_time.strftime('%H:%M')})",
                replace_existing=True,
                kwargs={"slot_label": slot.label, "pattern": slot.ring_pattern.value, "kind": slot.kind.value},
            )
            scheduled_count += 1

        logger.info(f"Bell schedule rebuilt from ActiveBellQueue: {scheduled_count} events for {today}.")

    finally:
        db.close()


def ring_bell(slot_label: str, pattern: str, kind: str):
    """
    Execute a bell ring event.
    Publishes to MQTT (hardware) and logs to console/file.
    """
    now = datetime.now()
    logger.info(f"🔔 RING: {slot_label} | pattern={pattern} | kind={kind} | time={now.strftime('%H:%M:%S')}")

    # Publish to MQTT if enabled
    if settings.MQTT_ENABLED and mqtt_client:
        topic = f"{settings.MQTT_TOPIC_PREFIX}/bell/ring"
        payload = json.dumps({
            "action": "ring",
            "pattern": pattern,
            "label": slot_label,
            "kind": kind,
            "timestamp": now.isoformat(),
        })
        try:
            mqtt_client.publish(topic, payload, qos=1)
            logger.info(f"  → Published to MQTT: {topic}")
        except Exception as e:
            logger.error(f"  → MQTT publish failed: {e}")
    else:
        # Demo mode: just log
        logger.info(f"  → (MQTT disabled — demo mode, no hardware ring)")

    # Push the scheduled ring to the bell monitors so the software bell rings in
    # real time (R13.1). This fires on the APScheduler worker thread, which is
    # safe: push_bell_ring marshals onto the bound event loop (R14.4) and never
    # raises. Guard the pattern to a valid BellPattern member, defaulting to
    # SINGLE if the scheduled value is somehow unrecognised (R13.4). This push is
    # independent of the manual-ring push, so concurrent triggers yield two
    # separate ring events (R13.3).
    safe_pattern = pattern.upper() if isinstance(pattern, str) else "SINGLE"
    if safe_pattern not in BellPattern.__members__:
        safe_pattern = "SINGLE"
    notifier.push_bell_ring(safe_pattern)


def ring_emergency():
    """Trigger an emergency/continuous bell ring immediately."""
    logger.warning("🚨 EMERGENCY BELL TRIGGERED")
    if settings.MQTT_ENABLED and mqtt_client:
        topic = f"{settings.MQTT_TOPIC_PREFIX}/bell/emergency"
        payload = json.dumps({
            "action": "emergency",
            "pattern": BellPattern.CONTINUOUS.value,
            "timestamp": datetime.now().isoformat(),
        })
        try:
            mqtt_client.publish(topic, payload, qos=1)
        except Exception as e:
            logger.error(f"Emergency MQTT publish failed: {e}")


def stop_bell():
    """Stop/silence the bell immediately (admin action). Publishes the hardware
    stop topic; the software bell is stopped via notifier.push_bell_stop()."""
    logger.info("🔕 BELL STOP requested")
    if settings.MQTT_ENABLED and mqtt_client:
        topic = f"{settings.MQTT_TOPIC_PREFIX}/bell/stop"
        payload = json.dumps({"action": "stop", "timestamp": datetime.now().isoformat()})
        try:
            mqtt_client.publish(topic, payload, qos=1)
        except Exception as e:
            logger.error(f"Stop MQTT publish failed: {e}")


def ring_manual(pattern: str = "SINGLE"):
    """Manually ring the bell (admin action)."""
    logger.info(f"🔔 MANUAL RING: pattern={pattern}")
    if settings.MQTT_ENABLED and mqtt_client:
        topic = f"{settings.MQTT_TOPIC_PREFIX}/bell/ring"
        payload = json.dumps({
            "action": "manual",
            "pattern": pattern,
            "timestamp": datetime.now().isoformat(),
        })
        try:
            mqtt_client.publish(topic, payload, qos=1)
        except Exception as e:
            logger.error(f"Manual MQTT publish failed: {e}")


# ════════════════════════════════════════════════════════════════
#  MQTT CONNECTION
# ════════════════════════════════════════════════════════════════
def _connect_mqtt():
    """Connect to the MQTT broker (Mosquitto)."""
    global mqtt_client
    try:
        import paho.mqtt.client as paho_mqtt

        mqtt_client = paho_mqtt.Client(
            paho_mqtt.CallbackAPIVersion.VERSION2,
            client_id="smartbell-scheduler",
        )
        if settings.MQTT_USERNAME:
            mqtt_client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD)

        mqtt_client.connect(settings.MQTT_HOST, settings.MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
        logger.info(f"MQTT connected to {settings.MQTT_HOST}:{settings.MQTT_PORT}")
    except Exception as e:
        logger.warning(f"MQTT connection failed (bell will log-only): {e}")
        mqtt_client = None
