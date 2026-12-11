"""Ships › Doctrines: required fits against owned ships."""
from collections import Counter

from tests.test_db_locking import CHARS, fake_esi, seeded  # noqa: F401 (fixtures)
from tests.test_characters import client  # noqa: F401


def test_eft_is_read_into_modules_drones_and_cargo():
    from app.services import doctrines
    text = (doctrines.BUNDLED / "03-rokh-bottom.eft").read_text()
    f = doctrines.parse_eft(text, {"warrior ii": 18, "hornet ec-300": 18, "bouncer ii": 18})
    assert f.hull == "Rokh" and f.name == "i.Rokh Bottom DPS"
    assert f.modules["425mm Railgun II"] == 8 and f.modules["Magnetic Field Stabilizer II"] == 3
    assert sum(f.modules.values()) == 22
    assert f.drones == Counter({"Warrior II": 5, "Hornet EC-300": 5, "Bouncer II": 3})
    assert f.cargo["Javelin L"] == 2000 and "Warrior II" not in f.cargo
    # no category data: the first quantity section is the drones
    g = doctrines.parse_eft(text)
    assert g.drones["Warrior II"] == 5 and g.cargo["Spike L"] == 2560
    # a fit with only a cargo section (Kikimora) keeps it as cargo
    k = doctrines.parse_eft((doctrines.BUNDLED / "09-stoat.eft").read_text())
    assert not k.drones and k.cargo["Occult S"] == 3500 and k.modules["Light Entropic Disintegrator II"] == 1
    assert len(doctrines.bundled()) == 9
    assert doctrines.parse_eft("nonsense").error


def test_status_marks_missing_hulls_partial_fits_and_prices_the_gap(seeded):
    from app.models import Asset
    from app.models.manufacturing import SdeType
    from app.services import doctrines
    eft = "[Rifter, Test]\n\nDamage Control II\nGyrostabilizer II\n\n200mm AutoCannon I\n200mm AutoCannon I\n\n\nWarrior II x2\n\n\nEMP S x100\n"
    db = seeded
    if True:
        for tid, name, cat in ((587, "Rifter", 6), (2048, "Damage Control II", 7), (519, "Gyrostabilizer II", 7),
                               (2873, "200mm AutoCannon I", 7), (2486, "Warrior II", 18), (185, "EMP S", 8),
                               (24698, "Drake", 6), (3065, "Medium Shield Extender II", 7)):
            db.merge(SdeType(type_id=tid, name=name, group_id=1, category_id=cat))
        doctrines.save_listing(db, [{"key": "t", "name": "Test", "need": 2, "eft": eft},
                                    {"key": "d", "name": "Drakes", "need": 1, "eft": "[Drake, X]\n\nMedium Shield Extender II\n"}])
        # one Rifter: an autocannon short, a wrong module in its place, no drones, half the ammo
        db.add(Asset(item_id=1, owner_type="character", owner_id=9, type_id=587, quantity=1, location_id=60003760,
                     is_singleton=True, site_id=60003760))
        for iid, tid, flag, q in ((2, 2048, "LoSlot0", 1), (3, 519, "LoSlot1", 1), (4, 2873, "HiSlot0", 1),
                                  (5, 3065, "HiSlot1", 1), (6, 185, "Cargo", 50)):
            db.add(Asset(item_id=iid, owner_type="character", owner_id=9, type_id=tid, quantity=q, location_id=1,
                         location_flag=flag, is_singleton=flag != "Cargo", site_id=60003760))
        db.commit()
        ships = [{"item_id": 1, "type_id": 587, "type": "Rifter", "name": "", "owner": "Pilot", "place": "Jita 4-4", "system": "Jita"}]
        st = doctrines.status(db, ships, {587: 1_000_000, 2873: 10_000, 2486: 50_000, 185: 10, 24698: 50_000_000, 3065: 2_000_000})
    rifter, drake = st["rows"]
    have, none = rifter["slots"]
    assert have["state"] == "partial" and have["missing"][0]["name"] == "200mm AutoCannon I"
    assert have["wrong"][0]["name"] == "Medium Shield Extender II" and have["drones"][0]["n"] == 2
    assert have["cargo"][0]["n"] == 50 and have["fit_isk"] == 10_000 + 2 * 50_000
    assert none["state"] == "missing" and none["fit_isk"] == 1_000_000 + 2 * 10_000 + 2 * 50_000 + 0  # DC/gyro unpriced
    assert drake["state"] == "missing" and drake["slots"][0]["hull_isk"] == 50_000_000
    assert st["totals"]["hulls_missing"] == 2 and st["totals"]["partial"] == 0 and st["totals"]["missing"] == 2


def test_janice_answer_is_read_and_the_key_lives_in_the_database(seeded, monkeypatch):
    from app.services import prices
    rows = [{"itemType": {"eid": 587, "name": "Rifter"}, "immediatePrices": {"buyPrice": 900.0, "sellPrice": 1000.0},
             "top5AveragePrices": {"buyPrice": 950.0, "sellPrice": 1100.0}},
            {"itemType": {"eid": 185}, "immediatePrices": {"buyPrice": 1.0, "sellPrice": 2.0}}, {"bad": 1}]
    assert prices.parse_janice(rows) == {587: (950.0, 1100.0), 185: (1.0, 2.0)}
    monkeypatch.delenv("JANICE_API_KEY", raising=False)
    assert prices.janice_key(seeded) == ""
    prices.set_janice_key(seeded, "  abc123  ")
    seeded.commit()
    assert prices.janice_key(seeded) == "abc123"
    prices.set_janice_key(seeded, "")
    seeded.commit()
    assert prices.janice_key(seeded) == ""


def test_doctrines_tab_renders_with_every_bundled_doctrine(client):
    page = client.get("/industry/ships/doctrines").text
    assert "Doctrines" in page and "Voidhawk" in page and "STOAT" in page and "NO HULL" in page
    assert "To be ready" in page and 'href="/industry/ships/doctrines"' in client.get("/industry/ships").text
    form = client.get("/industry/ships/doctrines?edit=voidhawk").text
    assert "Megathron Navy Issue" in form and "Remove doctrine" in form


def test_an_owned_doctrine_ship_opens_its_fit_like_the_ships_tab(client, seeded):
    from app.models import Asset, TypeInfo
    from app.models.manufacturing import SdeType
    from app.services import doctrines
    seeded.merge(SdeType(type_id=587, name="Rifter", group_id=25, category_id=6))
    seeded.merge(TypeInfo(type_id=587, name="Rifter", category_id=6, group_name="Frigate"))
    doctrines.save_listing(seeded, [{"key": "r", "name": "Rifters", "need": 1, "eft": "[Rifter, R]\n"}])
    seeded.add(Asset(item_id=77, owner_type="character", owner_id=CHARS[0], type_id=587, quantity=1,
                     location_id=60003760, is_singleton=True, site_id=60003760))
    seeded.commit()
    page = client.get("/industry/ships/doctrines").text
    assert 'data-fit="77"' in page and 'id="fit-dlg"' in page and "ship-fit.js" in page
    hud = page.split('<div class="hud flat dc">', 1)[1]
    assert hud.index('id="fit-dlg"') < hud.index("ship-fit.js")          # the dialog sits inside the styled wrapper
    assert 'class="fitwin"' in client.get("/industry/ships/77/fit").text or client.get("/industry/ships/77/fit").status_code == 200
    assert "ship-fit.js" in client.get("/industry/ships").text


def test_tech_two_rigs_in_place_of_tech_one_count_as_right_modules_do_not(seeded):
    from app.models import Asset, EntityName
    from app.models.manufacturing import SdeType
    from app.services import doctrines
    db = seeded
    for tid, name, cat, mg, meta in ((587, "Rifter", 6, None, 1), (100, "Small Core Defense Field Extender I", 7, 50, 1),
                                     (101, "Small Core Defense Field Extender II", 7, 50, 2),
                                     (200, "Enduring Multispectrum Shield Hardener", 7, 60, 1),
                                     (201, "Multispectrum Shield Hardener II", 7, 60, 2),
                                     (300, "Damage Control II", 7, 70, 2)):
        db.merge(SdeType(type_id=tid, name=name, group_id=1, category_id=cat, market_group_id=mg, meta_group_id=meta))
    db.merge(EntityName(entity_id=31758, name="Small Anti-EM Screen Reinforcer I", category="inventory_type"))
    eft = ("[Rifter, T]\n\nDamage Control II\n\nEnduring Multispectrum Shield Hardener\n\n\n"
           "Small Core Defense Field Extender I\nSmall Core Defense Field Extender I\n")
    doctrines.save_listing(db, [{"key": "t", "name": "T", "need": 1, "eft": eft}])
    db.add(Asset(item_id=1, owner_type="character", owner_id=9, type_id=587, quantity=1, location_id=60003760,
                 is_singleton=True, site_id=60003760))
    for iid, tid, flag in ((2, 300, "LoSlot0"), (3, 201, "MedSlot0"), (4, 101, "RigSlot0"), (5, 31758, "RigSlot1")):
        db.add(Asset(item_id=iid, owner_type="character", owner_id=9, type_id=tid, quantity=1, location_id=1,
                     location_flag=flag, is_singleton=True, site_id=60003760))
    db.commit()
    st = doctrines.status(db, [{"item_id": 1, "type_id": 587, "type": "Rifter", "name": "", "owner": "P", "place": "X", "system": "Y"}])
    sl = st["rows"][0]["slots"][0]
    assert [u["name"] for u in sl["upgrades"]] == ["Small Core Defense Field Extender II"]     # a T2 rig: fine
    assert {m["name"] for m in sl["missing"]} == {"Enduring Multispectrum Shield Hardener", "Small Core Defense Field Extender I"}
    assert {w["name"] for w in sl["wrong"]} == {"Multispectrum Shield Hardener II", "Small Anti-EM Screen Reinforcer I"}
    assert doctrines.is_upgrade(("Gyrostabilizer I", None, None), ("Gyrostabilizer II", None, None))
    assert not doctrines.is_upgrade(("Gyrostabilizer II", 5, 2), ("Gyrostabilizer I", 5, 1))


def _rifter(db):
    """A Rifter with a Damage Control I where the fit wants a II, a shield extender in a high
    slot the fit gives to an autocannon, and one autocannon simply not fitted."""
    from app.models import Asset, EntityName, TypeInfo
    from app.models.manufacturing import SdeType
    from app.services import doctrines
    eft = "[Rifter, Test]\n\nDamage Control II\nGyrostabilizer II\n\n1MN Afterburner II\n\n200mm AutoCannon I\n200mm AutoCannon I\n200mm AutoCannon I\n"
    for tid, name, cat, mg in ((587, "Rifter", 6, 1), (2048, "Damage Control II", 7, 615), (2046, "Damage Control I", 7, 615),
                               (519, "Gyrostabilizer II", 7, 646), (2873, "200mm AutoCannon I", 7, 574), (438, "1MN Afterburner II", 7, 542),
                               (3065, "Medium Shield Extender II", 7, 551)):
        db.merge(SdeType(type_id=tid, name=name, group_id=1, category_id=cat, market_group_id=mg))
        db.merge(TypeInfo(type_id=tid, name=name, category_id=cat, group_name="Frigate" if cat == 6 else "Module"))
        db.merge(EntityName(entity_id=tid, name=name, category="inventory_type"))
    doctrines.save_listing(db, [{"key": "t", "name": "Test Wing", "need": 1, "eft": eft}])
    db.add(Asset(item_id=900, owner_type="character", owner_id=CHARS[0], type_id=587, quantity=1, location_id=60003760,
                 location_flag="Hangar", is_singleton=True, site_id=60003760))
    for iid, tid, flag in ((901, 2046, "LoSlot0"), (902, 519, "LoSlot1"), (903, 438, "MedSlot0"),
                           (904, 2873, "HiSlot0"), (905, 3065, "HiSlot1")):
        db.add(Asset(item_id=iid, owner_type="character", owner_id=CHARS[0], type_id=tid, quantity=1, location_id=900,
                     location_flag=flag, is_singleton=True, site_id=60003760))
    db.commit()


def test_a_fit_knows_which_bank_each_module_sits_in():
    from app.services import doctrines
    f = doctrines.parse_eft("[Rifter, T]\n\nDamage Control II\n\n1MN Afterburner II\n\n200mm AutoCannon I\n\nSmall Trimark I\n")
    assert f.banks == {"Damage Control II": "Low", "1MN Afterburner II": "Mid", "200mm AutoCannon I": "High", "Small Trimark I": "Rig"}
    g = doctrines.parse_eft("[Rifter, T]\n\n[Empty Med slot]\nWarp Scrambler II\n\n[Empty High slot]\n200mm AutoCannon I\n")
    assert g.banks == {"Warp Scrambler II": "Mid", "200mm AutoCannon I": "High"}        # the section says what it is


def test_wrong_modules_are_marked_on_their_slots_with_what_belongs_there(seeded):
    from app.services import doctrines
    from app.web.routes.assets import ship_ring
    _rifter(seeded)
    ring = ship_ring(seeded, 900)
    chk = doctrines.ring_check(seeded, ring, 900, 587, "t")
    by = {(s["bank"], s["idx"]): s for s in ring}
    assert chk["name"] == "Test Wing" and chk["wrong"] == 2
    assert by[("Low", 0)]["wrong"] and by[("Low", 0)]["want"]["name"] == "Damage Control II"      # the same kind of module
    assert by[("High", 1)]["wrong"] and by[("High", 1)]["want"]["name"] == "200mm AutoCannon I"   # what the bank is short of
    assert not by[("Low", 1)].get("wrong") and not by[("High", 0)].get("wrong") and not by[("Mid", 0)].get("wrong")
    assert chk["missing"] == [{"type_id": 2873, "name": "200mm AutoCannon I", "n": 1}]             # the third gun: no slot to blame
    assert doctrines.ring_check(seeded, ship_ring(seeded, 900), 900, 587)["key"] == "t"            # no key: the closest doctrine for the hull
    assert doctrines.ring_check(seeded, ship_ring(seeded, 900), 900, 24698) is None                # no doctrine for that hull


def test_the_fit_window_crosses_out_wrong_modules_and_says_what_to_fit(client, seeded):
    _rifter(seeded)
    win = client.get("/industry/ships/900/fit?doctrine=t").text
    assert win.count("fw-wrong") == 2 and win.count('class="tip-body fw-card"') == 5
    cards = [c for c in win.split('class="tip-body fw-card"')[1:]]
    low = next(c for c in cards if "Low slot 1" in c)
    assert ">Wrong<" in low and "Switch to" in low and "Damage Control I<" in low and ">Damage Control II<" in low
    gyro = next(c for c in cards if "Low slot 2" in c)
    assert ">In the fit<" in gyro and "Switch to" not in gyro
    assert "Test Wing" in win and "2 wrong" in win and "1 missing" in win and "data-fw-tip" not in win
    plain = client.get("/industry/ships/900/fit").text                      # All ships: the same window, the same marks
    assert plain.count("fw-wrong") == 2
    page = client.get("/industry/ships/doctrines").text
    assert 'data-fit="900" data-fit-doctrine="t"' in page
    assert "/industry/schematics" not in client.get("/industry/ships").text.split("<main")[1]
    assert 'href="/industry/schematics"' in client.get("/industry/assets").text
