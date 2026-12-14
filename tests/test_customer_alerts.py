"""Customer delivery alerts (a private message when we deliver their haul), the on/off switch
and role, and the pricing post the bot keeps in its channel."""
import asyncio

import discord
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import HaulCustomerDM, HaulDiscordUser
from app.services.hauling_v2 import customer_alerts, pricing_post
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import _contract, center  # noqa: F401 (fixture)

ALT = 9002


def _login(db, uid, character_id, on=True):
    db.add(HaulDiscordUser(discord_user_id=uid, character_id=character_id, character_name=f"Pilot {character_id}",
                           delivery_alerts=on))
    db.flush()


def _queued(db):
    return sorted((d.discord_user_id, d.title) for d in db.scalars(select(HaulCustomerDM)))


def test_a_delivered_courier_messages_the_sender_once(center):
    from app.services.contract_sync import ApplyResult, _queue_alerts
    db, _ = center
    _login(db, 111, 9001)
    c = _contract(db, 7001, status="finished", reward=50_000_000, collateral=2e9)
    _queue_alerts(db, ApplyResult(c, False, [("status", "in_progress", "finished")]))
    _queue_alerts(db, ApplyResult(c, False, [("status", "in_progress", "finished")]))   # a re-sync: no second one
    db.commit()
    assert _queued(db) == [(111, "📦 Your courier was delivered")]
    body = db.scalar(select(HaulCustomerDM.body))
    assert "A - Keepstar → C-N4OD - Keepstar" in body and "2.00B ISK" in body


def test_alts_logins_when_the_sender_has_none_and_never_a_whole_corp(center):
    from app.models import HaulGroupMember
    db, _ = center
    from app.services.hauling_v2 import customers
    g = customers.create_group(db, name="Regular")
    db.add_all([HaulGroupMember(group_id=g.id, kind="character", entity_id=9001),
                HaulGroupMember(group_id=g.id, kind="character", entity_id=ALT),
                HaulGroupMember(group_id=g.id, kind="corporation", entity_id=5001)])
    _login(db, 222, ALT)
    _login(db, 333, 7777)                      # someone else in corp 5001: not told
    db.flush()
    assert customer_alerts.recipients(db, 9001) == [222]


def test_switched_off_or_own_characters_get_nothing(center):
    from app.models import Character
    db, _ = center
    _login(db, 111, 9001, on=False)
    assert customer_alerts.recipients(db, 9001) == []
    db.add(Character(character_id=9003, name="Me", corporation_id=98000001))
    _login(db, 444, 9003)
    assert customer_alerts.recipients(db, 9003) == []          # it was you


def test_switching_off_drops_whats_queued_and_is_remembered_before_login(center):
    db, _ = center
    _login(db, 111, 9001)
    customer_alerts.queue_delivered(db, "courier:1", 9001, "t", "b")
    customer_alerts.set_on(db, 111, False)
    db.commit()
    assert db.scalar(select(HaulCustomerDM.status)) == "skipped"
    customer_alerts.set_on(db, 555, False, name="never-logged-in")   # chosen before /login: kept
    db.commit()
    assert not customer_alerts.is_on(db, 555) and customer_alerts.is_on(db, 999)


class _User:
    def __init__(self, uid, sent, refuse=False):
        self.uid, self.sent, self.refuse = uid, sent, refuse

    async def send(self, embed):
        if self.refuse:
            raise discord.Forbidden(type("R", (), {"status": 403, "reason": "Forbidden"})(), "Cannot send messages to this user")
        self.sent.append((self.uid, embed.title))


class _Bot:
    def __init__(self, refuse=()):
        self.sent, self.refuse = [], set(refuse)

    def is_ready(self):
        return True

    async def fetch_user(self, uid):
        return _User(uid, self.sent, uid in self.refuse)


def test_sending_within_budget_and_closed_dms_are_not_retried(center, monkeypatch):
    db, _ = center
    _login(db, 111, 9001)
    _login(db, 222, ALT)
    customer_alerts.queue_delivered(db, "courier:1", 9001, "📦 Your courier was delivered", "b")
    customer_alerts.queue_delivered(db, "courier:2", ALT, "📦 Your courier was delivered", "b")
    db.commit()
    customer_alerts._sent.clear()
    bot = _Bot(refuse={222})
    assert asyncio.run(customer_alerts.send_pending(bot)) == 1
    db.expire_all()
    assert bot.sent == [(111, "📦 Your courier was delivered")]
    assert dict(db.execute(select(HaulCustomerDM.discord_user_id, HaulCustomerDM.status)).all()) == {111: "sent", 222: "skipped"}
    # the hourly budget is the customers' own
    monkeypatch.setattr(get_settings(), "discord_customer_dms_per_hour", 1)
    customer_alerts.queue_delivered(db, "courier:3", 9001, "t", "b")
    db.commit()
    assert asyncio.run(customer_alerts.send_pending(bot)) == 0
    customer_alerts._sent.clear()


def test_login_gives_the_alerts_role_unless_switched_off(center, monkeypatch):
    from app.services.hauling_v2 import discord_sync
    db, _ = center
    s, calls = get_settings(), []

    class Http:
        async def edit_member(self, *a, **k):
            pass

        async def add_role(self, guild, user, role, *, reason=None):
            calls.append(("add", user, role))

        async def remove_role(self, guild, user, role, *, reason=None):
            calls.append(("remove", user, role))

    class Bot:
        http = Http()

        def is_ready(self):
            return True

    monkeypatch.setattr(s, "discord_guild_id", 100)
    monkeypatch.setattr(s, "discord_alerts_role_id", 400)
    assert "alerts" in asyncio.run(discord_sync.after_login(7, "Pilot", False, bot=Bot(), pilot=True))
    customer_alerts.set_on(db, 7, False)
    db.commit()
    assert "alerts removed" in asyncio.run(discord_sync.after_login(7, "Pilot", False, bot=Bot(), pilot=True))
    assert calls == [("add", 7, 400), ("remove", 7, 400)]


def test_pricing_post_takes_its_numbers_from_setup(center):
    from app.services.hauling_v2 import pricing
    db, _ = center
    s = pricing.load_settings(db)
    from dataclasses import replace
    pricing.save_settings(db, replace(s, collateral_free=25e9, courier_max_m3=340_000, courier_max_collateral=40e9))
    db.commit()
    t = pricing_post.text(db)
    assert "no fee up to **25b ISK**" in t and "Up to **340,000 m³** and **40b ISK**" in t
    assert "within 20 minutes" in t and len(t) < 2000          # one Discord message
    first = pricing_post.plan(db)["hash"]
    pricing.save_settings(db, replace(s, collateral_free=30e9))
    db.commit()
    p = pricing_post.plan(db)
    assert p["changed"] and p["hash"] != first and "**30b ISK**" in p["text"]


@pytest.mark.parametrize("v,out", [(25e9, "25b"), (1.5e9, "1.5b"), (500e6, "500m"), (2.25e12, "2.25t")])
def test_isk_is_written_short(v, out):
    assert pricing_post.isk(v) == out


def test_a_refused_post_says_why_on_setup_and_is_tried_again(center, monkeypatch):
    db, _ = center
    s = get_settings()
    monkeypatch.setattr(s, "discord_pricing_channel_id", 55)

    class Channel:
        def __init__(self, refuse):
            self.refuse = refuse

        async def send(self, content=None, **k):
            if self.refuse:
                raise discord.Forbidden(type("R", (), {"status": 403, "reason": "Forbidden"})(), {"code": 50001, "message": "Missing Access"})
            return type("M", (), {"id": 9})()

    class Bot:
        refuse = True

        def is_ready(self):
            return True

        def get_partial_messageable(self, cid):
            return Channel(self.refuse)

    bot = Bot()
    assert asyncio.run(pricing_post.sync(bot)) == ""
    db.expire_all()
    assert "View Channel, Send Messages and Embed Links" in pricing_post.plan(db)["error"]
    bot.refuse = False                                   # permission granted: the next check posts it
    assert asyncio.run(pricing_post.sync(bot)) == "posted"
    db.expire_all()
    assert pricing_post.plan(db)["error"] is None


def test_beta_badge_on_system_glows_like_the_others():
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "app/web/templates/partials/system_tiles.html").read_text()
    assert '<span class="beta-badge">Beta</span>' in t


def test_one_channel_failing_never_stops_the_others(center, monkeypatch):
    from app import discord_bot
    from app.services.hauling_v2 import status_board, tickets
    db, _ = center

    async def boom(*a, **k):
        raise RuntimeError("signs rate limit")

    async def fine(*a, **k):
        return "posted"
    monkeypatch.setattr(status_board, "sync", boom)
    monkeypatch.setattr(tickets, "ensure_board", fine)
    monkeypatch.setattr(customer_alerts, "ensure_board", fine)
    monkeypatch.setattr(pricing_post, "sync", fine)

    class Client:
        def is_ready(self):
            return True
    out = asyncio.run(discord_bot.bot_posts(Client()))
    assert out["Status"].startswith("failed: RuntimeError") and out["Alerts buttons"] == out["Pricing post"] == "posted"


def test_post_now_says_what_happened(client, monkeypatch):  # noqa: F811
    from app import discord_bot

    async def fake(client=None):
        return {"Status": "", "Tickets": "", "Alerts buttons": "posted", "Pricing post": "failed: Forbidden: 403"}
    monkeypatch.setattr(discord_bot, "bot_posts", fake)
    monkeypatch.setattr(get_settings(), "discord_freight_channel_id", 1)
    monkeypatch.setattr(get_settings(), "discord_pricing_channel_id", 2)
    r = client.post("/hauling-v2/setup/discord/posts", data={"csrf": "t"}, follow_redirects=True)
    assert "Alerts buttons: posted" in r.text and "Pricing post: failed: Forbidden: 403" in r.text
