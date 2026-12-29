"""Hauls: couriers and bulk jobs on one page; a bulk job's overview, ledger and intake
tools (hauls redesign, phase 1)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import BulkJob, Contract, Customer, MapSystem
from app.models.couriers import OPEN_STATUSES
from app.security import require_csrf, require_user
from app.services import bulk, hauls, sync_info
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


@router.get("/contracts/waiting.json")
def waiting_json(db: Session = Depends(get_db, scope="function")):
    """Polled by the sidebar: how many courier contracts are waiting to be accepted."""
    from fastapi.responses import JSONResponse
    return JSONResponse({"count": hauls.waiting_count(db)}, headers={"Cache-Control": "no-store"})


@router.get("/contracts")
def hauls_page(request: Request, view: str = "active", kind: str = "all", q: str = "", open: int | None = None,
               db: Session = Depends(get_db, scope="function")):
    if bulk.migrate_requesters(db):                     # the old name list, onto customer records
        db.commit()
    corp_id, allowed = _corp_id(db), bulk._allowed(db)
    if "view" not in request.query_params and "kind" not in request.query_params and not q:
        # Opened plain with only couriers open: show those.
        if (not db.scalar(select(func.count(BulkJob.id)).where(BulkJob.status.in_(hauls.OPEN)))
                and db.scalar(select(func.count(Contract.contract_id)).where(
                    Contract.type == "courier", Contract.status.in_(OPEN_STATUSES)))):
            kind = "courier"
    if view == "inbox":                                  # the Inbox is always on the page now
        view = "active"
    view = view if view in VIEWS else "active"
    kind = kind if kind in KINDS else "all"
    rows: list[dict] = []
    if kind in ("all", "courier"):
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
    if kind in ("all", "bulk"):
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
                          .order_by(BulkJob.last_issued_at.desc())).all() if box else []
    now = utcnow()
    live = [c for c in box if c.status == "outstanding" and (c.date_expired is None or c.date_expired > now)]
    total = hauls.waiting_count(db)
    jobs_new = int(db.scalar(select(func.count(BulkJob.id)).where(BulkJob.status == "new")) or 0)
    waiting = {"total": total, "jobs": jobs_new, "couriers": max(0, total - jobs_new - len(live))}
    return render(request, "contracts.html", rows=rows, view=view, kind=kind, q=q, now=now,
                  inbox=box, jobs_open=jobs_open, requesters=bulk.requesters(db), waiting=waiting,
                  sync_feeds=sync_info.feeds(db, "contracts"),
                  pop_open=f"/contracts/{open}/window" if open and db.get(Contract, open) else "")


@router.get("/contracts/bulk")
def bulk_list_redirect():
    return _back("/contracts?kind=bulk")


def _dest_choices(db, job):
    """Your hubs, plus the job's current drop-off when a contract title sent it somewhere else
    (so the Deliver to box shows the real one)."""
    hubs_ = list(bulk.hub_systems(db))
    if job.dest_system_id and all(h.system_id != job.dest_system_id for h in hubs_):
        m = db.get(MapSystem, job.dest_system_id)
        if m:
            hubs_.append(m)
    return hubs_


def _acct(legs: list[dict]) -> dict | None:
    """All legs together: share at their drop-offs, share contracted back there, item types short."""
    have = [lg for lg in legs if lg["m3"]]
    tot = sum(lg["m3"] for lg in have)
    if not tot:
        return None
    return {"at": sum(lg["m3"] * lg["at_dest_pct"] for lg in have) / tot,
            "back": sum(lg["m3"] * lg["returned_pct"] for lg in have) / tot,
            "short": sum(1 for lg in legs for r in lg["rows"] if r["received"] and r["short"] > 0)}


@router.get("/contracts/bulk/{job_id}/window")
def job_pop(request: Request, job_id: int, db: Session = Depends(get_db, scope="function")):
    """A bulk job's summary for the pop-up on the Contracts list."""
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    s = hauls.summary(db, job)
    return render(request, "partials/bulk_pop.html", j=job, s=s, label=hauls.STAGES[s["stage"]])


@router.get("/contracts/bulk/{job_id}")
def job_page(request: Request, job_id: int, db: Session = Depends(get_db, scope="function")):
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    others = db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN), BulkJob.id != job.id)
                        .order_by(BulkJob.last_issued_at.desc())).all()
    hauls.read_titles(db, job, split=True)   # jobs taken in before drop-offs were read from titles
    db.commit()
    ledger = hauls.ledger(db, job)
    from app.models import BulkCost
    from app.services import bulk as bulk_svc
    from app.services import sync_info
    from app.services.hauling_v2 import board
    from app.web.routes.hauling_v2 import _pct
    _legs = hauls.legs(db, job)
    try:
        card = board.card(db, f"job:{job.id}")
    except Exception:  # noqa: BLE001 — the record still opens when a price can't be worked out
        card = None
    hulls = (card or {}).get("hulls") or board.hull_loads(db, job)
    return render(request, "hauling_v2_job.html", job=job, card=card, pct=_pct, page="board", hulls=hulls,
                  trips=db.scalars(select(BulkCost).where(BulkCost.job_id == job.id).order_by(BulkCost.at.desc())).all(),
                  sync_feeds=sync_info.feeds(db, "contracts"), drop_ids=hauls.drop_systems(job), legs=_legs, acct=_acct(_legs), s=hauls.summary(db, job),
                  assets_at=hauls.assets_as_of(db, job.corporation_id),
                  route=hauls.route_view(db, job),
                  pickups=hauls.pickups(db, job), ledger=ledger, others=others, partner=hauls.partner(db, job),
                  rp=_reprocess_view(db, job), dest_why=bulk_svc.destination_why(db, job),
                  hubs=_dest_choices(db, job), now=utcnow(), STAGES=hauls.STAGES,
                  suggestions=hauls.suggestions(db, job), multi=hauls.multi_code(db, job), shared=hauls.shares_of(db, job),
                  extras=[ln for ln in ledger if ln["extra"]],
                  chk=hauls.verify(db, job, ledger) if job.returns else None, VERDICTS=hauls.VERDICTS,
                  short=[ln for ln in ledger if ln["received"] and ln["returned"] < ln["received"]],
                  RETURN_FAILED=hauls.RETURN_FAILED,
                  sysnames={m.system_id: m.name for m in db.scalars(select(MapSystem).where(
                      MapSystem.system_id.in_({r.system_id for r in job.returns if r.system_id})))})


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
             notes: str = Form(""), db: Session = Depends(get_db, scope="function")):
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


@router.post("/hauls/{job_id}/drop")
def job_drop(request: Request, job_id: int, csrf: str = Form(""), location_id: int = Form(...),
             system: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """Set where the goods at one pickup go. Blank: back to reading it from the titles."""
    from app.services import bulk as bulk_svc
    from app.services.jump import find_system
    require_csrf(request, csrf)
    job = _job(db, job_id)
    ms = find_system(db, system) if system.strip() else None
    if system.strip() and ms is None:
        flash(request, f"Unknown system: {system.strip()}", "error")
        return _back(f"/contracts/bulk/{job.id}#pickups")
    for c in job.live:
        if c.start_location_id == location_id:
            c.drop_system_id, c.drop_manual = (ms.system_id if ms else None), ms is not None
    if ms is None:
        bulk_svc.read_drops(db, job)
    db.commit()
    flash(request, "Drop-off saved." if ms else "Drop-off read from the contract titles again.")
    return _back(f"/contracts/bulk/{job.id}#pickups")


@router.post("/hauls/{job_id}/pickup")
def job_pickup(request: Request, job_id: int, csrf: str = Form(""), location_id: int = Form(...),
               on: int = Form(1), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.set_cleared(db, job, location_id, bool(on))
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#pickups")


@router.post("/hauls/{job_id}/route")
def job_route(request: Request, job_id: int, csrf: str = Form(""), hub: str = Form(""), stops: str = Form(""),
              clear: int = Form(0), db: Session = Depends(get_db, scope="function")):
    """Set the job's route by hand: a hub and its stops, "System m³" a line, in place of what the
    contracts say. No stops (or Remove): read from its contracts again."""
    from app.services.hauling_v2 import board
    from app.services.jump import find_system
    require_csrf(request, csrf)
    job = _job(db, job_id)
    rows, bad = ([], []) if clear else board.read_pickups(stops)
    found = []
    for name, m3 in rows:
        ms = find_system(db, name)
        if ms is None:
            bad.append(name)
        else:
            found.append((ms.system_id, m3))
    at = find_system(db, hub) if hub.strip() else None
    hub_id = at.system_id if at is not None else (None if hub.strip() else hauls.route_hub(job))
    if bad:
        flash(request, "Not read: " + ", ".join(bad[:6]) + (f" and {len(bad) - 6} more" if len(bad) > 6 else ""), "error")
    elif found and hub_id is None:
        flash(request, f"Unknown system: {hub.strip()}" if hub.strip() else "Name the hub.", "error")
    else:
        hauls.set_route(job, hub_id, found)
        db.commit()
        flash(request, f"Route saved: {len(hauls.route_stops(job))} stops." if found else "Route removed.")
    return _back(f"/contracts/bulk/{job.id}#route")


@router.post("/hauls/{job_id}/route/done")
def job_route_done(request: Request, job_id: int, csrf: str = Form(""), system_id: int = Form(...), on: int = Form(1),
                   db: Session = Depends(get_db, scope="function")):
    """Tick a stop of a route set by hand as delivered, or undo it."""
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.tick_route(job, system_id, bool(on))
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#route")


def _reprocess_view(db: Session, job) -> dict | None:
    """The job page's reprocessing section: what the loot becomes, and how much of it is in
    returns so far, per type."""
    from app.services.hauling_v2 import pricing, reprocess
    s = pricing.load_settings(db)
    station = reprocess.output_station(db, s)
    if not job.reprocess:
        return {"on": False, "station": station.name if station else None}
    rp = reprocess.plan(db, job, s)
    lines = {ln["type_id"]: ln for ln in hauls.verify(db, job)["lines"]} if job.returns else {}
    names = hauls._names(db, set(rp["expected"]))
    vol = reprocess.unit_m3(db, rp["expected"])
    rows = []
    for tid, want in sorted(rp["expected"].items(), key=lambda kv: -kv[1] * vol.get(kv[0], 0)):
        ln = lines.get(tid, {})
        back = ln.get("at_drop", 0) + ln.get("elsewhere", 0) + ln.get("unplaced", 0)
        rows.append({"type_id": tid, "name": names.get(tid, f"Type {tid}"), "want": want, "back": back,
                     "owed": ln.get("short", max(0, want - back)) if ln else max(0, want - back),
                     "rounding": ln.get("rounding", 0), "m3": want * vol.get(tid, 0.0)})
    if reprocess.claim_taxes(db):                    # anything paid since the last wallet sync
        db.commit()
    names = _wallet_names(db)

    def line(ln):
        return {"id": ln.id, "date": ln.date, "isk": -(ln.amount or 0.0), "who": names.get((ln.owner_type, ln.owner_id), "")}
    return {"on": True, "move": job.reprocess_move, "station": station.name if station else None,
            "rows": rows, "m3": rp["m3"], "ready": rp["ready"], "loot_types": len(rp["items"]),
            "taxes": [line(x) for x in reprocess.taxes(db, job)],
            "maybe": [line(x) for x in reprocess.candidates(db, job)],
            "tax_total": reprocess.tax_total(db, job), "tax_estimate": reprocess.tax_estimate(db, rp["expected"], s)}


def _wallet_names(db: Session) -> dict[tuple[str, int], str]:
    from app.models import Character, Corporation
    out = {("character", c.character_id): c.name for c in db.scalars(select(Character))}
    out.update({("corporation", c.corporation_id): (c.ticker or c.name or "") for c in db.scalars(select(Corporation))})
    return out


@router.post("/hauls/{job_id}/reprocess/tax")
def job_reprocess_tax(request: Request, job_id: int, csrf: str = Form(""), line: int = Form(...),
                      on: int = Form(...), db: Session = Depends(get_db, scope="function")):
    """Add a reprocessing tax line to the job's price, or take one off."""
    from app.services.hauling_v2 import reprocess
    require_csrf(request, csrf)
    job = _job(db, job_id)
    reprocess.set_tax(db, job, line, bool(on))
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#reprocess")


@router.post("/hauls/{job_id}/reprocess")
def job_reprocess(request: Request, job_id: int, csrf: str = Form(""), on: int = Form(...),
                  move: int = Form(1), db: Session = Depends(get_db, scope="function")):
    """A reprocessing job: the loot is reprocessed at the drop-off and the minerals go back
    (moved to the output station first when `move`)."""
    require_csrf(request, csrf)
    job = _job(db, job_id)
    job.reprocess, job.reprocess_move = bool(on), bool(move)
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#reprocess")


@router.post("/hauls/{job_id}/merge")
def job_merge(request: Request, job_id: int, csrf: str = Form(""), into: int = Form(...),
              db: Session = Depends(get_db, scope="function")):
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
              note: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
                  db: Session = Depends(get_db, scope="function")):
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
                      db: Session = Depends(get_db, scope="function")):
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
                  db: Session = Depends(get_db, scope="function")):
    """From the inbox into a job (or a new one)."""
    require_csrf(request, csrf)
    c = _contract(db, cid)
    dest = _job(db, int(target)) if target.isdigit() else None
    job = hauls.take_in(db, c, dest)
    db.commit()
    flash(request, f"Added to {job.title or job.requester} ({job.code}). Items load on the next sync.")
    return _back(f"/contracts/bulk/{job.id}")


@router.post("/hauls/inbox/trust")
def inbox_trust(request: Request, csrf: str = Form(""), name: str = Form(""),
                db: Session = Depends(get_db, scope="function")):
    """Trust this sender's customer record (made now if they have none) and take everything
    they have in the inbox into one job. Later contracts from them come in by themselves."""
    from app.services.hauling_v2 import customers
    require_csrf(request, csrf)
    name = " ".join(name.split())
    if not name:
        raise HTTPException(400, "Requester name expected")
    corp_id = _corp_id(db)
    theirs = [c for c in sorted(hauls.inbox(db, corp_id, set()), key=lambda c: c.date_issued)
              if c.from_name.casefold() == name.casefold() and not (c.price_isk or 0) > 0]
    group = customers.trust_sender(db, theirs[0]) if theirs else None
    taken, job = 0, None
    for c in theirs:
        job = hauls.take_in(db, c, job)
        taken += 1
    db.commit()
    who = group.display_name if group is not None else name
    flash(request, f"{who} is a trusted customer now; {taken} contract{'s' if taken != 1 else ''} taken into "
                   + (f"job {job.code}." if job else "no job.") + " Items load on the next sync.")
    return _back(f"/contracts/bulk/{job.id}" if job else "/contracts?view=inbox")


@router.post("/hauls/regroup")
def regroup(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
def return_link(request: Request, job_id: int, csrf: str = Form(""), contract: str = Form(""), share: str = Form(""),
                db: Session = Depends(get_db, scope="function")):
    """Link a contract the corp issued as a return of this job (by hand). With `share`, the
    contract stays the other job's return and pays for this job too: its price is split."""
    require_csrf(request, csrf)
    job = _job(db, job_id)
    if share:
        sh = hauls.share_return(db, job, _cid(contract))
        db.commit()
        flash(request, f"Contract #{sh.contract_id} now pays for this job too." if sh
              else "That contract is no other job's return: link it by number instead.", "info" if sh else "error")
        return _back(f"/contracts/bulk/{job.id}#returns")
    ret = hauls.link_return(db, job, _cid(contract))
    db.commit()
    flash(request, f"Contract #{ret.contract_id} linked as a return"
                   + ("" if ret.status else "; its items load on the next contract sync") + ".")
    return _back(f"/contracts/bulk/{job.id}#returns")


@router.post("/hauls/{job_id}/returns/{cid}/unlink")
def return_unlink(request: Request, job_id: int, cid: int, csrf: str = Form(""),
                  db: Session = Depends(get_db, scope="function")):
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
                   db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    job = _job(db, job_id)
    hauls.dismiss(db, job, cid)
    db.commit()
    return _back(f"/contracts/bulk/{job.id}#returns")


@router.post("/hauls/{job_id}/costs/{cost_id}/delete")
def job_cost_delete(request: Request, job_id: int, cost_id: int, csrf: str = Form(""),
                    db: Session = Depends(get_db, scope="function")):
    from app.models import BulkCost
    require_csrf(request, csrf)
    row = db.get(BulkCost, cost_id)
    if row is not None and row.job_id == job_id:
        db.delete(row)
        db.commit()
    return _back(f"/contracts/bulk/{job_id}#cost")
