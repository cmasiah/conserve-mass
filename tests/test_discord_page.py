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
    assert [p.kind for p in posts][:4] == list(dp.BUILTINS) and [p.name for p in posts[4:]] == ["How to make a contract", "Quote terminal"]
    assert _post(db, dp.PRICING).message_id == 4242                             # edited, not posted twice
    assert "{collateral_free}" in _post(db, dp.PRICING).live_body
    assert len(dp.ensure(db)) == 6                                              # once


def test_built_ins_post_themselves_and_follow_their_variables(world):
    db, bot = world
    done = _go(dp.refresh(bot))
    assert done == {"Pricing and how it works": "Posted", "Alerts buttons": "Posted"}           # their channels are set
    pricing, alerts = _post(db, dp.PRICING), _post(db, dp.ALERTS)
    assert bot.messages[pricing.message_id][0] == 55 and bot.messages[alerts.message_id][2] == "AlertsView"
    assert _go(dp.refresh(bot)) == {}                                           # nothing changed: left alone
    _save_pricing(db, collateral_free=30e9)
    assert _go(dp.refresh(bot)) == {"Pricing and how it works": "Updated in Discord"}
    assert "no fee up to **30b ISK**" in bot.messages[pricing.message_id][1]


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
    for tab in ("Messages", "Customers", "Quotes", "Notifications", "Bot", "Logs"):
        assert f">{tab}</a>" in page
    assert "Pricing and how it works" in page and "How to make a contract" in page and "{collateral_free}" in page
    assert 'data-insert="{collateral_free}"' in page and "Type a name in braces" in page
    assert 'href="/discord" class="nav-item active"' in page and "bt-eyes" in page            # Services → Discord, the little bot
    assert client.get("/hauling-v2/setup").status_code == 200
    for url in ("/discord/customers", "/discord/quotes", "/discord/notifications", "/discord/bot", "/discord/logs"):
        assert client.get(url).status_code == 200, url
    assert 'href="/discord/notifications" class="nav-item active"' in client.get("/discord/notifications").text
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


def test_the_contract_instructions_come_ready_to_post(center):  # noqa: F811
    db, _ = center
    posts = dp.ensure(db)
    help_ = next(p for p in posts if p.name == "How to make a contract")
    text, problems = dp.check(db, help_.kind, help_.body)
    assert not problems and "## :package: Courier contracts" in text and "Days to complete   7" in text
    assert "strictly at the sender's risk" in text and help_.message_id is None          # posts when you press Post


def test_the_quote_terminal_follows_the_courier_limits_and_a_deleted_starter_stays_gone(center):  # noqa: F811
    db, _ = center
    _save_pricing(db, courier_max_m3=340_000, courier_max_collateral=40e9)
    qt = next(p for p in dp.ensure(db) if p.name == "Quote terminal")
    text, problems = dp.check(db, qt.kind, qt.body)
    assert not problems and qt.channel_id is None and len(text) < 2000
    assert "one courier, up to 340,000 m³" in text and "*Collateral is at most 40b*" in text
    db.delete(qt)
    db.commit()
    assert not [p for p in dp.ensure(db) if p.name == "Quote terminal"]
