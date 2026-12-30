"""Money figures: the real extra on each buy line, and contract sales in a build's actual profit."""
import re

import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)
from tests.conftest import step_for


# ------------------------------------------------------------------ L3: the extra you set against the extra you buy

def test_each_buy_line_shows_what_the_extra_and_the_rounding_really_add(client, seeded, monkeypatch):
    """The amount gets the extra %, then rounds up a tidy step, so 15% can really be 30%. The
    amounts stay as they are; each line now says what was really added, and an amount typed
    under the need shows as a shortfall."""
    import re
    from app.services import mfg, mfg_supply as supply
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    assert mfg.buffered(456, 15) == 600 and mfg.buffered(1150, 15) == 1400       # the ladder itself is unchanged
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    pct = float(mfg.settings(seeded).get("buy_buffer_pct", 15) or 0)
    grp = supply.groups_for(seeded, set(res.plan.buy))
    want = {}
    for t, n in res.plan.buy.items():
        if n > 0:
            rule = supply.round_rule((res.price_detail.get(t) or {}).get("category"), grp.get(t))
            want[t] = (mfg.buffered(n, pct, rule) - n) / n * 100
    assert want and any(v > pct + 0.05 for v in want.values())        # the test world has a line that rounds past the extra
    page = client.get("/industry/build/buy").text
    assert ">Extra</th>" in page
    shown = [float(x) for x in re.findall(r'<td class="num (?:dim|warn|neg)" data-v="(-?[\d.]+)" data-tip-head="Extra"', page)]
    assert {round(v, 2) for v in shown} == {round(v, 2) for v in want.values()}      # every line, its own figure
    worst = max(want.values())
    assert f"{worst:+.1f}%" in page and "Really added" in page

    # An amount typed under the need: the line says how far short it is.
    tid, need = next((t, n) for t, n in res.plan.buy.items() if n >= 10)
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": tid, "qty": str(need // 2)})
    page = client.get("/industry/build/buy").text
    short = (need // 2 - need) / need * 100
    assert f'class="num neg" data-v="{short:.2f}"' in page and f"{short:+.1f}%" in page


# ------------------------------------------------------------------ A1: a hull sold by contract

def _sale(cid, price, when=None, **kw):
    from app.db import utcnow
    return {"contract_id": cid, "type": "item_exchange", "status": "finished", "issuer_id": 1, "acceptor_id": 2112000099,
            "price": price, "date_completed": (when or utcnow()).isoformat(), **kw}


def test_a_hull_sold_by_contract_reaches_its_builds_actual_profit(client, seeded, monkeypatch):
    """A hull sold by private contract never shows in the wallet's market lines. The finished
    contract is read once, lands on the oldest build of that hull with units left, and once
    every unit is sold the build has an actual profit. It can be moved, repriced or typed in."""
    import asyncio
    from datetime import timedelta
    from sqlalchemy import select
    from app.db import utcnow
    from app.models import BuildSale, EntityName
    from app.services import build_sales, char_contracts, planner
    from tests.test_manufacturing import HULL, TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    seeded.add(EntityName(entity_id=2112000099, name="Hull Buyer", category="character"))
    seeded.commit()
    seeded.expire_all()
    b = planner.started(seeded)[0]
    pl = b["plan"]
    assert pl["sell_units"] == {str(HULL): 2} and pl["keep"] == pytest.approx(1.0)      # contract sale: no fees
    a = planner.actuals(seeded, [b])[b["id"]]
    assert (a["sold"], a["sold_units"], a["sell_units"], a["sold_all"], a["profit"]) == (0.0, 0, 2, False, None)

    asked: list[str] = []
    contents = {7001: [{"type_id": HULL, "quantity": 1, "is_included": True}],
                7002: [{"type_id": TRIT, "quantity": 500, "is_included": True}],          # minerals: no build sells them
                7003: [{"type_id": HULL, "quantity": 1, "is_included": True},
                       {"type_id": TRIT, "quantity": 9, "is_included": False}]}           # asked for in return: not sold

    async def token(db, cid):
        return "t"

    async def get(path, token=None, **kw):
        asked.append(path)
        return contents[int(path.split("/contracts/")[1].split("/")[0])]
    monkeypatch.setattr(char_contracts.esi, "access_token", token)
    monkeypatch.setattr(char_contracts.esi, "get", get)

    def read(*rows):
        n = asyncio.run(char_contracts.read_sales(list(rows)))
        seeded.expire_all()
        return n

    def act():
        seeded.expire_all()
        builds = planner.started(seeded) + planner.past(seeded)
        return planner.actuals(seeded, builds), builds

    # An open contract, a courier and an unpaid exchange are not sales; nothing is asked for them.
    assert read(_sale(6999, 3.1e9, status="outstanding"), dict(_sale(6998, 0)), dict(_sale(6997, 5e6), type="courier")) == 0
    assert asked == []
    # The first hull sells; a mineral contract is looked into once and kept out.
    assert read(_sale(7001, 3_100_000_000.0), _sale(7002, 40_000_000.0)) == 1
    assert asked == ["/characters/1/contracts/7001/items/", "/characters/1/contracts/7002/items/"]
    assert read(_sale(7001, 3_100_000_000.0), _sale(7002, 40_000_000.0)) == 0 and len(asked) == 2      # once each
    row = seeded.scalars(select(BuildSale)).one()
    assert (row.contract_id, row.type_id, row.quantity, row.price, row.seller_id, row.buyer_id) == \
        (7001, HULL, 1, 3_100_000_000.0, 1, 2112000099)
    a = act()[0][b["id"]]
    assert (a["sold"], a["sold_units"], a["sold_contract"], a["sold_all"], a["profit"]) == (3.1e9, 1, 3.1e9, False, None)

    # The second hull sells: every unit is sold, so the build has its actual profit.
    assert read(_sale(7003, 2_950_000_000.0)) == 1
    a = act()[0][b["id"]]
    assert a["sold"] == pytest.approx(6.05e9) and a["sold_units"] == 2 and a["sold_all"]
    cost = pl["sale"] - pl["profit"]
    assert a["profit"] == pytest.approx(6.05e9 - cost) and a["profit"] == pytest.approx(pl["profit"] + 0.05e9)
    assert a["profit_actual"] == []                       # no job seen, nothing bought on the market: the plan's cost

    page = client.get("/industry/build/sell").text
    assert "Sold off the market" in page and "Hull Buyer" in page and "2 sales" in page
    assert 'value="3,100,000,000"' in page and "Two Naglfars · auto" in page

    # Not a build's sale: it stops counting. Back to automatic: it counts again.
    sid = row.id
    assert client.post(f"/industry/planner/sales/{sid}", data={"csrf": csrf, "build": "none"}, follow_redirects=False).status_code == 303
    a = act()[0][b["id"]]
    assert a["sold_units"] == 1 and a["profit"] is None and a["sold"] == pytest.approx(2.95e9)
    client.post(f"/industry/planner/sales/{sid}", data={"csrf": csrf, "build": "auto"})
    assert act()[0][b["id"]]["sold_units"] == 2
    assert client.post(f"/industry/planner/sales/{sid}", data={"csrf": csrf, "build": "nope"}).status_code == 404

    # A retyped price counts; an empty box puts the contract's price back.
    client.post(f"/industry/planner/sales/{sid}", data={"csrf": csrf, "price": "3.2b"})
    assert act()[0][b["id"]]["sold"] == pytest.approx(6.15e9)
    assert 'class="pl-n pl-n-w warn" name="price" value="3,200,000,000"' in client.get("/industry/build/sell").text
    client.post(f"/industry/planner/sales/{sid}", data={"csrf": csrf, "price": ""})
    assert act()[0][b["id"]]["sold"] == pytest.approx(6.05e9)

    # A released build still takes its sale, and shows the profit beside the plan.
    client.post(f"/industry/planner/started/{b['id']}/finish", data={"csrf": csrf})
    acts, builds = act()
    assert [x["id"] for x in builds] == [b["id"]] and builds[0].get("closed")
    assert acts[b["id"]]["sold_units"] == 2 and acts[b["id"]]["profit"] == pytest.approx(pl["profit"] + 0.05e9)
    page = client.get("/industry/build/sell").text
    assert ">Profit</th>" in page and "Against plan" in page
    # the hovers carry the figures: what was paid against what was planned, never a sentence
    past = page.split('id="pl-past"')[1].split("</details>")[0].replace("&#34;", '"')
    assert '["Contract", "' in past and '["Planned profit", "' in past and re.search(r'\["Job fees", "[^"]+", "(paid|planned)"\]', past)

    # A second build of the same hull: a later sale goes to it, since the first has none left.
    # (Finishing the build on screen cleared the steps, so the hulls are listed again.)
    from app.services import mfg as _mfg
    assert _mfg.project_data(_mfg.draft(seeded))["rows"] == []
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two more"})
    seeded.expire_all()
    second = planner.started(seeded)[0]
    assert second["id"] != b["id"]
    # typed in by hand: a sale the app never saw
    r = client.post("/industry/planner/sales/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "price": "3b"}, follow_redirects=False)
    assert r.status_code == 303
    acts, _ = act()
    assert acts[second["id"]]["sold"] == pytest.approx(3e9) and acts[second["id"]]["sales"][0]["contract_id"] is None
    assert acts[b["id"]]["sold_units"] == 2                                               # the first build is unchanged
    hand = seeded.scalars(select(BuildSale).where(BuildSale.contract_id.is_(None))).one()
    # moved by hand to the first build: placed sales are counted first
    client.post(f"/industry/planner/sales/{hand.id}", data={"csrf": csrf, "build": b["id"]})
    acts, _ = act()
    # a build cannot sell more than it made: the sale you placed takes a unit, and the newest
    # contract (from before the second build started) is left without a build, in plain sight
    assert [x["id"] for x in acts[b["id"]]["sales"]] == [hand.id, sid] and acts[second["id"]]["sold_units"] == 0
    assert ">Automatic</option>" in client.get("/industry/build/sell").text
    # only a typed sale can be removed; a contract's row would only be read again
    assert client.post(f"/industry/planner/sales/{sid}/remove", data={"csrf": csrf}).status_code == 404
    assert client.post(f"/industry/planner/sales/{hand.id}/remove", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    assert act()[0][b["id"]]["sold_units"] == 2
    # something no build makes cannot be typed in
    client.post("/industry/planner/sales/add", data={"csrf": csrf, "type_id": TRIT, "units": "1", "price": "5"})
    seeded.expire_all()
    assert seeded.scalars(select(BuildSale).where(BuildSale.contract_id.is_(None))).all() == []

    # A sale from before a build started is not that build's.
    old = build_sales.add(seeded, HULL, 1, 2.5e9, when=utcnow() - timedelta(days=30))
    seeded.commit()
    acts, _ = act()
    assert all(s["id"] != old.id for x in acts.values() for s in x["sales"])


def test_market_sales_count_after_fees_in_the_actual_profit(client, seeded, monkeypatch):
    """A build sold on the market: the wallet line is the price before fees, so the actual
    profit keeps the share the plan kept (sale after fees over sale before)."""
    from app.services import planner
    b = {"id": "b1", "name": "Modules", "at": "2026-12-01T00:00:00+00:00", "seen": {}, "done": True, "steps": {}, "items": [],
         "plan": {"fees": 10.0, "buy": 100.0, "sale": 950.0, "profit": 200.0, "keep": 0.95, "buy_units": {}, "sell_units": {"34": 10}}}
    o = {"fees": 12.0, "jobs": 1, "cancelled": 0, "bought": 0.0, "bought_units": 0, "sold": 1000.0, "sold_units": 10,
         "sold_contract": 0.0, "sold_contract_units": 0, "sales": [], "sell_units": 0, "sold_all": False, "profit": None,
         "profit_actual": []}
    planner._actual_profit(b, o)
    # 1000 before fees keeps 950; the plan's cost of 750 with the fees as paid (12, not 10)
    assert o["sold_all"] and o["profit"] == pytest.approx(950.0 - (750.0 + 2.0)) and o["profit_actual"] == ["fees"]
    half = dict(o, sold_units=9, profit=None, profit_actual=[])
    planner._actual_profit(b, half)
    assert not half["sold_all"] and half["profit"] is None


def test_the_extra_changes_every_list_at_once_and_typed_amounts_can_be_reset(client, seeded, monkeypatch):
    """The extra % changes the amounts in every list and what Copy everything copies, as soon
    as a chip is clicked or the box is left (it used to save on Enter only). Copy exact never
    changes. An amount typed by hand does not follow the %; one click puts them all back."""
    import re
    from app.services import mfg, mfg_supply as supply
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    grp = supply.groups_for(seeded, set(res.plan.buy))
    tid, need = max(((t, n) for t, n in res.plan.buy.items() if n > 0), key=lambda x: x[1])
    name = res.names[tid]
    rule = supply.round_rule((res.price_detail.get(tid) or {}).get("category"), grp.get(tid))

    def shown(pct):
        client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_buffer_pct": str(pct)})
        page = client.get("/industry/build/buy").text
        amount = int(re.search(rf'aria-label="Amount of {re.escape(name)} to buy"', page) and
                     re.search(rf'name="qty" value="([\d,]+)" inputmode="numeric" aria-label="Amount of {re.escape(name)} to buy"', page).group(1).replace(",", ""))
        everything = re.search(r'data-copy="([^"]*)" [^>]*>Copy everything', page).group(1)
        exact = re.search(r'data-copy="([^"]*)" [^>]*>Copy exact', page).group(1)
        return page, amount, everything, exact
    page, amount, everything, exact = shown(0)
    box = page.split('aria-label="Extra percent"')[0].rsplit("<form", 1)[1]
    assert "data-post" in box and "data-auto" in box                    # saved when the box is left, not only on Enter
    seen = set()
    for pct in (0, 15, 50, 120):
        page, amount, everything, exact = shown(pct)
        want = mfg.buffered(need, pct, rule)
        assert amount == want and f"{name} {want}" in everything and f"{name} {need}" in exact, pct
        seen.add(amount)
    assert len(seen) >= 3                                               # the list really moves with the %
    assert "typed · reset" not in page

    # An amount typed by hand stays whatever the %, and says so; one click resets them all.
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": tid, "qty": "12345"})
    page, amount, everything, _exact = shown(0)
    assert amount == 12345 and f"{name} 12345" in everything and "1 typed · reset" in page and "typed amount" in page
    # the reset's hover is what it puts back: the typed amount → the worked-out one
    assert re.search(rf'\["{name}", "12,345 (?:→|\\u2192) {mfg.buffered(need, 0, rule):,}", ""\]', page.replace("&#34;", '"'))
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "clear": "1"})
    page, amount, _e, _x = shown(0)
    assert amount == mfg.buffered(need, 0, rule) and "typed · reset" not in page



# ------------------------------------------------------------------ Build or buy: "Buy it" saves what it says

def test_buy_it_saves_what_build_or_buy_says_because_made_inputs_count_at_their_build_cost(client, seeded, monkeypatch):
    """Build or buy used to price a part's inputs at their market price even when the build
    makes them itself, so a part looked dearer to build than it is: "Buy it" promised a
    saving and the profit fell. Now making a part counts what the build really pays, and the
    saving shown is exactly what the total cost drops by (and the profit rises by)."""
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    from tests.test_manufacturing import GAS, GEL, HULL, PART, TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.5b"})   # a sale price: a profit to watch
    # Plates bought at Jita buy for 1,500 each. Their gel sells for 1,000 a unit but costs
    # far less to react here, so making 20 plates costs about 735 each, not about 2,170.
    mfg.save_settings(seeded, {"item_sources": {str(PART): "buy"}})
    seeded.merge(MarketPrice(type_id=PART, jita_buy=1500.0, jita_sell=1650.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        return res, data
    res, data = now()
    step = {st.type_id: st for st in res.before.steps}
    gel_made = step[GEL].materials[GAS] * res.price[GAS] + step[GEL].fee.total
    plates = step[PART].materials[TRIT] * res.price[TRIT] + gel_made + step[PART].fee.total
    old_way = (sum(q * res.price[m] for m, q in step[PART].materials.items()) + step[PART].fee.total) / 20
    adv = {r["type_id"]: r for r in mfg.build_or_buy(seeded, res, data)}
    assert adv[PART]["buy_each"] == 1500.0 and old_way > 1500.0 > plates / 20  # the old sum said "buy"; the real one says "build"
    assert adv[PART]["build_all"] == pytest.approx(plates) and adv[PART]["build_each"] == pytest.approx(plates / 20)
    assert adv[PART]["saves"] == pytest.approx(plates - 1500.0 * 20) and adv[PART]["saves"] < 0
    assert adv[GEL]["units"] == step[GEL].units_needed == 35                   # what would be bought: the need, not what a run makes
    page = client.get("/industry/build/plan").text
    advice = page.split('id="bw-advice"')[1].split("</section>")[0]
    # nothing is cheaper bought: the panel says so and lists no part (only what buying saves on is an option)
    assert "Building is cheaper" in advice and "Buy it</button>" not in advice and "<table" not in advice

    # Every row: switch it to Buy and the cost moves by exactly what the row said.
    for r in list(adv.values()):
        before, _d = now()
        client.post(f"/industry/manufacturing/step/{r['type_id']}", data={"csrf": csrf, "buy": "1"})
        after, _d = now()
        assert step_for(after.before, r["type_id"]) is None and after.before.buy[r["type_id"]] == r["units"]   # off the build, on the buy list
        assert before.total_before - after.total_before == pytest.approx(r["saves"], abs=1.0)
        assert after.profit - before.profit == pytest.approx(r["saves"], abs=1.0)
        client.post(f"/industry/manufacturing/step/{r['type_id']}", data={"csrf": csrf, "buy": "0"})

    # Cheap enough to beat the real build cost: now it is offered, and it saves what it says.
    seeded.merge(MarketPrice(type_id=PART, jita_buy=500.0, jita_sell=550.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    mfg.clear_caches()
    res, data = now()
    row = next(r for r in mfg.build_or_buy(seeded, res, data) if r["type_id"] == PART)
    assert row["saves"] == pytest.approx(plates - 500.0 * 20) and row["saves"] > 0
    # What "Build each" is made of (its hover): the job fees and every input, adding up to it.
    assert row["parts"][0][1] >= row["parts"][-1][1] and {"Job fees"} <= {p[0] for p in row["parts"]}
    assert sum(p[1] for p in row["parts"]) == pytest.approx(plates, rel=1e-6)
    assert all(p[2].endswith((" runs", " made", " bought")) or p[0] == "Blueprint copies" for p in row["parts"])
    assert f'action="/industry/manufacturing/step/{PART}"' in client.get("/industry/build/plan").text
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    after, _d = now()
    assert after.profit - res.profit == pytest.approx(row["saves"], abs=1.0)

    # A part that is also on the build list in its own right: Buy switches both, so both count.
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "0"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": GEL, "units": "2", "me": "0", "te": "0"})   # two runs: 400
    res, data = now()
    row = next(r for r in mfg.build_or_buy(seeded, res, data) if r["type_id"] == GEL)
    assert row["units"] == 435                                                 # 35 for the plates and the 400 listed
    client.post(f"/industry/manufacturing/step/{GEL}", data={"csrf": csrf, "buy": "1"})
    after, _d = now()
    assert after.before.buy[GEL] == 435 and res.total_before - after.total_before == pytest.approx(row["saves"], abs=1.0)


# ------------------------------------------------------------------ materials bought by contract

def test_materials_bought_from_a_corp_mate_by_contract_count_in_a_builds_purchases(seeded):
    """Minerals bought from a corp mate never reach the wallet's market lines, so a build's
    purchases stayed at the planned figure. An item exchange one of your characters accepted
    and paid for is read once; what a build planned to buy is kept at its share of the price,
    split by Jita buy value, and counts like a market purchase."""
    from sqlalchemy import select
    from app.db import utcnow
    from app.models import BuildBuy, Character, MarketPrice
    from app.services import build_buys, planner
    from app.services.jump import _set_json
    from tests.test_db_locking import CHARS
    db = seeded
    me, mate = CHARS[0], 2112999001
    mine = set(db.scalars(select(Character.character_id)))
    for tid, jbv in ((34, 5.0), (35, 10.0), (36, 20.0)):
        db.merge(MarketPrice(type_id=tid, jita_buy=jbv, jita_sell=jbv * 1.1, source="fuzzwork", updated_at=utcnow()))
    b = {"id": "b1", "name": "Hulls", "at": "2026-12-01T00:00:00+00:00", "seen": {}, "done": False, "steps": {}, "items": [],
         "plan": {"fees": 10.0, "buy": 9000.0, "sale": 50000.0, "profit": 5000.0, "keep": 1.0,
                  "buy_units": {"34": 1000, "35": 200}, "sell_units": {"9999": 1}}}
    _set_json(db, planner.STARTED_KEY, {"test-account": [b]})
    db.commit()
    row = {"contract_id": 77001, "type": "item_exchange", "status": "finished", "price": 6000.0, "issuer_id": mate,
           "acceptor_id": me, "date_completed": "2026-12-05T10:00:00Z"}
    assert build_buys.is_purchase(row, mine)
    assert not build_buys.is_purchase(dict(row, issuer_id=CHARS[1]), mine)             # between your own characters: not a purchase
    assert not build_buys.is_purchase(dict(row, price=0), mine) and not build_buys.is_purchase(dict(row, status="outstanding"), mine)
    assert not build_buys.is_purchase(dict(row, acceptor_id=mate, issuer_id=me), mine)  # you sold it: that is a sale
    assert build_buys.wanted(db) == {34, 35} and build_buys.unread(db, [row], mine) == [row]
    # 800 Tritanium (4,000 at Jita buy), 100 Pyerite (1,000) and 50 Mexallon (1,000) for 6,000:
    # each kind gets its share by value; Mexallon is on no buy list and is not kept.
    items = [{"type_id": 34, "quantity": 800, "is_included": True}, {"type_id": 35, "quantity": 100, "is_included": True},
             {"type_id": 36, "quantity": 50, "is_included": True}, {"type_id": 99, "quantity": 1, "is_included": False}]
    assert build_buys.store(db, row, items) == 2
    db.commit()
    kept = {r.type_id: (r.quantity, r.price) for r in db.scalars(select(BuildBuy))}
    assert kept == {34: (800, pytest.approx(4000.0)), 35: (100, pytest.approx(1000.0))}
    assert build_buys.unread(db, [row], mine) == [] and build_buys.store(db, row, items) == 0   # read once
    act = planner.actuals(db, [b])["b1"]
    assert (act["bought_units"], act["bought_contract_units"]) == (900, 900)
    assert act["bought"] == pytest.approx(5000.0) and act["bought_contract"] == pytest.approx(5000.0)
    # More than the build planned to buy of an item is not counted twice over.
    db.add(BuildBuy(contract_id=77002, buyer_id=me, seller_id=mate, date=utcnow(), type_id=34, quantity=500, price=2500.0))
    db.commit()
    act = planner.actuals(db, [b])["b1"]
    assert act["bought_contract_units"] == 1100 and act["bought_contract"] == pytest.approx(5000.0 + 200 * 5.0)   # 200 of the 500: the list is full
    # Every unit bought and every unit sold: the actual profit swaps the planned purchases for what was paid.
    full = dict(act, sold=50000.0, sold_units=1, sold_contract=50000.0, sold_contract_units=1, bought_units=1200, profit=None, profit_actual=[])
    planner._actual_profit(dict(b, done=True), full)
    assert "buy" in full["profit_actual"] and full["profit"] == pytest.approx(50000.0 - (45000.0 + (full["bought"] - 9000.0)))


def test_every_contract_purchase_is_read_even_when_many_finish_at_once(seeded, monkeypatch):
    """Only so many item lists are fetched a run. The finished contracts still to read wait
    with the character's list, so the next run reads them even though the game says the list
    has not changed; a contract is never read twice."""
    import asyncio
    from types import SimpleNamespace
    from sqlalchemy import func, select
    from app.models import BuildBuy, Character
    from app.services import build_buys, char_contracts, planner
    from app.services.jump import _set_json
    from tests.test_db_locking import CHARS
    me, mate = CHARS[0], 2112999001
    b = {"id": "b1", "name": "Hulls", "at": "2026-12-01T00:00:00+00:00", "seen": {}, "done": False, "steps": {}, "items": [],
         "plan": {"buy": 100.0, "sale": 500.0, "profit": 50.0, "keep": 1.0, "buy_units": {"34": 100000}, "sell_units": {"9999": 1}}}
    _set_json(seeded, planner.STARTED_KEY, {"test-account": [b]})
    seeded.commit()
    char = seeded.get(Character, me)
    many = build_buys.READ_PER_RUN + 2
    listed = [{"contract_id": 88000 + i, "type": "item_exchange", "status": "finished", "price": 1000.0, "issuer_id": mate,
               "acceptor_id": me, "date_completed": f"2026-12-05T10:{i:02d}:00Z", "for_corporation": False} for i in range(many)]
    listed.append({"contract_id": 88900, "type": "courier", "status": "finished", "price": 0.0, "reward": 5.0,
                   "issuer_id": mate, "acceptor_id": me, "date_completed": "2026-12-05T11:00:00Z"})      # a courier: not a purchase
    answers = [SimpleNamespace(not_modified=False, data=listed), SimpleNamespace(not_modified=True, data=None),
               SimpleNamespace(not_modified=True, data=None)]
    asked: list[int] = []

    async def token(db, cid):
        return "t"

    async def paged(db, key, path, **kw):
        return answers.pop(0)

    async def get(path, token=None, **kw):
        asked.append(int(path.split("/contracts/")[1].split("/")[0]))
        return [{"type_id": 34, "quantity": 10, "is_included": True}]
    monkeypatch.setattr(char_contracts, "watchers", lambda db: [char])
    monkeypatch.setattr(char_contracts.esi, "access_token", token)
    monkeypatch.setattr(char_contracts.esi, "get_cached_paged", paged)
    monkeypatch.setattr(char_contracts.esi, "get", get)

    def rows():
        seeded.expire_all()
        return seeded.scalar(select(func.count()).select_from(BuildBuy))
    asyncio.run(char_contracts.check())
    assert rows() == build_buys.READ_PER_RUN and 88900 not in asked
    asyncio.run(char_contracts.check())                         # the list has not changed: the two that waited are read
    assert rows() == many and len(asked) == many
    asyncio.run(char_contracts.check())                         # nothing left: nothing is asked again
    assert rows() == many and len(asked) == many == len(set(asked))
    act = planner.actuals(seeded, [b])["b1"]
    assert act["bought_contract_units"] == 10 * many and act["bought_contract"] == pytest.approx(1000.0 * many)


def test_the_buy_step_lists_what_was_bought_by_contract_against_jita_buy(client, seeded, monkeypatch):
    """The Buy step lists each contract purchase a build counted: who sold it, what was
    paid, what that is of Jita buy today and the build it counts for."""
    from app.db import utcnow
    from app.models import BuildBuy, EntityName, MarketPrice
    from app.services import planner
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    want = int(b["plan"]["buy_units"][str(TRIT)])
    assert want > 0
    empty = client.get("/industry/build/buy").text.split('id="bw-bought"')[1].split("</section>")[0]
    assert "None yet" in empty and "<table" not in empty               # the day it counts from is there to set
    jbv = float(seeded.get(MarketPrice, TRIT).jita_buy)
    seeded.add(EntityName(entity_id=2112999001, name="Mineral Mate", category="character"))
    seeded.add(BuildBuy(contract_id=77001, buyer_id=CHARS[0], seller_id=2112999001, date=utcnow(), type_id=TRIT,
                        quantity=want + 500, price=(want + 500) * jbv * 0.98))
    seeded.commit()
    html = client.get("/industry/build/buy").text
    panel = html.split('id="bw-bought"')[1].split("</section>")[0]
    assert "Mineral Mate" in panel and "Two Naglfars" in panel and ">98%</i>" in panel
    assert '["Not counted", "500", ""]' in panel.replace("&#34;", '"')        # more than the build planned to buy
    assert "title=" not in panel and "<p" not in panel
    act = planner.actuals(seeded, [b])[b["id"]]
    assert act["bought_contract_units"] == want and act["bought_contract"] == pytest.approx(want * jbv * 0.98)


# ------------------------------------------------------------------ plan, commit, switch, update

def _since(client):
    return client.get("/industry/build/buy").text.split('id="bw-bought"')[1].split("</section>")[0]


def test_a_plan_is_not_tracked_until_it_is_committed_and_then_stays_on_screen_as_its_build(client, seeded, monkeypatch):
    """A list is a plan: nothing is tracked for it, however much is bought meanwhile. Commit
    (on the Plan step, or on Build) sends it into the system: from then its purchases count,
    the list stays on screen as that build, and its own stock is not held against it (it used
    to ask to buy everything again). It cannot be committed twice by accident."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Asset, AssetWatch, BuildBuy, WalletTransaction
    from app.services import mfg, planner
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    data = mfg.project_data(mfg.draft(seeded))
    assert "began" not in data and "build_id" not in data
    need = int(mfg.compute(seeded, dict(data)).before.buy[TRIT])
    S = 1_035_000_000_001
    seeded.add(AssetWatch(kind="site", target_id=S, label="Hangar"))
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=1, type_id=TRIT, quantity=1500, location_id=S, site_id=S))
    seeded.add(WalletTransaction(transaction_id=1, owner_type="character", owner_id=CHARS[0], division=0, type_id=TRIT,
                                 quantity=1000, unit_price=4.0, is_buy=True, date=utcnow() - timedelta(minutes=5)))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    plan, buy = client.get("/industry/build/plan").text, client.get("/industry/build/buy").text
    # the plan says it is a plan, offers Commit on the Plan step, and shows no purchases
    assert "Plan · not tracked" in plan and "Commit build</button>" in plan.split('id="bw-start"')[1].split("</section>")[0]
    assert 'id="bw-bought"' not in buy and "Not committed" in plan.split('id="bw-builds"')[1].split("</div>")[0]
    # on any step, the "Not committed" chip opens the box that names and commits it
    assert 'data-open-dialog="bw-commit-dlg"' in buy and 'id="bw-commit-dlg"' in buy
    assert 'action="/industry/planner/start"' in buy.split('id="bw-commit-dlg"')[1].split("</dialog>")[0]
    seeded.expire_all()
    before = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert before.plan.buy[TRIT] == need - 1500

    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    data = mfg.project_data(mfg.draft(seeded))
    assert data["rows"] and data["build_id"] == b["id"] and "began" not in b
    assert mfg.same_list(b["list"], data) and "build_id" not in b["list"]              # the build keeps its own list
    assert int(b["plan"]["buy_units"][str(TRIT)]) == need - 1500                        # what is still to buy
    assert planner.actuals(seeded, [b])[b["id"]]["bought_units"] == 0                   # bought before Commit: not counted
    # bought after Commit, on the market and by contract: counted
    seeded.add(WalletTransaction(transaction_id=2, owner_type="character", owner_id=CHARS[0], division=0, type_id=TRIT,
                                 quantity=200, unit_price=4.0, is_buy=True, date=utcnow()))
    seeded.add(BuildBuy(contract_id=77001, buyer_id=CHARS[0], seller_id=2112999001, date=utcnow(), type_id=TRIT,
                        quantity=300, price=1500.0))
    seeded.commit()
    a = planner.actuals(seeded, [b])[b["id"]]
    assert (a["bought_units"], a["bought_contract_units"]) == (500, 300) and a["bought"] == pytest.approx(800.0 + 1500.0)
    panel = _since(client)
    assert "Two Naglfars" in panel and f'value="{b["at"][:10]}"' in panel and "Market 800" in panel
    # its own stock is its own: the Buy step still asks for the rest only; another list sees none of it
    mine = dict(data, _reserved=planner.held_for(seeded, data))
    assert planner.own(seeded, data)["id"] == b["id"] and mfg.compute(seeded, mine).plan.buy[TRIT] == need - 1500
    other = {k: v for k, v in data.items() if k != "build_id"}
    other["_reserved"] = planner.held_for(seeded, other)
    assert mfg.compute(seeded, other).plan.buy[TRIT] == need
    start = client.get("/industry/build/plan").text.split('id="bw-start"')[1].split("</section>")[0]
    assert "Committed " in start and "Tracked" in start and "Commit build</button>" not in start
    # the Build step has no panel for it: the build's chip on the bar carries it (how far, its date, an X to release it)
    build = client.get("/industry/build/build").text
    assert 'id="bw-start"' not in build and 'class="pl-started"' not in build
    chip = build.split('class="bw-chip is-here"')[1].split("</span>\n")[0]
    assert "Two Naglfars" in chip and 'class="bw-chip-t">0%</small>' in chip and '<span class="bw-chip-p "><i style="width:0%"></i></span>' in chip
    assert '[["Committed", "' in chip
    assert 'data-confirm="Release Two Naglfars? It moves to Past builds."' in build and 'class="bw-chip-x"' in build
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Again"})       # a second click: nothing
    seeded.expire_all()
    assert [x["name"] for x in planner.started(seeded)] == ["Two Naglfars"]

    # The job was taken a week ago: move the Since day back and what was bought before Commit counts too.
    client.post("/industry/planner/began", data={"csrf": csrf, "date": (utcnow() - timedelta(days=7)).strftime("%Y-%m-%d")})
    client.post("/industry/planner/began", data={"csrf": csrf, "date": "soon"})        # not a day: left alone
    seeded.expire_all()
    b = planner.started(seeded)[0]
    assert b["began"][:10] == (utcnow() - timedelta(days=7)).strftime("%Y-%m-%d")
    assert int(b["plan"]["buy_units"][str(TRIT)]) == need                               # 1,000 bought before + 252 still + 500 after
    assert b["plan"]["buy"] == pytest.approx(before.material_cost + 1500 * before.price[TRIT])
    a = planner.actuals(seeded, [b])[b["id"]]
    assert a["bought_units"] == 1500 and "Market 4.80K" in _since(client)


def test_a_second_build_is_planned_while_the_first_runs_and_one_click_switches_between_them(client, seeded, monkeypatch):
    """A new order comes in while a build is 70% through: "+ New" in the builds bar
    opens an empty plan, the running build keeps its own list, and the bar puts either back
    on the steps. A plan that is set aside is not lost, and each build is found again on the
    step it was last looked at. Build, from the menu, carries on where you were."""
    from app.services import mfg, planner
    from tests.test_manufacturing import HULL, PART, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    seeded.expire_all()
    first = planner.started(seeded)[0]
    client.get("/industry/build/build")                                    # where the first build is being worked
    bar = client.get("/industry/build/build").text.split('id="bw-builds"')[1].split("</div>")[0]
    assert 'aria-current="true"' in bar and "Hulls" in bar and "+ New</button>" in bar

    r = client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"}, follow_redirects=False)
    assert r.headers["location"].endswith("/industry/build/plan")
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert not data["rows"] and "build_id" not in data and planner.parked(seeded) is None
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "5", "me": "0", "te": "0"})
    bar = client.get("/industry/build/plan").text.split('id="bw-builds"')[1].split("</div>")[0]
    assert "Not committed" in bar and "5 × Capital Armor Plates" in bar and 'name="to" value="%s"' % first["id"] in bar

    # back to the running build: the plan is set aside, and the build opens on the step it was left on
    r = client.post("/industry/planner/switch", data={"csrf": csrf, "to": first["id"]}, follow_redirects=False)
    assert r.headers["location"].endswith("/industry/build/build")
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert planner.own(seeded, data)["id"] == first["id"] and [r["type_id"] for r in data["rows"]] == [HULL]
    assert [r["type_id"] for r in planner.parked(seeded)["rows"]] == [PART]
    assert client.get("/industry/build", follow_redirects=False).headers["location"].endswith("/industry/build/build")
    bar = client.get("/industry/build/build").text.split('id="bw-builds"')[1].split("</div>")[0]
    assert "Not committed" in bar and "5 × Capital Armor Plates" in bar and "+ New</button>" not in bar

    # and to the plan again: it is committed as a second build; both are in the bar
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    seeded.expire_all()
    assert [r["type_id"] for r in mfg.project_data(mfg.draft(seeded))["rows"]] == [PART] and planner.parked(seeded) is None
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Plates"})
    seeded.expire_all()
    second = planner.started(seeded)[1]
    assert planner.own(seeded, mfg.project_data(mfg.draft(seeded)))["id"] == second["id"]
    bar = client.get("/industry/build/plan").text.split('id="bw-builds"')[1].split("</div>")[0]
    assert bar.count("bw-chip") >= 3 and "Hulls" in bar and "Plates" in bar and "+ New</button>" in bar
    # New build from Projects leaves both builds whole
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})
    seeded.expire_all()
    assert not mfg.project_data(mfg.draft(seeded))["rows"] and len(planner.started(seeded)) == 2
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": second["id"]})
    seeded.expire_all()
    assert [r["type_id"] for r in mfg.project_data(mfg.draft(seeded))["rows"]] == [PART]

    # A plan set aside is never lost: not when Projects empties the list while it waits...
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "7", "me": "0", "te": "0"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": first["id"]})            # 7 hulls set aside
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})                          # New build, from the drawer
    seeded.expire_all()
    assert not mfg.project_data(mfg.draft(seeded))["rows"] and planner.parked(seeded)["rows"][0]["units"] == 7
    bar = client.get("/industry/build/plan").text.split('id="bw-builds"')[1].split("</div>")[0]
    assert "7 × Naglfar" in bar and 'name="to" value="plan"' in bar                             # still one click away
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": second["id"]})            # an empty list sets nothing aside
    seeded.expire_all()
    assert planner.parked(seeded)["rows"][0]["units"] == 7
    # ...and not when another plan is set aside on top of it: the older one is kept as a project
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "9", "me": "0", "te": "0"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": first["id"]})
    seeded.expire_all()
    from sqlalchemy import select
    from app.models import MfgProject
    kept = seeded.scalar(select(MfgProject).where(MfgProject.name.like("Plan (kept%")))
    assert mfg.project_data(kept)["rows"][0]["units"] == 7 and planner.parked(seeded)["rows"][0]["units"] == 9
    assert len(planner.started(seeded)) == 2 and all(b.get("list") for b in planner.started(seeded))


def test_a_build_committed_before_builds_kept_their_list_adopts_the_one_on_screen(client, seeded, monkeypatch):
    """A build from 0.12.9 has no list of its own, and its list may carry that version's
    marks. The list on screen, which is its own, becomes the list it keeps, with no false
    "not tracked" notice; a saved project opens as a plain plan."""
    import json
    from sqlalchemy import select
    from app.models import MfgProject
    from app.services import mfg, planner
    from app.services.jump import change_json
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Hulls"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    seeded.expire_all()
    bid = planner.started(seeded)[0]["id"]

    def old(everything):
        for b in everything["test-account"]:
            b.pop("list")
        return everything
    change_json(seeded, planner.STARTED_KEY, {}, old)
    hulls = seeded.scalar(select(MfgProject).where(MfgProject.name == "Hulls"))
    hulls.data = json.dumps({**mfg.project_data(hulls), "build_id": bid, "began": "2026-12-27T00:00:00+00:00"})
    seeded.commit()
    page = client.get("/industry/build/plan").text
    assert 'id="bw-untracked"' not in page and "Not updated" not in page
    seeded.expire_all()
    assert planner.started(seeded)[0]["list"]["rows"]
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post(f"/industry/manufacturing/projects/{hulls.id}/load", data={"csrf": csrf})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert data["rows"] and "build_id" not in data and "began" not in data and planner.own(seeded, data) is None


def test_items_added_to_a_committed_build_are_not_tracked_until_update(client, seeded, monkeypatch):
    """Five more are wanted after the build is committed: the list on screen grows, and every
    step says in so many words that the added items are not tracked yet. Update takes them
    into the build (its jobs, what it holds and its plan follow; what was counted stays);
    Discard changes puts the list back. The changes survive switching to another build."""
    from app.services import mfg, planner
    from tests.test_manufacturing import HULL, PART, _naglfar_x2
    from tests.test_planner import _job
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    was = b["plan"]
    _job(seeded, 501, PART, 20)                                             # the plates go in: 20 runs counted
    assert planner.observe(seeded)
    seeded.commit()
    assert 'id="bw-untracked"' not in client.get("/industry/build/plan").text

    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "3", "me": "0", "te": "0"})
    for step in ("plan", "buy", "build"):
        page = client.get(f"/industry/build/{step}").text
        note = page.split('id="bw-untracked"')[1].split("</div>")[0]
        assert "Not tracked yet" in note and "+3 × Naglfar" in note and "Update build</button>" in note
    assert "Not updated" in page.split('id="bw-builds"')[1].split("</div>")[0]
    seeded.expire_all()
    b = planner.started(seeded)[0]
    assert [i["units"] for i in b["items"]] == [2] and b["plan"] == was     # the build itself: untouched

    # the changes wait with the build while another plan is looked at
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    seeded.expire_all()
    assert sum(r["units"] for r in planner.started(seeded)[0]["work"]["rows"]) == 5
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": b["id"]})
    assert "+3 × Naglfar" in client.get("/industry/build/plan").text

    client.post("/industry/planner/update", data={"csrf": csrf})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    assert sum(i["units"] for i in b["items"]) == 5 and "work" not in b and not b["done"]
    assert b["plan"]["sell_units"] == {str(HULL): 5} and b["plan"]["sale"] == pytest.approx(was["sale"] * 2.5)
    assert planner.installed(b) == {str(PART): 20}                          # what was counted stays
    assert b["steps"][str(PART)]["runs"] > 20 and b["steps"][str(HULL)]["runs"] == 5
    assert planner.progress(b)["installed"] == 20
    assert b["updates"][-1]["profit"] == was["profit"] and [i["units"] for i in b["updates"][-1]["items"]] == [2]
    page = client.get("/industry/build/plan").text
    assert 'id="bw-untracked"' not in page and "Not updated" not in page

    # a change that is dropped: the list goes back to what was committed
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    assert "+1 × Naglfar" in client.get("/industry/build/plan").text
    client.post("/industry/planner/revert", data={"csrf": csrf})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert sum(r["units"] for r in data["rows"]) == 5 and data["build_id"] == b["id"]
    assert 'id="bw-untracked"' not in client.get("/industry/build/plan").text


def test_a_delivered_jobs_output_counts_until_a_newer_hangar_read_has_it(client, seeded, monkeypatch):
    """Delivering a job takes it off the running list at once, but its output is only seen
    at the next hangar read (the game allows one an hour): for that hour the plan asked to
    build it again. A job delivered after the hangar read on file still counts as on its
    way; once a read taken after the delivery is on file, the hangar speaks for it."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import JobHistory, SyncState
    from app.services import mfg
    from tests.test_manufacturing import PART, _naglfar_x2
    _naglfar_x2(client, seeded, monkeypatch)
    data = mfg.project_data(mfg.draft(seeded))
    def runs():
        return sum(st.runs for st in mfg.compute(seeded, dict(data)).plan.steps if st.type_id == PART)
    need = runs()
    now = utcnow()
    seeded.add(JobHistory(job_id=7001, owner_type="corporation", owner_id=555, installer_id=1, activity_id=1, blueprint_type_id=9000,
                          product_type_id=PART, runs=8, status="delivered", start_date=now - timedelta(hours=9),
                          end_date=now - timedelta(hours=1), closed_at=now - timedelta(minutes=20), first_seen_at=now - timedelta(hours=9)))
    # the corp hangar on file was read 50 minutes ago: before the delivery
    seeded.add(SyncState(key="assetsync:corp:555", expires_at=now + timedelta(minutes=10), last_success_at=now - timedelta(minutes=50)))
    seeded.commit()
    assert runs() == need - 8
    # a read taken after the delivery: what it holds is the truth now
    seeded.get(SyncState, "assetsync:corp:555").expires_at = now + timedelta(minutes=55)
    seeded.commit()
    assert runs() == need
    # and a delivery from long ago is never counted, whatever the reads say
    seeded.get(SyncState, "assetsync:corp:555").expires_at = now - timedelta(days=2)
    seeded.get(JobHistory, 7001).closed_at = now - timedelta(hours=4)
    seeded.commit()
    assert runs() == need


def test_update_and_discard_say_exactly_what_they_change(client, seeded, monkeypatch):
    """The hover on Update build is the list of differences between the committed build and
    the list on screen, as values (2 → 5, Build → Buy), and Discard's is the same turned
    round. No sentence about what the button does in general."""
    import re
    from app.services import mfg, planner
    from tests.test_manufacturing import HULL, PART, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "3", "me": "0", "te": "0"})
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    seeded.expire_all()
    mine, data = planner.started(seeded)[0], mfg.project_data(mfg.draft(seeded))
    rows = planner.changes(seeded, mine["list"], data)
    assert rows == [["Naglfar", "2 → 5", "+3"], ["Capital Armor Plates", "Build → Buy", ""]]
    assert planner.changes(seeded, data, mine["list"]) == [["Naglfar", "5 → 2", "−3"], ["Capital Armor Plates", "Buy → Build", ""]]
    assert planner.changes(seeded, data, data) == [] and planner.changes(seeded, {}, {}) == []
    # choices for the whole list are named too, and anything a list may hold later still gets a row
    other = {**data, "use_jobs": False, "stock_mode": "pasted", "stock_manual": "Tritanium 5", "slot_off": [1], "something_new": 3}
    got = {r[0]: r[1] for r in planner.changes(seeded, data, other)}
    assert got["Running jobs"] == "Counted → Left out" and got["Stock counted"] == "Watched places → Pasted list only"
    assert got["Pasted list"] == "0 → 1" and got["Something new"] == "changed" and "In → Left out" in got.values()

    page = client.get("/industry/build/plan").text
    note = page.split('id="bw-untracked"')[1].split("</div>")[0]
    assert "+3 × Naglfar" in note and "Capital Armor Plates · Build → Buy" in note
    assert 'data-tip-head="Update Hulls"' in note and 'data-tip-head="Back to Hulls"' in note
    assert re.search(r'Naglfar(&#34;|"), ?(&#34;|")2 (→|\\u2192) 5(&#34;|"), ?(&#34;|")\+3', note)          # Update: what it takes
    assert re.search(r'Naglfar(&#34;|"), ?(&#34;|")5 (→|\\u2192) 2', note)                                     # Discard: what comes back
    for old in ("the list as it is now", "installed so far", "everything counted so far", "goes back"):
        assert old not in page
    bar = page.split('id="bw-builds"')[1].split("</div>")[0]
    assert "Not updated" in bar and re.search(r'Not updated(&#34;|"), ?2, ?(&#34;|")changes', bar)                # the chip: how many


def test_a_committed_build_is_finished_or_dropped_and_the_bar_stays_short(client, seeded, monkeypatch):
    """Finish: it moves to Past builds with its figures. Drop: you backed out, nothing is kept
    of it, and its list is a plan again. Either way it stops holding stock. The bar shows at
    most four builds; all of them, with Finish and Drop, are in the Committed builds pop-up."""
    from app.services import mfg, planner
    from tests.test_manufacturing import HULL, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for n in range(6):                                          # six builds of the same list
        client.post("/industry/planner/start", data={"csrf": csrf, "name": f"Build {n}"})
        client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
        client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    seeded.expire_all()
    builds = planner.started(seeded)
    assert len(builds) == 6
    page = client.get("/industry/build/plan").text
    bar = page.split('id="bw-builds"')[1].split('<dialog')[0]
    assert ">Builds · 6</button>" in bar and bar.count('name="to" value="B') + bar.count('name="to" value="') >= 4
    assert len(re.findall(r'<button class="bw-chip" ', bar)) == 4 and ">+2 more</button>" in bar
    dlg = page.split('id="bw-builds-dlg"')[1].split("</dialog>")[0]
    assert dlg.count("/finish") == 6 and dlg.count("/drop") == 6 and dlg.count(">Open</button>") == 6

    one, two = builds[0], builds[1]
    assert client.post(f"/industry/planner/started/{one['id']}/finish", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    assert client.post(f"/industry/planner/started/{two['id']}/drop", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    seeded.expire_all()
    left, gone = {b["id"] for b in planner.started(seeded)}, {b["id"] for b in planner.past(seeded)}
    assert len(left) == 4 and one["id"] in gone and two["id"] not in gone | left       # finished is kept; dropped is not
    assert client.post(f"/industry/planner/started/{two['id']}/drop", data={"csrf": csrf}).status_code == 404

    # dropping the build on screen: its list stays on the steps, as a plan
    here = planner.started(seeded)[0]
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})        # (sets the plan aside? no: the plan is on screen)
    client.post("/industry/planner/row/0", data={"csrf": csrf, "delete": "1"})        # empty plan: nothing is set aside
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": here["id"]})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded)).get("build_id") == here["id"]
    client.post(f"/industry/planner/started/{here['id']}/drop", data={"csrf": csrf})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert "build_id" not in data and [r["type_id"] for r in data["rows"]] and planner.own(seeded, data) is None
    assert 'Not committed' in client.get("/industry/build/plan").text


def test_build_hovers_carry_figures_never_an_explanation(client, seeded, monkeypatch):
    """What a hover on the Build steps holds is this build's own figures: what Commit would
    take, how far a committed build is, which builds still have units to sell. The sentences
    that used to say what a button is for are gone (tests/test_hover_law.py holds the rule)."""
    import re
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    q = lambda page: page.replace("&#34;", '"')

    plan = q(client.get("/industry/build/plan").text)
    commit = plan.split('id="bw-start"')[1].split("</section>")[0]
    assert 'data-tip-head="Commit build"' in commit and '["Products", 1, ""]' in commit
    assert re.search(r'\["Jobs", \d+, "tracked"\], \["Still to buy", "[^"]+", "tracked"\]', commit)

    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    build = q(client.get("/industry/build/build").text)
    assert re.search(r'data-tip-head="Hulls" data-tip-rows=\'\[\["Committed", "[\d-]+", ""\], \["Runs installed", "0 of \d+", "0%"\], (\["Items held", \d+, ""\], )?\["Job fees paid", ', build)

    sell = q(client.get("/industry/build/sell").text)
    sold = sell.split('id="bw-sold"')[1].split("</section>")[0]
    assert '>None seen</i>' in sold and 'data-tip-head="Unsold" data-tip-rows=\'[["Hulls", "2", "of 2 unsold"]]\'>Add a sale</button>' in sold
    for old in ("a sale the app never saw", "older than a week", "a character that is not linked", "the oldest build",
                "it is tracked", "is held from other builds", "for the receipts", "never read on its own"):
        assert old not in plan + build + sell, old

