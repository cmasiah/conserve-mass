"""The old way bulk contracts were put into jobs (one issuer, a 2-hour window). The app now
groups them with hauls.group_new; several tests still build their jobs this way."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkJob, Contract
from app.services.bulk import GROUP_WINDOW, OPEN_JOB, update_status


def assign_jobs(db: Session, contracts: list[Contract]) -> list[tuple[BulkJob, bool]]:
    """Put each bulk contract without a job into one: an open job from the same issuer
    whose contracts were issued within GROUP_WINDOW, else a new job.
    Returns [(job, is_new_job)] for jobs that got contracts."""
    touched: dict[int, tuple[BulkJob, bool]] = {}
    for c in sorted(contracts, key=lambda c: c.date_issued):
        if c.job_id or not c.is_bulk:
            continue
        job = db.scalar(select(BulkJob).where(
            BulkJob.issuer_id == c.issuer_id, BulkJob.corporation_id == c.corporation_id,
            BulkJob.status.in_(OPEN_JOB),
            BulkJob.first_issued_at <= c.date_issued + GROUP_WINDOW,
            BulkJob.last_issued_at >= c.date_issued - GROUP_WINDOW,
        ).order_by(BulkJob.last_issued_at.desc()))
        new = job is None
        if new:
            from app.services.hauls import new_code
            job = BulkJob(issuer_id=c.issuer_id, corporation_id=c.corporation_id,
                          first_issued_at=c.date_issued, last_issued_at=c.date_issued,
                          status="new", created_at=utcnow(), code=new_code(db))
            db.add(job)
            db.flush()
        job.first_issued_at = min(job.first_issued_at, c.date_issued)
        job.last_issued_at = max(job.last_issued_at, c.date_issued)
        c.job_id = job.id
        prev = touched.get(job.id)
        touched[job.id] = (job, new or (prev[1] if prev else False))
    db.flush()
    for job, _new in touched.values():
        db.refresh(job)
        update_status(job)
    return list(touched.values())
