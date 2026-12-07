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
def waiting_json(db: Session = Depends(get_db)):
    """Polled by the sidebar: how many courier contracts are waiting to be accepted."""
    from fastapi.responses import JSONResponse
    return JSONResponse({"count": hauls.waiting_count(db)}, headers={"Cache-Control": "no-store"})


@router.get("/contracts")
def hauls_page(request: Request, view: str = "active", kind: str = "all", q: str = "",
               db: Session = Depends(get_db)):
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
                  sync_feeds=sync_info.feeds(db, "contracts"))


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


def _dest_options(db, hubs_, stops, dest_id):
    """Drop-offs the Deliver to box can pick: your hubs plus the systems the picked contracts
    (or the job) already go to, so a drop-off like R3W isn't swapped for a hub when you tweak
    the pilots."""
    out = list(hubs_)
    have = {h.system_id for h in out}
    for sid in [dest_id] + [s_.drop for s_ in stops]:
        if sid and sid not in have:
            m = db.get(MapSystem, sid)
            if m:
                out.append(m)
                have.add(sid)
    return out


def _split_alternative(db, opts, data, price, value, m3):
    """The same job flown the other way: equal trips (each can use a lighter, cheaper fit) vs
    filling each trip first. Only offered when the trip count is the same and it costs less or
    more by a visible amount."""
    from dataclasses import replace
    from app.services import bulk_plan, haul_plan as hp
    hauls_now = [t for t in data["trips"] if t["kind"] == "haul"]
    if not hauls_now or not any(t["m3"] > 0 for t in hauls_now):
        return None
    alt = hp.plan_multi(db, replace(opts, even=not opts.even))
    hauls_alt = [t for t in alt["trips"] if t["kind"] == "haul"]
    if len(hauls_alt) != len(hauls_now) or [t["m3"] for t in hauls_alt] == [t["m3"] for t in hauls_now]:
        return None
    p2 = bulk_plan.price_breakdown(db, alt["totals"], value, m3)
    saves = price["total"] - p2["total"]
    if abs(saves) < max(1.0, price["total"] * 0.005):
        return None
    return {"title": "Equal trips" if not opts.even else "Fill each trip first",
            "trips": " + ".join(f"{t['m3']:,} m³" for t in hauls_alt), "cost": p2["total"],
            "now_cost": price["total"], "saves": saves,
            "minutes": alt["totals"]["minutes"], "now_minutes": data["totals"]["minutes"]}


def _acct(legs: list[dict]) -> dict | None:
    """All legs together: share at their drop-offs, share contracted back there, item types short."""
    have = [lg for lg in legs if lg["m3"]]
    tot = sum(lg["m3"] for lg in have)
    if not tot:
        return None
    return {"at": sum(lg["m3"] * lg["at_dest_pct"] for lg in have) / tot,
            "back": sum(lg["m3"] * lg["returned_pct"] for lg in have) / tot,
            "short": sum(1 for lg in legs for r in lg["rows"] if r["received"] and r["short"] > 0)}


@router.get("/contracts/bulk/{job_id}")
def job_page(request: Request, job_id: int, db: Session = Depends(get_db)):
    job = db.get(BulkJob, job_id)
    if job is None:
        raise HTTPException(404)
    others = db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN), BulkJob.id != job.id)
                        .order_by(BulkJob.last_issued_at.desc())).all()
    hauls.read_titles(db, job)            # jobs taken in before drop-offs were read from titles
    db.commit()
    ledger = hauls.ledger(db, job)
    from app.models import BulkCost
    from app.services import sync_info
    from app.services.hauling_v2 import board
    from app.web.routes.hauling_v2 import _pct
    _legs = hauls.legs(db, job)
    try:
        card = board.card(db, f"job:{job.id}")
    except Exception:  # noqa: BLE001 — the record still opens when a price can't be worked out
        card = None
    return render(request, "hauling_v2_job.html", job=job, card=card, pct=_pct, page="board",
                  trips=db.scalars(select(BulkCost).where(BulkCost.job_id == job.id).order_by(BulkCost.at.desc())).all(),
                  sync_feeds=sync_info.feeds(db, "contracts"), drop_ids=hauls.drop_systems(job), legs=_legs, acct=_acct(_legs), s=hauls.summary(db, job),
                  pickups=hauls.pickups(db, job), ledger=ledger, others=others,
                  hubs=_dest_choices(db, job), now=utcnow(), STAGES=hauls.STAGES,
                  suggestions=hauls.suggestions(db, job), multi=hauls.multi_code(db, job),
                  extras=[ln for ln in ledger if ln["extra"]],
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


@router.post("/hauls/{job_id}/drop")
def job_drop(request: Request, job_id: int, csrf: str = Form(""), location_id: int = Form(...),
             system: str = Form(""), db: Session = Depends(get_db)):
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


@router.post("/hauls/inbox/trust")
def inbox_trust(request: Request, csrf: str = Form(""), name: str = Form(""),
                db: Session = Depends(get_db)):
    """Add a requester to the bulk list and take everything they have in the inbox into one job."""
    require_csrf(request, csrf)
    name = " ".join(name.split())
    if not name:
        raise HTTPException(400, "Requester name expected")
    names = bulk.requesters(db)
    if name.casefold() not in {n.casefold() for n in names}:
        bulk.save_requesters(db, "\n".join(names + [name]))
    corp_id = _corp_id(db)
    taken, job = 0, None
    for c in sorted(hauls.inbox(db, corp_id, set()), key=lambda c: c.date_issued):
        if c.from_name.casefold() != name.casefold() or (c.price_isk or 0) > 0:
            continue
        job = hauls.take_in(db, c, job)
        taken += 1
    db.commit()
    flash(request, f"{name} is on your bulk list now; {taken} contract{'s' if taken != 1 else ''} taken into "
                   + (f"job {job.code}." if job else "no job.") + " Items load on the next sync.")
    return _back(f"/contracts/bulk/{job.id}" if job else "/contracts?view=inbox")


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


# ------------------------------------------------------------------ haul planner (phase 3)

def _num_or_zero(v) -> float:
    try:
        return max(0.0, float(str(v or "0").replace(",", "")))
    except ValueError:
        return 0.0


def _opts(db: Session) -> dict:
    from app.services.haul_plan import STATE_KEY
    from app.services.jump import _get_json
    return _get_json(db, STATE_KEY, {}) or {}


def _save_opts(db: Session, st: dict) -> None:
    from app.services.haul_plan import STATE_KEY
    from app.services.jump import _set_json
    _set_json(db, STATE_KEY, st)


def sysname_of(db: Session, system_id) -> str:
    from app.models import MapSystem
    ms = db.get(MapSystem, int(system_id)) if system_id else None
    return ms.name if ms else ""


def _quote_lines(text: str) -> tuple[list[tuple], list[str]]:
    """'Y-2ANO > C-N4OD 300k' per line -> [(pickup, destination, m3)], plus lines it couldn't read."""
    import re
    jobs, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^(.+?)\s*(?:>|->|→|to)\s*(.+?)\s+([\d.,]+\s*[kKmM]?)\s*(?:m3|m³)?$", line)
        v = _isk(m.group(3).replace(",", "")) if m else None
        if not m or not v:
            bad.append(line)
        else:
            jobs.append((m.group(1).strip(), m.group(2).strip(), v))
    return jobs, bad


def _known_routes(db) -> list[tuple[str, str, float]]:
    from app.services import jf_pricing
    from app.services.jump import _get_json
    rows = {jf_pricing._rk(a, b): (a, b, f) for a, b, f in jf_pricing.COMPETITOR_ROUTES}
    for r in _get_json(db, jf_pricing.ROUTES_KEY, []) or []:
        rows[jf_pricing._rk(r[0], r[1])] = (r[0], r[1], float(r[2]))
    return sorted(rows.values())


CONST_KEY = "jfq:constellation_names"


async def _constellation_names(db, ids: set) -> dict:
    """{constellation id: name}, cached; only the ones not seen before are asked of ESI."""
    from app.esi import client as esi
    from app.services.jump import _get_json, _set_json
    names = {int(k): v for k, v in (_get_json(db, CONST_KEY, {}) or {}).items()}
    new = False
    for i in sorted(ids - set(names)):
        try:
            names[i] = (await esi.get(f"/universe/constellations/{i}")).get("name") or ""
            new = True
        except Exception:  # noqa: BLE001 - ESI down: show the route without the name
            continue
    if new:
        _set_json(db, CONST_KEY, {str(k): v for k, v in names.items()})
        db.commit()
    return names


async def _route_rows(db) -> list[dict]:
    """The saved competitor quotes with what helps spot a pattern: distance, volume, constellations."""
    from app.services import jf_pricing
    from app.services import jump as jsvc
    vols = jf_pricing.route_volume_map(db)
    rows = []
    for a, b, f in _known_routes(db):
        sa, sb = jsvc.find_system(db, a), jsvc.find_system(db, b)
        rows.append({"a": a, "b": b, "fee": f, "volume": vols.get(jf_pricing._rk(a, b)),
                     "ly": jsvc.ly(sa, sb) if sa and sb else None,
                     "ca": sa.constellation_id if sa else None, "cb": sb.constellation_id if sb else None})
    names = await _constellation_names(db, {c for r in rows for c in (r["ca"], r["cb"]) if c})
    for r in rows:
        r["ca"], r["cb"] = names.get(r["ca"], ""), names.get(r["cb"], "")
    return rows


@router.get("/hauls/quote")
async def quote_page(request: Request, lines: str = "", kind: str = "courier", collateral: str = "",
                     back: str = "1", db: Session = Depends(get_db)):
    """Quote any job(s) with the haul planner itself: the price and the plan to fly are one result."""
    from app.services import jf_pricing
    from app.services import jump as jsvc
    jobs, bad, res = [], [], None
    if lines.strip():
        jobs, bad = _quote_lines(lines)
        if jobs:
            await jsvc.ensure_incursions(30)
            crew = [p for p in jsvc.profiles(db, enabled_only=True) if p.ready][:jf_pricing.MAX_HULLS] or None
            res = jf_pricing.quote_jobs(db, jobs, pilots=crew, contract_type="bulk" if kind == "bulk" else "courier",
                                        collateral_isk=_isk(collateral) or 0.0, return_home=(back == "1"))
    return render(request, "hauls_quote.html", lines=lines, kind=kind, collateral=collateral, back=back,
                  jobs=jobs, bad=bad, res=res, card=jf_pricing.advertised_rate_card(),
                  single=(jobs[0] if len(jobs) == 1 else None),
                  routes=await _route_rows(db))


@router.post("/hauls/quote/competitor")
def save_competitor_quote(request: Request, csrf: str = Form(""), pickup: str = Form(""),
                          destination: str = Form(""), price: str = Form(""), volume: str = Form(""),
                          db: Session = Depends(get_db)):
    """Remember what the competitor quoted for one route, so our price there tracks theirs."""
    from app.services import jf_pricing
    require_csrf(request, csrf)
    fee = _isk(price)
    a, b = jf_pricing._find(db, pickup.strip()), jf_pricing._find(db, destination.strip())
    if not a or not b or not fee or fee <= 0 or a.system_id == b.system_id:
        flash(request, "Need two different known systems and a price, like 49.9m.")
    else:
        jf_pricing.save_competitor_route(db, a.name, b.name, fee, _isk(volume) or 0.0)
        db.commit()
        flash(request, f"Saved: they charge {fee:,.0f} ISK for {a.name} \u2194 {b.name}.")
    return RedirectResponse("/hauls/quote", status_code=303)


@router.get("/hauls/plan")
async def planner(request: Request, job: int = 0, frm: str = "", to: str = "",
                  db: Session = Depends(get_db)):
    from app.models import JumpPilot
    from app.services import bulk_plan, jf_fleet
    from app.services import haul_plan as hp
    from app.services import jump as jsvc
    st = _opts(db)
    open_jobs = db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN))
                           .order_by(BulkJob.last_issued_at.desc())).all()
    open_ids = {j.id for j in open_jobs}
    chosen = [i for i in st.get("jobs", []) if i in open_ids]
    if job and job in open_ids and job not in chosen:
        chosen.append(job)
        st["jobs"] = chosen
        st["off"] = []                    # a job opened from its page: all its pickups ticked
        _save_opts(db, st)
    if job and job in open_ids and st.get("dest") and st.get("dest_job") == job:
        # "Open route" on the job page shows the job's own drop-off, not a leftover choice
        # made in the planner earlier.
        st["dest"], st["dest_job"] = None, None
        _save_opts(db, st)
    if frm or to:                         # from the Route calculator: a one-off run, both ends typed
        from app.services.jump import find_system
        a, b = find_system(db, frm) if frm else None, find_system(db, to) if to else None
        st["custom"] = {"sys": a.system_id if a else None, "to": b.system_id if b else None,
                        "m3": (st.get("custom") or {}).get("m3", 0), "value": (st.get("custom") or {}).get("value", 0)}
        st["jobs"], st["couriers"], st["off"] = [], [], []
        chosen = []
        _save_opts(db, st)
    courier_ids = [int(i) for i in st.get("couriers", [])]
    custom = st.get("custom") or None
    if not chosen and open_jobs and not courier_ids and not custom:
        chosen = [open_jobs[0].id]
    from app.models import Customer
    blocked = select(Customer.character_id).where(Customer.blocked.is_(True))
    open_couriers = db.scalars(select(Contract).where(
        Contract.type == "courier", Contract.status.in_(("outstanding", "in_progress")),
        Contract.issuer_id.not_in(blocked)).order_by(Contract.date_issued)).all()
    courier_ids = [i for i in courier_ids if i in {c.contract_id for c in open_couriers}]
    db.commit()
    await jsvc.ensure_incursions(30)
    if st.get("start", "home") == "here":
        await jf_fleet.refresh_live([jp.character_id for jp in db.scalars(select(JumpPilot))])
    profs = [p for p in jsvc.profiles(db, enabled_only=True) if p.ready]
    use = set(st.get("pilots") or [p.character_id for p in profs])
    pilots = [p for p in profs if p.character_id in use]
    for jid in chosen:
        if (j_ := db.get(BulkJob, jid)) is not None:
            hauls.read_titles(db, j_)
    db.commit()
    stops = hp.stops_for(db, chosen, courier_ids, custom)
    if custom and not (custom.get("to") and custom.get("m3")) and not chosen and not courier_ids:
        stops = []                         # a one-off run needs both ends and a load before it's planned
    taken = {int(k): v for k, v in (st.get("taken") or {}).items()}
    for s in stops:                       # part of a big pickup already hauled this session
        s.m3 = max(0.0, s.m3 - taken.get(s.key, 0))
    off = {int(k) for k in (st.get("off") or [])}      # pickups you left for another night
    picked = {s.key for s in stops if s.key not in off}
    sel = [s for s in stops if s.key in picked]
    hubs = bulk.hub_systems(db)
    first_job = db.get(BulkJob, chosen[0]) if chosen else None
    # The job's own destination (from its contracts, or what you set on the job) unless
    # you picked something else here for this job.
    picked_dest = st.get("dest") if ((first_job and st.get("dest_job") == first_job.id)
                                     or (not first_job and st.get("dest"))) else None
    # Couriers go where their contracts say (the first one's drop-off), a one-off run where you typed.
    courier_to = next((c.end_location.system_id for c in open_couriers
                       if c.contract_id in courier_ids and c.end_location and c.end_location.system_id), None)
    dest_id = picked_dest or (first_job.dest_system_id if first_job and first_job.dest_system_id else None) \
        or (None if first_job else (courier_to or (custom or {}).get("to"))) \
        or (hubs[1].system_id if len(hubs) > 1 else (hubs[0].system_id if hubs else None))
    home_id = hubs[0].system_id if hubs else None
    start = st.get("start", "home")
    pos = jf_fleet.positions(db, pilots)
    if start == "here":
        start_of = {cid: v["system_id"] for cid, v in pos.items()}
        for p in pilots:
            start_of.setdefault(p.character_id, home_id or dest_id)
    else:
        sid = home_id if start == "home" else int(start)
        start_of = {p.character_id: sid for p in pilots}
    end = st.get("end", "home")
    end_id = None if end == "stay" else (home_id if end == "home" else int(end))
    data, price, map_json, map_steps, split_alt = None, None, None, [], None
    jfq, agreed = None, 0.0
    if picked_dest:                           # you chose one drop-off for everything
        for s_ in sel:
            s_.drop = None
    if dest_id and sel and pilots:
        _po = hp.Options(stops=sel, dest_id=dest_id, end_id=end_id, start=start_of,
                           pilots=pilots, jfs_at={int(k): v for k, v in (st.get("jfs_at") or {}).items()},
                           via={int(k): v for k, v in (st.get("via") or {}).items()},
                           order=st.get("order") or [], even=bool(st.get("even")))
        data = hp.plan_multi(db, _po)
        value = sum(s.value for s in sel)
        price = bulk_plan.price_breakdown(db, data["totals"], value, sum(s.m3 for s in sel))
        split_alt = _split_alternative(db, _po, data, price, value, sum(s.m3 for s in sel))
        home = hp.leg_totals(data["trips"])
        price["home"] = bulk_plan.price_breakdown(db, home, 0, 0) if home["jumps"] else None
        price["jobs"] = _split(db, sel, price)
        price["mixed"] = [s_.place for s_ in sel if s_.mixed_drop]
        price["elsewhere"] = sorted({c.end_location.name for c in open_couriers
                                     if c.contract_id in courier_ids and c.end_location and c.end_location.system_id
                                     and c.end_location.system_id != dest_id})
        hp.attach_manifests(db, data, sel, pilots, taken)
        map_json, map_steps = hp.map_payload(db, data)
        data["timeline"] = hp.timeline(data)
        data["fatigue_report"] = hp.fatigue_report(data)
        from app.services import prices as _prices
        _fids = {ft for c in data["timeline"] for ft in c.get("fuel", {})}
        fuel_px = _prices.jita_buy(db, _fids) if _fids else {}
        for c in data["timeline"]:
            c["fuel_isk"] = sum(v * fuel_px.get(ft, 0) for ft, v in c.get("fuel", {}).items())
        from app.services import jf_pricing
        is_bulk = any(s_.jobs for s_ in sel)
        jfq = jf_pricing.quote_plan(
            data, contract_type="bulk" if is_bulk else "courier",
            collateral_isk=0.0 if is_bulk else sum(s_.value for s_ in sel),
            fuel_prices=jf_pricing.fuel_prices_for(db, data), route_fees=jf_pricing.route_fee_map(db))
        if jfq and first_job is not None:
            agreed = first_job.earned_isk or 0.0
    sysname = {s.system_id: s.name for s in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_({v for v in (st.get("via") or {}).values()} | {x for x in [dest_id, end_id, first_job.dest_system_id if first_job else None] if x}
                                | {s_.drop for s_ in stops if s_.drop})))}
    return render(request, "hauls_plan.html", st=st, open_jobs=open_jobs, chosen=chosen, stops=stops,
                  open_couriers=open_couriers, courier_ids=courier_ids, custom=custom,
                  custom_from=sysname_of(db, (custom or {}).get("sys")), custom_to=sysname_of(db, (custom or {}).get("to")),
                  picked=picked, pilots_all=profs, use=use, pos=pos, hubs=hubs, dest_choices=_dest_options(db, hubs, sel, dest_id), dest_id=dest_id,
                  job_dest=(first_job.dest_system_id if first_job else None), overridden=bool(picked_dest), multi=bool(not picked_dest and len({s_.drop or dest_id for s_ in sel}) > 1),
                  start=start, end=end, end_id=end_id, data=data, price=price, split_alt=split_alt, jfq=jfq, agreed=agreed, first_job=first_job, map_json=map_json,
                  map_steps=map_steps, sysname=sysname, iso_name={k: v.split()[0] for k, v in __import__('app.services.jump', fromlist=['ISOTOPES']).ISOTOPES.items()}, jf_img="/img", inc=jsvc.incursions(db), summaries={j.id: hauls.summary(db, j) for j in open_jobs},
                  now=utcnow(), ISOTOPES=jsvc.ISOTOPES)


def _split(db: Session, stops, price: dict) -> list[dict]:
    """Per bulk job: fuel and time by its share of the m3, risk by its own value."""
    m3 = sum(s.m3 for s in stops) or 1
    shared = price["fuel_isk"] + price["time_isk"]
    per: dict[int, dict] = {}
    from app.models import Contract
    for s in stops:
        for cid in s.contracts:
            c = db.get(Contract, cid)
            if c is None:
                continue
            if c.job_id is not None:
                r = per.setdefault(("job", c.job_id), {"m3": 0.0, "value": 0.0})
                r["value"] += c.value_isk or 0
            else:
                r = per.setdefault(("courier", cid), {"m3": 0.0, "value": 0.0})
                r["value"] += c.collateral_isk or 0
            r["m3"] += c.volume_m3 or 0
        if s.custom:
            r = per.setdefault(("custom", 0), {"m3": 0.0, "value": 0.0})
            r["m3"] += s.m3
            r["value"] += s.value
    out = []
    for (what, ident), r in per.items():
        cost = shared * r["m3"] / m3 + price["risk_pct"] / 100 * r["value"]
        out.append({"job": db.get(BulkJob, ident) if what == "job" else None,
                    "courier": db.get(Contract, ident) if what == "courier" else None,
                    "custom": what == "custom", "m3": r["m3"], "cost": cost})
    return sorted(out, key=lambda r: -r["m3"])


@router.post("/hauls/plan")
async def planner_save(request: Request, db: Session = Depends(get_db)):
    """Save the planner's choices (jobs, pickups, start, destination, end, JFs, tweaks)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    from app.services.jump import find_system
    st = _opts(db)
    if "jobs_form" in form:
        jobs = [int(x) for x in form.getlist("job") if str(x).isdigit()]
        couriers = [int(x) for x in form.getlist("courier") if str(x).isdigit()]
        typed_from = str(form.get("custom_from", "")).strip()
        typed_to = str(form.get("custom_to", "")).strip()
        custom = None
        if typed_from or typed_to:
            a, b = find_system(db, typed_from) if typed_from else None, find_system(db, typed_to) if typed_to else None
            bad = [t for t, ms in ((typed_from, a), (typed_to, b)) if t and ms is None]
            if bad:
                flash(request, f"Unknown system: {bad[0]}", "error")
                return _back("/hauls/plan")
            custom = {"sys": a.system_id if a else None, "to": b.system_id if b else None,
                      "m3": _num_or_zero(form.get("custom_m3")), "value": _isk(str(form.get("custom_value", ""))) or 0.0}
        if (jobs, couriers, custom) != (st.get("jobs") or [], st.get("couriers") or [], st.get("custom")):
            st["jobs"], st["couriers"], st["custom"] = jobs, couriers, custom
            st["off"] = []                            # new picks: every pickup again
    if "stops_form" in form:
        on = {int(x) for x in form.getlist("stop") if str(x).isdigit()}
        shown = {int(x) for x in form.getlist("shown") if str(x).isdigit()}
        st["off"] = sorted((set(st.get("off") or []) - shown) | (shown - on))
        st["jfs_at"] = {k[4:]: int(v) for k, v in form.items() if k.startswith("jfs_") and str(v).isdigit() and int(v) > 0}
        via = {}
        for k, v in form.items():
            if k.startswith("via_") and str(v).strip():
                ms = find_system(db, str(v).strip())
                if ms is None:
                    flash(request, f"Unknown system: {v}", "error")
                    return _back("/hauls/plan")
                via[k[4:]] = ms.system_id
        st["via"] = via
    if "route_form" in form:
        for key in ("start", "end"):
            typed = str(form.get(f"{key}_sys", "")).strip()
            val = str(form.get(key, ""))
            if typed:
                ms = find_system(db, typed)
                if ms is None:
                    flash(request, f"Unknown system: {typed}", "error")
                    return _back("/hauls/plan")
                val = str(ms.system_id)
            st[key] = val or ("home" if key == "start" else "home")
        dest = "" if form.get("reset_dest") else str(form.get("dest", ""))
        jobs_now = st.get("jobs") or []
        fj = db.get(BulkJob, jobs_now[0]) if jobs_now else None
        typed_dest = str(form.get("dest_sys", "")).strip()
        if typed_dest:
            ms = find_system(db, typed_dest)
            if ms is None:
                flash(request, f"Unknown system: {typed_dest}", "error")
                return _back("/hauls/plan")
            dest = str(ms.system_id)
        if dest.isdigit() and fj and int(dest) != fj.dest_system_id:
            st["dest"], st["dest_job"] = int(dest), fj.id
        elif dest.isdigit() and not fj and (st.get("couriers") or st.get("custom")):
            st["dest"], st["dest_job"] = int(dest), None
        else:
            st["dest"], st["dest_job"] = None, None
        st["pilots"] = [int(x) for x in form.getlist("pilot") if str(x).isdigit()] or None
    _save_opts(db, st)
    db.commit()
    return _back("/hauls/plan")


@router.post("/hauls/plan/first")
def planner_first(request: Request, csrf: str = Form(""), key: int = Form(...),
                  db: Session = Depends(get_db)):
    """Fly this pickup first (your order)."""
    require_csrf(request, csrf)
    st = _opts(db)
    order = [k for k in (st.get("order") or []) if k != key]
    st["order"] = [key] + order
    _save_opts(db, st)
    db.commit()
    return _back("/hauls/plan")


@router.post("/hauls/plan/loaded")
def planner_loaded(request: Request, csrf: str = Form(""), key: int = Form(...),
                   db: Session = Depends(get_db)):
    """Everything at this pickup is loaded and hauled: tick it cleared on its job(s)."""
    require_csrf(request, csrf)
    st = _opts(db)
    n = 0
    for jid in st.get("jobs") or []:
        job = db.get(BulkJob, jid)
        if job is not None and any(c.start_location_id == key for c in job.live):
            hauls.set_cleared(db, job, key, True)
            n += 1
    db.commit()
    flash(request, "Marked loaded: it's off the plan." if n else "Nothing to mark there.")
    return _back("/hauls/plan")


@router.post("/hauls/plan/split")
def planner_split(request: Request, csrf: str = Form(""), even: str = Form("0"),
                  db: Session = Depends(get_db)):
    """Equal trips (lighter fits) or fill each trip first."""
    require_csrf(request, csrf)
    st = _opts(db)
    st["even"] = even == "1"
    _save_opts(db, st)
    db.commit()
    return _back("/hauls/plan")


@router.post("/hauls/plan/reset")
def planner_reset(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    st = _opts(db)
    for k in ("order", "jfs_at", "via"):
        st.pop(k, None)
    st["off"] = []
    _save_opts(db, st)
    db.commit()
    return _back("/hauls/plan")


@router.post("/hauls/plan/done")
async def planner_done(request: Request, db: Session = Depends(get_db)):
    """A trip is flown: tick its pickups cleared on their jobs (the plan moves on)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    from app.services import haul_plan as hp
    st = _opts(db)
    moved: dict[int, float] = {}
    for x in form.getlist("stop"):                 # "location id:m3 loaded there"
        k, _, m3 = str(x).partition(":")
        if k.isdigit():
            moved[int(k)] = moved.get(int(k), 0) + float(m3 or 0)
    # What the trip cost goes on its jobs first (before its pickups are cleared).
    from app.services import haul_pricing
    fuel = {k[5:]: int(v) for k, v in form.items() if k.startswith("fuel_") and str(v).isdigit()}
    jumps = int(form.get("jumps", 0) or 0)
    kind = "home" if form.get("kind") == "home" else "trip"
    haul_pricing.record_trip(db, kind, fuel, jumps, list(moved.items()), st.get("jobs") or [],
                             courier_ids=st.get("couriers") or [], custom=st.get("custom"))
    taken = {int(k): v for k, v in (st.get("taken") or {}).items()}
    left = {s.key: s.m3 - taken.get(s.key, 0)
            for s in hp.stops_for(db, st.get("jobs") or [], st.get("couriers") or [], st.get("custom"))}
    keys = set()
    for k, m3 in moved.items():
        if m3 + 1 >= left.get(k, 0):              # all of it: the pickup is cleared
            keys.add(k)
            taken.pop(k, None)
        else:
            taken[k] = taken.get(k, 0) + m3
    st["taken"] = {str(k): v for k, v in taken.items()}
    _save_opts(db, st)
    for job in db.scalars(select(BulkJob).where(BulkJob.id.in_(st.get("jobs") or []))):
        for key in {c.start_location_id for c in job.live} & keys:
            hauls.set_cleared(db, job, key, True)
    if kind != "home":                      # couriers and one-off runs: delivered, out of the plan
        done_couriers = {c.contract_id for c in db.scalars(select(Contract).where(
            Contract.contract_id.in_(st.get("couriers") or []))) if c.start_location_id in keys}
        if done_couriers:
            st["couriers"] = [i for i in st["couriers"] if i not in done_couriers]
        if st.get("custom") and st["custom"].get("sys") in keys:
            st["custom"] = None
        _save_opts(db, st)
    db.commit()
    if kind == "home":
        flash(request, "Leg home done: its cost is booked on the jobs.")
    else:
        flash(request, f"Trip done: {len(keys)} pickup{'s' if len(keys) != 1 else ''} cleared, cost booked"
                       + (", the rest of a big pickup stays in the plan." if len(keys) < len(moved) else "."))
    return _back("/hauls/plan")


@router.post("/hauls/plan/pricing")
def planner_pricing(request: Request, csrf: str = Form(""), isk_per_jump: str = Form(""),
                    risk_pct: str = Form(""), db: Session = Depends(get_db)):
    """Your time per JF jump and the risk share of cargo value, used for every quote."""
    from app.services import bulk_plan
    require_csrf(request, csrf)
    try:
        risk = float((risk_pct or "0").replace("%", "") or 0)
    except ValueError:
        risk = 0.0
    bulk_plan.save_pricing(db, _isk(isk_per_jump) or 0.0, risk)
    db.commit()
    flash(request, "Pricing defaults saved.")
    return _back("/hauls/plan#price")


@router.post("/hauls/{job_id}/quote")
def job_quote(request: Request, job_id: int, csrf: str = Form(""), use: str = Form(""),
              db: Session = Depends(get_db)):
    """Take a suggested charge as the job's agreed price."""
    require_csrf(request, csrf)
    job = _job(db, job_id)
    job.agreed_reward_isk = _isk(use)
    if job.price_type is None:
        job.price_type = "quote"
    db.commit()
    flash(request, "Agreed price set. Contract the goods back for it, with the job code.")
    return _back(f"/contracts/bulk/{job.id}#cost")


@router.post("/hauls/{job_id}/costs/{cost_id}/delete")
def job_cost_delete(request: Request, job_id: int, cost_id: int, csrf: str = Form(""),
                    db: Session = Depends(get_db)):
    from app.models import BulkCost
    require_csrf(request, csrf)
    row = db.get(BulkCost, cost_id)
    if row is not None and row.job_id == job_id:
        db.delete(row)
        db.commit()
    return _back(f"/contracts/bulk/{job_id}#cost")
