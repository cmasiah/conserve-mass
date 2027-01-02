"""The Discord page: channel messages written with {variables}, published, re-rendered when a
setting changes, posted anew or taken down; and the tabs that moved here."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace

import discord
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import DiscordPost
from app.services import discord_posts as dp
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture)

T = {"csrf": "t"}


@pytest.fixture()
def world(center, monkeypatch):  # noqa: F811
    """The test database as every session, the pricing and freight channels set, and a fake
    bot that remembers what's in each channel."""
    db, _ = center

    @contextmanager
    def scope():
        yield db
    monkeypatch.setattr(dp, "session_scope", scope)
    s = get_settings()
    monkeypatch.setattr(s, "discord_pricing_channel_id", 55)
    monkeypatch.setattr(s, "discord_freight_channel_id", 66)
    dp.ensure(db)
    db.commit()
    return db, FakeBot()


class FakeBot:
    def __init__(self):
        self.messages, self.log, self.refuse = {}, [], False
        bot = self

        class Http:
            async def delete_message(self, cid, mid):
                bot.log.append(("delete", cid, mid))
                if mid not in bot.messages:
                    raise discord.NotFound(type("R", (), {"status": 404, "reason": "Not Found"})(), "Unknown Message")
                del bot.messages[mid]
        self.http = Http()

    def is_ready(self):
        return True

    def get_partial_messageable(self, cid):
        bot = self

        class Msg:
            def __init__(self, mid):
                self.id = mid

            async def edit(self, **kw):
                if self.id not in bot.messages:
                    raise discord.NotFound(type("R", (), {"status": 404, "reason": "Not Found"})(), "Unknown Message")
                bot.messages[self.id] = (cid, kw["content"], type(kw.get("view")).__name__)
                bot.log.append(("edit", cid, self.id))

        class Chan:
            async def send(self, **kw):
                if bot.refuse:
                    raise discord.Forbidden(type("R", (), {"status": 403, "reason": "Forbidden"})(), {"code": 50001, "message": "Missing Access"})
                mid = 9000 + len(bot.log)
                bot.messages[mid] = (cid, kw["content"], type(kw.get("view")).__name__)
                bot.log.append(("send", cid, mid))
                assert kw["allowed_mentions"].roles is False                  # a message never pings anyone
                return Msg(mid)

            def get_partial_message(self, mid):
                return Msg(mid)
        return Chan()


def _go(coro):
    return asyncio.run(coro)


def _post(db, kind):
    return db.scalar(select(DiscordPost).where(DiscordPost.kind == kind))


def _save_pricing(db, **kw):
    from app.services.hauling_v2 import pricing
    pricing.save_settings(db, replace(pricing.load_settings(db), **kw))
    db.commit()


# ------------------------------------------------------------------ variables

def test_variables_fill_in_and_unknown_names_are_caught(center):  # noqa: F811
    db, _ = center
    _save_pricing(db, collateral_free=25e9, courier_max_m3=340_000, courier_max_collateral=40e9)
    text, bad = dp.render(db, "Free up to {collateral_free}, {courier_max_m3} m³, {{literal}} {nope}")
    assert text == "Free up to 25b, 340,000 m³, {literal} {nope}" and bad == ["nope"]
    _text, problems = dp.check(db, dp.CUSTOM, "{nope}" + "x" * 2000)
    assert "Not a variable: {nope}" in problems and any("Discord allows 2,000" in p for p in problems)
    assert "Empty: Discord won't post an empty message" in dp.check(db, dp.CUSTOM, "  ")[1]
    ref = {v["name"]: v for v in dp.reference(db)}
    assert ref["collateral_free"]["now"] == "25b" and ref["bulk_window"]["now"] == "20" and ref["collateral_fee"]["now"] == "0.5%"
    assert "undercut" not in ref and "min_profit" not in ref                   # owner-only numbers aren't offered


@pytest.mark.parametrize("v,out", [(25e9, "25b"), (1.5e9, "1.5b"), (500e6, "500m"), (2.25e12, "2.25t")])
def test_isk_is_written_short(v, out):
    assert dp.isk(v) == out


# ------------------------------------------------------------------ built-ins and publishing

def test_built_ins_take_over_the_messages_already_in_discord(center):  # noqa: F811
    from app.services import jump
    db, _ = center
    jump._set_json(db, "hv2:pricing_post", {"message_id": 4242, "hash": "x"})
    posts = dp.ensure(db)
    assert [p.kind for p in posts][:4] == list(dp.BUILTINS) and [p.name for p in posts[4:]] == ["How to make a contract", "Quote terminal", "Welcome", "Rules"]
    assert _post(db, dp.PRICING).message_id == 4242                             # edited, not posted twice
    assert "{collateral_free}" in _post(db, dp.PRICING).live_body
    assert len(dp.ensure(db)) == 8                                              # once


def test_built_ins_post_themselves_and_follow_their_variables(world):
    db, bot = world
    done = _go(dp.refresh(bot))
    assert done == {"Pricing and how it works": "Posted", "Alerts buttons": "Posted"}           # their channels are set
    pricing, alerts = _post(db, dp.PRICING), _post(db, dp.ALERTS)
    assert bot.messages[pricing.message_id][0] == 55 and bot.messages[alerts.message_id][2] == "AlertsView"
    assert _go(dp.refresh(bot)) == {}                                           # nothing changed: left alone
    _save_pricing(db, collateral_free=30e9)
    assert _go(dp.refresh(bot)) == {"Pricing and how it works": "Updated in Discord"}
    assert "Collateral is free up to 30b" in bot.messages[pricing.message_id][1]


def test_a_draft_stays_private_until_published(world, client):  # noqa: F811
    db, bot = world
    pid = _post(db, dp.PRICING).id
    _go(dp.refresh(bot))
    live = bot.messages[_post(db, dp.PRICING).message_id][1]
    client.post(f"/discord/messages/{pid}", data={**T, "action": "save", "body": "# Draft {collateral_free}"})
    db.expire_all()
    assert _post(db, dp.PRICING).body == "# Draft {collateral_free}"
    _save_pricing(db, collateral_free=31e9)                                     # a setting changes meanwhile
    _go(dp.refresh(bot))
    assert "Draft" not in bot.messages[_post(db, dp.PRICING).message_id][1] and live != bot.messages[_post(db, dp.PRICING).message_id][1]
    page = client.get(f"/discord?id={pid}").text
    assert "Unpublished changes" in page and 'value="revert"' in page
    assert client.post(f"/discord/messages/{pid}", data={**T, "action": "publish", "body": "# Bad {nope}"}, follow_redirects=True).text.count("Not published") == 1


def test_your_own_message_posts_only_when_asked_and_can_move_anew_or_go(world, monkeypatch):
    db, bot = world
    p = DiscordPost(kind=dp.CUSTOM, name="Rules", body="Be nice. Collateral free to {collateral_free}.", channel_id=77)
    db.add(p)
    db.commit()
    _go(dp.refresh(bot))
    assert p.message_id is None                                                 # drafts of yours never post themselves
    p.live_body = p.body
    db.commit()
    assert _go(dp.publish(p.id, "update", bot)) == "Posted"
    first = p.message_id
    assert bot.messages[first][0] == 77
    assert _go(dp.publish(p.id, "new", bot)) == "Posted" and p.message_id != first and first not in bot.messages
    p.channel_id = 78                                                           # moved: the old one comes down
    db.commit()
    old = p.message_id
    assert _go(dp.publish(p.id, "update", bot)) == "Posted" and old not in bot.messages and bot.messages[p.message_id][0] == 78
    assert _go(dp.publish(p.id, "remove", bot)) == "Removed from Discord" and p.message_id is None and not [
        m for m in bot.messages.values() if m[0] == 78]


def test_a_refusal_is_kept_and_shown_and_tried_again(world):
    db, bot = world
    bot.refuse = True
    _go(dp.refresh(bot))
    pricing = _post(db, dp.PRICING)
    assert "View Channel, Send Messages and Embed Links" in pricing.error and dp.state_of(pricing) == ("Error", "bad")
    bot.refuse = False
    assert _go(dp.refresh(bot))["Pricing and how it works"] == "Posted" and _post(db, dp.PRICING).error is None


def test_one_part_failing_never_stops_the_others(monkeypatch):
    from app import discord_bot
    from app.services.hauling_v2 import status_board

    async def boom(*a, **k):
        raise RuntimeError("signs rate limit")

    async def fine(*a, **k):
        return {"Pricing and how it works": "Posted"}
    monkeypatch.setattr(status_board, "sync", boom)
    monkeypatch.setattr(dp, "refresh", fine)

    class Client:
        def is_ready(self):
            return True
    out = _go(discord_bot.bot_posts(Client()))
    assert out["Status"].startswith("failed: RuntimeError") and out["Pricing and how it works"] == "Posted"


# ------------------------------------------------------------------ the page

def test_the_page_its_tabs_and_the_sidebar(client, center):  # noqa: F811
    page = client.get("/discord").text
    for tab in ("Messages", "Customers", "Quotes", "Notifications", "Logs"):
        assert f">{tab}</a>" in page
    assert ">Bot</a>" not in page                                                             # rolled into Messages
    page = client.get("/discord?sel=post:1").text
    assert "Pricing and how it works" in page and "How to make a contract" in page and "{collateral_free}" in page
    assert 'data-insert="{collateral_free}"' in page and "Type a name in braces" in page
    assert 'href="/discord" class="nav-item active"' in page and "bt-eyes" in page            # Services → Discord, the little bot
    assert client.get("/hauling-v2/setup").status_code == 200
    assert client.get("/discord/bot", follow_redirects=False).headers["location"] == "/discord#settings"
    for url in ("/discord/customers", "/discord/quotes", "/discord/notifications", "/discord/logs"):
        assert client.get(url).status_code == 200, url
    page = client.get("/discord/notifications").text                 # a tab of Discord like the other four, and nothing of System's
    assert 'href="/discord" class="nav-item active"' in page and 'href="/discord/notifications" aria-pressed="true"' in page
    assert "sec-tabs" not in page and "<h1>Discord</h1>" in page
    assert client.get("/settings/notifications", follow_redirects=False).headers["location"] == "/discord/notifications"
    assert client.get("/hauling-v2/win-loss", follow_redirects=False).headers["location"].startswith("/discord/quotes")


def test_preview_and_a_new_message(client, center):  # noqa: F811
    db, _ = center
    _save_pricing(db, collateral_free=25e9)
    j = client.post("/discord/preview", data={**T, "kind": "custom", "body": "Up to {collateral_free} {oops}"}).json()
    assert j["text"] == "Up to 25b {oops}" and j["problems"] == ["Not a variable: {oops}"]
    r = client.post("/discord/messages", data=T, follow_redirects=False)
    pid = int(r.headers["location"].split("=")[1])
    client.post(f"/discord/messages/{pid}", data={**T, "action": "save", "name": "Rules", "channel": "123", "body": "Hi"})
    db.expire_all()
    p = db.get(DiscordPost, pid)
    assert (p.name, p.channel_id, p.body, p.live_body) == ("Rules", 123, "Hi", None)
    client.post(f"/discord/messages/{pid}", data={**T, "action": "delete"})
    db.expire_all()
    assert db.get(DiscordPost, pid) is None
    builtin = db.scalar(select(DiscordPost).where(DiscordPost.kind == dp.PRICING))
    client.post(f"/discord/messages/{builtin.id}", data={**T, "action": "delete"})
    assert db.get(DiscordPost, builtin.id) is not None                         # built-ins can't be deleted


def test_the_starters_come_short_with_the_long_wording_saved_as_a_template(center):  # noqa: F811
    from app.models import DiscordTemplate
    from app.services.hauling_v2 import pricing
    db, _ = center
    _save_pricing(db, courier_max_m3=340_000, courier_max_collateral=40e9, contract_expiration=14, contract_days=3)
    posts = {p.slug or p.kind: p for p in dp.ensure(db)}
    help_, qt = posts["contract_help"], posts["quote_terminal"]
    text, problems = dp.check(db, help_.kind, help_.body)
    assert not problems and "Expiration   2 weeks, 3 days to complete" in text and help_.message_id is None
    text, problems = dp.check(db, qt.kind, qt.body)
    assert not problems and qt.channel_id is None and "Courier, up to 340,000 m³" in text and len(text) < 600
    want = {"welcome": ["Trimmed (default)", "As written", "Short"], "rules": ["Trimmed (default)", "As written"]}
    for key, p in posts.items():                               # every message keeps what it started as
        names = [t.name for t in db.scalars(select(DiscordTemplate).where(DiscordTemplate.post_id == p.id))]
        if p.kind != dp.STATUS:
            assert names == want.get(key, ["Short (default)", "Original (long)"]), p.name
    old = db.scalar(select(DiscordTemplate).where(DiscordTemplate.post_id == qt.id, DiscordTemplate.name == "Original (long)"))
    assert old.body.startswith("# :desktop: QUOTE TERMINAL")
    qt.channel_id = 4321
    db.commit()
    assert "Get yours in <#4321>" in dp.render(db, posts[dp.PRICING].body)[0]          # {quote_channel}
    db.delete(qt)
    db.commit()
    assert "quote_terminal" not in {p.slug for p in dp.ensure(db)}                      # deleted stays deleted
    assert pricing.days_text(7) == "1 week"


def test_templates_load_save_and_delete(world, client):  # noqa: F811
    from app.models import DiscordTemplate
    db, _bot = world
    p = _post(db, dp.PRICING)
    client.post(f"/discord/messages/{p.id}", data={**T, "action": "savetpl", "template_name": "Holiday", "body": "Closed {home}"})
    db.expire_all()
    t = db.scalar(select(DiscordTemplate).where(DiscordTemplate.post_id == p.id, DiscordTemplate.name == "Holiday"))
    assert t.body == "Closed {home}" and _post(db, dp.PRICING).body == "Closed {home}"
    long_ = db.scalar(select(DiscordTemplate).where(DiscordTemplate.post_id == p.id, DiscordTemplate.name == "Original (long)"))
    client.post(f"/discord/messages/{p.id}", data={**T, "action": f"load:{long_.id}"})
    db.expire_all()
    p = _post(db, dp.PRICING)
    assert p.body.startswith("# :moneybag: PRICING AND HOW IT WORKS") and p.live_body != p.body       # a draft until published
    page = client.get(f"/discord?id={p.id}").text
    assert "Original (long)" in page and "Short (default)" in page and 'value="savetpl"' in page
    tid = t.id
    client.post(f"/discord/messages/{p.id}", data={**T, "action": f"deltpl:{tid}"})
    db.expire_all()
    assert db.get(DiscordTemplate, tid) is None


GUILD, ME, ROLE = 100, 200, 300
VIEW, SEND, EMBED = dp.PERM["View Channel"], dp.PERM["Send Messages"], dp.PERM["Embed Links"]


@pytest.mark.parametrize("roles,overwrites,missing", [
    ({GUILD: VIEW | SEND, ROLE: EMBED}, [], []),                                                      # roles allow it all
    ({GUILD: VIEW | SEND | EMBED}, [{"id": GUILD, "type": 0, "allow": 0, "deny": SEND}], ["Send Messages"]),   # @everyone denied here
    ({GUILD: VIEW | SEND | EMBED}, [{"id": GUILD, "type": 0, "allow": 0, "deny": SEND},
                                    {"id": ROLE, "type": 0, "allow": SEND, "deny": 0}], []),        # the bot's role allowed back
    ({GUILD: VIEW | SEND | EMBED}, [{"id": GUILD, "type": 0, "allow": 0, "deny": VIEW}], ["View Channel"]),    # a private channel
    ({GUILD: 0, ROLE: 1 << 3}, [{"id": GUILD, "type": 0, "allow": 0, "deny": VIEW | SEND}], []),      # Administrator
    ({GUILD: VIEW | SEND}, [{"id": ME, "type": 1, "allow": EMBED, "deny": 0}], []),                   # the bot itself allowed
])
def test_the_bot_works_out_its_permissions_like_discord(roles, overwrites, missing):
    have = dp.effective(roles, GUILD, [ROLE], ME, overwrites)
    assert [n for n in dp.NEEDS[dp.STATUS] if have != -1 and not have & dp.PERM[n]] == missing


def test_a_channel_check_turns_red_and_says_what_is_missing(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "discord_guild_id", GUILD)
    dp._checks.clear()

    class Http:
        async def get_channel(self, cid):
            if cid == 9:
                raise discord.Forbidden(type("R", (), {"status": 403, "reason": "Forbidden"})(), {"code": 50001, "message": "Missing Access"})
            return {"id": cid, "name": "pricing", "guild_id": GUILD,
                    "permission_overwrites": [{"id": GUILD, "type": 0, "allow": 0, "deny": SEND}]}

        async def get_member(self, g, uid):
            return {"roles": [str(ROLE)]}

        async def get_roles(self, g):
            return [{"id": GUILD, "permissions": VIEW | SEND | EMBED}, {"id": ROLE, "permissions": 0}]

    class Bot:
        http, user = Http(), type("U", (), {"id": ME})()

        def is_ready(self):
            return True
    bad = _go(dp.channel_check(5, dp.BASE_NEEDS, Bot()))
    assert bad["state"] == "bad" and bad["text"] == "Missing: Send Messages" and bad["name"] == "pricing"
    hidden = _go(dp.channel_check(9, dp.BASE_NEEDS, Bot()))
    assert hidden["state"] == "bad" and "can't see this channel" in hidden["text"]
    dp._checks.clear()


def test_welcome_and_rules_link_the_channels_and_come_in_order(center, monkeypatch):  # noqa: F811
    db, _ = center
    s = get_settings()
    for name, cid in (("discord_welcome_channel_id", 11), ("discord_quote_channel_id", 12), ("discord_pricing_channel_id", 13),
                      ("discord_support_channel_id", 14), ("discord_status_channel_id", 15)):
        monkeypatch.setattr(s, name, cid)
    posts = {p.slug: p for p in dp.ensure(db) if p.slug}
    welcome, rules = posts["welcome"], posts["rules"]
    assert welcome.channel_id == rules.channel_id == 11 and welcome.position < rules.position
    text, problems = dp.check(db, welcome.kind, welcome.body)
    assert not problems and "1. In <#12>, run `/login`" in text and "- <#14> · open a ticket" in text and "- <#15> · open or paused" in text
    text, problems = dp.check(db, rules.kind, rules.body)
    assert not problems and "4. Keep <#12> for commands." in text and "only DM it sends on its own says your haul was delivered" in text
    assert posts["quote_terminal"].channel_id == 12


def test_every_message_can_be_renamed_and_the_list_follows_discords_channels(client, world):  # noqa: F811
    from types import SimpleNamespace
    from app.web.routes.discord_page import by_channel
    db = world[0]
    posts = dp.ensure(db)
    db.commit()
    built_in = next(p for p in posts if p.kind != dp.CUSTOM)
    page = client.get(f"/discord?id={built_in.id}").text
    assert 'name="name" value="' in page and "built-in</span>" not in page          # built-ins have the name box too
    client.post(f"/discord/messages/{built_in.id}", data={"csrf": "t", "action": "save", "name": "Pricing card", "body": built_in.body})
    db.expire_all()
    assert db.get(DiscordPost, built_in.id).name == "Pricing card"
    # grouped by channel in the server's order; inside a channel, posted ones in Discord's order, drafts last
    a, b, c, d = (SimpleNamespace(id=i, channel_id=ch, kind=dp.CUSTOM, message_id=m, position=pos)
                  for i, ch, m, pos in ((1, 20, 900, 0), (2, 10, None, 1), (3, 20, 500, 9), (4, None, None, 2)))
    groups = by_channel([a, b, c, d], [{"id": 10, "name": "welcome"}, {"id": 20, "name": "pricing"}], {}, {10: "welcome", 20: "pricing"})
    assert [g["name"] for g in groups] == ["welcome", "pricing", None]
    assert [p.id for p in groups[1]["posts"]] == [3, 1]


def test_variables_sit_in_a_right_drawer_and_the_bot_tab_drops_its_channel_table(client, world):  # noqa: F811
    page = client.get("/discord").text
    assert 'class="ore-panel dc-vars" id="dc-vars" aria-label="Variables" hidden' in page and "dc-vars-open" in page
    assert 'class="dc-chan' in page
    assert 'id="channels"' not in client.get("/discord/bot").text


def test_only_the_sidebar_nav_holds_the_mouse_wheel():
    """The sidebar's nav rules (scrolling, overscroll contain) once caught every nav inside any
    aside, so the wheel did nothing over the Discord channel list."""
    import pathlib
    import re
    css = (pathlib.Path(__file__).resolve().parents[1] / "app/web/static/app.css").read_text()
    assert not re.search(r"(^|[\s,])aside nav\b", css)
    assert "aside.side nav { scrollbar-width: thin; scrollbar-color: var(--line) transparent; overscroll-behavior: contain; }" in css
