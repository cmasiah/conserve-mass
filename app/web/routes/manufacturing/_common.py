"""Industry › Manufacturing: shared by every Manufacturing route: who owns the build, form parsing, redirects."""
from app.services import mfg
from app.services import owner
from app.utils import parse_amount
from app.services.build_parts import keep_unsaved, own_project as _mine, resolve_rule as _resolve_rule, rule_label, typed_amounts  # noqa: F401 (routes and tests take them from here)
from app.services.background import _tasks  # noqa: F401
from app.web.templating import flash
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
import math


async def bind_owner(request: Request) -> None:
    """Builds and tasks belong to the account of whoever is logged in."""
    from app.services import accounts
    user = request.session.get("user") or {}
    aid = user.get("account_id") or ""
    if not aid and user.get("character_id"):
        from app.db import SessionLocal
        with SessionLocal() as db:
            aid = accounts.ensure(db, int(user["character_id"]))
            db.commit()
        request.session["user"] = {**user, "account_id": aid}
    owner.bind(aid)
    if aid and not owner._claimed:
        from app.db import SessionLocal
        with SessionLocal() as db:
            owner.claim_legacy(db, aid)

BASE = "/industry/manufacturing"


def _back(request: Request, tab: str = "", anchor: str = "") -> RedirectResponse | JSONResponse:
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    from app.web.routes.workspace import step_of
    came = step_of(request.headers.get("referer") or "")
    if came:                                   # saved from a step of the build workspace: back to it
        return RedirectResponse(came, status_code=303)
    # No page to go back to was named (no referer): the Build page, or its Settings or Prices.
    from app.web.routes.manufacturing.page import MOVED
    return RedirectResponse(MOVED.get(tab, "/industry/build") + (f"#{anchor}" if anchor and tab in MOVED else ""), status_code=303)


def _int(v, default=None):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _float(v) -> float | None:
    """A number someone typed. "inf", "nan" and numbers too big to hold are not numbers here."""
    try:
        f = float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _split_days(vals: dict, form) -> None:
    """Split-over-days settings: a number of days, or blank / 0 to turn it off."""
    for k in ("reaction_split_days", "mfg_split_days"):
        if k in form:
            v = _float(form.get(k))
            vals[k] = round(max(0.0, min(v, 30.0)), 2) if v else 0.0


def _units(v) -> int | None:
    """'10', '1,000', '2.5k', '1m' -> a whole number."""
    n = parse_amount(v)
    return None if n is None else int(n)


def too_big(request: Request, db: Session, data: dict) -> bool:
    """True (with the reason shown to the user) when the build list as changed is far too
    large to plan. The caller then leaves the build as it was."""
    msg = mfg.size_problem(db, data)
    if msg:
        flash(request, msg, "error")
        db.rollback()
    return bool(msg)


def _isk_amount(text: str) -> float | None:
    v = parse_amount(text)
    return v if v else None

# What a new build starts without; everything else (stock choice, hubs, hauling,
# capital ME/TE...) carries over.
BUILD_KEYS = ("rows", "buy", "overrides", "project_id", "price_skip", "slot_off",
              "tasks", "assign", "no_haul", "make_total", "buy_qty", "began", "build_id", "spare_sell")

