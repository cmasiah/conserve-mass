"""Cherry Orchard: another corp's blueprint copies and parts, kept in containers you paste in."""
import asyncio

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import Character, Corporation
from app.security import require_csrf, require_user
from app.services import cherry as svc
from app.services import imgcache
from app.services import cherry_contracts as cc
from app.services import orchard
from app.config import get_settings
from app.web.templating import flash, render

router = APIRouter(prefix="/cherry", dependencies=[Depends(require_user)])
TABS = ("overview", "containers", "requests")


def page_ctx(db: Session, tab: str = "overview", q: str = "") -> dict:
    """Everything the Cherry page shows; also used by the Orchard's officer view."""
    found = svc.find(db, q) if q.strip() else []
    low = svc.critical(db)
    who = cc.tracked(db)
    groups = svc.part_groups(db) if tab == "overview" else []
    hulls = svc.hull_groups(db) if tab == "overview" else []
    tiles = [(h["count"], h["band"]) for g in hulls for h in g["hulls"] if not h["muted"]] + [(p["have"], p["band"]) for g in groups for p in g["rows"] if not p["muted"]]
    imgcache.prewarm([("types", h.get("bp_id") or h["type_id"], "bpc" if h.get("bp_id") else "icon") for g in hulls for h in g["hulls"]]
                     + [("types", p["type_id"], "bpc" if p.get("bp") else "icon") for g in groups for p in g["rows"]])
    return dict(tab=tab, q=q, found=found, low=low, now=utcnow(),
                hulls=hulls, n_missing=sum(1 for n, _b in tiles if n == 0),
                n_out=sum(1 for n, _b in tiles if n == 0), n_b3=sum(1 for n, b in tiles if b == 3 and n), n_b2=sum(1 for _n, b in tiles if b == 2), n_b1=sum(1 for _n, b in tiles if b == 1), n_low=sum(1 for n, b in tiles if n and b),
                groups=groups, n_comp=sum(g["have"] for g in groups if g["label"] == svc.COMPONENTS), n_parts=sum(len(g["rows"]) for g in groups),
                contracts=cc.contracts(db) if tab == "containers" else [], history=cc.history_by_contract(db) if tab == "overview" else [], who=who, linked=cc.has_scope(db, who),
                cstatus=cc.status(db).partition("|")[2],
                boxes=svc.boxes(db), pastes=svc.paste_log(db) if tab == "containers" else None, cats=svc.cats(db), th=svc.thresholds(db), alert_on=svc.alert_flags(db), mute=svc.muted(db),
                alert_items=svc.alert_items(hulls, groups), attention=svc.attention(db, hulls, groups),
                cat_items=svc.category_items(db),
                cooking=svc.cooking(db) if tab == "overview" else {},
                marks=orchard.marked(db) if tab == "overview" else {}, admin_log=orchard.admin_log(db) if tab == "overview" else [],
                vis=orchard.visibility(db, hulls, groups))


@router.get("")
def page(request: Request, tab: str = "overview", q: str = "", db: Session = Depends(get_db, scope="function")):
    if tab == "parts":          # old links
        tab = "overview"
    if tab == "users":
        from sqlalchemy import func
        from app.models import OrchardOrder
        orders = {cid: (int(n), last) for cid, n, last in db.execute(
            select(OrchardOrder.character_id, func.count(OrchardOrder.id), func.max(OrchardOrder.created_at))
            .group_by(OrchardOrder.character_id))}
        return render(request, "cherry_users.html", tab=tab, now=utcnow(), boxes=svc.boxes(db), low=svc.critical(db),
                      members=orchard.members(db), orders=orders, orchard_rules=orchard.rules_text(db),
                      orchard_stock=orchard.show_stock(db), orchard_ready=get_settings().orchard_ready,
                      orchard_closed=orchard.closed(db), n_requests=orchard.pending_count(db),
                      orchard_corp=orchard.corp(db), orchard_url=get_settings().orchard_root)
    if tab == "copiers":
        days = request.query_params.get("days", "30")
        days = int(days) if days.isdigit() and int(days) in orchard.COPIER_DAYS else 30
        rows = orchard.copiers(db, days)
        return render(request, "cherry_copiers.html", tab=tab, now=utcnow(), days=days, periods=orchard.COPIER_DAYS, rows=rows,
                      boxes=svc.boxes(db), low=svc.critical(db), n_requests=orchard.pending_count(db),
                      n_users=len(orchard.members(db)), orchard_corp=orchard.corp(db),
                      copy_on=bool(db.scalar(select(Corporation.corporation_id).where(Corporation.copy_jobs.is_(True)))))
    if tab not in TABS:
        tab = "overview"
    ctx = page_ctx(db, "overview" if tab == "requests" else tab, q)
    if tab == "requests":
        ctx.update(tab="requests", groups=[], hulls=[])
    return render(request, "cherry.html", **ctx,
                  chars=list(db.scalars(select(Character).order_by(Character.name))),
                  requests=orchard.requests(db) if tab == "requests" else [], n_requests=orchard.pending_count(db),
                  fill=orchard.ItemOrder(db) if tab == "requests" else None,
                  n_users=len(orchard.members(db)),
                  orchard_corp=orchard.corp(db), orchard_stock_of={it["id"]: it["stock"] for it in orchard.catalog(db)} if tab == "requests" and orchard.pending_count(db) else {})


@router.post("/boxes")
async def add_boxes(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    made, dup = svc.add_boxes(db, str(form.get("names", "")))
    db.commit()
    flash(request, f"Added {made} container{'s' if made != 1 else ''}." + (f" {dup} already existed." if dup else "")
          if made or dup else "No names found.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


def _shown(change: dict) -> dict:
    """A change as the container's row shows it: the coloured words, and the first lines for the hover."""
    return {"parts": change["parts"], "lines": change["lines"][:14], "rest": max(0, len(change["lines"]) - 14),
            "text": change["text"], "units": change["units_in"] - change["units_out"]}


@router.post("/fill")
async def fill(request: Request, db: Session = Depends(get_db, scope="function")):
    """Paste what one container holds (the container is created if the name is new)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    box = svc.box_named(db, str(form.get("name", "")))
    if box is None:
        flash(request, "Give the container a name.")
        return RedirectResponse("/cherry?tab=containers", status_code=303)
    who = (request.session.get("user") or {}).get("name") or ""
    held = svc.held(box)                              # what it held, to say (and keep) what this changed
    if str(form.get("do", "")) == "empty":            # "Empty it": everything was moved out
        svc.empty_box(db, box)
        changed = svc.paste_change(db, held, {})
        svc.log_paste(db, box, changed, who)
        db.commit()
        msg = f"{box.name} is empty now."
        if request.headers.get("x-requested-with") == "fetch":
            return JSONResponse({"ok": True, "empty": True, "msg": msg, "changed": _shown(changed),
                                 "row": {"name": box.name, "kinds": 0, "units": 0, "copies": 0}})
        flash(request, msg)
        return RedirectResponse("/cherry?tab=containers", status_code=303)
    kinds, units, bad = svc.fill_box(db, box, str(form.get("text", "")))
    changed = svc.paste_change(db, held, svc.held(box)) if kinds else None
    if changed:
        svc.log_paste(db, box, changed, who)
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        # Saved in place from the Containers table, so it keeps its page and sort.
        row = next((b for b in svc.boxes(db) if b["id"] == box.id), None)
        msg = (f"{box.name}: {kinds} item type{'s' if kinds != 1 else ''}, {units:,} units saved."
               + (f" Not recognised: {', '.join(bad[:5])}{'…' if len(bad) > 5 else ''}." if bad else "")
               if kinds else f"Nothing recognised in that paste, so {box.name} was left as it was.")
        return JSONResponse({"ok": bool(kinds), "msg": msg, "changed": changed and _shown(changed), "row": row and {
            "name": row["name"], "kinds": row["kinds"], "units": row["units"], "copies": row["copies"]}})
    if kinds:
        flash(request, f"{box.name}: {kinds} item type{'s' if kinds != 1 else ''}, {units:,} units saved."
              + (f" Not recognised: {', '.join(bad[:5])}{'…' if len(bad) > 5 else ''}." if bad else ""))
    else:
        flash(request, f"Nothing recognised in that paste, so {box.name} was left as it was.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/boxes/exclude")
async def exclude_box(request: Request, db: Session = Depends(get_db, scope="function")):
    """Leave a container out of the numbers, or count it again. It stays searchable."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    box = svc.set_excluded(db, int(form.get("id", 0) or 0), str(form.get("excluded", "")) == "1")
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":      # saved in place: the table keeps its page and sort
        return JSONResponse({"ok": box is not None, "excluded": bool(box and box.excluded),
                             "msg": "" if box is None else (f"{box.name} is left out of the numbers; it stays searchable."
                                                            if box.excluded else f"{box.name} counts again.")})
    if box is not None:
        flash(request, f"{box.name} is left out of the numbers; it stays searchable." if box.excluded
              else f"{box.name} counts again.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/boxes/remove")
async def remove_box(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.remove_box(db, int(form.get("id", 0) or 0))
    db.commit()
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/settings")
async def settings(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    before = svc.thresholds(db)
    svc.save_settings(db, form)
    orchard.log_thresholds(db, before, svc.thresholds(db), (request.session.get("user") or {}).get("name") or "Admin")
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse("/cherry", status_code=303)


USERS = "/cherry?tab=users"


@router.post("/orchard-settings")
async def orchard_settings(request: Request, db: Session = Depends(get_db, scope="function")):
    """The Orchard page's own settings (the pull-out on Orchard Users): who may sign in, whether
    members see stock numbers, and the copy sizes."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    orchard.save_rules(db, str(form.get("orchard_rules", "")))
    svc._put(db, orchard.SHOW_STOCK_KEY, form.get("orchard_stock") == "1")
    err = await orchard.set_corp(db, str(form.get("orchard_corp", "")))
    db.commit()
    flash(request, err or "Saved.", "error" if err else "ok")
    return RedirectResponse(USERS, status_code=303)


@router.post("/orchard-open")
def orchard_open(request: Request, csrf: str = Form(""), open: int = Form(1), db: Session = Depends(get_db, scope="function")):
    """The Orchard page card on Orchard Users: open the corp mates' page, or close it (everyone
    who visits gets the Closed page; nobody is signed out, so opening it again is instant)."""
    require_csrf(request, csrf)
    orchard.set_closed(db, not open)
    db.commit()
    flash(request, "Orchard page is on." if open else "Orchard page is off: visitors see the Closed page.")
    return RedirectResponse(USERS, status_code=303)


@router.post("/users")
async def users(request: Request, db: Session = Depends(get_db, scope="function")):
    """Orchard Users: each person's role, or take them off the list (they can sign in again
    while they are still in the corporation, as a member)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    changed = 0
    for m in orchard.members(db):
        role = str(form.get(f"role_{m.character_id}", ""))
        if role == "remove":
            orchard.remove_member(db, m.character_id)
            changed += 1
        elif role in ("member", "officer") and role != m.role:
            orchard.set_role(db, m.character_id, role)
            changed += 1
    db.commit()
    flash(request, f"{changed} change{'s' if changed != 1 else ''} saved." if changed else "Nothing changed.")
    return RedirectResponse(USERS, status_code=303)


@router.post("/alerts")
async def alerts(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.save_alerts(db, form)
    db.commit()
    flash(request, "Alerts saved.")
    return RedirectResponse("/cherry", status_code=303)


@router.post("/alerts/item")
async def alerts_item(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    tid = str(form.get("type_id", ""))
    if not tid.isdigit():
        return JSONResponse({"ok": False}, status_code=400)
    svc.mute_item(db, int(tid))
    db.commit()
    return JSONResponse({"ok": True})


@router.post("/alerts/category")
async def alerts_category(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    key = str(form.get("cat", ""))
    if not key.startswith(("hull:", "part:")):
        return JSONResponse({"ok": False}, status_code=400)
    now = svc.toggle_mute_cat(db, key)
    db.commit()
    return JSONResponse({"ok": True, "muted": now})


@router.get("/report.json")
def report_parts(db: Session = Depends(get_db, scope="function")):
    """The report in pieces: the pop-up builds the text from them as its buttons are clicked."""
    return JSONResponse(svc.report_parts(db))


@router.get("/report.txt", response_class=PlainTextResponse)
def report(marked: int = 0, db: Session = Depends(get_db, scope="function")):
    return svc.report(db, marked=bool(marked))


@router.get("/export.txt", response_class=PlainTextResponse)
def export(db: Session = Depends(get_db, scope="function")):
    return svc.export_text(db)


def export_answer(db: Session, what: str, fmt: str):
    """One export for the pop-up (.json) or as a file to keep (.txt, .csv: sent as a download,
    so the page you are on stays as it is). Also the Orchard's officer view."""
    from fastapi import HTTPException
    if what not in svc.EXPORTS or fmt not in ("json", "txt", "csv"):
        raise HTTPException(404)
    table = svc.export_table(db, what)
    if fmt == "json":
        return JSONResponse(table, headers={"Cache-Control": "no-store"})
    body = table["text"] if fmt == "txt" else svc.export_csv(table)
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8" if fmt == "txt" else "text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{table["file"]}.{fmt}"',
                                      "Cache-Control": "no-store"})


@router.get("/export/{what}.{fmt}")
def export_as(what: str, fmt: str, db: Session = Depends(get_db, scope="function")):
    return export_answer(db, what, fmt)


_tasks: set = set()


@router.post("/contracts/char")
async def contract_char(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if str(form.get("character_id", "")).isdigit():
        cc.choose(db, int(form["character_id"]))
        db.commit()
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/contracts/sync")
async def contract_sync(request: Request, csrf: str = Form("")):
    require_csrf(request, csrf)
    task = asyncio.get_running_loop().create_task(cc.sync_contracts())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    flash(request, "Reading contracts now. Refresh in a moment.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/contracts/{contract_id}/undo")
async def contract_undo(request: Request, contract_id: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    cc.undo(db, contract_id)
    db.commit()
    flash(request, "Undone: those copies are back in the stock.")
    return RedirectResponse("/cherry", status_code=303)


@router.post("/contracts/{contract_id}/redo")
async def contract_redo(request: Request, contract_id: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    cc.redo(db, contract_id)
    cc.record_history(db)
    db.commit()
    flash(request, "Counting that contract again.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.get("/contracts/{contract_id}")
def contract_detail(request: Request, contract_id: int, db: Session = Depends(get_db, scope="function")):
    from fastapi import HTTPException
    d = cc.detail(db, contract_id)
    if d is None:
        raise HTTPException(404)
    return render(request, "cherry_contract.html", c=d, now=utcnow(), moves=cc.history_by_contract(db, contract_id))


@router.post("/requests/{order_id}")
async def decide_request(request: Request, order_id: int, db: Session = Depends(get_db, scope="function")):
    """Fill, decline or reopen a corp mate's blueprint request."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    o = orchard.decide(db, order_id, str(form.get("status", "")), str(form.get("reply", "")))
    db.commit()
    if o is not None:
        flash(request, f"Request #{o.id} from {o.name}: {o.status}.")
    return RedirectResponse("/cherry#requests", status_code=303)


@router.post("/hide")
async def hide(request: Request, db: Session = Depends(get_db, scope="function")):
    """The eye on a category or a tile: kept off the members' page (or shown again)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    who = (request.session.get("user") or {}).get("name") or "Admin"
    try:
        hidden = orchard.set_hidden(db, str(form.get("key", "")), form.get("hidden") == "1", who)
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "hidden": hidden})


@router.post("/mark-category")
async def mark_category(request: Request, db: Session = Depends(get_db, scope="function")):
    """⊘ on a category title: every blueprint in it unavailable (or available again)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    who = (request.session.get("user") or {}).get("name") or "Admin"
    off = form.get("unavailable") == "1"
    try:
        ids = orchard.mark_category(db, str(form.get("cat", "")), off, who)
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "unavailable": off, "by": who, "ids": ids})


@router.post("/mark")
async def mark(request: Request, db: Session = Depends(get_db, scope="function")):
    """⊘ on a tile: unavailable on the Orchard (or available again). Logged with who."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    tid = str(form.get("type_id", ""))
    if not tid.isdigit():
        return JSONResponse({"ok": False}, status_code=400)
    who = (request.session.get("user") or {}).get("name") or "Admin"
    m = orchard.mark(db, int(tid), form.get("unavailable") == "1", who)
    db.commit()
    return JSONResponse({"ok": True, "unavailable": m.unavailable, "by": m.by_name})
