"""Hauling v2 quote engine: the pricing rules agreed on 2026-12-06, checked against the
worked examples from that session (real distances, 600 ISK per isotope)."""
import pytest
from dataclasses import replace

from app.services.hauling_v2 import pricing as p

M = 1_000_000
SAVED = {p._rk("AC2E-3", "C-N4OD"): 43_888_800, p._rk("B32-14", "C-N4OD"): 30_000_000,
         p._rk("K8L-X7", "C-N4OD"): 35_017_600, p._rk("3WE-KY", "C-N4OD"): 37_124_000}


# ------------------------------------------------------------------ typed numbers

@pytest.mark.parametrize("text, value", [
    ("340k", 340_000), ("30m", 30 * M), ("1b", 1e9), ("1.5B", 1.5e9), ("12,500,000", 12_500_000),
    ("30,0000.00", 300_000), ("250 000 m3", 250_000), ("288k m³", 288_000), ("2b isk", 2e9),
    ("0", 0), ("  45.5m ", 45.5 * M), ("3t", 3e12)])
def test_amounts_are_read_the_way_people_type_them(text, value):
    assert p.parse_amount(text) == pytest.approx(value)


# How the same number is written around the world: text, as any amount, as a haul's m³ or ISK.
SEPARATORS = [
    ("825448,6", 825_448.6, 825_448.6), ("825.448,6", 825_448.6, 825_448.6), ("825,448.6", 825_448.6, 825_448.6),
    ("825 448,6", 825_448.6, 825_448.6), ("825\u00a0448,6 m³", 825_448.6, 825_448.6), ("825'448.6", 825_448.6, 825_448.6),
    ("343,702.9", 343_702.9, 343_702.9), ("343702,9", 343_702.9, 343_702.9), ("343.702,9", 343_702.9, 343_702.9),
    ("343,702", 343_702, 343_702), ("1,500", 1_500, 1_500),            # three digits after one comma: thousands
    ("343.702", 343.702, 343_702), ("54.400", 54.4, 54_400),           # ... after one dot: a decimal, but thousands for cargo
    ("0,500", 0.5, 0.5), ("0.500", 0.5, 0.5), ("12,50", 12.5, 12.5), ("1234,567", 1_234.567, 1_234.567), (",5", 0.5, 0.5),
    ("1,5b", 1.5e9, 1.5e9), ("2,125b", 2.125e9, 2.125e9), ("2.125b", 2.125e9, 2.125e9), ("340,5k", 340_500, 340_500),
    ("1.234.567", 1_234_567, 1_234_567), ("1.234.567,89", 1_234_567.89, 1_234_567.89), ("1,234,567.89", 1_234_567.89, 1_234_567.89),
    ("343703.7", 343_703.7, 343_703.7), ("497,203.99", 497_203.99, 497_203.99), ("8254486", 8_254_486, 8_254_486),
    ("1.234,5.6", None, None), ("1.2.3", None, None), ("54.40.000", None, None), ("https://janice.e-351.com/a/AbC123", None, None),
]


@pytest.mark.parametrize("text, amount, cargo", SEPARATORS)
def test_commas_and_dots_are_read_either_way_round(text, amount, cargo):
    """A customer who writes 825448,6 means 825,448.6, not 8,254,486 (ten times the haul)."""
    from app.utils import parse_cargo
    for got, want in ((p.parse_amount(text), amount), (parse_cargo(text), cargo)):
        assert got is None if want is None else got == pytest.approx(want), text


def test_the_page_reads_a_typed_amount_back_by_the_same_rules():
    """hauling-v2.js shows what a typed m³ will be read as; it follows parse_cargo (checked
    case by case in a browser when either changes: see SEPARATORS)."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "app/web/static/hauling-v2.js").read_text()
    assert "function readAmount" in js and "parse_cargo" in js and "hv-read" in js


@pytest.mark.parametrize("text", ["", None, "abc", "k", "-5m", "1.2.3", "12q", "nan", "inf"])
def test_unreadable_amounts_are_none(text):
    assert p.parse_amount(text) is None


# ------------------------------------------------------------------ load classes

def test_load_class_steps_where_an_economizer_comes_off():
    assert [p.load_class(v) for v in (1, 164_985, 164_986, 209_340, 209_341, 267_571, 267_572, 340_000)] \
        == [1, 1, 2, 2, 3, 3, 4, 4]
    assert [p.economizers_fitted(v) for v in (100_000, 200_000, 250_000, 340_000)] == [3, 2, 1, 0]
    assert [p.load_step(v) for v in (100_000, 200_000, 250_000, 340_000)] == [0.0, 0.03, 0.06, 0.10]
    assert p.load_class(0) == 1 and p.load_class(9e9) == 4


def test_a_full_hold_never_prices_above_the_competitor_because_of_load():
    s = p.DEFAULTS
    assert (1 - s.undercut) * (1 + max(s.load_steps)) <= 1.0


def test_pickups_split_into_hull_loads():
    assert p.split_loads(0) == [] and p.split_loads(100_000) == [100_000]
    assert p.split_loads(500_000) == pytest.approx([343_703, 156_297])
    assert p.split_loads(343_703 * 3) == pytest.approx([343_703] * 3)       # an exact multiple: no empty load
    assert sum(p.split_loads(5_000_000)) == pytest.approx(5_000_000) and len(p.split_loads(5_000_000)) == 15


# ------------------------------------------------------------------ the competitors

@pytest.mark.parametrize("frm, ly, quoted", [
    ("B32-14", 1.185, 30.0), ("K8L-X7", 3.002, 35.0176), ("3WE-KY", 3.634, 37.124),
    ("AC2E-3", 5.661, 43.8888), ("LJ-TZW", 9.811, 57.7336), ("ZUE-NS", 10.278, 84.2944),
    ("Y-2ANO", 12.563, 91.9168)])
def test_the_estimate_reproduces_their_quotes_to_their_hub(frm, ly, quoted):
    price, source = p.competitor_price(p.Route(frm, "C-N4OD", ly))
    assert source == "estimate" and price / M == pytest.approx(quoted, abs=0.75)


@pytest.mark.parametrize("frm, to, ly, hub_to_pickup, quoted", [
    ("RE-C26", "6F-H3W", 4.297, 2.68, 49.8656), ("9-VO0Q", "NDH-NV", 4.518, 2.79, 50.9472),
    ("YZS5-4", "YVBE-E", 4.271, 4.07, 51.9824), ("TEG-SD", "YVBE-E", 9.892, 9.33, 78.396),
    ("KVN-36", "6F-H3W", 9.906, 10.43, 79.8688)])
def test_the_estimate_reproduces_their_off_hub_quotes(frm, to, ly, hub_to_pickup, quoted):
    price, _ = p.competitor_price(p.Route(frm, to, ly, hub_to_pickup))
    assert price / M == pytest.approx(quoted, abs=0.6)


def test_a_real_quote_on_file_beats_the_estimate_in_either_direction():
    assert p.competitor_price(p.Route("AC2E-3", "C-N4OD", 5.661), SAVED) == (43_888_800, "quote")
    assert p.competitor_price(p.Route("c-n4od", "ac2e-3", 5.661), SAVED) == (43_888_800, "quote")
    assert p.competitor_price(p.Route("AC2E-3", "C-N4OD", 5.661))[1] == "estimate"


def test_the_rate_card():
    assert p.rate_card_price(9.9, 250_000) == 36_750_000            # under the minimum
    assert p.rate_card_price(9.9, 262_500) == 36_750_000            # exactly at it
    assert p.rate_card_price(9.9, 340_000) == 47_600_000
    assert p.rate_card_price(10.0, 100_000) == 36_750_000 and p.rate_card_price(10.1, 100_000) == 73_500_000
    assert p.rate_card_price(12.5, 340_000) == 95_200_000


# ------------------------------------------------------------------ couriers

def test_a_courier_is_ten_percent_under_the_competitor_plus_its_load_class():
    q = p.courier_quote(p.Route("AC2E-3", "C-N4OD", 5.661), 250_000, 14.0 * M, saved=SAVED)
    assert q.rule == p.RULE_UNDERCUT and q.load_class == 3 and q.step == 0.06
    assert q.price == pytest.approx(43_888_800 * 0.9 * 1.06) and q.price < q.competitor
    assert q.floor == 29 * M and q.profit == pytest.approx(q.price - 14 * M)
    assert q.competitor_source == "quote" and q.rate_card == 36_750_000
    assert q.vs_competitor == pytest.approx(-0.046) and q.collateral_fee == 0 and not q.flags
    small = p.courier_quote(p.Route("AC2E-3", "C-N4OD", 5.661), 20_000, 13.0 * M, saved=SAVED)
    assert small.price == pytest.approx(43_888_800 * 0.9) and small.vs_competitor == pytest.approx(-0.10)


def test_too_little_profit_lifts_the_price_toward_the_competitor_only_as_far_as_needed():
    """B32-14 to C-N4OD: they charge 30M, ten under is 27M, but the trip from home burns
    14.8M, so the price rises to fuel + 15M = 29.8M: still under them."""
    q = p.courier_quote(p.Route("B32-14", "C-N4OD", 1.185), 100_000, 14.8 * M, saved=SAVED)
    assert q.rule == p.RULE_LIFTED and q.price == pytest.approx(29.8 * M)
    assert q.target == pytest.approx(27 * M) and -0.01 < q.vs_competitor < 0 and not q.flags
    assert q.profit == pytest.approx(15 * M)


def test_when_fuel_alone_demands_it_the_floor_is_quoted_above_the_competitor():
    q = p.courier_quote(p.Route("B32-14", "C-N4OD", 1.185), 100_000, 22.2 * M, saved=SAVED)
    assert q.rule == p.RULE_FLOOR and q.price == pytest.approx(37.2 * M) and q.price > q.competitor
    assert q.flags == [p.FLAG_OVER_COMPETITOR] and q.vs_competitor == pytest.approx(0.24)


def test_collateral_fee_is_on_the_part_above_five_billion():
    r = p.Route("AC2E-3", "C-N4OD", 5.661)
    assert p.courier_quote(r, 20_000, M, collateral=5e9).collateral_fee == 0
    q = p.courier_quote(r, 20_000, M, collateral=25e9, saved=SAVED)
    assert q.collateral_fee == pytest.approx(100 * M) and q.total == pytest.approx(q.price + 100 * M)


def test_couriers_over_the_caps_get_no_price():
    r = p.Route("AC2E-3", "C-N4OD", 5.661)
    big = p.courier_quote(r, 340_001, M)
    assert (big.rule, big.refusal, big.price) == (p.RULE_REFUSED, "volume", 0)
    assert p.courier_quote(r, 340_000, M).rule != p.RULE_REFUSED
    rich = p.courier_quote(r, 1000, M, collateral=40e9 + 1)
    assert (rich.rule, rich.refusal) == (p.RULE_REFUSED, "collateral")
    assert big.competitor > 0 and big.rate_card > 0          # the comparison is still there for the owner


def test_cherry_members_pay_the_hub_price_in_either_direction():
    for frm, to, price in (("AC2E-3", "L-A5XP", 25), ("R3W-XU", "AC2E-3", 25), ("AC2E-3", "6F-H3W", 30),
                           ("C-N4OD", "AC2E-3", 35), ("ac2e-3", "c-n4od", 35)):
        q = p.courier_quote(p.Route(frm, to, 2.0, 5.0), 300_000, 5 * M, tier=p.TIER_CHERRY)
        assert (q.rule, q.price) == (p.RULE_HUB, price * M), (frm, to)
        assert q.competitor > 0 and not q.flags
    # everyone else, and hub-to-hub runs that skip home, use the formula (the fitted estimate here)
    fitted = replace(p.DEFAULTS, comp_rate_m3=0)
    assert p.courier_quote(p.Route("AC2E-3", "R3W-XU", 1.725, 5.661), 10_000, 4 * M, s=fitted).rule == p.RULE_UNDERCUT
    assert p.courier_quote(p.Route("R3W-XU", "6F-H3W", 2.932, 4.613), 10_000, 8 * M,
                           tier=p.TIER_CHERRY, s=fitted).rule == p.RULE_UNDERCUT
    assert p.DEFAULTS.hub_price("AC2E-3", "AC2E-3") is None and p.DEFAULTS.hub_price("AC2E-3", "Jita") is None


def test_a_hub_price_that_no_longer_covers_fuel_and_profit_is_flagged_and_kept():
    q = p.courier_quote(p.Route("AC2E-3", "C-N4OD", 5.661), 250_000, 21 * M, tier=p.TIER_CHERRY)
    assert q.price == 35 * M and q.flags == [p.FLAG_HUB_UNDER_FLOOR] and q.floor == 36 * M


def test_a_customer_discount_never_goes_under_the_floor():
    r = p.Route("AC2E-3", "C-N4OD", 5.661)
    q = p.courier_quote(r, 20_000, 13 * M, discount=0.10, saved=SAVED)
    assert q.price == pytest.approx(43_888_800 * 0.9 * 0.9) and q.discount == 0.10 and not q.flags
    tight = p.courier_quote(r, 20_000, 23 * M, discount=0.10, saved=SAVED)       # floor 38M, target 39.5M
    assert tight.price == pytest.approx(38 * M) and tight.flags == [p.FLAG_DISCOUNT_CAPPED]
    lifted = p.courier_quote(p.Route("B32-14", "C-N4OD", 1.185), 10_000, 14.8 * M, discount=0.2, saved=SAVED)
    assert lifted.price == pytest.approx(29.8 * M)                               # already at the floor


# ------------------------------------------------------------------ bulk

def _example_job():
    """1,000,000 m3 from three systems to C-N4OD (the worked example)."""
    return [p.Pickup(p.Route("B32-14", "C-N4OD", 1.185), 300_000),
            p.Pickup(p.Route("K8L-X7", "C-N4OD", 3.002), 500_000),
            p.Pickup(p.Route("3WE-KY", "C-N4OD", 3.634), 200_000)]


def test_a_bulk_job_is_its_loads_as_couriers_plus_handling():
    q = p.bulk_quote(_example_job(), 38.3 * M, saved=SAVED)
    assert [(ld["from"], ld["load_class"]) for ld in q.loads] == [
        ("B32-14", 4), ("K8L-X7", 4), ("K8L-X7", 1), ("3WE-KY", 2)]
    assert [ld["price"] / M for ld in q.loads] == pytest.approx([29.7, 34.667, 31.516, 34.414], abs=0.01)
    assert q.rule == p.RULE_BULK and q.price / M == pytest.approx(143.33, abs=0.02)
    assert q.floor == pytest.approx((38.3 + 4 * 15) * M) and q.m3 == pytest.approx(1_000_000)
    assert q.competitor / M == pytest.approx(30 + 35.0176 * 2 + 37.124) and q.competitor_source == "quote"
    assert q.rate_card / M == pytest.approx(42.0 + 343_703 * 140 / M + 36.75 + 36.75)
    assert q.profit / M == pytest.approx(105.03, abs=0.02) and q.collateral_fee == 0
    assert -0.01 > q.vs_rate_card > -0.15                     # under the rate card, not far under


def test_a_bulk_job_never_earns_less_than_the_minimum_per_load():
    q = p.bulk_quote(_example_job(), 120 * M, saved=SAVED)
    assert q.rule == p.RULE_FLOOR and q.price == pytest.approx(180 * M) and q.flags == [p.FLAG_OVER_COMPETITOR]
    assert p.bulk_quote([], 0).price == 0 and p.bulk_quote([], 0).loads == []


def test_bulk_mixes_real_quotes_and_estimates_and_takes_a_discount():
    job = _example_job() + [p.Pickup(p.Route("LJ-TZW", "C-N4OD", 9.811), 100_000)]
    q = p.bulk_quote(job, 60 * M, saved=SAVED, discount=0.05)
    assert q.competitor_source == "mixed" and len(q.loads) == 5
    assert q.price == pytest.approx(q.target * 0.95) and q.snapshot()["loads"][4]["competitor_source"] == "estimate"


# ------------------------------------------------------------------ paid up front

def test_an_upfront_reward_is_checked_against_fuel_and_against_the_quote():
    ok = p.upfront_check(150 * M, 143 * M, 38 * M)
    assert not ok["flagged"] and ok["owed"] == 0 and ok["over"] == 7 * M and ok["profit"] == 112 * M
    short = p.upfront_check(120 * M, 143 * M, 38 * M)
    assert short["flagged"] and short["owed"] == 23 * M and short["shortfall_share"] == pytest.approx(0.1608)
    assert not short["loses_money"]
    assert p.upfront_check(30 * M, 143 * M, 38 * M)["loses_money"]


def test_the_five_percent_tolerance_is_only_for_customers_who_have_it():
    near = dict(reward=137 * M, standard_price=143 * M, added_fuel_isk=38 * M)          # 4.2% short
    assert p.upfront_check(**near)["flagged"] and p.upfront_check(**near)["owed"] == 6 * M
    trusted = p.upfront_check(**near, tolerant=True)
    assert not trusted["flagged"] and trusted["owed"] == 0 and trusted["shortfall"] == 6 * M
    far = p.upfront_check(130 * M, 143 * M, 38 * M, tolerant=True)                       # 9% short
    assert far["flagged"] and far["owed"] == 13 * M


# ------------------------------------------------------------------ fuel, snapshot, settings

def test_standalone_fuel_matches_the_worked_numbers():
    """AC2E-3 -> C-N4OD and back, a Nomad at 2,460 isotopes/LY with Prototype economizers,
    600 ISK an isotope: 12.95M for a small load up to 14.83M for a full hold."""
    kw = dict(hull_fuel_per_ly=2460.0, economizer_saving=0.10, isotope_price=600.0)
    got = [p.standalone_fuel_isk(0, 5.661, 5.661, v, **kw) / M for v in (100_000, 200_000, 250_000, 340_000)]
    assert got == pytest.approx([12.95, 13.34, 14.00, 14.83], abs=0.01)
    seven = p.standalone_fuel_isk(0, 5.661, 5.661, 100_000, hull_fuel_per_ly=2460.0,
                                  economizer_saving=0.07, isotope_price=600.0)
    assert seven / M == pytest.approx(14.01, abs=0.01)          # the 7% modules burn more
    assert p.standalone_fuel_isk(1.185 + 5.661, 0, 0, 1, **kw) < p.standalone_fuel_isk(0, 1.185 + 5.661, 0, 340_000, **kw)


def test_the_snapshot_freezes_the_three_prices_and_the_rule():
    snap = p.courier_quote(p.Route("AC2E-3", "C-N4OD", 5.661), 250_000, 14 * M, saved=SAVED).snapshot()
    for key in ("price", "competitor", "competitor_source", "rate_card", "fuel", "profit", "rule",
                "target", "floor", "load_class", "vs_competitor", "vs_rate_card", "total"):
        assert key in snap, key
    assert snap["vs_competitor"] == -0.046 and snap["vs_rate_card"] == pytest.approx(0.1393, abs=1e-4)
    import json
    assert json.loads(json.dumps(snap)) == snap                 # storable as it is


def test_settings_round_trip_and_survive_a_bad_save(db):
    from app.services import jump
    assert p.load_settings(db) == p.DEFAULTS
    mine = p.replace(p.DEFAULTS, undercut=0.05, min_profit=20 * M, load_steps=(0.0, 0.02, 0.05, 0.08),
                     hub_prices=(("R3W-XU", 27 * M),))
    p.save_settings(db, mine)
    db.commit()
    assert jump._get_json(db, p.SETTINGS_KEY, {}).keys() == {"undercut", "min_profit", "load_steps", "hub_prices"}
    got = p.load_settings(db)
    assert got == mine and got.hub_price("ac2e-3", "r3w-xu") == 27 * M and got.hub_price("AC2E-3", "C-N4OD") is None
    jump._set_json(db, p.SETTINGS_KEY, {"undercut": "lots", "load_steps": [0.1], "nonsense": 1, "min_profit": "12000000"})
    db.commit()
    broken = p.load_settings(db)
    assert broken.undercut == 0.10 and broken.load_steps == p.DEFAULTS.load_steps and broken.min_profit == 12 * M


def test_a_changed_setting_changes_the_price(db):
    s = p.replace(p.DEFAULTS, undercut=0.0, load_steps=(0.0, 0.0, 0.0, 0.0), min_profit=0.0)
    q = p.courier_quote(p.Route("AC2E-3", "C-N4OD", 5.661), 340_000, 14 * M, saved=SAVED, s=s)
    assert q.price == 43_888_800 and q.vs_competitor == 0


def test_routes_come_from_the_map_with_the_distances_the_estimate_needs(db):
    from app.models import MapSystem
    from app.services import jump
    for sid, name, x in ((1, "AC2E-3", 0.0), (2, "C-N4OD", 5.661), (3, "KVN-36", 16.091)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1, region_name="Fountain",
                         security=-0.3, x=x * jump.LY_M, y=0.0, z=0.0))
    db.commit()
    r = p.route_between(db, "ac2e-3", "c-n4od")
    assert (r.frm, r.to) == ("AC2E-3", "C-N4OD") and r.ly == pytest.approx(5.661) and r.hub_to_pickup_ly == pytest.approx(5.661)
    off = p.route_between(db, "KVN-36", "AC2E-3")
    assert off.ly == pytest.approx(16.091) and off.hub_to_pickup_ly == pytest.approx(10.43)
    back = p.route_between(db, "AC2E-3", "KVN-36")                  # the same route the other way: the same distance
    assert back.hub_to_pickup_ly == pytest.approx(10.43)
    assert p.competitor_model(back, 16_000) == pytest.approx(p.competitor_model(off, 16_000))
    assert p.route_between(db, "AC2E-3", "Nowhere") is None
    assert p.saved_competitor_quotes(db)[p._rk("C-N4OD", "AC2E-3")] == 43_888_800     # the built-in quotes


def test_cherry_bulk_between_home_and_a_hub_is_the_hub_price_per_load():
    from app.services.hauling_v2 import pricing as pr
    s = pr.DEFAULTS
    home_hub = pr.Pickup(pr.Route("R3W-XU", "AC2E-3", 9.0), 600_000)            # two loads
    q = pr.bulk_quote([home_hub], 40_000_000, tier=pr.TIER_CHERRY, discount=0.2, s=s)
    assert q.rule == pr.RULE_HUB and len(q.loads) == 2 and q.price == 2 * 25_000_000 and q.discount == 0
    # hub to hub (the triangle) keeps the formula, Cherry or not
    tri = pr.bulk_quote([pr.Pickup(pr.Route("R3W-XU", "C-N4OD", 9.0), 300_000)], 40_000_000, tier=pr.TIER_CHERRY, s=s)
    assert tri.rule in (pr.RULE_BULK, pr.RULE_FLOOR) and not any(ld["hub"] for ld in tri.loads)
    # not Cherry: the formula, even home <-> hub
    other = pr.bulk_quote([home_hub], 40_000_000, tier=pr.TIER_INITIATIVE, s=s)
    assert other.rule != pr.RULE_HUB
    # mixed: the hub loads fixed, the rest by formula with handling
    mix = pr.bulk_quote([home_hub, pr.Pickup(pr.Route("6F-H3W", "C-N4OD", 9.0), 100_000)], 1, tier=pr.TIER_CHERRY, s=s)
    formula = [ld for ld in mix.loads if not ld["hub"]]
    assert mix.target == 50_000_000 + formula[0]["price"] * (1 + s.bulk_handling)
    assert pr.explain(q)["rows"][0]["label"] == "Hub price"


def test_collateral_fee_shows_its_rate_and_cherry_hub_runs_are_free_to_10b():
    """The fee's terms go out with the quote; Cherry's flat home <-> hub runs carry 10b free."""
    s = p.Settings()
    q = lambda frm, to, coll, tier: p.courier_quote(p.Route(frm, to, 5.0), 300_000, 0.0, collateral=coll, tier=tier, s=s)  # noqa: E731
    out = q(s.home, "Jita", 10_000_000_000, p.TIER_INITIATIVE)
    assert out.collateral_fee == 25_000_000 and not out.cherry_rate
    assert out.collateral_note == "0.5% on 10b − 5b free = 0.5% on 5b"
    assert out.collateral_md() == "~~0.5% on 10b = 50,000,000 ISK~~\n−5b free\n**0.5% on 5b = 25,000,000 ISK**"
    ch = q(s.home, "L-A5XP", 10_000_000_000, p.TIER_CHERRY)
    assert ch.cherry_rate and ch.collateral_fee == 0 and ch.collateral_note == "0.5% on 10b − 10b free = 0.5% on 0"
    ch = q("L-A5XP", s.home, 12_000_000_000, p.TIER_CHERRY)
    assert ch.collateral_fee == 10_000_000 and ch.collateral_note == "0.5% on 12b − 10b free = 0.5% on 2b"
    import dataclasses
    none_free = p.courier_quote(p.Route(s.home, "Jita", 5.0), 300_000, 0.0, collateral=10_000_000_000, s=dataclasses.replace(s, collateral_free=0))
    assert none_free.collateral_fee == 50_000_000 and none_free.collateral_md() == "**0.5% on 10b = 50,000,000 ISK**"
    assert p.short_isk(2_500_000_000) == "2.5b" and p.short_isk(750_000_000) == "750m"



def test_the_competitor_is_their_rate_per_m3_plus_their_add_ons():
    """160 ISK/m3 times the load (an extra past 330k when known), plus the second-jump and
    off-hub charges; a real quote on file for the route still wins."""
    s = p.DEFAULTS
    near = p.Route("AC2E-3", "C-N4OD", 6.0, 0.0)                       # touches their hub, one jump
    assert p.competitor_price(near, None, s, 250_000) == (160 * 250_000, "estimate")
    far = p.Route("ZUE-NS", "C-N4OD", 12.0, 0.0)                       # needs a second jump
    assert p.competitor_price(far, None, s, 250_000)[0] == 160 * 250_000 + s.comp_second_jump
    off = p.Route("KVN-36", "6F-H3W", 5.0, 4.0)                        # doesn't touch their hub
    assert p.competitor_price(off, None, s, 100_000)[0] == 160 * 100_000 + s.comp_off_base + 4 * s.comp_off_per_ly
    over = replace(s, comp_over_cap=5 * M)
    assert p.competitor_price(near, None, over, 335_000)[0] == 160 * 335_000 + 5 * M
    assert p.competitor_price(near, None, over, 330_000)[0] == 160 * 330_000
    assert p.competitor_price(near, {p._rk("AC2E-3", "C-N4OD"): 43_888_800}, s, 250_000) == (43_888_800, "quote")
    assert p.competitor_price(near, None, replace(s, comp_rate_m3=0), 250_000)[0] == s.comp_base + 6 * s.comp_per_ly
    q = p.courier_quote(near, 250_000, 10 * M)
    assert q.competitor == 40 * M and q.rule == p.RULE_UNDERCUT          # 40M less 10%, plus the load step
