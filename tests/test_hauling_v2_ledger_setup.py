"""Hauling v2 phase 5: the Ledger (finished work frozen with its three prices) and Setup
(customers and groups, quote blocks, fleet, pricing, competitor quotes, map lists)."""
import json
import re

import pytest
from pathlib import Path


from app.db import utcnow
from app.services.hauling_v2 import competitors, customers, ledger, pricing, setup
from tests.test_assets import client  # noqa: F401 (fixture: signed in, csrf "t")
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture: the test world with jobs)

APP = Path(__file__).resolve().parents[1] / "app" / "web"
M = 1_000_000
T = {"csrf": "t"}


def _finish(db, cid):
    from app.db import utcnow
    from app.models import Contract
    c = db.get(Contract, cid)
    c.status, c.date_completed = "finished", utcnow()
    return c


# ------------------------------------------------------------------ Ledger

def test_finished_work_is_frozen_once_with_what_was_paid_and_the_three_prices(center):  # noqa: F811
    db, job = center
    from app.models import BulkCost, HaulPriceSnapshot
    from app.services.hauling_v2 import quoting
    from sqlalchemy import select
    assert ledger.freeze(db) == 0                                           # nothing finished yet
    _finish(db, 1)
    _finish(db, 2)
    db.add(BulkCost(contract_id=2, kind="trip", fuel_isk=9 * M))             # the fuel actually booked
    db.add(BulkCost(contract_id=1, kind="auto", fuel_isk=3 * M))             # an estimate: not a booking
    job.status = "closed"                                                   # done, but no price agreed
    db.commit()
    assert ledger.freeze(db) == 2 and ledger.freeze(db) == 0
    one, two = (db.scalar(select(HaulPriceSnapshot).where(HaulPriceSnapshot.contract_id == i)) for i in (1, 2))
    quote, _plan = quoting.courier(db, "A", "C-N4OD", 100_000)
    assert (one.source, one.kind, one.price, one.competitor, one.rate_card) == ("job", "courier", 60 * M, quote.competitor, quote.rate_card)
    assert one.fuel == quote.fuel and json.loads(one.data)["engine_price"] == quote.price
    assert one.label == "Regular · A → C-N4OD · 100,000 m³" and two.fuel == 9 * M and two.price == 70 * M
    job.agreed_reward_isk = 120 * M                                         # now it has a price
    db.commit()
    assert ledger.freeze(db) == 1
    bulk = db.scalar(select(HaulPriceSnapshot).where(HaulPriceSnapshot.job_id == job.id))
    assert bulk.kind == "bulk" and bulk.price == 120 * M and bulk.label.startswith("Bulk Bob · ") and "→ C-N4OD · 420,000 m³" in bulk.label
    # frozen means frozen: a new competitor quote changes nothing already in the Ledger
    competitors.add(db, "A", "C-N4OD", 99 * M)
    db.commit()
    assert ledger.freeze(db) == 0 and db.get(HaulPriceSnapshot, one.id).competitor == quote.competitor
    # ...but what was paid is a fact, not a price: the return went back at a discount and was
    # accepted for 100M, so the job earned 100M and its row follows (it said 120M, the reward agreed).
    from app.models import BulkReturn
    db.add(BulkReturn(contract_id=880001, job_id=job.id, how="manual", type="item_exchange", status="outstanding", price_isk=100 * M))
    db.commit()
    db.refresh(job)
    assert job.paid_isk is None and job.earned_isk == 120 * M and ledger.freeze(db) == 0        # not accepted yet
    db.get(BulkReturn, 880001).status = "finished"
    db.commit()
    db.refresh(job)
    assert job.paid_isk == 100 * M and job.earned_isk == 100 * M
    assert ledger.freeze(db) == 1 and ledger.freeze(db) == 0
    db.refresh(bulk)
    assert bulk.price == 100 * M and json.loads(bulk.data)["paid"] == 100 * M


def test_the_ledger_page_lists_jobs_and_quotes_with_totals_for_the_period(client, center):  # noqa: F811
    db, _job = center
    from app.services.hauling_v2 import board
    _finish(db, 1)
    db.commit()
    board.save_simulation(db, board.simulate(db, kind="courier", frm="D", to="C-N4OD", m3=200_000)["sim"])
    db.commit()
    page = client.get("/hauling-v2/ledger").text                             # the page freezes what is due
    rows = ledger.rows(db, 30)
    assert [r["source"] for r in rows] == ["quote", "job"] or [r["source"] for r in rows] == ["job", "quote"]
    t = ledger.totals(rows)
    assert (t["count"], t["quotes"], t["revenue"]) == (1, 1, 60 * M)         # a quote was never paid
    assert "Hauling Ledger" in page and "Regular · A → C-N4OD" in page and ">QUOTE</i>" not in page   # jobs by default
    assert 'aria-pressed="true">Jobs</a>' in page and "1 jobs · 1 quotes" in page
    quotes = client.get("/hauling-v2/ledger?show=quotes").text
    assert ">QUOTE</i>" in quotes and "Regular · A → C-N4OD" not in quotes and 'aria-pressed="true">Quotes</a>' in quotes
    both = client.get("/hauling-v2/ledger?show=all").text
    assert ">QUOTE</i>" in both and "Regular · A → C-N4OD" in both
    for label in ("Revenue", "Fuel", "Profit", "Vs competitor", "Vs rate card", "Left on table"):
        assert f'k-l">{label}</span>' in page
    assert 'class="ore-t sortable"' in page and 'href="/contracts/1"' in page and "Credit ledger" not in page
    assert 'aria-pressed="true">Ledger</a>' in page and 'aria-pressed="true">30 days</a>' in page
    assert client.get("/hauling-v2/ledger?days=0").status_code == 200
    # customers: who the money came from, by character or by corp; a name opens their record
    from app.models import Contract
    from app.services.hauling_v2 import records
    who = db.get(Contract, 1).issuer_id
    me = next(p for p in records.rows(db) if p["id"] == who)
    assert (me["jobs"], me["couriers"], me["earned"], me["priced"]) == (1, 1, 60 * M, 1) and me["profit"] == 60 * M - me["fuel"]
    assert 'id="customers"' in page and f'data-cust="{who}"' in page and "ISK earned" in page
    assert ">Corps</a>" not in page and "Sent by" in page                      # one list, no tabs
    rec = client.get(f"/hauling-v2/customer/{who}").text
    assert "<html" not in rec and "Jobs done" in rec and "Collateral carried" in rec and 'href="/contracts/1"' in rec
    assert client.get("/hauling-v2/customer/999999").status_code == 404
    client.post(f"/hauling-v2/customer/{who}", data={**T, "tag": "vip", "notes": "pays fast"})
    client.post(f"/hauling-v2/customer/{who}", data={**T, "action": "mute"})
    db.expire_all()
    cust = db.get(Contract, 1).customer
    assert (cust.tag, cust.notes, cust.muted) == ("vip", "pays fast", True)
    assert client.post(f"/hauling-v2/customer/{who}", data={"tag": "x"}, follow_redirects=False).status_code == 403
    # a Discord account linked to the wrong character is cleared from the popout or from Setup, and can link again
    from app.services.hauling_v2 import linking
    linking.store(db, 555, "mistake#1", who, "Regular", 5001, None)
    customers.set_discord_block(db, 777, True, "No.")                       # a block outlives the link
    linking.store(db, 777, "blocked#2", 9999, "Other", None, None)
    db.commit()
    rec = client.get(f"/hauling-v2/customer/{who}").text
    assert "mistake#1" in rec and "/hauling-v2/setup/discord/unlink" in rec
    assert "Log out" in _pages(client)
    assert client.post("/hauling-v2/setup/discord/unlink", data={"discord_user_id": 555}, follow_redirects=False).status_code == 403
    out = client.post("/hauling-v2/setup/discord/unlink", data={**T, "discord_user_id": 555, "customer": who}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == f"/hauling-v2/ledger?customer={who}#customers"
    client.post("/hauling-v2/setup/discord/unlink", data={**T, "discord_user_id": 777})
    db.expire_all()
    from app.models import HaulDiscordUser
    assert db.get(HaulDiscordUser, 555) is None
    kept = db.get(HaulDiscordUser, 777)
    assert kept.character_id is None and kept.quotes_blocked
    assert linking.unlink(db, 555) is None
    assert f'data-open="{who}"' in client.get(f"/hauling-v2/ledger?customer={who}").text
    # the navigation is on every v2 page
    assert 'href="/hauling-v2/ledger"' in client.get("/hauling-v2").text


def test_credit_entries_show_once_there_are_any(client, center):  # noqa: F811
    db, _job = center
    from app.models import HaulCreditEntry
    group = customers.create_group(db, name="Paired Pat")
    db.add(HaulCreditEntry(group_id=group.id, kind="recorded", paid=100 * M, fuel_flown=30 * M, fuel_saved=12 * M))
    db.commit()
    page = client.get("/hauling-v2/ledger").text
    assert "Credit ledger" in page and "Paired Pat" in page and "12.00M" in page


# ------------------------------------------------------------------ Setup: customers

def test_a_customer_is_built_by_linking_names_and_its_settings_reach_every_member(client, center):  # noqa: F811
    db, _job = center
    from app.models import Contract
    page = _pages(client)
    assert "Hauling Setup" in page and '<option value="Cold Caller">' in page and '<option value="Cold Caller Corp">' in page
    for section in ("customers", "accounts", "fleet", "pricing", "competitor", "served", "lists", "settings"):
        assert f'id="{section}"' in page
    client.post("/hauling-v2/setup/group", data={**T, "name": "cold caller"})
    db.expire_all()
    group = setup.member_group(db, "character", 9005)
    assert group is not None and group.display_name == "Cold Caller" and not group.trusted
    client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "Seller Corp"})        # an alt corp
    client.post(f"/hauling-v2/setup/group/{group.id}", data={**T, "tier": "cherry", "trusted": "1", "discount": "5",
                                                              "quotes_blocked": "1", "block_message": "Not today."})
    db.expire_all()
    group = setup.member_group(db, "corporation", 5004)
    assert group.display_name == "Seller Corp" and (group.tier, group.trusted, group.discount) == ("cherry", True, 0.05)
    for cid in (4, 5):                                                      # both senders inherit it
        who = customers.profile_of(db, db.get(Contract, cid))
        assert (who.tier, who.trusted, who.discount, who.group_id) == ("cherry", True, 0.05, group.id)
    assert customers.quote_block(db, character_id=9005) == "Not today."
    page = client.get(f"/discord/customers?c={group.id}").text          # the hub, that customer open beside the list
    assert "NO QUOTES" in page and 'aria-label="Detach Seller Corp"' in page and f'id="g{group.id}"' in page
    assert 'value="Not today."' in page and f'action="/hauling-v2/setup/group/{group.id}" data-autosave' in page
    client.post("/hauling-v2/setup/unlink", data={**T, "kind": "corporation", "entity_id": 5004})
    client.post("/hauling-v2/setup/unlink", data={**T, "kind": "character", "entity_id": 9005})
    db.expire_all()
    assert setup.member_group(db, "character", 9005) is None                 # the last member took the group with it
    from app.esi import client as esi

    async def nobody(path, body):
        return {}
    import pytest as _pt
    mp = _pt.MonkeyPatch()
    mp.setattr(esi, "post", nobody)
    try:
        assert "EVE has no character or corporation called exactly Nobody Atall" in \
            client.post("/hauling-v2/setup/group", data={**T, "name": "Nobody Atall"}).text
    finally:
        mp.undo()


def test_a_discord_account_can_be_blocked_with_its_own_message_before_it_ever_links(client, center):  # noqa: F811
    db, _job = center
    client.post("/hauling-v2/setup/discord", data={**T, "discord_user_id": "424242", "name": "rival", "blocked": 1,
                                                   "message": "Try my service instead."})
    db.expire_all()
    assert customers.quote_block(db, discord_user_id=424242) == "Try my service instead."
    assert customers.quote_block(db, discord_user_id=7) is None
    page = _pages(client)
    inbox = page[page.index('id="hub-inbox"'):]                    # never signed in: its block stays on the account
    assert "rival" in inbox and "424242" in inbox and ">NO QUOTES</i>" in inbox and "Lift block" in inbox
    client.post("/hauling-v2/setup/discord", data={**T, "discord_user_id": "424242", "blocked": 0})
    db.expire_all()
    assert customers.quote_block(db, discord_user_id=424242) is None
    bad = client.post("/hauling-v2/setup/discord", data={**T, "discord_user_id": "rival#1"}, follow_redirects=False)
    assert bad.status_code == 303 and len(setup.discord_users(db)) == 1


# ------------------------------------------------------------------ Setup: pricing, competitor, lists

def test_pricing_values_are_typed_the_short_way_and_bad_ones_change_nothing(client, center):  # noqa: F811
    db, _job = center
    form = setup.pricing_form(pricing.DEFAULTS)
    shown = {f["name"]: f["value"] for g in form["groups"] + form["more"] for f in g["fields"]}
    assert [g["title"] for g in form["groups"]] == ["The formula", "Fixed prices", "Collateral", "Limits and places",
                                                       "Reprocessing jobs"]
    assert all(f["hint"] for g in form["groups"] + form["more"] for f in g["fields"])          # every value says what it does
    assert (shown["undercut"], shown["min_profit"], shown["courier_max_m3"], shown["collateral_free"]) == ("10", "15m", "340k", "5b")
    assert shown["load_steps"] == "3, 6, 10" and "L-A5XP 25m" in shown["hub_prices"]
    saved = client.post("/hauling-v2/setup/pricing", data={**T, "undercut": "12", "min_profit": "20m", "load_steps": "3, 6, 12",
                                                           "hubs": "ac2e-3, c-n4od", "hub_prices": "C-N4OD 40m",
                                                           "courier_max_m3": "lots", "fuel_low": "150k", "bulk_handling": "0"}).text
    db.expire_all()
    s = pricing.load_settings(db)
    assert (s.undercut, s.min_profit, s.load_steps) == (0.12, 20 * M, (0.0, 0.03, 0.06, 0.12))
    assert s.hubs == ("AC2E-3", "C-N4OD") and s.hub_prices == (("C-N4OD", 40 * M),)
    assert s.bulk_handling == 0.0                                            # a typed 0 is kept, not reset to the 10% default
    assert s.courier_max_m3 == 340_000                                       # unreadable: left alone
    from app.services.hauling_v2 import fuel
    assert fuel.low_under(db) == 150_000
    assert "Saved, except: Courier max m³" in saved
    client.post("/hauling-v2/setup/pricing", data={**T, "reset": "1"})
    db.expire_all()
    assert pricing.load_settings(db) == pricing.DEFAULTS


def test_competitor_quotes_are_added_and_removed_and_used_at_once(client, center):  # noqa: F811
    db, _job = center
    before = {q.id for q in setup.competitor_quotes(db)}
    client.post("/hauling-v2/setup/competitor", data={**T, "frm": "a", "to": "c-n4od", "m3": "250k", "price": "57.700.000",
                                                      "on": "2026-12-06"})       # the price as pasted from their Discord
    db.expire_all()
    row = next(q for q in setup.competitor_quotes(db) if q.id not in before)
    assert (row.from_system, row.to_system, row.m3, row.price, row.quoted_on.day) == ("A", "C-N4OD", 250_000, 57.7 * M, 6)
    assert pricing.competitor_price(pricing.route_between(db, "A", "C-N4OD"), competitors.saved_map(db), pricing.DEFAULTS) \
        == (57.7 * M, "quote")
    page = _pages(client)
    form = page[page.index('action="/hauling-v2/setup/competitor"'):page.index("</form>", page.index('action="/hauling-v2/setup/competitor"'))]
    assert form.count('list="hv-systems"') == 2 and 'name="note"' not in form          # systems autocomplete; no note
    assert ">Note</th>" not in page
    rid = row.id
    client.post(f"/hauling-v2/setup/competitor/{rid}/delete", data=T)
    db.expire_all()
    assert rid not in {q.id for q in setup.competitor_quotes(db)}
    bad = client.post("/hauling-v2/setup/competitor", data={**T, "frm": "A", "to": "Nowhere", "price": "1m"}, follow_redirects=False)
    assert bad.status_code == 303


def test_map_lists_take_one_system_at_a_time_and_bot_replies_are_set_on_setup(client, center):  # noqa: F811
    db, _job = center
    from app.services import jump
    from app.services.hauling_v2 import discord_quotes as dq
    from app.services.hauling_v2.planner import KICKOUT_KEY, TETHER_KEY, marked_systems
    for which, name in (("tether", "A"), ("tether", "b"), ("kickout", "D"), ("jammed", "E")):
        client.post("/hauling-v2/setup/system", data={**T, "which": which, "name": name})
    page = client.post("/hauling-v2/setup/system", data={**T, "which": "tether", "name": "Nowhere"}).text
    db.expire_all()
    assert marked_systems(db, TETHER_KEY) == {2, 3} and marked_systems(db, KICKOUT_KEY) == {5} and 6 in jump.jammed(db)
    assert '<datalist id="hv-systems">' in page and 'list="hv-systems"' in page
    lists = page.split('id="lists"')[1]
    assert "Not on the map: Nowhere" in page and 'aria-label="Select E"' in lists and "<textarea" not in lists
    assert 'data-sort-key="hv2.sys.tether"' in lists and "Remove selected" in lists and "data-sys-filter" in lists
    client.post("/hauling-v2/setup/system", data={**T, "which": "jammed", "system_id": 6, "on": 0})
    client.post("/hauling-v2/setup/system", data={**T, "which": "tether", "system_id": 3, "on": 0})
    db.expire_all()
    assert 6 not in jump.jammed(db) and marked_systems(db, TETHER_KEY) == {2}
    # several at once: added from one line, removed from the ticked rows
    client.post("/hauling-v2/setup/system", data={**T, "which": "kickout", "name": "A, b\nE"})
    db.expire_all()
    assert marked_systems(db, KICKOUT_KEY) == {2, 3, 5, 6}
    client.post("/hauling-v2/setup/system", data={**T, "which": "kickout", "on": "0", "system_id": ["2", "6"]})
    db.expire_all()
    assert marked_systems(db, KICKOUT_KEY) == {3, 5}
    client.post("/hauling-v2/setup/served", data={**T, "alliances": "99000001, 99000002", "cherry": "Cherry Defence Shipyards, Pit Crew"})
    db.expire_all()
    assert customers.our_alliances(db) == {99000001, 99000002} and customers.is_cherry(db, None, "pit crew")
    # what the bot says instead of a quote
    assert dq.may_ask(db, 555, is_owner=False, public=True, link_ready=True).text == customers.DEFAULT_REPLIES["unlinked"]
    for key, text in (("unlinked", "Run /link first."), ("closed", "Closed."), ("blocked", "No quotes here.")):
        client.post(f"/discord/texts/{key}", data={**T, "body": text})     # written on Discord → Messages now
    db.expire_all()
    assert dq.may_ask(db, 555, is_owner=False, public=True, link_ready=True).text == "Run /link first."
    assert dq.may_ask(db, 555, is_owner=False, public=False, link_ready=True).text == "Closed."
    assert customers.reply(db, "outside") == customers.DEFAULT_REPLIES["outside"]
    assert customers.default_block_message(db) == "No quotes here."
    assert 'value="Run /link first."' not in client.get("/discord/customers").text           # no second place to write them


def test_every_setup_action_needs_the_csrf_token(client, center):  # noqa: F811
    for path, data in (("/setup/group", {"name": "x"}), ("/setup/group/1", {}), ("/setup/group/1/link", {"name": "x"}),
                       ("/setup/unlink", {"kind": "character", "entity_id": 1}), ("/setup/discord", {"discord_user_id": "1"}),
                       ("/setup/pricing", {}), ("/setup/competitor", {}), ("/setup/competitor/1/delete", {}), ("/setup/system", {}),
                       ("/setup/served", {})):
        assert client.post(f"/hauling-v2{path}", data=data, follow_redirects=False).status_code == 403, path


# ------------------------------------------------------------------ fleet: live fatigue

def test_the_fatigue_scope_is_only_asked_for_on_request_or_once_it_has_worked(client, db, monkeypatch):  # noqa: F811
    from urllib.parse import parse_qs, urlparse

    from app.esi import sso
    from app.models import Setting
    from app.web.routes import auth
    monkeypatch.setattr(auth, "get_settings", lambda: type("S", (), {"missing_required": lambda self: []})())

    def asked(url):
        loc = client.get(url, follow_redirects=False).headers["location"]
        return set(parse_qs(urlparse(loc).query)["scope"][0].split())
    assert sso.FATIGUE_SCOPE not in asked("/auth/login?profile=personal")    # never by default: it would break sign-in
    assert sso.FATIGUE_SCOPE in asked("/auth/login?profile=personal&fat=1")
    assert sso.FATIGUE_SCOPE not in asked("/auth/login?profile=courier&fat=1")
    db.add(Setting(key=sso.FAT_OK_KEY, value="1"))                           # a sign-in granted it once
    db.commit()
    assert sso.FATIGUE_SCOPE in asked("/auth/login?profile=industry")


def test_the_fleet_table_offers_a_re_link_and_the_page_refreshes_live_data_behind_itself(client, db, monkeypatch):  # noqa: F811
    from app.services import jf_fleet, jump
    from app.services.hauling_v2 import fleet
    from tests.test_haul_plan import _world
    from tests.test_hauling_v2_planner import _char_with_jf
    _world(db)
    _char_with_jf(db, 11, "Zed")
    db.commit()
    page = _pages(client)
    assert "Zed" in page and "Prototype Jump Drive Economizer · 10%" in page
    assert 'href="/auth/login?profile=personal&amp;fat=1"' in page and "Log in again for fatigue" in page
    calls = []

    async def fake(*a, **k):
        calls.append(a)
        return 1
    monkeypatch.setattr(jump, "ensure_incursions", fake)
    monkeypatch.setattr(jf_fleet, "refresh_live", fake)
    monkeypatch.setattr(fleet, "refresh_fatigue", fake)
    assert client.get("/hauling-v2/live").json() == {"pilots": 1, "fatigue_read": 1}
    assert calls[-1] == ([11],) and "fetch('/hauling-v2/live'" in (APP / "static" / "hauling-v2.js").read_text()


# ------------------------------------------------------------------ the look

def test_the_new_pages_keep_the_ore_rules():
    for name in ("hauling_v2_ledger.html", "hauling_v2_winloss.html", "hauling_v2_setup.html", "partials/hv2_nav.html", "partials/hv2_fuel.html"):
        html = (APP / "templates" / name).read_text()
        assert "title=" not in html and "<p>" not in html and "<p " not in html, name
        for m in re.finditer(r"<table([^>]*)>", html):
            assert "sortable" in m.group(1) or "data-nosort" in m.group(1)
    for name in ("hauling_v2_ledger.html", "hauling_v2_setup.html"):
        html = (APP / "templates" / name).read_text()
        assert 'class="ore-hud hv hv-page"' in html and "hauling-ore.css" in html and "Customize Parameters" in html or "ledger" in name


def test_price_as_on_a_card_saves_for_the_senders_corp_and_reprices(client, center):  # noqa: F811
    """Price as … on a card: the sender's corp becomes a customer with that tier at once, and the
    card comes back repriced. Autosaving a customer row answers without a redirect."""
    db, job = center
    from app.models import Contract, HaulCustomerGroup
    c = db.get(Contract, 2)
    assert customers.profile_of(db, c).chosen_tier == "" and customers.profile_of(db, c).group_id is None
    card = client.get("/hauling-v2/card?key=courier:2").text
    assert 'action="/hauling-v2/rates"' in card and "Price as" in card
    r = client.post("/hauling-v2/rates", data={**T, "key": "courier:2", "tier": "cherry", "trusted_set": "1", "trusted": "1"},
                    headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200 and "hv-rates" in r.text and "Saved for customer" in r.text
    db.expire_all()
    p = customers.profile_of(db, db.get(Contract, 2))
    assert (p.tier, p.chosen_tier, p.trusted) == ("cherry", "cherry", True)
    g = db.get(HaulCustomerGroup, p.group_id)
    assert [(m.kind, m.entity_id) for m in g.members] == [("corporation", 5002)]
    r = client.post(f"/hauling-v2/setup/group/{g.id}", data={**T, "tier": "", "discount": "5"}, headers={"X-Autosave": "1"})
    assert r.json() == {"ok": True}
    db.expire_all()
    p = customers.profile_of(db, db.get(Contract, 2))
    assert p.chosen_tier == "" and not p.trusted and abs(p.discount - 0.05) < 1e-9
    # a bulk job's card too, without fetch: back where it came from
    r = client.post("/hauling-v2/rates", data={**T, "key": f"job:{job.id}", "tier": "outside", "back": "/hauling-v2?x=1"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/hauling-v2?x=1"
    for bad in ("/\\evil.example", "//evil.example", "/\t/evil.example"):       # never off the site
        r = client.post("/hauling-v2/rates", data={**T, "key": f"job:{job.id}", "tier": "outside", "back": bad},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/hauling-v2", bad
    db.expire_all()
    assert customers.profile_of(db, db.get(Contract, 6)).tier == "outside"


def test_an_alt_corp_request_is_approved_or_denied_on_setup(client, center):  # noqa: F811
    db, _job = center
    from app.services.hauling_v2 import alt_links, customers, linking
    user = linking.store(db, 42, "main#0", 9001, "Main Pilot", 5001, 99000001)
    assert alt_links.submit(db, user, 7001, "Alt Holdings") == alt_links.SENT
    assert alt_links.submit(db, user, 7002, "Second Alt") == alt_links.SENT
    db.commit()
    page = _pages(client)
    assert "Alt Holdings" in page and "Main Pilot" in page and 'action="/hauling-v2/setup/alt/1"' in page
    assert client.post("/hauling-v2/setup/alt/1", data={"ok": "1"}).status_code in (400, 403)       # no csrf
    client.post("/hauling-v2/setup/alt/1", data={**T, "ok": "1"})
    client.post("/hauling-v2/setup/alt/2", data={**T, "ok": "0"})
    db.expire_all()
    group = customers.group_of(db, "corporation", 7001)
    assert group is not None and group.trusted and customers.group_of(db, "character", 9001).id == group.id
    assert customers.group_of(db, "corporation", 7002) is None and not alt_links.pending(db)
    page = client.get(f"/discord/customers?c={group.id}").text
    assert "Alt Holdings" in page and "Main Pilot" in page                  # now a member of the main's customer


def test_orders_are_opened_slowed_or_paused_on_setup(client, center):  # noqa: F811
    db, _job = center
    from app.services.hauling_v2 import status_board
    page = _pages(client)
    assert 'action="/hauling-v2/setup/orders"' in page and 'name="state" value="open" checked' in page
    assert client.post("/hauling-v2/setup/orders", data={"state": "paused"}).status_code in (400, 403)
    client.post("/hauling-v2/setup/orders", data={**T, "state": "paused", "note": "On holiday.", "back": "2026-12-28"})
    db.expire_all()
    assert status_board.orders(db) == {"state": "paused", "note": "On holiday.", "back": "2026-12-28"}
    page = _pages(client)
    assert 'name="state" value="paused" checked' in page and 'value="On holiday."' in page and 'value="2026-12-28"' in page
    # the command bar's quick switch changes the state and keeps the note and date
    client.post("/hauling-v2/setup/orders", data={**T, "state": "open", "keep": "1", "return_to": "/discord?sel=announce"})
    db.expire_all()
    assert status_board.orders(db) == {"state": "open", "note": "On holiday.", "back": "2026-12-28"}


def test_the_discord_tab_holds_status_janice_and_quote_blocks_and_counts_janice_calls(client, center, monkeypatch):  # noqa: F811
    """The Janice key lives on Setup > Discord now (not the System page), beside how many calls
    were made today and this week, and the limit when Janice states one in its reply."""
    db, _job = center
    from app.services import janice_usage, prices
    from app.services.hauling_v2 import janice
    monkeypatch.setattr(janice_usage, "_pending", {})
    monkeypatch.setattr(janice_usage, "_limit", {})
    setup = client.get("/hauling-v2/setup").text
    assert 'data-tab="discord"' not in setup and 'data-tab="customers"' not in setup        # both moved to the Discord page
    page = client.get("/discord?sel=status").text + client.get("/discord/customers").text
    assert [h in page for h in ('id="dc-st-pop"', 'id="janice"', 'id="accounts"', 'id="customers"')] == [True] * 4
    assert "Janice no key" in page and "<dd>0 calls</dd>" in page and 'action="/hauling-v2/setup/janice"' in page
    assert 'id="settings"' in page and "an hour</dd>" in page and '<li class="bad"><i aria-hidden="true">✕</i>Status Channel</li>' in page
    assert "DMs/h" not in client.get("/system").text
    assert "janice-key" not in client.get("/system").text                                    # gone from System
    client.post("/hauling-v2/setup/janice", data={**T, "key": "secret-key-9876"})
    db.expire_all()
    assert prices.janice_key(db) == "secret-key-9876"

    class Reply:
        def __init__(self, status, headers=None):
            self.status_code, self.headers = status, headers or {}

        def json(self):
            return {"totalPackagedVolume": 10, "immediatePrices": {"totalSellPrice": 5}, "items": [{}], "code": "x"}

    replies = iter([Reply(200, {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4990"}), Reply(500), Reply(429)])
    monkeypatch.setattr(janice.httpx, "get", lambda *a, **kw: next(replies))
    assert janice.tally("abc", key="k")["m3"] == 10
    for _ in range(2):
        try:
            janice.tally("abc", key="k")
        except janice.JaniceError:
            pass
    page = _pages(client)
    assert "Janice key saved" in page and "saved · ends 9876" in page and "secret-key" not in page
    assert "<dd>3 of 5,000 calls</dd>" in page and "4,990 calls" in page and "1 today" in page and "Over limit" in page
    janice_usage.flush(db)                                                                   # what the scheduler does every 5 minutes
    db.commit()
    assert not janice_usage._pending and janice_usage.summary(db)["week"] == 3 and janice_usage.summary(db)["limit"] == 5000
    client.post("/hauling-v2/setup/janice", data={**T, "clear": "1"})
    db.expire_all()
    assert prices.janice_key(db) == ""


def test_expanders_show_a_chevron_and_the_sidebar_says_services(client, center):  # noqa: F811
    from pathlib import Path
    ore, hud = Path("app/web/static/css/ore.css").read_text(), Path("app/web/static/hud.css").read_text()
    assert '.ore-drawer > summary::before { content: "▸ "; }' in ore and '.ore-drawer[open] > summary::before { content: "▾ "; }' in ore
    assert 'content: "+' not in ore and "＋" not in hud
    page = _pages(client)
    assert "Hauling Services" not in page and '<span class="nav-label">Services</span>' in page or ">Services<" in page


def _pages(client) -> str:
    """Setup, plus the Discord page's Customers tab and Messages (with Service status), where customers and Discord moved."""
    return "".join(client.get(u).text for u in ("/hauling-v2/setup", "/discord/customers", "/discord?sel=status"))


def test_real_quotes_are_shown_beside_the_model_with_how_many_match(client, center):  # noqa: F811
    db, _job = center
    from app.models import HaulCompetitorQuote
    from app.services.hauling_v2 import competitors, setup
    competitors.ensure_seeded(db)
    db.query(HaulCompetitorQuote).delete()
    competitors.add(db, "A", "C-N4OD", 16_500_000, m3=100_000)        # 165/m³: 3% over the model
    competitors.add(db, "A", "C-N4OD", 30_000_000, m3=100_000)        # 300/m³: way off
    competitors.add(db, "A", "C-N4OD", 30_000_000)                    # no volume: can't compare
    db.commit()
    chk = setup.model_check(db)
    assert (chk["compared"], chk["close"], chk["skipped"]) == (2, 1, 1)
    page = client.get("/hauling-v2/setup").text
    assert "1 OF 2 WITHIN ±10% OF THE MODEL" in page and "+3%" in page and "+88%" in page and "160 ISK/m³" in page



def test_customers_are_who_paid_corps_for_their_contracts_characters_for_their_own(client, center):  # noqa: F811
    """A contract issued on a corporation's behalf counts for the corp (its pilots on hover),
    a personal one for the character; someone who has only asked for quotes isn't listed."""
    import json
    from app.models import Customer, HaulDiscordUser, HaulPriceSnapshot
    from app.services.hauling_v2 import records
    from tests.test_hauling_v2_center import _contract
    db, _job = center
    for cid, issuer, name in ((9101, 10, "Zero gotime 10"), (9102, 11, "Zero gotime 11")):
        c = _contract(db, cid, issuer=issuer, name=name, corp=500, reward=100.0, status="finished")
        c.raw_json = json.dumps({"for_corporation": True})
    _contract(db, 9103, issuer=12, name="Nyx 00", corp=800, reward=5.0, status="finished")          # personal
    _contract(db, 9104, issuer=10, name="Zero gotime 10", corp=500, reward=7.0, status="finished")  # personal, same pilot
    db.add(Customer(character_id=13, name="Aldois", corporation_id=900, corporation_name="Cherry Defence Shipyards"))
    db.add(HaulDiscordUser(discord_user_id=77, character_id=13, discord_name="aldois"))
    db.add(HaulPriceSnapshot(kind="courier", source="quote", label="A → C-N4OD · Discord aldois", price=1.0, fuel=0.0))
    db.commit()
    by = {r["id"]: r for r in records.rows(db)}
    corp = by["corp-500"]
    assert (corp["kind"], corp["name"], corp["jobs"], corp["earned"]) == ("corp", "Zero gotime 10 Corp", 2, 200.0)
    assert corp["via_names"] == ["Zero gotime 10", "Zero gotime 11"]
    assert by[12]["kind"] == "char" and by[12]["earned"] == 5.0
    assert by[10]["earned"] == 7.0 and by[10]["jobs"] == 1                     # only what they sent personally
    assert 11 not in by and 13 not in by                                         # corp-only pilot; quote-only
    page = client.get("/hauling-v2/ledger").text
    assert 'data-cust="corp-500"' in page and 'data-tip="Zero gotime 10, Zero gotime 11">2 pilots' in page
    assert "ALT CORP" not in page and "Aldois" not in page
    rec = client.get("/hauling-v2/customer/corp-500").text
    assert 'data-cust="10"' in rec or "Zero gotime 10" in rec
    assert client.get("/hauling-v2/customer/corp-123456").status_code == 404


def test_link_to_finds_a_character_the_app_has_never_seen_by_asking_eve(client, center, monkeypatch):  # noqa: F811
    """An alt that hasn't signed in, logged in or sent a contract can still be linked: the exact
    name is looked up with EVE. Unknown to EVE, or EVE down: said so, nothing linked."""
    db, _job = center
    from app.esi import client as esi
    asked = []

    async def ids(path, body):
        asked.append((path, body))
        return {"characters": [{"id": 2119000001, "name": "Kaz'ual Carebear"}]} if body == ["kaz'ual carebear"] else {}
    monkeypatch.setattr(esi, "post", ids)
    client.post("/hauling-v2/setup/group", data={**T, "name": "cold caller"})
    db.expire_all()
    group = setup.member_group(db, "character", 9005)
    page = client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "kaz'ual carebear"}).text
    db.expire_all()
    assert setup.member_group(db, "character", 2119000001).id == group.id and asked == [("/universe/ids", ["kaz'ual carebear"])]
    assert "Kaz&#39;ual Carebear linked to" in page or "Kaz'ual Carebear linked to" in page
    page = client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "No Such Pilot"}).text
    assert "EVE has no character or corporation called exactly No Such Pilot" in page
    asked.clear()
    client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "Cold Caller Corp"})
    assert asked == []                                                       # someone already seen: no EVE call

    async def down(path, body):
        raise RuntimeError("ESI 502")
    monkeypatch.setattr(esi, "post", down)
    page = client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "Ghost"}).text
    assert "Couldn&#39;t ask EVE about Ghost" in page or "Couldn't ask EVE about Ghost" in page



def test_add_a_customer_takes_a_name_only_eve_knows(client, center, monkeypatch):  # noqa: F811
    """The top Add a customer box: an alt nobody has seen yet becomes a customer by exact name."""
    db, _job = center
    from app.esi import client as esi

    async def ids(path, body):
        return {"characters": [{"id": 2119000001, "name": "Kaz'ual Carebear"}]} if body == ["Kaz'ual Carebear"] else {}
    monkeypatch.setattr(esi, "post", ids)
    page = client.post("/hauling-v2/setup/group", data={**T, "name": "Kaz'ual Carebear"}).text
    db.expire_all()
    assert setup.member_group(db, "character", 2119000001) is not None
    assert "is a customer" in page and "Nobody called" not in page
    assert "exact EVE name" in _pages(client)


def test_the_accounts_panel_lists_who_signed_in_on_the_hauling_site(client, center):  # noqa: F811
    db, _job = center
    from app.db import utcnow
    from app.models import HaulWebCustomer
    now = utcnow()
    for cid, name in ((9600, "Kaz Alt"), (9601, "Plain Pilot")):
        db.add(HaulWebCustomer(character_id=cid, character_name=name, corporation_id=5001, first_seen=now, last_seen=now, checked_at=now))
    g = customers.create_group(db)
    customers.link(db, g, "character", 9600, "Kaz Alt", head=True)
    g.markup_min, g.markup_max, g.quotes_blocked = .3, .8, True
    db.commit()
    page = client.get("/discord/customers").text
    assert 'data-more="site-people"' in page and ">2 signed in<" in page and 'data-sort-key="hv2.site.people"' in page
    rows = page[page.index('id="site-people"'):page.index("</table>", page.index('id="site-people"'))]
    assert "Kaz Alt" in rows and "Plain Pilot" in rows and "+30-80%" in rows and "NO QUOTES" in rows and f'href="#g{g.id}"' in rows


# ------------------------------------------------------------------ the customer hub

def test_the_customer_hub_is_one_record_per_person_with_an_inbox_history_and_search(client, center):  # noqa: F811
    db, _job = center
    from app.models import HaulDiscordUser, HaulWebCustomer
    from app.services.hauling_v2 import hub, linking
    # a Discord account raised and blocked on its own: taken onto its character's customer (made now)
    linking.store(db, 31337, "kazcb", 9005, "Cold Caller", 5004, None)
    customers.set_discord_markup(db, 31337, .3, .8)
    customers.set_discord_block(db, 31337, True, "Busy.")
    now = utcnow()
    db.add(HaulWebCustomer(character_id=9700, character_name="Site Stranger", corporation_id=8800, first_seen=now, last_seen=now, checked_at=now))
    db.commit()
    page = client.get("/discord/customers").text
    db.expire_all()
    group = setup.member_group(db, "character", 9005)
    assert group is not None and group.quotes_blocked and group.block_message == "Busy." and (group.markup_min, group.markup_max) == (.3, .8)
    assert customers.quote_block(db, discord_user_id=31337) == "Busy."           # the account still carries it
    row = page[page.index(f'id="g{group.id}"'):page.index("</tr>", page.index(f'id="g{group.id}"'))]
    assert "kazcb" in row and "cold caller corp" in row and "+30-80%" in row and "NO QUOTES" in row   # searchable by every name
    assert 'data-sort-key="hv2.hub"' in page and 'id="hub-q"' in page and "/static/hub.js" in page
    assert "Site Stranger" in page[page.index('id="hub-inbox"'):]                # signed in, nobody's yet
    assert "<td>Cold Caller</td>" not in page[page.index('id="hub-inbox"'):page.index('class="hub-split"')]
    # one place to change it: lifting it on the customer lifts it on the account too
    form = {**T, "tier": "", "markup": "", "block_message": ""}
    client.post(f"/hauling-v2/setup/group/{group.id}", data=form, headers={"X-Autosave": "1"})
    db.expire_all()
    assert customers.quote_block(db, discord_user_id=31337) is None and customers.quote_markup(db, 31337) is None
    assert db.get(HaulDiscordUser, 31337).character_id == 9005
    # the panel: who they are everywhere, figures and history (their alt's contracts included)
    client.post(f"/hauling-v2/setup/group/{group.id}/link", data={**T, "name": "Second"})
    panel = client.get(f"/discord/customers/{group.id}").text
    assert "kazcb" in panel and "DISCORD" in panel and 'data-sort-key="hv2.hub.history"' in panel and "Hauls" in panel
    assert 'href="/contracts/2"' in panel
    assert '"Finished"' in panel and 'data-tip-head="Cold Caller"' in panel                                      # the site's hover card
    assert client.get("/discord/customers/999999").status_code == 404
    # from the inbox into that customer
    assert client.post("/hauling-v2/hub/assign", data={"entity_id": 9700, "gid": group.id}).status_code in (400, 403)
    out = client.post("/hauling-v2/hub/assign", data={**T, "kind": "character", "entity_id": 9700, "name": "Site Stranger",
                                                      "gid": group.id}, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == f"/discord/customers#g{group.id}"
    db.expire_all()
    assert setup.member_group(db, "character", 9700).id == group.id
    # or into a new one
    client.post("/hauling-v2/hub/assign", data={**T, "kind": "character", "entity_id": 9700, "name": "Site Stranger", "gid": 0})
    db.expire_all()
    assert setup.member_group(db, "character", 9700).id == group.id              # already someone's: stays
    # detaching sends you back to the same customer
    out = client.post("/hauling-v2/setup/unlink", data={**T, "kind": "character", "entity_id": 9700, "gid": group.id}, follow_redirects=False)
    assert out.headers["location"] == f"/discord/customers#g{group.id}"
    assert hub.overview(db)["inbox"]["site"][0]["name"] == "Site Stranger"


def test_every_hover_on_every_page_is_the_one_hover_card():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app/web/static"
    js = (root / "tips.js").read_text()
    css = (root / "css/hover-card.css").read_text()
    assert "removeAttribute('title')" in js and "wb-tip" in js                   # browser tooltips and old labels become the card
    assert "html.ftips .wb:hover .wb-tip" in css and ".tip-layer .tip-body {" in css


def test_an_alt_corps_contract_dms_the_main_and_the_hub_shows_who_has_which_dms(client, center):  # noqa: F811
    """A contract from an alt in a customer's approved alt corp reaches the main logged in to the
    bot; the hub lists which DMs each customer has on, lets you flip them, and shows the last DM."""
    db, _job = center
    from app.models import HaulCustomerDM
    from app.services.hauling_v2 import customer_alerts, linking
    group = customers.create_group(db)
    customers.link(db, group, "character", 9100, "Bob Main", head=True)
    customers.link(db, group, "corporation", 5077, "Bob Alt Corp")
    linking.store(db, 4242, "bobmain", 9100, "Bob Main", 5100, None)
    db.commit()
    assert customer_alerts.recipients(db, 9077, "delivery", 5077) == [4242]            # by the alt corp
    assert customer_alerts.recipients(db, 9077, "delivery") == []                      # nothing ties the alt alone
    assert customer_alerts.recipients(db, 9077, "pickup", 5077) == []                  # pick-up is off until asked
    assert customer_alerts.recipients(db, 9007, "delivery", 5999) == []                # another corp: nobody
    db.add(HaulCustomerDM(discord_user_id=4242, ref="bulk:1:4242", title="Delivered", body="", status="sent",
                          created_at=utcnow(), sent_at=utcnow()))
    db.commit()
    page = client.get(f"/discord/customers?c={group.id}").text
    row = page[page.index(f'id="g{group.id}"'):page.index("</tr>", page.index(f'id="g{group.id}"'))]
    assert 'class="hub-dm on" aria-label="Delivery DMs on"' in row and 'class="hub-dm " aria-label="Pick-up DMs off"' in row
    assert "Discord DMs" in page and ">SENT</i>" in page
    out = client.post("/hauling-v2/setup/discord/alerts", data={**T, "discord_user_id": 4242, "kind": "pickup", "on": 1,
                                                                 "gid": group.id}, follow_redirects=False)
    assert out.headers["location"] == f"/discord/customers#g{group.id}"
    db.expire_all()
    assert customer_alerts.recipients(db, 9077, "pickup", 5077) == [4242]
    assert client.post("/hauling-v2/setup/discord/alerts", data={**T, "discord_user_id": 4242, "kind": "x"}).status_code == 400


def test_a_delivered_bulk_job_counts_its_volume_and_pay_in_the_hub(client, center):  # noqa: F811
    db, job = center
    from app.services.hauling_v2 import hub
    group = setup.member_group(db, "character", 9006) or customers.group_of(db, "character", 9006, 5006)
    if group is None:
        client.post("/hauling-v2/hub/assign", data={**T, "kind": "character", "entity_id": 9006, "name": "Bulk Bob", "gid": 0})
        db.expire_all()
        group = setup.member_group(db, "character", 9006)
    row = lambda: next(r for r in hub.overview(db)["rows"] if r["g"].id == group.id)   # noqa: E731
    assert row()["hauls"] >= 1 and row()["m3"] == 0                     # not there yet: counted, no volume
    job.status, job.agreed_reward_isk = "delivered", 90e6
    pay = job.earned_isk
    db.commit()
    assert row()["m3"] == job.m3 > 0 and row()["paid"] == pay > 0
    f = hub.detail(db, group)["figures"]
    assert f["m3"] == job.m3 and f["paid"] == pay and f["done"] >= 1


def test_the_output_station_saves_by_any_part_of_its_name(client, center):  # noqa: F811
    """It's a station, not a system: the plain name, part of it, or the name with the owner in
    brackets (as EVE sometimes shows it) all find it, and the full name is what's saved.
    Something that matches nothing is refused; empty clears it."""
    db, _job = center
    from app.models import Location
    db.add(Location(location_id=108, name="AC2E-3 - Sakura Hyperworks CDSY", kind="structure", system_id=1,
                    system_name="AC2E-3"))
    db.commit()
    for typed in ("AC2E-3 - Sakura Hyperworks CDSY (Cherry Defence Shipyards)", "AC2E-3 - Sakura Hyperworks CDSY",
                  "sakura hyperworks"):
        jump_ = client.post("/hauling-v2/setup/pricing", data={**T, "reprocess_station": typed})
        assert jump_.status_code in (200, 303)
        db.expire_all()
        assert pricing.load_settings(db).reprocess_station == "AC2E-3 - Sakura Hyperworks CDSY", typed
    page = client.post("/hauling-v2/setup/pricing", data={**T, "reprocess_station": "Nowhere Station"}).text
    db.expire_all()
    assert pricing.load_settings(db).reprocess_station == "AC2E-3 - Sakura Hyperworks CDSY"     # refused, unchanged
    assert "Output station" in page
    client.post("/hauling-v2/setup/pricing", data={**T, "reprocess_station": ""})
    db.expire_all()
    assert pricing.load_settings(db).reprocess_station == ""
    shown = {f["name"]: f["value"] for g in setup.pricing_form(pricing.load_settings(db))["groups"] for f in g["fields"]}
    assert shown["reprocess_station"] == ""


def test_a_customers_personal_and_corp_contracts_are_one_row():
    """An alt corp, and its pilots contracting personally, are one customer on the Customers
    page; the Ledger listed each sender apart (seven rows for four clients). Rows of the same
    customer add up into one, named for it, and a job still finds its row."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from app.services.hauling_v2 import records
    g1, g2 = SimpleNamespace(id=1, name="Ore Diggers"), SimpleNamespace(id=2, name=None)

    def row(rid, name, kind, group, earned, jobs, last, via=()):
        return {**records.BLANK, "id": rid, "name": name, "kind": kind, "group": group, "earned": earned, "jobs": jobs, "priced": jobs,
                "profit": earned / 2, "fuel": earned / 2, "last": datetime(2026, 12, last, tzinfo=timezone.utc), "via_names": list(via),
                "corp": "Some Corp", "corp_id": 9, "customer": None, "margin": 0.5}
    found = [row(11, "Main Pilot", "char", g1, 100.0, 1, 3), row("corp-5", "Ore Diggers Inc", "corp", g1, 400.0, 4, 9, ["Alt Two"]),
             row(12, "Alt One", "char", g1, 50.0, 2, 5), row(13, "Loner", "char", None, 70.0, 1, 1), row(14, "Solo Trader", "char", g2, 30.0, 1, 2)]
    out = {r["id"]: r for r in records._one_per_client(found)}
    assert set(out) == {"corp-5", 13, 14}                                   # five senders, three clients
    one = out["corp-5"]
    assert (one["name"], one["kind"], one["earned"], one["jobs"]) == ("Ore Diggers", "corp", 550.0, 7)
    assert one["ids"] == [11, "corp-5", 12] and one["via_names"] == ["Alt One", "Alt Two", "Main Pilot"]
    assert one["last"].day == 9 and one["margin"] == pytest.approx(0.5)
    assert out[13]["ids"] == [13] and out[14]["name"] == "Solo Trader"


def test_one_return_that_pays_for_two_jobs_is_split_between_them_not_counted_twice(client, center):  # noqa: F811
    """A return accepted for 150M that covers two jobs (agreed 120M and 60M): the first job used
    to count all 150M and the second still its agreed 60M. Marked as paying for both, the price
    is split by the agreed rewards. A contract carrying both job codes is split by itself."""
    db, job = center
    from app.models import BulkJob, BulkReturn, BulkReturnShare
    from app.services import hauls
    from sqlalchemy import select
    job.agreed_reward_isk, job.code = 120 * M, "CM-AAAA"
    other = BulkJob(issuer_id=job.issuer_id, corporation_id=job.corporation_id, status="hauling", agreed_reward_isk=60 * M, code="CM-BBBB",
                    first_issued_at=utcnow(), last_issued_at=utcnow())
    db.add(other)
    db.add(BulkReturn(contract_id=880010, job_id=job.id, how="code", type="item_exchange", status="finished", price_isk=150 * M))
    db.commit()
    assert (job.earned_isk, other.earned_isk) == (150 * M, 60 * M)                # before: 210M counted for 150M paid
    assert hauls.share_return(db, job, 880010) is None                            # its own return: nothing to share
    r = client.post(f"/hauls/{other.id}/returns/link", data={"csrf": "t", "contract": "880010", "share": "1"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert (job.earned_isk, other.earned_isk) == (100 * M, 50 * M)                # 150M, two to one
    assert db.get(BulkReturn, 880010).job_id == job.id                            # still the first job's return
    page = client.get(f"/contracts/bulk/{other.id}").text
    assert "Paid together with another job" in page and "CM-AAAA" in page and "Pays for this job too" in page
    client.post(f"/hauls/{other.id}/returns/880010/unlink", data={"csrf": "t"})
    db.expire_all()
    assert (job.earned_isk, other.earned_isk) == (150 * M, 60 * M) and not db.scalars(select(BulkReturnShare)).all()

    # one contract carrying both codes: no job's return, each job gets its part
    db.delete(db.get(BulkReturn, 880010))
    db.commit()
    issued = [{"contract_id": 880011, "title": "CM-AAAA CM-BBBB thanks", "type": "item_exchange", "status": "outstanding",
               "price": 90 * M, "assignee_id": job.issuer_id}]
    hauls.sync_returns(db, issued)
    db.commit()
    db.expire_all()
    assert (job.paid_isk, other.paid_isk) == (None, None)                         # not accepted yet
    issued[0]["status"] = "finished"
    hauls.sync_returns(db, issued)
    db.commit()
    db.expire_all()
    assert (job.earned_isk, other.earned_isk) == (60 * M, 30 * M) and db.get(BulkReturn, 880011) is None
