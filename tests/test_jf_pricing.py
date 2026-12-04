"""JF pricing sidecar: rates, deadhead, floors, multi-hull fuel protection, and whether the
per-m3 rate we advertise is the rate a customer is quoted."""
import copy

import pytest

from app.services import jf_pricing as jp
from app.services.jf_pricing import Leg, Pickup

FUEL_LY = 2460 * 600          # Nomad at 0.30: 1,476,000 ISK per LY


def L(frm, to, ly, loaded, hulls=1):
    return Leg(frm, to, ly, loaded, hulls)


def spoke(ly=7.0):
    """Hub -> spoke empty, spoke -> hub loaded."""
    return [L("C-N4OD", "Y-2ANO", ly, False), L("Y-2ANO", "C-N4OD", ly, True)]


def loop(hulls=1):
    """AC2E-3 in, Y-2ANO and LBGI-2 chained through C-N4OD, out to AC2E-3 (20 empty LY)."""
    return [L("AC2E-3", "C-N4OD", 5, False, hulls), L("C-N4OD", "Y-2ANO", 6, False, hulls),
            L("Y-2ANO", "C-N4OD", 6, True, hulls), L("C-N4OD", "LBGI-2", 4, False, hulls),
            L("LBGI-2", "C-N4OD", 4, True, hulls), L("C-N4OD", "AC2E-3", 5, False, hulls)]


# --------------------------------------------------------------- (a) one jump: courier vs bulk
def test_one_jump_courier_and_bulk_use_160_and_differ_only_by_collateral():
    p = [Pickup("Y-2ANO", 100_000, 7.0)]
    c = jp.price_quote(spoke(), p, contract_type="courier", collateral_isk=7_000_000_000)
    b = jp.price_quote(spoke(), p, contract_type="bulk", collateral_isk=7_000_000_000)
    assert c["volumeChargeIsk"] == b["volumeChargeIsk"] == 16_000_000
    assert c["collateralFeeIsk"] == 10_000_000 and b["collateralFeeIsk"] == 0     # 0.5% of the 2B above 5B
    assert c["deadheadChargeIsk"] == b["deadheadChargeIsk"] == 14_000_000          # 7 empty LY x 2M
    assert c["finalQuoteIsk"] == 40_000_000 and b["finalQuoteIsk"] == 30_000_000
    free = jp.price_quote(spoke(), p, contract_type="courier", collateral_isk=5_000_000_000)
    assert free["collateralFeeIsk"] == 0


def test_approved_bulk_gets_ten_percent_off_the_volume_charge_only(monkeypatch):
    p = [Pickup("Y-2ANO", 100_000, 7.0)]
    monkeypatch.setattr(jp, "APPROVED_BULK_ENTITIES", {"Friendly Corp"})
    q = jp.price_quote(spoke(), p, contract_type="bulk", client="Friendly Corp")
    assert q["discountAppliedIsk"] == 1_600_000 and q["finalQuoteIsk"] == 28_400_000
    assert q["advertisedRateCheck"]["advertisedIskPerM3"] == 144.0
    assert jp.price_quote(spoke(), p, contract_type="bulk", client="Someone")["discountAppliedIsk"] == 0
    assert jp.price_quote(spoke(), p, contract_type="courier", client="Friendly Corp")["discountAppliedIsk"] == 0


def test_a_discounted_quote_can_not_fall_below_the_fuel_floor():
    p = [Pickup("Y-2ANO", 100_000, 7.0)]
    q = jp.price_quote(spoke(), p, contract_type="bulk", is_approved_bulk=True, deadhead_billing="absorbed")
    assert q["finalQuoteIsk"] == pytest.approx(14 * FUEL_LY * 1.25)               # 25.83M, not 14.4M
    assert jp.FLAG_PROFIT in q["flags"]


# --------------------------------------------------------------- (b) beyond one jump
def test_multi_jump_uses_260_and_the_70m_floor():
    legs = [L("C-N4OD", "M1", 6, False), L("M1", "Far", 6, False),
            L("Far", "M1", 6, True), L("M1", "C-N4OD", 6, True)]
    q = jp.price_quote(legs, [Pickup("Far", 50_000, 12.0)])
    assert q["volumeChargeIsk"] == 13_000_000                                      # 50k x 260
    assert q["deadheadChargeIsk"] == 24_000_000                                    # 12 empty LY
    assert q["preFloorIsk"] == 37_000_000 and q["finalQuoteIsk"] == 70_000_000
    assert jp.FLAG_MULTI_JUMP in q["flags"] and q["floors"]["multiJumpFloorApplies"]
    big = jp.price_quote(legs, [Pickup("Far", 340_000, 12.0)])
    assert big["volumeChargeIsk"] == 88_400_000 and not big["floors"]["floorTopUpIsk"]


def test_minimum_contract_floors_trunk_vs_offroute():
    near = jp.price_quote([L("C-N4OD", "X", 1, False), L("X", "C-N4OD", 1, True)], [Pickup("X", 1_000, 1.0)],
                          deadhead_billing="absorbed")
    far = jp.price_quote([L("P", "Q", 1, False), L("Q", "P", 1, True)], [Pickup("Q", 1_000, 1.0)],
                         deadhead_billing="absorbed")
    assert near["floors"]["applicableMinimumFloorIsk"] == 15_000_000 and jp.FLAG_MIN_TRUNK in near["flags"]
    assert far["floors"]["applicableMinimumFloorIsk"] == 25_000_000 and jp.FLAG_MIN_OFF in far["flags"]
    assert near["finalQuoteIsk"] == 15_000_000 and far["finalQuoteIsk"] == 25_000_000


# --------------------------------------------------------------- (c) hub-and-spoke loop
def test_chained_hub_spoke_loop_charges_empty_legs_once_and_loaded_legs_by_volume():
    pk = [Pickup("Y-2ANO", 120_000, 6.0, roundtrip_empty_ly=22), Pickup("LBGI-2", 80_000, 4.0, roundtrip_empty_ly=18)]
    q = jp.price_quote(loop(), pk)
    loaded = [r for r in q["ledger"] if r["type"] == "loaded"]
    empty = [r for r in q["ledger"] if r["type"] == "empty"]
    assert q["volumeChargeIsk"] == 32_000_000                                      # 200k x 160, both within 10 LY
    assert sum(r["chargeIsk"] for r in loaded) == pytest.approx(32_000_000)
    assert [r["ly"] for r in empty] == [5, 6, 4, 5] and sum(r["chargeIsk"] for r in empty) == 40_000_000
    assert all(r["chargeIsk"] == 0 or r["type"] == "loaded" or r["chargeIsk"] == r["ly"] * 2_000_000 for r in q["ledger"])
    assert q["finalQuoteIsk"] == 72_000_000 and q["totalActualFuelCost"] == pytest.approx(30 * FUEL_LY)
    assert q["estimatedNetProfitIsk"] == pytest.approx(72_000_000 - 30 * FUEL_LY)
    solo = jp.price_quote(loop(), pk, pricing_mode="per_pickup_roundtrip")
    assert solo["deadheadChargeIsk"] == 80_000_000 > q["deadheadChargeIsk"]        # chaining saves 40M of empty flying


# --------------------------------------------------------------- (d) 1, 3 and 10 JFs
@pytest.mark.parametrize("hulls,passes", [(1, 3), (3, 1), (10, 1)])
def test_more_hulls_never_raise_the_bill_until_fuel_does_and_never_run_at_a_loss(hulls, passes):
    pk = [Pickup("Y-2ANO", 400_000, 6.0), Pickup("LBGI-2", 300_000, 4.0)]          # 700k m3 = 3 trips
    legs = [x for _ in range(passes) for x in loop(hulls)]
    q = jp.price_quote(legs, pk, hull_trips=hulls * passes)
    assert q["requiredTrips"] == 3 and q["activeHullCount"] == hulls
    assert q["finalQuoteIsk"] >= 1.25 * q["totalActualFuelCost"] - 0.01
    assert q["estimatedNetProfitIsk"] > 0
    assert q["volumeChargeIsk"] == 112_000_000 and q["deadheadChargeIsk"] == 120_000_000   # anchored to 3 hulls' worth
    if hulls <= 3:
        assert q["finalQuoteIsk"] == 232_000_000 and not q["floors"]["floorTopUpIsk"]
        assert q["totalActualFuelCost"] == pytest.approx(90 * FUEL_LY)
    else:                                                                          # 10 hulls burn 300 LY of fuel
        assert q["totalActualFuelCost"] == pytest.approx(300 * FUEL_LY)
        assert q["finalQuoteIsk"] == pytest.approx(300 * FUEL_LY * 1.25) and q["finalQuoteIsk"] > 232_000_000
        assert jp.FLAG_MULTI_JF in q["flags"]


# --------------------------------------------------------------- is the advertised rate what we charge?
def test_passthrough_deadhead_pushes_the_rate_far_above_advertised_and_says_so():
    """The case behind this check: advertise 160, and a 100k m3 one-jump run is quoted 300."""
    q = jp.price_quote(spoke(), [Pickup("Y-2ANO", 100_000, 7.0)])
    chk = q["advertisedRateCheck"]
    assert (chk["advertisedIskPerM3"], chk["effectiveIskPerM3ExCollateral"]) == (160.0, 300.0)
    assert not chk["withinAdvertised"] and chk["deadheadIskPerM3"] == 140.0
    assert jp.FLAG_DEADHEAD_OVER in q["flags"]
    hub = jp.price_quote(loop(), [Pickup("Y-2ANO", 120_000, 6.0), Pickup("LBGI-2", 80_000, 4.0)])
    assert hub["effectiveIskPerM3"] == 360.0                                       # the "350 instead of 160" case
    assert hub["advertisedRateCheck"]["withinAdvertised"] is False


@pytest.mark.parametrize("legs_fn,ly,tier", [(lambda: spoke(7.0), 7.0, 160.0),
                                             (lambda: [L("C-N4OD", "M", 6, False), L("M", "F", 6, False),
                                                       L("F", "M", 6, True), L("M", "C-N4OD", 6, True)], 12.0, 260.0)])
def test_absorbed_deadhead_holds_the_advertised_rate_from_the_published_volume(legs_fn, ly, tier):
    """With deadhead absorbed, the rate is exactly the advertised one at and above the
    volume the rate card publishes, and only floors lift it below that."""
    probe = jp.price_quote(legs_fn(), [Pickup("P", 100_000, ly)], deadhead_billing="absorbed")
    start = probe["advertisedRateCheck"]["volumeAtWhichAdvertisedRateHoldsM3"]
    assert start <= jp.HULL_CAPACITY_M3
    for vol in sorted({start, start + 1, 300_000, 340_000}):
        q = jp.price_quote(legs_fn(), [Pickup("P", vol, ly)], deadhead_billing="absorbed")
        assert q["advertisedRateCheck"]["withinAdvertised"], vol
        assert q["effectiveIskPerM3"] == pytest.approx(tier, abs=0.01), vol
    low = jp.price_quote(legs_fn(), [Pickup("P", start - 5_000, ly)], deadhead_billing="absorbed")
    assert not low["advertisedRateCheck"]["withinAdvertised"] and jp.FLAG_FLOOR_OVER in low["flags"]


def test_effective_rate_is_never_below_advertised_across_a_sweep():
    for vol in range(5_000, 340_001, 15_000):
        for billing in ("passthrough", "absorbed"):
            q = jp.price_quote(loop(), [Pickup("Y-2ANO", vol * 0.6, 6.0), Pickup("LBGI-2", vol * 0.4, 4.0)],
                               deadhead_billing=billing)
            assert q["advertisedRateCheck"]["effectiveIskPerM3ExCollateral"] >= 160.0 - 0.01
            assert q["finalQuoteIsk"] >= 1.25 * q["totalActualFuelCost"] - 0.01


def test_rate_card_publishes_the_minimums_and_where_rates_apply():
    c = jp.advertised_rate_card()
    assert c["oneJump"]["rateIskPerM3"] == 160 and c["multiJump"]["rateIskPerM3"] == 260
    assert c["oneJump"]["rateAppliesFromM3"] == 93_750 and c["multiJump"]["rateAppliesFromM3"] == 269_231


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
    assert q["volumeChargeIsk"] == 19_200_000 and q["deadheadChargeIsk"] == 22_000_000
    assert q["totalActualFuelCost"] == 41_820 * 600                                # the planner's isotopes at the given price
    assert data == before                                                           # the plan is untouched
    out = jp.with_quote(data, fuel_prices={17889: 600.0})
    assert out is not data and "pricingQuote" in out and "pricingQuote" not in data
    default_price = jp.quote_plan(data)
    assert default_price["totalActualFuelCost"] == 41_820 * jp.ISOTOPE_PRICE_ISK    # fallback price when none is given


def test_the_toggle_turns_the_engine_off(monkeypatch):
    monkeypatch.setattr(jp, "ENABLE_JF_PRICING_ENGINE", False)
    data = _plan()
    assert jp.quote_plan(data) is None and jp.with_quote(data) is data
