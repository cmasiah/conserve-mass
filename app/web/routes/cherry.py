"""Cherry Repository: another corp's blueprint copies and parts, kept in containers you paste in."""
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import CherryBox, CherryItem
from app.security import require_csrf, require_user
from app.services import cherry as svc
from app.web.templating import flash, render

router = APIRouter(prefix="/cherry", dependencies=[Depends(require_user)])
TABS = ("overview", "containers")


@router.get("")
def page(request: Request, tab: str = "overview", q: str = "", db: Session = Depends(get_db)):
    if tab == "parts":          # old links
        tab = "overview"
    if tab not in TABS:
        tab = "overview"
    found = svc.find(db, q) if q.strip() else []
    low = svc.low_parts(db)
    groups = svc.part_groups(db) if tab == "overview" else []
    return render(request, "cherry.html", tab=tab, q=q, found=found, low=low, now=utcnow(),
                  hulls=svc.hull_groups(db) if tab == "overview" else [],
                  groups=groups, n_parts=sum(len(g["rows"]) for g in groups),
                  boxes=svc.boxes(db), cats=svc.cats(db), hull_min=svc.hull_min(db),
                  cat_min=svc._get(db, svc.CAT_MIN_KEY, {}))


@router.post("/boxes")
async def add_boxes(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    made, dup = svc.add_boxes(db, str(form.get("names", "")))
    db.commit()
    flash(request, f"Added {made} container{'s' if made != 1 else ''}." + (f" {dup} already existed." if dup else "")
          if made or dup else "No names found.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/fill")
async def fill(request: Request, db: Session = Depends(get_db)):
    """Paste what one container holds (the container is created if the name is new)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    box = svc.box_named(db, str(form.get("name", "")))
    if box is None:
        flash(request, "Give the container a name.")
        return RedirectResponse("/cherry?tab=containers", status_code=303)
    kinds, units, bad = svc.fill_box(db, box, str(form.get("text", "")))
    db.commit()
    if kinds:
        flash(request, f"{box.name}: {kinds} item type{'s' if kinds != 1 else ''}, {units:,} units saved."
              + (f" Not recognised: {', '.join(bad[:5])}{'…' if len(bad) > 5 else ''}." if bad else ""))
    else:
        flash(request, f"Nothing recognised in that paste, so {box.name} was left as it was.")
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/boxes/remove")
async def remove_box(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.remove_box(db, int(form.get("id", 0) or 0))
    db.commit()
    return RedirectResponse("/cherry?tab=containers", status_code=303)


@router.post("/rules")
async def rules(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    svc.save_rules(db, {k: v for k, v in form.items() if k not in ("csrf", "back")})
    db.commit()
    flash(request, "Saved.")
    return RedirectResponse("/cherry", status_code=303)


@router.get("/export.txt", response_class=PlainTextResponse)
def export(db: Session = Depends(get_db)):
    return svc.export_text(db)
