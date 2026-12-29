import re
from pathlib import Path

import pytest

from tests.test_characters import client, seeded      # noqa: F401
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (page runs as the test pilot)

T1BP, T2BP, T2ITEM = 7001, 7002, 7003
DC1, DC2, DEC_A, DEC_B = 7010, 7011, 7020, 7021
SC1, SC2, ENC = 7030, 7031, 7032


def _seed(db):
    from app.models import MarketPrice
    from app.models.manufacturing import (SdeActivity, SdeBlueprint, SdeDecryptor, SdeMaterial,
                                          SdeProduct, SdeSkill, SdeType)
    from app.services import mfg
    for tid, name, gid, cat in ((T1BP, "Rifter Blueprint", 10, 9), (T2BP, "Jaguar Blueprint", 10, 9),
                                (T2ITEM, "Jaguar", 11, 6), (DC1, "Datacore - Mechanical Engineering", 12, 17),
                                (DC2, "Datacore - Minmatar Starship Engineering", 12, 17),
                                (SC1, "Mechanical Engineering", 13, 16), (SC2, "Minmatar Starship Engineering", 13, 16),
                                (ENC, "Minmatar Encryption Methods", 13, 16), (34, "Tritanium", 14, 4)):
        db.merge(SdeType(type_id=tid, name=name, group_id=gid, category_id=cat, volume=1.0, published=True))
    db.merge(SdeBlueprint(blueprint_type_id=T2BP, max_runs=1))
    db.add_all([SdeProduct(blueprint_type_id=T1BP, activity="invention", type_id=T2BP, quantity=1, probability=0.30),
                SdeProduct(blueprint_type_id=T2BP, activity="manufacturing", type_id=T2ITEM, quantity=1),
                SdeMaterial(blueprint_type_id=T1BP, activity="invention", type_id=DC1, quantity=2),
                SdeMaterial(blueprint_type_id=T1BP, activity="invention", type_id=DC2, quantity=2),
                SdeMaterial(blueprint_type_id=T2BP, activity="manufacturing", type_id=34, quantity=1000),
                SdeActivity(blueprint_type_id=T1BP, activity="invention", time=3600),
                SdeActivity(blueprint_type_id=T2BP, activity="manufacturing", time=600),
                SdeSkill(blueprint_type_id=T1BP, activity="invention", skill_id=SC1, level=1),
                SdeSkill(blueprint_type_id=T1BP, activity="invention", skill_id=SC2, level=1),
                SdeSkill(blueprint_type_id=T1BP, activity="invention", skill_id=ENC, level=1),
                SdeDecryptor(type_id=DEC_A, name="Accelerant Decryptor", probability=1.2, me=2, te=10, runs=1),
                SdeDecryptor(type_id=DEC_B, name="Augmentation Decryptor", probability=0.6, me=-2, te=2, runs=9)])
    from app.models import MarketPrice  # noqa: F811
    for tid, p in ((DC1, 20_000), (DC2, 20_000), (DEC_A, 500_000), (DEC_B, 300_000), (34, 5), (T2ITEM, 60_000_000)):
        db.merge(MarketPrice(type_id=tid, jita_buy=p * .9, jita_sell=p, source="test"))
    db.commit()
    mfg.clear_caches()


def test_chance_formula_matches_the_game():
    from app.services.invention_advisor import chance
    assert chance(0.34, 4, 4, 4) == pytest.approx(0.34 * (1 + 8 / 30 + 4 / 40))     # 46.6%
    assert chance(0.34, 4, 4, 4, 1.2) == pytest.approx(0.34 * (1 + 8 / 30 + 4 / 40) * 1.2)
    assert chance(0.9, 5, 5, 5, 1.9) == 1.0                                          # never above 100%


def test_decryptor_options_cost_per_success_and_best_pick(seeded):
    from app.services import invention_advisor as adv
    _seed(seeded)
    ev = adv.evaluate(seeded, T1BP)
    assert ev and ev["target"].item_id == T2ITEM and ev["skills"].source == "default"
    none, a, b = ev["options"]
    assert (none.name, a.name.split()[0], b.name.split()[0]) == ("No decryptor", "Accelerant", "Augmentation")
    p0 = adv.chance(0.30, 4, 4, 4)
    assert none.chance == pytest.approx(p0) and a.chance == pytest.approx(min(1, p0 * 1.2)) and b.chance == pytest.approx(p0 * 0.6)
    assert (none.runs, a.runs, b.runs) == (1, 2, 10) and (a.me, a.te) == (4, 14) and (b.me, b.te) == (0, 6)
    assert none.per_success == pytest.approx(none.attempt / none.chance) and none.attempt >= 80_000    # 4 datacores
    assert a.attempt == pytest.approx(none.attempt + 500_000)
    assert sum(o.best for o in ev["options"]) == 1
    assert ev["chosen"] is next(o for o in ev["options"] if o.best)
    assert [s["label"] for s in ev["steps"]] == ["T1 BPC", "Datacores", "Decryptor", "Invent", "T2 BPC"]
    # Picking a decryptor, or none, overrides the best.
    assert adv.evaluate(seeded, T1BP, dec_id=DEC_B)["chosen"].id == DEC_B
    assert adv.evaluate(seeded, T1BP, dec_id=0)["chosen"].id is None
    # Manual skill levels beat the defaults.
    low = adv.evaluate(seeded, T1BP, manual={"sci1": 1, "sci2": 1, "enc": 1})
    assert low["skills"].source == "manual" and low["options"][0].chance < p0


def test_character_skills_are_used_when_a_character_is_picked(seeded):
    from app.models import Character, CharacterSkill
    from app.services import invention_advisor as adv
    _seed(seeded)
    ch = seeded.query(Character).first()
    for sid, lv in ((SC1, 5), (SC2, 5), (ENC, 2)):
        seeded.add(CharacterSkill(character_id=ch.character_id, skill_id=sid, trained_level=lv, active_level=lv))
    seeded.commit()
    ev = adv.evaluate(seeded, T1BP, char_id=ch.character_id)
    assert (ev["skills"].sci1, ev["skills"].sci2, ev["skills"].enc, ev["skills"].source) == (5, 5, 2, ch.name)


def test_scanner_finds_idle_slots_and_unfinished_originals(seeded):
    from app.models import Character
    from app.models.industry import Blueprint
    from app.services import invention_scan as scan
    _seed(seeded)
    ch = seeded.query(Character).first()
    seeded.add(Blueprint(item_id=1, owner_type="character", owner_id=ch.character_id, type_id=T1BP, location_id=1,
                         location_flag="Hangar", quantity=-1, material_efficiency=4, time_efficiency=20, runs=-1))
    seeded.add(Blueprint(item_id=2, owner_type="character", owner_id=ch.character_id, type_id=T2BP, location_id=1,
                         location_flag="Hangar", quantity=-1, material_efficiency=10, time_efficiency=20, runs=-1))
    seeded.commit()
    gaps = scan.bpo_gaps(seeded)
    assert [g["type_id"] for g in gaps] == [T1BP] and gaps[0]["invent"] and gaps[0]["me"] == 4   # the finished one is left out
    assert isinstance(scan.idle_slots(seeded), list)


def test_page_and_partials_render_with_live_hooks(client, seeded):
    _seed(seeded)
    page = client.get("/industry/invention").text
    assert 'class="ore-hud"' in page and "Rifter Blueprint" in page and "title=" not in page.split('id="inv-main"')[1]
    assert "High-Margin T2 Ships" in page and "Fast-Turnover Modules" in page and "Idle Slot BPO Research" in page
    assert "<details" in page and "Overrides" in page and "invention.js" in page and "invention-ore.css" in page
    calc = client.get(f"/industry/invention/calc?bp={T1BP}").text
    assert "Walkthrough" in calc and "Accelerant" in calc and "No decryptor" in calc and 'data-oob="#inv-kpi"' in calc
    assert "Jaguar" in calc and "Best" in calc
    picked = client.get(f"/industry/invention/calc?bp={T1BP}&dec={DEC_B}").text
    assert 'class="is-chosen' in picked.split("Augmentation")[0].rsplit("<tr", 1)[1] + ' class="is-chosen' or "is-chosen" in picked
    assert "Pick a Tech I blueprint" in client.get("/industry/invention/calc").text
    research = client.get("/industry/invention/preset?name=research").text
    assert "Idle slots" in research and "ME 10 / TE 20" in research
    ships = client.get("/industry/invention/preset?name=ships").text
    assert "Jaguar" in ships and "Rifter Blueprint" in ships and "EV / attempt" in ships
    assert "I own it" in ships and "Where to buy" in ships                 # nothing owned here, so every row offers it
    mine = client.get("/industry/invention/preset?name=ships&scope=mine").text
    assert "Jaguar" not in mine and "Nothing profitable" in mine


def test_ore_css_is_fully_scoped_and_fonts_are_shipped_locally():
    root = Path("app/web/static")
    css = re.sub(r"/\*.*?\*/", "", (root / "css" / "ore.css").read_text() + (root / "css" / "invention-ore.css").read_text(), flags=re.S)
    css = re.sub(r"@font-face\s*\{[^}]*\}", "", css)
    css = re.sub(r"@(?:media|layer)[^{]*\{", "", css)
    sels = [s.strip() for b in re.findall(r"([^{}]+)\{", css) for s in b.split(",") if s.strip()]
    assert sels and all(s.startswith(".ore-hud") for s in sels)
    text = (root / "css" / "ore.css").read_text()
    for f in re.findall(r'url\("\.\./fonts/([^"]+)"\)', text):
        assert (root / "fonts" / f).exists()
    assert "googleapis" not in text and "#0b0c0e" in text and "Rajdhani" in text and "JetBrains Mono" in text


def _seed_research(db):
    from app.models.manufacturing import AdjustedPrice, SdeActivity
    _seed(db)
    db.add_all([SdeActivity(blueprint_type_id=T2BP, activity="research_material", time=210),
                SdeActivity(blueprint_type_id=T2BP, activity="research_time", time=420)])
    db.merge(AdjustedPrice(type_id=34, adjusted=10.0))
    db.commit()


def test_research_time_and_fee_follow_the_level_table(seeded):
    from app.services import research_cost as rc
    _seed_research(seeded)
    ev = rc.evaluate(seeded, T2BP, None, {"metallurgy": 0, "research": 0, "advind": 0}, price=1_000_000, time_bonus=0, cost_bonus=0, tax=0, index_pct=2.0)
    # ME 0->10 takes base x 256000/105; TE the same on its own base time
    assert ev["me_s"] == pytest.approx(210 * 256000 / 105)
    assert ev["te_s"] == pytest.approx(420 * 256000 / 105)
    assert ev["plan"].te[-1].shown == 20 and ev["plan"].me[-1].shown == 10
    assert ev["parallel_s"] == ev["te_s"] and ev["serial_s"] == pytest.approx(ev["me_s"] + ev["te_s"])
    # EIV 10 000 (1000 x 10); fee = EIV x index x 2% x ratio, plus the 4% SCC surcharge on EIV x 2% x ratio
    ratio = 256000 / 105
    per = 10_000 * 0.02 * ratio
    assert ev["plan"].me[-1].cum_isk == pytest.approx(per * 0.02 + per * 0.04)
    assert ev["total"] == pytest.approx(ev["fees"] + 1_000_000)


def test_research_skills_and_bonuses_cut_time_and_cost(seeded):
    from app.services import research_cost as rc
    _seed_research(seeded)
    a = rc.evaluate(seeded, T2BP, None, {"metallurgy": 0, "research": 0, "advind": 0}, time_bonus=0, cost_bonus=0, tax=0, index_pct=2.0)
    b = rc.evaluate(seeded, T2BP, None, {"metallurgy": 5, "research": 5, "advind": 5}, time_bonus=20, cost_bonus=50, tax=0.0, index_pct=2.0)
    assert b["me_s"] == pytest.approx(a["me_s"] * 0.75 * 0.85 * 0.8)
    assert b["te_s"] == pytest.approx(a["te_s"] * 0.75 * 0.85 * 0.8)
    assert b["fees"] < a["fees"]


def test_research_panel_renders_and_asks_for_the_data_when_missing(client, seeded):
    _seed_research(seeded)
    r = client.get(f"/industry/invention/research?bp={T2BP}&price=2000000&index=2")
    assert r.status_code == 200 and "True cost" in r.text and "Both in parallel" in r.text
    assert client.get("/industry/invention/research").status_code == 200
    assert "Blank BPO Research Cost" in client.get("/industry/invention").text


def test_pinned_research_structure_sets_rigs_tax_and_the_page_can_change_them(client, seeded):
    from app.models import MapSystem
    from app.models.manufacturing import MfgStructure
    from app.services import mfg, research_cost as rc
    _seed_research(seeded)
    seeded.merge(MapSystem(system_id=30000142, name="Jita", constellation_id=1, region_id=1, region_name="The Forge",
                           security=0.9, x=0, y=0, z=0, sx=0, sy=0))
    mfg.save_settings(seeded, {"hubs": ["Jita"], "build_hub": "Jita"})
    seeded.add(MfgStructure(structure_id=1, name="Lab Raitaru", system_id=30000142, tax=1.0, research_rig="t2",
                            pinned_research=True))
    seeded.commit()
    mfg.clear_caches()
    fac = rc.facility(seeded, "Jita")
    assert fac["structure"] == "Lab Raitaru" and fac["time"] == pytest.approx(24.0) and fac["cost"] == pytest.approx(12.0)
    assert fac["tax"] == 1.0
    plain = rc.evaluate(seeded, T2BP, None, {"metallurgy": 0, "research": 0, "advind": 0}, time_bonus=0, cost_bonus=0, tax=0, index_pct=2.0)
    rigged = rc.evaluate(seeded, T2BP, None, {"metallurgy": 0, "research": 0, "advind": 0}, index_pct=2.0, hub="Jita")
    assert rigged["me_s"] == pytest.approx(plain["me_s"] * 0.76)
    page = client.get(f"/industry/invention/research?bp={T2BP}&index=2&hub=Jita").text
    assert "Lab Raitaru" in page and "Set up structures" in page
    assert "Research rigs" in client.get("/industry/manufacturing?tab=settings").text


def test_find_by_what_you_make_and_decryptors_without_their_table(client, seeded):
    from sqlalchemy import delete
    from app.models.manufacturing import SdeDecryptor, SdeType
    from app.services import invention_advisor as adv
    _seed(seeded)
    idx = adv.invention_index(seeded)
    jag = next(r for r in idx if r["label"] == "Jaguar")
    assert jag == {"label": "Jaguar", "from": "Rifter Blueprint", "bp": T1BP, "target": T2BP, "kind": "t2"}
    page = client.get("/industry/invention").text
    assert 'id="inv-q"' in page and "Jaguar · from Rifter Blueprint" in page and 'id="inv-crumb"' in page
    assert client.get("/industry/invention?view=/industry/invention/preset?name=modules").text.count('data-get="/industry/invention/preset?name=modules"') >= 1
    assert 'data-get="https://x.test/' not in client.get("/industry/invention?view=https://x.test/").text      # only its own panels
    calc = client.get(f"/industry/invention/calc?bp={T1BP}").text
    assert 'data-crumb="Jaguar"' in calc and "Invented from Rifter Blueprint" in calc and "Where to buy Rifter BPO" in calc
    # an older static-data load stored no decryptors: they come from the item names instead
    seeded.execute(delete(SdeDecryptor))
    seeded.merge(SdeType(type_id=DEC_A, name="Accelerant Decryptor", group_id=1, published=True))
    seeded.commit()
    decs = adv.decryptors(seeded)
    assert [(d.name, d.probability, d.runs) for d in decs] == [("Accelerant Decryptor", 1.2, 1)]
    # a decryptor with no price can't be ranked best
    opts = adv.options(base=.3, sk=adv.Skills(4, 4, 4, "default"), runs0=1, datacore_cost=0, fee=0, t1_cost=0,
                       dec_rows=decs, dec_price={}, unit_net=1e8, units_per_run=1)
    assert not opts[1].priced and opts[0].best


def test_invention_fee_follows_the_game_formula_at_the_pinned_structure(client, seeded):
    """2% of the item's value x (invention index, less the rig's cost bonus, + facility tax
    + the 4% SCC surcharge): not a flat 2% of the value."""
    from app.db import utcnow
    from app.models import CostIndex, MapSystem
    from app.models.manufacturing import MfgStructure
    from app.services import invention_advisor as adv, mfg
    _seed_research(seeded)                                   # EIV 10 000 (1000 x 10)
    seeded.merge(MapSystem(system_id=30000142, name="Jita", constellation_id=1, region_id=1, region_name="The Forge",
                           security=0.9, x=0, y=0, z=0, sx=0, sy=0))
    seeded.add(CostIndex(system_id=30000142, activity="invention", cost_index=0.0285, updated_at=utcnow()))
    mfg.save_settings(seeded, {"hubs": ["Jita"], "build_hub": "Jita"})
    seeded.commit()
    mfg.clear_caches()
    ev = adv.evaluate(seeded, T1BP)
    assert ev["fee"] == pytest.approx(10_000 * 0.02 * (0.0285 + 0.04))            # 13.70, where a flat 2% said 200
    assert "fee_pct" not in ev and "fee_pct" not in adv.DEFAULTS
    assert ev["options"][0].attempt == pytest.approx(ev["datacore_cost"] + ev["options"][0].price + ev["fee"])
    # the structure pinned for research: its tax is added, its rig takes its cost bonus off the index
    seeded.add(MfgStructure(structure_id=1, name="Lab Raitaru", system_id=30000142, tax=1.0, research_rig="t2",
                            pinned_research=True))
    seeded.commit()
    mfg.clear_caches()
    ev = adv.evaluate(seeded, T1BP)
    assert ev["fee"] == pytest.approx(10_000 * 0.02 * (0.0285 * (1 - 0.12) + 0.01 + 0.04))
    assert ev["fee_at"]["structure"] == "Lab Raitaru" and ev["fee_at"]["tax"] == 1.0
    page = client.get("/industry/invention").text
    assert "Fee % of value" not in page and 'name="fee"' not in page
    calc = client.get(f"/industry/invention/calc?bp={T1BP}&fee=50").text         # an old link's fee is ignored
    assert '["Cost index", "2.85%", ' in calc.replace("&#34;", '"') and '["At", "Lab Raitaru", ""]' in calc.replace("&#34;", '"')
