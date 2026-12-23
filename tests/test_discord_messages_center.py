"""Discord → Messages, the bot's command centre: replies and private messages written on the
page (with their own variables), announcements the bot posts as itself, and the bar of status
across the top."""
import asyncio
from types import SimpleNamespace

import pytest

from app.services.hauling_v2 import bot_texts
from tests.test_assets import client  # noqa: F401
from tests.test_discord_page import world  # noqa: F401
from tests.test_hauling_v2_center import center  # noqa: F401

T = {"csrf": "t"}


def test_a_line_whose_variables_are_all_empty_is_left_out():
    text, unknown = bot_texts.fill("**Route:** {route}\n**Collateral:** {collateral}\nDone.", {"route": "A → B", "collateral": ""})
    assert text == "**Route:** A → B\nDone." and unknown == []
    one, _ = bot_texts.fill("Not now. {note} {back_on}", {"note": "", "back_on": "Back 3 January."})
    assert one == "Not now. Back 3 January."                      # a one-line reply keeps its words, tidied
    _, unknown = bot_texts.fill("Hi {nope} {{literal}}", {})
    assert unknown == ["nope"]


def test_the_delivery_dm_uses_your_wording(db, monkeypatch):
    from datetime import datetime, timezone
    from app.services.hauling_v2 import customer_alerts
    bot_texts.save(db, "dm_courier", "Delivered {volume} for {customer}.\n**Collateral:** {collateral}", "✅ Done",
                   signoff="{quip} Thanks!", fields="Volume = {volume}\nReward = {reward}\nCollateral = {collateral|None}\n---\nYour stats to date = {stats} [wide]")
    bot_texts.save_quips(db, "Mass conserved.")
    db.commit()
    queued = []
    monkeypatch.setattr(customer_alerts, "queue_delivered", lambda d, ref, cid, title, body, fields=None, **kw: queued.append((title, body, fields)) or 1)
    c = SimpleNamespace(contract_id=1, issuer_id=5, from_name="Gotime Industries", volume_m3=250000, collateral_isk=0, reward_isk=40e6,
                        acceptor_id=None, date_issued=datetime(2026, 12, 1, tzinfo=timezone.utc), date_completed=datetime(2026, 12, 1, 19, 8, tzinfo=timezone.utc),
                        start_location=SimpleNamespace(name="A"), end_location=SimpleNamespace(name="B"))
    customer_alerts.courier_delivered(db, c)
    (title, body, fields), = queued
    assert title == "✅ Done" and body == "Delivered 250,000 m³ for Gotime Industries."
    names = [f[0] for f in fields]
    assert names == ["Volume", "Reward", "Collateral", "\u200b"]                   # time row switched off; no stats for a stand-in
    assert fields[-1][1] == "Mass conserved. Thanks!" and fields[2][1] == "None"


def test_a_delivery_card_has_three_to_a_row_then_stats_then_the_sign_off(db):
    got = bot_texts.check("dm_courier", bot_texts.TEXTS["dm_courier"].body, bot_texts.TEXTS["dm_courier"].title)
    names = [f[0] for f in got["fields"]]
    assert names[:5] == ["Volume", "Reward", "Collateral", "Time to complete", "Completed by"]
    assert names[5] == "\u200b" and names[6] == "Your stats to date" and got["fields"][6][1].startswith("```")
    assert "Conserve Mass" in got["fields"][-1][1] and got["text"].startswith("### ")
    assert bot_texts.quip(db, "courier:1") == bot_texts.quip(db, "courier:1") in bot_texts.QUIPS   # the same delivery, the same phrase
    assert len({bot_texts.quip(db, f"courier:{i}") for i in range(40)}) > 5                         # and they vary


def test_replies_saved_the_old_way_still_count_until_saved_here(db):
    from app.services import jump
    from app.services.hauling_v2 import customers
    jump._set_json(db, customers.REPLIES_KEY, {"unlinked": "Old wording."})
    jump._set_json(db, customers.BLOCK_MESSAGE_KEY, "Old block.")
    db.commit()
    assert customers.reply(db, "unlinked") == "Old wording." and customers.default_block_message(db) == "Old block."
    assert bot_texts.is_edited(db, "unlinked")
    bot_texts.save(db, "unlinked", bot_texts.TEXTS["unlinked"].body)          # the built-in again: the edit goes
    db.commit()
    assert customers.reply(db, "unlinked") == bot_texts.TEXTS["unlinked"].body and not bot_texts.is_edited(db, "unlinked")
    assert "unlinked" not in (customers._json(db, customers.REPLIES_KEY, {}) or {})


def test_paused_orders_answer_with_the_not_taking_orders_text(db):
    from app.services.hauling_v2 import status_board
    status_board.set_orders(db, "paused", "Holiday.", "2026-12-28")
    bot_texts.save(db, "orders_paused", "Closed. {note} {back_on}")
    db.commit()
    assert status_board.paused_reply(db) == "Closed. Holiday. Back 28 December."


@pytest.mark.parametrize("sel", ["announce", "status", "text:dm_courier", "text:orders_paused", "text:blocked", "post:1", "nonsense"])
def test_every_view_of_messages_renders(client, world, sel):  # noqa: F811
    page = client.get(f"/discord?sel={sel}").text
    assert 'class="dc-cmd"' in page and 'id="settings"' in page and "Direct messages" in page and "Bot replies" in page
    assert "<p>" not in page and "<p " not in page


def test_saving_a_reply_on_the_page_and_going_back_to_built_in(client, world):  # noqa: F811
    db = world[0]
    r = client.post("/discord/texts/jammed", data={**T, "body": "No cyno in {system}: {why}."}, follow_redirects=False)
    assert r.headers["location"] == "/discord?sel=text:jammed"
    db.expire_all()
    assert bot_texts.render(db, "jammed", {"system": "Y-2ANO", "why": "incursion"})[1] == "No cyno in Y-2ANO: incursion."
    page = client.get("/discord?sel=text:jammed").text
    assert ">Edited</i>" in page and "Back to built-in" in page
    bad = client.post("/discord/texts/jammed", data={**T, "body": "Hi {route}"}).text
    assert "Not a variable here: {route}" in bad
    client.post("/discord/texts/jammed", data={**T, "action": "reset"})
    db.expire_all()
    assert not bot_texts.is_edited(db, "jammed")
    assert client.post("/discord/texts/jammed", data={"body": "x"}).status_code in (400, 403)


class _Msg:
    def __init__(self, mid):
        self.id = mid


class _Channel:
    def __init__(self, log):
        self.log = log

    async def send(self, **kw):
        self.log.append(("send", kw))
        return _Msg(777)

    def get_partial_message(self, mid):
        log = self.log

        class P:
            async def edit(self, **kw):
                log.append(("edit", mid, kw))
        return P()


def test_an_announcement_is_posted_as_the_bot_kept_and_can_be_edited_or_taken_down(db, monkeypatch):
    from app.services import discord_posts as dp
    from app.services.hauling_v2 import announce
    monkeypatch.setattr(announce, "get_settings", lambda: SimpleNamespace(discord_announcements_channel_id=42, discord_guild_id=9,
                                                                          discord_alerts_role_id=55))
    log, deleted = [], []
    bot = SimpleNamespace(is_ready=lambda: True, get_partial_messageable=lambda cid: _Channel(log))

    async def fake_delete(_bot, ch, mid):
        deleted.append((ch, mid))
    monkeypatch.setattr(dp, "_delete", fake_delete)
    ok, said = asyncio.run(announce.send("Holiday", "Orders pause **soon**.", "alerts", "card", bot=bot))
    assert ok and said == "Announced"
    kind, kw = log[0]
    assert kind == "send" and kw["content"] == "<@&55>" and kw["embeds"][0].title == "Holiday"
    assert kw["embeds"][0].description == "Orders pause **soon**." and kw["allowed_mentions"].roles
    db.expire_all()
    sent = announce.history(db)[0]
    assert sent["message_id"] == 777 and sent["url"] == "https://discord.com/channels/9/42/777"
    assert announce.draft(db)["body"] == ""                                   # sent: the draft is cleared
    ok, said = asyncio.run(announce.send("Holiday", "Changed.", "none", "plain", edit_id=sent["id"], bot=bot))
    assert ok and said == "Updated in Discord" and log[-1][0] == "edit" and log[-1][2]["content"] == "## Holiday\nChanged."
    ok, said = asyncio.run(announce.remove(sent["id"], bot=bot))
    db.expire_all()
    assert ok and deleted == [(42, 777)] and announce.history(db)[0]["removed"] and announce.history(db)[0]["message_id"] is None


def test_an_announcement_with_nowhere_to_go_is_kept_as_a_draft(db, monkeypatch):
    from app.services.hauling_v2 import announce
    monkeypatch.setattr(announce, "get_settings", lambda: SimpleNamespace(discord_announcements_channel_id=None, discord_guild_id=9,
                                                                          discord_alerts_role_id=None))
    ok, said = asyncio.run(announce.send("", "Hello all", "none", "card", bot=SimpleNamespace(is_ready=lambda: True)))
    db.expire_all()
    assert not ok and "DISCORD_ANNOUNCEMENTS_CHANNEL_ID" in said and announce.draft(db)["body"] == "Hello all"


def test_the_bot_tab_is_gone_and_its_settings_are_on_messages(client, world):  # noqa: F811
    page = client.get("/discord").text
    assert ">Bot</a>" not in page and "From .env" in page and 'action="/hauling-v2/setup/janice"' in page
    assert 'id="dc-st-pop"' in page and 'action="/hauling-v2/setup/orders"' in page   # the Discord card's orders popout


def test_haul_phrases_and_the_card_switches_are_saved_on_the_page(client, world):  # noqa: F811
    db = world[0]
    assert "Bridged, jumped, docked, done." in client.get("/discord?sel=quips").text
    client.post("/discord/quips", data={**T, "quips": "One.\n\n  Two.  \n"})
    db.expire_all()
    assert bot_texts.quips(db) == ["One.", "Two."] and bot_texts.quip(db, "x") in ("One.", "Two.")
    client.post("/discord/quips", data={**T, "action": "reset"})
    db.expire_all()
    assert bot_texts.quips(db) == list(bot_texts.QUIPS)
    # the fields are written: saved, and the preview follows
    mine = "Hauled = {volume}\nPaid = {reward} [wide]\nCollateral = {collateral|none posted}"
    client.post("/discord/texts/dm_courier", data={**T, "title": "Done", "body": "### {route}", "signoff": "o7", "fields": mine})
    db.expire_all()
    assert bot_texts.current(db, "dm_courier")["fields"] == mine and bot_texts.is_edited(db, "dm_courier")
    pv = client.post("/discord/texts/dm_courier/preview", data={**T, "title": "Done", "body": "x", "signoff": "o7 {quip}",
                                                                "fields": mine + "\nnot a field\nOops = {nope}"}).json()
    assert [f[0] for f in pv["fields"][:4]] == ["Hauled", "​", "​", "Paid"] and pv["fields"][3][2] is False
    assert pv["fields"][4][:2] == ["Collateral", "5.90B ISK"] and pv["fields"][-1][1].startswith("o7 ")
    assert "Not a field (write Name = {value}): not a field" in pv["problems"] and "Not a variable here: {nope}" in pv["problems"]
    page = client.get("/discord?sel=text:dm_courier").text
    assert 'name="fields"' in page and "Hauled = {volume}" in page
    # an older edit that switched the stats row off keeps it off
    from app.services.jump import _set_json
    _set_json(db, bot_texts.KEY, {"dm_bulk": {"off": ["stats"]}})
    db.commit()
    assert "{stats}" not in bot_texts.current(db, "dm_bulk")["fields"] and "{time}" in bot_texts.current(db, "dm_bulk")["fields"]


def test_the_dm_goes_out_as_a_card_with_its_fields():
    from app.services.hauling_v2.customer_alerts import card
    e = card("📦 Contract complete", "### A → B", [["Volume", "1 m³", True], ["​", "Thanks!", False]])
    assert e.title == "📦 Contract complete" and e.description == "### A → B"
    assert [(f.name, f.value, f.inline) for f in e.fields] == [("Volume", "1 m³", True), ("​", "Thanks!", False)]
    assert e.footer.text == "Switch these off with /alerts."
    old = card("t", "b")                                           # queued before cards had fields
    assert old.description.endswith("-# Switch these off with /alerts.") and not old.fields


def _note(db, i, kind, days_ago, status="sent"):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Notification
    at = utcnow() - timedelta(days=days_ago, minutes=i)
    db.add(Notification(ref=f"r{i}", kind=kind, title=f"Alert {i}", status=status, attempts=1, created_at=at,
                        sent_at=at if status == "sent" else None))


def test_logs_count_your_dms_by_kind_for_alert_fatigue(client, world):  # noqa: F811
    db = world[0]
    for i in range(12):
        _note(db, i, "new_contract", 0.1)
    for i in range(12, 15):
        _note(db, i, "expiring", 3)
    _note(db, 15, "expiring", 3, status="dropped")                     # a muted issuer: held back
    _note(db, 16, "new_contract", 10)                                 # older than a week
    db.commit()
    page = client.get("/discord/logs").text
    from app.web.routes.discord_page import _alert_load
    from app.db import utcnow
    load = _alert_load(db, utcnow())
    assert load["total7"] == 15 and load["total24"] == 12 and load["muted7"] == 1
    assert [(k["kind"], k["n7"]) for k in load["kinds"]] == [("new_contract", 12), ("expiring", 3)]
    assert sum(d["n"] for d in load["days"]) == 16 and len(load["days"]) == 14
    assert "New courier or bulk job received" in page and "80%" in page and "Latest 17" in page


def test_old_dms_are_forgotten_but_waiting_ones_kept(db):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import HaulCustomerDM, Notification
    from app.services import notifier
    from app.services.hauling_v2 import customer_alerts
    _note(db, 1, "new_contract", 40)
    _note(db, 2, "new_contract", 40, status="pending")
    _note(db, 3, "new_contract", 5)
    old = utcnow() - timedelta(days=100)
    db.add(HaulCustomerDM(ref="courier:1:9", discord_user_id=9, title="t", body="b", status="sent", attempts=1, created_at=old))
    db.add(HaulCustomerDM(ref="courier:2:9", discord_user_id=9, title="t", body="b", status="sent", attempts=1, created_at=utcnow()))
    db.commit()
    assert notifier.prune(db) == 1 and customer_alerts.prune(db) == 1
    db.commit()
    from sqlalchemy import select
    assert sorted(db.scalars(select(Notification.ref))) == ["r2", "r3"]
    assert list(db.scalars(select(HaulCustomerDM.ref))) == ["courier:2:9"]


def test_the_top_bar_is_two_cards_and_orders_live_in_the_discord_card(client, world):  # noqa: F811
    """Orders folded into the Discord card, which wears their colour; Open / Slow / Paused only open
    a popout (note, back on, Save status): nothing is sent until Save status."""
    import re
    from app.services.hauling_v2 import status_board
    db = world[0]
    page = client.get("/discord").text
    bar = page[page.index('class="dc-cmd"'):page.index("</section>", page.index('class="dc-cmd"'))]
    assert len(re.findall(r'class="dc-tile[ "]', bar)) == 2 and ">Discord</span>" in bar and "Refresh now" in bar
    assert ">Orders</span>" in bar and "Janice no key" in bar and "dc-tile-orders" not in bar
    assert 'class="dc-tile dc-tile-bot dc-st-open"' in bar
    seg = bar[bar.index('class="dc-seg"'):bar.index("</span>", bar.index('class="dc-seg"'))]
    assert 'type="submit"' not in seg and seg.count('data-status="') == 3        # buttons open the popout, never post
    pop = bar[bar.index('id="dc-st-pop"') - 200:bar.index("</form>", bar.index('id="dc-st-pop"'))]
    assert " hidden>" in pop and 'name="note"' in pop and 'name="back"' in pop and ">Save status</button>" in pop
    assert 'name="keep"' not in pop                                            # Save status sends the note and date as typed
    for state in ("slow", "paused"):
        status_board.set_orders(db, state, "", ""); db.commit()
        assert f'class="dc-tile dc-tile-bot dc-st-{state}"' in client.get("/discord").text
    css = open("app/web/static/css/discord.css").read()
    assert ".dc-st-slow { --st: #facc15;" in css and ".dc-st-paused { --st: var(--red);" in css


def test_the_status_channel_has_no_second_orders_form(client, world):  # noqa: F811
    page = client.get("/discord?sel=status").text
    assert page.count('action="/hauling-v2/setup/orders"') == 1               # the card's popout only


def test_the_preview_is_a_drawer_that_stays_open_across_channels(client, world):  # noqa: F811
    """'As Discord shows it' is a drawer on the right on every editor; unlike the other drawers it
    isn't closed by a click elsewhere, and it's remembered as you move between messages."""
    for url in ("/discord", "/discord?sel=announce", "/discord?sel=text:dm_courier", "/discord?sel=text:jammed"):
        page = client.get(url).text
        assert page.count('id="dc-prev"') == 1 and 'class="dc-pane dc-prev"' in page and "dc-prev-x" in page, url
    assert 'id="dc-prev"' not in client.get("/discord?sel=quips").text          # nothing to preview there
    js = open("app/static/discord-editor.js".replace("app/static", "app/web/static")).read()
    drawer = js[js.index("The Preview drawer"):]
    assert "localStorage" in drawer and "'dc.preview'" in drawer and "document.addEventListener('click'" not in drawer


def test_announce_leads_the_channel_list_and_its_sent_list_is_on_logs(client, world, monkeypatch):  # noqa: F811
    from app.services.hauling_v2 import announce
    from app.services.jump import _set_json
    db = world[0]
    page = client.get("/discord").text
    rail = page[page.index('class="ore-panel dc-list"'):page.index("</aside>", page.index('class="ore-panel dc-list"'))]
    assert "Announcements" not in rail and "Write an announcement" not in rail
    first = rail.index('class="dc-sec"')                                       # + Announce: first under Channels, a rail item
    assert rail.index('class="dc-item dc-ann-item"') < rail.index('class="dc-chan', first) and 'href="/discord?sel=announce"' in rail
    assert 'class="dc-announce' not in page
    assert 'id="dc-form" data-unsaved data-preview="/discord/preview"' in page            # opens on the first channel message
    _set_json(db, announce.HISTORY_KEY, [{"id": 5, "at": "2026-12-16T01:00:00", "title": "Holidays", "body": "x", "ping": "here",
                                          "style": "card", "channel": 42, "message_id": 9, "url": "https://discord.com/channels/1/42/9"}])
    db.commit()
    logs = client.get("/discord/logs").text
    assert 'id="announcements"' in logs and "Holidays" in logs and "Open in Discord" in logs and "/discord?sel=announce&amp;edit=5" in logs
    composer = client.get("/discord?sel=announce").text
    assert "Take down" not in composer and "/discord/logs#announcements" in composer

    async def gone(aid, bot=None):
        return True, "Taken down from Discord"
    monkeypatch.setattr(announce, "remove", gone)
    r = client.post("/discord/announce/5/remove", data=T, follow_redirects=False)
    assert r.headers["location"] == "/discord/logs#announcements"


def test_the_discord_pages_keep_the_page_margins():
    """The Discord pages borrow the hauling pages' look, which runs edge to edge; they keep the usual
    page column instead, and the open Preview drawer moves that column left rather than covering it."""
    css = open("app/web/static/css/discord.css").read()
    assert ".ore-hud.hv.dc { left: auto; width: auto; margin-left: 0; }" in css
    assert "html.dc-prev-open main { margin-right: 480px; max-width: min(1320px, calc(100% - 480px)); }" in css


def test_a_sent_customer_dm_opens_as_the_customer_got_it(client, world):  # noqa: F811
    """Logs → a customer's DM: a pop-up with the stored card and the footer it is sent with."""
    import json
    from app.db import utcnow
    from app.models import HaulCustomerDM
    from app.services.hauling_v2.bot_texts import DM_FOOTER
    db = world[0]
    db.add(HaulCustomerDM(ref="bulk:41:555", discord_user_id=555, title="📦 Ready to accept", status="sent", sent_at=utcnow(),
                          body='### C-N4OD → AC2E-3\nWaiting in **AC2E-3** <b>"x"</b>',
                          fields=json.dumps([["Volume", "650,288 m³", True], ["Reward", "**114.39M**", True],
                                             ["Collateral", "None", True], ["Note", "Thanks & fly safe", False]])))
    db.add(HaulCustomerDM(ref="courier:77:555", discord_user_id=555, title="Old one", body="No fields", status="skipped", error="DMs closed"))
    db.commit()
    new, old = db.query(HaulCustomerDM).order_by(HaulCustomerDM.id).all()[-2:]
    page = client.get("/discord/logs").text
    assert f'data-pop="/discord/dm/{new.id}/window"' in page and "discord-md.js" in page
    pop = client.get(f"/discord/dm/{new.id}/window").text
    assert "📦 Ready to accept" in pop and "650,288 m" in pop and "&lt;b&gt;" in pop and "<b>&#34;" not in pop
    assert DM_FOOTER.removeprefix("-# ")[:20] in pop and 'href="/contracts/bulk/41"' in pop
    pop = client.get(f"/discord/dm/{old.id}/window").text
    assert "No fields" in pop and "DMs closed" in pop and "SKIPPED" in pop
    assert client.get("/discord/dm/999999/window").status_code == 404
