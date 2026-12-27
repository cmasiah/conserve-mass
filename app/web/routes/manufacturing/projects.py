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
from sqlalchemy import select
from sqlalchemy.orm import Session
from fastapi import APIRouter
from app.web.routes.manufacturing._common import _back, _mine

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
    fresh = target is None or target.is_draft
    if fresh:
        target = MfgProject(name=(name.strip() or "Untitled build")[:120], created_at=utcnow(),
                            owner_id=owner.current())
        db.add(target)
    else:
        target.name = (name.strip() or target.name)[:120]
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
    flash(request, f"Saved “{target.name}”.")
    return _back(request)


@router.post("/projects/{pid}/load")
def load_project(request: Request, pid: int, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    p = _mine(db, pid)
    if p is None or p.is_draft:
        raise HTTPException(404)
    d = mfg.draft(db)
    data = mfg.project_data(p)
    data["project_id"] = p.id
    mfg.save_project_data(d, data)
    db.commit()
    flash(request, f"Loaded “{p.name}”. Changes stay here until you save.")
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
