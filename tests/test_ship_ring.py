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
    assert ship_value(db, 1, 9) == 120.0
