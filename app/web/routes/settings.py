"""Notification preferences page."""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.db import get_db
from app.security import require_csrf, require_user
from app.services import prefs
from app.web.templating import flash, render

router = APIRouter(prefix="/settings", dependencies=[Depends(require_user)])


@router.get("/notifications")
def notifications_moved():
    """Notifications live on the Discord page now."""
    return RedirectResponse("/discord/notifications", status_code=303)


def notifications(request: Request, db: Session = Depends(get_db, scope="function")):
    from sqlalchemy import func, select

    from app.models import Notification
    from app.services.notifier import group_for_display
    notes = db.scalars(select(Notification).order_by(
        func.coalesce(Notification.sent_at, Notification.created_at).desc()).limit(60)).all()
    return render(request, "settings_notifications.html", notes=group_for_display(notes)[:20],
                  dc_page="notifications", **prefs.snapshot(db))


@router.post("/notifications")
async def save_notifications(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, form.get("csrf"))
    # The write runs on a worker thread so a busy database can't stall the event loop.
    await run_in_threadpool(prefs.save, db, {k: str(v) for k, v in form.items()})
    flash(request, "Notification preferences saved.")
    return RedirectResponse("/discord/notifications", status_code=303)


@router.post("/notifications/tz")
async def remember_timezone(request: Request, db: Session = Depends(get_db, scope="function")):
    """Saves this browser's time zone the first time, if none is saved (used by weekly reminders)."""
    form = await request.form()
    require_csrf(request, form.get("csrf"))
    if not prefs.reminder_clock(db)[0]:
        await run_in_threadpool(prefs.set_timezone, db, str(form.get("tz", "")))
    return {"ok": True}
