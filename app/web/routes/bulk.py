"""Hauling Contracts › Bulk jobs: item-exchange haul contracts, grouped per requester."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request

from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import BulkJob
from app.models.couriers import JOB_STATUSES
from app.security import require_csrf, require_user
from app.services import bulk as svc
from app.web.templating import flash

router = APIRouter(dependencies=[Depends(require_user)])

VIEWS = {"open": ("new", "accepted", "hauling"), "done": ("delivered", "closed"), "all": None}


def open_job_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(BulkJob).where(
        BulkJob.status.in_(svc.OPEN_JOB))) or 0


def new_job_count(db: Session) -> int:
    """Jobs with nothing accepted yet: they need you to accept contracts in game."""
    return db.scalar(select(func.count()).select_from(BulkJob).where(
        BulkJob.status == "new")) or 0


def waiting_job_count(db: Session) -> int:
    """Open jobs that still have contracts for you to accept (new or partly accepted)."""
    return sum(1 for j in db.scalars(select(BulkJob).where(BulkJob.status.in_(svc.OPEN_JOB)))
               if j.waiting)


def _isk(text: str) -> float | None:
    """'1.8b', '250m', '12,500,000' -> ISK; blank -> None."""
    t = (text or "").strip().lower().replace(",", "").replace(" ", "").replace("isk", "")
    if not t:
        return None
    mult = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}.get(t[-1], 1)
    try:
        return float(t[:-1] if mult != 1 else t) * mult
    except ValueError:
        return None


@router.post("/contracts/bulk/requesters")
def bulk_requesters(request: Request, csrf: str = Form(""), names: str = Form(""),
                    db: Session = Depends(get_db)):
    """Who may hand the corp bulk jobs. Jobs from anyone else are dropped on the next
    contract sync (a minute or so), with their earnings and collateral."""
    require_csrf(request, csrf)
    svc.save_requesters(db, names)
    db.commit()
    flash(request, "Bulk requesters saved. Jobs update on the next contract sync (about a minute).")
    return RedirectResponse("/contracts/bulk", status_code=303)


@router.post("/contracts/bulk/{job_id}")
def bulk_update(request: Request, job_id: int, csrf: str = Form(""), status: str = Form(""),
                dest: str = Form(""), agreed: str = Form(""), collateral: str = Form(""),
                title: str = Form(""), notes: str = Form(""), return_id: str = Form(""),
                db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    if status in JOB_STATUSES and status != job.status:
        job.status = status
        if status == "delivered" and not job.delivered_at:
            job.delivered_at = utcnow()
    if dest == "auto":
        job.dest_override = False
        svc.choose_destination(db, job)
    elif dest.isdigit():
        job.dest_system_id, job.dest_override = int(dest), True
    job.agreed_reward_isk = _isk(agreed)
    job.return_collateral_isk = _isk(collateral)
    job.title = title.strip()[:128] or None
    job.notes = notes.strip() or None
    db.commit()
    flash(request, "Job saved.")
    return RedirectResponse(f"/contracts/bulk/{job_id}", status_code=303)
