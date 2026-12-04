"""JF pricing sidecar: the advertised rate is the price; floors cover the whole trip
(getting there, the haul, getting home) plus margin, and the minimums."""
import copy

import pytest

from app.services import jf_pricing as jp
from app.services.jf_pricing import Leg, Pickup

M = 1_000_000


@pytest.fixture(autouse=True)
def _no_anchor(monkeypatch):
    """The tests below use round numbers: the anchor off, and a flat 2M ISK of cost per LY
    flown (1.476M fuel + 524k overhead, no per-jump cyno cost). The real defaults are tested
    at the end."""
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", False)
    monkeypatch.setattr(jp, "OPERATING_OVERHEAD_ISK_PER_LY", 524_000.0)
    monkeypatch.setattr(jp, "CYNO_COST_PER_JUMP_ISK", 0.0)


def L(frm, to, ly, loaded, hulls=1):
    return Leg(frm, to, ly, loaded, hulls)


def spoke(ly=7.0):
    """Hub -> spoke empty, spoke -> hub loaded. One hull: 2M ISK of cost per LY flown."""
    return [L("C-N4OD", "Y-2ANO", ly, False), L("Y-2ANO", "C-N4OD", ly, True)]


def y2_job():
    """Y-2ANO -> C-N4OD from AC2E-3 on the real distances: out empty 14.288 (two jumps), loaded
    12.571 (two jumps), home 5.661. 32.52 LY in all."""
    return [L("AC2E-3", "MID", 7.144, False), L("MID", "Y-2ANO", 7.144, False), L("Y-2ANO", "MID", 6.2855, True),
            L("MID", "C-N4OD", 6.2855, True), L("C-N4OD", "AC2E-3", 5.661, False)]


def loop(hulls=1):
    """AC2E-3 in, Y-2ANO and LBGI-2 chained through C-N4OD, out to AC2E-3 (30 LY in all)."""
    return [L("AC2E-3", "C-N4OD", 5, False, hulls), L("C-N4OD", "Y-2ANO", 6, False, hulls),
            L("Y-2ANO", "C-N4OD", 6, True, hulls), L("C-N4OD", "LBGI-2", 4, False, hulls),
            L("LBGI-2", "C-N4OD", 4, True, hulls), L("C-N4OD", "AC2E-3", 5, False, hulls)]


def test_a_big_one_jump_haul_pays_exactly_160_and_no_deadhead_line():
    q = jp.price_quote(spoke(), [Pickup("Y-2ANO", 300_000, 7.0)])
    assert q["finalQuoteIsk"] == 48 * M and q["effectiveIskPerM3"] == 160.0 and q["flags"] == []
    assert q["totalTripCostIsk"] == 28 * M and q["estimatedNetProfitIsk"] == 20 * M
    assert q["advertisedRateCheck"]["floorLiftedAboveRate"] is False
    assert [r["chargeIsk"] for r in q["ledger"] if r["type"] == "empty"] == [0.0]


def test_courier_vs_bulk_differ_only_by_collateral():
    p = [Pickup("Y-2ANO", 300_000, 7.0)]
    c = jp.price_quote(spoke(), p, contract_type="courier", collateral_isk=7_000_000_000)
    b = jp.price_quote(spoke(), p, contract_type="bulk", collateral_isk=7_000_000_000)
    assert c["collateralFeeIsk"] == 10 * M and b["collateralFeeIsk"] == 0      # 0.5% of the 2B above 5B
    assert (c["finalQuoteIsk"], b["finalQuoteIsk"]) == (58 * M, 48 * M)
    assert jp.price_quote(spoke(), p, collateral_isk=5_000_000_000)["collateralFeeIsk"] == 0


def test_a_small_one_jump_haul_is_lifted_to_cost_plus_margin():
    q = jp.price_quote(spoke(), [Pickup("Y-2ANO", 100_000, 7.0)])               # 16M at 160 would lose money
    assert q["finalQuoteIsk"] == 35 * M and q["estimatedNetProfitIsk"] == 7 * M  # 28M cost x 1.25
    assert jp.FLAG_PROFIT in q["flags"] and q["advertisedRateCheck"]["floorLiftedAboveRate"]
    assert q["advertisedRateCheck"]["volumeAtWhichAdvertisedRateHoldsM3"] == 218_750


def test_approved_bulk_gets_ten_percent_off_the_volume_but_never_under_cost_plus_margin(monkeypatch):
    monkeypatch.setattr(jp, "APPROVED_BULK_ENTITIES", {"Friendly Corp"})
    big = jp.price_quote(spoke(), [Pickup("Y-2ANO", 300_000, 7.0)], contract_type="bulk", client="Friendly Corp")
    assert big["discountAppliedIsk"] == 4.8 * M and big["finalQuoteIsk"] == 43.2 * M
    assert big["advertisedRateCheck"]["advertisedIskPerM3"] == 144.0
    small = jp.price_quote(spoke(), [Pickup("Y-2ANO", 100_000, 7.0)], contract_type="bulk", client="Friendly Corp")
    assert small["finalQuoteIsk"] == 35 * M
    other = jp.price_quote(spoke(), [Pickup("Y-2ANO", 300_000, 7.0)], contract_type="bulk", client="Someone")
    assert other["discountAppliedIsk"] == 0
    cour = jp.price_quote(spoke(), [Pickup("Y-2ANO", 300_000, 7.0)], client="Friendly Corp")
    assert cour["discountAppliedIsk"] == 0                                       # courier never discounted


def test_multi_jump_uses_260_and_the_trip_cost_decides_the_floor(monkeypatch):
    legs = [L("C-N4OD", "M1", 6, False), L("M1", "Far", 6, False),
            L("Far", "M1", 6, True), L("M1", "C-N4OD", 6, True)]               # 24 LY: 48M cost, 60M with margin
    small = jp.price_quote(legs, [Pickup("Far", 50_000, 12.0)])
    assert small["volumeChargeIsk"] == 13 * M and small["finalQuoteIsk"] == 60 * M and jp.FLAG_PROFIT in small["flags"]
    big = jp.price_quote(legs, [Pickup("Far", 340_000, 12.0)])
    assert big["finalQuoteIsk"] == 88.4 * M and big["effectiveIskPerM3"] == 260.0 and big["flags"] == []
    monkeypatch.setattr(jp, "MULTI_JUMP_FLOOR_ISK", 70 * M)                     # the optional flat floor, if you turn it on
    flat = jp.price_quote(legs, [Pickup("Far", 50_000, 12.0)])
    assert flat["finalQuoteIsk"] == 70 * M and jp.FLAG_MULTI_JUMP in flat["flags"]


def test_minimum_contracts_trunk_vs_offroute():
    near = jp.price_quote([L("C-N4OD", "X", 1, False), L("X", "C-N4OD", 1, True)], [Pickup("X", 1_000, 1.0)])
    far = jp.price_quote([L("P", "Q", 1, False), L("Q", "P", 1, True)], [Pickup("Q", 1_000, 1.0)])
    assert (near["finalQuoteIsk"], far["finalQuoteIsk"]) == (15 * M, 25 * M)
    assert jp.FLAG_MIN_TRUNK in near["flags"] and jp.FLAG_MIN_OFF in far["flags"]


def test_y2ano_to_cn_from_home_through_a_mid_is_covered_by_260():
    """Out AC2 -> mid -> Y-2, load, back via mid to C-N, then home: 33 LY, 66M of cost."""
    pk = [Pickup("Y-2ANO", 340_000, 12.571)]
    full = jp.price_quote(y2_job(), pk)
    assert full["totalTripCostIsk"] == pytest.approx(65.04 * M, abs=1) and full["finalQuoteIsk"] == 88.4 * M
    assert full["effectiveIskPerM3"] == 260.0 and full["flags"] == []
    assert full["estimatedNetProfitIsk"] == pytest.approx(23.36 * M, abs=1)     # 36% over cost
    part = jp.price_quote(y2_job(), [Pickup("Y-2ANO", 300_000, 12.571)])        # 78M < 81.3M
    assert part["finalQuoteIsk"] == pytest.approx(81.3 * M, abs=1) and part["effectiveIskPerM3"] == pytest.approx(271.0)
    assert jp.FLAG_PROFIT in part["flags"]
    assert part["advertisedRateCheck"]["volumeAtWhichAdvertisedRateHoldsM3"] == 312_693
    small = jp.price_quote(y2_job(), [Pickup("Y-2ANO", 100_000, 12.571)])       # the competitor quoted 91.9M for this
    assert small["finalQuoteIsk"] == pytest.approx(81.3 * M, abs=1)


def test_chained_hub_spoke_loop_is_priced_by_volume_with_the_whole_loop_in_the_cost():
    pk = [Pickup("Y-2ANO", 200_000, 6.0), Pickup("LBGI-2", 140_000, 4.0)]
    q = jp.price_quote(loop(), pk)
    assert q["volumeChargeIsk"] == 54.4 * M                                     # 340k x 160, both within one jump
    assert sum(r["chargeIsk"] for r in q["ledger"] if r["type"] == "loaded") == pytest.approx(54.4 * M)
    assert q["totalTripCostIsk"] == 60 * M and q["finalQuoteIsk"] == 75 * M     # 30 LY loop: 160 can't carry it
    assert q["advertisedRateCheck"]["volumeAtWhichAdvertisedRateHoldsM3"] == 468_750


@pytest.mark.parametrize("hulls,passes", [(1, 3), (3, 1), (10, 1)])
def test_more_hulls_never_raise_the_volume_charge_and_never_run_at_a_loss(hulls, passes):
    pk = [Pickup("Y-2ANO", 400_000, 6.0), Pickup("LBGI-2", 300_000, 4.0)]      # 700k m3 = 3 hulls' worth
    legs = [x for _ in range(passes) for x in loop(hulls)]
    q = jp.price_quote(legs, pk, hull_trips=hulls * passes)
    assert q["requiredTrips"] == 3 and q["activeHullCount"] == hulls and q["volumeChargeIsk"] == 112 * M
    assert q["finalQuoteIsk"] == pytest.approx(1.25 * q["totalTripCostIsk"], abs=0.01) and q["finalQuoteIsk"] > 112 * M
    assert q["estimatedNetProfitIsk"] > 0 and q["finalQuoteIsk"] >= 1.25 * q["totalActualFuelCost"]
    if hulls <= 3:
        assert jp.FLAG_PROFIT in q["flags"]
    else:                                                                       # 10 hulls burn 10x the fuel of one
        assert jp.FLAG_MULTI_JF in q["flags"] and q["totalActualFuelCost"] == pytest.approx(300 * 1_476_000)
        assert q["finalQuoteIsk"] == pytest.approx(573.15 * M)


def test_rate_is_exact_above_the_published_volume_and_never_below_it():
    for legs, ly, tier in ((spoke(7.0), 7.0, 160.0), (y2_job(), 12.571, 260.0)):
        start = jp.price_quote(legs, [Pickup("P", 100_000, ly)])["advertisedRateCheck"]["volumeAtWhichAdvertisedRateHoldsM3"]
        for vol in sorted({start, start + 1, 330_000, 340_000}):
            q = jp.price_quote(legs, [Pickup("P", vol, ly)])
            assert q["effectiveIskPerM3"] == pytest.approx(tier, abs=0.01), vol
        low = jp.price_quote(legs, [Pickup("P", start - 20_000, ly)])
        assert low["effectiveIskPerM3"] > tier and low["advertisedRateCheck"]["floorLiftedAboveRate"]
    for vol in range(5_000, 340_001, 15_000):                                  # never under rate, never under cost+margin
        q = jp.price_quote(loop(), [Pickup("Y-2ANO", vol * 0.6, 6.0), Pickup("LBGI-2", vol * 0.4, 4.0)])
        assert q["effectiveIskPerM3"] >= 160.0 - 0.01
        assert q["finalQuoteIsk"] >= 1.25 * q["totalTripCostIsk"] - 0.01


def test_rate_card_publishes_the_rates_and_minimums():
    c = jp.advertised_rate_card()
    assert c["oneJump"]["rateIskPerM3"] == 160 and c["multiJump"]["rateIskPerM3"] == 260
    assert c["oneJump"]["rateAppliesFromM3"] == 93_750 and c["multiJump"]["rateAppliesFromM3"] == 0
    assert c["localTransfer"] == {"system": "AC2E-3", "rateIskPerM3": 5.0}


# --------------------------------------------------------------- adapter and toggle
def _plan():
    j = lambda frm, to, ly, loaded, fuel: {"kind": "jump", "frm": frm, "to": to, "ly": ly, "loaded": loaded,
                                           "fuel": {1: fuel}, "fuel_types": {1: 17889}}
    return {"trips": [
        {"kind": "haul", "m3": 120_000, "jfs": [{"id": 1}], "steps": [
            j("C-N4OD", "Y-2ANO", 6.0, False, 14_760),
            {"kind": "load", "at": "Y-2ANO", "m3": 120_000},
            j("Y-2ANO", "C-N4OD", 6.0, True, 14_760),
            {"kind": "unload", "at": "C-N4OD", "m3": 120_000}]},
        {"kind": "home", "m3": 0, "jfs": [{"id": 1}], "steps": [j("C-N4OD", "AC2E-3", 5.0, False, 12_300)]}],
        "totals": {"jumps": 3}}


def test_adapter_reads_the_planner_output_without_changing_it():
    data = _plan()
    before = copy.deepcopy(data)
    legs, pickups, hull_trips = jp.from_plan(data, {17889: 600.0})
    assert [(l.frm, l.ly, l.loaded) for l in legs] == [("C-N4OD", 6.0, False), ("Y-2ANO", 6.0, True), ("C-N4OD", 5.0, False)]
    assert [(p.system, p.m3, p.loaded_ly) for p in pickups] == [("Y-2ANO", 120_000, 6.0)] and hull_trips == 1
    q = jp.quote_plan(data, fuel_prices={17889: 600.0})
    assert q["volumeChargeIsk"] == 19.2 * M and q["totalActualFuelCost"] == 41_820 * 600   # the planner's isotopes
    assert q["totalTripCostIsk"] == pytest.approx(34 * M) and q["finalQuoteIsk"] == pytest.approx(42.5 * M)
    assert data == before                                                       # the plan is untouched
    out = jp.with_quote(data, fuel_prices={17889: 600.0})
    assert out is not data and "pricingQuote" in out and "pricingQuote" not in data
    assert jp.quote_plan(data)["totalActualFuelCost"] == 41_820 * jp.ISOTOPE_PRICE_ISK  # fallback price


def test_the_toggle_turns_the_engine_off(monkeypatch):
    monkeypatch.setattr(jp, "ENABLE_JF_PRICING_ENGINE", False)
    data = _plan()
    assert jp.quote_plan(data) is None and jp.with_quote(data) is data


# --------------------------------------------------------------- quote any pickup -> destination
def _world(db):
    from tests.test_haul_plan import _world as w          # AC2E-3 . A . B . C-N4OD . D . E, 4 LY apart, ids 1-6
    w(db)


def test_quote_job_builds_the_standard_trip_from_the_map_for_any_pair(db):
    _world(db)
    q = jp.quote_job(db, 5, 4, 100_000)                    # D -> C-N4OD: out 16, loaded 4, home 12
    assert q["standardTrip"]["totalLy"] == pytest.approx(32, abs=0.01) and q["standardTrip"]["waves"] == [1]
    assert q["totalTripCostIsk"] == pytest.approx(64 * M, rel=1e-4)
    assert q["volumeChargeIsk"] == 16 * M and q["finalQuoteIsk"] == pytest.approx(80 * M, rel=1e-4)
    full = jp.quote_job(db, "D", "C-N4OD", 340_000)        # names work too; 160 x 340k = 54.4M is still under cost + margin
    assert full["finalQuoteIsk"] == pytest.approx(80 * M, rel=1e-4)
    far = jp.quote_job(db, 6, 1, 100_000)                  # E -> AC2E-3 is 20 LY loaded: the 260 tier
    assert far["advertisedRateCheck"]["advertisedIskPerM3"] == 260.0 and far["volumeChargeIsk"] == 26 * M
    assert far["standardTrip"]["loadedLy"] == pytest.approx(20, abs=0.01) and far["finalQuoteIsk"] == pytest.approx(100 * M, rel=1e-4)


def test_quote_job_scales_hulls_to_the_volume_and_caps_a_wave_at_three(db):
    _world(db)
    one = jp.quote_job(db, 5, 4, 340_000)
    two = jp.quote_job(db, 5, 4, 400_000)                  # 2 hulls, one wave: every leg burns twice the fuel, one cyno
    assert two["standardTrip"]["waves"] == [2] and two["requiredTrips"] == 2
    assert two["finalQuoteIsk"] == pytest.approx(1.25 * (2 * 32 * 1_476_000 + 32 * 524_000), rel=1e-3)
    assert two["finalQuoteIsk"] > one["finalQuoteIsk"] and jp.FLAG_MULTI_JF not in two["flags"]
    assert jp.quote_job(db, 5, 4, 1_200_000)["standardTrip"]["waves"] == [3, 1]


def test_moving_stock_inside_home_is_five_isk_per_m3_with_no_floors(db):
    _world(db)
    q = jp.quote_job(db, "AC2E-3", "AC2E-3", 200_000)
    assert q["finalQuoteIsk"] == 1 * M and q["effectiveIskPerM3"] == 5.0 and q["flags"] == [jp.FLAG_LOCAL]
    assert jp.quote_job(db, 1, 1, 10)["finalQuoteIsk"] == 50                    # no 15M minimum on a local move


def test_quote_job_reports_a_missing_system_and_respects_the_toggle(db, monkeypatch):
    _world(db)
    assert "Unknown pickup" in jp.quote_job(db, "Nowhere-X", "C-N4OD", 1_000)["error"]
    monkeypatch.setattr(jp, "ENABLE_JF_PRICING_ENGINE", False)
    assert jp.quote_job(db, 5, 4, 1_000) is None


# --------------------------------------------------------------- undercut the competitor's route fee
def ac2_to_cn():
    return [L("AC2E-3", "C-N4OD", 5.661, True), L("C-N4OD", "AC2E-3", 5.661, False)]


def test_price_is_ten_percent_under_the_competitors_route_fee_whatever_the_volume(monkeypatch):
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", True)
    for vol in (5_000, 30_000, 230_000):                            # they quoted 43,888,800 for each of these
        q = jp.price_quote(ac2_to_cn(), [Pickup("AC2E-3", vol, 5.661)])
        assert q["finalQuoteIsk"] == pytest.approx(0.9 * 43_888_800, rel=2e-3) and jp.FLAG_ANCHOR in q["flags"]
        assert q["floors"]["competitorAnchorIsk"] == pytest.approx(0.9 * 43_888_800, rel=2e-3)
        assert q["estimatedNetProfitIsk"] > 0.5 * q["totalTripCostIsk"]
    for vol, theirs in ((290_000, 46.6 * M), (340_000, 54.4 * M)):      # above ~246k m3 our 160/m3 passes the anchor
        big = jp.price_quote(ac2_to_cn(), [Pickup("AC2E-3", vol, 5.661)])
        assert big["finalQuoteIsk"] == 160 * vol and big["flags"] == [] and big["finalQuoteIsk"] <= theirs


def test_the_anchor_reproduces_their_y2ano_quote_and_never_undercuts_our_own_cost_floor(monkeypatch):
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", True)
    q = jp.price_quote(y2_job(), [Pickup("Y-2ANO", 100_000, 12.571)])  # they quoted 91,916,800
    assert q["finalQuoteIsk"] == pytest.approx(0.9 * 91_916_800, rel=2e-3)
    assert q["finalQuoteIsk"] > q["floors"]["tripCostFloorIsk"]
    monkeypatch.setattr(jp, "UNDERCUT", 0.5)                            # an anchor under cost + margin is overruled
    deep = jp.price_quote(y2_job(), [Pickup("Y-2ANO", 100_000, 12.571)])
    assert deep["finalQuoteIsk"] == deep["floors"]["tripCostFloorIsk"] and jp.FLAG_PROFIT in deep["flags"]


def test_the_fitted_fee_matches_every_competitor_quote_within_two_percent():
    for ly, jumps, price in jp.COMPETITOR_POINTS:
        assert jp.competitor_route_fee(ly, jumps) == pytest.approx(price, rel=0.02)
    assert jp.competitor_route_fee(12.571) == pytest.approx(91_916_800, rel=0.02)   # jumps estimated from the LY
    assert jp.competitor_route_fee(0) == 0.0


def test_anchor_skips_approved_bulk_and_local_moves_and_needs_two_points(monkeypatch):
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", True)
    monkeypatch.setattr(jp, "APPROVED_BULK_ENTITIES", {"Friendly Corp"})
    bulk = jp.price_quote(ac2_to_cn(), [Pickup("AC2E-3", 30_000, 5.661)], contract_type="bulk", client="Friendly Corp")
    assert bulk["floors"]["competitorAnchorIsk"] == 0 and bulk["finalQuoteIsk"] == pytest.approx(28.305 * M, abs=1)
    assert jp.local_quote(200_000)["finalQuoteIsk"] == 1 * M
    monkeypatch.setattr(jp, "COMPETITOR_POINTS", [(5.661, 1, 43_888_800.0)])
    assert jp.competitor_route_fee(5.661) == 0.0


# --------------------------------------------------------------- bulk jobs: the base moves to the destination
def test_bulk_job_prices_later_hauls_from_the_destination_and_adds_the_trip_home(db):
    _world(db)                                                 # AC2E-3 . A . B . C-N4OD . D, 4 LY apart (ids 1-5)
    q = jp.quote_bulk_job(db, [(5, 100_000), (3, 100_000), (2, 100_000)], 4)   # D, B, A -> C-N4OD
    h = q["hauls"]
    assert [x["base"] for x in h] == ["AC2E-3", "C-N4OD", "C-N4OD"]
    # haul 1 out 16 + loaded 4; haul 2 out 4 + back 4; haul 3 out 8 + back 8; cost 2M per LY flown
    assert [x["tripCostIsk"] for x in h] == pytest.approx([40 * M, 16 * M, 32 * M], rel=1e-4)
    assert [x["priceIsk"] for x in h] == pytest.approx([50 * M, 20 * M, 40 * M], rel=1e-4)
    assert q["returnHome"]["ly"] == pytest.approx(12, abs=0.01) and q["returnHome"]["costIsk"] == pytest.approx(24 * M, rel=1e-4)
    assert q["haulsSubtotalIsk"] == pytest.approx(110 * M, rel=1e-4)
    assert q["finalQuoteIsk"] == pytest.approx(140 * M, rel=1e-4)            # 1.25 x (88M + 24M)
    assert q["returnHomeSurchargeIsk"] == pytest.approx(30 * M, rel=1e-3) and jp.FLAG_RETURN_HOME in q["flags"]
    assert q["marginOverCost"] == pytest.approx(0.25, abs=1e-3) and q["totalVolumeM3"] == 300_000
    assert sum(x["allocatedIsk"] for x in h) == pytest.approx(q["finalQuoteIsk"], rel=1e-6)
    free = jp.quote_bulk_job(db, [(5, 100_000), (3, 100_000), (2, 100_000)], 4, bill_return_home=False)
    assert free["finalQuoteIsk"] == pytest.approx(110 * M, rel=1e-4) and free["estimatedNetProfitIsk"] < 0   # the trip home would eat it all


def test_a_bulk_job_that_ends_at_home_has_no_trip_home_to_pay_for(db):
    _world(db)
    q = jp.quote_bulk_job(db, [(5, 100_000), (5, 100_000)], 1)                # D -> AC2E-3 twice
    assert q["returnHome"]["costIsk"] == 0 and q["flags"] == []
    assert [x["base"] for x in q["hauls"]] == ["AC2E-3", "AC2E-3"]
    assert q["finalQuoteIsk"] == pytest.approx(160 * M, rel=1e-4)             # 16 LY out + 16 loaded: 260 tier, 80M each
    assert jp.quote_bulk_job(db, [], 1) == {"error": "No hauls."}


# --------------------------------------------------------------- the real cost model: fuel plus a cyno per jump
def test_default_cost_is_fuel_plus_liquid_ozone_for_one_cyno_per_jump(monkeypatch):
    monkeypatch.undo()                                          # back to the module defaults
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", False)
    assert jp.CYNO_COST_PER_JUMP_ISK == 800 * 85
    q = jp.price_quote(ac2_to_cn(), [Pickup("AC2E-3", 100_000, 5.661)])
    fuel = 2 * 5.661 * 2460 * 600
    assert q["totalActualFuelCost"] == pytest.approx(fuel, rel=1e-6)
    assert q["totalTripCostIsk"] == pytest.approx(fuel + 2 * 68_000, rel=1e-6)           # two jumps, two cynos
    assert q["finalQuoteIsk"] == pytest.approx(1.25 * (fuel + 136_000), rel=1e-6) and q["finalQuoteIsk"] < 28.3 * M
    three = jp.price_quote([L("A", "B", 5, False, hulls=3)], [Pickup("B", 1_000, 0.0)])
    assert three["totalTripCostIsk"] == pytest.approx(3 * 5 * 2460 * 600 + 68_000)       # three hulls, still one cyno


def test_the_nine_jump_bulk_job_costs_83m_not_112m(db, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(jp, "COMPETITOR_ANCHOR_ENABLED", False)
    _world(db)
    q = jp.quote_bulk_job(db, [(5, 100_000), (3, 100_000), (2, 100_000)], 4)
    assert q["totalTripCostIsk"] == pytest.approx(56 * 1_476_000 + 9 * 68_000, rel=1e-3)   # 56 LY, 9 jumps
    assert q["finalQuoteIsk"] == pytest.approx(1.25 * q["totalTripCostIsk"], rel=1e-3)
    assert q["marginOverCost"] == pytest.approx(0.25, abs=2e-3)


# --------------------------------------------------------------- chains: triangles and fleets flown together
def test_a_triangle_is_priced_leg_by_leg_from_where_the_fleet_is(db):
    _world(db)       # AC2E-3 (1) . A (2) . B (3) . C-N4OD (4) . D (5); 4 LY apart. B stands in for R3W.
    q = jp.quote_chain(db, [(1, 3, 100_000), (3, 4, 100_000), (3, 4, 100_000)])
    assert [(h["base"], h["pickup"], h["destination"]) for h in q["hauls"]] == [
        ("AC2E-3", "AC2E-3", "B"), ("B", "B", "C-N4OD"), ("C-N4OD", "B", "C-N4OD")]
    assert [h["tripCostIsk"] for h in q["hauls"]] == pytest.approx([16 * M, 8 * M, 16 * M], rel=1e-4)
    assert [h["priceIsk"] for h in q["hauls"]] == pytest.approx([20 * M, 16 * M, 20 * M], rel=1e-4)
    assert q["returnHome"]["ly"] == pytest.approx(12, abs=0.01)              # C-N4OD -> AC2E-3 empty
    assert q["finalQuoteIsk"] == pytest.approx(1.25 * (40 + 24) * M, rel=1e-4) and q["marginOverCost"] == pytest.approx(0.25, abs=1e-3)
    assert q["finalQuoteIsk"] > 0 and q["estimatedNetProfitIsk"] > 0


def test_one_courier_picked_up_at_d_dropped_at_f_and_back_home_always_clears_the_margin(db):
    _world(db)
    for pickup, drop, vol in ((5, 2, 50_000), (5, 6, 340_000), (3, 6, 10_000), (2, 5, 600_000)):
        q = jp.quote_chain(db, [(pickup, drop, vol)], contract_type="courier")
        assert q["estimatedNetProfitIsk"] >= 0.25 * q["totalTripCostIsk"] - 1, (pickup, drop, vol)
        assert q["finalQuoteIsk"] >= jp.MIN_CONTRACT_TRUNK_ISK


def test_a_million_m3_needs_three_jfs_and_pays_for_every_hull_on_every_leg(db):
    _world(db)
    q = jp.quote_chain(db, [(5, 4, 1_000_000)])                               # D -> C-N4OD, 3 hulls
    assert q["fleetHulls"] is None and q["hauls"][0]["base"] == "AC2E-3"
    per_ly = 3 * 1_476_000 + 524_000                                          # fuel for 3 hulls, one cyno-ish overhead
    assert q["totalTripCostIsk"] == pytest.approx((16 + 4 + 12) * per_ly, rel=1e-3)     # out, loaded and home, all 3 hulls
    assert q["returnHome"]["costIsk"] == pytest.approx(12 * per_ly, rel=1e-3)
    assert q["finalQuoteIsk"] == pytest.approx(1.25 * 32 * per_ly, rel=1e-3) and q["marginOverCost"] == pytest.approx(0.25, abs=2e-3)
    assert q["haulsSubtotalIsk"] == pytest.approx(160 * M, rel=1e-4)            # 160/m3 alone wouldn't cover the trip home


def test_a_small_pickup_in_the_same_run_flies_with_one_jf_and_the_spares_go_home(db):
    _world(db)
    q = jp.quote_chain(db, [(5, 4, 1_000_000), (2, 4, 50_000)])             # D -> C-N (3 JFs), then A -> C-N (1 JF)
    assert q["fleetHulls"] is None
    assert q["hauls"][1]["tripCostIsk"] == pytest.approx((8 + 8) * 2 * M, rel=1e-3)         # A pickup: one hull, 8 out + 8 loaded
    spare_home = 12 * (2 * 1_476_000 + 524_000)                                # 2 spare JFs C-N -> AC2
    last_home = 12 * (1_476_000 + 524_000)                                     # the last JF, C-N -> AC2
    assert q["returnHome"]["costIsk"] == pytest.approx(spare_home + last_home, rel=1e-3)
    together = jp.quote_chain(db, [(5, 4, 1_000_000), (2, 4, 50_000)], fleet_together=True)
    assert together["fleetHulls"] == 3 and together["hauls"][1]["tripCostIsk"] > q["hauls"][1]["tripCostIsk"]
    assert together["totalTripCostIsk"] > q["totalTripCostIsk"]


def test_a_big_pickup_after_a_small_one_brings_the_extra_jfs_out_from_home(db):
    _world(db)
    q = jp.quote_chain(db, [(2, 4, 50_000), (5, 4, 1_000_000)])             # one JF, then three
    big = q["hauls"][1]["tripCostIsk"]
    main = 4 * (1_476_000 + 524_000)                                           # the JF already at C-N: C-N -> D, 4 LY
    joiners = 16 * (2 * 1_476_000 + 524_000)                                   # 2 more from AC2 -> D, 16 LY
    loaded = 4 * (3 * 1_476_000 + 524_000)                                     # D -> C-N with all three
    assert big == pytest.approx(main + joiners + loaded, rel=1e-3)
    assert q["returnHome"]["costIsk"] == pytest.approx(12 * (3 * 1_476_000 + 524_000), rel=1e-3)   # all three home


def test_runs_of_small_pickups_never_use_more_than_one_jf(db):
    _world(db)
    q = jp.quote_chain(db, [(5, 4, 300_000), (3, 4, 250_000), (2, 4, 100_000)])
    assert [h["tripCostIsk"] for h in q["hauls"]] == pytest.approx([40 * M, 16 * M, 32 * M], rel=1e-3)   # one JF each
    assert q["returnHome"]["costIsk"] == pytest.approx(12 * 2 * M, rel=1e-3)   # one JF home
    assert q["finalQuoteIsk"] >= 1.25 * q["totalTripCostIsk"] - 1


def test_every_quote_can_show_a_list_price_with_ten_percent_off_without_changing_what_is_paid(db):
    _world(db)
    q = jp.quote_chain(db, [(5, 4, 100_000)])
    d = q["display"]
    assert d["youPayIsk"] == q["finalQuoteIsk"] and d["discountPct"] == 10.0
    assert d["listPriceIsk"] == pytest.approx(q["finalQuoteIsk"] / 0.9, abs=1) and d["youSaveIsk"] > 0
    assert jp.price_quote(ac2_to_cn(), [Pickup("AC2E-3", 100_000, 5.661)])["display"]["youPayIsk"] > 0
