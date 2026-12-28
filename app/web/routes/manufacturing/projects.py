"""Industry › Manufacturing: saved projects: save, load and delete."""
from app.db import get_db
from app.db import utcnow
from app.models import MfgProject
from app.security import require_csrf
from app.services import mfg
from app.services import owner
from app.web.templating import flash
from fastapi import Depends
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.orm import Session
from fastapi import APIRouter
from app.web.routes.manufacturing._common import _back, _mine, keep_unsaved

router = APIRouter()


# ------------------------------------------------------------------ projects

@router.post("/projects/save")
def save_project(request: Request, csrf: str = Form(""), name: str = Form(""),
                 description: str = Form(""), project_id: int = Form(0),
                 db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    d = mfg.draft(db)
    from app.services import mfg_tasks
    target = _mine(db, project_id)
    by_name = False
    if (target is None or target.is_draft) and name.strip():
        # A name that is already saved means that project: saving under it updates it, and
        # never leaves two projects with one name (the newest, when old ones share it).
        target = db.scalars(select(MfgProject).where(MfgProject.owner_id == owner.current(), MfgProject.is_draft.is_(False),
                                                     func.lower(MfgProject.name) == name.strip().lower())
                            .order_by(MfgProject.updated_at.desc())).first()
        by_name = target is not None
    fresh = target is None or target.is_draft
    if fresh:
        target = MfgProject(name=(name.strip() or "Untitled build")[:120], created_at=utcnow(),
                            owner_id=owner.current())
        db.add(target)
    else:
        target.name = target.name if by_name else (name.strip() or target.name)[:120]
    target.description = description.strip()
    target.data = d.data
    target.updated_at = utcnow()
    db.flush()
    if fresh:
        mfg_tasks.adopt_unsaved(db, target.id, target.name)
    else:
        mfg_tasks.rename(db, target.id, target.name)
    data = mfg.project_data(d)
    data["project_id"] = target.id
    mfg.save_project_data(d, data)
    db.commit()
    flash(request, f"Saved “{target.name}”." if fresh else f"Updated “{target.name}” with the list.")
    return _back(request)


@router.post("/projects/{pid}/load")
def load_project(request: Request, pid: int, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    p = _mine(db, pid)
    if p is None or p.is_draft:
        raise HTTPException(404)
    d = mfg.draft(db)
    kept = keep_unsaved(db, d)                 # a list with changes no project holds is saved first
    data = mfg.project_data(p)
    data["project_id"] = p.id
    for k in mfg.LIST_MARKS:                    # a saved project is a plain list: it opens as a plan
        data.pop(k, None)
    mfg.save_project_data(d, data)
    db.commit()
    flash(request, f"Opened “{p.name}”." + (f" The list you had is kept as “{kept}”." if kept else "")
          + " Changes stay on the list until you update the project.")
    return _back(request)


@router.post("/projects/{pid}/delete")
def delete_project(request: Request, pid: int, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    p = _mine(db, pid)
    if p is not None and not p.is_draft:
        from app.models import MfgTask
        for t in db.scalars(select(MfgTask).where(MfgTask.project_id == p.id, MfgTask.owner_id == owner.current())):
            db.delete(t)
        db.delete(p)
        db.commit()
        flash(request, f"Deleted “{p.name}”.")
    return _back(request)
