"""
Admin API — comprehensive CRUD for the Admin Panel.

All endpoints require ADMIN_ROLES (SYSTEM_ADMIN, HEAD_MASTER, ACADEMIC_MASTER).
Content visibility differs by exact role (enforced in the frontend panel).

Sections:
  /api/admin/health       → system health (CPU, RAM, services, devices)
  /api/admin/users        → CRUD users + role assignment
  /api/admin/timetable    → base timetable CRUD + version management
  /api/admin/overrides    → view/cancel/approve overrides
  /api/admin/classes      → list classes
  /api/admin/subjects     → list subjects
  /api/admin/assignments  → manage teaching assignments
  /api/admin/devices      → hardware devices CRUD
  /api/admin/bell         → bell slots / schedule
  /api/admin/logs         → command/audit logs
"""
from __future__ import annotations

from datetime import date, datetime

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import ADMIN_ROLES, get_current_user, require_roles
from app.core.config import settings
from app.core.security import hash_password
from app.db.session import get_db
from app.models.db_models import (
    BellSlot,
    CommandLog,
    Conversation,
    Device,
    Message,
    Room,
    ScheduleOverride,
    SchoolClass,
    Subject,
    TeachingAssignment,
    TimetableEntry,
    TimetableVersion,
    User,
    UserSettings,
)
from app.models.enums import DeviceStatus, DeviceType, OverrideStatus, Role

router = APIRouter(prefix="/api/admin", tags=["admin"])
admin_dep = Depends(require_roles(*ADMIN_ROLES))


# ════════════════════════════════════════════════════════════════
#  SYSTEM HEALTH
# ════════════════════════════════════════════════════════════════
@router.get("/health")
def system_health(user: User = admin_dep, db: Session = Depends(get_db)):
    cpu = psutil.cpu_percent(interval=0.5)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")

    # Count entities
    total_users = db.scalar(select(func.count(User.id)))
    total_classes = db.scalar(select(func.count(SchoolClass.id)))
    total_overrides_today = db.scalar(
        select(func.count(ScheduleOverride.id)).where(
            ScheduleOverride.target_date == date.today(),
            ScheduleOverride.status == OverrideStatus.APPLIED,
        )
    )
    total_conversations = db.scalar(select(func.count(Conversation.id)))

    # Devices
    devices = db.scalars(select(Device)).all()
    online_devices = sum(1 for d in devices if d.status == DeviceStatus.ONLINE)

    return {
        "system": {
            "cpu_percent": cpu,
            "ram_total_gb": round(mem.total / (1024**3), 1),
            "ram_used_gb": round(mem.used / (1024**3), 1),
            "ram_percent": mem.percent,
            "disk_total_gb": round(disk.total / (1024**3), 1),
            "disk_used_percent": round(disk.percent, 1),
        },
        "services": {
            "backend": "running",
            "database": "connected",
            "llm": settings.OLLAMA_BASE_URL,
            "llm_model": settings.LLM_MODEL,
            "mqtt": "enabled" if settings.MQTT_ENABLED else "disabled",
            "scheduler": "enabled" if settings.SCHEDULER_ENABLED else "disabled",
        },
        "stats": {
            "users": total_users,
            "classes": total_classes,
            "active_overrides_today": total_overrides_today,
            "conversations": total_conversations,
            "devices_total": len(devices),
            "devices_online": online_devices,
        },
        "school": {
            "name": settings.SCHOOL_NAME,
            "timezone": settings.TIMEZONE,
            "period_minutes": settings.PERIOD_MINUTES,
            "school_start": settings.SCHOOL_START,
            "school_end": settings.SCHOOL_END,
        },
    }


# ════════════════════════════════════════════════════════════════
#  USERS CRUD
# ════════════════════════════════════════════════════════════════
class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=60)
    email: str
    full_name: str
    title: str = ""
    role: str = "TEACHER"
    password: str = Field(default="smartbell123", min_length=6)
    phone: str | None = None
    subject_codes: list[str] = Field(default_factory=list, description="Subject codes the teacher can teach (e.g. ['MATH','PHY'])")


class UserUpdateRequest(BaseModel):
    full_name: str | None = None
    title: str | None = None
    email: str | None = None
    role: str | None = None
    phone: str | None = None
    is_active: bool | None = None


@router.get("/users")
def list_users(user: User = admin_dep, db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.role, User.full_name)).all()
    result = []
    for u in users:
        # Count teaching assignments / periods
        assignments_count = db.scalar(
            select(func.count(TeachingAssignment.id)).where(TeachingAssignment.teacher_id == u.id)
        ) or 0
        # Estimate periods from timetable
        periods = db.scalar(
            select(func.count(TimetableEntry.id)).where(
                TimetableEntry.teacher_id == u.id,
                TimetableEntry.is_active == True,
            )
        ) or 0
        result.append({
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "title": u.title,
            "full_name": u.full_name,
            "display_name": u.display_name,
            "role": u.role.value,
            "is_active": u.is_active,
            "phone": u.phone,
            "last_login": u.last_login.isoformat() if u.last_login else None,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "assignments_count": assignments_count,
            "periods_per_week": periods,
        })
    return result


@router.post("/users")
def create_user(body: UserCreateRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    """
    Create a new user. If the role is TEACHER or CLASS_TEACHER and subject_codes
    are provided, the system auto-assigns the teacher to classes that need those
    subjects, respecting Tanzanian workload rules:
      - Max 24 periods per week per teacher (MOEST guideline)
      - A teacher can be assigned to teach the same subject across multiple classes
      - 9 periods per day × 5 days = 45 slots per class per week
    """
    # Check duplicates
    existing = db.scalar(
        select(User).where((User.username == body.username) | (User.email == body.email))
    )
    if existing:
        raise HTTPException(400, "Username or email already exists.")

    try:
        role = Role(body.role)
    except ValueError:
        raise HTTPException(400, f"Invalid role: {body.role}")

    new_user = User(
        username=body.username.lower().strip(),
        email=body.email.lower().strip(),
        password_hash=hash_password(body.password),
        full_name=body.full_name.strip(),
        title=body.title.strip(),
        role=role,
        phone=body.phone,
    )
    new_user.settings = UserSettings(theme="dark")
    db.add(new_user)
    db.flush()  # Get the ID before assignment

    # ── Auto-assign teacher to classes ──────────────────────────
    MAX_PERIODS_PER_WEEK = 24  # Tanzania MOEST guideline
    assignments_made = []

    if role in (Role.TEACHER, Role.CLASS_TEACHER) and body.subject_codes:
        # Resolve subject codes to subject IDs
        subjects = db.scalars(
            select(Subject).where(Subject.code.in_([c.upper() for c in body.subject_codes]))
        ).all()

        if not subjects:
            db.commit()
            db.refresh(new_user)
            return {
                "ok": True,
                "id": new_user.id,
                "message": f"User {new_user.display_name} created. No valid subjects found for auto-assignment.",
                "assignments": [],
            }

        # Get all classes
        all_classes = db.scalars(select(SchoolClass).order_by(SchoolClass.form_level, SchoolClass.stream)).all()

        # Count how many periods this new teacher already has (0 since they're new)
        teacher_period_count = 0

        for subj in subjects:
            if teacher_period_count >= MAX_PERIODS_PER_WEEK:
                break

            for cls in all_classes:
                if teacher_period_count >= MAX_PERIODS_PER_WEEK:
                    break

                # Check if this class already has a teacher assigned for this subject
                existing_assignment = db.scalar(
                    select(TeachingAssignment).where(
                        TeachingAssignment.subject_id == subj.id,
                        TeachingAssignment.class_id == cls.id,
                    )
                )
                if existing_assignment:
                    continue  # Class already has someone for this subject

                # Count how many periods per week this subject occupies in this class
                # (from base timetable). Typically 3-5 periods/week for core subjects.
                periods_for_subject = db.scalar(
                    select(func.count(TimetableEntry.id)).where(
                        TimetableEntry.class_id == cls.id,
                        TimetableEntry.subject_id == subj.id,
                        TimetableEntry.is_active == True,
                    )
                ) or 0

                # If no timetable entries exist yet, estimate 4 periods/week (average for core)
                estimated_periods = periods_for_subject if periods_for_subject > 0 else 4

                if teacher_period_count + estimated_periods > MAX_PERIODS_PER_WEEK:
                    continue  # Would exceed limit

                # Create the assignment
                new_assignment = TeachingAssignment(
                    teacher_id=new_user.id,
                    subject_id=subj.id,
                    class_id=cls.id,
                )
                db.add(new_assignment)
                teacher_period_count += estimated_periods
                assignments_made.append(f"{subj.code} → {cls.name}")

    db.commit()
    db.refresh(new_user)

    msg = f"User {new_user.display_name} created."
    if assignments_made:
        msg += f" Auto-assigned to {len(assignments_made)} class(es) ({teacher_period_count} periods/week)."

    return {
        "ok": True,
        "id": new_user.id,
        "message": msg,
        "assignments": assignments_made,
        "periods_per_week": teacher_period_count if assignments_made else 0,
        "max_periods_allowed": MAX_PERIODS_PER_WEEK,
    }


@router.put("/users/{user_id}")
def update_user(user_id: int, body: UserUpdateRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    if body.full_name is not None:
        target.full_name = body.full_name
    if body.title is not None:
        target.title = body.title
    if body.email is not None:
        target.email = body.email
    if body.role is not None:
        try:
            target.role = Role(body.role)
        except ValueError:
            raise HTTPException(400, f"Invalid role: {body.role}")
    if body.phone is not None:
        target.phone = body.phone
    if body.is_active is not None:
        target.is_active = body.is_active
    db.commit()
    return {"ok": True, "message": f"User {target.display_name} updated."}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, user: User = admin_dep, db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    if target.id == user.id:
        raise HTTPException(400, "Cannot delete yourself.")
    db.delete(target)
    db.commit()
    return {"ok": True, "message": f"User deleted."}


@router.post("/users/{user_id}/reset-password")
def reset_user_password(user_id: int, user: User = admin_dep, db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    target.password_hash = hash_password("smartbell123")
    db.commit()
    return {"ok": True, "message": f"Password reset to default."}


# ════════════════════════════════════════════════════════════════
#  CLASSES & SUBJECTS
# ════════════════════════════════════════════════════════════════
@router.get("/classes")
def list_classes(user: User = admin_dep, db: Session = Depends(get_db)):
    classes = db.scalars(select(SchoolClass).order_by(SchoolClass.form_level, SchoolClass.stream)).all()
    return [
        {"id": c.id, "name": c.name, "form_level": c.form_level, "stream": c.stream,
         "class_teacher_id": c.class_teacher_id}
        for c in classes
    ]


@router.get("/subjects")
def list_subjects(user: User = admin_dep, db: Session = Depends(get_db)):
    subjects = db.scalars(select(Subject).order_by(Subject.name)).all()
    return [
        {"id": s.id, "name": s.name, "code": s.code, "is_core": s.is_core}
        for s in subjects
    ]


# ════════════════════════════════════════════════════════════════
#  TEACHING ASSIGNMENTS
# ════════════════════════════════════════════════════════════════
class AssignmentRequest(BaseModel):
    teacher_id: int
    subject_id: int
    class_id: int


@router.get("/assignments")
def list_assignments(user: User = admin_dep, db: Session = Depends(get_db)):
    assignments = db.scalars(select(TeachingAssignment)).all()
    return [
        {
            "id": a.id,
            "teacher_id": a.teacher_id,
            "teacher": db.get(User, a.teacher_id).display_name if db.get(User, a.teacher_id) else "?",
            "subject_id": a.subject_id,
            "subject": db.get(Subject, a.subject_id).name if db.get(Subject, a.subject_id) else "?",
            "class_id": a.class_id,
            "class": db.get(SchoolClass, a.class_id).name if db.get(SchoolClass, a.class_id) else "?",
        }
        for a in assignments
    ]


@router.post("/assignments")
def create_assignment(body: AssignmentRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    existing = db.scalar(
        select(TeachingAssignment).where(
            TeachingAssignment.teacher_id == body.teacher_id,
            TeachingAssignment.subject_id == body.subject_id,
            TeachingAssignment.class_id == body.class_id,
        )
    )
    if existing:
        raise HTTPException(400, "This assignment already exists.")
    a = TeachingAssignment(
        teacher_id=body.teacher_id,
        subject_id=body.subject_id,
        class_id=body.class_id,
    )
    db.add(a)
    db.commit()
    return {"ok": True, "id": a.id}


@router.delete("/assignments/{assignment_id}")
def delete_assignment(assignment_id: int, user: User = admin_dep, db: Session = Depends(get_db)):
    a = db.get(TeachingAssignment, assignment_id)
    if not a:
        raise HTTPException(404, "Assignment not found.")
    db.delete(a)
    db.commit()
    return {"ok": True}


# ════════════════════════════════════════════════════════════════
#  BASE TIMETABLE
# ════════════════════════════════════════════════════════════════
@router.get("/timetable/versions")
def list_timetable_versions(user: User = admin_dep, db: Session = Depends(get_db)):
    versions = db.scalars(select(TimetableVersion).order_by(TimetableVersion.version.desc())).all()
    return [
        {
            "id": v.id,
            "version": v.version,
            "label": v.label,
            "is_active": v.is_active,
            "created_at": v.created_at.isoformat() if v.created_at else None,
            "notes": v.notes,
        }
        for v in versions
    ]


@router.get("/timetable")
def get_base_timetable(
    user: User = admin_dep,
    db: Session = Depends(get_db),
    class_id: int | None = Query(None),
    weekday: int | None = Query(None),
):
    q = select(TimetableEntry).where(TimetableEntry.is_active == True)
    if class_id:
        q = q.where(TimetableEntry.class_id == class_id)
    if weekday is not None:
        q = q.where(TimetableEntry.weekday == weekday)
    q = q.order_by(TimetableEntry.class_id, TimetableEntry.weekday, TimetableEntry.period_number)
    entries = db.scalars(q).all()
    return [
        {
            "id": e.id,
            "class_id": e.class_id,
            "class": db.get(SchoolClass, e.class_id).name if db.get(SchoolClass, e.class_id) else "?",
            "weekday": e.weekday,
            "period_number": e.period_number,
            "subject_id": e.subject_id,
            "subject": db.get(Subject, e.subject_id).name if db.get(Subject, e.subject_id) else "?",
            "teacher_id": e.teacher_id,
            "teacher": db.get(User, e.teacher_id).display_name if e.teacher_id and db.get(User, e.teacher_id) else "?",
        }
        for e in entries
    ]


class TimetableEntryRequest(BaseModel):
    class_id: int
    weekday: int = Field(..., ge=0, le=4)
    period_number: int = Field(..., ge=1, le=9)
    subject_id: int
    teacher_id: int | None = None


@router.post("/timetable")
def add_timetable_entry(body: TimetableEntryRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    # Get active version
    active_ver = db.scalar(select(TimetableVersion).where(TimetableVersion.is_active == True))
    version = active_ver.version if active_ver else 1

    entry = TimetableEntry(
        version=version,
        is_active=True,
        class_id=body.class_id,
        weekday=body.weekday,
        period_number=body.period_number,
        subject_id=body.subject_id,
        teacher_id=body.teacher_id,
    )
    db.add(entry)
    db.commit()
    return {"ok": True, "id": entry.id}


@router.put("/timetable/{entry_id}")
def update_timetable_entry(entry_id: int, body: TimetableEntryRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    entry = db.get(TimetableEntry, entry_id)
    if not entry:
        raise HTTPException(404, "Timetable entry not found.")
    entry.class_id = body.class_id
    entry.weekday = body.weekday
    entry.period_number = body.period_number
    entry.subject_id = body.subject_id
    entry.teacher_id = body.teacher_id
    db.commit()
    return {"ok": True}


@router.delete("/timetable/{entry_id}")
def delete_timetable_entry(entry_id: int, user: User = admin_dep, db: Session = Depends(get_db)):
    entry = db.get(TimetableEntry, entry_id)
    if not entry:
        raise HTTPException(404, "Timetable entry not found.")
    db.delete(entry)
    db.commit()
    return {"ok": True}


@router.post("/timetable/reset-base")
def reset_base_timetable(user: User = admin_dep, db: Session = Depends(get_db)):
    """Deactivate all current entries (admin can then upload/insert a new base)."""
    db.execute(
        TimetableEntry.__table__.update().where(TimetableEntry.is_active == True).values(is_active=False)
    )
    db.commit()
    return {"ok": True, "message": "Base timetable deactivated. Insert new entries to replace."}


# ════════════════════════════════════════════════════════════════
#  OVERRIDES
# ════════════════════════════════════════════════════════════════
@router.get("/overrides")
def list_overrides(
    user: User = admin_dep,
    db: Session = Depends(get_db),
    target_date: str | None = Query(None),
    status: str | None = Query(None),
):
    q = select(ScheduleOverride).order_by(ScheduleOverride.created_at.desc())
    if target_date:
        try:
            d = date.fromisoformat(target_date)
            q = q.where(ScheduleOverride.target_date == d)
        except ValueError:
            pass
    if status:
        try:
            s = OverrideStatus(status)
            q = q.where(ScheduleOverride.status == s)
        except ValueError:
            pass
    overrides = db.scalars(q.limit(100)).all()
    return [
        {
            "id": o.id,
            "event_type": o.event_type.value,
            "status": o.status.value,
            "target_date": o.target_date.isoformat(),
            "class": db.get(SchoolClass, o.class_id).name if o.class_id else "School-wide",
            "period_number": o.period_number,
            "delta_minutes": o.delta_minutes,
            "message": o.message,
            "created_by": db.get(User, o.created_by).display_name if o.created_by else "?",
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "approved_by": db.get(User, o.approved_by).display_name if o.approved_by else None,
        }
        for o in overrides
    ]


@router.post("/overrides/{override_id}/cancel")
def cancel_override(override_id: str, user: User = admin_dep, db: Session = Depends(get_db)):
    o = db.get(ScheduleOverride, override_id)
    if not o:
        raise HTTPException(404, "Override not found.")
    o.status = OverrideStatus.CANCELLED
    o.cancelled_by = user.id
    o.cancelled_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message": "Override cancelled."}


@router.post("/overrides/{override_id}/approve")
def approve_override(override_id: str, user: User = admin_dep, db: Session = Depends(get_db)):
    o = db.get(ScheduleOverride, override_id)
    if not o:
        raise HTTPException(404, "Override not found.")
    if o.status != OverrideStatus.PENDING:
        raise HTTPException(400, "Only pending overrides can be approved.")
    o.status = OverrideStatus.APPLIED
    o.approved_by = user.id
    o.approved_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message": "Override approved and applied."}


@router.post("/overrides/cancel-all")
def cancel_all_overrides(user: User = admin_dep, db: Session = Depends(get_db)):
    """Cancel all active overrides for today (reset to base)."""
    overrides = db.scalars(
        select(ScheduleOverride).where(
            ScheduleOverride.target_date == date.today(),
            ScheduleOverride.status == OverrideStatus.APPLIED,
        )
    ).all()
    for o in overrides:
        o.status = OverrideStatus.CANCELLED
        o.cancelled_by = user.id
        o.cancelled_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message": f"{len(overrides)} override(s) cancelled."}


# ════════════════════════════════════════════════════════════════
#  DEVICES
# ════════════════════════════════════════════════════════════════
class DeviceRequest(BaseModel):
    device_uid: str
    name: str
    device_type: str  # BELL or DISPLAY
    class_id: int | None = None
    ip_address: str | None = None


@router.get("/devices")
def list_devices(user: User = admin_dep, db: Session = Depends(get_db)):
    devices = db.scalars(select(Device)).all()
    return [
        {
            "id": d.id,
            "device_uid": d.device_uid,
            "name": d.name,
            "device_type": d.device_type.value,
            "class": db.get(SchoolClass, d.class_id).name if d.class_id else None,
            "status": d.status.value,
            "last_seen": d.last_seen.isoformat() if d.last_seen else None,
            "ip_address": d.ip_address,
        }
        for d in devices
    ]


@router.post("/devices")
def add_device(body: DeviceRequest, user: User = admin_dep, db: Session = Depends(get_db)):
    try:
        dtype = DeviceType(body.device_type)
    except ValueError:
        raise HTTPException(400, "Invalid device type.")
    d = Device(
        device_uid=body.device_uid,
        name=body.name,
        device_type=dtype,
        class_id=body.class_id,
        ip_address=body.ip_address,
    )
    db.add(d)
    db.commit()
    return {"ok": True, "id": d.id}


@router.delete("/devices/{device_id}")
def delete_device(device_id: int, user: User = admin_dep, db: Session = Depends(get_db)):
    d = db.get(Device, device_id)
    if not d:
        raise HTTPException(404, "Device not found.")
    db.delete(d)
    db.commit()
    return {"ok": True}


# ════════════════════════════════════════════════════════════════
#  BELL SCHEDULE
# ════════════════════════════════════════════════════════════════
@router.get("/bell-slots")
def list_bell_slots(user: User = admin_dep, db: Session = Depends(get_db)):
    slots = db.scalars(select(BellSlot).order_by(BellSlot.sequence)).all()
    return [
        {
            "id": s.id,
            "sequence": s.sequence,
            "kind": s.kind.value,
            "label": s.label,
            "period_number": s.period_number,
            "start_time": s.start_time.strftime("%H:%M"),
            "end_time": s.end_time.strftime("%H:%M"),
            "ring_pattern": s.ring_pattern.value,
            "rings": s.rings,
        }
        for s in slots
    ]


# ════════════════════════════════════════════════════════════════
#  COMMAND / AUDIT LOGS
# ════════════════════════════════════════════════════════════════
@router.get("/logs")
def get_logs(
    user: User = admin_dep,
    db: Session = Depends(get_db),
    limit: int = Query(50, le=500),
):
    logs = db.scalars(
        select(CommandLog).order_by(CommandLog.created_at.desc()).limit(limit)
    ).all()
    return [
        {
            "id": l.id,
            "user": db.get(User, l.user_id).display_name if l.user_id and db.get(User, l.user_id) else "?",
            "raw_text": l.raw_text,
            "tool": l.interpreted_tool,
            "result": l.result.value,
            "reason": l.reason,
            "created_at": l.created_at.isoformat() if l.created_at else None,
        }
        for l in logs
    ]


# ════════════════════════════════════════════════════════════════
#  SYSTEM SETTINGS (read/write .env config at runtime)
# ════════════════════════════════════════════════════════════════
class SystemSettingsUpdate(BaseModel):
    """Partial update — only provided keys are written."""
    APP_NAME: str | None = None
    SCHOOL_NAME: str | None = None
    ASSISTANT_NAME: str | None = None
    OLLAMA_BASE_URL: str | None = None
    LLM_MODEL: str | None = None
    LLM_TEMPERATURE: float | None = None
    LLM_MAX_TOOL_ITERATIONS: int | None = None
    LLM_REQUEST_TIMEOUT: int | None = None
    CTX_SIZE: str | None = None
    MQTT_ENABLED: bool | None = None
    MQTT_HOST: str | None = None
    MQTT_PORT: int | None = None
    MQTT_USERNAME: str | None = None
    MQTT_PASSWORD: str | None = None
    MQTT_TOPIC_PREFIX: str | None = None
    SCHEDULER_ENABLED: bool | None = None
    BELL_WARNING_SECONDS: int | None = None
    TIMEZONE: str | None = None
    PERIOD_MINUTES: int | None = None
    SCHOOL_START: str | None = None
    SCHOOL_END: str | None = None
    SESSION_MINUTES: int | None = None


class ConfirmAction(BaseModel):
    password: str
    action: str  # describes what is being confirmed


@router.get("/system-settings")
def get_system_settings(user: User = admin_dep):
    """Return all editable system settings (current values from config)."""
    return {
        "identity": {
            "APP_NAME": settings.APP_NAME,
            "SCHOOL_NAME": settings.SCHOOL_NAME,
            "ASSISTANT_NAME": settings.ASSISTANT_NAME,
        },
        "llm": {
            "OLLAMA_BASE_URL": settings.OLLAMA_BASE_URL,
            "LLM_MODEL": settings.LLM_MODEL,
            "LLM_TEMPERATURE": settings.LLM_TEMPERATURE,
            "LLM_MAX_TOOL_ITERATIONS": settings.LLM_MAX_TOOL_ITERATIONS,
            "LLM_REQUEST_TIMEOUT": settings.LLM_REQUEST_TIMEOUT,
        },
        "mqtt": {
            "MQTT_ENABLED": settings.MQTT_ENABLED,
            "MQTT_HOST": settings.MQTT_HOST,
            "MQTT_PORT": settings.MQTT_PORT,
            "MQTT_USERNAME": settings.MQTT_USERNAME,
            "MQTT_PASSWORD": settings.MQTT_PASSWORD,
            "MQTT_TOPIC_PREFIX": settings.MQTT_TOPIC_PREFIX,
        },
        "scheduler": {
            "SCHEDULER_ENABLED": settings.SCHEDULER_ENABLED,
            "BELL_WARNING_SECONDS": settings.BELL_WARNING_SECONDS,
            "TIMEZONE": settings.TIMEZONE,
        },
        "school": {
            "PERIOD_MINUTES": settings.PERIOD_MINUTES,
            "SCHOOL_START": settings.SCHOOL_START,
            "SCHOOL_END": settings.SCHOOL_END,
        },
        "security": {
            "SESSION_MINUTES": settings.SESSION_MINUTES,
        },
    }


@router.put("/system-settings")
def update_system_settings(
    body: SystemSettingsUpdate,
    user: User = admin_dep,
):
    """
    Update system settings by writing to the .env file.
    Changes take effect on next server restart (or hot-reload in dev).
    """
    from pathlib import Path
    env_path = Path(settings.model_config.get("env_file", ".env"))
    if not env_path.exists():
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"

    # Read existing .env
    existing = {}
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                existing[k.strip()] = v.strip()

    # Apply updates
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "No settings provided to update.")

    for key, value in updates.items():
        if isinstance(value, bool):
            existing[key] = "true" if value else "false"
        else:
            existing[key] = str(value)

    # Write back
    lines = []
    for k, v in existing.items():
        lines.append(f"{k}={v}")
    env_path.write_text("\n".join(lines) + "\n")

    return {
        "ok": True,
        "message": f"{len(updates)} setting(s) updated. Restart the server to apply changes.",
        "updated_keys": list(updates.keys()),
    }


@router.post("/confirm-action")
def confirm_admin_action(
    body: ConfirmAction,
    user: User = admin_dep,
    db: Session = Depends(get_db),
):
    """
    Verify admin password before critical actions.
    Returns ok:true if password is valid, 403 if not.
    """
    from app.core.security import verify_password
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(403, "Invalid password. Action not authorized.")
    return {"ok": True, "message": f"Action '{body.action}' confirmed."}


@router.get("/models")
def list_available_models(user: User = admin_dep):
    """Scan the models directory for available GGUF files."""
    import os
    from pathlib import Path

    # Common model locations
    model_dirs = [
        "/Volumes/macosTOHOE/Users/kingsamdekl/smartbell/models",
        str(Path.home() / "models"),
        str(Path.home() / ".cache" / "llama.cpp"),
    ]

    models = []
    for dir_path in model_dirs:
        if os.path.isdir(dir_path):
            for f in os.listdir(dir_path):
                if f.endswith(".gguf"):
                    full_path = os.path.join(dir_path, f)
                    size_mb = round(os.path.getsize(full_path) / (1024 * 1024))
                    models.append({
                        "name": f.replace(".gguf", "").replace("-", " ").replace("_", " "),
                        "filename": f,
                        "path": full_path,
                        "size_mb": size_mb,
                        "directory": dir_path,
                    })

    return {
        "models": models,
        "current_model": settings.LLM_MODEL,
        "total": len(models),
    }


class RecalculateScheduleRequest(BaseModel):
    school_start: str = Field(..., description="HH:MM format")
    school_end: str = Field(..., description="HH:MM format")
    period_minutes: int = Field(..., ge=20, le=90)
    short_break_minutes: int = Field(default=20, ge=5, le=30)
    lunch_minutes: int = Field(default=70, ge=30, le=120)
    assembly_minutes: int = Field(default=20, ge=10, le=40)
    periods_before_break: int = Field(default=4, ge=2, le=5)
    periods_before_lunch: int = Field(default=7, ge=5, le=8)


@router.post("/recalculate-bell-schedule")
def recalculate_bell_schedule(
    body: RecalculateScheduleRequest,
    user: User = admin_dep,
    db: Session = Depends(get_db),
):
    """
    Regenerate the bell slots table from new school timing parameters.
    This replaces all existing bell slots with a fresh calculation.
    """
    from datetime import time as dtime, timedelta, datetime as dt_cls

    try:
        start_parts = body.school_start.split(":")
        current_time = dtime(int(start_parts[0]), int(start_parts[1]))
    except (ValueError, IndexError):
        raise HTTPException(400, "Invalid school_start format. Use HH:MM.")

    db.execute(BellSlot.__table__.delete())

    def add_minutes(t: dtime, mins: int) -> dtime:
        d = dt_cls.combine(date.today(), t) + timedelta(minutes=mins)
        return d.time()

    from app.models.enums import BellPattern, PeriodKind
    slots = []
    seq = 1

    # Assembly
    assembly_end = add_minutes(current_time, body.assembly_minutes)
    slots.append(BellSlot(sequence=seq, kind=PeriodKind.ASSEMBLY, label="Assembly",
        period_number=None, start_time=current_time, end_time=assembly_end,
        ring_pattern=BellPattern.MELODY, rings=True))
    seq += 1
    current_time = assembly_end

    period_num = 1
    total_periods = 0
    end_parts = body.school_end.split(":")
    school_end_time = dtime(int(end_parts[0]), int(end_parts[1]))

    while current_time < school_end_time and total_periods < 12:
        period_end = add_minutes(current_time, body.period_minutes)
        if period_end > school_end_time:
            break
        slots.append(BellSlot(sequence=seq, kind=PeriodKind.LESSON, label=f"Period {period_num}",
            period_number=period_num, start_time=current_time, end_time=period_end,
            ring_pattern=BellPattern.SINGLE, rings=True))
        seq += 1
        current_time = period_end
        total_periods += 1
        period_num += 1

        if current_time >= school_end_time:
            break

        # Short break
        if total_periods == body.periods_before_break:
            break_end = add_minutes(current_time, body.short_break_minutes)
            slots.append(BellSlot(sequence=seq, kind=PeriodKind.SHORT_BREAK, label="Short Break",
                period_number=None, start_time=current_time, end_time=break_end,
                ring_pattern=BellPattern.DOUBLE, rings=True))
            seq += 1
            current_time = break_end

        # Lunch
        elif total_periods == body.periods_before_lunch:
            lunch_end = add_minutes(current_time, body.lunch_minutes)
            slots.append(BellSlot(sequence=seq, kind=PeriodKind.LUNCH, label="Lunch Break",
                period_number=None, start_time=current_time, end_time=lunch_end,
                ring_pattern=BellPattern.LONG, rings=True))
            seq += 1
            current_time = lunch_end

    # End of day
    slots.append(BellSlot(sequence=seq, kind=PeriodKind.END_OF_DAY, label="End of Day",
        period_number=None, start_time=current_time, end_time=current_time,
        ring_pattern=BellPattern.DOUBLE, rings=True))

    for s in slots:
        db.add(s)
    db.commit()

    # Update .env
    from pathlib import Path
    env_path = Path(settings.model_config.get("env_file", ".env"))
    if not env_path.exists():
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"
    if env_path.exists():
        existing = {}
        for line in env_path.read_text().splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                existing[k.strip()] = v.strip()
        existing["SCHOOL_START"] = body.school_start
        existing["SCHOOL_END"] = body.school_end
        existing["PERIOD_MINUTES"] = str(body.period_minutes)
        env_path.write_text("\n".join(f"{k}={v}" for k, v in existing.items()) + "\n")

    return {
        "ok": True,
        "message": f"Bell schedule regenerated: {total_periods} periods.",
        "total_periods": total_periods,
        "slots": [{"label": s.label, "start": s.start_time.strftime("%H:%M"), "end": s.end_time.strftime("%H:%M")} for s in slots],
    }


class ModifyBellRequest(BaseModel):
    slot_label: str = Field(..., description="Bell slot label (e.g. 'Short Break', 'Lunch Break')")
    new_duration_minutes: int = Field(..., ge=5, le=120)
    weekday: int | None = Field(None, ge=0, le=4, description="0=Mon..4=Fri. Default: today.")
    reason: str | None = None


@router.post("/modify-bell-time")
def modify_bell_time_api(
    body: ModifyBellRequest,
    user: User = admin_dep,
    db: Session = Depends(get_db),
):
    """
    Modify a bell slot duration (e.g., shorten break from 20 to 10 min).
    Cascades: all subsequent periods shift automatically.
    Takes effect immediately in the active bell queue and timetable.
    """
    from app.services.timetable_ops import modify_bell_time
    result = modify_bell_time(db, user, body.slot_label, body.new_duration_minutes, body.weekday, body.reason)

    # Rebuild bell scheduler if change was successful
    if result.get("success"):
        try:
            from app.services.bell_scheduler import rebuild_daily_schedule
            rebuild_daily_schedule()
        except Exception:
            pass

    return result


@router.post("/generate-week")
def generate_week_api(
    user: User = admin_dep,
    db: Session = Depends(get_db),
    force: bool = Query(False),
):
    """Regenerate the active week timetable from base. Use force=true to overwrite."""
    from app.services.week_generator import generate_active_week, generate_next_week
    r1 = generate_active_week(db, force=force)
    r2 = generate_next_week(db, force=force)
    return {"active_week": r1, "next_week": r2}


@router.post("/apply-model")
def apply_model_change(user: User = admin_dep):
    """
    Apply model/settings changes by restarting the llama-server.
    Reads the current LLM_MODEL from .env and restarts the server process.
    """
    import os
    import signal
    import subprocess
    from pathlib import Path

    # Find the model file
    model_dirs = [
        "/Volumes/macosTOHOE/Users/kingsamdekl/smartbell/models",
        str(Path.home() / "models"),
    ]

    # Re-read settings to get latest .env values
    env_path = Path(settings.model_config.get("env_file", ".env"))
    if not env_path.exists():
        env_path = Path(__file__).resolve().parent.parent.parent / ".env"

    model_filename = settings.LLM_MODEL
    # Check .env for updated value
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.strip().startswith("LLM_MODEL="):
                model_filename = line.split("=", 1)[1].strip()
                break

    # Find the model file path
    model_path = None
    for dir_path in model_dirs:
        candidate = os.path.join(dir_path, model_filename)
        if os.path.exists(candidate):
            model_path = candidate
            break
        # Try with .gguf extension
        if not model_filename.endswith(".gguf"):
            candidate = os.path.join(dir_path, model_filename + ".gguf")
            if os.path.exists(candidate):
                model_path = candidate
                break

    if not model_path:
        return {"ok": False, "message": f"Model file '{model_filename}' not found in model directories."}

    # Kill existing llama-server processes
    try:
        result = subprocess.run(["pkill", "-f", "llama-server"], capture_output=True, timeout=5)
    except Exception:
        pass

    # Read context size from env
    ctx_size = "8192"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.strip().startswith("CTX_SIZE="):
                ctx_size = line.split("=", 1)[1].strip()
                break

    # Find llama-server binary
    llama_paths = [
        "/Volumes/macosTOHOE/Users/kingsamdekl/smartbell/llama.cpp/build/bin/llama-server",
    ]
    llama_bin = None
    for p in llama_paths:
        if os.path.exists(p):
            llama_bin = p
            break

    if not llama_bin:
        return {"ok": False, "message": "llama-server binary not found."}

    # Start new llama-server in background
    try:
        subprocess.Popen(
            [llama_bin, "--host", "0.0.0.0", "--port", "11434", "-m", model_path, "-c", ctx_size, "-t", "4"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        return {"ok": False, "message": f"Failed to start llama-server: {str(e)}"}

    return {
        "ok": True,
        "message": f"LLM server restarting with model: {os.path.basename(model_path)} (ctx={ctx_size}). Wait 10-20 seconds for it to load.",
        "model": os.path.basename(model_path),
        "context_size": ctx_size,
    }
