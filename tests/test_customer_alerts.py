"""Customer delivery alerts (a private message when we deliver their haul), the on/off switch
and role, (The channel messages are tested in test_discord_page.py.)"""
import asyncio

import discord
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import HaulCustomerDM, HaulDiscordUser
from app.services.hauling_v2 import customer_alerts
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
    assert _queued(db) == [(111, "📦 Contract complete")]
    import json
    dm = db.scalar(select(HaulCustomerDM))
    fields = {f[0]: f[1] for f in json.loads(dm.fields)}
    assert dm.body == "### A - Keepstar → C-N4OD - Keepstar" and fields["Collateral"] == "2.00B ISK"
    assert "Hauls completed:  1" in fields["Your stats to date"] and "Volume" in fields and "Reward" in fields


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








def test_beta_badge_on_system_glows_like_the_others():
    from pathlib import Path
    t = (Path(__file__).resolve().parents[1] / "app/web/templates/partials/system_tiles.html").read_text()
    assert '<span class="beta-badge">Beta</span>' in t


# ------------------------------------------------------------------ picked up: only for those who ask

def test_pick_up_alerts_are_off_until_a_customer_asks_and_carry_a_link_to_follow_it(center, monkeypatch):
    import json
    from app.services.contract_sync import ApplyResult, _queue_alerts
    monkeypatch.setattr(get_settings(), "link_base_url", "http://haul.example.test", raising=False)
    monkeypatch.setattr(get_settings(), "link_client_id", "id", raising=False)
    monkeypatch.setattr(get_settings(), "link_client_secret", "s", raising=False)
    db, _ = center
    _login(db, 111, 9001)
    c = _contract(db, 7101, status="in_progress", reward=40_000_000)
    _queue_alerts(db, ApplyResult(c, False, [("status", "outstanding", "in_progress")]))
    db.commit()
    assert _queued(db) == []                                                  # off by default: nothing
    customer_alerts.set_on(db, 111, True, kind="pickup")
    db.commit()
    assert customer_alerts.is_on(db, 111, "pickup") and customer_alerts.is_on(db, 111)
    _queue_alerts(db, ApplyResult(c, False, [("status", "outstanding", "in_progress")]))
    _queue_alerts(db, ApplyResult(c, False, [("status", "outstanding", "in_progress")]))   # a re-sync: no second one
    db.commit()
    assert _queued(db) == [(111, "🚚 Picked up")]
    dm = db.scalar(select(HaulCustomerDM))
    assert dm.ref == "pickup:courier:7101:111" and dm.body == "### A - Keepstar → C-N4OD - Keepstar"
    sign = json.loads(dm.fields)[-1][1]
    assert sign == "[Follow it on the site](http://haul.example.test/order/c7101)"
    # switching pick-ups off drops a waiting pick-up DM but never a delivery one
    d = _contract(db, 7102, status="finished")
    _queue_alerts(db, ApplyResult(d, False, [("status", "in_progress", "finished")]))
    db.commit()
    customer_alerts.set_on(db, 111, False, kind="pickup")
    db.commit()
    states = {x.ref.split(":")[0]: x.status for x in db.scalars(select(HaulCustomerDM))}
    assert states == {"pickup": "skipped", "courier": "pending"} and customer_alerts.is_on(db, 111)


def test_a_bulk_job_says_picked_up_once_at_its_first_collection(center):
    from app.services.contract_sync import ApplyResult, _queue_alerts
    db, job = center
    who = job.issuer_id
    db.add(HaulDiscordUser(discord_user_id=222, character_id=who, character_name="Bulk", pickup_alerts=True))
    db.flush()
    first, second = job.contracts[0], job.contracts[-1]
    for c in (first, second):
        c.status = "finished"
        _queue_alerts(db, ApplyResult(c, False, [("status", "outstanding", "finished")]))
    db.commit()
    dms = list(db.scalars(select(HaulCustomerDM)))
    assert [(d.discord_user_id, d.title, d.ref) for d in dms] == [(222, "🚚 Picked up", f"pickup:bulk:{job.id}:222")]


def test_the_alerts_buttons_have_a_pick_up_row_and_the_live_message_is_refreshed_to_show_it():
    from app.discord_bot import AlertsView
    from app.services import discord_posts as dp

    async def build():
        return AlertsView()
    ids = [b.custom_id for b in asyncio.run(build()).children]
    assert ids == ["cm:alerts:delivery:on", "cm:alerts:delivery:off", "cm:alerts:pickup:on", "cm:alerts:pickup:off"]
    assert dp._digest(dp.ALERTS, 1, "x") != __import__("hashlib").sha1(b"alerts|1|x").hexdigest()[:16]
    assert "Pick-up alerts are **off**" in customer_alerts.state_text(True, False)


def test_a_trusted_customer_record_lets_its_corps_bulk_contracts_in_by_themselves(center):
    """Trusting a record in the customer hub is enough: a corp contract from its alt corp, or a
    character in that corp, comes in without being on the old bulk requester list."""
    from types import SimpleNamespace as NS
    from app.models import HaulGroupMember
    from app.services import bulk
    from app.services.hauling_v2 import customers
    db, _ = center
    g = customers.create_group(db, name="Drezi")
    db.add_all([HaulGroupMember(group_id=g.id, kind="character", entity_id=7101),
                HaulGroupMember(group_id=g.id, kind="corporation", entity_id=7201)])
    other = customers.create_group(db, name="Someone else")
    db.add(HaulGroupMember(group_id=other.id, kind="character", entity_id=7102))   # in 7201, own record, not trusted
    db.flush()
    corp_c = NS(customer=None, for_corporation=True, issuer_corp_id=7201, issuer_id=7103)
    char_c = NS(customer=None, for_corporation=False, issuer_corp_id=7201, issuer_id=7104)
    own_c = NS(customer=None, for_corporation=False, issuer_corp_id=7201, issuer_id=7102)
    assert not bulk.is_authorized(corp_c, bulk._allowed(db))
    g.trusted = True
    db.flush()
    allowed = bulk._allowed(db)
    assert allowed and bulk.is_authorized(corp_c, allowed) and bulk.is_authorized(char_c, allowed)
    assert not bulk.is_authorized(own_c, allowed)                          # their own record says no


def test_a_record_with_a_cherry_character_who_only_signed_in_on_the_site_prices_as_cherry(center):
    from app.models import EntityName, HaulGroupMember, HaulWebCustomer
    from app.services.hauling_v2 import customers
    db, _ = center
    db.add(EntityName(entity_id=7301, name="Cherry Defence Shipyards", category="corporation"))
    db.add(HaulWebCustomer(character_id=7111, character_name="Drezi", corporation_id=7301))
    g = customers.create_group(db, name="Drezi")
    db.add_all([HaulGroupMember(group_id=g.id, kind="character", entity_id=7111),
                HaulGroupMember(group_id=g.id, kind="corporation", entity_id=7202)])
    db.flush()
    assert customers._group_is_cherry(db, g)


def test_a_cherry_member_who_signs_in_is_a_customer_at_once(center):
    """No alt corp needed: a Cherry character who signs in on the site gets a record of their
    own (priced automatically, so Cherry). Anyone else waits in Unassigned for you."""
    from app.models import EntityName
    from app.services.hauling_v2 import customers, hub, portal
    db, _ = center
    db.add(EntityName(entity_id=7401, name="Cherry Defence Shipyards", category="corporation"))
    db.flush()
    portal.remember(db, 7501, "Cherry Pilot", 7401, None)
    portal.remember(db, 7502, "Outsider", 7402, None)
    g = customers.group_of(db, "character", 7501, 7401)
    assert g is not None and customers._group_is_cherry(db, g)
    assert customers.group_of(db, "character", 7502, 7402) is None
    portal.remember(db, 7501, "Cherry Pilot", 7401, None)                   # signing in again: still one
    assert len([m for m in g.members]) == 1
    names = {r["name"] for r in hub.overview(db)["inbox"]["site"]}
    assert "Outsider" in names and "Cherry Pilot" not in names


# ------------------------------------------------------------------ the totals and who took it

def _stats(db):
    """The stats block of the newest queued message, as {line name: value}."""
    import json
    dm = db.scalars(select(HaulCustomerDM).order_by(HaulCustomerDM.id.desc())).first()
    block = {f[0]: f[1] for f in json.loads(dm.fields)}["Your stats to date"]
    return {k.strip(): v.strip() for k, v in (ln.split(":", 1) for ln in block.strip("`\n").split("\n"))}


def _contracted_back(db, job):
    from app.models import BulkReturn
    for c in job.live:
        c.status = "finished"
    db.add(BulkReturn(contract_id=900 + job.id, job_id=job.id, how="code", status="outstanding", items_loaded=True))
    db.flush()
    db.refresh(job)


def test_the_totals_are_the_whole_customers_and_count_the_haul_the_message_is_about(center):
    """A character who contracts personally and is linked to a customer with other hauls: the
    message totals that customer, not just what this one character sent, and the bulk job it
    announces (contracted back, not accepted yet) is in, at no ISK paid so far."""
    from app.models import Contract, HaulGroupMember
    from app.services.hauling_v2 import customers
    db, job = center
    _login(db, 222, job.issuer_id)
    _contracted_back(db, job)
    assert customer_alerts.bulk_delivered(db, job) == 1                   # a customer of one: their own haul alone
    assert _stats(db) == {"Hauls sent": "1", "Hauls completed": "1", "Total volume": "420,000 m³",
                          "Total ISK paid": "0 ISK", "Total collateral": "0 ISK"}
    db.query(HaulCustomerDM).delete()
    g = customers.group_of(db, "character", job.issuer_id)                  # now linked with the main, who has history
    db.add(HaulGroupMember(group_id=g.id, kind="character", entity_id=9001))
    done = db.get(Contract, 1)                                              # the main's courier: 100k m³ for 60M, 2B collateral
    done.status, done.collateral_isk = "finished", 2e9
    _contract(db, 71, frm=102, to=104, volume=50_000, reward=30_000_000)    # and one still open
    db.commit()
    db.expire_all()
    assert customer_alerts.bulk_delivered(db, job) == 1
    assert _stats(db) == {"Hauls sent": "3", "Hauls completed": "2", "Total volume": "520,000 m³",
                          "Total ISK paid": "60.00M ISK", "Total collateral": "2.00B ISK"}
    # the main's own courier message says the same
    db.query(HaulCustomerDM).delete()
    _login(db, 111, 9001)
    customer_alerts.courier_delivered(db, done)
    assert _stats(db)["Hauls completed"] == "2" and _stats(db)["Total volume"] == "520,000 m³"


def test_completed_by_names_whoever_accepted_even_a_corporation(center, monkeypatch):
    from app.models import Character, EntityName
    db, _ = center
    monkeypatch.setattr(get_settings(), "discord_owner_user_id", 4242)
    db.add_all([Character(character_id=8001, name="Boss", corporation_id=98000001),
                EntityName(entity_id=98000777, name="Alt Corp", category="corporation")])
    db.flush()
    assert customer_alerts._completed_by(db, 8001) == "Boss (<@4242>)"
    assert customer_alerts._completed_by(db, 98000777) == "Alt Corp (<@4242>)"     # accepted for the corp
    assert customer_alerts._completed_by(db, 123456) == "<@4242>" and customer_alerts._completed_by(db, None) == "<@4242>"


def test_a_sent_message_shows_your_name_where_you_are_mentioned(center, client, monkeypatch):  # noqa: F811
    """The pop-up of a sent DM draws <@you> with your Discord name once the app knows it (the
    customer sees the mention the same way), and @user for anyone it doesn't know."""
    from pathlib import Path
    db, _ = center
    monkeypatch.setattr(get_settings(), "discord_owner_user_id", 4242)
    db.add(HaulCustomerDM(ref="bulk:1:555", discord_user_id=555, title="t", body="b", status="sent",
                          fields='[["Completed by", "<@4242>", true]]'))
    db.commit()
    dm = db.scalar(select(HaulCustomerDM))
    assert "data-dc-users=\"{}\"" in client.get(f"/discord/dm/{dm.id}/window").text     # not known yet: stays @user
    db.add(HaulDiscordUser(discord_user_id=4242, discord_name="nyxx"))
    db.commit()
    pop = client.get(f"/discord/dm/{dm.id}/window").text
    assert "data-dc-users=\"{&#34;4242&#34;: &#34;nyxx&#34;}\"" in pop
    js = Path("app/web/static/discord-md.js").read_text()
    assert "users[id] || 'user'" in js and "dataset.dcUsers" in js


def test_a_sender_nobody_linked_gets_what_they_or_their_corp_sent(center):
    """No customer record: a personal sender's own hauls; a contract sent for a corporation
    totals what was sent for that corporation, by anyone in it."""
    import json
    from app.models import Contract
    db, _ = center
    mine = db.get(Contract, 2)                                              # Second, corp 5002: personal, finished
    mine.status = "finished"
    for cid, issuer in ((81, 9002), (82, 9012)):                            # two pilots sending for corp 5002
        c = _contract(db, cid, issuer=issuer, name=f"P{issuer}", corp=5002, frm=102, to=104, volume=10_000, reward=5_000_000,
                      status="finished")
        c.raw_json = json.dumps({"for_corporation": True})
    db.flush()
    assert customer_alerts.stats_for(db, ("char", 9002), 9002, 5002) == {
        "sent": 1, "done": 1, "m3": 150_000, "paid": 70_000_000, "collateral": 0.0}
    assert customer_alerts.stats_for(db, ("corp", 5002), 9012, 5002) == {
        "sent": 2, "done": 2, "m3": 20_000, "paid": 10_000_000, "collateral": 0.0}
