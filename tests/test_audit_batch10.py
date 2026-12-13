"""Audit batch 10 (models, migrations, tests): the login callback, schema drift, test isolation."""
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient


# ------------------------------------------------------------------ T2: the login callback

@pytest.fixture()
def sso_login(db, monkeypatch):
    """A client whose next /auth/callback logs in as whichever character `who` names."""
    from starlette.requests import Request

    from app.db import utcnow
    from app.esi import client as esi
    from app.esi import sso
    from app.main import app

    who = {"id": 501, "name": "Pilot"}

    async def exchange(code):
        return sso.TokenResult("at", "rt", utcnow() + timedelta(minutes=20), who["id"], who["name"], [])

    async def no_esi(*a, **k):
        raise esi.EsiError(503, "offline in tests")

    monkeypatch.setattr(sso, "exchange_code", exchange)
    monkeypatch.setattr(esi, "get", no_esi)
    monkeypatch.setattr(esi, "post", no_esi)

    async def start(request: Request):
        request.session["oauth_state"] = "s1"
        request.session["oauth_profile"] = request.query_params.get("profile", "")
        request.session["stale"] = "from before"
        return {}

    async def peek(request: Request):
        return dict(request.session)

    app.add_api_route("/__test/b10-start", start)
    app.add_api_route("/__test/b10-peek", peek)
    c = TestClient(app)

    def login(cid, name, state="s1", profile=""):
        who.update(id=cid, name=name)
        c.get(f"/__test/b10-start?profile={profile}")
        return c.get(f"/auth/callback?code=x&state={state}", follow_redirects=False)

    yield c, login, lambda: c.get("/__test/b10-peek").json()
    app.router.routes[:] = [r for r in app.router.routes
                            if getattr(r, "path", "") not in ("/__test/b10-start", "/__test/b10-peek")]


def _char(cid):
    from app.db import session_scope
    from app.models import Character
    with session_scope() as s:
        ch = s.get(Character, cid)
        return None if ch is None else (ch.is_admin, ch.account_id)


def test_a_wrong_or_missing_state_is_refused(sso_login):
    c, login, peek = sso_login
    r = login(501, "Pilot", state="forged")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "user" not in peek() and _char(501) is None
    c.get("/__test/b10-start")
    assert c.get("/auth/callback?code=x&state=s1", follow_redirects=False).status_code == 303
    r = c.get("/auth/callback?code=x&state=s1", follow_redirects=False)     # the state is single-use
    assert r.headers["location"] == "/login"


def test_the_first_login_becomes_admin_and_strangers_are_refused_after(sso_login):
    _c, login, peek = sso_login
    r = login(501, "First")
    assert r.headers["location"] == "/"
    assert _char(501)[0] is True and peek()["user"]["character_id"] == 501
    _c.cookies.clear()                                     # signed out
    r = login(502, "Stranger")
    assert r.headers["location"] == "/login" and _char(502) is None


def test_admin_character_ids_decide_alone_when_set(sso_login):
    from app.config import get_settings
    _c, login, peek = sso_login
    get_settings().admin_character_ids = "777"
    try:
        r = login(501, "Not listed")                       # even as the very first login
        assert r.headers["location"] == "/login" and _char(501) is None
        r = login(777, "Listed")
        assert r.headers["location"] == "/" and _char(777)[0] is True
    finally:
        get_settings().admin_character_ids = ""


def test_a_login_gets_a_fresh_session_with_its_account(sso_login):
    _c, login, peek = sso_login
    login(501, "First")
    s = peek()
    assert "stale" not in s and "oauth_state" not in s
    assert s["user"]["account_id"] and s["user"]["account_id"] == _char(501)[1]


def test_linking_while_logged_in_joins_the_account_and_grants_nothing(sso_login):
    _c, login, peek = sso_login
    login(501, "Main")
    acc = peek()["user"]["account_id"]
    r = login(502, "Alt")                                  # not an admin, but linked by a logged-in user
    assert r.headers["location"] == "/characters"
    assert _char(502) == (False, acc)
    assert peek()["user"]["character_id"] == 501           # still logged in as the main


def test_a_character_of_another_account_is_not_taken_over(sso_login, db):
    from app.models import Account, Character
    db.add(Account(id="other", main_character_id=900))
    db.add(Character(character_id=900, name="Theirs", account_id="other"))
    db.commit()
    _c, login, peek = sso_login
    login(501, "Main")
    login(900, "Theirs")
    assert _char(900)[1] == "other"


# ------------------------------------------------------------------ T1: nothing cached outlives a test

def test_slot_names_are_read_from_the_table_only(db):
    """The flaky CI failure: a hull list cached by an earlier test drew the page background,
    whose SVG says preserveAlpha, and "Alpha" not in page failed."""
    from app.web import templating
    from tests.test_industry import test_slots_filters_sorting_and_highlights as slots
    templating._HULLS.update(at=time.time(), ids=[23917], names={"23917": "Nyx · Supercarrier"})
    slots(db)


def test_the_db_fixture_forgets_the_hull_list(db):
    from app.web import templating
    assert templating._HULLS["ids"] == [] and templating._HULLS["at"] == 0.0


# ------------------------------------------------------------------ T3/T4: the migrations make the models' schema

def test_migrated_schema_matches_the_models(tmp_path):
    """Tests build tables from the models; the real database is built by the migrations.
    The two must agree, or a test passes on a schema nobody runs."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine

    from app import models  # noqa: F401
    from app.db import Base
    from tests.test_migrations import alembic
    alembic(tmp_path, "upgrade", "head")
    eng = create_engine(f"sqlite:///{tmp_path / 'conserve-mass.db'}")
    try:
        with eng.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    finally:
        eng.dispose()
    assert diff == [], diff


def test_rolling_back_past_the_cherry_tables_works(tmp_path):
    from tests.test_migrations import alembic
    alembic(tmp_path, "upgrade", "head")
    alembic(tmp_path, "downgrade", "0039_research_rig")
