"""The "game" scopes: asked for only on request, a mining ledger for every character, the
game's own notifications in Home's list (never Discord), and two buttons into the client."""
import asyncio
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.db import utcnow
from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_db_locking import CHARS

ORE, MOON_ORE, SYSTEM = 1230, 45490, 30004759      # public game type and system ids


def _grant(db, cid, *scopes):
    from app.models import EsiToken
    t = db.get(EsiToken, cid)
    t.scopes = " ".join(sorted(t.scope_set | set(scopes)))
    t.is_valid = True
    db.commit()


def test_the_game_scopes_are_only_asked_for_on_request_or_once_one_sign_in_granted_them(client, seeded, monkeypatch):
    """A scope that is not ticked on the EVE developer app makes every sign-in fail, so the
    four are never in a link by default: only when the Add characters box is ticked, and on
    every Member or Director+ link once a sign-in has come back with them."""
    from app.esi import sso
    from app.models import Character, Setting
    from app.services import characters as char_svc
    from app.web.routes import auth
    monkeypatch.setattr(auth, "get_settings", lambda: type("S", (), {"missing_required": lambda self: []})())

    def asked(url):
        loc = client.get(url, follow_redirects=False).headers["location"]
        return set(parse_qs(urlparse(loc).query)["scope"][0].split())
    game = set(sso.GAME_SCOPES)
    assert len(game) == 4 and not game & set(sso.full_scopes("industry"))
    assert not game & asked("/auth/login?profile=personal") and not game & asked("/auth/login?profile=industry")
    assert game <= asked("/auth/login?profile=personal&game=1") and game <= asked("/auth/login?profile=industry&game=1")
    assert not game & asked("/auth/login?profile=courier&game=1")            # the contract poller never needs them
    page = client.get("/characters").text
    assert 'name="game" value="1" >' in page and "In-game buttons, notifications and mining" in page
    ch = seeded.get(Character, CHARS[0])
    assert not game & set(char_svc.wanted_scopes(ch))

    # A sign-in comes back with all four: from now on every link asks, and every character can add them.
    tok = sso.TokenResult(character_id=CHARS[0], character_name="Pilot 0", access_token="a", refresh_token="r",
                          expires_at=utcnow() + timedelta(minutes=20), scopes=sso.full_scopes("personal") + sso.GAME_SCOPES)
    auth.save_login(tok, {"corporation_id": ch.corporation_id}, {"name": "Corp", "ticker": "C"}, False, "personal")
    seeded.expire_all()
    assert seeded.get(Setting, sso.GAME_OK_KEY) is not None
    assert game <= asked("/auth/login?profile=personal")
    assert game <= set(char_svc.wanted_scopes(seeded.get(Character, CHARS[0])))
    assert 'name="game" value="1" checked>' in client.get("/characters").text
    other = seeded.get(Character, CHARS[1])
    missing = {sc for sc, _why in char_svc.scope_summary(other)["missing"]}
    assert game <= missing and all(char_svc.SCOPE_FEATURES[sc] for sc in game)


def test_the_mining_ledger_is_kept_for_every_character_and_valued_at_jita(client, seeded, monkeypatch):
    """What each character mined, by day, ore and system. A day's figure is replaced by its
    newer one; days the game has dropped stay. Shown with Wallet, not tied to any build."""
    from app.models import MapSystem, MarketPrice, MiningEntry
    from app.models.manufacturing import SdeType
    from app.services import game_feeds
    seeded.merge(MapSystem(system_id=SYSTEM, name="C-N4OD", constellation_id=1, region_id=1, region_name="Fountain",
                           security=-0.4, x=0, y=0, z=0, sx=0, sy=0))
    seeded.merge(SdeType(type_id=ORE, name="Veldspar", group_id=462, volume=0.1, published=True))
    seeded.merge(SdeType(type_id=MOON_ORE, name="Zeolites", group_id=1884, volume=10.0, published=True))
    seeded.merge(MarketPrice(type_id=ORE, jita_sell=20.0, jita_buy=18.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    empty = client.get("/wallet/mining").text
    assert "No character shares its mining ledger yet" in empty and 'href="/characters"' in empty
    assert 'href="/wallet/mining">Mining</a>' in client.get("/wallet").text

    today, old = utcnow().strftime("%Y-%m-%d"), (utcnow() - timedelta(days=40)).strftime("%Y-%m-%d")
    for cid in CHARS[:2]:                                   # a main and an alt: every character that shares
        _grant(seeded, cid, game_feeds.SCOPE_MINING)
    feed = {CHARS[0]: [{"date": today, "solar_system_id": SYSTEM, "type_id": ORE, "quantity": 1000},
                       {"date": today, "solar_system_id": SYSTEM, "type_id": MOON_ORE, "quantity": 50}],
            CHARS[1]: [{"date": today, "solar_system_id": SYSTEM, "type_id": ORE, "quantity": 400}]}
    asked: list[str] = []

    async def token(db, cid):
        return "t"

    async def paged(db, key, path, token=None, **kw):
        asked.append(path)
        return type("R", (), {"not_modified": False, "data": feed[int(path.split("/")[2])]})()
    monkeypatch.setattr(game_feeds.esi, "access_token", token)
    monkeypatch.setattr(game_feeds.esi, "get_cached_paged", paged)
    seeded.add(MiningEntry(character_id=CHARS[0], day=old, solar_system_id=SYSTEM, type_id=ORE, quantity=7000))
    seeded.commit()
    asyncio.run(game_feeds.sync_mining())
    assert sorted(asked) == sorted(f"/characters/{c}/mining" for c in CHARS[:2])
    feed[CHARS[0]][0]["quantity"] = 1500                    # the day went on: the same line, grown
    asyncio.run(game_feeds.sync_mining())
    seeded.expire_all()
    rows = {(m.character_id, m.day, m.type_id): m.quantity for m in seeded.scalars(select(MiningEntry))}
    assert rows == {(CHARS[0], today, ORE): 1500, (CHARS[0], today, MOON_ORE): 50, (CHARS[1], today, ORE): 400,
                    (CHARS[0], old, ORE): 7000}             # the old day is kept, the game no longer lists it

    v = game_feeds.mining_view(seeded, 30)
    assert v["total"]["units"] == 1950 and v["total"]["isk"] == pytest.approx(1900 * 20.0)
    assert v["total"]["m3"] == pytest.approx(1900 * 0.1 + 50 * 10.0) and v["days_mined"] == 1
    assert [c["units"] for c in v["chars"]] == [1550, 400] and v["unpriced"] == ["Zeolites"] and v["sharing"] == 2
    assert game_feeds.mining_view(seeded, 0)["total"]["units"] == 8950
    assert game_feeds.mining_view(seeded, 30, CHARS[1])["total"]["units"] == 400
    page = client.get("/wallet/mining").text
    assert "Veldspar" in page and "C-N4OD" in page and "1 with no price" in page and "By character" in page
    assert 'href="/wallet/mining" class="nav-item' not in page and 'href="/wallet" class="nav-item active"' in page


def test_the_games_notifications_show_in_needs_you_and_never_go_to_discord(client, seeded, monkeypatch):
    """A structure low on fuel or under attack and a moon extraction become rows of Home's
    list, each kept once however many characters were told, until you mark it seen."""
    from app.models import GameNotification, MapSystem, Notification
    from app.services import game_feeds, needs_you
    seeded.merge(MapSystem(system_id=SYSTEM, name="C-N4OD", constellation_id=1, region_id=1, region_name="Fountain",
                           security=-0.4, x=0, y=0, z=0, sx=0, sy=0))
    seeded.commit()
    now = utcnow()
    body = f"solarsystemID: {SYSTEM}\nstructureID: 1035000000001\nstructureTypeID: 35835\nlistOfTypesAndQty:\n- - 120\n  - 4247\n"
    assert game_feeds.parse_text(body) == {"solarsystemID": SYSTEM, "structureID": 1035000000001, "structureTypeID": 35835}
    notes = [{"notification_id": 9001, "type": "StructureFuelAlert", "timestamp": (now - timedelta(hours=2)).isoformat(), "text": body},
             {"notification_id": 9002, "type": "MoonminingExtractionFinished", "timestamp": (now - timedelta(minutes=5)).isoformat(),
              "text": f"solarSystemID: {SYSTEM}\nmoonID: 40300001\n"},
             {"notification_id": 9003, "type": "CorpAppNewMsg", "timestamp": now.isoformat(), "text": ""},          # not watched
             {"notification_id": 9004, "type": "StructureUnderAttack", "timestamp": (now - timedelta(days=20)).isoformat(), "text": body}]
    assert game_feeds.store_notifications(seeded, CHARS[0], notes) == 2
    assert game_feeds.store_notifications(seeded, CHARS[1], notes) == 0      # the same notification, told to an alt
    seeded.commit()
    assert {n.notification_id for n in seeded.scalars(select(GameNotification))} == {9001, 9002}
    rows = game_feeds.open_rows(seeded, now)
    assert [(r["kind"], r["text"]) for r in rows] == [("Moon", "Moon chunk ready to fracture · C-N4OD · 5m ago"),
                                                      ("Fuel", "Structure low on fuel · C-N4OD · 2h ago")]
    needs_you.forget()
    page = client.get("/").text
    needs = page.split('id="needs"')[1].split("</section>")[0]
    assert "Structure low on fuel · C-N4OD" in needs and 'action="/game/notifications/9001/seen"' in needs and ">Seen</button>" in needs
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    r = client.post("/game/notifications/9001/seen", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/#needs"
    needs = client.get("/").text.split('id="needs"')[1].split("</section>")[0]
    assert "Structure low on fuel" not in needs and "Moon chunk ready to fracture" in needs
    assert client.post("/game/notifications/555/seen", data={"csrf": csrf}).status_code == 404
    assert seeded.scalars(select(Notification)).all() == []                  # nothing was queued for Discord


def test_the_in_game_buttons_reach_the_right_client_and_stay_hidden_until_granted(client, seeded, monkeypatch):
    """Set destination goes to a haul's own pilot when that pilot granted it, else to the
    character you are signed in as. Open in market goes to you. Neither is drawn before a
    character has the scope."""
    from app.models import Character
    from app.services import game_feeds
    from app.web import templating
    page = client.get("/").text
    csrf = page.split('name="csrf" value="')[1].split('"')[0] if 'name="csrf"' in page else client.get("/characters").text.split('name="csrf" value="')[1].split('"')[0]
    assert templating._ingame() == {"waypoint": False, "window": False} and "ingame.js" not in page
    r = client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM)})
    assert r.status_code == 409 and r.json()["ok"] is False                  # nobody granted it

    sent: list[tuple] = []

    async def token(db, cid):
        return f"tok-{cid}"

    async def send(method, path, token=None, params=None, **kw):
        sent.append((method, path, token, params))
        return type("Resp", (), {"status_code": 204, "text": ""})()
    monkeypatch.setattr(game_feeds.esi, "access_token", token)
    monkeypatch.setattr(game_feeds.esi, "_send", send)
    _grant(seeded, CHARS[0], game_feeds.SCOPE_WAYPOINT, game_feeds.SCOPE_WINDOW)
    _grant(seeded, CHARS[1], game_feeds.SCOPE_WAYPOINT)
    templating.forget_ingame()
    names = {c: seeded.get(Character, c).name for c in CHARS[:2]}
    assert "ingame.js" in client.get("/").text

    r = client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM), "pilots": f"Nobody|{names[CHARS[1]]}"})
    assert r.json() == {"ok": True, "to": names[CHARS[1]]}                    # the haul's own pilot
    assert sent[-1] == ("POST", "/ui/autopilot/waypoint/", f"tok-{CHARS[1]}",
                        {"add_to_beginning": "false", "clear_other_waypoints": "true", "destination_id": SYSTEM})
    r = client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM)})
    assert r.json()["to"] == names[CHARS[0]]                                  # no pilot named: you
    r = client.post("/game/market", data={"csrf": csrf, "type_id": "34"})
    assert r.json() == {"ok": True, "to": names[CHARS[0]]}                    # only you can open windows
    assert sent[-1] == ("POST", "/ui/openwindow/marketdetails/", f"tok-{CHARS[0]}", {"type_id": 34})
    assert client.post("/game/market", data={"csrf": csrf, "type_id": "x"}).status_code == 400
    assert client.post("/game/waypoint", data={"csrf": csrf, "system": "Nowhere"}).status_code == 400

    async def refused(method, path, token=None, params=None, **kw):
        return type("Resp", (), {"status_code": 403, "text": "Character is not online"})()
    monkeypatch.setattr(game_feeds.esi, "_send", refused)
    r = client.post("/game/market", data={"csrf": csrf, "type_id": "34"})
    assert r.status_code == 502 and r.json()["ok"] is False and r.json()["error"] == "The game did not take it"


def test_set_destination_goes_to_the_client_that_is_running(client, seeded, monkeypatch):
    """With several characters able to take it, the destination goes to the one whose client
    is running; with two running, a haul's own pilot first, else the one logged in last. With
    none running it goes as before. The map's right-click menu offers it once it is granted."""
    from app.models import Character
    from app.services import game_feeds
    from app.web import templating
    csrf = client.get("/characters").text.split('name="csrf" value="')[1].split('"')[0]
    assert 'data-act="dest"' not in client.get("/hauling-v2").text
    a, b = CHARS[:2]
    for cid in (a, b):
        _grant(seeded, cid, game_feeds.SCOPE_WAYPOINT, game_feeds.SCOPE_ONLINE)
    templating.forget_ingame()
    names = {x: seeded.get(Character, x).name for x in (a, b)}
    state = {a: {"online": False, "last_login": "2026-12-27T01:00:00Z", "last_logout": "2026-12-27T02:00:00Z"},
             b: {"online": True, "last_login": "2026-12-27T20:00:00Z", "last_logout": "2026-12-26T02:00:00Z"}}
    asked: list[str] = []

    async def token(db, cid):
        return f"tok-{cid}"

    async def get(path, token=None, **kw):
        asked.append(path)
        return state[int(path.split("/")[2])]

    async def send(method, path, token=None, params=None, **kw):
        return type("Resp", (), {"status_code": 204, "text": ""})()
    monkeypatch.setattr(game_feeds.esi, "access_token", token)
    monkeypatch.setattr(game_feeds.esi, "get", get)
    monkeypatch.setattr(game_feeds.esi, "_send", send)

    def to(**more):
        game_feeds.forget_online()
        return client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM), **more}).json()["to"]
    assert to() == names[b] and to(pilots=names[a]) == names[b]       # the only client running, whoever is named
    # one character picked from the map's menu: that client and no other, running or not
    assert [x["name"] for x in client.get("/game/pilots").json()["pilots"]] == sorted(names.values())
    assert to(to=str(a)) == names[a]
    assert client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM), "to": "999"}).status_code == 409
    js = open("app/web/static/hauling-v2.js").read()
    assert "ig-dest-recent" in js and "/game/pilots" in js and "Other character" in js
    asked.clear()
    assert to() == names[b] and len(asked) == 2
    client.post("/game/waypoint", data={"csrf": csrf, "destination_id": str(SYSTEM)})
    assert len(asked) == 2                                            # asked again within the minute: nothing new
    state[a]["online"], state[a]["last_login"] = True, "2026-12-27T21:00:00Z"
    assert to() == names[a]                                           # two running: logged in last
    assert to(pilots=names[b]) == names[b]                            # ...unless the haul names one of them
    for x in state.values():
        x["online"] = False
    assert to(pilots=names[b]) == names[b]                            # none running: the haul's pilot

    async def down(path, token=None, **kw):
        raise game_feeds.esi.EsiError(503, "down")
    monkeypatch.setattr(game_feeds.esi, "get", down)
    assert to() in names.values()                                     # the game cannot say: still sent, as before
    monkeypatch.setattr(game_feeds.esi, "get", get)
    page = client.get("/hauling-v2").text
    assert 'data-act="dest"' in page and "Set destination" in page.split('class="hv-menu"')[1].split("</div>")[0]
