"""Hauling v2 fuel: isotopes aboard each jump freighter, the burn log, where the spare
isotopes sit, the low warning, and what a planned run needs."""
from datetime import timedelta

import pytest

from app.services.hauling_v2 import board, fleet, fuel
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_planner import _char_with_jf
from tests.test_haul_plan import _world

HYDROGEN, OXYGEN = 17889, 17887


def _iso(db, item_id, owner, qty, *, inside=None, site=60000001, type_id=HYDROGEN, owner_type="character",
         flag="Hangar"):
    """A stack of isotopes: in a hangar at `site`, or inside the ship or can `inside`."""
    from app.models import Asset
    db.add(Asset(item_id=item_id, owner_type=owner_type, owner_id=owner, type_id=type_id, quantity=qty,
                 location_id=inside or site, location_flag=flag, site_id=site, container_id=inside,
                 container_path=f",{inside}," if inside else ""))


@pytest.fixture()
def tanks(db):
    """Two Nomad pilots (hulls 7011 and 7012) and spare isotopes on an alt and in a corp can."""
    from app.models import AssetNode, Character, Location, MarketPrice
    _world(db)
    _char_with_jf(db, 11, "Zed")
    _char_with_jf(db, 12, "Amy", module="Experimental Jump Drive Economizer")
    db.add(Character(character_id=14, name="Fuel Alt", corporation_id=98000001))
    db.add_all([Location(location_id=60000001, name="AC2E-3 - Keepstar", kind="structure", system_id=1, system_name="AC2E-3"),
                Location(location_id=60000002, name="C-N4OD - Fortizar", kind="structure", system_id=4, system_name="C-N4OD"),
                AssetNode(item_id=8800, owner_type="corporation", owner_id=98000001, parent_id=60000002, type_id=3465,
                          name="Fuel can"),
                MarketPrice(type_id=HYDROGEN, jita_buy=600.0, source="test")])
    _iso(db, 1, 11, 180_000, inside=7011, flag="SpecializedFuelBay")
    _iso(db, 2, 11, 20_000, inside=7011, flag="Cargo")
    _iso(db, 3, 11, 5_000, inside=7011, flag="Cargo", type_id=OXYGEN)          # cargo, not this hull's fuel
    _iso(db, 4, 12, 60_000, inside=7012, flag="SpecializedFuelBay")
    _iso(db, 5, 14, 10_000_000)                                               # an alt's hangar at home
    _iso(db, 6, 98000001, 2_000_000, inside=8800, site=60000002, owner_type="corporation", flag="CorpSAG3")
    db.commit()
    return db


def test_fuel_aboard_counts_only_the_hulls_own_isotope_wherever_it_sits_in_the_hull(tanks):
    pilots = fleet.detect(tanks)
    by = {p.name: p for p in pilots}
    assert fuel.aboard(tanks, pilots) == {11: 200_000, 12: 60_000}
    st = fuel.status(tanks, pilots)
    zed, amy = (next(r for r in st["pilots"] if r["name"] == n) for n in ("Zed", "Amy"))
    assert (zed["units"], zed["low"], amy["units"], amy["low"]) == (200_000, False, 60_000, True)
    assert zed["ly_loaded"] == pytest.approx(200_000 / by["Zed"].per_ly(0))
    assert zed["ly_empty"] == pytest.approx(200_000 / by["Zed"].per_ly(3)) and zed["ly_empty"] > zed["ly_loaded"]
    assert zed["isotope"] == "Hydrogen Isotopes" and st["low_under"] == fuel.DEFAULT_LOW
    # a hull the assets don't show can't be measured, and is never called low
    ghost = fleet.Pilot(by["Zed"].profile.__class__(99, "Ghost", ship_name="Nomad", fuel_type=HYDROGEN))
    row = fuel.status(tanks, [ghost])["pilots"][0]
    assert row["units"] is None and not row["low"] and row["ly_loaded"] is None


def test_spare_isotopes_are_listed_by_where_they_sit_and_whose_they_are(tanks):
    pilots = fleet.detect(tanks)
    st = fuel.status(tanks, pilots)
    spare = [(r["isotope"], r["units"], r["system"], r["box"] or r["site"], r["owner"]) for r in st["reserves"]]
    assert spare[0] == ("Hydrogen", 10_000_000, "AC2E-3", "AC2E-3 - Keepstar", "Fuel Alt")
    assert spare[1][:4] == ("Hydrogen", 2_000_000, "C-N4OD", "Fuel can")
    assert spare[2][:2] == ("Oxygen", 5_000)                                   # the wrong kind in Zed's hold: spare
    assert st["totals"] == [("Hydrogen", 12_000_000), ("Oxygen", 5_000)]
    amy = next(r for r in st["pilots"] if r["name"] == "Amy")
    assert amy["spare"] == 12_000_000 and amy["refuel"]["units"] == 10_000_000
    # a pilot sitting where a smaller stack is gets pointed at that one
    amy_pilot = next(p for p in pilots if p.name == "Amy")
    amy_pilot.system = "C-N4OD"
    assert next(r for r in fuel.status(tanks, pilots)["pilots"] if r["name"] == "Amy")["refuel"]["box"] == "Fuel can"


def test_the_burn_is_what_went_down_between_notes_and_top_ups_never_count(tanks):
    from app.db import utcnow
    now = utcnow()
    assert fuel.record(tanks, {11: 200_000, 12: None}, now - timedelta(days=20))
    assert not fuel.record(tanks, {11: 200_000}, now - timedelta(days=19))           # unchanged: no note
    fuel.record(tanks, {11: 150_000}, now - timedelta(days=10))                       # burnt 50k
    fuel.record(tanks, {11: 400_000}, now - timedelta(days=9))                        # topped up
    fuel.record(tanks, {11: 380_000}, now - timedelta(days=2))                        # burnt 20k
    tanks.commit()
    pilots = fleet.detect(tanks)
    zed = next(r for r in fuel.status(tanks, pilots, now)["pilots"] if r["name"] == "Zed")
    assert (zed["week"], zed["month"]) == (20_000, 70_000) and zed["logged"]
    assert zed["per_day"] == pytest.approx(70_000 / 20) and zed["days_left"] == pytest.approx(200_000 / 3_500)
    amy = next(r for r in fuel.status(tanks, pilots, now)["pilots"] if r["name"] == "Amy")
    assert (amy["month"], amy["days_left"], amy["logged"]) == (0, None, False)
    # old notes fall off, the newest always stays
    fuel.record(tanks, {11: 100}, now + timedelta(days=200))
    assert len(fuel._log(tanks)["11"]) == 1


def test_today_counts_from_local_midnight(tanks):
    from datetime import datetime
    from app.services import prefs
    now = datetime(2026, 12, 14, 3, 0)                        # 21:00 the day before, six hours behind UTC
    fuel.record(tanks, {11: 300_000}, datetime(2026, 12, 13, 5, 0))     # 23:00 local the night before
    fuel.record(tanks, {11: 290_000}, datetime(2026, 12, 13, 5, 30))    # burnt before local midnight
    fuel.record(tanks, {11: 272_000}, datetime(2026, 12, 13, 20, 5))    # 14:05 local: burnt 18k
    fuel.record(tanks, {11: 500_000}, datetime(2026, 12, 13, 21, 0))    # topped up: not a burn
    fuel.record(tanks, {11: 490_800}, datetime(2026, 12, 13, 22, 10))   # 16:10 local: burnt 9.2k
    tanks.commit()
    pilots = fleet.detect(tanks)
    zed = lambda: next(r for r in fuel.status(tanks, pilots, now)["pilots"] if r["name"] == "Zed")  # noqa: E731
    # no time zone saved: EVE time, where it's already the 14th, so nothing yet today
    assert zed()["today"] == 0
    assert prefs.set_timezone(tanks, "Etc/GMT+6")             # six hours behind UTC, all year
    st = fuel.status(tanks, pilots, now)
    row = next(r for r in st["pilots"] if r["name"] == "Zed")
    assert row["today"] == 27_200 and st["today"] == sum(r["today"] for r in st["pilots"]) >= 27_200     # one total for the day


def test_the_asset_sync_notes_fuel_once_per_change(tanks):
    from app.models import Asset
    assert fuel.note_after_sync(tanks) and not fuel.note_after_sync(tanks)
    tanks.get(Asset, 1).quantity = 150_000
    tanks.flush()
    assert fuel.note_after_sync(tanks)
    assert [p[1] for p in fuel._log(tanks)["11"]] == [200_000, 170_000]


def test_a_low_hull_raises_one_alert_until_the_limit_is_lowered(tanks):
    from app.services import alerts, prefs
    found = alerts.fuel_alerts(tanks)
    assert [(a.key, a.kind) for a in found] == [("jffuel:12", "jf_fuel_low")]
    assert "Amy: 60,000 isotopes aboard" in found[0].title and "10,000,000 in AC2E-3 (Fuel Alt)" in found[0].body
    assert prefs.KIND_BY_KEY["jf_fuel_low"].group == "Hauling"
    from app.db import utcnow
    assert "jf_fuel_low" in {a.kind for a in alerts.collect(tanks, utcnow())}          # part of the regular alert sweep
    fuel.set_low_under(tanks, 50_000)
    assert alerts.fuel_alerts(tanks) == [] and fuel.low_under(tanks) == 50_000


def test_a_planned_run_says_what_each_hull_burns_and_when_it_is_short(tanks):
    from app.models import Asset, Contract, Customer, Location
    from app.db import utcnow
    tanks.add_all([Customer(character_id=9001, name="Regular", corporation_id=5001, corporation_name="Regular Corp"),
                   Location(location_id=102, name="A - Keepstar", kind="structure", system_id=2, system_name="A"),
                   Location(location_id=104, name="C-N4OD - Keepstar", kind="structure", system_id=4, system_name="C-N4OD"),
                   Contract(contract_id=1, corporation_id=98000001, issuer_id=9001, issuer_corp_id=5001, type="courier",
                            status="outstanding", volume_m3=100_000, reward_isk=60e6, collateral_isk=0, start_location_id=102,
                            end_location_id=104, date_issued=utcnow(), raw_json="{}")])
    tanks.commit()
    run = board.plan_selection(tanks, [], [1])
    (need,) = run["fuel_need"]
    burnt = sum(sum(st["isotopes"].values()) for st in run["steps"] if st["kind"] == "jump")
    assert not run["errors"] and need["need"] == burnt and need["name"] in ("Zed", "Amy")
    assert need["aboard"] == fuel.aboard(tanks, fleet.detect(tanks))[need["id"]]
    assert need["short"] == max(0, burnt - need["aboard"])
    for a in tanks.query(Asset).filter(Asset.type_id == HYDROGEN, Asset.location_id.in_((7011, 7012))):
        a.quantity = 10                                                      # nearly dry
    tanks.commit()
    (dry,) = board.plan_selection(tanks, [], [1])["fuel_need"]
    assert dry["short"] == burnt - dry["aboard"] > 0


def test_the_pilot_pills_show_fuel_and_open_the_fuel_panel(client, tanks):  # noqa: F811
    page = client.get("/hauling-v2").text
    assert "FUEL 200k" in page and "FUEL 60k" in page and page.count('data-fuel') == 2
    assert 'class="hv-pilot is-low" data-fuel' in page.replace(" is-tired", "")
    panel = client.get("/hauling-v2/fuel").text
    assert "<html" not in panel and "title=" not in panel and "<p>" not in panel
    # each isotope's spare total is a switch for its own rows
    import re
    assert set(re.findall(r'data-iso="(\w+)"', panel)) == set(re.findall(r'data-iso-row="(\w+)"', panel)) >= {"Hydrogen"}
    assert "Burnt today" in panel and "your time" not in panel
    for text in ("200,000", "60,000", "LOW", "Fuel can", "10,000,000", "Fuel Alt", "Refuel from", "Customize Parameters",
                 'class="ore-t sortable"', "Spare Hydrogen"):
        assert text in panel, text
    assert client.post("/hauling-v2/fuel/low", data={"units": "50k"}, follow_redirects=False).status_code == 403
    r = client.post("/hauling-v2/fuel/low", data={"csrf": "t", "units": "50k", "back": "/hauling-v2"}, follow_redirects=False)
    assert r.status_code == 303
    tanks.expire_all()
    assert fuel.low_under(tanks) == 50_000 and "LOW" not in client.get("/hauling-v2/fuel").text.replace("Low under", "")
    client.post("/hauling-v2/fuel/low", data={"csrf": "t", "units": "plenty"})
    tanks.expire_all()
    assert fuel.low_under(tanks) == 50_000
    # a run that needs more than is aboard says so on the manifest
    assert "burns" not in client.get("/hauling-v2/plan").text
