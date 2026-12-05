"""The quote and the planner are one engine: the price is read off the plan that gets flown."""
import pytest

from app.services import jf_pricing as jp
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_haul_plan import _world


def _iso(plan):
    return sum(sum(st["fuel"].values()) for tr in plan["trips"] for st in tr["steps"]
               if st["kind"] == "jump" and st.get("fuel"))


def test_quote_burns_exactly_the_fuel_the_plan_burns(db):
    _world(db)
    out = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)])
    assert "error" not in out
    assert out["quote"]["totalActualFuelCost"] == pytest.approx(_iso(out["plan"]) * jp.ISOTOPE_PRICE_ISK, rel=1e-6)


def test_the_plan_is_what_the_price_says_hulls_and_all(db):
    _world(db)
    for m3, hulls in ((100_000, 1), (400_000, 2), (1_000_000, 3)):
        out = jp.quote_jobs(db, [("B", "C-N4OD", m3)])
        flown = max(len(t["jfs"]) for t in out["plan"]["trips"] if t["kind"] == "haul")
        assert flown == hulls == out["quote"]["activeHullCount"]
        assert out["quote"]["totalVolumeM3"] == m3


def test_price_always_clears_the_margin_on_the_plan_it_describes(db):
    _world(db)
    for jobs in ([("B", "C-N4OD", 5_000)], [("E", "A", 340_000)],
                 [("A", "C-N4OD", 300_000), ("E", "C-N4OD", 300_000)],
                 [("A", "B", 50_000), ("B", "C-N4OD", 50_000)]):
        out = jp.quote_jobs(db, jobs)
        assert "error" not in out, out
        q = out["quote"]
        assert q["finalQuoteIsk"] >= q["totalTripCostIsk"] * (1 + jp.PROFIT_MARGIN) - 1


def test_home_to_home_is_the_flat_local_rate_and_is_not_planned(db):
    _world(db)
    out = jp.quote_jobs(db, [("AC2E-3", "AC2E-3", 100_000)])
    assert out["plan"] is None and out["quote"]["finalQuoteIsk"] == pytest.approx(100_000 * jp.LOCAL_RATE_ISK_PER_M3)
    mix = jp.quote_jobs(db, [("AC2E-3", "AC2E-3", 10_000), ("B", "C-N4OD", 100_000)])
    assert mix["quote"]["localTransfersIsk"] == pytest.approx(50_000)


def test_returning_home_is_in_the_plan_and_in_the_price(db):
    _world(db)
    home = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)])
    stay = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)], return_home=False)
    assert home["quote"]["totalTripCostIsk"] > stay["quote"]["totalTripCostIsk"]
    assert any(t["kind"] == "home" for t in home["plan"]["trips"])
    assert not any(t["kind"] == "home" for t in stay["plan"]["trips"])


def test_quote_plan_prices_a_planner_result_without_changing_it(db):
    import copy
    _world(db)
    out = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)])
    before = copy.deepcopy([(t["steps"], t["jfs"]) for t in out["plan"]["trips"]])
    assert jp.quote_plan(out["plan"])["finalQuoteIsk"] == pytest.approx(out["quote"]["finalQuoteIsk"])
    assert [(t["steps"], t["jfs"]) for t in out["plan"]["trips"]] == before


def test_unknown_system_is_an_error_not_a_crash(db):
    _world(db)
    assert "error" in jp.quote_jobs(db, [("Nowhere", "C-N4OD", 1000)])


def test_quote_page_parses_lines_and_shows_price_and_matching_steps(client, seeded, monkeypatch):
    from app.services import jump as jsvc

    async def no_net(*a, **k):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_net)
    monkeypatch.setattr(jsvc, "profiles", lambda db_, enabled_only=False: [])
    _world(seeded)
    r = client.get("/hauls/quote", params={"lines": "B > C-N4OD 100k\nnonsense line"})
    assert r.status_code == 200
    assert "Instructions that match this price" in r.text and "Couldn" in r.text
    assert client.get("/hauls/quote").status_code == 200


def test_quote_line_parser():
    from app.web.routes.hauls import _quote_lines
    jobs, bad = _quote_lines("Y-2ANO > C-N4OD 300k\nA to B 1.5m\n x")
    assert jobs == [("Y-2ANO", "C-N4OD", 300_000), ("A", "B", 1_500_000)] and bad == ["x"]


def test_the_pilots_you_pick_set_the_hull_burn_and_the_isotope_price(db, monkeypatch):
    """Cost follows the actual JFs: each pilot's own burn per LY and own isotope, at that isotope's price."""
    from app.services import prices
    from tests.test_bulk_plan import nomad
    _world(db)
    monkeypatch.setattr(prices, "jita_buy", lambda db_, ids: {16274: 500.0, 17888: 1500.0})
    cheap, dear = nomad("Cheap", 1), nomad("Dear", 2)
    dear.fuel_type, dear.fuel_per_ly, dear.hull_fuel = 17888, 2000, 2000        # a thirstier hull on pricier isotope
    for crew in ([cheap], [dear], [cheap, dear]):
        out = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)], pilots=crew)
        want = sum(v * {16274: 500.0, 17888: 1500.0}[st["fuel_types"][c]]
                   for t in out["plan"]["trips"] for st in t["steps"] if st["kind"] == "jump"
                   for c, v in (st.get("fuel") or {}).items())
        assert out["quote"]["totalActualFuelCost"] == pytest.approx(want, rel=1e-3) and want > 0   # timeline rounds isotopes to whole units
    a = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)], pilots=[cheap])["quote"]["totalActualFuelCost"]
    b = jp.quote_jobs(db, [("B", "C-N4OD", 100_000)], pilots=[dear])["quote"]["totalActualFuelCost"]
    assert b == pytest.approx(a * 2 * 3, rel=1e-3)                              # 2x the burn at 3x the price


def test_the_discord_quote_uses_your_fleet_and_the_icon_sits_top_right(db, monkeypatch):
    from app.discord_bot import CORP_ICON, freight_embed
    from app.services import freight
    from tests.test_bulk_plan import nomad
    _world(db)
    for m in db.query(freight.MapSystem).all():
        m.region_name = "Fountain"
    db.commit()
    assert CORP_ICON.exists()
    mine = [nomad("Mine", 1)]
    mine[0].fuel_per_ly = mine[0].hull_fuel = 3000
    ref = freight.quote(db, "courier", "B", "C-N4OD", "100k", "1b")
    own = freight.quote(db, "courier", "B", "C-N4OD", "100k", "1b", pilots=mine)
    assert own["internal"]["cost"] != ref["internal"]["cost"]
    assert freight_embed(own).thumbnail.url == f"attachment://{CORP_ICON.name}"


def test_competitor_list_shows_ly_volume_and_constellation(client, seeded, monkeypatch):
    from app.esi import client as esi
    from app.models import MapSystem

    async def fake_get(path, *a, **k):
        return {"name": "Test Const"}
    monkeypatch.setattr(esi, "get", fake_get)
    _world(seeded)
    seeded.query(MapSystem).update({MapSystem.constellation_id: 7})
    seeded.commit()
    r = client.post("/hauls/quote/competitor", data={"csrf": client.get("/hauls/quote").text.split('name="csrf" value="')[1].split('"')[0],
                    "pickup": "B", "destination": "C-N4OD", "price": "80m", "volume": "250k"})
    page = client.get("/hauls/quote").text
    row = page.split("B ↔ C-N4OD")[1].split("</tr>")[0] if "B ↔ C-N4OD" in page else page.split("C-N4OD ↔ B")[1].split("</tr>")[0]
    assert "250,000 m³" in row and "Test Const" in row
    assert "<th class=\"num\" data-sort=\"num\">LY</th>" in page and "9-V00Q" in page and "300,000 m³" in page
