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


def test_the_map_circles_the_system_of_an_in_system_job(db, monkeypatch):
    from app.services.hauling_v2 import board, pricing
    _freighter_world(db)
    _store(db, [bulk_raw(700, 6001, end_location_id=6002, volume=8_100_000.0, title="Sotiyo please")])
    _sync(db, monkeypatch)
    job = _jobs(db)[0]
    local = board.local_jobs(db)
    assert [(j["system_id"], j["code"]) for j in local] == [(1, job.code)]
    pilots, stand_in = board.crew(db, pricing.load_settings(db))
    m = board.map_payload(db, [], pilots, stand_in, pricing.load_settings(db), local=local)
    assert m["local"] == [{"at": next(i for i, n in enumerate(m["nodes"]) if n["id"] == 1), "codes": [job.code]}]


def test_a_lent_ship_is_not_a_haul_and_sends_no_dm(db, monkeypatch):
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
    assert db.scalar(select(Notification).where(Notification.ref.like("%801%"))) is None     # no DM for a loan


def test_a_lent_fitted_ship_is_a_loan_but_ship_plus_cargo_is_not(db, monkeypatch):
    """A lent Obelisk with 3 cargo expanders fitted (ESI lists the modules on their own) is
    a loan; the same hull with ore in the contract is cargo to haul."""
    from app.models import Contract
    from app.models.manufacturing import SdeType
    _map(db)
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6))
    db.merge(SdeType(type_id=1319, name="Expanded Cargohold II", group_id=762, category_id=7))
    db.merge(SdeType(type_id=1230, name="Veldspar", group_id=462, category_id=25))
    db.commit()
    _store(db, [bulk_raw(802, 5001, volume=1_300_015.0), bulk_raw(803, 5001, volume=1_300_100.0)])
    ship = {"record_id": 1, "type_id": 20187, "quantity": 1, "is_included": True, "is_singleton": True}
    mods = {"record_id": 2, "type_id": 1319, "quantity": 3, "is_included": True, "is_singleton": False}
    ore = {"record_id": 3, "type_id": 1230, "quantity": 1000, "is_included": True, "is_singleton": False}
    _sync(db, monkeypatch, items={802: [ship, mods], 803: [ship, ore]})
    assert db.get(Contract, 802).haul_mark == "loan"
    assert db.get(Contract, 803).haul_mark != "loan"


def test_a_fitted_loan_read_before_assembled_was_kept_is_still_a_loan(db, monkeypatch):
    from app.models import Contract
    from app.models.manufacturing import SdeType
    _map(db)
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6))
    db.merge(SdeType(type_id=1319, name="Expanded Cargohold II", group_id=762, category_id=7))
    db.commit()
    _store(db, [bulk_raw(804, 5001, volume=1_300_015.0)])
    ship = {"record_id": 11, "type_id": 20187, "quantity": 1, "is_included": True}          # no is_singleton
    mods = {"record_id": 12, "type_id": 1319, "quantity": 3, "is_included": True}
    _sync(db, monkeypatch, items={804: [ship, mods]})
    assert db.get(Contract, 804).haul_mark == "loan"


def test_blueprint_copies_handed_to_the_corp_are_not_a_haul(db, monkeypatch):
    """Copies from the blueprint library to yourself: 0 ISK, nothing to carry. Not a haul,
    not waiting on you."""
    from app.models import Contract
    from app.services.hauling_v2 import triage
    _map(db)
    _store(db, [bulk_raw(805, 5001, volume=0.04)])
    bpc = {"record_id": 21, "type_id": 1319, "quantity": 1, "is_included": True, "raw_quantity": -2, "is_blueprint_copy": True}
    _sync(db, monkeypatch, items={805: [bpc]})
    c = db.get(Contract, 805)
    assert c.job_id is None
    assert triage.kind_of(c, None) == triage.KIND_OTHER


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


def test_a_lent_ship_taken_in_before_its_items_were_read_becomes_a_loan_once(db, monkeypatch):
    """Take in (or Trust on the sender) marks a contract as a haul before its items have ever
    been read. When they arrive, a lent fitted ship is taken back out as a loan; real cargo
    stays; and a contract you take in again afterwards is left alone."""
    from app.models import Contract
    from app.models.manufacturing import SdeType
    from app.services import hauls
    _map(db)
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6))
    db.merge(SdeType(type_id=1319, name="Expanded Cargohold II", group_id=762, category_id=7))
    db.merge(SdeType(type_id=1230, name="Veldspar", group_id=462, category_id=25))
    db.commit()
    _store(db, [bulk_raw(806, 5001, volume=1_300_015.0), bulk_raw(807, 5001, volume=1_300_100.0)])
    for cid in (806, 807):
        hauls.take_in(db, db.get(Contract, cid), None)
    db.commit()
    assert db.get(Contract, 806).haul_mark == "haul"
    ship = {"record_id": 21, "type_id": 20187, "quantity": 1, "is_included": True, "is_singleton": True}
    mods = {"record_id": 22, "type_id": 1319, "quantity": 3, "is_included": True, "is_singleton": True}
    ship2 = dict(ship, record_id=23)
    ore = {"record_id": 24, "type_id": 1230, "quantity": 1000, "is_included": True, "is_singleton": False}
    _sync(db, monkeypatch, items={806: [ship, mods], 807: [ship2, ore]})
    db.expire_all()
    loan, cargo = db.get(Contract, 806), db.get(Contract, 807)
    assert loan.haul_mark == "loan" and loan.job_id is None
    assert cargo.haul_mark == "haul" and cargo.job_id is not None
    assert all(806 not in [c.contract_id for c in j.contracts] for j in _jobs(db))
    hauls.take_in(db, loan, None)               # you insist: it was looked at once, so your mark stands
    db.commit()
    _sync(db, monkeypatch)
    db.expire_all()
    assert db.get(Contract, 806).haul_mark == "haul" and db.get(Contract, 806).job_id is not None


def test_a_lent_freighter_is_a_loan_by_its_volume_when_esi_says_not_assembled(db, monkeypatch):
    """ESI lists a fitted, flown Obelisk and its three expanders as not assembled. The contract's
    17,550,000 m³ (the hull is 1,300,000 packaged) says it is: a loan. The same items at their
    packaged volume are a packaged hull and modules to haul."""
    from app.models import Contract
    from app.models.manufacturing import SdeType
    _map(db)
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6, volume=17_550_000.0, packaged_volume=1_300_000.0))
    db.merge(SdeType(type_id=1319, name="Expanded Cargohold II", group_id=762, category_id=7, volume=5.0, packaged_volume=5.0))
    db.commit()
    _store(db, [bulk_raw(808, 5001, volume=17_550_000.0), bulk_raw(809, 5001, volume=1_300_015.0)])
    rows = lambda n: [{"record_id": n, "type_id": 20187, "quantity": 1, "is_included": True, "is_singleton": False}] + [  # noqa: E731
        {"record_id": n + k, "type_id": 1319, "quantity": 1, "is_included": True, "is_singleton": False} for k in (1, 2, 3)]
    _sync(db, monkeypatch, items={808: rows(30), 809: rows(40)})
    lent, packed = db.get(Contract, 808), db.get(Contract, 809)
    assert lent.haul_mark == "loan" and lent.job_id is None
    assert packed.haul_mark is None and packed.job_id is not None
    assert all(808 not in [c.contract_id for c in j.contracts] for j in _jobs(db))
