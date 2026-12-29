"""Industry › Build's forms: the build list, its plan, saved projects and settings. (They kept
the address of the Manufacturing page they grew up under; that page itself is gone.)

One router, put together from a module per area (routes are added in the order they always
were, so matching is unchanged):

    _common    who owns the build, form parsing, redirects
    page       the old page's address, sent on to Industry › Build
    rows       the build list: add and edit rows, steps, buy and stock choices
    planning   hauling, tasks, slots, assignments, hubs, the window, notes
    projects   save, load and delete
    settings   settings, price settings, structures, data refreshes
"""
from fastapi import APIRouter, Depends

from app.security import require_user
from app.web.routes.manufacturing import page, planning, projects, rows, settings
from app.web.routes.manufacturing._common import (  # noqa: F401 (used by tests)
    BASE, _float, _isk_amount, _mine, _units, bind_owner)
from app.services.build_parts import (  # noqa: F401 (tests reach them here)
    build_order as _build_order, job_sheet as _job_sheet, plan_view as _plan_view, prefer as _prefer, scale_check)

router = APIRouter(dependencies=[Depends(require_user), Depends(bind_owner)])
for _part in (page, rows, planning, projects, settings):
    router.include_router(_part.router, prefix=BASE)
