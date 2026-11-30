"""Hauls: couriers and bulk jobs on one page; a bulk job's overview, ledger and intake
tools (hauls redesign, phase 1)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import BulkJob, Contract, Customer, MapSystem
from app.models.couriers import OPEN_STATUSES
from app.security import require_csrf, require_user
from app.services import bulk, hauls
from app.services.corps import home_corp
from app.web.templating import flash, render

router = APIRouter(dependencies=[Depends(require_user)])

VIEWS = ("active", "done", "all", "inbox")
KINDS = ("all", "courier", "bulk")


def _corp_id(db: Session) -> int | None:
    corp = home_corp(db)
    return corp.corporation_id if corp else None


def _back(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _isk(text: str) -> float | None:
    from app.web.routes.bulk import _isk as parse
    return parse(text)


@router.get("/contracts")
def hauls_page(request: Request, view: str = "active", kind: str = "all", q: str = "",
               db: Session = Depends(get_db)):
    view = view if view in VIEWS else "active"
    kind = kind if kind in KINDS else "all"
    corp_id, allowed = _corp_id(db), bulk._allowed(db)
    rows: list[dict] = []
    if view != "inbox" and kind in ("all", "courier"):
        stmt = select(Contract).where(Contract.type == "courier").order_by(Contract.date_issued.desc())
        if view == "active":
            stmt = stmt.where(Contract.status.in_(OPEN_STATUSES))
        elif view == "done":
            stmt = stmt.where(Contract.status.not_in(OPEN_STATUSES))
        if q:
            stmt = stmt.join(Customer).where(Customer.name.ilike(f"%{q}%"))
        for c in db.scalars(stmt.limit(300)).unique():
            key, label = hauls.courier_stage(c)
            rows.append({"kind": "courier", "c": c, "stage": key, "label": label, "at": c.date_issued})
    if view != "inbox" and kind in ("all", "bulk"):
        stmt = select(BulkJob).order_by(BulkJob.last_issued_at.desc())
        if view == "active":
            stmt = stmt.where(BulkJob.status.in_(hauls.OPEN))
        elif view == "done":
            stmt = stmt.where(BulkJob.status.not_in(hauls.OPEN))
        for j in db.scalars(stmt.limit(200)):
            if q and q.casefold() not in (j.requester + " " + (j.title or "")).casefold():
                continue
            s = hauls.summary(db, j)
            rows.append({"kind": "bulk", "j": j, "s": s, "stage": s["stage"],
                         "label": hauls.STAGES[s["stage"]], "at": j.last_issued_at})
    rows.sort(key=lambda r: r["at"], reverse=True)
    box = hauls.inbox(db, corp_id, allowed)
    jobs_open = db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN))
                          .order_by(BulkJob.last_issued_at.desc())).all() if view == "inbox" else []
    return render(request, "hauls.html", rows=rows, view=view, kind=kind, q=q, now=utcnow(),
                  inbox=box, jobs_open=jobs_open, requesters=bulk.requesters(db))


@router.get("/contracts/bulk")
def bulk_list_redirect():
    return _back("/contracts?kind=bulk")


@router.get("/contracts/bulk/{job_id}")
def job_page(request: Request, job_id: int, db: Session = Depends(get_db)):
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    others = db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN), BulkJob.id != job.id)
                        .order_by(BulkJob.last_issued_at.desc())).all()
    ledger = hauls.ledger(db, job)
    return render(request, "hauls_job.html", job=job, s=hauls.summary(db, job),
                  pickups=hauls.pickups(db, job), ledger=ledger, others=others,
                  hubs=bulk.hub_systems(db), now=utcnow(), STAGES=hauls.STAGES,
                  suggestions=hauls.suggestions(db, job), multi=hauls.multi_code(db, job),
                  extras=[ln for ln in ledger if ln["extra"]],
                  short=[ln for ln in ledger if ln["received"] and ln["returned"] < ln["received"]],
                  RETURN_FAILED=hauls.RETURN_FAILED)


def _job(db: Session, job_id: int) -> BulkJob:
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    return job


def _contract(db: Session, cid: int) -> Contract:
    c = db.get(Contract, cid)
    if c is None or c.type != "item_exchange":
        raise HTTPException(404)
    return c


@router.post("/hauls/{job_id}/edit")
def job_edit(request: Request, job_id: int, csrf: str = Form(""), title: str = Form(""),
             dest: str = Form(""), price_type: str = Form(""), agreed: str = Form(""),
             notes: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    job.title = title.strip()[:128] or None
    if dest.isdigit() and db.get(MapSystem, int(dest)):
        if job.dest_system_id != int(dest):
            job.dest_system_id, job.dest_override = int(dest), True
    job.price_type = price_type if price_type in ("quote", "upfront") else None
    job.agreed_reward_isk = _isk(agreed) if agreed.strip() else None
    job.notes = notes.strip() or None
    db.commit()
    flash(request, "Job saved.")
    return _back(f"/contracts/bulk/{job.id}")


@router.post("/hauls/{job_id}/pickup")
def job_pickup(request: Request, job_id: int, csrf: str = Form(""), location_id: int = Form(...),
               on: int = Form(1), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.set_cleared(db, job, location_id, bool(on))
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#pickups")


@router.post("/hauls/{job_id}/merge")
def job_merge(request: Request, job_id: int, csrf: str = Form(""), into: int = Form(...),
              db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    src, dest = _job(db, job_id), _job(db, into)
    if src.id == dest.id:
        return _back(f"/contracts/bulk/{src.id}")
    hauls.merge_jobs(db, src, dest)
    db.commit()
    flash(request, f"Merged into {dest.title or dest.requester} ({dest.code}).")
    return _back(f"/contracts/bulk/{dest.id}")


@router.post("/hauls/{job_id}/close")
def job_close(request: Request, job_id: int, csrf: str = Form(""), reopen: int = Form(0),
              note: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    if reopen:
        job.status = "accepted"
        bulk.update_status(job)
        flash(request, "Job reopened.")
    else:
        job.status = "closed"
        if note.strip():
            job.notes = "\n".join(x for x in (job.notes, f"Closed: {note.strip()}") if x)
        flash(request, "Job closed.")
    db.commit()
    return _back(f"/contracts/bulk/{job.id}")


@router.post("/hauls/contract/{cid}/move")
def contract_move(request: Request, cid: int, csrf: str = Form(""), target: str = Form(""),
                  db: Session = Depends(get_db)):
    """Move a contract to another job, or split it off into a new job ("new")."""
    require_csrf(request, csrf)
    c = _contract(db, cid)
    dest = _job(db, int(target)) if target.isdigit() else None
    if dest is None and target != "new":
        raise HTTPException(400)
    job = hauls.move_contract(db, c, dest)
    db.commit()
    flash(request, f"Contract moved to {job.title or job.requester} ({job.code}).")
    return _back(f"/contracts/bulk/{job.id}")


@router.post("/hauls/contract/{cid}/not-haul")
def contract_not_haul(request: Request, cid: int, csrf: str = Form(""), back: str = Form(""),
                      db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    c = _contract(db, cid)
    old = c.job_id
    hauls.mark_not_haul(db, c)
    db.commit()
    flash(request, "Marked not a haul: it won't be grouped again.")
    if back == "inbox":
        return _back("/contracts?view=inbox")
    return _back(f"/contracts/bulk/{old}" if old and db.get(BulkJob, old) else "/contracts?kind=bulk")


@router.post("/hauls/contract/{cid}/take")
def contract_take(request: Request, cid: int, csrf: str = Form(""), target: str = Form("new"),
                  db: Session = Depends(get_db)):
    """From the inbox into a job (or a new one)."""
    require_csrf(request, csrf)
    c = _contract(db, cid)
    dest = _job(db, int(target)) if target.isdigit() else None
    job = hauls.take_in(db, c, dest)
    db.commit()
    flash(request, f"Added to {job.title or job.requester} ({job.code}). Items load on the next sync.")
    return _back(f"/contracts/bulk/{job.id}")


@router.post("/hauls/regroup")
def regroup(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    """Rebuild open, unpaid jobs with the 20-minute rule (your marks are kept)."""
    require_csrf(request, csrf)
    n = hauls.regroup(db, _corp_id(db), bulk._allowed(db))
    db.commit()
    flash(request, f"Open jobs regrouped: {n} job{'s' if n != 1 else ''}.")
    return _back("/contracts?kind=bulk")


def _cid(text: str) -> int:
    t = text.strip().lstrip("#").replace(",", "")
    if not t.isdigit():
        raise HTTPException(400, "Contract number expected")
    return int(t)


@router.post("/hauls/{job_id}/returns/link")
def return_link(request: Request, job_id: int, csrf: str = Form(""), contract: str = Form(""),
                db: Session = Depends(get_db)):
    """Link a contract the corp issued as a return of this job (by hand)."""
    require_csrf(request, csrf)
    job = _job(db, job_id)
    ret = hauls.link_return(db, job, _cid(contract))
    db.commit()
    flash(request, f"Contract #{ret.contract_id} linked as a return"
                   + ("" if ret.status else "; its items load on the next contract sync") + ".")
    return _back(f"/contracts/bulk/{job.id}#returns")


@router.post("/hauls/{job_id}/returns/{cid}/unlink")
def return_unlink(request: Request, job_id: int, cid: int, csrf: str = Form(""),
                  db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.unlink_return(db, job, cid)
    if job.status == "delivered" and not job.paid_at:
        job.status = "hauling"
    db.commit()
    flash(request, f"Contract #{cid} is no longer a return of this job.")
    return _back(f"/contracts/bulk/{job.id}#returns")


@router.post("/hauls/{job_id}/returns/{cid}/dismiss")
def return_dismiss(request: Request, job_id: int, cid: int, csrf: str = Form(""),
                   db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.dismiss(db, job, cid)
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#returns")
