"""Lookups a page starts and does not wait for: Jita prices and the home market's orders,
fetched on the event loop after the page is drawn. One lookup at a time for each item."""
import asyncio

from sqlalchemy.orm import Session

_tasks: set = set()


def spawn(loop: asyncio.AbstractEventLoop, make_coro) -> None:
    """Start a background job on the event loop from a worker thread and keep a reference."""
    def start():
        t = loop.create_task(make_coro())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    loop.call_soon_threadsafe(start)


_fetching: dict[str, set[int]] = {}        # kind of lookup -> the items a fetch under way is getting


def fetch_once(loop: asyncio.AbstractEventLoop, kind: str, ids: set[int], fetch) -> None:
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
    spawn(loop, run)


def fetch_home_orders(loop: asyncio.AbstractEventLoop, db: Session, res, s: dict) -> None:
    """Have the home (Fountain) market's sell orders kept for what this build buys. Nothing
    is fetched here: the scheduler reads them in the background (market.refresh_home_depth_due),
    so a page load never waits on ESI or calls it."""
    from app.services import market as market_svc
    ids = set(res.before.need) | set(res.plan.buy) | set(res.sell or {})
    if market_svc.queue_home_depth(db, ids, s):
        # something new on the list: let the job look now and not at its next turn. It
        # still reads at most once in ten minutes, however many pages ask.
        spawn(loop, market_svc.refresh_home_depth_due)


def fetching() -> bool:
    """A background lookup the page started is still under way."""
    return any(_fetching.values())


def refresh_jita(loop: asyncio.AbstractEventLoop, ids: set[int]) -> None:
    """Fetch Jita prices in the background (after this request's writes are done)."""
    from app.services import prices
    fetch_once(loop, "prices", ids, lambda mine: prices.ensure(mine))
