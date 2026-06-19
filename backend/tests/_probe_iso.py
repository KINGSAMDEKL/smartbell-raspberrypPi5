"""Throwaway probe: seed once -> sqlite binary backup clone per example."""
from __future__ import annotations

import io
import time as _time
from contextlib import contextmanager, redirect_stdout
from datetime import date, timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
import app.db.session as db_session
import app.seed as seed_module
from app.models.db_models import ActiveWeekTimetable, User
from app.models.enums import PeriodStatus
from app.services.timetable_ops import cancel_period, _get_week_start
from app.services.week_generator import generate_active_week


def _raw_sqlite(engine):
    raw = engine.raw_connection()
    return raw


def build_template():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    TS = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                      expire_on_commit=False, class_=Session)
    db_session.engine = engine
    db_session.SessionLocal = TS
    seed_module.engine = engine
    seed_module.session_scope = lambda: TS()
    Base.metadata.create_all(engine)
    with redirect_stdout(io.StringIO()):
        seed_module.seed()
        with TS() as s:
            generate_active_week(s, force=True)
            s.commit()
    return engine


@contextmanager
def cloned_db(template_engine):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    # binary-copy the seeded template into the fresh in-memory db
    src_raw = template_engine.raw_connection()
    dst_raw = engine.raw_connection()
    try:
        src_raw.driver_connection.backup(dst_raw.driver_connection)
    finally:
        src_raw.close()
        dst_raw.close()
    TS = sessionmaker(bind=engine, autoflush=False, autocommit=False,
                      expire_on_commit=False, class_=Session)
    s = TS()
    try:
        yield s
    finally:
        s.close()
        engine.dispose()


def count_cancelled(s, week_start, weekday):
    return len(s.scalars(select(ActiveWeekTimetable).where(
        ActiveWeekTimetable.week_start_date == week_start,
        ActiveWeekTimetable.weekday == weekday,
        ActiveWeekTimetable.status == PeriodStatus.CANCELLED,
    )).all())


def main():
    t_seed = _time.time()
    template = build_template()
    print(f"seed once: {_time.time()-t_seed:.2f}s")
    ws = _get_week_start(date.today())
    td = ws if ws != date.today() else ws + timedelta(days=1)
    wd = td.weekday()
    t0 = _time.time()
    N = 50
    for i in range(N):
        with cloned_db(template) as s:
            academic = s.scalar(select(User).where(User.username == "academic"))
            before = count_cancelled(s, ws, wd)
            res = cancel_period(s, academic, "Form 1A", None, 1, target_date=td)
            after = count_cancelled(s, ws, wd)
            assert before == 0 and after == 1, (i, before, after)
    dt = _time.time() - t0
    print(f"{N} clones in {dt:.2f}s -> {dt/N*1000:.1f} ms/example")
    print("ISOLATION OK")


if __name__ == "__main__":
    main()
