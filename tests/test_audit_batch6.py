"""Audit batch 6, pass 1 (manufacturing: the prices that feed the costing)."""
import asyncio
import json
from datetime import timedelta

import pytest

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_manufacturing import CGAS, GAS, GEL, _naglfar_x2

ITEM = 777001


@pytest.fixture(autouse=True)
def _as_logged_in_pilot(monkeypatch):
    """The build belongs to whoever is logged in (as in test_manufacturing)."""
    from app.services import accounts, owner
    monkeypatch.setattr(accounts, "new_id", lambda: "test-account")
    owner._claimed = False
    owner.bind("test-account")
    yield
    owner.bind("")


def _book(db, type_id, levels, age=timedelta(0)):
    from app.db import utcnow
    from app.models import MarketDepth
    db.merge(MarketDepth(type_id=type_id, levels=json.dumps(levels), updated_at=utcnow() - age))


# ------------------------------------------------------------------ M3: what to list under in Jita

def test_the_jita_price_is_the_cheapest_order_that_matters():
    from app.services.mfg_supply import jita_floor
    book = [[1_000.0, 1], [1_200_000.0, 30], [1_210_000.0, 500]]
    assert jita_floor(book) == 1_000.0 and jita_floor(book, 1) == 1_000.0      # one to sell: simply the cheapest
    assert jita_floor(book, 100) == 1_000.0                                    # 1% of 100 is one unit: it counts
    assert jita_floor(book, 1_000) == 1_200_000.0                              # 1 unit is bait against 1,000
    assert jita_floor(book, 10_000) == 1_210_000.0                             # 31 units are under 1% of 10,000
    assert jita_floor(book, 10 ** 9) == 1_210_000.0                            # past the book: its last price
    assert jita_floor([]) is None


def test_selling_undercuts_the_real_order_and_falls_back_to_the_average(db):
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg, mfg_supply as supply
    db.add(MarketPrice(type_id=ITEM, jita_buy=1_100_000.0, jita_sell=1_234_567.0, source="fuzzwork", updated_at=utcnow()))
    db.commit()
    s = mfg.settings(db)
    avg = supply.sell_prices(db, {ITEM}, s, {ITEM: 1_000})[ITEM]
    assert avg["options"]["jita"]["gross"] == supply.undercut(1_234_567.0) and not avg["jita_book"]   # no book: the average
    _book(db, ITEM, [[1_000.0, 1], [1_200_000.0, 500]])
    db.commit()
    got = supply.sell_prices(db, {ITEM}, s, {ITEM: 1_000})[ITEM]
    assert got["jita_book"] and got["options"]["jita"]["gross"] == 1_199_000.0     # one tick under the real order, a price EVE takes
    assert got["options"]["fountain"]["gross"] == 1_199_000.0                      # no Fountain orders: the same Jita price
    assert supply.sell_prices(db, {ITEM}, s)[ITEM]["options"]["jita"]["gross"] == 999.9    # no quantity given: the cheapest order
    _book(db, ITEM, [[1_000.0, 1], [1_200_000.0, 500]], age=timedelta(hours=supply.BOOK_MAX_AGE_H + 1))
    db.commit()
    old = supply.sell_prices(db, {ITEM}, s, {ITEM: 1_000})[ITEM]
    assert not old["jita_book"] and old["options"]["jita"]["gross"] == supply.undercut(1_234_567.0)   # an old book isn't trusted
    assert supply.books_wanted(db, {ITEM, ITEM + 1}) == {ITEM, ITEM + 1}           # stale and missing: both fetched


# ------------------------------------------------------------------ M2: the Fountain price follows the market

def test_a_sold_out_item_loses_its_fountain_price_but_a_failed_read_keeps_it(db, monkeypatch):
    from app.db import utcnow
    from app.esi import client as esi
    from app.models import MarketBest
    from app.services import market
    LOC = 1_000_000_000_123
    old = utcnow() - timedelta(days=3)
    db.add(MarketBest(location_id=LOC, type_id=ITEM, best_sell=2.0e9, best_buy=None, updated_at=old))
    db.commit()

    async def token(_db, _cid):
        return "tok"
    monkeypatch.setattr(esi, "access_token", token)

    async def unreadable(path, tok):
        raise esi.EsiError(403, "no docking access")
    monkeypatch.setattr(market, "_all_pages", unreadable)
    asyncio.run(market._refresh_best({(LOC, 0): {ITEM}}, [1]))
    db.expire_all()
    kept = db.get(MarketBest, (LOC, ITEM))
    assert kept.best_sell == 2.0e9 and (utcnow() - kept.updated_at) > timedelta(days=2)     # couldn't look: old price, old date

    async def other_items_only(path, tok):
        return [{"location_id": LOC, "type_id": 5, "price": 9.0, "is_buy_order": False, "order_id": 1}]
    monkeypatch.setattr(market, "_all_pages", other_items_only)
    asyncio.run(market._refresh_best({(LOC, 0): {ITEM}}, [1]))
    db.expire_all()
    gone = db.get(MarketBest, (LOC, ITEM))
    assert gone.best_sell is None and (utcnow() - gone.updated_at) < timedelta(minutes=1)   # looked: nothing listed any more


# ------------------------------------------------------------------ M1: gas and its compressed form, priced alike

def test_compressed_gas_is_priced_for_its_quantity_like_raw_gas(client, seeded, monkeypatch):  # noqa: F811
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MarketPrice(type_id=CGAS, jita_buy=55.0, jita_sell=58.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "cs_gas": "depth", "auto_compressed_gas": "0"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    need = mfg.compute(seeded, data).before.need[GAS]
    # Compressed: one unit at a bargain, the rest far dearer than raw gas.
    _book(seeded, GAS, [[60.0, 10 ** 9]])
    _book(seeded, CGAS, [[1.0, 1], [500.0, 10 ** 9]])
    seeded.commit()
    res = mfg.compute(seeded, data)
    o = next(o for o in res.gas if o["raw"] == GAS)
    assert res.price[GAS] == 60.0 and res.price[CGAS] > 400                  # not the single 1 ISK order
    assert o["best"] == "raw" and o["comp_cost"] > o["raw_cost"]
    assert res.price_detail[CGAS]["depth"]["orders"] == 2 and need > 0


# ------------------------------------------------------------------ M6: a row on the build list is built

def test_an_item_on_the_never_build_list_is_built_when_it_is_a_row_but_bought_as_a_part():
    from app.services import mfg_calc as calc
    fac = calc.Facility("Sotiyo", "null", "t2", "t2", True, 0.0, 0.05)
    recipes = {1: calc.Recipe(101, "manufacturing", 1, {2: 10}), 2: calc.Recipe(102, "manufacturing", 40, {3: 100})}
    rows = [{"type_id": 2, "units": 400}, {"type_id": 1, "units": 5}]
    plan = calc.plan(rows, recipes, {}, lambda r: fac, {}, {}, buy={2}, row_buy=set())
    made = {st.type_id: st for st in plan.steps}
    assert made[2].runs == 10 and made[2].row == 0                           # your own row: its jobs are planned
    assert plan.buy.get(2) == made[1].materials[2] and 3 in plan.buy         # inside item 1 it is still bought
    old = calc.plan(rows, recipes, {}, lambda r: fac, {}, {}, buy={2})        # Buy set on the row itself still buys it
    assert 2 not in {st.type_id for st in old.steps} and old.buy[2] == 400 + made[1].materials[2]


def test_a_never_build_row_shows_its_jobs_on_the_real_build(client, seeded, monkeypatch):  # noqa: F811
    from app.services import mfg
    _naglfar_x2(client, seeded, monkeypatch)
    data = mfg.project_data(mfg.draft(seeded))
    mfg.new_row(seeded, data, GEL, 1000)
    mfg.save_settings(seeded, {"never_build": [f"t{GEL}"]})
    res = mfg.compute(seeded, data)
    assert GEL in res.never
    assert any(st.type_id == GEL and st.row is not None for st in res.before.steps)     # the row is made


# ------------------------------------------------------------------ M4, M5, M7

def test_profit_counts_copies_for_the_whole_build_and_job_lengths_include_skills(client, seeded, monkeypatch):  # noqa: F811
    from app.services import mfg, mfg_calc as calc
    _naglfar_x2(client, seeded, monkeypatch)
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.total_before == res.material_cost_before + res.job_cost_before + res.bpc_cost_before
    st = next(s for s in res.before.steps if s.recipe.activity == "manufacturing")
    bare = calc.job_time(st.recipe.time, st.jobs[0], "manufacturing", st.te, st.facility)
    assert mfg._job_time(st, st.jobs[0]) == pytest.approx(bare * 0.8 * 0.85)            # Industry 5, Advanced Industry 5
    assert mfg._longest(res.before) <= max(s.seconds for s in res.before.steps) + 1e-6


def test_numbers_that_are_not_numbers_are_refused():
    from app.web.routes import manufacturing as r
    for bad in ("inf", "nan", "1e400", "-inf", "infinity"):
        assert r._float(bad) is None and r._isk_amount(bad) is None, bad
    assert r._units("inf") is None and r._units("1e400") is None and r._units("nan") is None
    assert r._float("3.5%") == 3.5 and r._isk_amount("1.25b") == 1.25e9 and r._units("2.5k") == 2500


# ------------------------------------------------------------------ pass 2: planning and state

def test_the_market_job_reads_every_build_and_makes_none(db):
    from sqlalchemy import func, select

    from app.models import MfgProject
    from app.services import mfg, owner
    db.add(MfgProject(name="a", data=json.dumps({"rows": [{"type_id": 11}]}), is_draft=True, owner_id="acct-a"))
    db.add(MfgProject(name="b", data=json.dumps({"rows": [{"type_id": 12}, {"type_id": "x"}]}), is_draft=False, owner_id="acct-b"))
    db.add(MfgProject(name="c", data="not json", is_draft=True, owner_id="acct-c"))
    db.commit()
    owner.bind("")
    before = db.scalar(select(func.count()).select_from(MfgProject))
    assert mfg.all_products(db) == {11, 12}
    assert db.scalar(select(func.count()).select_from(MfgProject)) == before          # nothing made


def test_leftover_empty_builds_are_removed_and_one_build_is_kept(db):
    from sqlalchemy import select

    from app.models import MfgProject
    from app.services import owner
    db.add(MfgProject(name="Unsaved build", data=json.dumps({"rows": []}), is_draft=True, owner_id=""))          # left by the job
    db.add(MfgProject(name="Unsaved build", data=json.dumps({"rows": [{"type_id": 5}]}), is_draft=True, owner_id="me"))
    db.add(MfgProject(name="Unsaved build", data=json.dumps({"rows": []}), is_draft=True, owner_id="me"))        # an earlier leftover, claimed
    db.add(MfgProject(name="Old saved", data=json.dumps({"rows": [{"type_id": 6}]}), is_draft=False, owner_id=""))
    db.commit()
    owner._claimed = False
    owner.claim_legacy(db, "me")
    rows = db.scalars(select(MfgProject)).all()
    drafts = [p for p in rows if p.is_draft]
    assert len(drafts) == 1 and drafts[0].owner_id == "me" and "type_id" in drafts[0].data    # the one with items stays
    assert {p.owner_id for p in rows if not p.is_draft} == {"me"}                              # saved builds are claimed as before


def test_builder_picks_belong_to_each_account_and_old_ones_go_to_the_first(db):
    from app.services import mfg, owner
    from app.services.jump import _set_json
    _set_json(db, mfg.SETTINGS_KEY, {"builder_picks": {"3001": 90}, "reaction_runs": 500})   # saved before picks were per account
    db.commit()
    owner._claimed = False
    owner.bind("first")
    owner.claim_legacy(db, "first")
    assert mfg.settings(db)["builder_picks"] == {"3001": 90} and mfg.settings(db)["reaction_runs"] == 500
    owner.bind("second")
    assert mfg.settings(db)["builder_picks"] == {}                                   # someone else's picks don't steer this one
    mfg.save_settings(db, {"builder_picks": {"3001": 77}})
    db.commit()
    assert mfg.settings(db)["builder_picks"] == {"3001": 77}
    owner.bind("first")
    assert mfg.settings(db)["builder_picks"] == {"3001": 90}
    owner.bind("")
    assert mfg.settings(db)["builder_picks"] == {}                                   # outside a request: nobody's


def test_saving_one_setting_never_undoes_another_saved_meanwhile(db):
    from app.db import SessionLocal
    from app.services import mfg
    mfg.save_settings(db, {"reaction_runs": 500})
    db.commit()
    seen = mfg.settings(db)                                                          # this page read the settings...
    with SessionLocal() as other:                                                    # ...then someone else saved one
        mfg.save_settings(other, {"buy_buffer_pct": 25.0})
        other.commit()
    mfg.save_settings(db, {"slot_reserve": False})                                   # this page saves a different one
    db.commit()
    db.expire_all()
    s = mfg.settings(db)
    assert seen["buy_buffer_pct"] != 25.0
    assert s["buy_buffer_pct"] == 25.0 and s["slot_reserve"] is False and s["reaction_runs"] == 500


def test_hand_overs_split_materials_exactly():
    from app.services.mfg_handover import _shares
    assert _shares(10, {1: 1, 2: 1, 3: 1}, 3) == {1: 4, 2: 3, 3: 3}                 # adds up to 10, not 12
    assert sum(_shares(7, {1: 2, 2: 5}, 7).values()) == 7 and _shares(7, {1: 2, 2: 5}, 7) == {1: 2, 2: 5}
    assert _shares(0, {1: 1, 2: 1}, 2) == {1: 0, 2: 0}


def test_a_cleared_shopping_task_comes_back_when_it_asks_for_more(db):
    from sqlalchemy import select

    from app.models import MfgTask
    from app.services import mfg_tasks, owner
    owner.bind("acct")
    scope = (None, mfg_tasks.UNSAVED)
    shop = lambda n: mfg_tasks.sync_plan_tasks(db, scope, [{"type_id": 34, "name": "Tritanium", "qty": n}], 1.0, [])  # noqa: E731
    shop(1000)
    db.flush()
    t = db.scalar(select(MfgTask).where(MfgTask.kind == "shop"))
    mfg_tasks.clear_all(db, None)
    db.flush()
    shop(900)                                                                        # less: stays cleared
    db.flush()
    assert not db.scalars(select(MfgTask).where(MfgTask.kind == "shop", MfgTask.status == "open")).all()
    shop(5000)                                                                       # more: back
    db.flush()
    assert db.scalars(select(MfgTask).where(MfgTask.kind == "shop", MfgTask.status == "open")).all()
    assert t.status == "done"
    owner.bind("")


# ------------------------------------------------------------------ pass 3: structure

def test_one_amount_reader_for_the_whole_app():
    from app.services.hauling_v2.pricing import parse_amount as hv2
    from app.utils import parse_amount
    from app.web.routes import assets, bulk, jump, manufacturing as mf
    assert hv2 is parse_amount
    for good, want in (("340k", 340_000), ("1.5b", 1.5e9), ("12,500,000", 12.5e6), ("250 000 m3", 250_000), ("2b isk", 2e9)):
        assert parse_amount(good) == want and bulk._isk(good) == want and jump._num(good) == want, good
        assert assets._qty(good) == int(want) and mf._units(good) == int(want)
    for bad in ("inf", "nan", "1e400", "-5", "", "abc"):
        assert parse_amount(bad) is None and bulk._isk(bad) is None and jump._num(bad) is None and assets._qty(bad) is None, bad


def test_the_split_comparison_is_costed_only_where_it_is_shown(client, seeded, monkeypatch):  # noqa: F811
    from app.services import mfg
    _naglfar_x2(client, seeded, monkeypatch)
    mfg.save_settings(seeded, {"reaction_split_days": 1})
    seeded.commit()
    data = mfg.project_data(mfg.draft(seeded))
    runs = {"n": 0}
    real = mfg._compute

    def counting(*a, **k):
        runs["n"] += 1
        return real(*a, **k)
    monkeypatch.setattr(mfg, "_compute", counting)
    assert mfg.compute(seeded, data).split_cmp is not None and runs["n"] == 2       # the page's box: two costings
    # Since 0.12 every page shares one costing of the same build: the box is still only
    # worked out where it is shown, and nothing is costed twice.
    runs["n"] = 0
    assert mfg.compute(seeded, data, compare_split=False).split_cmp is None and runs["n"] == 0
    from app.web.routes.manufacturing.plan import scale_check
    scale_check(seeded, data)                                                        # the Sell step's "what if" box
    assert runs["n"] == 1                                                            # only the doubled build is new
    runs["n"] = 0
    client.get("/industry/build/prices")
    assert runs["n"] == 0


def test_the_old_selling_settings_and_row_switch_are_gone(client, seeded, monkeypatch):  # noqa: F811
    from app.services import mfg, mfg_supply as supply
    from app.services.jump import _set_json
    _naglfar_x2(client, seeded, monkeypatch)
    stored = mfg.settings(seeded)
    _set_json(seeded, mfg.SETTINGS_KEY, {**stored, "sell_mode": "instant", "sell_market": "FTN"})
    seeded.commit()
    s = mfg.settings(seeded)
    assert not {"sell_mode", "sell_market", "sell_source"} & set(s)
    assert not hasattr(supply, "SELL_MODES") and not hasattr(supply, "sell_fee_pct")
    data = mfg.project_data(mfg.draft(seeded))
    assert all("enabled" not in r for r in data["rows"])
    page = client.get("/industry/manufacturing?tab=prices").text
    assert "the better of Fountain and Jita" in page or "Selling" not in page


def test_hand_overs_to_one_person_are_one_task_and_tasks_come_in_doing_order(db):
    """Two hand-overs to the same person in one structure (one from the haul, one from the
    corp hangar, sharing an item) are one task: each item once, its sources noted. The pane
    lists tasks in the order they're done."""
    import json

    from sqlalchemy import select

    from app.models import MfgTask
    from app.services import mfg_tasks, owner
    owner.bind("acct")
    scope = (None, mfg_tasks.UNSAVED)
    item = lambda t, n, q: {"type_id": t, "name": n, "qty": q, "value": q * 10.0, "m3": q * 1.0}  # noqa: E731
    nyxx = ("char", 7)
    hands = [{"site": 1, "site_label": "AC2E-3 - Sotiyo", "system": "AC2E-3", "kind": "deliver", "from": ("haul", 0),
              "to": nyxx, "from_label": "the haul / purchase", "to_label": "Nyxx's hangar",
              "items": [item(1, "Core Temperature Regulator", 248)], "value": 2480.0, "m3": 248.0},
             {"site": 1, "site_label": "AC2E-3 - Sotiyo", "system": "AC2E-3", "kind": "before", "from": ("corp", 9),
              "to": nyxx, "from_label": "[HODR] Corp hangar", "to_label": "Nyxx's hangar",
              "items": [item(1, "Core Temperature Regulator", 51), item(2, "Integrity Response Drones", 171)],
              "value": 2220.0, "m3": 222.0},
             {"site": 1, "site_label": "AC2E-3 - Sotiyo", "system": "AC2E-3", "kind": "after", "from": nyxx,
              "to": ("char", 8), "from_label": "Nyxx's hangar", "to_label": "Aldois's hangar",
              "items": [item(3, "Capital Core Temperature Regulator", 10)], "value": 9e9, "m3": 1e5}]
    hauls = [{"site_id": 5, "to_site": 1, "label": "R3W-XU - Keepstar", "system": "R3W-XU", "to_label": "AC2E-3 - Sotiyo",
              "to_system": "AC2E-3", "items": [item(4, "Megacyte", 10)], "value": 1.0, "m3": 100.0},
             {"site_id": 1, "to_site": 5, "label": "AC2E-3 - Sotiyo", "system": "AC2E-3", "to_label": "R3W-XU - Keepstar",
              "to_system": "R3W-XU", "stage": "after", "items": [item(5, "Fuel", 1)], "value": 1.0, "m3": 1.0}]
    mfg_tasks.sync_plan_tasks(db, scope, [{"type_id": 34, "name": "Tritanium", "qty": 1}], 1.0,
                              [{"type_id": 99, "name": "Avalanche Blueprint", "qty": 1}])
    mfg_tasks.sync_move_tasks(db, scope, hauls, hands)
    db.flush()
    tasks = sorted(db.scalars(select(MfgTask).where(MfgTask.status == "open")), key=mfg_tasks.rank)
    give = [t for t in tasks if t.kind == "hand"]
    assert len(give) == 2                                                     # Nyxx before, Aldois after making
    first = give[0]
    items = {i["name"]: i for i in json.loads(first.items)}
    assert first.title == "Give Nyxx 2 items" and items["Core Temperature Regulator"]["qty"] == 299
    assert set(items["Core Temperature Regulator"]["from"]) == {"the haul / purchase", "[HODR] Corp hangar"}
    assert [t.kind for t in tasks] == ["shop", "bp", "haul", "hand", "hand", "haul"]
    assert tasks[4].title.endswith("after making") and tasks[5].title.endswith("after reacting")
    assert tasks[0].title == "Buy 1 item" and tasks[1].title == "Get 1 blueprint copy"
