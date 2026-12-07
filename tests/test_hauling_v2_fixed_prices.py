"""Fixed prices: small couriers, the home-system rate, and the breakdown of any price."""
import pytest

from app.services.hauling_v2 import pricing, quoting
from tests.test_haul_plan import _world

S = pricing.DEFAULTS
ROUTE = pricing.Route("B", "C-N4OD", 5.0)
HOME = pricing.Route("AC2E-3", "AC2E-3", 0.0)


def test_a_small_courier_is_one_fixed_price():
    for m3 in (500, 8_999):
        q = pricing.courier_quote(ROUTE, m3, 3_000_000, s=S)
        assert q.rule == pricing.RULE_SMALL and q.price == 10_000_000 and q.collateral_fee == 0


def test_nine_thousand_and_over_is_priced_by_the_formula():
    q = pricing.courier_quote(ROUTE, 9_000, 3_000_000, s=S)
    assert q.rule != pricing.RULE_SMALL


def test_small_courier_collateral_fee_starts_at_one_billion():
    assert pricing.courier_quote(ROUTE, 5_000, 0, collateral=1_000_000_000, s=S).collateral_fee == 0
    q = pricing.courier_quote(ROUTE, 5_000, 0, collateral=3_000_000_000, s=S)
    assert q.collateral_fee == pytest.approx(10_000_000) and q.total == pytest.approx(20_000_000)


def test_a_bigger_courier_keeps_the_five_billion_allowance():
    q = pricing.courier_quote(ROUTE, 50_000, 0, collateral=3_000_000_000, s=S)
    assert q.collateral_fee == 0


def test_a_small_courier_has_no_fuel_and_cherry_pays_it_too():
    q = pricing.courier_quote(pricing.Route("AC2E-3", "C-N4OD", 5.0), 5_000, 40_000_000, tier=pricing.TIER_CHERRY, s=S)
    assert q.rule == pricing.RULE_SMALL and q.price == 10_000_000 and q.fuel == 0 and not q.flags


def test_a_small_courier_takes_no_customer_discount():
    assert pricing.courier_quote(ROUTE, 5_000, 0, discount=0.5, s=S).price == 10_000_000


def test_inside_the_home_system_it_is_a_flat_rate_per_m3():
    q = pricing.courier_quote(HOME, 100_000, 0, s=S)
    assert q.rule == pricing.RULE_LOCAL and q.price == 500_000 and q.fuel == 0
    assert pricing.courier_quote(HOME, 5_000, 0, s=S).price == 25_000      # not the small-courier price


def test_a_small_courier_is_quoted_without_planning_a_trip(db):
    _world(db)
    q, plan = quoting.courier(db, "B", "C-N4OD", 5_000)
    assert plan is None and q.rule == pricing.RULE_SMALL and q.price == 10_000_000


def test_the_home_rate_is_quoted_without_planning_a_trip(db):
    _world(db)
    q, plan = quoting.courier(db, "AC2E-3", "AC2E-3", 200_000)
    assert plan is None and q.rule == pricing.RULE_LOCAL and q.price == 1_000_000


def test_a_courier_quote_explains_itself():
    q = pricing.courier_quote(ROUTE, 100_000, 3_000_000, saved={pricing._rk("B", "C-N4OD"): 40_000_000}, s=S)
    why = pricing.explain(q)
    labels = [r["label"] for r in why["rows"]]
    assert labels[:3] == ["Competitor", "Undercut", "Load class 1"] and labels[-1] == "Price"
    assert why["rows"][0]["amount"] == 40_000_000 and why["rows"][1]["amount"] == pytest.approx(36_000_000)
    assert "below the competitor" in why["verdict"]


def test_a_bulk_quote_shows_each_load_the_handling_and_the_floor():
    pick = [pricing.Pickup(ROUTE, 700_000)]
    q = pricing.bulk_quote(pick, 20_000_000, saved={pricing._rk("B", "C-N4OD"): 40_000_000}, s=S)
    why = pricing.explain(q)
    labels = [r["label"] for r in why["rows"]]
    assert "Bulk handling" in labels and "Floor" in labels
    assert len(why["loads"]) == len(q.loads) and sum(ld["you"] for ld in why["loads"]) == pytest.approx(q.target)
    assert why["model"]["formula"] and why["model"]["loads"][0] == [q.loads[0]["competitor"], q.loads[0]["step"]]
    assert why["rows"][-1]["amount"] == pytest.approx(q.price)


def test_a_full_hold_bulk_lands_above_the_competitor_by_the_two_ten_percent_steps():
    pick = [pricing.Pickup(ROUTE, 2 * 343_703)]
    q = pricing.bulk_quote(pick, 1_000_000, saved={pricing._rk("B", "C-N4OD"): 100_000_000}, s=S)
    assert q.price / q.competitor == pytest.approx(0.9 * 1.1 * 1.1)
    assert "above the competitor" in pricing.explain(q)["verdict"]
