"""Cherry Repository: another corp's blueprint copies and hangar stock, on a page of its own."""
import asyncio

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import CherryAsset, CherryBlueprint, Character, Setting
from app.security import require_csrf, require_user
from app.services import cherry as svc
from app.web.templating import flash, render

router = APIRouter(prefix="/cherry", dependencies=[Depends(require_user)])
_tasks: set[asyncio.Task] = set()
TABS = ("blueprints", "hulls", "parts", "setup")


@router.get("")
def page(request: Request, tab: str = "blueprints", q: str = "", kind: str = "all",
         db: Session = Depends(get_db)):
    cid = svc.character_id(db)
    pilot = db.get(Character, cid) if cid else None
    st = svc.status(db)
    if tab not in TABS or (pilot is None and tab not in ("setup", "parts")):
        tab = "setup" if pilot is None else "blueprints"
    lines, total = svc.blueprint_lines(db, q, kind) if tab == "blueprints" else ([], 0)
    hulls = svc.hull_groups(db) if tab == "hulls" else []
    items = svc.parts(db) if tab == "parts" else []
    low = svc.low_parts(db)
    n_bp = sum(1 for _ in db.scalars(select(CherryBlueprint.item_id))) if pilot else 0
    return render(request, "cherry.html", tab=tab, pilot=pilot, status=st, q=q, kind=kind,
                  lines=lines, total=total, hulls=hulls, parts=items, low=low, n_bp=n_bp,
                  cats=svc.cats(db), unsorted=svc.UNSORTED, divnames=svc.division_names(db),
                  watched=svc.watched_divisions(db), now=utcnow(),
                  cat_min=svc._get(db, svc.CAT_MIN_KEY, {}),
                  boxes=svc.containers(db) if tab == "parts" else [])


@router.post("/sync")
async def sync_now(request: Request, csrf: str = Form(""), back: str = Form("/cherry")):
    require_csrf(request, csrf)
    task = asyncio.get_running_loop().create_task(svc.sync_cherry())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    flash(request, "Checking ESI now. Refresh in a moment.")
    return RedirectResponse(back if back.startswith("/cherry") else "/cherry", status_code=303)


@router.post("/divisions")
async def divisions(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.set_divisions(db, [int(x) for x in form.getlist("div") if str(x).isdigit()])
    db.commit()
    flash(request, "Watched divisions saved.")
    return RedirectResponse("/cherry?tab=setup", status_code=303)


@router.post("/rules")
async def rules(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.save_rules(db, {k: v for k, v in form.items() if k != "csrf"})
    db.commit()
    flash(request, "Saved.")
    back = str(form.get("back", "parts"))
    return RedirectResponse(f"/cherry?tab={back if back in TABS else 'parts'}", status_code=303)


@router.post("/stop")
def stop(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    db.execute(delete(Setting).where(Setting.key == svc.CHAR_KEY))
    db.execute(delete(CherryBlueprint))
    db.execute(delete(CherryAsset))
    db.commit()
    flash(request, "Cherry Repository stopped and its data cleared.")
    return RedirectResponse("/cherry?tab=setup", status_code=303)


@router.post("/containers")
async def add_container(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    n, bad = svc.import_container(db, str(form.get("label", "")), str(form.get("text", "")))
    db.commit()
    flash(request, f"Saved {n} item type{'s' if n != 1 else ''}." + (f" Not recognised: {', '.join(bad[:5])}." if bad else "")
          if n else "Nothing recognised in that paste.")
    return RedirectResponse("/cherry?tab=parts", status_code=303)


@router.post("/containers/remove")
async def remove_container(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.remove_container(db, str(form.get("label", "")))
    db.commit()
    return RedirectResponse("/cherry?tab=parts", status_code=303)
