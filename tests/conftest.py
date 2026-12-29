import os
import tempfile

import pytest

# Must be set before app.db is imported (engine is created at import time).
# Under pytest-xdist every worker is its own process and inherits the parent's environment,
# so a plain setdefault would make them all share one SQLite file: each worker gets a folder
# of its own. (A serial run has no PYTEST_XDIST_WORKER and keeps the old behaviour.)
if os.environ.get("PYTEST_XDIST_WORKER"):
    os.environ["CONFIG_DIR"] = tempfile.mkdtemp(prefix="cmass-test-")
else:
    os.environ.setdefault("CONFIG_DIR", tempfile.mkdtemp(prefix="cmass-test-"))
os.environ.setdefault("TOKEN_ENCRYPTION_KEY", "x2Qx9yN0S2H5nM6b3m3Hk2pZ6x8oYyq0yX9W1kq3l2A=")


@pytest.fixture()
def db():
    from app import models  # noqa: F401
    from app.db import Base, SessionLocal, engine
    from app.models import Corporation

    from app.services import jump, mfg, prefs
    prefs.invalidate()
    jump.clear_system_index()       # in-memory lookups must not outlive a test's database
    mfg.clear_caches()
    from app.web import templating
    templating.forget_hulls()       # the page background's hull list is cached for an hour
    from app.services import orchard
    orchard.forget_closed()
    from app.esi import client as _esi
    _esi.clear_pause()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session = SessionLocal()
    session.add(Corporation(corporation_id=98000001, name="Conserve Mass", ticker="CMASS",
                            is_tracked=True, is_home=True))
    session.commit()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _no_downtime_pause(monkeypatch):
    """ESI calls pause through daily downtime; tests run at any hour, so not here."""
    from app.esi import client as esi_client
    monkeypatch.setattr(esi_client, "DOWNTIME_PAUSE", False)


@pytest.fixture(autouse=True)
def _sessions_not_rechecked(monkeypatch):
    """Most tests sign in as a character that was never stored. The periodic check of a
    session against the database has its own tests (test_audit_batch1.py)."""
    from app import security
    monkeypatch.setattr(security, "session_still_valid", lambda user: True)


@pytest.fixture(autouse=True)
def _no_esi_pause_left_over():
    """A "slow down" from one test's fake ESI must not make the next test wait."""
    from app.esi import client
    client.clear_pause()
    from app.services.hauling_v2 import discord_quotes, tickets
    discord_quotes.clear_limits()
    from app.services import cherry_contracts
    cherry_contracts.forget_relevance()
    tickets._opened_at.clear()
    from app.services import prices
    prices.forget_waits()           # "Jita was down a minute ago" must not stop the next test's price read
    from app.services import needs_you
    needs_you.forget()              # Home's list is kept for a moment: never across tests
    from app.web import templating
    templating.forget_ingame()      # "can anyone take the in-game buttons" is kept for half a minute
    from app.services import game_feeds
    game_feeds.forget_online()      # who has a client running is kept for a minute
    from app.web.routes import assets as assets_routes
    assets_routes.forget_lines()    # the Assets page keeps its item list for a minute
    yield
    client.clear_pause()


def step_for(plan, type_id):
    """The job line for one item in a worked-out build, or None when it isn't made."""
    return next((s for s in plan.steps if s.type_id == type_id and s.row is None), None)
