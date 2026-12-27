"""Industry › Build: the one page a build is worked through on, a step at a time
(Plan, Blueprints, Buy, Haul, Build, Sell). Every step shows the same build and the same
figures as the Planner's Build tab; this page only decides which of them is in front of you
and what comes next. Changes post to the routes the Planner and Manufacturing pages use and
come back to the step they were made on."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.web.routes import planner as planner_routes
from app.web.routes.planner import bind_owner, require_user

BASE = "/industry/build"
STEPS = [("plan", "Plan"), ("blueprints", "Blueprints"), ("buy", "Buy"), ("haul", "Haul"),
         ("build", "Build"), ("sell", "Sell")]
KEYS = [k for k, _n in STEPS]

router = APIRouter(prefix=BASE, dependencies=[Depends(require_user), Depends(bind_owner)])


def step_of(referer: str) -> str | None:
    """The workspace page a request came from ("/industry/build/buy"), or None."""
    from urllib.parse import urlparse
    path = urlparse(referer or "").path.rstrip("/")
    if path.startswith(BASE + "/") and path[len(BASE) + 1:] in KEYS:
        return path
    return None


@router.get("")
def first_step():
    return RedirectResponse(BASE + "/plan", status_code=307)


@router.get("/{step}")
async def page(step: str, request: Request, db: Session = Depends(get_db)):
    if step not in KEYS:
        raise HTTPException(404)
    i = KEYS.index(step)
    extra = {"tab": "workspace", "step": step, "steps": STEPS,
             "prev_step": STEPS[i - 1] if i else None, "next_step": STEPS[i + 1] if i + 1 < len(STEPS) else None}
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(planner_routes._build_page, loop, request, db, "industry_build.html", extra)
