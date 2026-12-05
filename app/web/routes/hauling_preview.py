"""A side-by-side preview of the Hauling dashboard in a different look. Read-only: it asks the live
dashboard handler for its data and shows the same data in hauling_preview.html. Nothing is saved."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.security import require_user
from app.web.templating import templates

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/hauling/preview")
def hauling_preview(request: Request, db: Session = Depends(get_db)):
    from app.web.routes import pages
    live = pages.dashboard(request, db)              # the same context the live page renders with
    ctx = {k: v for k, v in live.context.items() if k != "request"}
    return templates.TemplateResponse(request, "hauling_preview.html", ctx)
