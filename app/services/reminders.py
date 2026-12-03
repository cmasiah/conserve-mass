"""Weekly reminders, sent in your local waking hours (time zone and hours are set on the
Notifications page and kept in the database)."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import get_settings
from app.services import prefs
from app.services.notifier import enqueue

TUESDAY = 1


def local_now(tz: str, now: datetime) -> datetime | None:
    try:
        return now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz))
    except Exception:  # noqa: BLE001 — empty or unknown zone: stay quiet rather than guess
        return None


def free_skillpoints(db: Session, now: datetime) -> bool:
    """Once each Tuesday, between the waking hours; later in the day still counts if the app was down."""
    tz, start, end = prefs.reminder_clock(db)
    here = local_now(tz, now) if tz else None
    if here is None or here.weekday() != TUESDAY or not (start <= here.hour <= end):
        return False
    year, week, _ = here.isocalendar()
    return enqueue(db, ref=f"sp_free:{year}-W{week}", kind="sp_free",
                   title="🎓 Free skillpoints in the New Eden Store",
                   body="This week's free 15,000 skill points are up. Claim them in the New Eden Store before the week is out.",
                   url=None, line="Free skillpoints: claim them in the New Eden Store")
