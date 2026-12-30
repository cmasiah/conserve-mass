"""Characters page tabs: Implants, Skills, Queues."""
import asyncio
from datetime import datetime, timedelta, timezone

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import CHARS, seeded  # noqa: F401 (fixtures)

NOW = datetime.now(timezone.utc)


def _seed_info(db):
    from app.models import CharacterSkill, EntityName, Location
    from app.services import charinfo
    from app.esi.sso import CLONE_SCOPES
    from app.models import Character
    a, b = CHARS
    ch = db.get(Character, a)
    ch.token.scopes = " ".join(ch.token.scope_set | set(CLONE_SCOPES))
    db.add(EntityName(entity_id=10216, name="Ocular Filter - Basic", category="inventory_type"))
    db.add(EntityName(entity_id=3300, name="Gunnery", category="inventory_type"))
    db.add(Location(location_id=60003760, kind="station", name="Jita IV - Moon 4"))
    db.add(CharacterSkill(character_id=a, skill_id=3300, trained_level=5, active_level=5))
    db.add(CharacterSkill(character_id=a, skill_id=33399, trained_level=4, active_level=4))
    charinfo.update(db, a, total_sp=12_345_678, unallocated_sp=250_000,
                    implants=[10216],
                    attributes={"intelligence": 27, "memory": 21, "perception": 20,
                                "willpower": 17, "charisma": 17, "bonus_remaps": 2,
                                "accrued_remap_cooldown_date": (NOW - timedelta(days=1)).isoformat()},
                    clones={"home_location": {"location_id": 60003760},
                            "last_clone_jump_date": (NOW - timedelta(hours=10)).isoformat(),
                            "jump_clones": [{"location_id": 60003760, "implants": [10216],
                                             "name": "Trade clone"}]},
                    queue=[{"skill_id": 3300, "level": 5,
                            "start": (NOW - timedelta(hours=1)).isoformat(),
                            "finish": (NOW + timedelta(hours=3)).isoformat()}])
    db.commit()


def test_tabs_show_implants_remaps_and_clones(client, seeded):
    _seed_info(seeded)
    html = client.get("/characters?tab=implants").text
    for tab in ("Characters", "Implants", "Skills", "Queues"):
        assert f">{tab}</a>" in html
    assert "Ocular Filter - Basic" in html and "/10" in html
    assert "Int</span> 27" in html and "Remap ready" in html and "+2 bonus" in html
    assert "Jita IV - Moon 4" in html and "1 JC" in html and "Trade clone" in html
    # 24h - 4h (Infomorph Synchronizing IV) = 20h; jumped 10h ago, so 10h to go.
    assert "jump in 9h" in html or "jump in 10h" in html
    assert "re-link to see implants" in html      # the second character's old token
    assert "developers.eveonline.com" in html and "clones=1" in html
    # The Characters list itself isn't on this tab.
    assert "Right-click a row" not in html


def test_skills_and_queue_tabs(client, seeded):
    _seed_info(seeded)
    html = client.get("/characters?tab=skills").text
    assert "12,345,678" in html and "250,000" in html
    html = client.get("/characters?tab=queues").text
    assert "Gunnery V" in html and "queue-meter" in html
    assert "Queue empty" in html            # the second character has nothing queued


def test_list_tab_is_the_default(client, seeded):
    html = client.get("/characters").text
    assert "right-click a row" in html and 'class="active">Characters</a>' in html


def test_add_characters_panel_asks_for_everything_and_honours_unticked_boxes(client, seeded,
                                                                          monkeypatch):
    """Member / Director+ boxes list every permission (all ticked); the login asks for
    exactly the ticked ones, ignores unknown ones, and falls back to the full list."""
    from urllib.parse import parse_qs, urlparse

    from app.esi import sso
    from app.web.routes import auth
    monkeypatch.setattr(auth, "get_settings",
                        lambda: type("S", (), {"missing_required": lambda self: []})())

    def asked(url):
        loc = client.get(url, follow_redirects=False).headers["location"]
        return set(parse_qs(urlparse(loc).query)["scope"][0].split())
    page = client.get("/characters").text
    assert "Add characters" in page and "eve-login" in page
    assert "Member" in page and "Director+" in page
    assert "extra-scopes" not in page and "Extra ESI" not in page
    for sc in ("esi-clones.read_implants.v1", "esi-wallet.read_character_wallet.v1",
               "esi-location.read_location.v1", "esi-planets.manage_planets.v1"):
        assert sc in page and sc in sso.full_scopes("personal")
    assert asked("/auth/login?profile=personal") >= set(sso.full_scopes("personal"))
    pick = ["esi-clones.read_implants.v1", "esi-bogus.read_nothing.v1"]
    got = asked("/auth/login?profile=personal&" + "&".join(f"scope={x}" for x in pick))
    assert "esi-clones.read_implants.v1" in got and "esi-bogus.read_nothing.v1" not in got
    assert "esi-location.read_location.v1" not in got


def test_linked_page_offers_another_or_finish(client, seeded):
    assert client.get("/characters/linked", follow_redirects=False).status_code in (302, 303, 307)
    assert client.get("/characters/link-next", follow_redirects=False).status_code in (302, 303, 307)


def test_jf_pilots_are_asked_for_location_scopes(seeded):
    from app.esi.sso import LOCATION_SCOPES
    from app.models import Character, JumpPilot
    from app.services import characters as char_svc
    ch = seeded.query(Character).first()
    assert not set(LOCATION_SCOPES) & set(char_svc.wanted_scopes(ch))
    seeded.add(JumpPilot(character_id=ch.character_id)); seeded.commit()
    assert set(LOCATION_SCOPES) <= set(char_svc.wanted_scopes(ch))


def test_sync_stores_attributes_implants_and_clones(seeded, monkeypatch):
    from app.esi import client as esi
    from app.esi import resolver
    from app.models import Character
    from app.services import charinfo
    for ch in seeded.query(Character):
        ch.token.scopes = " ".join(ch.token.scope_set | {charinfo.SCOPE_IMPLANTS,
                                                         charinfo.SCOPE_CLONES,
                                                         charinfo.SCOPE_SKILLS})
    seeded.commit()

    class Res:
        def __init__(self, data):
            self.data, self.not_modified = data, False

    async def cached(db, key, path, token=None, paged=True):
        if path.endswith("/attributes"):
            return Res({"intelligence": 24, "bonus_remaps": 1})
        if path.endswith("/implants"):
            return Res([10216])
        return Res({"jump_clones": []})

    async def tok(db, cid):
        return "t"

    async def names(db, ids):
        return {}
    monkeypatch.setattr(esi, "get_cached_paged", cached)
    monkeypatch.setattr(esi, "access_token", tok)
    monkeypatch.setattr(resolver, "resolve_names", names)
    asyncio.run(charinfo.sync_character_info())
    info = charinfo.get(seeded, CHARS[0])
    assert info["attributes"]["intelligence"] == 24 and info["implants"] == [10216]


def test_characters_page_has_sync_now_that_comes_back_here(client, seeded):
    html = client.get("/characters?tab=implants").text
    assert 'action="/industry/sync-now"' in html and 'value="/characters?tab=implants#chars"' in html
    r = client.post("/industry/sync-now", data={"csrf": client.cookies.get("csrf") or "",
                                               "back": "/characters?tab=implants#chars"},
                    follow_redirects=False)
    if r.status_code == 303:                       # csrf accepted in this test setup
        assert r.headers["location"].startswith("/characters")


def test_system_sync_everything_runs_both_and_stays_on_system(monkeypatch):
    from app.jobs import scheduler
    from app.web.routes import pages
    ran = []
    monkeypatch.setattr(scheduler, "trigger_sync_now", lambda: ran.append("contracts"))
    monkeypatch.setattr(scheduler, "trigger_industry_now", lambda: ran.append("industry"))
    monkeypatch.setattr(pages, "require_csrf", lambda req, tok: None)
    monkeypatch.setattr(pages, "flash", lambda req, msg, *a: ran.append("flash"))

    class DB:
        pass
    monkeypatch.setattr(pages.sync_info, "pressed_message", lambda db, kind: kind)
    r = pages.sync_all(object(), "t", DB())
    assert ran == ["contracts", "industry", "flash"] and r.headers["location"] == "/system"


def test_remote_range_in_slot_breakdown():
    from app.services.industry import slot_breakdown
    d = slot_breakdown({"Supply Chain Management": 4}, "manufacturing",
                       {"Supply Chain Management": 5})
    assert d["remote"]["jumps"] == 20 and d["remote"]["queued_jumps"] == 25
    none = slot_breakdown({}, "reactions")["remote"]
    assert none["jumps"] == 0 and none["reach"] == "current system only"


def test_implant_labels():
    from app.services.charinfo import implant_label
    assert implant_label("Ocular Filter - Improved")["text"] == "Improved +5"
    assert implant_label("Limited Neural Boost - Beta")["text"] == "Limited Beta +2"
    assert implant_label("Zainou 'Beancounter' Industry BX-802")["kind"] == "special"
    assert implant_label("High-grade Amulet Alpha")["kind"] == "set"      # pirate sets have their own kind
    assert implant_label("Ocular Filter - Improved")["short"] == "Per +5"
    assert implant_label("Eifyr and Co. 'Alchemist' Biology BY-810")["short"] == "Alchemist BY-810"


def test_full_plus5_set_is_flagged():
    from app.services.charinfo import ATTRIBUTE_IMPLANTS, implant_label
    labels = [implant_label(f"{n} - Improved") for n in ATTRIBUTE_IMPLANTS]
    assert {i["attr"] for i in labels if i.get("bonus") == 5} == set(ATTRIBUTE_IMPLANTS.values())
    four = [implant_label(f"{n} - Improved") for n in list(ATTRIBUTE_IMPLANTS)[:4]]
    assert {i["attr"] for i in four if i.get("bonus") == 5} != set(ATTRIBUTE_IMPLANTS.values())


def test_implants_cell_is_compact_and_keeps_hardwirings_visible(client, seeded):
    from app.models import EntityName
    from app.services import charinfo
    a = CHARS[0]
    _seed_info(seeded)
    ids = {20000 + n: f"{name} - Improved" for n, name in enumerate(charinfo.ATTRIBUTE_IMPLANTS)}
    ids[20010] = "Eifyr and Co. 'Alchemist' Biology BY-810"
    for i, name in ids.items():
        seeded.add(EntityName(entity_id=i, name=name, category="inventory_type"))
    charinfo.update(seeded, a, implants=list(ids))
    seeded.commit()
    html = client.get("/characters?tab=implants").text
    assert "<b>Per</b>+5" in html and "imp-attrs-set" in html
    assert "Improved +5" not in html                      # squashed to "Per +5"
    assert ">Alchemist BY-810</span>" in html             # the hardwiring keeps its own chip
    assert f'data-card="{a}"' in html


def test_character_card(client, seeded):
    from app.services import charinfo
    a = CHARS[0]
    _seed_info(seeded)
    # 8,000 SP over 4h = 2,000 SP/h, above the Omega floor.
    charinfo.update(seeded, a, queue=[{"skill_id": 3300, "level": 5,
                                       "start": (NOW - timedelta(hours=1)).isoformat(),
                                       "finish": (NOW + timedelta(hours=3)).isoformat(),
                                       "start_sp": 10_000, "end_sp": 18_000}])
    seeded.commit()
    html = client.get(f"/characters/{a}/card").text
    assert "portrait?size=128" in html
    assert "Ocular Filter - Basic" in html and "Per +3" in html      # full name + designator
    assert "Gunnery V" in html and "Trade clone" in html and "Jita IV - Moon 4" in html
    assert "Infomorph Synchronizing IV" in html and "cooldown 20h" in html
    assert "2 bonus remaps" in html and "Base" in html
    assert ">Omega</span>" in html and "Omega time left" not in html
    assert client.get("/characters/999/card").status_code == 404


def test_effective_attributes_and_clone_state():
    from app.services.charinfo import clone_state, effective_attributes, training_rate
    raw = {"intelligence": 27, "memory": 21, "perception": 17, "willpower": 17, "charisma": 17}
    bonus = {"intelligence": 5, "memory": 4, "perception": 0, "willpower": 0, "charisma": 0}
    base, eff, included, acc = effective_attributes(raw, bonus)  # 99: implants not in yet
    assert not included and eff["intelligence"] == 32 and base["memory"] == 21 and acc == 0
    raw2 = {k: v + bonus[k] for k, v in raw.items()}
    base, eff, included, acc = effective_attributes(raw2, bonus)  # 108: ESI counted them
    assert included and base == raw and eff == raw2 and acc == 0
    raw3 = {k: v + 10 for k, v in raw2.items()}                  # plus a +10 accelerator
    base, eff, included, acc = effective_attributes(raw3, bonus)
    assert acc == 10 and base == raw and eff == raw3
    start = NOW - timedelta(hours=2)
    rows = [{"start": start, "finish": start + timedelta(hours=10), "start_sp": 0, "end_sp": 13_000}]
    assert training_rate(rows) == 1300 and clone_state(1300) == "alpha"
    assert clone_state(1530) == "omega" and clone_state(None) is None


def test_old_queue_without_sp_figures_is_fetched_again(seeded):
    from app.models import SyncState
    from app.services import charinfo
    from app.services.industry import _refetch_if_missing
    a = CHARS[0]
    _seed_info(seeded)
    seeded.add(SyncState(key=f"skillqueue:{a}", etag="abc"))
    seeded.commit()
    _refetch_if_missing(seeded, a, "queue", f"skillqueue:{a}")
    assert seeded.get(SyncState, f"skillqueue:{a}").etag is None
    charinfo.update(seeded, a, queue=[{"skill_id": 1, "end_sp": 5}])
    seeded.get(SyncState, f"skillqueue:{a}").etag = "def"
    _refetch_if_missing(seeded, a, "queue", f"skillqueue:{a}")
    assert seeded.get(SyncState, f"skillqueue:{a}").etag == "def"


def test_queue_colours_and_near_finish(client, seeded):
    from app.services import charinfo
    a = CHARS[0]
    _seed_info(seeded)
    # 98% through the current level, and the queue runs out in 10 days.
    charinfo.update(seeded, a, queue=[
        {"skill_id": 3300, "level": 5, "start": (NOW - timedelta(hours=49)).isoformat(),
         "finish": (NOW + timedelta(hours=1, minutes=1)).isoformat()},
        {"skill_id": 3300, "level": 5, "start": (NOW + timedelta(hours=1)).isoformat(),
         "finish": (NOW + timedelta(days=10)).isoformat()}])
    seeded.commit()
    html = client.get("/characters?tab=queues").text
    assert "fin fin-soon" in html and "meter-soon" in html
    assert "qheat qheat-danger" in html and "--qh: 12." in html
    assert ">Queue empty</span>" in html and "Queue a skill, or turn Alert off" not in html   # the pill says it; no hint


def test_cerebral_accelerator_is_spotted_and_counts_down(client, seeded):
    import re
    from app.services import charinfo
    a = CHARS[0]
    _seed_info(seeded)
    # 99 base + Per +3 implant + a +10 accelerator on all five.
    charinfo.update(seeded, a, attributes={"intelligence": 37, "memory": 31, "perception": 30,
                                           "willpower": 27, "charisma": 27, "bonus_remaps": 0})
    charinfo.track_accelerator(seeded, a, 10)
    seeded.commit()
    html = client.get("/characters?tab=skills").text
    assert "accel-glow" in html and "⚡+10" in html
    card = client.get(f"/characters/{a}/card").text
    assert "Cerebral accelerator +10" in card and "Set end time" in card and "seen in ESI" not in card
    csrf = re.search(r'name="csrf" value="([^"]+)"', card).group(1)
    client.post(f"/characters/{a}/accelerator", data={"csrf": csrf, "days": "3", "hours": "4"})
    seeded.expire_all()
    acc = charinfo.accelerators(seeded, [seeded.get(__import__("app.models", fromlist=["Character"]).Character, a)])[a]
    assert acc["bonus"] == 10 and acc["detected"] and timedelta(days=3, hours=3) < acc["left"] <= timedelta(days=3, hours=4)
    assert "3d" in client.get("/characters?tab=queues").text
    # Base attributes leave the accelerator out.
    imp = charinfo.implant_rows(seeded, [seeded.get(__import__("app.models", fromlist=["Character"]).Character, a)])[a]
    assert imp["base_attributes"]["perception"] == 17 and imp["effective"]["perception"] == 30
    # Gone from ESI's numbers: forgotten.
    charinfo.track_accelerator(seeded, a, 0)
    charinfo.update(seeded, a, attributes={"intelligence": 27, "memory": 21, "perception": 20,
                                           "willpower": 17, "charisma": 17})
    seeded.commit()
    assert 'class="accel-pill"' not in client.get("/characters?tab=skills").text


def test_training_speed_badge_compares_with_even_and_best_maps(client, seeded, monkeypatch):
    import pytest
    from app.services import charinfo
    _seed_info(seeded)
    a, _b = CHARS
    # Before the skill's attributes are known: just the rate (none here: no SP figures).
    assert "SP/h" not in client.get("/characters?tab=queues").text

    async def fake_get(path, **kw):
        assert path == "/universe/types/3300"
        return {"dogma_attributes": [{"attribute_id": 180, "value": 167.0}, {"attribute_id": 181, "value": 168.0}]}
    monkeypatch.setattr(charinfo.esi, "get", fake_get)
    assert asyncio.run(charinfo.ensure_skill_attributes()) == 1
    seeded.expire_all()
    assert charinfo.skill_attributes(seeded)[3300] == ("perception", "willpower")
    q = charinfo.queue_rows(seeded, [seeded.get(__import__("app.models", fromlist=["Character"]).Character, a)])[a]
    sp = q["speed"]
    # Per 20 (17 + 3 implant), Wil 17: (20 + 8.5) x 60 = 1,710 SP/h.
    assert sp["rate"] == pytest.approx(1710) and sp["p_bonus"] == 3 and sp["boosted"]
    assert sp["neutral"] == pytest.approx((23 + 10) * 60) and sp["best"] == pytest.approx((30 + 10.5) * 60)
    assert sp["vs_neutral"] == pytest.approx(1710 / 1980 - 1)
    html = client.get("/characters?tab=queues").text
    assert "1,710 SP/h" in html and "sph-low" in html and "sph-boost" in html and "slower than an even map" in html


def test_card_has_scopes_tab_and_explains_a_set_one_short(client, seeded):
    from app.models import EntityName
    from app.services import charinfo
    _seed_info(seeded)
    a, _b = CHARS
    ids = {20499: "Ocular Filter - Improved", 20500: "Memory Augmentation - Improved",
           20501: "Neural Boost - Improved", 20502: "Cybernetic Subprocessor - Improved"}
    for i, n in ids.items():
        seeded.add(EntityName(entity_id=i, name=n, category="inventory_type"))
    charinfo.update(seeded, a, implants=list(ids))
    seeded.commit()
    html = client.get(f"/characters/{a}/card").text
    assert "Scopes <span" in html and "Granted" in html and "Missing" in html
    assert "esi-planets.manage_planets.v1" in html
    assert "+5 set, one short" in html and "Social Adaptation Chip - Improved" in html and "slot 5" in html
    page = client.get("/characters").text
    assert "data-open-card=" in page and "Relink · " in page          # the role pill opens this card


def test_add_panel_wording_and_director_sections(client, seeded):
    page = client.get("/characters").text
    assert "Change ESI scopes" in page and "JF pilots" not in page.split('id="add-choices"')[1].split("</section>")[0]
    assert "Director+ adds" in page and "Member roles" in page
    box = page.split("Director+ adds")[1]
    assert box.index("esi-contracts.read_corporation_contracts.v1") < box.index("Member roles") < box.index("esi-skills.read_skills.v1")


def test_corporations_are_refreshed_from_esi_affiliation(seeded, monkeypatch):
    import asyncio

    from app.models import Character, Corporation
    from app.services import characters as char_svc
    ch = seeded.query(Character).first()
    ch.corporation_id = 98000999            # stale / wrong
    seeded.commit()

    async def post(path, json, token=None):
        assert path == "/characters/affiliation"
        return [{"character_id": c, "corporation_id": 98000111, "alliance_id": None} for c in json]

    async def get(path, **k):
        return {"name": "Real Corp", "ticker": "REAL"}
    from app.esi import client as esi
    monkeypatch.setattr(esi, "post", post)
    monkeypatch.setattr(esi, "get", get)
    assert asyncio.run(char_svc.refresh_corps()) >= 1
    seeded.expire_all()
    assert seeded.get(Character, ch.character_id).corporation_id == 98000111
    assert seeded.get(Corporation, 98000111).name == "Real Corp"


def test_pirate_set_implants_get_a_symbol_of_their_own():
    from app.services import charinfo
    a = charinfo.implant_label("High-grade Amulet Alpha")
    s = charinfo.implant_label("Mid-grade Snake Omega")
    assert a["kind"] == "set" and a["symbol"] == "☥" and a["grade"] == "HG" and a["short"] == "Amulet Alpha"
    assert s["kind"] == "set" and s["symbol"] == "∿" and s["grade"] == "MG"
    assert charinfo.implant_label("Low-grade Unknownset Beta")["symbol"] == "◈"
    assert charinfo.implant_label("Ocular Filter - Improved")["kind"] == "attribute"
