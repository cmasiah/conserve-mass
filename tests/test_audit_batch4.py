"""Audit batch 4 (Hauling v2 and the Discord bot)."""
import asyncio

import pytest

OURS = 99000001


class Bot:
    """Stands in for the Discord client: remembers the role and nickname calls."""
    def __init__(self):
        self.calls = []
        bot = self

        class Http:
            async def edit_member(self, guild, user, nick=None, reason=None):
                bot.calls.append(("nick", user, nick))

            async def add_role(self, guild, user, role, reason=None):
                bot.calls.append(("add", user, role))

            async def remove_role(self, guild, user, role, reason=None):
                bot.calls.append(("remove", user, role))
        self.http = Http()

    def is_ready(self):
        return True


@pytest.fixture
def server(monkeypatch):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "discord_guild_id", 1)
    monkeypatch.setattr(s, "discord_pilot_role_id", 10)
    monkeypatch.setattr(s, "discord_cherry_role_id", 20)
    return Bot()


def _linked(db, monkeypatch, uid=7, cid=9001, alliance=OURS):
    from app.services.hauling_v2 import customers, linking
    monkeypatch.setattr(customers, "our_alliances", lambda _db: {OURS})
    linking.store(db, uid, "pilot#1", cid, "Pilot One", 5001, alliance)
    db.commit()


# ------------------------------------------------------------------ H1: who is still one of ours

def test_roles_follow_what_the_app_knows_now(db, server, monkeypatch):
    from app.services.hauling_v2 import customers, discord_quotes as dq, discord_sync, linking
    _linked(db, monkeypatch)
    assert dq.roles_for(db, 7) == ("Pilot One", True, False)
    assert asyncio.run(discord_sync.apply(7, bot=server)) == ["nickname", "pilot", "cherry removed"]
    assert dq.roles_for(db, 424242) == ("", False, False)                        # never logged in
    customers.set_discord_block(db, 7, True, "No.")                              # blocked: the roles come off
    db.commit()
    server.calls.clear()
    assert asyncio.run(discord_sync.apply(7, bot=server)) == ["pilot removed", "cherry removed"]
    assert ("remove", 7, 10) in server.calls and not [c for c in server.calls if c[0] == "nick"]
    customers.set_discord_block(db, 7, False)                                    # lifted: back on
    db.commit()
    assert "pilot" in asyncio.run(discord_sync.apply(7, bot=server))
    linking.unlink(db, 7)                                                        # unlinked: off again
    db.commit()
    assert asyncio.run(discord_sync.apply(7, bot=server)) == ["pilot removed", "cherry removed"]


def test_a_character_that_left_the_alliance_loses_quotes_and_roles(db, server, monkeypatch):
    from app.models import HaulDiscordUser
    from app.services.hauling_v2 import discord_quotes as dq, linking
    _linked(db, monkeypatch)
    _linked(db, monkeypatch, uid=8, cid=9002)
    asked = []

    async def affiliation(path, ids):
        asked.append((path, ids))
        return [{"character_id": 9001, "corporation_id": 6000, "alliance_id": 12345},      # moved out
                {"character_id": 9002, "corporation_id": 5001, "alliance_id": OURS}]       # still here
    monkeypatch.setattr(linking.esi, "post", affiliation)
    assert asyncio.run(linking.refresh_affiliations(bot=server)) == 1
    assert asked == [("/characters/affiliation", [9001, 9002])]                  # one call for everyone
    db.expire_all()
    gone = db.get(HaulDiscordUser, 7)
    assert (gone.corporation_id, gone.alliance_id) == (6000, 12345)
    assert ("remove", 7, 10) in server.calls and not [c for c in server.calls if c[1] == 8]   # only the one that moved
    no = dq.may_ask(db, 7, is_owner=False, public=True, link_ready=True)
    assert no is not None and no.outcome == dq.OUTSIDE
    assert dq.may_ask(db, 8, is_owner=False, public=True, link_ready=True) is None
    server.calls.clear()
    assert asyncio.run(linking.refresh_affiliations(bot=server)) == 0 and not server.calls   # nothing moved: no Discord calls

    async def down(path, ids):
        raise linking.esi.EsiError(503, "down")
    monkeypatch.setattr(linking.esi, "post", down)
    assert asyncio.run(linking.refresh_affiliations(bot=server)) == 0            # EVE down: nobody is touched


def test_an_outsider_who_logs_in_gets_no_roles(db, server, monkeypatch):
    from app.services.hauling_v2 import discord_sync
    _linked(db, monkeypatch, alliance=12345)
    assert asyncio.run(discord_sync.apply(7, bot=server)) == ["pilot removed", "cherry removed"]


# ------------------------------------------------------------------ H2: how often one account may ask

def test_quotes_and_janice_links_are_limited_per_account():
    from app.services.hauling_v2 import discord_quotes as dq
    assert (dq.QUOTE_LIMIT, dq.JANICE_LIMIT, dq.LIMIT_WINDOW) == (15, 5, 600)
    assert all(dq.allow("quote", 7, dq.QUOTE_LIMIT, now=100.0 + i) for i in range(15))
    assert not dq.allow("quote", 7, dq.QUOTE_LIMIT, now=120.0)                   # the sixteenth in ten minutes
    assert dq.allow("quote", 8, dq.QUOTE_LIMIT, now=120.0)                       # someone else is not held up
    assert dq.allow("quote", 7, dq.QUOTE_LIMIT, now=100.0 + 601)                 # the oldest has aged out
    assert all(dq.allow("janice", 7, dq.JANICE_LIMIT, now=100.0) for _ in range(5))
    assert not dq.allow("janice", 7, dq.JANICE_LIMIT, now=101.0)


def test_the_limit_is_the_reply_and_the_owner_is_never_limited(db, monkeypatch):
    from app.services.hauling_v2 import discord_quotes as dq
    monkeypatch.setattr(dq, "may_ask", lambda *a, **k: None)
    monkeypatch.setattr(dq, "QUOTE_LIMIT", 2)
    ask = lambda owner: dq.answer(db, discord_user_id=7, is_owner=owner, volume="not a number")   # noqa: E731
    assert "Volume must be" in ask(False).text and "Volume must be" in ask(False).text
    over = ask(False)
    assert over.text == dq.LIMIT_TEXT and not over.public
    assert "Volume must be" in ask(True).text                                    # the owner still gets through
    monkeypatch.setattr(dq, "JANICE_LIMIT", 0)
    dq.clear_limits()
    link = dq.answer(db, discord_user_id=7, kind="bulk", items="https://janice.e-351.com/a/AbCd12")
    assert link.text == dq.JANICE_LIMIT_TEXT                                     # no call was spent on the key


# ------------------------------------------------------------------ H3, H4

def test_a_blocked_account_gets_no_ticket(db, monkeypatch):
    from app.config import get_settings
    from app.services.hauling_v2 import customers, tickets
    monkeypatch.setattr(get_settings(), "discord_support_channel_id", 900)
    customers.set_discord_block(db, 7, True, "No.")
    db.commit()
    with pytest.raises(tickets.TicketError, match="aren't available"):
        asyncio.run(tickets.open_for(object(), 7, "name", None))


def test_the_markup_never_uses_a_key_from_the_source(monkeypatch):
    import hashlib
    import hmac

    from app.config import get_settings
    from app.services.hauling_v2 import customers
    monkeypatch.setattr(get_settings(), "session_secret", "")
    got = customers.markup_for(0.05, 0.15, 7, "A", "B")
    old = hmac.new(b"hv2-markup", b"7:a|b", hashlib.sha256).digest()
    assert 0.05 <= got <= 0.15 and got != 0.05 + 0.10 * (int.from_bytes(old[:8], "big") / 2 ** 64)
    assert got == customers.markup_for(0.05, 0.15, 7, "B", "A")                  # still the same every time it is asked
