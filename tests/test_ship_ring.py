from app.models import Asset, TypeInfo
from app.web.routes.assets import ship_ring, ship_value
from app.models.industry import MarketPrice


def test_every_slot_shows_its_gun_and_ammo_is_separate(db):
    for t, c in ((1, 6), (2, 7), (3, 8), (4, 8)):
        db.add(TypeInfo(type_id=t, name=f"T{t}", category_id=c))
    for n in range(5):
        db.add(Asset(item_id=100 + n, owner_type="character", owner_id=1, site_id=1, type_id=2, quantity=1,
                     location_id=9, location_flag=f"HiSlot{n}", is_singleton=True))
        db.add(Asset(item_id=200 + n, owner_type="character", owner_id=1, site_id=1, type_id=3 + (n % 2), quantity=1,
                     location_id=9, location_flag=f"HiSlot{n}", is_singleton=False))
    db.commit()
    ring = ship_ring(db, 9)
    assert len(ring) == 5 and all(s["type_id"] == 2 and s["charge"] for s in ring)


def test_value_sums_hull_fit_cargo(db):
    db.add(Asset(item_id=1, owner_type="character", owner_id=1, site_id=1, type_id=2, quantity=2,
                 location_id=9, location_flag="Cargo", is_singleton=False))
    db.add(MarketPrice(type_id=1, jita_sell=100.0, source="fuzzwork"))
    db.add(MarketPrice(type_id=2, jita_sell=10.0, source="fuzzwork"))
    db.commit()
    assert ship_value(db, 1, 9) == (120.0, 0)


def test_eft_and_multibuy_exports(db):
    from app.models import Asset, EntityName, TypeInfo
    from app.web.routes.assets import ship_exports
    db.add_all([EntityName(entity_id=i, name=n, category="inventory_type") for i, n in
                ((1, "Paladin"), (2, "Mega Pulse Laser II"), (3, "Scorch L"), (4, "Large Micro Jump Drive"),
                 (5, "Hobgoblin II"), (6, "Tritanium"))])
    db.add(TypeInfo(type_id=3, name="Scorch L", category_id=8))
    for item, tid, q, flag in ((10, 2, 1, "HiSlot0"), (11, 3, 4, "HiSlot0"), (12, 4, 1, "MedSlot1"),
                               (13, 5, 5, "DroneBay"), (14, 6, 1000, "Cargo")):
        db.add(Asset(item_id=item, type_id=tid, quantity=q, location_id=9, location_flag=flag,
                     owner_type="character", owner_id=1, site_id=1, is_singleton=tid in (2, 4)))
    db.commit()
    eft, multi = ship_exports(db, 1, 9, "Merry Christmas")
    assert eft.splitlines() == ["[Paladin, Merry Christmas]", "[Empty Mid slot]", "Large Micro Jump Drive", "",
                                "Mega Pulse Laser II, Scorch L", "", "Hobgoblin II x5", "", "Tritanium x1000"]
    assert set(multi.splitlines()) == {"Paladin 1", "Mega Pulse Laser II 1", "Scorch L 4", "Large Micro Jump Drive 1",
                                       "Hobgoblin II 5", "Tritanium 1000"}
