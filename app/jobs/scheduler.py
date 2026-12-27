"""In-process scheduler (APScheduler). Single container, single worker — keep it that way."""
import asyncio
import functools
import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.db import is_locked_error, session_scope
from app.services.assets import CHECK_MINUTES, sync_assets
from app.services import imgcache
from app.services.backup import run_backup
from app.services.contract_sync import sync_corporation_contracts
from app.services.industry import check_job_alerts, sync_blueprints, sync_jobs, sync_skills
from app.services.notifier import dispatch_pending
from app.services.version import CHECK_EVERY_MIN, version_job

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(job_defaults={"coalesce": True, "max_instances": 1,
                                           "misfire_grace_time": 120})


# Which sync jobs are running and when each last finished, so the Sync Now button can wait
# until the data is really stored (ESI's "pulled" time is stamped before the write).
_running: set[str] = set()
_finished: dict[str, int] = {}
SYNC_GROUPS = {
    "contracts": ("sync_corporation_contracts",),
    "industry": ("sync_skills", "sync_jobs", "sync_blueprints", "sync_assets"),
}


def sync_status(group: str) -> dict:
    """{running, done_ms, now_ms}: done_ms is the oldest "last finished" across the group."""
    names = SYNC_GROUPS.get(group, SYNC_GROUPS["contracts"])
    return {"running": any(n in _running for n in names),
            "done_ms": min(_finished.get(n, 0) for n in names),
            "now_ms": int(datetime.now().timestamp() * 1000)}


def _guarded(fn):
    """A busy database is a passing condition, not a crash: log one line and let the
    next scheduled run pick the work up, instead of a traceback every time."""
    @functools.wraps(fn)
    async def run() -> None:
        _running.add(fn.__name__)
        try:
            await fn()
        except OperationalError as e:
            if not is_locked_error(e):
                raise
            log.warning("%s skipped: database busy (%s); retrying next run", fn.__name__, e.orig)
        finally:
            _running.discard(fn.__name__)
            _finished[fn.__name__] = int(datetime.now().timestamp() * 1000)
    return run


async def _img_prune_job() -> None:
    await asyncio.to_thread(imgcache.prune)


def _dm_prune_sync() -> None:
    from app.services import notifier
    from app.services.hauling_v2 import customer_alerts
    with session_scope() as db:
        n = notifier.prune(db) + customer_alerts.prune(db)
        db.commit()
    if n:
        log.info("Forgot %d old DMs", n)


async def _dm_prune_job() -> None:
    """Your DMs older than 30 days, customers' older than 90: the Logs tab stays readable."""
    await asyncio.to_thread(_dm_prune_sync)


async def _backup_job() -> None:
    await asyncio.to_thread(run_backup)


def _every(**interval) -> IntervalTrigger:
    """An interval with a little randomness (a tenth of it, at most 30s), so the syncs don't
    all go out to CCP on the same second, run after run."""
    jitter = min(30, int(timedelta(**interval).total_seconds() * 0.1))
    return IntervalTrigger(jitter=jitter or None, **interval)


def start() -> None:
    s = get_settings()
    scheduler.add_job(_guarded(sync_corporation_contracts), _every(seconds=s.contract_poll_seconds),
                      id="contract_sync", next_run_time=datetime.now() + timedelta(seconds=10))
    scheduler.add_job(_guarded(dispatch_pending), _every(seconds=20), id="notify_dispatch")
    scheduler.add_job(_backup_job, CronTrigger(hour=4, minute=17), id="db_backup")
    scheduler.add_job(_dm_prune_job, CronTrigger(hour=4, minute=43), id="dm_prune", replace_existing=True)
    scheduler.add_job(_img_prune_job, CronTrigger(hour=4, minute=37), id="img_prune",
                      next_run_time=datetime.now() + timedelta(seconds=20))
    scheduler.add_job(_guarded(version_job), _every(minutes=CHECK_EVERY_MIN), id="version_check",
                      next_run_time=datetime.now() + timedelta(seconds=15))
    # Industry: staggered first runs so a restart doesn't fire everything at once.
    scheduler.add_job(_guarded(sync_skills), _every(minutes=s.industry_skills_poll_minutes),
                      id="industry_skills", next_run_time=datetime.now() + timedelta(seconds=45))
    scheduler.add_job(_guarded(sync_jobs), _every(minutes=s.industry_jobs_poll_minutes),
                      id="industry_jobs", next_run_time=datetime.now() + timedelta(seconds=75))
    scheduler.add_job(_guarded(sync_blueprints),
                      _every(minutes=s.industry_blueprints_poll_minutes),
                      id="industry_blueprints",
                      next_run_time=datetime.now() + timedelta(seconds=105))
    scheduler.add_job(_guarded(sync_assets), _every(minutes=CHECK_MINUTES),      # reads a list when ESI has a new one
                      id="industry_assets", next_run_time=datetime.now() + timedelta(seconds=135))
    from app.services.characters import refresh_corps
    scheduler.add_job(_guarded(refresh_corps), _every(minutes=30), id="char_corps",
                      next_run_time=datetime.now() + timedelta(seconds=45))
    from app.services.cherry_contracts import sync_contracts
    scheduler.add_job(_guarded(sync_contracts), _every(minutes=5), id="cherry_contracts",
                      next_run_time=datetime.now() + timedelta(seconds=165))
    # DB-only: catches jobs finishing between ESI syncs, no ESI calls.
    scheduler.add_job(_guarded(check_job_alerts), _every(minutes=5), id="industry_job_alerts")   # a "job done" DM a few minutes late is fine
    from app.services import mfg, sde
    scheduler.add_job(_guarded(mfg.refresh_public), _every(hours=1), id="mfg_public",
                      next_run_time=datetime.now() + timedelta(minutes=2))
    from app.services import jump as jump_svc
    scheduler.add_job(_guarded(jump_svc.refresh_incursions), _every(minutes=30), id="incursions",
                      next_run_time=datetime.now() + timedelta(minutes=1))
    from app.services.hauling_v2 import linking
    scheduler.add_job(_guarded(linking.refresh_affiliations), _every(hours=3), id="hv2_affiliations",
                      next_run_time=datetime.now() + timedelta(minutes=7))

    async def service_status() -> None:
        from app.discord_bot import bot_posts
        await bot_posts()                                   # status, tickets, alerts buttons, pricing: each on its own

    async def customer_dms() -> None:                       # "your haul was delivered", on its own budget
        from app.services.hauling_v2 import customer_alerts
        await customer_alerts.send_pending()
    async def janice_calls() -> None:                       # write the Janice call counts kept in memory
        from app.db import session_scope
        from app.services import janice_usage
        with session_scope() as db:
            janice_usage.flush(db)
            db.commit()
    scheduler.add_job(_guarded(janice_calls), _every(minutes=5), id="janice_calls")
    scheduler.add_job(_guarded(customer_dms), _every(minutes=1), id="customer_dms",
                      next_run_time=datetime.now() + timedelta(minutes=1))
    scheduler.add_job(_guarded(service_status), _every(minutes=5), id="service_status",
                      next_run_time=datetime.now() + timedelta(minutes=2))
    scheduler.add_job(_guarded(sde.ensure_sde), _every(hours=12), id="mfg_sde",
                      next_run_time=datetime.now() + timedelta(minutes=5))
    # Wallet, market orders, planets (characters linked with the "wallet & PI" scopes) and
    # the alerts built on them and on everything above (DB-only, every 30 minutes).
    from app.services import alerts, market
    scheduler.add_job(_guarded(market.sync_wallets), _every(minutes=60), id="wallets",
                      next_run_time=datetime.now() + timedelta(minutes=3))
    # The mining ledger and the game's own notifications (characters that granted the "game"
    # scopes). ESI renews both every ten minutes; nothing is read between its renewals.
    from app.services import game_feeds
    scheduler.add_job(_guarded(game_feeds.sync_mining), _every(minutes=60), id="mining_ledger",
                      next_run_time=datetime.now() + timedelta(minutes=8))
    scheduler.add_job(_guarded(game_feeds.sync_notifications), _every(minutes=10), id="game_notifications",
                      next_run_time=datetime.now() + timedelta(minutes=5))
    scheduler.add_job(_guarded(market.sync_orders), _every(minutes=20), id="market_orders",
                      next_run_time=datetime.now() + timedelta(minutes=4))
    scheduler.add_job(_guarded(market.sync_planets), _every(minutes=30), id="planets",
                      next_run_time=datetime.now() + timedelta(minutes=6))
    # The home (Fountain) market's sell orders for what builds buy: asked for by the
    # manufacturing pages, read here. Most runs do nothing (see refresh_home_depth_due).
    scheduler.add_job(_guarded(market.refresh_home_depth_due), _every(minutes=5), id="home_depth",
                      next_run_time=datetime.now() + timedelta(minutes=3))
    from app.services import char_contracts
    scheduler.add_job(_guarded(char_contracts.check), _every(minutes=5), id="char_contracts",
                      replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(_guarded(alerts.run), _every(minutes=30), id="alerts",               # its inputs refresh every 20-60 min
                      next_run_time=datetime.now() + timedelta(minutes=8))
    scheduler.start()
    log.info("Scheduler started (contract poll every %ss)", s.contract_poll_seconds)


def shutdown() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)


def trigger_industry_now() -> None:
    for job_id in ("industry_skills", "industry_jobs", "industry_blueprints", "industry_assets", "planets"):
        job = scheduler.get_job(job_id)
        if job:
            job.modify(next_run_time=datetime.now())


def trigger_sync_now() -> None:
    job = scheduler.get_job("contract_sync")
    if job:
        job.modify(next_run_time=datetime.now())
