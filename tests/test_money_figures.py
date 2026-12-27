"""Money figures: the real extra on each buy line, and contract sales in a build's actual profit."""
import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)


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
    assert "Sold off the market" in client.get("/industry/planner").text                  # the old tab shows it too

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
    assert ">Profit</th>" in page and "By contract" in page and "Against the plan" in page

    # A second build of the same hull: a later sale goes to it, since the first has none left.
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
