"""Industry › Manufacturing: shared by every Manufacturing route: who owns the build, form parsing, redirects."""
from app.models import MfgProject
from app.services import mfg
from app.services import mfg_supply as supply
from app.services import owner
from app.utils import parse_amount
from app.web.templating import flash
from datetime import timedelta
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.orm import Session
import asyncio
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

_tasks: set = set()
BASE = "/industry/manufacturing"


def _back(request: Request, tab: str = "", anchor: str = "") -> RedirectResponse | JSONResponse:
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    from app.web.routes.workspace import step_of
    came = step_of(request.headers.get("referer") or "")
    if came:                                   # saved from a step of the build workspace: back to it
        return RedirectResponse(came, status_code=303)
    url = BASE + (f"?tab={tab}" if tab else "") + (f"#{anchor}" if anchor else "")
    return RedirectResponse(url, status_code=303)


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


PRICE_MAX_AGE = timedelta(hours=1)


def _spawn(loop: asyncio.AbstractEventLoop, make_coro) -> None:
    """Start a background job on the event loop from a worker thread and keep a reference."""
    def start():
        t = loop.create_task(make_coro())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    loop.call_soon_threadsafe(start)


_fetching: dict[str, set[int]] = {}        # kind of lookup -> the items a fetch under way is getting


def _fetch_once(loop: asyncio.AbstractEventLoop, kind: str, ids: set[int], fetch) -> None:
    """Start a background lookup for these items, less the ones a lookup already under way is
    getting: a page drawn again while prices are on their way doesn't ask for them twice."""
    ids = set(ids)
    if not ids:
        return

    async def run():                             # on the event loop, so the bookkeeping needs no lock
        busy = _fetching.setdefault(kind, set())
        mine = ids - busy
        if not mine:
            return
        busy |= mine
        try:
            await fetch(mine)
        finally:
            busy -= mine
    _spawn(loop, run)


def fetch_home_orders(loop: asyncio.AbstractEventLoop, db: Session, res, s: dict) -> None:
    """Have the home (Fountain) market's sell orders kept for what this build buys. Nothing
    is fetched here: the scheduler reads them in the background (market.refresh_home_depth_due),
    so a page load never waits on ESI or calls it."""
    from app.services import market as market_svc
    ids = set(res.before.need) | set(res.plan.buy) | set(res.sell or {})
    if market_svc.queue_home_depth(db, ids, s):
        # something new on the list: let the job look now and not at its next turn. It
        # still reads at most once in ten minutes, however many pages ask.
        _spawn(loop, market_svc.refresh_home_depth_due)


def fetching() -> bool:
    """A background lookup the page started is still under way."""
    return any(_fetching.values())


def _refresh_prices(loop: asyncio.AbstractEventLoop, ids: set[int]) -> None:
    """Fetch Jita prices in the background (after this request's writes are done)."""
    from app.services import prices
    _fetch_once(loop, "prices", ids, lambda mine: prices.ensure(mine))

def _isk_amount(text: str) -> float | None:
    v = parse_amount(text)
    return v if v else None

def _isk_text(v: float) -> str:
    for div, suf in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
        if v >= div:
            return f"{v / div:g}{suf}"
    return f"{v:g}"

# What a new build starts without; everything else (stock choice, hubs, hauling,
# capital ME/TE...) carries over.
BUILD_KEYS = ("rows", "buy", "overrides", "project_id", "price_skip", "slot_off",
              "tasks", "assign", "no_haul", "make_total", "buy_qty", "began", "build_id")


def same_build(a: dict, b: dict) -> bool:
    """Whether two builds hold the same thing: the list and every choice made on it. Which
    saved project a list came from, when it was put together, the started build it belongs
    to, and what a page adds for its own use (keys starting with an underscore), do not count."""
    import json
    skip = ("project_id",) + mfg.LIST_MARKS

    def plain(d: dict) -> str:
        return json.dumps({k: v for k, v in (d or {}).items() if k not in skip and not str(k).startswith("_")},
                          sort_keys=True, default=str)
    return plain(a) == plain(b)


def keep_unsaved(db: Session, draft: MfgProject) -> str | None:
    """Before the list is replaced or emptied: when it holds something no saved project has
    (never saved, or changed since), save it as a project of its own, so opening another
    project or starting a new build cannot lose work. Returns the kept project's name."""
    from app.db import utcnow
    data = mfg.project_data(draft)
    if not data.get("rows"):
        return None
    src = _mine(db, data.get("project_id"))
    if src is not None and src.is_draft:
        src = None
    if src is not None and same_build(data, mfg.project_data(src)):
        mark_source(db, draft)                # the project remembers the build it was started as
        return None
    now = utcnow()
    from app.services import planner
    mine = planner.own(db, data)              # a started build keeps its own name
    name = f"{mine['name'] if mine else (src.name if src is not None else 'Unsaved list')} (kept {now:%d %b %H:%M})"[:120]
    db.add(MfgProject(name=name, owner_id=owner.current(), data=draft.data, created_at=now, updated_at=now))
    db.flush()
    return name


def mark_source(db: Session, draft: MfgProject) -> None:
    """Copy the list's marks (when it began, the started build it belongs to) into the saved
    project it came from, when that project still holds the same list: opening the project
    again then opens that build, with its own stock counted for it."""
    data = mfg.project_data(draft)
    src = _mine(db, data.get("project_id"))
    if src is None or src.is_draft:
        return
    kept = mfg.project_data(src)
    if not same_build(data, kept) or all(kept.get(k) == data.get(k) for k in mfg.LIST_MARKS):
        return
    for k in mfg.LIST_MARKS:
        if data.get(k):
            kept[k] = data[k]
        else:
            kept.pop(k, None)
    import json
    src.data = json.dumps(kept)               # its saved time stays: the list did not change


def typed_amounts(data: dict, buffered: dict[int, int]) -> dict[int, int]:
    """The shopping list's amounts, with the ones typed by hand on the Buy step put over
    the worked-out ones (extra % and rounding). Only items still on the list count."""
    out = dict(buffered)
    for t, q in (data.get("buy_qty") or {}).items():
        if str(t).isdigit() and int(t) in out and int(q) > 0:
            out[int(t)] = int(q)
    return out


def _mine(db: Session, pid) -> MfgProject | None:
    """A saved project, only if it's yours."""
    p = db.get(MfgProject, int(pid)) if pid else None
    return p if p is not None and p.owner_id == owner.current() else None

def _resolve_rule(db: Session, name: str) -> str | None:
    """An item or group name (any case) -> a rule entry: the group name, or "t<type id>"."""
    from app.models import SdeGroup, SdeType
    n = " ".join(name.split())
    if not n:
        return None
    tries = [n.lower()] + ([n.lower()[:-1]] if len(n) > 3 and n.lower().endswith("s") else [])
    for low in tries:                       # "Fuel Blocks" finds the "Fuel Block" group
        g = db.scalar(select(SdeGroup.name).where(func.lower(SdeGroup.name) == low))
        if g:
            return g
        t = db.scalar(select(SdeType.type_id).where(func.lower(SdeType.name) == low))
        if t:
            return f"t{t}"
    return None


def never_matches(db: Session, entries) -> list[dict]:
    """Per Never-build entry: its label and how many buildable items it covers."""
    hits = supply.rule_matches(list(entries or []), mfg.recipe_labels(db))
    for h in hits:
        h["label"] = rule_label(db, h["entry"])
    return hits


def rule_label(db: Session, entry: str) -> str:
    if entry.startswith("t") and entry[1:].isdigit():
        return mfg.names(db, {int(entry[1:])}).get(int(entry[1:]), entry)
    return entry
