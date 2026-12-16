"""Items 2, 3, 5, 8: per-character tracking, personal-only linking, Characters page."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from tests.test_db_locking import CHARS, CORP, fake_esi, seeded  # noqa: F401 (fixtures)

NOW = datetime.now(timezone.utc)


def _job(db, jid, owner_type, owner_id):
    from app.models import IndustryJob
    db.add(IndustryJob(job_id=jid, owner_type=owner_type, owner_id=owner_id,
                       installer_id=owner_id, activity_id=1, blueprint_type_id=1,
                       product_type_id=2, runs=1, status="active",
                       start_date=NOW - timedelta(hours=1), end_date=NOW + timedelta(hours=1)))


def test_personal_profile_asks_for_no_corp_scopes():
    from app.esi.sso import CORP_INDUSTRY_SCOPES, INDUSTRY_SCOPES, SCOPE_PROFILES
    personal = set(SCOPE_PROFILES["personal"])
    assert not personal & set(CORP_INDUSTRY_SCOPES)
    assert "esi-contracts.read_corporation_contracts.v1" not in personal
    assert {"esi-skills.read_skills.v1", "esi-industry.read_character_jobs.v1",
            "esi-characters.read_blueprints.v1"} <= personal
    # The director profile still covers everything it did before.
    assert set(CORP_INDUSTRY_SCOPES) <= set(INDUSTRY_SCOPES) <= set(SCOPE_PROFILES["industry"])


def test_missing_scopes_follow_the_toggles(seeded):
    from app.models import Character
    from app.services.characters import ASSETS, missing_scopes
    ch = seeded.get(Character, CHARS[0])           # token has skills/jobs/bps, not assets
    assert missing_scopes(ch) == [ASSETS]
    ch.track_assets = False
    assert missing_scopes(ch) == []                 # switched off -> not needed


def test_industry_off_clears_personal_jobs_but_not_corp_jobs(seeded):
    from app.models import Character, IndustryJob, SyncState
    from app.services.characters import set_tracking
    _job(seeded, 1, "character", CHARS[0])
    _job(seeded, 2, "corporation", CORP)
    seeded.add(SyncState(key=f"jobs:char:{CHARS[0]}", etag='"x"'))
    seeded.commit()

    set_tracking(seeded, seeded.get(Character, CHARS[0]), "industry", False)
    seeded.commit()
    assert [j.job_id for j in seeded.scalars(select(IndustryJob))] == [2]
    assert seeded.get(SyncState, f"jobs:char:{CHARS[0]}") is None  # refetch if re-enabled
    with pytest.raises(ValueError):
        set_tracking(seeded, seeded.get(Character, CHARS[0]), "nonsense", False)


def test_switched_off_characters_are_not_synced(seeded, fake_esi):  # noqa: F811
    from app.models import Character, CharacterSkill
    from app.services.industry import sync_skills
    seeded.get(Character, CHARS[1]).track_skills = False
    seeded.commit()
    fake = fake_esi({"/characters/*/skills": {"skills": [
        {"skill_id": 3380, "trained_skill_level": 5, "active_skill_level": 5}]},
        "/characters/*/skillqueue": []})
    asyncio.run(sync_skills())
    assert not [c for c in fake.calls if str(CHARS[1]) in c]
    seeded.expire_all()
    assert {s.character_id for s in seeded.scalars(select(CharacterSkill))} == {CHARS[0]}


def test_slots_off_hides_character_from_slots_and_home(seeded):
    from app.models import Character, CharacterSkill, EntityName
    from app.services import home, industry
    seeded.add(EntityName(entity_id=3380, name="Industry", category="inventory_type"))
    for cid in CHARS:
        seeded.add(CharacterSkill(character_id=cid, skill_id=3380, trained_level=5,
                                  active_level=5))
    seeded.get(Character, CHARS[0]).track_slots = False
    seeded.commit()
    names = [r.character.character_id for r in industry.character_overview(seeded)]
    assert names == [CHARS[1]]
    assert all(r["character"].character_id != CHARS[0] for r in home.idle_characters(seeded))


def test_relinking_narrower_keeps_the_broader_token(seeded):
    from app.esi.sso import TokenResult
    from app.models import EsiToken
    from app.security import decrypt
    from app.web.routes.auth import save_login
    before = seeded.get(EsiToken, CHARS[0]).scope_set
    tok = TokenResult(character_id=CHARS[0], character_name="Pilot 0", access_token="new",
                      refresh_token="new-r", expires_at=NOW, scopes=["esi-skills.read_skills.v1"])
    saved = save_login(tok, {"corporation_id": CORP}, None, False)
    assert saved.kept_existing
    seeded.expire_all()
    t = seeded.get(EsiToken, CHARS[0])
    assert t.scope_set == before and decrypt(t.refresh_token_enc) == "r"


def test_member_link_from_another_corp_is_listed_but_not_tracked(seeded):
    from app.esi.sso import PERSONAL_SCOPES, TokenResult
    from app.models import Character, Corporation, EntityName
    from app.web.routes.auth import save_login
    tok = TokenResult(character_id=2112000099, character_name="Outsider", access_token="a",
                      refresh_token="r", expires_at=NOW, scopes=list(PERSONAL_SCOPES))
    saved = save_login(tok, {"corporation_id": 98777777},
                       {"name": "Other Corp", "ticker": "OTHR"}, False, "personal")
    assert not saved.kept_existing
    seeded.expire_all()
    ch = seeded.get(Character, 2112000099)
    assert ch.corporation_id == 98777777 and ch.link_role == "member"
    assert seeded.get(EntityName, 98777777).name == "Other Corp"
    corp = seeded.get(Corporation, 98777777)
    assert corp.name == "Other Corp" and not corp.is_tracked and not corp.is_home


def test_sync_info_reports_schedule_and_esi_cache(seeded):
    from app.models import SyncState
    from app.services import sync_info
    seeded.add(SyncState(key="skills:1", expires_at=NOW + timedelta(minutes=2),
                         last_success_at=NOW - timedelta(minutes=1)))
    seeded.add(SyncState(key="bps:char:1", expires_at=NOW - timedelta(minutes=1)))
    seeded.commit()
    feeds = {f.job_id: f for f in sync_info.feeds(seeded, "industry", NOW)}
    assert feeds["industry_skills"].cached_until is not None
    assert feeds["industry_blueprints"].cached_until is None   # expired: next check is fresh
    assert feeds["industry_jobs"].every_text == "every 5 min"
    assert feeds["industry_skills"].every_text == "every hour"
    msg = sync_info.pressed_message(seeded, "industry")
    assert "skills & queues in 1m" in msg and "checking ESI now" in msg


# ------------------------------------------------------------------ pages

@pytest.fixture()
def client(seeded):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.main import app

    async def fake_login(request: Request):
        request.session["user"] = {"character_id": CHARS[0], "name": "Pilot 0"}
        return {"ok": True}
    app.add_api_route("/__test/login", fake_login)
    c = TestClient(app)
    c.get("/__test/login")
    try:
        yield c
    finally:
        app.router.routes[:] = [r for r in app.router.routes
                                if getattr(r, "path", "") != "/__test/login"]


def _csrf(client):
    import re
    html = client.get("/characters").text
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_characters_page_has_toggles_poller_help_and_remove_last(client):
    html = client.get("/characters").text
    assert "</i>Slots</button>" not in html
    for label in ("Skills", "Industry", "Assets"):
        assert f"</i>{label}</button>" in html
    # Main and poller moved to a right-click menu; the poller wears a badge
    assert "Contract poller" not in html and ">Make main</button>" not in html and ">Make poller</button>" not in html
    assert 'data-tip="Right-click a row: make main, make poller"' in html and "ctx-menu" in html
    assert 'class="pill small poller-pill"' in html
    assert 'class="r-member on"' in html or 'class="r-director on"' in html
    assert "Member" in html and "Director+" in html and 'name="profile" value="personal"' in html
    assert "Add characters" in html and "Contracts only" not in html
    # Remove is in the last column of the row.
    row = html[html.index(f'id="c{CHARS[1]}"'):]
    row = row[:row.index("</tr>")]
    assert row.rindex("<td") == row.index('<td class="col-remove">')
    assert 'class="remove-x"' in row and "purges everything synced for it" in row      # said in the confirm


def test_toggle_endpoint_flips_and_redirects_to_the_row(client, seeded):
    from app.models import Character
    r = client.post(f"/characters/{CHARS[1]}/track",
                    data={"csrf": _csrf(client), "what": "industry", "on": "0"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith(f"#c{CHARS[1]}")
    seeded.expire_all()
    ch = seeded.get(Character, CHARS[1])
    assert ch.track_slots is False and ch.track_industry is False     # one switch for both
    assert client.post(f"/characters/{CHARS[1]}/track", data={"csrf": _csrf(client), "what": "slots", "on": "1"},
                       follow_redirects=False).status_code == 404


def test_slots_page_shows_capital_pips_tier_and_sync_help(client, seeded):
    from app.models import CharacterSkill, EntityName
    seeded.add(EntityName(entity_id=22242, name="Capital Ship Construction",
                          category="inventory_type"))
    seeded.add(CharacterSkill(character_id=CHARS[0], skill_id=22242, trained_level=4,
                              active_level=4))
    seeded.commit()
    html = client.get("/industry/slots").text
    assert '<span class="tier tier-4">JF &amp; Supers</span>' in html
    head = html.split("<thead>")[1].split("</thead>")[0]
    assert head.index("Manufacturing") < head.index("Reactions") < head.index("Research")
    assert 'class="tip capcell"' in html
    assert "Sync Now checks right away" in html and "beat ESI" in html


def test_onboarding_remembers_the_personal_profile(client):
    r = client.get("/characters/onboard/start?profile=personal", follow_redirects=False)
    assert r.headers["location"] == "/auth/login?profile=personal"
    html = client.get("/characters/onboard").text
    assert "/auth/login?profile=personal" in html and "Member" in html


def test_remove_asks_for_confirmation_even_with_an_apostrophe_name(client, seeded):
    from app.models import Character
    seeded.get(Character, CHARS[1]).name = "Ma'at O'Neil"
    seeded.commit()
    html = client.get("/characters").text
    assert "onsubmit=" not in html                                  # the question is asked by ui.js (form[data-ask])
    assert "data-ask=\"Remove Ma&#39;at O&#39;Neil?" in html


def test_remove_clears_personal_jobs_but_keeps_corp_jobs(client, seeded):
    from app.models import Character, IndustryJob
    _job(seeded, 11, "character", CHARS[1])
    _job(seeded, 12, "corporation", CORP)
    seeded.commit()
    r = client.post(f"/characters/{CHARS[1]}/delete", data={"csrf": _csrf(client)},
                    follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    assert seeded.get(Character, CHARS[1]) is None
    assert [j.job_id for j in seeded.scalars(select(IndustryJob))] == [12]


def test_sync_now_hover_has_live_timer_bars(client, seeded):
    from app.models import SyncState
    seeded.add(SyncState(key="jobs:char:1", expires_at=NOW + timedelta(minutes=3),
                         last_success_at=NOW - timedelta(minutes=2)))
    seeded.commit()
    html = client.get("/industry/jobs").text
    assert ">Sync Now</button>" in html and "Sync now" not in html
    assert 'class="sync-timer esi"' in html and "ESI has new data" in html
    assert "/static/sync.js" in html
    assert "setInterval(() => { tick(); fills(); }, 1000)" in client.get("/static/sync.js").text
    import re
    assert 38 <= int(re.search(r"--fill: (\d+)%", html).group(1)) <= 70 and "stale" not in html.split("sync-fill")[1][:30]
    assert "ESI has new data" in html and "Skills" not in html.split("sync-tip")[1].split("</span>\n    </span>")[0]  # only this page's feeds


def test_sync_now_goes_red_when_the_page_data_is_over_an_hour_old(client, seeded):
    from app.models import SyncState
    seeded.add(SyncState(key="assetsync:char:1", expires_at=NOW - timedelta(minutes=1),
                         last_success_at=NOW - timedelta(hours=2)))
    seeded.commit()
    html = client.get("/industry/materials").text
    assert 'class="sync-fill stale"' in html and "--fill: 100%" in html


# ------------------------------------------------------------------ corps + roles

def test_corp_switch_off_clears_corp_data_but_not_personal(seeded):
    from app.models import Blueprint, Corporation, IndustryJob, SyncState
    from app.services.corps import set_tracked
    _job(seeded, 31, "corporation", CORP)
    _job(seeded, 32, "character", CHARS[0])
    seeded.add(SyncState(key=f"jobs:corp:{CORP}", etag='"x"'))
    seeded.commit()
    set_tracked(seeded, seeded.get(Corporation, CORP), False)
    seeded.commit()
    assert [j.job_id for j in seeded.scalars(select(IndustryJob))] == [32]
    assert seeded.get(SyncState, f"jobs:corp:{CORP}") is None
    assert not seeded.get(Corporation, CORP).is_tracked


def test_a_corp_switched_off_leaves_no_old_hangar_error_on_the_sync_panel(seeded):
    """The hangar marker is assetsync:corp:<id>; an old 403 on it used to outlive the switch."""
    from app.models import Corporation, SyncState
    from app.services import sync_info
    from app.services.corps import forget_untracked, set_tracked
    err = '403: {"error":"Character does not have required role(s)"}'
    seeded.add(SyncState(key=f"assetsync:corp:{CORP}", last_error=err))
    seeded.commit()
    set_tracked(seeded, seeded.get(Corporation, CORP), False)
    seeded.commit()
    assert seeded.get(SyncState, f"assetsync:corp:{CORP}") is None
    # A corp already switched off before this fix: the next asset sync sweeps the leftover
    seeded.add(SyncState(key=f"assetsync:corp:{CORP}", last_error=err))
    seeded.commit()
    assert forget_untracked(seeded) == 1
    seeded.commit()
    feed = [f for f in sync_info.feeds(seeded, "industry") if f.label == "Assets"]
    assert not feed or not feed[0].errors


def test_members_never_read_corp_data_even_with_corp_scopes(seeded, fake_esi):  # noqa: F811
    from app.models import Character, EsiToken
    from app.services.industry import sync_jobs
    t = seeded.get(EsiToken, CHARS[0])
    t.scopes += " esi-industry.read_corporation_jobs.v1"
    seeded.get(Character, CHARS[0]).link_role = "member"
    seeded.commit()
    fake = fake_esi({"/characters/*/industry/jobs": [],
                     f"/corporations/{CORP}/industry/jobs": []})
    asyncio.run(sync_jobs())
    assert not [c for c in fake.calls if c.startswith("/corporations/")]
    seeded.get(Character, CHARS[0]).link_role = "director"
    seeded.commit()
    asyncio.run(sync_jobs())
    assert [c for c in fake.calls if c.startswith("/corporations/")]


def test_member_link_downgrades_a_director_but_plain_sign_in_does_not(seeded):
    from app.esi.sso import PERSONAL_SCOPES, TokenResult
    from app.models import Character, EsiToken
    from app.web.routes.auth import save_login
    from app.esi.sso import SCOPE_PROFILES
    ch = seeded.get(Character, CHARS[0])
    ch.link_role = "director"
    seeded.get(EsiToken, CHARS[0]).scopes = " ".join(SCOPE_PROFILES["industry"])
    seeded.commit()
    narrow = TokenResult(character_id=CHARS[0], character_name="Pilot 0", access_token="n",
                         refresh_token="n-r", expires_at=NOW, scopes=list(PERSONAL_SCOPES))
    assert save_login(narrow, {"corporation_id": CORP}, None, False, "courier").kept_existing
    saved = save_login(narrow, {"corporation_id": CORP}, None, False, "personal")
    assert not saved.kept_existing
    seeded.expire_all()
    assert seeded.get(Character, CHARS[0]).link_role == "member"
    assert seeded.get(EsiToken, CHARS[0]).scope_set == set(PERSONAL_SCOPES)


def test_contracts_come_from_the_home_corp_only(seeded):
    from app.models import Corporation
    from app.services import corps
    seeded.add(Corporation(corporation_id=1, name="Earlier Row", is_tracked=True))
    seeded.commit()
    assert corps.home_corp(seeded).corporation_id == CORP


def test_first_corp_becomes_home_and_later_ones_start_off(db):
    from app.services.corps import ensure_corp
    from app.models import Corporation
    for c in db.scalars(select(Corporation)):
        db.delete(c)
    db.commit()
    first, _ = ensure_corp(db, 111, {"name": "Home"})
    second, _ = ensure_corp(db, 222, {"name": "Other"})
    assert (first.is_home, first.is_tracked) == (True, True)
    assert (second.is_home, second.is_tracked) == (False, False)


def test_characters_page_lists_corps_with_switch_and_role_toggle(client, seeded):
    from app.models import Corporation
    seeded.add(Corporation(corporation_id=98805299, name="Cherry Defence Shipyards",
                           is_tracked=False))
    seeded.commit()
    html = client.get("/characters").text
    assert 'id="corps"' in html and "Cherry Defence Shipyards" in html
    assert '<span class="pill ok small">home</span>' in html
    assert 'action="/corporations/98805299/track"' in html
    assert f'action="/characters/{CHARS[0]}/role"' in html
    r = client.post("/corporations/98805299/track", data={"csrf": _csrf(client), "on": "1"},
                    follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    assert seeded.get(Corporation, 98805299).is_tracked
    r = client.post(f"/characters/{CHARS[1]}/role", data={"csrf": _csrf(client),
                                                           "role": "director"},
                    follow_redirects=False)
    assert r.status_code == 303


def test_queue_tab_data_is_fetched_even_if_esi_said_not_modified(seeded, fake_esi):  # noqa: F811
    """An update added the queue to the Characters tabs: a cached ETag / expiry must not
    keep it empty."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import SyncState
    from app.services import charinfo
    from app.services.industry import sync_skills
    for cid in CHARS:
        seeded.add(SyncState(key=f"skillqueue:{cid}", etag='"old"',
                             expires_at=utcnow() + timedelta(hours=1)))
    seeded.commit()
    fake_esi({"/characters/*/skills": {"skills": [], "total_sp": 1000},
              "/characters/*/skillqueue": [{"skill_id": 3380, "finished_level": 5,
                                            "queue_position": 0}]})
    asyncio.run(sync_skills())
    seeded.expire_all()
    assert charinfo.get(seeded, CHARS[0])["queue"][0]["skill_id"] == 3380


def test_skills_off_characters_are_hidden_and_queue_alerts_switch(client, seeded):
    from app.models import Character
    from app.services import home
    from app.db import utcnow
    from app.models.industry import SkillQueue
    seeded.get(Character, CHARS[1]).track_skills = False
    seeded.add(SkillQueue(character_id=CHARS[0], length=2, queue_end=None, updated_at=utcnow()))
    seeded.commit()
    html = client.get("/characters?tab=queues").text
    name1 = seeded.get(Character, CHARS[1]).name
    assert "1 hidden · Skills tracking off" in html
    assert [r["state"] for r in home.skill_queues(seeded, utcnow())] == ["Paused"]
    r = client.post(f"/characters/{CHARS[0]}/queue-alerts", data={"csrf": _csrf(client), "on": "0"},
                    headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True, "on": False}
    seeded.expire_all()
    q = home.skill_queues(seeded, utcnow())
    assert q[0]["level"] == "muted"
    assert "idle</span>" not in client.get("/").text


def test_missing_optional_scopes_light_up_the_scope_count(client, seeded):
    from app.models import Character
    from app.services import characters as char_svc
    ch = seeded.get(Character, CHARS[1])
    miss = dict(char_svc.optional_missing(ch))
    assert "esi-planets.manage_planets.v1" in miss and "PI" in miss["esi-planets.manage_planets.v1"]
    html = client.get("/characters").text
    row = html[html.index(f'id="c{CHARS[1]}"'):]
    row = row[:row.index("</tr>")]
    # One amber pill, "Relink · granted/total", that opens the character card on its Scopes tab
    assert "hv-pill-front" in row and "Relink · " in row and f'data-open-card="{CHARS[1]}"' in row
    card = client.get(f"/characters/{CHARS[1]}/card").text
    assert "esi-planets.manage_planets.v1" in card


def test_remove_purges_everything_synced_for_the_character(client, seeded):
    from datetime import datetime, timezone
    from app.models import Asset, MarketOrder, PiColony, SyncState, WalletJournal
    cid = CHARS[1]
    now = datetime.now(timezone.utc)
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=cid, type_id=34, quantity=5, location_id=1, site_id=1))
    seeded.add(Asset(item_id=2, owner_type="corporation", owner_id=cid, type_id=34, quantity=5, location_id=1, site_id=1))
    seeded.add(SyncState(key=f"assets:char:{cid}"))
    seeded.add(SyncState(key=f"implants:{cid}"))
    seeded.commit()
    client.post(f"/characters/{cid}/delete", data={"csrf": _csrf(client)})
    seeded.expire_all()
    assert seeded.get(Asset, 1) is None and seeded.get(Asset, 2) is not None
    assert not seeded.query(SyncState).filter(SyncState.key.in_([f"assets:char:{cid}", f"implants:{cid}"])).count()
    assert not seeded.query(MarketOrder).filter_by(owner_id=cid).count()
    assert not seeded.query(PiColony).filter_by(character_id=cid).count()
    assert not seeded.query(WalletJournal).filter_by(owner_id=cid).count()


def test_implant_grade_ranks_sets_and_flags_one_missing():
    from app.services.charinfo import implant_grade
    def labs(**b):
        return [{"attr": a, "bonus": v, "kind": "attribute"} for a, v in b.items()]
    five = implant_grade(labs(Per=5, Mem=5, Wil=5, Int=5, Cha=5), 5)
    four_of_four = implant_grade(labs(Per=4, Mem=4, Wil=4, Int=4), 6)
    three_fives = implant_grade(labs(Per=5, Mem=5, Wil=5), 3)
    full_four = implant_grade(labs(Per=4, Mem=4, Wil=4, Int=4, Cha=4), 5)
    plus3 = implant_grade(labs(Per=3), 1)
    none = implant_grade([], 0)
    order = sorted([plus3, full_four, none, three_fives, five, four_of_four], key=lambda r: -r["sort_key"])
    assert order == [five, three_fives, full_four, four_of_four, plus3, none]
    assert four_of_four["missing_one"] == {"grade": 4, "attr": "Cha", "slot": 5, "name": "Social Adaptation Chip"}
    assert five["missing_one"] is None and full_four["missing_one"] is None and three_fives["missing_one"] is None
    # Four +5s with a +3 in the fifth slot: still a +5 set short one.
    assert implant_grade(labs(Per=5, Mem=5, Wil=5, Int=5, Cha=3), 5)["missing_one"]["attr"] == "Cha"


def test_implant_hover_says_slot_and_effect():
    from app.services.charinfo import implant_label
    lab = implant_label("Zainou 'Beancounter' Industry BX-804")
    assert lab["tip"] == "Zainou 'Beancounter' Industry BX-804\nSlot 8 · manufacturing time -4%"
    assert implant_label("Eifyr and Co. 'Alchemist' Biology BY-810")["tip"].endswith("Slot 8 · booster duration +10%")
    assert implant_label("Eifyr and Co. 'Alchemist' Neurotoxin Recovery NR-1005")["tip"].endswith("Slot 10 · booster handling")
    assert implant_label("High-grade Amulet Alpha")["kind"] == "set"          # sets get a symbol and their own tip


def test_alpha_badge_replaces_the_alpha_limited_column(client, seeded):
    from app.models import Character, CharacterSkill
    cid = seeded.query(Character).first().character_id
    seeded.add(CharacterSkill(character_id=cid, skill_id=3300, trained_level=5, active_level=3))
    seeded.commit()
    page = client.get("/characters?tab=skills").text
    assert "Alpha-limited" not in page and ">alpha<" in page


def test_clone_jump_is_a_badge_green_when_available_red_struck_when_not(client, seeded):
    import json
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Character, Setting
    from app.services.charinfo import _key
    ch = seeded.query(Character).first()
    ch.token.scopes += " esi-clones.read_implants.v1 esi-clones.read_clones.v1"
    def put(hours):
        row = seeded.get(Setting, _key(ch.character_id)) or Setting(key=_key(ch.character_id), value="{}")
        row.value = json.dumps({"implants": [], "clones": {"home_location": {"location_id": 1},
                                "last_clone_jump_date": (utcnow() - timedelta(hours=hours)).isoformat(), "jump_clones": []}})
        seeded.add(row)
        seeded.commit()
    put(48)
    page = client.get("/characters?tab=implants").text
    assert "Jump Clone Available" in page and "can jump" not in page and "Available</s>" not in page
    put(1)
    page = client.get("/characters?tab=implants").text
    assert "Jump Clone Not Available · next jump" in page and "pill bad small jump-badge jump-ico" in page and "wb-tip" not in page


def test_recent_notifications_live_on_the_notifications_page_with_readable_details(client, seeded):
    from app.models import Notification
    seeded.add(Notification(ref="r1", kind="inbox_contract", status="sent", sent_at=NOW,
                            title="📥 New contract in your Contracts inbox",
                            body="**From:** Pilot <b>X</b>\n**Offers:** 3× Tritanium",
                            url="https://host.example/contracts?view=inbox"))
    seeded.commit()
    page = client.get("/settings/notifications").text
    assert "Recent notifications" in page and page.index("Recent notifications") > page.index('id="notify-form"')
    assert "<strong>From:</strong> Pilot &lt;b&gt;X&lt;/b&gt;<br>" in page and "3× Tritanium" in page
    assert 'href="/contracts?view=inbox"' in page and '<details class="ore-drawer ore-panel nt-recent">' in page
    assert "Recent notifications" not in client.get("/system").text


def test_tracking_switch_can_be_flipped_in_place_without_a_redirect(client, seeded):
    from app.models import Character
    csrf = _csrf(client)
    cid = CHARS[0]
    assert 'class="trk-form"' in client.get("/characters").text
    r = client.post(f"/characters/{cid}/track", data={"csrf": csrf, "what": "skills", "on": "0"},
                    headers={"X-Requested-With": "fetch"}, follow_redirects=False)
    assert r.status_code == 200 and r.json() == {"ok": True}
    seeded.expire_all()
    assert seeded.get(Character, cid).track_skills is False


def test_scopes_other_pages_added_show_on_the_characters_page(seeded):
    from app.esi.sso import FAT_OK_KEY, FATIGUE_SCOPE
    from app.models import Character, JumpPilot, Setting
    from app.services import characters as cs
    ch = seeded.scalars(__import__("sqlalchemy").select(Character)).first()
    seeded.add(JumpPilot(character_id=ch.character_id))
    seeded.merge(Setting(key=FAT_OK_KEY, value="1"))
    ch.token.scopes = ch.token.scopes + " " + FATIGUE_SCOPE + " esi-search.search_structures.v1"
    seeded.commit()
    ss = cs.scope_summary(ch)
    assert (FATIGUE_SCOPE, cs.SCOPE_FEATURES[FATIGUE_SCOPE]) in ss["granted"]          # a JF pilot's fatigue counts
    assert ("esi-search.search_structures.v1", "Granted on another page") in ss["extra"]


def test_relink_asks_for_the_missing_scopes(client, monkeypatch):
    """The Characters page's Re-link link names the missing scopes; the login asks for them."""
    from urllib.parse import parse_qs, urlparse

    from app.web.routes import auth
    monkeypatch.setattr(auth, "get_settings",
                        lambda: type("S", (), {"missing_required": lambda self: []})())
    sc = "esi-contracts.read_character_contracts.v1"
    loc = client.get(f"/auth/login?profile=personal&add={sc},esi-bogus.v1",
                     follow_redirects=False).headers["location"]
    got = set(parse_qs(urlparse(loc).query)["scope"][0].split())
    assert sc in got and "esi-bogus.v1" not in got


def test_system_page_and_version_json_use_the_cached_answer(client, monkeypatch):
    from app.services import version

    async def boom(force=False):
        raise AssertionError("waited on GitHub")
    monkeypatch.setattr(version, "check", boom)
    monkeypatch.setattr(version, "refresh_soon", lambda: None)
    page = client.get("/system").text
    assert 'class="sys-tiles"' in page and "Builds · roll back" in page and "Configuration" in page
    d = client.get("/system/version.json").json()
    assert set(d) >= {"update_available", "text", "can_update", "current"}


def test_system_tiles_refresh_on_their_own_without_using_up_a_message(client, monkeypatch):
    from app.discord_bot import bot
    from app.services import version
    monkeypatch.setattr(version, "refresh_soon", lambda: None)
    page = client.get("/system").text
    assert 'id="ver-card"' in page and "/system/tiles" in page and "location.reload" not in page
    monkeypatch.setattr(type(bot), "configured", property(lambda self: True), raising=False)
    monkeypatch.setattr(bot, "is_ready_for_dm", lambda: True)
    tiles = client.get("/system/tiles")
    assert tiles.status_code == 200 and "connected" in tiles.text and "<html" not in tiles.text
    assert tiles.headers["cache-control"] == "no-store"


def test_sync_errors_are_spelled_out_in_the_sync_card(client, seeded):
    from app.models import SyncState
    seeded.add(SyncState(key="assetsync:char:1", last_error="403: {\"error\": \"Character does not have required role(s)\"}"))
    seeded.commit()
    page = client.get("/industry/assets").text
    card = page.split('class="tip-body tip-text tip-left sync-tip"')[1]
    assert "required role" in card and "1 error" in card and "pill warn small" in card


def test_every_hover_on_characters_floats_above_the_page(client, seeded):
    """The main/admin/alpha/+5/jump badges use the floating hover (data-tip, drawn on top of
    everything by tips.js), never an in-place tip that a table or card can cover."""
    from pathlib import Path
    html = client.get("/characters").text
    assert "wb-tip" not in html and 'data-tip="Your main: the character this app treats as you">main</span>' in html
    assert "/static/tips.js" in html
    css, js = Path("app/web/static/css/hover-card.css").read_text(), Path("app/web/static/tips.js").read_text()
    assert ".ftip.ftip-card {" in css and "label.classList.add('ftip-card')" in js          # the card look on every hover, every page
    assert ".ftip.ftip-card" not in Path("app/web/static/css/cherry-ore.css").read_text()          # one rule, not two


def test_corporations_show_counts_with_names_in_a_hover_card(client):
    html = client.get("/characters").text
    corps = html[html.index('id="corps"'):html.index("</table>", html.index('id="corps"'))]
    assert 'class="corp-count"' in corps and "Member" in corps and 'class="tip-head"' in corps
    assert ", Pilot" not in corps                                    # no comma list of names


def test_right_click_targets_post_to_the_existing_routes(client):
    html = client.get("/characters").text
    assert "'/characters/' + id + '/main'" in html and "'/characters/' + id + '/sync'" in html
    # the current poller isn't offered "Make poller" again
    row = html[html.index(f'id="c{CHARS[0]}"'):]
    assert 'data-can-poll' not in row[:row.index(">")]


def test_add_characters_is_one_card_with_a_role_choice_and_the_eve_banner(client):
    page = client.get("/characters").text
    card = page[page.index('id="add-choices"'):page.index("</form>", page.index('id="add-choices"'))]
    assert card.count('type="radio" name="profile"') == 2 and 'value="personal" checked' in card
    assert "Reads only the character's own data, personal hangars, jobs." in card
    assert 'Grants all the <span class="pill ok">Member</span> roles, plus corporation contracts' in card
    assert "Requires in-game Director roles." in card
    assert 'data-profile="industry" disabled hidden' in card                 # only the chosen role's scopes are sent
    assert 'src="/static/eve-login.png"' in card and "Continue to EVE login" not in page
    assert "Any corp, no roles needed" not in page
