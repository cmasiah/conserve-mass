"""Audit smoke tests: the app starts, nothing is reachable without logging in, forged
or cross-account requests are refused, the money maths holds at its edges, and the ESI
client copes with a flaky network."""
import asyncio
import math

import httpx
import pytest

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_bulk_plan import nomad
from tests.test_haul_plan import _stop, _world

PUBLIC = {"/healthz", "/login", "/auth/login", "/auth/callback", "/logout",
          "/link", "/link/start", "/link/callback"}      # the customer link page (Hauling v2)


# ------------------------------------------------------------------ startup

def test_app_starts_and_reports_healthy(db):
    from fastapi.testclient import TestClient
    from app.config import APP_VERSION
    from app.main import app
    r = TestClient(app).get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok", "version": APP_VERSION}


def test_every_module_imports():
    import importlib
    import pkgutil
    import app
    for mod in pkgutil.walk_packages(app.__path__, "app."):
        importlib.import_module(mod.name)


# ------------------------------------------------------------------ who gets in

def _routes():
    from app.main import app
    return [r for r in app.routes if hasattr(r, "dependant") and not r.path.startswith("/__test")]


def _example(path: str) -> str:
    """A concrete URL for a route pattern: every {parameter} becomes 1."""
    import re
    return re.sub(r"\{[^}]+\}", "1", path)


def test_every_route_but_the_login_ones_requires_a_session(db):
    """Walks the live route table, so a new router that forgets require_user fails here."""
    from fastapi.testclient import TestClient
    from app.main import app
    anon = TestClient(app, follow_redirects=False)
    checked = 0
    for r in _routes():
        if r.path in PUBLIC:
            continue
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            resp = anon.request(method, _example(r.path))
            assert resp.status_code == 303 and resp.headers["location"] == "/login", \
                f"{method} {r.path} answered {resp.status_code} without a login"
            checked += 1
    assert checked > 150


def test_every_post_refuses_a_missing_csrf_token(client):
    for r in _routes():
        if "POST" not in r.methods:
            continue
        resp = client.post(_example(r.path), data={})
        assert resp.status_code in (403, 404, 422), \
            f"POST {r.path} accepted a request with no CSRF token ({resp.status_code})"


def test_a_forged_session_cookie_is_ignored(db):
    """The cookie is signed with SESSION_SECRET, or with a key made up at start when that
    is unset. It must never be a fixed key someone could read in the source."""
    import base64
    import json
    from fastapi.testclient import TestClient
    from itsdangerous import TimestampSigner
    from app import main
    assert main._session_key and main._session_key != "dev-only-insecure"
    assert len(main._session_key) >= 32
    payload = base64.b64encode(json.dumps({"user": {"character_id": 1, "name": "Mallory"}}).encode())
    forged = TimestampSigner("dev-only-insecure").sign(payload).decode()
    c = TestClient(main.app, follow_redirects=False)
    c.cookies.set("cmass_session", forged)
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_responses_carry_the_security_headers(client):
    for path in ("/login", "/healthz", "/static/app.css"):
        h = client.get(path).headers
        assert h["x-frame-options"] == "SAMEORIGIN", path
        assert h["x-content-type-options"] == "nosniff", path
        assert h["referrer-policy"] == "same-origin", path


def test_a_saved_build_belongs_to_its_account(db):
    """Object-level ownership: another account's build can't be opened or its task edited."""
    from app.models import MfgProject
    from app.services import owner
    from app.web.routes.manufacturing import _mine
    theirs = MfgProject(name="Theirs", data="{}", owner_id="acct-b")
    db.add(theirs)
    db.commit()
    owner.bind("acct-a")
    try:
        assert _mine(db, theirs.id) is None
        owner.bind("acct-b")
        assert _mine(db, theirs.id) is theirs
    finally:
        owner.bind("")


def test_logs_download_cannot_leave_the_logs_folder(client):
    for name in ("../conserve-mass.db", "..%2Fconserve-mass.db", "conserve-mass.db"):
        assert client.get(f"/logs/download/{name}").status_code == 404


# ------------------------------------------------------------------ money maths

def test_undercut_is_one_tick_at_four_significant_digits():
    from app.services.mfg_supply import undercut
    assert undercut(41_230_000) == 41_220_000
    assert undercut(9_999) == 9_998
    assert undercut(10_000) == 9_999                 # just under a round number: the finer tick
    assert undercut(1_000_000_000) == 999_900_000
    assert undercut(123.4) == 123.3 and undercut(1.0) == 0.99
    assert undercut(0) is None and undercut(None) is None and undercut(-5) is None


def test_shopping_buffer_never_drifts_up_a_unit():
    from app.services import mfg
    assert mfg.buffered(5, 20) == 6                  # 5 x 1.2 is 6, not 6.000000000000001 -> 7
    assert mfg.buffered(0, 15) == 0 and mfg.buffered(-3, 15) == 0
    assert mfg.buffered(7, 0) == 7 and mfg.buffered(7, -10) == 7
    for qty in range(1, 9):
        for pct in (0, 5, 10, 15, 20, 25, 50):
            got = mfg.buffered(qty, pct)
            exact = math.ceil(round(qty * (100 + pct) / 100, 9))
            assert got == max(qty, exact) or qty * (100 + pct) / 100 >= 10, (qty, pct, got)


def test_trips_are_whole_hulls_with_no_float_drift():
    from app.services import jf_pricing as jp
    cap = jp.HULL_CAPACITY_M3
    assert jp.required_trips(0) == 1 and jp.required_trips(1) == 1
    for n in range(1, 40):
        assert jp.required_trips(cap * n) == n, n            # an exact multiple is n, never n + 1
        assert jp.required_trips(cap * n + 1) == n + 1


def test_material_rounding_and_zero_edges():
    from app.services import mfg_calc as calc
    from app.services.mfg_supply import ship_cost, walk
    assert walk([], 10) == (None, 0, None) and walk([(5.0, 10)], 0) == (None, 0, None)
    avg, used, worst = walk([(10.0, 5), (20.0, 5)], 20)       # past the book: last price assumed
    assert (avg, used, worst) == (17.5, 2, 20.0)
    assert ship_cost({}, 1000, 1e9) == 0.0
    assert calc.job_quantity(9, 10, 0.9) == 81 and calc.job_quantity(1, 3, 0.9) == 3     # never under 1 per run
    assert calc.job_quantity(5, 0, 0.9) == 0 and calc.job_quantity(0, 5, 0.9) == 0


def test_bulk_job_quote_runs(db):
    """quote_bulk_job used to call a function that no longer exists."""
    from app.services import jf_pricing as jp
    _world(db)
    out = jp.quote_bulk_job(db, [("D", 100_000.0)], "C-N4OD", home="AC2E-3")
    assert out is None or "error" in out or out.get("quote") is not None
    assert jp.quote_bulk_job(db, [("Nowhere", 1.0)], "C-N4OD", home="AC2E-3") in (
        None, {"error": "Unknown pickup: Nowhere."})


def test_the_other_split_is_priced(db, monkeypatch):
    """The equal-trips comparison used to raise NameError the moment it had something to say."""
    from app.services import bulk_plan, haul_plan as hp, prices
    from app.web.routes import hauls as routes
    _world(db)
    monkeypatch.setattr(prices, "jita_buy", lambda _db, ids: {i: 1_000.0 for i in ids})
    opts = hp.Options(stops=[_stop(11, 5, "D", 500_000)], dest_id=4, pilots=[nomad("A", 1)],
                      start={1: 4})
    data = hp.plan_multi(db, opts)
    price = bulk_plan.price_breakdown(db, data["totals"], 0, 500_000)
    alt = routes._split_alternative(db, opts, data, price, 0, 500_000)
    assert alt is not None and alt["title"] == "Equal trips" and alt["trips"].count("m³") == 2
    assert alt["now_cost"] == price["total"] and alt["cost"] != alt["now_cost"]
    assert alt["saves"] == pytest.approx(alt["now_cost"] - alt["cost"])
    # the same question asked from the other side gives the opposite answer
    from dataclasses import replace
    even = replace(opts, even=True)
    data2 = hp.plan_multi(db, even)
    back = routes._split_alternative(db, even, data2, bulk_plan.price_breakdown(db, data2["totals"], 0, 500_000),
                                     0, 500_000)
    assert back["title"] == "Fill each trip first" and back["saves"] == pytest.approx(-alt["saves"])


def test_the_other_split_reaches_the_plan_page(client, seeded, monkeypatch):
    """...and its answer was never handed to the template, so the card could not show."""
    from app.web.routes import hauls as routes
    from tests.test_haul_plan import _planner_world
    job = _planner_world(seeded, monkeypatch)
    plain = client.get(f"/hauls/plan?job={job.id}").text
    assert "Trip 1" in plain and "Use this split" not in plain        # one small trip: nothing to compare
    monkeypatch.setattr(routes, "_split_alternative", lambda *a, **k: {
        "title": "Equal trips", "trips": "250,000 m³ + 250,000 m³", "cost": 9e6, "now_cost": 1e7,
        "saves": 1e6, "minutes": 50, "now_minutes": 61})
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert "Equal trips" in page and "Use this split" in page and "1h 1m" in page


# ------------------------------------------------------------------ ESI client

@pytest.fixture()
def esi(monkeypatch):
    """The ESI client on a fake transport, with no real waiting."""
    from app.esi import client as esi_client
    slept: list[float] = []

    async def no_sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(esi_client.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(esi_client, "_unreachable_until", 0.0)
    monkeypatch.setattr(esi_client.usage, "record", lambda *a, **k: None)

    def use(handler):
        monkeypatch.setattr(esi_client, "_client", httpx.AsyncClient(
            base_url=esi_client.ESI_BASE, transport=httpx.MockTransport(handler)))
        return esi_client
    use.slept = slept
    yield use
    esi_client._client = None


def test_a_dropped_connection_is_retried(esi):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json={"ok": True})
    client_ = esi(handler)
    assert asyncio.run(client_.get("/status")) == {"ok": True}
    assert len(calls) == 3 and esi.slept == [0.5, 1.0]


def test_an_unreachable_esi_is_an_esi_error_and_then_fails_fast(esi):
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("slow")
    client_ = esi(handler)
    with pytest.raises(client_.EsiError) as e:
        asyncio.run(client_.get("/status"))
    assert e.value.status == 503 and len(calls) == 3
    with pytest.raises(client_.EsiError):                    # the outage is remembered: one try
        asyncio.run(client_.post("/universe/names", [1]))
    assert len(calls) == 4


def test_odd_rate_limit_headers_never_crash(esi):
    from app.esi.client import MAX_WAIT, _seconds
    assert _seconds("12", 60) == 12 and _seconds(None, 60) == 60 and _seconds("soon", 60) == 60
    assert _seconds("-5", 60) == 0 and _seconds("99999", 60) == MAX_WAIT
    assert 0 <= _seconds("Wed, 21 Oct 2015 07:28:00 GMT", 60) <= MAX_WAIT   # an HTTP date
    replies = iter([httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT",
                                                 "X-ESI-Error-Limit-Remain": "n/a"}),
                    httpx.Response(200, json=[1, 2])])
    client_ = esi(lambda request: next(replies))
    assert asyncio.run(client_.get("/x")) == [1, 2]


def test_a_reply_that_is_not_json_is_an_esi_error(esi):
    client_ = esi(lambda request: httpx.Response(200, text="<html>proxy error</html>"))
    with pytest.raises(client_.EsiError) as e:
        asyncio.run(client_.get("/x"))
    assert e.value.status == 502


def test_a_failed_token_refresh_that_is_not_a_revocation_keeps_the_token(db, monkeypatch):
    from datetime import timedelta
    from app.db import utcnow
    from app.esi import client as esi_client, sso
    from app.models import Character, EsiToken
    from app.security import encrypt
    db.add(Character(character_id=7, name="Pilot"))
    db.add(EsiToken(character_id=7, refresh_token_enc=encrypt("r"), access_token_enc=encrypt("a"),
                    access_expires_at=utcnow() - timedelta(minutes=5), scopes="", is_valid=True))
    db.commit()

    async def down(_refresh_token):
        raise sso.SSOError("SSO token request failed: 502")
    monkeypatch.setattr(sso, "refresh", down)
    with pytest.raises(esi_client.EsiError) as e:
        asyncio.run(esi_client.access_token(db, 7))
    assert e.value.status == 503
    assert db.get(EsiToken, 7).is_valid is True               # still good: retried next sync


# ------------------------------------------------------------------ speed

def _count_queries(fn) -> int:
    from sqlalchemy import event
    from app.db import engine
    seen = [0]

    def on_execute(*_a):
        seen[0] += 1
    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)
    return seen[0]


def test_the_contract_list_does_not_query_once_per_row(client, seeded):
    """Each row shows its customer; that used to be one extra query per contract."""
    from app.services.contract_sync import store_batch
    from tests.test_contract_sync import CORP, raw_contract

    def add(first: int, n: int) -> None:
        store_batch(seeded, CORP, [raw_contract(contract_id=first + i, issuer_id=90000100 + first + i)
                                   for i in range(n)], {})
        seeded.commit()
    add(2000, 5)
    url = "/contracts?view=active&kind=courier"
    assert "/contracts/2000" in client.get(url).text          # the rows really are on the page
    few = _count_queries(lambda: client.get(url))
    add(3000, 40)
    many = _count_queries(lambda: client.get(url))
    assert many <= few + 3, f"{few} queries for 5 contracts, {many} for 45"


def test_system_search_reads_the_map_once_and_notices_a_new_import(db):
    from app.models import MapSystem
    from app.services import jump
    _world(db)
    names = lambda q: [h["name"] for h in jump.search_systems(db, q)]  # noqa: E731
    assert names("ac2e") == ["AC2E-3"] and names("cn4") == ["C-N4OD"] and names("") == []
    hit = jump.search_systems(db, "h")[0]
    assert hit == {"name": "H", "region": "Fountain", "sec": 0.7, "cyno": False}
    assert _count_queries(lambda: names("a")) == 1            # only the fingerprint, not the table
    db.add(MapSystem(system_id=99, name="Zzz-9", constellation_id=1, region_id=1, region_name="Fountain",
                     security=-0.5, x=0.0, y=0.0, z=0.0))
    db.commit()
    assert names("zzz") == ["Zzz-9"]                          # a changed map is seen straight away
    jump.clear_system_index()
    assert names("zzz") == ["Zzz-9"]


def test_group_names_are_cached_until_the_next_import(db):
    from app.models.manufacturing import SdeCategory, SdeGroup
    from app.services import mfg
    assert mfg.group_names(db) == {} and mfg.category_names(db) == {}
    db.add(SdeCategory(category_id=6, name="Ship"))
    db.add(SdeGroup(group_id=485, name="Dreadnought", category_id=6))
    db.commit()
    assert mfg.group_names(db) == {485: "Dreadnought"}        # an empty answer was not remembered
    assert mfg.category_names(db) == {6: "Ship"}
    assert _count_queries(lambda: mfg.group_names(db)) == 0
    mfg.clear_caches()
    assert _count_queries(lambda: mfg.group_names(db)) > 0


def test_the_index_migration_matches_the_models_and_reverses(tmp_path):
    import sqlite3
    from tests.test_migrations import alembic
    wanted = {"ix_notifications_status": "notifications", "ix_contracts_type_status": "contracts",
              "ix_contracts_completed": "contracts", "ix_assets_location_id": "assets",
              "ix_locations_system_id": "locations"}

    def indexes() -> set[str]:
        with sqlite3.connect(tmp_path / "conserve-mass.db") as con:
            return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    alembic(tmp_path, "upgrade", "head")
    assert set(wanted) <= indexes()
    from app import models  # noqa: F401
    from app.db import Base
    for name, table in wanted.items():                        # the models declare the same ones
        assert name in {i.name for i in Base.metadata.tables[table].indexes}, name
    alembic(tmp_path, "downgrade", "0044_cherry_history")
    assert not set(wanted) & indexes()
    alembic(tmp_path, "upgrade", "head")
    alembic(tmp_path, "upgrade", "head")                      # again: nothing to do
    assert set(wanted) <= indexes()


def test_saved_quotes_with_a_volume_still_load_their_fees(db):
    """A quote saved with its m3 is a four-value row; reading the fees as three values
    crashed the Haul planner for as long as one was saved."""
    from app.services import jf_pricing as jp
    jp.save_competitor_route(db, "Aaa-1", "Bbb-2", 90_000_000, volume=288_000)
    jp.save_competitor_route(db, "Ccc-3", "Ddd-4", 50_000_000)
    db.commit()
    fees = jp.route_fee_map(db)
    assert fees[jp._rk("aaa-1", "BBB-2")] == 90_000_000
    assert fees[jp._rk("Ccc-3", "ddd-4")] == 50_000_000
    assert jp.route_volume_map(db)[jp._rk("Aaa-1", "Bbb-2")] == 288_000
    assert len(fees) >= len(jp.COMPETITOR_ROUTES) + 2


def test_tracked_competitor_quotes_carry_their_volume_and_real_system_names():
    from app.services import jf_pricing as jp
    fees, vols = jp.route_fee_map(), jp.route_volume_map()
    for a, b, fee in (("LJ-TZW", "C-N4OD", 57_733_600), ("ZUE-NS", "C-N4OD", 84_294_400),
                      ("KVN-36", "6F-H3W", 79_868_800), ("TEG-SD", "YVBE-E", 78_396_000)):
        assert fees[jp._rk(a, b)] == fee and fees[jp._rk(b, a)] == fee        # either direction
        assert vols[jp._rk(a, b)] == 250_000
    assert jp._rk("9-VO0Q", "NDH-NV") in fees and jp._rk("9-VOOQ", "NDH-NV") not in fees   # zero, not O
    assert len(jp.COMPETITOR_POINTS) == 5      # tracking only: the distance model's points are unchanged
