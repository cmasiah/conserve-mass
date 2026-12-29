"""Industry › Build's forms: the build list, its plan, saved projects and settings. (They kept
the address of the Manufacturing page they grew up under; that page itself is gone.)

One router, put together from a module per area (routes are added in the order they always
were, so matching is unchanged):

    _common    who owns the build, form parsing, redirects, never-build rules
    money      sales, fees, shipping, the price list and the shopping list
    plan       build tree, buy list, finals, build order, job sheet, scale check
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
from app.web.routes.manufacturing.plan import (  # noqa: F401
    COMMON_BUY_SWITCHES, _build_order, _buy_list, _job_sheet, _plan_view, _prefer, scale_check)

router = APIRouter(dependencies=[Depends(require_user), Depends(bind_owner)])
for _part in (page, rows, planning, projects, settings):
    router.include_router(_part.router, prefix=BASE)
