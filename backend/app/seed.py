"""
Seed the database with an imaginary but realistic Tanzanian O-level school:
            KINGSAM SECONDARY SCHOOL

Grounded in real Tanzania O-level rules:
  * Forms 1-4, streams A/B/C  (12 classes)
  * 40-minute periods, English medium
  * NECTA/TIE core subjects
  * Assembly 07:30, short break, lunch, 9 teaching periods
  * Staff across all 5 roles, each with a title (Mr/Mrs/Dr/...) and a
    default password so an admin-created account can log in immediately.

Run:
    python -m app.seed          # create if empty
    python -m app.seed --reset  # drop & recreate everything
"""
from __future__ import annotations

import sys
from datetime import time

from sqlalchemy import select

from app.core.security import hash_password
from app.db.base import Base
from app.db.session import engine, session_scope
from app.models.db_models import (
    BellSlot,
    Room,
    SchoolClass,
    Subject,
    TeachingAssignment,
    TimetableEntry,
    TimetableVersion,
    User,
    UserSettings,
)
from app.models.enums import BellPattern, PeriodKind, Role

DEFAULT_PASSWORD = "smartbell123"   # admins should change on first login

# ── Tanzania O-level core + common subjects (TIE/NECTA) ─────────
SUBJECTS = [
    ("Basic Mathematics", "MATH", True),
    ("English Language", "ENG", True),
    ("Kiswahili", "KIS", True),
    ("Physics", "PHY", True),
    ("Chemistry", "CHEM", True),
    ("Biology", "BIO", True),
    ("Geography", "GEO", True),
    ("History", "HIST", True),
    ("Civics", "CIV", True),
    ("Book Keeping", "BK", False),
    ("Commerce", "COMM", False),
    ("Computer Studies", "ICT", False),
    # Special/Non-academic entries (used to fill timetable slots)
    ("Religion", "REL", False),
    ("Self Study", "SELF", False),
    ("General Cleaning", "CLEAN", False),
    ("Sports & Games", "SPORT", False),
]

# Periods per week per subject (Tanzania TIE guidelines)
SUBJECT_PERIODS = {
    "MATH": 6,   # Basic Mathematics: 6 periods/week (incl. 1 double)
    "ENG": 5,    # English Language: 5 periods/week (incl. 1 double for essay)
    "KIS": 5,    # Kiswahili: 5 periods/week (incl. 1 double)
    "PHY": 4,    # Physics: 4 periods/week (incl. 1 double for practical)
    "CHEM": 4,   # Chemistry: 4 periods/week (incl. 1 double for practical)
    "BIO": 4,    # Biology: 4 periods/week (incl. 1 double for practical)
    "GEO": 4,    # Geography: 4 periods/week
    "HIST": 3,   # History: 3 periods/week
    "CIV": 3,    # Civics: 3 periods/week
    "BK": 3,     # Book Keeping: 3 periods/week
    "COMM": 3,   # Commerce: 3 periods/week
    "ICT": 3,    # Computer Studies: 3 periods/week
}

# Maximum teaching load per teacher (Tanzania MoEST guideline)
MAX_TEACHER_PERIODS_PER_WEEK = 28  # recommended 24, max 28
MAX_TEACHER_PERIODS_PER_DAY = 6

# ── The fixed public bell skeleton (school-wide clock) ──────────
# Based on Tanzania standard: Assembly 07:30, periods start 08:00, 40min each
# Break after 4 periods, Lunch after 7 periods, school ends ~15:20
# (sequence, kind, label, period_number, start, end, pattern, rings)
BELL_SKELETON = [
    (1,  PeriodKind.ASSEMBLY,    "Assembly",      None, time(7, 30), time(8, 0),   BellPattern.MELODY,     True),
    (2,  PeriodKind.LESSON,      "Period 1",      1,    time(8, 0),  time(8, 40),  BellPattern.SINGLE,     True),
    (3,  PeriodKind.LESSON,      "Period 2",      2,    time(8, 40), time(9, 20),  BellPattern.SINGLE,     True),
    (4,  PeriodKind.LESSON,      "Period 3",      3,    time(9, 20), time(10, 0),  BellPattern.SINGLE,     True),
    (5,  PeriodKind.LESSON,      "Period 4",      4,    time(10, 0), time(10, 40), BellPattern.SINGLE,     True),
    (6,  PeriodKind.SHORT_BREAK, "Short Break",   None, time(10, 40), time(11, 0), BellPattern.DOUBLE,     True),
    (7,  PeriodKind.LESSON,      "Period 5",      5,    time(11, 0), time(11, 40), BellPattern.SINGLE,     True),
    (8,  PeriodKind.LESSON,      "Period 6",      6,    time(11, 40), time(12, 20), BellPattern.SINGLE,    True),
    (9,  PeriodKind.LESSON,      "Period 7",      7,    time(12, 20), time(13, 0), BellPattern.SINGLE,     True),
    (10, PeriodKind.LUNCH,       "Lunch Break",   None, time(13, 0), time(14, 0),  BellPattern.LONG,       True),
    (11, PeriodKind.LESSON,      "Period 8",      8,    time(14, 0), time(14, 40), BellPattern.SINGLE,     True),
    (12, PeriodKind.LESSON,      "Period 9",      9,    time(14, 40), time(15, 20), BellPattern.SINGLE,    True),
    (13, PeriodKind.END_OF_DAY,  "End of Day",    None, time(15, 20), time(15, 20), BellPattern.DOUBLE,    True),
]

# ── Staff: (username, title, full_name, role, subject_codes) ────
# Tanzania rule: Teachers are trained in 2 subjects.
# A school with 12 classes needs ~20-25 teachers to avoid overload.
STAFF = [
    # System / leadership
    ("admin",     "Mr",  "Samuel Kingsam",   Role.SYSTEM_ADMIN,    []),
    ("headmaster","Dr",  "Grace Mwakalinga", Role.HEAD_MASTER,     ["CIV"]),
    ("academic",  "Mr",  "Joseph Mahenge",   Role.ACADEMIC_MASTER, ["MATH"]),
    # Teachers (each has 2 specialization subjects)
    ("mussa",     "Mr",  "Mussa Ally",       Role.TEACHER,         ["MATH", "PHY"]),
    ("neema",     "Mrs", "Neema Shirima",    Role.CLASS_TEACHER,   ["ENG", "KIS"]),
    ("baraka",    "Mr",  "Baraka Mushi",     Role.TEACHER,         ["CHEM", "BIO"]),
    ("amina",     "Ms",  "Amina Juma",       Role.TEACHER,         ["GEO", "HIST"]),
    ("daniel",    "Mr",  "Daniel Komba",     Role.CLASS_TEACHER,   ["BIO", "CHEM"]),
    ("rehema",    "Mrs", "Rehema Mallya",    Role.TEACHER,         ["KIS", "CIV"]),
    ("frank",     "Mr",  "Frank Nyerere",    Role.TEACHER,         ["ICT", "MATH"]),
    ("judith",    "Ms",  "Judith Massawe",   Role.TEACHER,         ["COMM", "BK"]),
    ("emmanuel",  "Mr",  "Emmanuel Lyimo",   Role.TEACHER,         ["PHY", "MATH"]),
    ("happiness", "Mrs", "Happiness Mtui",   Role.TEACHER,         ["ENG", "HIST"]),
    # Additional teachers to prevent overload (realistic for 12-class school)
    ("zawadi",    "Ms",  "Zawadi Msangi",    Role.TEACHER,         ["GEO", "CIV"]),
    ("juma",      "Mr",  "Juma Mwenda",      Role.TEACHER,         ["PHY", "MATH"]),
    ("anna",      "Mrs", "Anna Kapinga",     Role.CLASS_TEACHER,   ["ENG", "KIS"]),
    ("peter",     "Mr",  "Peter Mwakyusa",   Role.TEACHER,         ["CHEM", "BIO"]),
    ("salma",     "Ms",  "Salma Hassan",     Role.TEACHER,         ["HIST", "GEO"]),
    ("john",      "Mr",  "John Mchome",      Role.TEACHER,         ["MATH", "ICT"]),
    ("grace",     "Mrs", "Grace Mlay",       Role.TEACHER,         ["BIO", "CHEM"]),
]


def reset_database() -> None:
    print("Dropping all tables...")
    Base.metadata.drop_all(engine)
    print("Creating all tables...")
    Base.metadata.create_all(engine)


def seed() -> None:
    Base.metadata.create_all(engine)
    db = session_scope()
    try:
        if db.scalar(select(User).limit(1)):
            print("Database already seeded. Use --reset to rebuild.")
            return

        # ── Subjects ─────────────────────────────────────────────
        subjects: dict[str, Subject] = {}
        for name, code, core in SUBJECTS:
            s = Subject(name=name, code=code, is_core=core)
            db.add(s)
            subjects[code] = s
        db.flush()

        # ── Rooms (one per class + 3 labs) ───────────────────────
        rooms: list[Room] = []
        for i in range(1, 13):
            r = Room(name=f"Room {i}", is_lab=False, capacity=45)
            rooms.append(r)
            db.add(r)
        for lab in ("Physics Lab", "Chemistry Lab", "Biology Lab"):
            db.add(Room(name=lab, is_lab=True, capacity=40))
        db.flush()

        # ── Bell skeleton ────────────────────────────────────────
        for seq, kind, label, pnum, start, end, pattern, rings in BELL_SKELETON:
            db.add(BellSlot(
                sequence=seq, kind=kind, label=label, period_number=pnum,
                start_time=start, end_time=end, ring_pattern=pattern, rings=rings,
            ))
        db.flush()

        # ── Staff / users ────────────────────────────────────────
        users: dict[str, User] = {}
        for username, title, full_name, role, _subj in STAFF:
            u = User(
                username=username,
                email=f"{username}@kingsam.ac.tz",
                password_hash=hash_password(DEFAULT_PASSWORD),
                title=title,
                full_name=full_name,
                role=role,
            )
            u.settings = UserSettings(theme="dark")
            db.add(u)
            users[username] = u
        db.flush()

        # ── Classes (Form 1-4, streams A/B/C) ───────────────────
        classes: list[SchoolClass] = []
        room_iter = iter(rooms)
        class_teacher_pool = [u for u in users.values()
                              if u.role in (Role.CLASS_TEACHER, Role.TEACHER)]
        ct_idx = 0
        for form in range(1, 5):
            for stream in ("A", "B", "C"):
                room = next(room_iter, None)
                ct = class_teacher_pool[ct_idx % len(class_teacher_pool)]
                ct_idx += 1
                c = SchoolClass(
                    form_level=form,
                    stream=stream,
                    name=f"Form {form}{stream}",
                    room_id=room.id if room else None,
                    class_teacher_id=ct.id,
                )
                classes.append(c)
                db.add(c)
        db.flush()

        # ── Teaching assignments ─────────────────────────────────
        # Map each subject to the teachers qualified for it.
        subj_teachers: dict[str, list[User]] = {code: [] for code in subjects}
        for username, _t, _f, _r, codes in STAFF:
            for code in codes:
                subj_teachers[code].append(users[username])

        # Assign: every class gets every CORE subject; rotate teachers.
        core_codes = [c for c, _n in [(s.code, s.name) for s in subjects.values()]
                      if subjects[c].is_core]
        # deterministic core list
        core_codes = [code for code, (_n, _c, core) in
                      zip([x[1] for x in SUBJECTS], SUBJECTS) if core]

        rotation: dict[str, int] = {code: 0 for code in subjects}
        for c in classes:
            for code in core_codes:
                pool = subj_teachers.get(code) or []
                if not pool:
                    continue
                teacher = pool[rotation[code] % len(pool)]
                rotation[code] += 1
                exists = db.scalar(
                    select(TeachingAssignment).where(
                        TeachingAssignment.teacher_id == teacher.id,
                        TeachingAssignment.subject_id == subjects[code].id,
                        TeachingAssignment.class_id == c.id,
                    )
                )
                if not exists:
                    db.add(TeachingAssignment(
                        teacher_id=teacher.id,
                        subject_id=subjects[code].id,
                        class_id=c.id,
                    ))
        db.flush()

        # ── Base timetable (version 1) ───────────────────────────
        version = TimetableVersion(
            version=1, label="Term 1 2026", is_active=True,
            created_by=users["academic"].id,
            notes="Auto-generated base timetable for KINGSAM SECONDARY SCHOOL.",
        )
        db.add(version)

        _build_base_timetable(db, classes, subjects, subj_teachers, core_codes)

        db.commit()
        _print_summary(db)
    finally:
        db.close()


def _build_base_timetable(db, classes, subjects, subj_teachers, core_codes) -> None:
    """
    Generate a conflict-aware weekly timetable following Tanzania MoEST/TIE rules:
    - Mon-Thu: 9 periods, Fri: 6 periods (P5=Cleaning, P6=Sports)
    - Wednesday Period 4: Religion (all classes)
    - Double periods for PHY/CHEM/BIO/MATH/ENG (1 per week minimum)
    - Form 4 gets more Self Study (NECTA revision)
    - All unfilled slots = Self Study (no blanks)
    - No teacher double-booking, max 6/day
    """
    import random

    assignment_map = {}
    for a in db.scalars(select(TeachingAssignment)).all():
        assignment_map[(a.class_id, a.subject_id)] = a.teacher_id

    teacher_busy = set()
    teacher_daily_count = {}

    DOUBLE_REQUIRED = {"PHY", "CHEM", "BIO", "MATH", "ENG"}

    rel_subj = subjects.get("REL")
    self_subj = subjects.get("SELF")
    clean_subj = subjects.get("CLEAN")
    sport_subj = subjects.get("SPORT")

    for c in classes:
        is_form4 = c.form_level == 4
        random.seed(c.id * 17 + 3)

        # Fixed slots: Wed P4 = Religion, Fri P5 = Cleaning, Fri P6 = Sports
        if rel_subj:
            db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=2,
                period_number=4, subject_id=rel_subj.id, teacher_id=None, room_id=c.room_id))
        if clean_subj:
            db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=4,
                period_number=5, subject_id=clean_subj.id, teacher_id=None, room_id=c.room_id))
        if sport_subj:
            db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=4,
                period_number=6, subject_id=sport_subj.id, teacher_id=None, room_id=c.room_id))

        # Subject pool
        subject_pool = []
        for code in core_codes:
            periods = SUBJECT_PERIODS.get(code, 3)
            if is_form4:
                periods = max(2, periods - 1)
            subject_pool.extend([code] * periods)
        random.shuffle(subject_pool)

        # Available slots
        SLOTS = []
        for wd in range(5):
            max_p = 4 if wd == 4 else 9
            for p in range(1, max_p + 1):
                if wd == 2 and p == 4:
                    continue
                SLOTS.append((wd, p))

        subject_day_count = {}
        filled_slots = set()

        # Place double periods first
        for code in DOUBLE_REQUIRED:
            if code not in subject_pool:
                continue
            subj = subjects.get(code)
            if not subj:
                continue
            teacher_id = assignment_map.get((c.id, subj.id))
            if teacher_id is None:
                continue
            placed_double = False
            for wd in range(4):  # No doubles on Friday
                for p in range(1, 9):
                    if (wd, p) not in SLOTS or (wd, p+1) not in SLOTS:
                        continue
                    if (wd, p) in filled_slots or (wd, p+1) in filled_slots:
                        continue
                    if (teacher_id, wd, p) in teacher_busy or (teacher_id, wd, p+1) in teacher_busy:
                        continue
                    if teacher_daily_count.get((teacher_id, wd), 0) >= MAX_TEACHER_PERIODS_PER_DAY - 1:
                        continue
                    # Place double
                    for pp in (p, p+1):
                        teacher_busy.add((teacher_id, wd, pp))
                        db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=wd,
                            period_number=pp, subject_id=subj.id, teacher_id=teacher_id, room_id=c.room_id))
                        filled_slots.add((wd, pp))
                    teacher_daily_count[(teacher_id, wd)] = teacher_daily_count.get((teacher_id, wd), 0) + 2
                    subject_day_count[(code, wd)] = subject_day_count.get((code, wd), 0) + 2
                    if code in subject_pool: subject_pool.remove(code)
                    if code in subject_pool: subject_pool.remove(code)
                    placed_double = True
                    break
                if placed_double:
                    break

        # Fill remaining with single periods
        random.shuffle(subject_pool)
        remaining_slots = [(wd, p) for wd, p in SLOTS if (wd, p) not in filled_slots]
        remaining_slots.sort()

        for wd, p in remaining_slots:
            placed = False
            for i in range(len(subject_pool)):
                code = subject_pool[i]
                subj = subjects.get(code)
                if not subj:
                    continue
                teacher_id = assignment_map.get((c.id, subj.id))
                if teacher_id is None:
                    continue
                if (teacher_id, wd, p) in teacher_busy:
                    continue
                if teacher_daily_count.get((teacher_id, wd), 0) >= MAX_TEACHER_PERIODS_PER_DAY:
                    continue
                if subject_day_count.get((code, wd), 0) >= 2:
                    continue
                # Place
                teacher_busy.add((teacher_id, wd, p))
                teacher_daily_count[(teacher_id, wd)] = teacher_daily_count.get((teacher_id, wd), 0) + 1
                subject_day_count[(code, wd)] = subject_day_count.get((code, wd), 0) + 1
                db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=wd,
                    period_number=p, subject_id=subj.id, teacher_id=teacher_id, room_id=c.room_id))
                subject_pool.pop(i)
                filled_slots.add((wd, p))
                placed = True
                break

            if not placed and self_subj:
                # Fill with Self Study
                db.add(TimetableEntry(version=1, is_active=True, class_id=c.id, weekday=wd,
                    period_number=p, subject_id=self_subj.id, teacher_id=None, room_id=c.room_id))
                filled_slots.add((wd, p))



def _print_summary(db) -> None:
    from app.models.db_models import SchoolClass as SC

    n_users = db.scalar(select(User).with_only_columns(User.id).order_by(None)) and \
        len(db.scalars(select(User)).all())
    print("\n" + "=" * 56)
    print("  KINGSAM SECONDARY SCHOOL — seed complete")
    print("=" * 56)
    print(f"  Users:        {len(db.scalars(select(User)).all())}")
    print(f"  Classes:      {len(db.scalars(select(SC)).all())}")
    print(f"  Subjects:     {len(db.scalars(select(Subject)).all())}")
    print(f"  Bell slots:   {len(db.scalars(select(BellSlot)).all())}")
    print(f"  Assignments:  {len(db.scalars(select(TeachingAssignment)).all())}")
    print(f"  Timetable:    {len(db.scalars(select(TimetableEntry)).all())} entries")
    print("-" * 56)
    print("  Login accounts (password: %s):" % DEFAULT_PASSWORD)
    for u in db.scalars(select(User)).all():
        print(f"    {u.username:<11} {u.role.value:<16} {u.display_name}")
    print("=" * 56 + "\n")


if __name__ == "__main__":
    if "--reset" in sys.argv:
        reset_database()
    seed()
