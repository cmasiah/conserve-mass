"""Single-system bulk jobs (freighter work between structures), freighter run plans, ship
loans kept out of the bulk flow, and item lines in the bulk DM."""
from sqlalchemy import select

from tests.test_bulk import ISSUER, _map, _store, bulk_raw
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_hauls import _jobs, _sync


def _freighter_world(db):
    """AC2E-3 (home) with a Party Hub and a Sotiyo; a Providence and an Obelisk, each with
    three Expanded Cargohold IIs, flown by pilots at Freighter skill 4."""
    from app.models import Asset, Character, CharacterSkill, EntityName, Location
    _map(db)
    db.add(Location(location_id=6001, kind="structure", name="AC2E-3 - Party Hub", system_id=1, system_name="AC2E-3"))
    db.add(Location(location_id=6002, kind="structure", name="AC2E-3 - Sotiyo", system_id=1, system_name="AC2E-3"))
    for eid, name in ((20183, "Providence"), (20187, "Obelisk"), (1319, "Expanded Cargohold II"),
                      (20524, "Amarr Freighter"), (20526, "Gallente Freighter")):
        db.merge(EntityName(entity_id=eid, name=name, category="inventory_type"))
    for cid, name, ship, skill in ((91, "Aldois", 20183, 20524), (92, "Lucretia", 20187, 20526)):
        db.merge(Character(character_id=cid, name=name, corporation_id=1))
        db.add(CharacterSkill(character_id=cid, skill_id=skill, active_level=4))
        db.add(Asset(item_id=cid * 10, owner_type="character", owner_id=cid, type_id=ship, quantity=1,
                     location_id=6001, is_singleton=True, site_id=6001))
        for j in range(3):
            db.add(Asset(item_id=cid * 10 + j + 1, owner_type="character", owner_id=cid, type_id=1319, quantity=1,
                         location_id=cid * 10, location_flag=f"LoSlot{j}", is_singleton=True, site_id=6001))
    db.commit()


def test_freighter_holds_match_the_game_with_skills_and_expanders(db):
    from app.services.hauling_v2 import freighters
    _freighter_world(db)
    got = {f.hull: round(f.hold, 1) for f in freighters.owned(db)}
    assert got == {"Providence": 1_081_934.7, "Obelisk": 1_094_370.7}


def test_runs_with_two_and_with_a_planned_third_freighter(db):
    from app.services.hauling_v2 import freighters
    _freighter_world(db)
    p = freighters.plans(db, 8_100_000)
    assert p["have"]["rounds"] == 4 and p["have"]["loads"] == 8 and p["with_planned"] is None
    freighters.add_planned(db, "Obelisk", 4, 3, 0)
    db.commit()
    p = freighters.plans(db, 8_100_000)
    assert p["with_planned"]["rounds"] == 3 and p["with_planned"]["loads"] == 8
    assert [r["planned"] for r in p["with_planned"]["per"]].count(True) == 1


def test_a_bulk_job_inside_one_system_is_priced_at_the_single_system_rate(db, monkeypatch):
    from app.services.hauling_v2 import board, pricing, quoting
    _freighter_world(db)
    _store(db, [bulk_raw(700, 6001, end_location_id=6002, volume=8_100_000.0, title="Sotiyo please")])
    _sync(db, monkeypatch)
    job = _jobs(db)[0]
    r = quoting.reprice_job(db, job)
    assert r["error"] is None and r.get("local") and r["quote"].rule == pricing.RULE_LOCAL
    assert r["quote"].price == 8_100_000 * pricing.DEFAULTS.local_rate == 40_500_000
    assert r["freighters"]["have"]["rounds"] == 4
    card = board.card(db, f"job:{job.id}")
    assert "IN-SYSTEM" in card["pills"] and card["freighters"]["have"]["loads"] == 8
    lane, small = board._job_card(db, job)
    assert "IN-SYSTEM" in small["pills"] and small["selectable"] is False


def test_a_lent_ship_is_not_a_haul_and_is_told_with_its_name(db, monkeypatch):
    from app.models import Contract, EntityName, Notification
    from app.models.manufacturing import SdeType
    _map(db)
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6))
    db.merge(EntityName(entity_id=20187, name="Obelisk", category="inventory_type"))
    db.commit()
    _store(db, [bulk_raw(801, 5001, volume=1_300_000.0)])
    _sync(db, monkeypatch, items={801: [{"record_id": 1, "type_id": 20187, "quantity": 1, "is_included": True,
                                         "is_singleton": True}]})
    c = db.get(Contract, 801)
    assert c.haul_mark == "loan" and c.job_id is None and not _jobs(db)
    n = db.scalar(select(Notification).where(Notification.ref == "loan:801"))
    assert n and "Ship lent" in n.title and "1 × Obelisk" in n.body


def test_a_bulk_dm_lists_a_few_items_but_not_many(db, monkeypatch):
    from app.models import EntityName, Notification
    _map(db)
    for t, name in ((34, "Tritanium"), (35, "Pyerite")):
        db.merge(EntityName(entity_id=t, name=name, category="inventory_type"))
    db.commit()
    _store(db, [bulk_raw(901, 5001), bulk_raw(902, 5001)])
    _sync(db, monkeypatch, items={901: [{"record_id": 11, "type_id": 34, "quantity": 5_000_000, "is_included": True}],
                                  902: [{"record_id": 12, "type_id": 35, "quantity": 100, "is_included": True}]})
    n = db.scalar(select(Notification).where(Notification.ref.like("bulkjob:%")))
    assert n and "**Items:** 5,000,000 × Tritanium · 100 × Pyerite" in n.body


def test_the_drawer_and_setup_show_the_freighters(client, seeded, monkeypatch):
    from app.services.hauling_v2 import freighters
    db = seeded
    _freighter_world(db)
    freighters.add_planned(db, "Obelisk", 4, 3, 0)
    db.commit()
    _store(db, [bulk_raw(700, 6001, end_location_id=6002, volume=8_100_000.0, title="Sotiyo please")])
    _sync(db, monkeypatch)
    job = _jobs(db)[0]
    html = client.get(f"/hauling-v2/card?key=job:{job.id}").text
    import os
    if os.environ.get("DUMP"):
        open("/tmp/card.html", "w").write(html)
    assert "Freighter runs" in html and "Single system" in html and "4 rounds" in html and "3 rounds" in html
    assert "Obelisk (planned)" in html and "1,094,371" in html
    setup = client.get("/hauling-v2/setup").text
    assert 'id="freighters"' in setup and "Plan a freighter" in setup and "1,081,935 m³" in setup
