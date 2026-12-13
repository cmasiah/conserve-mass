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
