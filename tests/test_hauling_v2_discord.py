"""Hauling v2 phase 6: /freight and /freight_bulk on the new engine (who may ask, what
they are told), /link and the public link page."""
import pytest

from app.config import get_settings
from app.services.hauling_v2 import customers, discord_quotes as dq, linking, pricing, quoting
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture: the test world)

T = {"csrf": "t"}

M = 1_000_000
OWNER, MEMBER, STRANGER, RIVAL = 1, 2, 3, 4


def _linked(db, discord_id, character_id, corp_id=5001, alliance_id=99000001, name="Member"):
    return linking.store(db, discord_id, f"{name}#0", character_id, name, corp_id, alliance_id)


@pytest.fixture()
def served(center):  # noqa: F811
    db, _job = center
    from app.services import jump
    jump._set_json(db, customers.ALLIANCES_KEY, [99000001])
    _linked(db, MEMBER, 9001)
    db.commit()
    return db


def _ask(db, who, **kw):
    base = dict(discord_user_id=who, discord_name=f"user{who}", is_owner=who == OWNER, public=True, link_ready=True,
                kind="courier", pickup="A", destination="C-N4OD", volume="100k", collateral="1b")
    return dq.answer(db, **{**base, **kw})


# ------------------------------------------------------------------ who may ask

def test_only_the_owner_and_linked_alliance_members_are_quoted(served):
    db = served
    assert _ask(db, OWNER).outcome == dq.QUOTE and _ask(db, MEMBER).outcome == dq.QUOTE
    cold = _ask(db, STRANGER)
    assert cold.outcome == dq.UNLINKED and "/login" in cold.text and not cold.public
    assert "isn't set up" in _ask(db, STRANGER, link_ready=False).text
    assert _ask(db, MEMBER, public=False).outcome == dq.CLOSED               # quotes not opened to others
    assert _ask(db, OWNER, public=False).outcome == dq.QUOTE
    _linked(db, STRANGER, 9002, corp_id=5002, alliance_id=99000002, name="Outsider")
    assert _ask(db, STRANGER).outcome == dq.OUTSIDE
    group = customers.create_group(db, trusted=True)                         # an outsider you chose to serve
    customers.link(db, group, "character", 9002, "Outsider")
    assert _ask(db, STRANGER).outcome == dq.QUOTE


def test_a_blocked_person_gets_their_message_instead_of_a_quote(served):
    db = served
    customers.set_discord_block(db, RIVAL, True, "Try my service instead.", "rival")
    got = _ask(db, RIVAL)
    assert (got.outcome, got.text, got.quote) == (dq.BLOCKED, "Try my service instead.", None)
    _linked(db, RIVAL, 9001)                                                 # linking doesn't lift a block
    assert _ask(db, RIVAL).outcome == dq.BLOCKED
    group = customers.create_group(db, name="Regular")                       # a block on the customer covers its members
    customers.link(db, group, "character", 9001, "Regular")
    customers.set_group_block(db, group, True, None)
    assert _ask(db, MEMBER).text == customers.default_block_message(db)
    assert dq.may_ask(db, MEMBER, is_owner=False, public=True, link_ready=True).outcome == dq.BLOCKED


# ------------------------------------------------------------------ what they are told

def test_a_pickup_or_drop_in_a_jammed_or_incursion_system_gets_a_reply_not_a_quote(served):
    db = served
    from app.services import jump
    ok = _ask(db, MEMBER, record=False)
    assert ok.outcome == dq.QUOTE
    jump.set_jammed(db, 2, "jammer")                                           # A, the pickup
    got = _ask(db, MEMBER)
    assert got.outcome == dq.JAMMED and not got.public and "A" in got.text and "cyno jammer" in got.text
    assert "{" not in got.text
    assert _ask(db, MEMBER, kind="bulk").outcome == dq.JAMMED
    jump.set_jammed(db, 2, None)
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {"4": "Established"}, "at": "2026-12-07T00:00:00+00:00"})
    db.flush()
    drop = _ask(db, MEMBER)                                                    # C-N4OD, the drop
    assert drop.outcome == dq.JAMMED and "C-N4OD" in drop.text and "incursion" in drop.text
    customers_reply = {"jammed": "Nope: {system} ({why})."}
    jump._set_json(db, customers.REPLIES_KEY, customers_reply)
    assert _ask(db, MEMBER).text == "Nope: C-N4OD (incursion (Established))."
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {}, "at": "2026-12-07T00:00:00+00:00"})
    assert _ask(db, MEMBER, record=False).outcome == dq.QUOTE


def test_janice_links_and_codes_are_told_apart_from_volumes_and_items():
    from app.services.hauling_v2 import janice
    assert janice.code_of("https://janice.e-351.com/a/AbC123x") == "AbC123x"
    assert janice.code_of("see janice.e-351.com/a/Zz90abQ please") == "Zz90abQ"
    assert janice.code_of("AbC123x") == "AbC123x"
    for not_one in ("340k", "1.2m", "340000", "Tritanium 1000", "", "Tritanium"):
        assert janice.code_of(not_one) is None or not_one == "Tritanium"       # a lone word is only a code to Janice, which will say no


def test_a_janice_appraisal_is_read_from_its_totals_or_its_lines():
    from app.services.hauling_v2 import janice
    full = {"code": "AbC123x", "totalPackagedVolume": 1200.5, "immediatePrices": {"totalSellPrice": 5e6}, "items": [{}, {}]}
    assert janice.read(full) == {"m3": 1200.5, "value": 5e6, "lines": 2, "code": "AbC123x"}
    lines = {"items": [{"amount": 10, "itemType": {"volume": 5.0, "packagedVolume": 2.0}, "immediatePrices": {"sellPrice": 100.0}},
                       {"amount": 2, "totalVolume": 8.0, "immediatePrices": {"totalSellPrice": 50.0}}]}
    got = janice.read(lines)
    assert got["m3"] == 28.0 and got["value"] == 1050.0 and got["lines"] == 2
    with pytest.raises(janice.JaniceError):
        janice.read({"items": []})


def test_a_bulk_quote_takes_a_janice_link_and_nothing_else_and_says_what_it_tallied(served, monkeypatch):
    db = served
    from app.services.hauling_v2 import janice
    plain = _ask(db, MEMBER, kind="bulk", volume="300k", record=False)
    calls = []
    monkeypatch.setattr(janice, "tally", lambda code, key="": calls.append(code) or {"m3": 300_000.0, "value": 2.5e9, "lines": 14, "code": code})
    got = _ask(db, MEMBER, kind="bulk", volume="", items="https://janice.e-351.com/a/AbC123x", record=False)
    assert calls == ["AbC123x"] and got.outcome == dq.QUOTE and got.quote.price == plain.quote.price and got.m3 == 300_000
    assert dict(got.lines)["Items"] == "14 lines · 2,500,000,000 ISK Jita sell"
    assert _ask(db, MEMBER, kind="bulk", volume="https://janice.e-351.com/a/AbC123x", record=False).outcome == dq.QUOTE   # a link in the volume box works too
    assert "Items" not in dict(plain.lines)
    monkeypatch.setattr(janice, "tally", lambda code, key="": (_ for _ in ()).throw(janice.JaniceError("Janice didn't answer")))
    bad = _ask(db, MEMBER, kind="bulk", volume="", items="AbC123x", record=False)
    assert bad.outcome == dq.ERROR and "Janice didn't answer" in bad.text and "Janice appraisal link" in bad.text
    assert _ask(db, MEMBER, kind="bulk", volume="", record=False).outcome == dq.ERROR     # nothing given
    # pasted item lines are no longer taken: a list has to be a Janice appraisal
    typed = _ask(db, MEMBER, kind="bulk", volume="", items="Tritanium 5000\nPyerite 200", record=False)
    assert typed.outcome == dq.ERROR and "isn't a Janice link" in typed.text and "Paste the items" not in typed.text


def test_the_janice_key_saved_on_the_system_page_is_the_one_the_bot_uses(served, monkeypatch):
    from app.config import get_settings
    from app.services import prices
    from app.services.hauling_v2 import janice
    assert not get_settings().janice_api_key
    got = _ask(served, MEMBER, kind="bulk", volume="", items="https://janice.e-351.com/a/AbC123x", record=False)
    assert got.outcome == dq.ERROR and "no Janice key" in got.text and "Janice appraisal link" in got.text
    prices.set_janice_key(served, "from-the-system-page")
    served.flush()
    sent = {}

    class Reply:
        status_code = 200

        def json(self):
            return {"totalPackagedVolume": 300_000, "immediatePrices": {"totalSellPrice": 1e9}, "items": [{}], "code": "AbC123x"}

    monkeypatch.setattr(janice.httpx, "get", lambda url, headers, **kw: sent.update(headers) or Reply())
    ok = _ask(served, MEMBER, kind="bulk", volume="", items="https://janice.e-351.com/a/AbC123x", record=False)
    assert ok.outcome == dq.QUOTE and sent["X-ApiKey"] == "from-the-system-page"


def test_quotes_can_be_kept_to_the_hub_price_corps(served):
    """Setup > Served > Quotes for: Hub-price corps. An alliance member outside those corps
    gets the 'corps' reply; a hub-price corp's member, a Trusted customer and the owner are quoted."""
    db = served
    from app.services import jump
    from app.services.hauling_v2 import setup
    setup.save_served(db, {"alliances": "99000001", "cherry": "5002", "scope": "corps"})
    assert customers.corps_only(db) and setup.lists(db)["corps_only"]
    out = _ask(db, MEMBER)
    assert out.outcome == dq.OUTSIDE and out.text == customers.reply(db, "corps") and not out.public
    _linked(db, STRANGER, 9002, corp_id=5002, name="Cherry")
    assert _ask(db, STRANGER).outcome == dq.QUOTE and _ask(db, OWNER).outcome == dq.QUOTE
    group = customers.create_group(db, name="Friend")
    group.trusted = True
    customers.link(db, group, "character", 9001, "Member")
    db.flush()
    assert _ask(db, MEMBER).outcome == dq.QUOTE
    setup.save_served(db, {"alliances": "99000001", "cherry": "5002"})          # the form without the choice: back to alliance
    assert not customers.corps_only(db)
    jump._set_json(db, customers.CHERRY_KEY, None)


def test_a_quote_is_shown_only_to_the_person_who_asked(served, monkeypatch):
    """/freight answers privately (ephemeral): nobody else in the channel sees the route,
    the volume or the collateral."""
    import asyncio
    from contextlib import contextmanager
    import app.discord_bot as bot_mod
    from app.services import jump as jsvc
    db = served

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(bot_mod, "session_scope", scope)
    monkeypatch.setattr(get_settings(), "discord_freight_public", True)
    monkeypatch.setattr(linking, "ready", lambda: True)

    async def no_incursions(_minutes):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_incursions)
    seen = []

    class Part:
        def __init__(self, name):
            self.name = name

        async def defer(self, **kw):
            seen.append(("defer", kw))

        async def send(self, *a, **kw):
            seen.append(("send", kw))
        send_message = send

    class Ask:
        user = type("U", (), {"id": MEMBER, "__str__": lambda self: "member"})()
        response, followup = Part("response"), Part("followup")

    cmd = bot_mod.bot.tree.get_command("freight")
    asyncio.run(cmd.callback(Ask(), "A", "C-N4OD", "100k", "1b"))
    assert seen[0] == ("defer", {"thinking": True, "ephemeral": True})
    sends = [kw for what, kw in seen if what == "send"]
    assert len(sends) == 1 and "embed" in sends[0] and all(kw.get("ephemeral") is True for kw in sends)


def test_logging_in_renames_and_sorts_the_member_in_the_customer_server(monkeypatch):
    """With DISCORD_GUILD_ID set: nickname = the character, the Pilot role, and the Cherry role
    by corporation. Discord saying no (the owner, not a member) is skipped, never raised."""
    import asyncio
    import discord
    from app.services.hauling_v2 import discord_sync
    s = get_settings()
    calls = []

    class Http:
        async def edit_member(self, guild, user, *, reason=None, **fields):
            calls.append(("nick", guild, user, fields["nick"]))

        async def add_role(self, guild, user, role, *, reason=None):
            calls.append(("add", guild, user, role))

        async def remove_role(self, guild, user, role, *, reason=None):
            calls.append(("remove", guild, user, role))

    class Bot:
        http = Http()

        def is_ready(self):
            return True

    assert asyncio.run(discord_sync.after_login(7, "Pilot One", True, bot=Bot())) == [] and not calls     # no server set: nothing
    monkeypatch.setattr(s, "discord_guild_id", 100)
    monkeypatch.setattr(s, "discord_pilot_role_id", 200)
    monkeypatch.setattr(s, "discord_cherry_role_id", 300)
    assert asyncio.run(discord_sync.after_login(7, "Pilot One", True, bot=Bot())) == ["nickname", "pilot", "cherry"]
    assert calls == [("nick", 100, 7, "Pilot One"), ("add", 100, 7, 200), ("add", 100, 7, 300)]
    calls.clear()
    assert asyncio.run(discord_sync.after_login(7, "Pilot One", False, bot=Bot())) == ["nickname", "pilot", "cherry removed"]
    assert calls[-1] == ("remove", 100, 7, 300)

    async def refuse(self, guild, user, *, reason=None, **fields):
        raise discord.Forbidden(type("R", (), {"status": 403, "reason": "Forbidden"})(), "Missing Permissions")
    monkeypatch.setattr(Http, "edit_member", refuse)
    assert asyncio.run(discord_sync.after_login(7, "Pilot One", True, bot=Bot())) == ["pilot", "cherry"]


def test_a_randomized_account_is_quoted_higher_and_nothing_in_the_reply_says_so(served):
    db = served
    from app.discord_bot import quote_embed
    from app.models import HaulPriceSnapshot
    from sqlalchemy import select
    assert customers.parse_markup("30-80") == (0.3, 0.8) and customers.parse_markup("50%") == (0.5, 0.5)
    assert customers.parse_markup("") == (0.0, 0.0) and customers.parse_markup("lots") is None
    honest = _ask(db, MEMBER, record=False)
    customers.set_discord_markup(db, MEMBER, 0.3, 0.8)
    got, again = _ask(db, MEMBER), _ask(db, MEMBER, record=False)
    extra = got.quote.price / honest.quote.price - 1
    assert 0.3 <= extra <= 0.8 and got.quote.price == again.quote.price        # raised, and the same every time
    bigger = _ask(db, MEMBER, volume="200k", record=False)
    assert bigger.quote.price > honest.quote.price * 1.3                       # the same route keeps its raise at any size
    other = _ask(db, MEMBER, pickup="B", record=False)
    assert other.outcome == dq.QUOTE
    assert got.label == honest.label and "andom" not in str(quote_embed(got).to_dict()) and "andom" not in str(got.lines)
    assert dict(got.lines)["Reward"] == f"{got.quote.total:,.0f} ISK"
    snap = db.scalars(select(HaulPriceSnapshot).order_by(HaulPriceSnapshot.id.desc())).first()
    assert "randomized +" in snap.label                                        # the owner's record says what was done
    assert _ask(db, OWNER, record=False).quote.price == honest.quote.price     # never the owner's own quotes
    customers.set_discord_markup(db, MEMBER, 0.0, 0.0)
    assert _ask(db, MEMBER, record=False).quote.price == honest.quote.price
    # set on the customer group instead: every member's account inherits it
    group = customers.create_group(db, name="Rival")
    customers.link(db, group, "character", 9001, "Member")
    group.markup_min, group.markup_max = 0.5, 0.5
    db.flush()
    assert _ask(db, MEMBER, record=False).quote.price == pytest.approx(honest.quote.price * 1.5, abs=1)


def test_a_courier_quote_is_the_engines_price_and_says_nothing_private(served):
    db = served
    from app.discord_bot import private_embed, quote_embed
    from app.models import HaulPriceSnapshot
    from sqlalchemy import select
    got = _ask(db, MEMBER, collateral="7b")
    quote, _plan = quoting.courier(db, "A", "C-N4OD", 100_000, collateral=7e9)
    assert got.quote.price == quote.price and got.quote.collateral_fee == 10 * M and got.label == "A → C-N4OD · 100,000 m³"
    lines = dict(got.lines)
    assert lines["Reward"] == f"{quote.total:,.0f} ISK" and lines["Includes collateral fee"].startswith("10,000,000 ISK (0.5% on ")
    assert "Courier to Conserve Mass" in lines["Contract"]
    card = quote_embed(got).to_dict()
    text = str(card)
    assert card["description"].startswith("# A → C-N4OD · ") and card["author"]["name"] == "Conserve Mass"
    boxes = {f["name"]: f["value"] for f in card["fields"]}
    assert boxes["Courier to"] == "```Conserve Mass```" and boxes["Collateral"] == "```7,000,000,000```"
    assert boxes["Collateral fee"].endswith("= 10,000,000 ISK**") and "free" in boxes["Collateral fee"] and boxes["Volume"] == "100,000 m³"
    assert card["fields"][-1]["name"] == "Reward" and card["fields"][-1]["value"] == f"```{quote.total:,.0f}```"
    assert "embeds" not in card
    linked = quote_embed(got, route="https://haul.example.test/?seen=1").to_dict()      # See the route, in the card
    assert linked["description"].startswith("# [A → C-N4OD · ") and "](https://haul.example.test/?seen=1)" in linked["description"]
    assert {f["name"]: f["value"] for f in linked["fields"]}["Route"] == "A → C-N4OD"                # the route, as text
    assert linked["fields"][-1]["value"] == "**[🗺️ See the route](https://haul.example.test/?seen=1)**"   # the link, last
    assert [f["name"] for f in linked["fields"]].index("Reward") < len(linked["fields"]) - 1
    for secret in ("Fuel", "Profit", "Floor", "Competitor", "Rate card", f"{quote.fuel:,.0f}"):
        assert secret not in text
    mine = {f["name"]: f["value"] for f in private_embed(got).to_dict()["fields"]}
    assert mine["Fuel"] == f"{quote.fuel:,.0f}" and mine["Profit"] == f"{quote.profit:,.0f}" and mine["Tier"] == "initiative"
    # every quote given is kept for the Ledger
    snap = db.scalars(select(HaulPriceSnapshot).order_by(HaulPriceSnapshot.id.desc())).first()
    assert snap.source == "quote" and snap.label == "A → C-N4OD · 100,000 m³ · Discord user2"


def test_refusals_errors_bulk_quotes_and_a_customers_own_terms(served):
    db = served
    over = _ask(db, MEMBER, volume="340,001")
    assert over.outcome == dq.REFUSED and "340,000" in over.text and not over.public
    assert "Volume must be" in _ask(db, MEMBER, volume="lots").text
    assert "Collateral must be" in _ask(db, MEMBER, collateral="plenty").text
    assert "Unknown system" in _ask(db, MEMBER, pickup="Nowhere").text
    bulk = _ask(db, MEMBER, kind="bulk", volume="420k", collateral=None)
    quote, _plan = quoting.bulk(db, [("A", 420_000)], "C-N4OD")
    assert bulk.outcome == dq.QUOTE and bulk.quote.price == quote.price and dict(bulk.lines)["Price"] == f"{quote.price:,.0f} ISK"
    assert "Item exchange to Conserve Mass at 0 ISK" in dict(bulk.lines)["Contract"]
    from app.discord_bot import quote_embed
    card = quote_embed(bulk).to_dict()
    names = {f["name"] for f in card["fields"]}
    assert "Item exchange to" in names and "Collateral" not in names and card["fields"][-1]["name"] == "Price"
    # a discount strikes the list price through above the real one (on the fitted estimate, where
    # this short 100k run sits above the floor)
    from dataclasses import replace as _replace
    from app.services.hauling_v2 import pricing as _pricing
    _pricing.save_settings(db, _replace(_pricing.load_settings(db), comp_rate_m3=0))
    group = customers.create_group(db, name="Regular")
    group.discount = 0.1
    customers.link(db, group, "character", 9001, "Regular")
    db.flush()
    cut = _ask(db, MEMBER, collateral="1b")
    assert cut.quote.list_price > cut.quote.price
    shown = quote_embed(cut).to_dict()
    assert f"~~{cut.quote.list_price:,.0f} ISK~~" in str(shown["fields"]) and "−10%" in str(shown["fields"])
    db.delete(group); db.flush()
    # the linked character's customer group sets the tier and the discount
    group = customers.create_group(db, tier=pricing.TIER_CHERRY)
    customers.link(db, group, "character", 9001, "Regular")
    hub = _ask(db, MEMBER, pickup="AC2E-3", destination="C-N4OD")
    assert hub.quote.price == 35 * M and hub.quote.rule == pricing.RULE_HUB and dict(hub.private)["Tier"] == "cherry"


# ------------------------------------------------------------------ linking

@pytest.fixture()
def link_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "link_client_id", "link-app")
    monkeypatch.setattr(s, "link_client_secret", "shh")
    monkeypatch.setattr(s, "link_base_url", "https://link.example.test")
    return s


def test_a_link_is_signed_short_lived_and_only_handed_out_when_linking_is_set_up(link_on, monkeypatch):
    from urllib.parse import parse_qs, unquote, urlparse
    url = linking.login_url(424242, "rival#1")                    # the button goes straight to EVE's sign-in
    assert url.startswith("https://login.eveonline.com/")
    assert parse_qs(urlparse(url).query)["redirect_uri"] == ["https://link.example.test/link/callback"]
    for pasted in ("https://link.example.test/link/", "https://link.example.test/link/callback", '"https://link.example.test"'):
        monkeypatch.setattr(link_on, "link_base_url", pasted)                            # a path or quotes pasted in
        assert parse_qs(urlparse(linking.login_url(424242, "rival#1")).query)["redirect_uri"] == ["https://link.example.test/link/callback"]
        assert link_on.link_callback_url == "https://link.example.test/link/callback"
    monkeypatch.setattr(link_on, "link_base_url", "https://link.example.test")
    token = parse_qs(urlparse(url).query)["state"][0]
    assert linking.read_token(unquote(token)) == (424242, "rival#1")
    assert linking.read_token(unquote(token)[:-2] + "xx") is None and linking.read_token("") is None
    monkeypatch.setattr(linking, "LINK_MINUTES", -1)
    assert linking.read_token(unquote(token)) is None                        # too old
    monkeypatch.setattr(get_settings(), "link_client_secret", "")
    assert linking.login_url(424242) is None


def test_the_link_page_signs_a_customer_in_without_a_login_and_stores_who_they_are(db, link_on, monkeypatch):
    from fastapi.testclient import TestClient
    from urllib.parse import parse_qs, urlparse

    from app.main import app
    from app.models import HaulDiscordUser
    anon = TestClient(app)
    token = linking.make_token(424242, "newbro#7")
    go = anon.get("/link", params={"t": token}, follow_redirects=False)           # no landing page: straight to EVE
    asked = parse_qs(urlparse(go.headers["location"]).query, keep_blank_values=True)
    assert go.status_code == 303 and go.headers["location"].startswith("https://login.eveonline.com/")
    assert asked["client_id"] == ["link-app"] and asked["scope"] == [""] and asked["state"] == [token]
    assert asked["redirect_uri"] == ["https://link.example.test/link/callback"]

    async def signed_in(code):
        assert code == "abc"
        return 9001, "Regular"

    async def member_of(cid):
        return 5001, 99000001
    monkeypatch.setattr(linking, "who_signed_in", signed_in)
    monkeypatch.setattr(linking, "affiliation", member_of)
    customers.set_discord_block(db, 424242, True, "No.", "newbro#7")          # a block set before linking stays
    db.commit()
    done = anon.get("/link/callback", params={"code": "abc", "state": token})
    assert done.status_code == 200 and "CONFIRM" in done.text and "Regular" in done.text and "newbro#7" in done.text
    # the character's portrait joins Conserve Mass, straight from CCP (the app's own image route isn't public)
    assert 'class="hv-duo is-confirm"' in done.text and "https://images.evetech.net/characters/9001/portrait?size=256" in done.text
    assert "/img/" not in done.text and "LOGGED IN" not in done.text
    assert "nav-item" not in done.text and 'href="/hauling' not in done.text and "title=" not in done.text     # nothing of the app
    # Signing in stores nothing: the page names the Discord account, and only pressing Confirm links them.
    import re
    slip = re.search(r'name="slip" value="([^"]+)"', done.text).group(1)
    db.expire_all()
    assert db.get(HaulDiscordUser, 424242).character_id is None
    assert anon.post("/link/confirm", data={"slip": slip[:-3] + "xxx"}).status_code == 400      # a changed slip is refused
    assert anon.post("/link/confirm", data={}).status_code == 400
    assert anon.post("/link/confirm", data={"slip": token}).status_code == 400                  # a login link is not a slip
    linked = anon.post("/link/confirm", data={"slip": slip})
    assert linked.status_code == 200 and "LOGGED IN" in linked.text and 'class="hv-duo is-done"' in linked.text
    assert "hv-linked" in linked.text and "You may now close this browser window." in linked.text
    db.expire_all()
    row = db.get(HaulDiscordUser, 424242)
    assert (row.character_id, row.character_name, row.corporation_id, row.alliance_id) == (9001, "Regular", 5001, 99000001)
    assert row.linked_at is not None and row.quotes_blocked and row.discord_name == "newbro#7"
    assert anon.get("/link/callback", params={"code": "abc", "state": "forged"}).status_code == 400
    assert "LOGIN EXPIRED" in anon.get("/link", params={"t": "nope"}).text

    async def refused(code):
        raise linking.LinkError("no")
    monkeypatch.setattr(linking, "who_signed_in", refused)
    assert "SIGN-IN FAILED" in anon.get("/link/callback", params={"code": "abc", "state": token}).text
    monkeypatch.setattr(get_settings(), "link_client_id", "")
    off = anon.get("/link", params={"t": token})
    assert off.status_code == 503 and "LOGIN IS OFF" in off.text


def test_the_public_address_shows_the_link_page_and_nothing_else(db, link_on):
    from fastapi.testclient import TestClient

    from app.main import app
    outside = TestClient(app, base_url="https://link.example.test")
    token = linking.make_token(1, "x")
    assert outside.get("/link", params={"t": token}, follow_redirects=False).status_code == 303
    assert outside.get("/link", params={"t": "nope"}).status_code == 400
    assert outside.get("/static/css/hauling-ore.css").status_code == 200
    for path in ("/", "/login", "/hauling-v2", "/hauling-v2/setup", "/healthz", "/auth/login", "/static/app.css",
                 "/img/types/587/icon?size=64"):
        assert outside.get(path, follow_redirects=False).status_code == 404, path
    assert outside.post("/hauling-v2/jam", data={"system_id": 1}).status_code == 404
    from app.main import LinkHostOnly
    import asyncio

    async def status(path):
        sent = []

        async def inner(scope, receive, send):
            sent.append(200)

        async def send(message):
            if message["type"] == "http.response.start":
                sent.append(message["status"])
        await LinkHostOnly(inner)({"type": "http", "path": path, "headers": [(b"host", b"link.example.test")]}, None, send)
        return sent[0]
    for path in ("/static/css/../app.css", "/static/css/..%2f..%2fmain.py", "/link/../hauling-v2", "/static/css\\..\\x"):
        assert asyncio.run(status(path)) == 404, path                         # no climbing out of the open folders
    assert asyncio.run(status("/static/css/hauling-ore.css")) == 200
    inside = TestClient(app, base_url="http://localhost:8000")              # the app's own address is untouched
    assert inside.get("/login").status_code == 200 and inside.get("/healthz").status_code == 200
    # any other name is outside, Cloudflare or not: an alias, or the link name with a trailing dot
    for name in ("http://some-other-name:8000", "https://link.example.test.", "http://testserver"):
        other = TestClient(app, base_url=name)
        assert other.get("/login").status_code == 404, name
        assert other.get("/link", params={"t": token}, follow_redirects=False).status_code == 303, name
    # a bare LAN address still opens the app (the Unraid WebUI button), unless something forwarded the request
    assert TestClient(app, base_url="http://192.168.1.20:8000").get("/login").status_code == 200
    assert TestClient(app, base_url="http://127.0.0.1:8000").get("/healthz").status_code == 200
    assert TestClient(app, base_url="http://192.168.1.20:8000", headers={"x-forwarded-for": "203.0.113.9"}).get("/login").status_code == 404
    assert TestClient(app, base_url="http://8.8.8.8:8000").get("/login").status_code == 404      # a public address is not the LAN
    # a second name of your own is listed in TRUSTED_HOSTS
    from app.config import get_settings as _gs
    _gs().trusted_hosts = "Tower.Lan, other"
    try:
        assert TestClient(app, base_url="http://tower.lan:8000").get("/login").status_code == 200
    finally:
        _gs().trusted_hosts = ""
    # a tunnel that rewrites the host name still can't open the app: Cloudflare's own headers give it away
    rewritten = TestClient(app, base_url="http://some-other-name:8000", headers={"cf-ray": "abc", "cf-connecting-ip": "203.0.113.9"})
    assert rewritten.get("/login").status_code == 404 and rewritten.get("/link", params={"t": token}, follow_redirects=False).status_code == 303
    proxied_own = TestClient(app, headers={"cf-ray": "abc"}, base_url="http://localhost:8000")   # your own address behind Cloudflare
    assert proxied_own.get("/login").status_code == 200


def test_the_owner_can_preview_the_link_page_without_setting_linking_up(db):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.test_assets import client as _client  # noqa: F401
    anon = TestClient(app)
    assert anon.get("/hauling-v2/link-preview", follow_redirects=False).status_code == 303      # signed in only
    from starlette.requests import Request

    async def login(request: Request):
        request.session["user"] = {"character_id": 2112000001, "name": "Boss"}
        return {}
    app.add_api_route("/__test/login-preview", login)
    try:
        anon.get("/__test/login-preview")
        done = anon.get("/hauling-v2/link-preview").text
        assert "PREVIEW" in done and "close this browser window" in done and "LOGGED IN" in done and "Boss" in done and "characters/2112000001/portrait" in done and "is-done" in done
        assert "Preview login page" in anon.get("/discord/customers").text and "LOGIN NOT SET UP" in anon.get("/discord/customers").text
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login-preview"]


def test_the_login_card_carries_the_eve_banner_and_a_sign_in_button(link_on, db):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from app.discord_bot import login_card
    from app.main import app
    import asyncio

    async def make():
        return login_card(SimpleNamespace(id=424242))
    card, view = asyncio.run(make())
    from app.services.hauling_v2 import login_card as lc
    good = lc.sig("424242", "")
    assert card.image.url == f"https://link.example.test/link/card.png?u=424242&a=&s={good}"
    assert "15 minutes" in card.description and "/login again" in card.description and "Confirm" in card.description
    assert view.children[0].url.startswith("https://login.eveonline.com/") and view.children[0].label == "LOG IN with EVE Online"
    from app.services.hauling_v2 import login_card as lc

    async def no_net(u, a):
        return lc.render(None)
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(lc, "card", no_net)
    r = TestClient(app).get(f"/link/card.png?u=424242&a=&s={good}")      # reachable without logging in
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert TestClient(app).get("/link/card.png?u=1&a=../x").status_code == 404
    # only addresses the bot made are drawn: no signature, or one made for another account, is refused
    assert TestClient(app).get("/link/card.png?u=424242&a=").status_code == 404
    assert TestClient(app).get(f"/link/card.png?u=424243&a=&s={good}").status_code == 404
    mp.undo()


def test_lifting_a_block_clears_its_message_and_login_can_be_switched_off(link_on, served):  # noqa: F811
    from app.models import HaulDiscordUser
    db = served
    customers.set_discord_block(db, 555, True, "Go away")
    assert customers.quote_block(db, discord_user_id=555) == "Go away"
    customers.set_discord_block(db, 555, False, "Go away")              # the Lift button sends the old message along
    assert db.get(HaulDiscordUser, 555).block_message is None and customers.quote_block(db, discord_user_id=555) is None
    db.commit()
    # login off: no login link, /link refuses, and a stranger gets the 'paused' reply
    from app.models import Setting
    db.merge(Setting(key=linking.PAUSED_KEY, value="1"))
    db.commit()
    assert linking.login_url(424242, "x") is None and not linking.ready()
    no = dq.may_ask(db, 777777, is_owner=False, public=True, link_ready=linking.ready())
    assert no.outcome == dq.CLOSED and "new customers" in no.text
    db.merge(Setting(key=linking.PAUSED_KEY, value="0"))
    db.commit()
    assert linking.ready()


# ------------------------------------------------------------------ /link: an alt corporation

def test_a_main_asks_for_an_alt_corp_and_the_owner_approves_it_into_a_trusted_customer(served):
    """/link files a request; nothing is linked until the owner approves. Approving puts the
    corporation in the main's own customer group, trusts it, and (for a hub-price main who
    has never sent a contract) brings the hub prices with it."""
    from app.models import HaulDiscordUser
    from app.services import jump
    from app.services.hauling_v2 import alt_links
    db = served
    jump._set_json(db, customers.CHERRY_KEY, ["5001"])                     # the member's corporation has hub prices
    user = db.get(HaulDiscordUser, MEMBER)
    assert alt_links.submit(db, user, 5001, "Home Corp") == alt_links.OWN  # their own corp needs no link
    assert alt_links.submit(db, user, 7001, "Alt Holdings") == alt_links.SENT
    assert alt_links.submit(db, user, 7001, "Alt Holdings") == alt_links.WAITING
    assert customers.group_of(db, "corporation", 7001) is None            # asked, not linked
    (req,) = alt_links.pending(db)
    assert req["character_name"] == "Member" and req["corp_name"] == "Alt Holdings"
    _req, group = alt_links.approve(db, req["id"])
    assert group.trusted and {(m.kind, m.entity_id) for m in group.members} == {("character", 9001), ("corporation", 7001)}
    assert customers._group_is_cherry(db, group) and not alt_links.pending(db)
    assert alt_links.submit(db, user, 7001, "Alt Holdings") == alt_links.LINKED
    assert alt_links.approve(db, req["id"]) is None                        # already handled
    assert alt_links.submit(db, user, 7002, "Other Alt") == alt_links.SENT
    assert alt_links.deny(db, alt_links.pending(db)[0]["id"])["corp_name"] == "Other Alt"
    assert customers.group_of(db, "corporation", 7002) is None
    for n in range(alt_links.MAX_WAITING):
        assert alt_links.submit(db, user, 8000 + n, f"Corp {n}") == alt_links.SENT
    assert alt_links.submit(db, user, 8999, "One Too Many") == "full"
    jump._set_json(db, customers.CHERRY_KEY, None)


def test_the_link_command_looks_the_corporation_up_and_answers_privately(served, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    import app.discord_bot as bot_mod
    from app.services.hauling_v2 import alt_links
    db = served

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(bot_mod, "session_scope", scope)
    monkeypatch.setattr(get_settings(), "discord_freight_public", True)
    monkeypatch.setattr(linking, "ready", lambda: True)
    monkeypatch.setattr(linking, "login_url", lambda *a: "https://login.example.test")

    async def lookup(name):
        return (7001, "Alt Holdings") if name.lower() == "alt holdings" else None
    monkeypatch.setattr(alt_links, "find_corporation", lookup)

    def run(who, name):
        seen = []

        class Part:
            async def defer(self, **kw):
                seen.append(("defer", kw))

            async def send(self, *a, **kw):
                seen.append(("send", a, kw))

        class Ask:
            user = type("U", (), {"id": who, "avatar": None, "__str__": lambda self: "someone"})()
            response, followup = Part(), Part()
        asyncio.run(bot_mod.bot.tree.get_command("link").callback(Ask(), name))
        assert seen[0] == ("defer", {"ephemeral": True}) and all(s[2].get("ephemeral") for s in seen[1:])
        return seen[1]

    cold = run(STRANGER, "Alt Holdings")
    assert "/login" in cold[1][0] and "view" in cold[2] and not alt_links.pending(db)       # not logged in: the login button
    assert "exactly" in run(MEMBER, "Nope Inc")[1][0] and not alt_links.pending(db)
    assert "Sent for approval: **Alt Holdings**" in run(MEMBER, "alt holdings")[1][0]
    assert [r["corp_id"] for r in alt_links.pending(db)] == [7001]
    assert "already waiting" in run(MEMBER, "Alt Holdings")[1][0]


# ------------------------------------------------------------------ the service-status channel

def test_pausing_orders_stops_quotes_for_everyone_but_the_owner(served):
    from app.services.hauling_v2 import status_board
    db = served
    assert status_board.orders(db) == {"state": "open", "note": "", "back": ""} and _ask(db, MEMBER).outcome == dq.QUOTE
    status_board.set_orders(db, "slow", "One pilot this week.")
    assert _ask(db, MEMBER).outcome == dq.QUOTE                                    # slow still quotes
    status_board.set_orders(db, "paused", "On holiday.", "2026-12-28")
    out = _ask(db, MEMBER)
    assert out.outcome == dq.CLOSED and out.text == "We're not taking orders right now. On holiday. Back 28 December."
    assert _ask(db, OWNER).outcome == dq.QUOTE
    assert status_board.set_orders(db, "nonsense", "", "not a date") == {"state": "open", "note": "", "back": ""}
    assert _ask(db, MEMBER).outcome == dq.QUOTE


def test_the_status_channel_holds_one_message_edited_in_place_and_announces_fountain_incursions(served, monkeypatch):
    """Posted once, edited when orders or the unreachable systems change, left alone otherwise.
    An incursion in Fountain is its own post when it starts and when it ends; one elsewhere is nothing."""
    import asyncio
    from contextlib import contextmanager
    from app.models import MapSystem
    from app.services import jump
    from app.services.hauling_v2 import status_board
    db = served
    fountain = db.scalars(__import__("sqlalchemy").select(MapSystem).where(MapSystem.region_name == "Fountain")).first()
    assert fountain is not None

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(status_board, "session_scope", scope)
    log = []
    flat = lambda e: " | ".join(f"{f.name}: {f.value}" for f in e.fields)          # noqa: E731

    class Msg:
        def __init__(self, mid):
            self.id = mid

        async def edit(self, **kw):
            log.append(("edit", self.id, kw["embed"].description, flat(kw["embed"])))

    class Channel:
        async def send(self, text=None, **kw):
            log.append(("send", text or kw["embed"].description, None if text else flat(kw["embed"])))
            return Msg(500 + len(log))

        def get_partial_message(self, mid):
            return Msg(mid)

    class Bot:
        def is_ready(self):
            return True

        def get_partial_messageable(self, cid):
            assert cid == 777
            return Channel()

    run = lambda: asyncio.run(status_board.sync(Bot()))                           # noqa: E731
    assert run() == [] and not log                                                 # no channel set: nothing
    monkeypatch.setattr(get_settings(), "discord_status_channel_id", 777)
    assert run() == ["posted"] and log[0][1] == ("# 🟢 OPEN\n**Quotes and contracts as normal.**\n\n"
                                                "**🚀 Get a quote:** `/freight` · `/freight_bulk`\n\n**🧭 Fountain**\n✅ All systems reachable")
    assert "🕒 Last change: <t:" in log[0][2]                                       # the words come from the editable message
    assert run() == [] and len(log) == 1                                           # nothing changed: untouched
    status_board.set_orders(db, "paused", "On holiday.", "2026-12-28")
    assert run() == ["edited"] and log[1][:2] == ("edit", 501) and log[1][2].startswith("# 🔴 PAUSED\n> On holiday.")
    assert "**⏸️ Back on:** <t:1798416000:D> (<t:1798416000:R>)" in log[1][2] and "Get a quote" not in log[1][2]   # 28 Dec 2026, in each reader's time
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {str(fountain.system_id): "established", "30000142": "mobilizing"}, "at": "x"})
    assert run() == ["edited", "started"]
    assert f"⛔ **{fountain.name}** · incursion" in log[2][2] and "Jita" not in log[2][2]
    assert log[3][1] == f"⚠️ **Incursion in Fountain:** {fountain.name}. No pickups or deliveries there until it clears."
    assert run() == []                                                             # announced once
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {}, "at": "x"})
    assert run() == ["edited", "cleared"] and log[-1][1].startswith(f"✅ **Incursion over:** {fountain.name}")


def test_the_sidebar_signs_are_renamed_when_the_state_changes_and_never_twice_in_a_row(served, monkeypatch):
    """Two locked channels carry the state in their names. A sign already right is left alone;
    one renamed moments ago waits (Discord allows two renames per ten minutes)."""
    import asyncio
    from contextlib import contextmanager
    from datetime import timedelta
    from app.models import MapSystem
    from app.services import jump
    from app.services.hauling_v2 import status_board
    db = served
    a, b = db.scalars(__import__("sqlalchemy").select(MapSystem).where(MapSystem.region_name == "Fountain").limit(2)).all()

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(status_board, "session_scope", scope)
    renames = []

    class Http:
        async def edit_channel(self, cid, *, reason=None, **fields):
            renames.append((cid, fields["name"]))

    class Bot:
        http = Http()

        def is_ready(self):
            return True

    run = lambda: asyncio.run(status_board.sync(Bot()))                           # noqa: E731
    assert run() == [] and not renames                                             # no signs set: nothing
    s = get_settings()
    monkeypatch.setattr(s, "discord_status_sign_id", 11)
    monkeypatch.setattr(s, "discord_incursion_sign_id", 22)
    assert run() == ["status", "incursion"] and renames == [(11, "🟢 OPEN"), (22, "✅ Fountain: NO INCURSION")]
    assert run() == [] and len(renames) == 2
    status_board.set_orders(db, "paused", "", "2026-12-28")
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {str(a.system_id): "established"}, "at": "x"})
    assert run() == [] and len(renames) == 2                                       # renamed moments ago: waits
    later = status_board.utcnow() + timedelta(seconds=status_board.RENAME_GAP + 5)
    monkeypatch.setattr(status_board, "utcnow", lambda: later)
    assert run() == ["status", "incursion"] and renames[2:] == [(11, "🔴 PAUSED · BACK 28 DEC"), (22, f"⚠️ INCURSION: {a.name}")]
    jump._set_json(db, jump.INCURSIONS_KEY, {"systems": {str(a.system_id): "x", str(b.system_id): "x"}, "at": "x"})
    monkeypatch.setattr(status_board, "utcnow", lambda: later + timedelta(seconds=status_board.RENAME_GAP + 5))
    assert run() == ["incursion"] and renames[-1] == (22, "⚠️ INCURSION: 2 SYSTEMS")


# ------------------------------------------------------------------ support tickets

def _go(make):
    """Run a coroutine made inside the event loop (Discord views can only be made in one)."""
    import asyncio

    async def inner():
        return await make()
    return asyncio.run(inner())


def _ticket_world(served, monkeypatch):
    """A fake bot that records what it is asked to do, with the support channel and Dispatch set."""
    from contextlib import contextmanager
    import discord
    from app.services.hauling_v2 import tickets
    db = served

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(tickets, "session_scope", scope)
    s = get_settings()
    monkeypatch.setattr(s, "discord_support_channel_id", 900)
    monkeypatch.setattr(s, "discord_dispatch_role_id", 77)
    calls, threads, messages = [], {}, {}

    class Http:
        async def start_thread_without_message(self, channel, *, name, auto_archive_duration, type, invitable, reason=None):
            tid = 1000 + len(threads)
            threads[tid] = {"id": str(tid), "name": name, "thread_metadata": {"archived": False}}
            calls.append(("thread", channel, name, type, invitable))
            return threads[tid]

        async def add_user_to_thread(self, tid, uid):
            calls.append(("add", tid, uid))

        async def get_channel(self, cid):
            if cid not in threads:
                raise discord.NotFound(type("R", (), {"status": 404, "reason": "Not Found"})(), "Unknown Channel")
            return threads[cid]

        async def edit_channel(self, cid, *, reason=None, **fields):
            threads[cid]["thread_metadata"]["archived"] = fields.get("archived", False)
            calls.append(("edit", cid, fields))

        async def get_message(self, cid, mid):
            if mid not in messages:
                raise discord.NotFound(type("R", (), {"status": 404, "reason": "Not Found"})(), "Unknown Message")

    class Msg:
        def __init__(self, mid):
            self.id = mid

        async def edit(self, **kw):
            calls.append(("edit-msg", self.id))

    class Chan:
        def __init__(self, cid):
            self.cid = cid

        async def send(self, content=None, **kw):
            mid = 5000 + len(messages)
            messages[mid] = (self.cid, content, kw)
            calls.append(("send", self.cid, content, type(kw.get("view")).__name__))
            return Msg(mid)

        def get_partial_message(self, mid):
            return Msg(mid)

    class Bot:
        http = Http()

        def get_partial_messageable(self, cid):
            return Chan(cid)

    return tickets, Bot(), calls, threads, messages


def test_a_member_opens_one_ticket_a_private_thread_that_pings_dispatch(served, monkeypatch):
    import asyncio
    import app.discord_bot as bot_mod
    tickets, bot, calls, threads, _m = _ticket_world(served, monkeypatch)
    tid, new = _go(lambda: tickets.open_for(bot, MEMBER, "discord name", bot_mod.TicketCloseView()))
    assert new and calls[0] == ("thread", 900, "🎫 Member", 12, False)                 # private, named after the character
    assert calls[1] == ("add", tid, MEMBER)
    _s, where, text, view = calls[2]
    assert where == tid and text.startswith(f"<@&77> <@{MEMBER}> opened a ticket.") and view == "TicketCloseView"
    again = _go(lambda: tickets.open_for(bot, MEMBER, "discord name", bot_mod.TicketCloseView()))
    assert again == (tid, False) and len(threads) == 1                                 # one open ticket per member
    _go(lambda: tickets.close(bot, tid))
    assert calls[-1] == ("edit", tid, {"archived": True, "locked": True})
    import pytest
    with pytest.raises(tickets.TicketError, match="a few minutes ago"):               # no close-and-reopen pinging of Dispatch
        _go(lambda: tickets.open_for(bot, MEMBER, "discord name", bot_mod.TicketCloseView()))
    tickets._opened_at.clear()                                                        # ten minutes later
    tid2, new2 = _go(lambda: tickets.open_for(bot, MEMBER, "discord name", bot_mod.TicketCloseView()))
    assert new2 and tid2 != tid                                                       # closed: the next one is new
    tid3, _ = _go(lambda: tickets.open_for(bot, 424242, "Some Stranger", bot_mod.TicketCloseView()))
    assert threads[tid3]["name"] == "🎫 Some Stranger"                                  # not logged in: their Discord name


def test_the_button_and_slash_command_answer_privately_with_a_link_to_the_ticket(served, monkeypatch):
    import asyncio
    import app.discord_bot as bot_mod
    tickets, bot, _c, _t, _m = _ticket_world(served, monkeypatch)
    said = []

    class Part:
        async def defer(self, **kw):
            said.append(("defer", kw))

        async def send(self, *a, **kw):
            said.append(("send", a[0] if a else None, kw))
        send_message = send

    class Ask:
        user = type("U", (), {"id": MEMBER, "display_name": "member", "mention": f"<@{MEMBER}>"})()
        client, channel_id = bot, None
        response, followup = Part(), Part()

    _go(lambda: bot_mod.TicketOpenView().children[0].callback(Ask()))
    assert said[0] == ("defer", {"ephemeral": True, "thinking": True}) and said[1][1].startswith("Your ticket is open: <#1000>")
    _go(lambda: bot_mod.bot.tree.get_command("ticket").callback(Ask()))
    assert said[-1][1] == "You already have a ticket open: <#1000>" and said[-1][2]["ephemeral"] is True
    Ask.channel_id = 1000
    _go(lambda: bot_mod.TicketCloseView().children[0].callback(Ask()))
    assert said[-1][1] == f"🔒 Closed by <@{MEMBER}>." and not tickets._open(served)
    monkeypatch.setattr(get_settings(), "discord_support_channel_id", None)
    _go(lambda: bot_mod.bot.tree.get_command("ticket").callback(Ask()))
    assert said[-1][1] == "Tickets aren't set up yet. Ask in the server instead."


# ------------------------------------------------------------------ what became of the quotes

def test_a_quote_keeps_who_asked_and_is_won_lost_or_still_deciding(served):
    """A Discord quote stores the asker and the route. A courier on the same route from that
    customer within a week wins it; a week without one loses it; until then it is open."""
    from datetime import timedelta
    from tests.test_hauling_v2_center import _contract
    from app.models import HaulPriceSnapshot
    from app.services.hauling_v2 import quote_insights as qi
    db = served
    assert _ask(db, MEMBER).outcome == dq.QUOTE
    s = db.scalars(__import__("sqlalchemy").select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote")).all()[-1]
    assert (s.discord_user_id, s.character_id, s.pickup, s.dest, s.m3, s.collateral) == (MEMBER, 9001, "A", "C-N4OD", 100_000.0, 1e9)
    (r,) = [x for x in qi.rows(db) if x["snap"].id == s.id]
    assert r["status"] == qi.OPEN and r["name"] == "Member"
    _contract(db, 9901, issuer=9001, frm=102, to=104, minutes=-5)                     # five minutes after the quote
    (r,) = [x for x in qi.rows(db) if x["snap"].id == s.id]
    assert r["status"] == qi.WON
    _ask(db, MEMBER, destination="D")                                                   # nothing followed this one
    lost = db.scalars(__import__("sqlalchemy").select(HaulPriceSnapshot).where(HaulPriceSnapshot.dest == "D")).one()
    lost.created_at -= timedelta(days=qi.WIN_DAYS + 1)
    db.flush()
    assert {x["snap"].id: x["status"] for x in qi.rows(db)}[lost.id] == qi.LOST
    assert not [x for x in qi.rows(db) if x["discord_user_id"] == OWNER]                # your own quotes are left out


def test_someone_who_only_ever_quotes_is_flagged_and_can_be_blocked_randomized_or_discounted(client, served):  # noqa: F811
    from datetime import timedelta
    from app.models import HaulDiscordUser, HaulPriceSnapshot
    from app.services.hauling_v2 import quote_insights as qi
    db = served
    for n in range(qi.FLAG_DECIDED):
        _ask(db, MEMBER, volume=f"{10 + n}k")
    for s in db.scalars(__import__("sqlalchemy").select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote")).all():
        s.created_at -= timedelta(days=qi.WIN_DAYS + 1)
    db.commit()
    found = qi.rows(db, 30)
    (p,) = [x for x in qi.by_customer(db, found) if x["discord_user_id"] == MEMBER]
    assert p["flagged"] and p["lost"] == qi.FLAG_DECIDED and p["won"] == 0 and qi.totals(found, [p])["flagged"] == 1
    page = client.get("/hauling-v2/win-loss").text                                 # moved: lands on the Discord page
    assert "FLAGGED" in page and "A → C-N4OD" in page and 'action="/hauling-v2/win-loss/block"' in page and ">Quotes</a>" in page
    client.post("/hauling-v2/win-loss/block", data={**T, "discord_user_id": MEMBER, "blocked": 1})
    client.post("/hauling-v2/win-loss/markup", data={**T, "discord_user_id": MEMBER, "markup": "10-30"})
    client.post("/hauling-v2/win-loss/discount", data={**T, "character_id": 9001, "discount": "7.5"})
    db.expire_all()
    u = db.get(HaulDiscordUser, MEMBER)
    assert u.quotes_blocked and (u.markup_min, u.markup_max) == (0.1, 0.3)
    assert customers.group_of(db, "character", 9001, 5001).discount == 0.075
    assert client.post("/hauling-v2/win-loss/discount", data={**T, "character_id": 9001, "discount": "95"}).status_code == 200
    db.expire_all()
    assert customers.group_of(db, "character", 9001, 5001).discount == 0.075                # refused: over 90
