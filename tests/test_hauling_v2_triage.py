"""Hauling v2 phase 2: customers and groups, triage, grouping, destinations, the
competitor table, price snapshots and the quote block."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.hauling_v2 import competitors, customers, intake, pricing, snapshots, triage

HOME = 98000001                    # the home corp from the db fixture
T0 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
M = 1_000_000


def _customer(db, cid, name, corp_id=None, corp_name=None):
    from app.models import Customer
    row = db.get(Customer, cid)
    if row is None:
        row = Customer(character_id=cid, name=name, corporation_id=corp_id, corporation_name=corp_name)
        db.add(row)
    return row


def _contract(db, cid, *, issuer=9001, name="Requester", corp=5001, corp_name="Alt Corp", kind="item_exchange",
              price=0.0, reward=0.0, status="outstanding", minutes=0, for_corp=False, title=None,
              volume=1000.0, collateral=0.0, mark=None):
    from app.models import Contract
    _customer(db, issuer, name, corp, corp_name)
    c = Contract(contract_id=cid, corporation_id=HOME, issuer_id=issuer, issuer_corp_id=corp, type=kind,
                 status=status, title=title, price_isk=price, reward_isk=reward, volume_m3=volume,
                 collateral_isk=collateral, date_issued=T0 + timedelta(minutes=minutes), haul_mark=mark,
                 raw_json=json.dumps({"for_corporation": for_corp}))
    db.add(c)
    db.flush()
    return c


def _who(**kw):
    base = dict(kind="character", entity_id=9001, name="Requester", trusted=False, in_alliance=True)
    return customers.Profile(**{**base, **kw})


# ------------------------------------------------------------------ what a contract is

def test_contracts_are_sorted_by_who_pays_whom(db):
    assert triage.kind_of(_contract(db, 1, kind="courier"), HOME) == triage.KIND_COURIER
    assert triage.kind_of(_contract(db, 2, price=50 * M), HOME) == triage.KIND_PURCHASE
    assert triage.kind_of(_contract(db, 3), HOME) == triage.KIND_BULK
    assert triage.kind_of(_contract(db, 4, reward=80 * M), HOME) == triage.KIND_UPFRONT
    # a price to pay makes it a purchase even with a reward attached, and whoever sent it
    assert triage.kind_of(_contract(db, 5, price=1, reward=80 * M), HOME) == triage.KIND_PURCHASE
    assert triage.kind_of(_contract(db, 6, corp=HOME), HOME) == triage.KIND_OTHER       # your own hand-offs
    assert triage.kind_of(_contract(db, 7, kind="auction"), HOME) == triage.KIND_OTHER


def test_a_purchase_waits_in_the_inbox_until_accepted_and_is_never_a_haul(db):
    trusted = _who(trusted=True)
    arrived = triage.triage(_contract(db, 1, price=50 * M), trusted, home_corp_id=HOME)
    assert (arrived.kind, arrived.lane, arrived.pills) == (triage.KIND_PURCHASE, triage.LANE_INBOX, ["PURCHASE"])
    done = triage.triage(_contract(db, 2, price=50 * M, status="finished"), trusted, home_corp_id=HOME)
    assert done.lane == triage.LANE_FILED
    gone = triage.triage(_contract(db, 3, price=50 * M, status="rejected"), trusted, home_corp_id=HOME)
    assert gone.lane == triage.LANE_IGNORED


def test_hauls_from_trusted_senders_are_jobs_and_the_rest_wait_for_you(db):
    bulk = _contract(db, 1)
    assert triage.triage(bulk, _who(trusted=True), home_corp_id=HOME).lane == triage.LANE_JOB
    cold = triage.triage(bulk, _who(), home_corp_id=HOME)
    assert cold.lane == triage.LANE_INBOX and cold.pills == ["UNTRUSTED"]
    paid = triage.triage(_contract(db, 2, reward=90 * M), _who(), home_corp_id=HOME)
    assert paid.lane == triage.LANE_INBOX and paid.pills == ["UNTRUSTED", "PAID UP FRONT"]
    assert triage.triage(_contract(db, 3, reward=90 * M), _who(trusted=True), home_corp_id=HOME).pills == ["PAID UP FRONT"]
    outside = triage.triage(bulk, _who(in_alliance=False), home_corp_id=HOME)
    assert outside.lane == triage.LANE_INBOX and outside.pills == ["UNTRUSTED", "OUTSIDE ALLIANCE"]
    # an outside alt corp you chose to trust is a customer like any other
    ok = triage.triage(bulk, _who(in_alliance=False, trusted=True), home_corp_id=HOME)
    assert ok.lane == triage.LANE_JOB and ok.pills == ["OUTSIDE ALLIANCE"]
    # not looked up yet is not "outside"
    assert triage.triage(bulk, _who(in_alliance=None, trusted=True), home_corp_id=HOME).pills == []


def test_your_own_marks_win(db):
    assert triage.triage(_contract(db, 1, mark="not_haul"), _who(trusted=True), home_corp_id=HOME).lane == triage.LANE_IGNORED
    # a lent ship (marked by the loan check) is no more work than one you marked yourself, whoever sent it
    assert triage.triage(_contract(db, 7701, mark="loan"), _who(trusted=False), home_corp_id=HOME).lane == triage.LANE_IGNORED
    assert triage.triage(_contract(db, 2, mark="haul"), _who(), home_corp_id=HOME).lane == triage.LANE_JOB
    assert triage.triage(_contract(db, 3, status="cancelled"), _who(trusted=True), home_corp_id=HOME).lane == triage.LANE_IGNORED
    # an accepted item exchange is in your hands: work
    assert triage.triage(_contract(db, 4, status="finished"), _who(trusted=True), home_corp_id=HOME).lane == triage.LANE_JOB


def test_every_courier_is_a_job_unless_a_cap_or_an_outsider_needs_a_decision(db):
    fine = triage.triage(_contract(db, 1, kind="courier", volume=340_000, collateral=40e9), _who(), home_corp_id=HOME)
    assert fine.lane == triage.LANE_JOB and fine.pills == []            # at the caps, not over
    big = triage.triage(_contract(db, 2, kind="courier", volume=340_001), _who(), home_corp_id=HOME)
    assert big.lane == triage.LANE_INBOX and big.pills == ["OVER CAP"] and big.over_cap == ["volume"]
    rich = triage.triage(_contract(db, 3, kind="courier", collateral=41e9), _who(), home_corp_id=HOME)
    assert rich.over_cap == ["collateral"]
    # 50B across everything held: 30B already out + a 25B courier
    held = triage.triage(_contract(db, 4, kind="courier", collateral=25e9), _who(), home_corp_id=HOME, exposure_isk=30e9)
    assert held.over_cap == ["exposure"] and held.lane == triage.LANE_INBOX
    assert triage.triage(_contract(db, 5, kind="courier", collateral=20e9), _who(), home_corp_id=HOME,
                         exposure_isk=30e9).lane == triage.LANE_JOB
    stranger = triage.triage(_contract(db, 6, kind="courier"), _who(in_alliance=False), home_corp_id=HOME)
    assert stranger.lane == triage.LANE_INBOX and stranger.pills == ["OUTSIDE ALLIANCE"]
    # once accepted it is work, whatever the pills say
    flying = triage.triage(_contract(db, 7, kind="courier", volume=400_000, status="in_progress"), _who(), home_corp_id=HOME)
    assert flying.lane == triage.LANE_JOB and flying.pills == ["OVER CAP"]


# ------------------------------------------------------------------ one job or two

def test_contracts_chain_into_one_job_while_each_is_within_twenty_minutes(db):
    rows = [_contract(db, i, minutes=m) for i, m in ((1, 0), (2, 15), (3, 34), (4, 55), (5, 120))]
    other = _contract(db, 9, issuer=9002, name="Someone else", minutes=5)
    groups = triage.chain(rows + [other], lambda c: c.issuer_id)
    assert [[c.contract_id for c in g] for g in groups] == [[1, 2, 3], [9], [4], [5]]
    # exactly 20 minutes still joins; 21 does not
    edge = [_contract(db, 20, issuer=9003, minutes=0), _contract(db, 21, issuer=9003, minutes=20),
            _contract(db, 22, issuer=9003, minutes=41)]
    assert [[c.contract_id for c in g] for g in triage.chain(edge, lambda c: c.issuer_id)] == [[20, 21], [22]]
    assert triage.chain([], lambda c: 1) == []


def test_a_late_contract_starts_a_new_job_once_the_first_is_under_way(db):
    c = _contract(db, 1, minutes=10)
    assert triage.joins(c, T0, started=False)
    assert not triage.joins(c, T0, started=True)                         # accepted or being hauled
    assert not triage.joins(_contract(db, 2, minutes=30), T0, started=False)


def test_couriers_and_item_exchanges_from_one_customer_share_a_job(db):
    group = customers.create_group(db, trusted=True)
    customers.link(db, group, "character", 9001, "Main")
    customers.link(db, group, "corporation", 5002, "Alt Corp Two")
    a = _contract(db, 1, issuer=9001, corp=5001, minutes=0)
    b = _contract(db, 2, issuer=9001, corp=5001, kind="courier", minutes=6)
    c = _contract(db, 3, issuer=9050, name="Alt", corp=5002, corp_name="Alt Corp Two", for_corp=True, minutes=14)
    d = _contract(db, 4, issuer=9099, name="Stranger", corp=5003, corp_name="Elsewhere", minutes=10)
    key = lambda x: customers.profile_of(db, x).key  # noqa: E731
    assert key(a) == key(b) == key(c) == ("group", group.id) and key(d) == ("character", 9099)
    assert [[x.contract_id for x in g] for g in triage.chain([a, b, c, d], key)] == [[1, 2, 3], [4]]


# ------------------------------------------------------------------ destinations

@pytest.mark.parametrize("title, hub", [
    ("deliver to C-N4OD pls", "C-N4OD"), ("C-N", "C-N4OD"), ("haul -> c-n keepstar", "C-N4OD"),
    ("to AC2", "AC2E-3"), ("AC2E-3", "AC2E-3"), ("ac2e", "AC2E-3"), ("R3W", "R3W-XU"), ("r3w-xu fort", "R3W-XU"),
    ("L-A", "L-A5XP"), ("drop in l-a5xp", "L-A5XP"), ("6F", "6F-H3W"), ("supers 6F-H3W", "6F-H3W"),
    ("CN4OD", "C-N4OD")])
def test_the_hub_is_read_from_the_title(title, hub):
    assert triage.destination(title) == hub


@pytest.mark.parametrize("title", [None, "", "thanks!", "AC2X-9 stuff", "R3WXYZ", "16F", "MAC2", "C-NX"])
def test_no_hub_named_means_none(title):
    assert triage.destination(title) is None


def test_two_hubs_in_one_title_are_both_reported_in_order():
    assert triage.hubs_in_title("half to R3W, rest C-N", pricing.DEFAULTS.hubs) == ["R3W-XU", "C-N4OD"]
    assert triage.destination("half to R3W, rest C-N") is None           # the caller splits the batch
    assert triage.hub_aliases("C-N4OD") == ["c-n4od", "cn4od", "c-n"] and "ac2" in triage.hub_aliases("AC2E-3")


def test_assembled_ships_are_flagged_for_repackaging(db):
    from app.models import ContractItem
    from app.services.bulk import store_items
    c = _contract(db, 1)
    store_items(db, c.contract_id, [
        {"record_id": 1, "type_id": 587, "quantity": 1, "is_singleton": True},      # an assembled ship
        {"record_id": 2, "type_id": 34, "quantity": 1000, "is_singleton": False},
        {"record_id": 3, "type_id": 3293, "quantity": 1, "is_singleton": True},     # an assembled container
        {"record_id": 4, "type_id": 35, "quantity": 5}])                             # older row: flag unknown
    db.flush()
    items = [db.get(ContractItem, i) for i in (1, 2, 3, 4)]
    assert [i.is_singleton for i in items] == [True, False, True, None]
    assert [i.record_id for i in triage.needs_repackaging(items)] == [1, 3]
    assert [i.record_id for i in triage.needs_repackaging(items, is_ship=lambda t: t == 587)] == [1]


# ------------------------------------------------------------------ customers

def test_the_sender_is_the_corp_when_issued_for_it_else_the_character(db):
    solo = _contract(db, 1)
    corp = _contract(db, 2, issuer=9002, name="Behind The Corp", corp=5002, corp_name="XYZ Industries", for_corp=True)
    assert customers.sender_of(solo) == ("character", 9001, "Requester")
    assert customers.sender_of(corp) == ("corporation", 5002, "XYZ Industries")


def test_groups_link_move_and_clean_up(db):
    from app.models import HaulCustomerGroup, HaulGroupMember
    g = customers.create_group(db)
    customers.link(db, g, "character", 9001, "Main")
    customers.link(db, g, "character", 9002, "Alt One")
    assert g.display_name == "Main"
    customers.link(db, g, "corporation", 5002, "Main's Alt Corp")
    assert g.display_name == "Main's Alt Corp"                           # the alt corp's name when there is one
    customers.link(db, g, "character", 9002, "Alt One", head=True)
    assert g.display_name == "Alt One"                                   # unless you pick the name it shows under
    g.name = "XYZ Industries"
    assert g.display_name == "XYZ Industries"
    customers.link(db, g, "character", 9001, "Main")                     # twice: nothing new
    assert len(g.members) == 3
    other = customers.create_group(db)
    customers.link(db, other, "character", 9100, "Loner")
    customers.link(db, g, "character", 9100)                             # moved; its old group is left empty and removed
    db.flush()
    assert db.get(HaulCustomerGroup, other.id) is None and len(g.members) == 4
    assert customers.unlink(db, "character", 9100) and not customers.unlink(db, "character", 9100)
    for kind, eid in (("character", 9001), ("character", 9002), ("corporation", 5002)):
        customers.unlink(db, kind, eid)
    assert db.get(HaulCustomerGroup, g.id) is None and db.scalar(__import__("sqlalchemy").select(HaulGroupMember)) is None
    with pytest.raises(customers.LinkError):
        customers.link(db, customers.create_group(db), "alliance", 1)


def test_members_inherit_trust_tier_discount_and_tolerance(db):
    g = customers.create_group(db, trusted=True, discount=0.05, upfront_tolerant=True)
    customers.link(db, g, "corporation", 5002, "Alt Corp Two")
    # a character of the linked alt corp, contracting personally, is the same customer
    who = customers.profile_of(db, _contract(db, 1, issuer=9050, name="Alt", corp=5002, corp_name="Alt Corp Two"))
    assert (who.group_id, who.group_name, who.trusted, who.discount, who.upfront_tolerant) == (
        g.id, "Alt Corp Two", True, 0.05, True)
    stranger = customers.profile_of(db, _contract(db, 2, issuer=9099, name="Stranger", corp=5003))
    assert stranger.group_id is None and not stranger.trusted and stranger.discount == 0


def test_trusting_a_sender_makes_their_next_contract_a_job(db):
    c = _contract(db, 1)
    assert triage.triage(c, customers.profile_of(db, c), home_corp_id=HOME).lane == triage.LANE_INBOX
    g = customers.trust_sender(db, c)
    assert g.trusted and [(m.kind, m.entity_id, m.name) for m in g.members] == [("character", 9001, "Requester")]
    assert triage.triage(c, customers.profile_of(db, c), home_corp_id=HOME).lane == triage.LANE_JOB
    assert customers.trust_sender(db, c).id == g.id                      # again: same group
    # anyone on the current Hauls page's allowed list stays trusted in v2
    old = _contract(db, 2, issuer=9200, name="Old Faithful", corp=5200, corp_name="Legacy Corp")
    assert customers.profile_of(db, old, {"old faithful"}).trusted and not customers.profile_of(db, old).trusted


def test_price_tiers(db, monkeypatch):
    from app.models import Character
    from app.services.jump import _set_json
    db.add(Character(character_id=1, name="Boss", corporation_id=HOME, alliance_id=99000001))
    _set_json(db, customers.CORP_ALLIANCE_KEY, {"5001": 99000001, "5003": 99000777, "5004": 0})
    db.flush()
    assert customers.our_alliances(db) == {99000001}
    ally = customers.profile_of(db, _contract(db, 1, corp=5001))
    assert (ally.tier, ally.in_alliance) == (pricing.TIER_INITIATIVE, True)
    out = customers.profile_of(db, _contract(db, 2, issuer=9002, corp=5003, corp_name="Elsewhere"))
    assert (out.tier, out.in_alliance) == (pricing.TIER_OUTSIDE, False)
    none = customers.profile_of(db, _contract(db, 3, issuer=9003, corp=5004, corp_name="No Alliance"))
    assert none.in_alliance is False
    unknown = customers.profile_of(db, _contract(db, 4, issuer=9004, corp=5999, corp_name="Never Seen"))
    assert unknown.in_alliance is None and unknown.tier == pricing.TIER_OUTSIDE
    cherry = customers.profile_of(db, _contract(db, 5, issuer=9005, corp=5005, corp_name="Cherry Defence Shipyards"))
    assert cherry.tier == pricing.TIER_CHERRY
    # an alt linked to a Cherry member gets Cherry prices
    g = customers.create_group(db)
    customers.link(db, g, "character", 9005, "Cherry Main")
    customers.link(db, g, "character", 9006, "Cherry Alt")
    alt = customers.profile_of(db, _contract(db, 6, issuer=9006, name="Cherry Alt", corp=5001))
    assert alt.tier == pricing.TIER_CHERRY
    g.tier = pricing.TIER_INITIATIVE                                     # a tier set by hand wins
    assert customers.profile_of(db, _contract(db, 7, issuer=9006, corp=5001)).tier == pricing.TIER_INITIATIVE
    _set_json(db, customers.ALLIANCES_KEY, [99000777])
    assert customers.our_alliances(db) == {99000777}


def test_alliances_are_looked_up_once_and_remembered(db, monkeypatch):
    from app.esi import client as esi
    asked = []

    async def fake_get(path, **kw):
        asked.append(path)
        if "5002" in path:
            raise esi.EsiError(503, "down")
        return {"alliance_id": 99000001} if "5001" in path else {"name": "No alliance"}
    monkeypatch.setattr(esi, "get", fake_get)
    assert asyncio.run(customers.refresh_alliances({5001, 5002, 5003, 0})) == 2
    db.expire_all()
    assert customers.alliance_of_corp(db, 5001) == 99000001 and customers.alliance_of_corp(db, 5003) == 0
    assert customers.alliance_of_corp(db, 5002) is None                  # failed: asked again next time
    asked.clear()
    assert asyncio.run(customers.refresh_alliances({5001, 5002, 5003})) == 0 and asked == ["/corporations/5002/"]


def test_a_senders_alliance_is_looked_up_by_the_contract_sync_and_asked_again_weekly(db, monkeypatch):
    """Nothing used to fill the corporation-to-alliance list, so nobody outside the home corp
    got the Initiative tier by itself and the "outside the alliance" flag never showed. The
    contract sync now looks up the corporations of recent senders, and asks again after a
    week, since corporations join and leave alliances."""
    from app.db import utcnow
    from app.esi import client as esi
    from app.services.jump import _get_json, _set_json
    _set_json(db, customers.ALLIANCES_KEY, [99000001])                    # the alliance you serve
    _contract(db, 31, issuer=9101, name="Ally", corp=5101, corp_name="Ally Corp")
    _contract(db, 32, issuer=9102, name="Stranger", corp=5102, corp_name="Far Corp")
    db.commit()
    assert customers.corps_to_check(db) >= {5101, 5102}
    assert customers.in_alliance(db, 5101) is None and customers.in_alliance(db, 5102) is None      # not looked up yet
    answers = {5101: 99000001, 5102: 99000555}
    asked = []

    async def fake_get(path, **kw):
        cid = int(path.strip("/").split("/")[1])
        asked.append(cid)
        return {"alliance_id": answers[cid]} if answers.get(cid) else {"name": "No alliance"}
    monkeypatch.setattr(esi, "get", fake_get)
    assert asyncio.run(customers.refresh_alliances(customers.corps_to_check(db))) >= 2
    db.expire_all()
    assert customers.in_alliance(db, 5101) is True and customers.in_alliance(db, 5102) is False
    asked.clear()
    assert asyncio.run(customers.refresh_alliances({5101, 5102})) == 0 and asked == []           # fresh: not asked again

    # Over a week later Ally Corp has left the alliance: asked again, and the answer changes.
    old = (utcnow() - timedelta(days=8)).isoformat()
    _set_json(db, customers.CORP_CHECKED_KEY, {k: old for k in _get_json(db, customers.CORP_CHECKED_KEY, {})})
    db.commit()
    answers[5101] = 0
    assert asyncio.run(customers.refresh_alliances({5101, 5102})) == 1 and sorted(asked) == [5101, 5102]
    db.expire_all()
    assert customers.in_alliance(db, 5101) is False

    # A long list is worked through a few at a time, the ones never asked first.
    asked.clear()
    many = set(range(6000, 6000 + customers.LOOKUPS_PER_RUN + 10))
    asyncio.run(customers.refresh_alliances(many | {5101}))
    assert len(asked) == customers.LOOKUPS_PER_RUN and 5101 not in asked


# ------------------------------------------------------------------ quote block

def test_a_blocked_person_gets_a_message_instead_of_a_quote(db):
    from app.services.jump import _set_json
    assert customers.quote_block(db, discord_user_id=111) is None
    customers.set_discord_block(db, 111, True, "Take it up with your own bot.", discord_name="rival")
    assert customers.quote_block(db, discord_user_id=111) == "Take it up with your own bot."
    customers.set_discord_block(db, 222, True)                           # no message of its own: the default
    assert customers.quote_block(db, discord_user_id=222) == customers.DEFAULT_BLOCK_MESSAGE
    _set_json(db, customers.BLOCK_MESSAGE_KEY, "Not today.")
    assert customers.quote_block(db, discord_user_id=222) == "Not today."
    customers.set_discord_block(db, 111, False)
    assert customers.quote_block(db, discord_user_id=111) is None


def test_blocking_a_customer_group_covers_every_linked_character_and_account(db):
    from app.db import utcnow
    from app.models import HaulDiscordUser
    g = customers.create_group(db)
    customers.link(db, g, "character", 9001, "Rival Main")
    customers.link(db, g, "corporation", 5002, "Rival Alt Corp")
    customers.set_group_block(db, g, True, "Sorry, no quotes for you.")
    assert customers.quote_block(db, character_id=9001) == "Sorry, no quotes for you."
    assert customers.quote_block(db, character_id=9050, corporation_id=5002) == "Sorry, no quotes for you."
    assert customers.quote_block(db, corporation_id=5002) == "Sorry, no quotes for you."
    assert customers.quote_block(db, character_id=9777, corporation_id=5003) is None
    # a Discord account that linked one of the group's characters is covered too
    db.add(HaulDiscordUser(discord_user_id=333, character_id=9001, linked_at=utcnow()))
    db.flush()
    assert customers.quote_block(db, discord_user_id=333) == "Sorry, no quotes for you."
    # a block is about quotes only: their contracts are triaged as before
    who = customers.profile_of(db, _contract(db, 1, issuer=9001, name="Rival Main"))
    assert who.quotes_blocked and who.block_message == "Sorry, no quotes for you."
    assert triage.triage(_contract(db, 2, issuer=9001, kind="courier"), who, home_corp_id=HOME).lane == triage.LANE_JOB
    customers.set_group_block(db, g, False)
    assert customers.quote_block(db, discord_user_id=333) is None


# ------------------------------------------------------------------ competitor table


def test_the_newest_quote_for_a_route_is_the_one_used(db):
    competitors.seed(db)
    competitors.add(db, "AC2E-3", "C-N4OD", 46 * M, m3=300_000, quoted_on=T0)
    competitors.add(db, "C-N4OD", "AC2E-3", 45 * M, quoted_on=T0 - timedelta(days=3))
    competitors.add(db, "AC2E-3", "C-N4OD", 99 * M, competitor="Someone Else", quoted_on=T0 + timedelta(days=1))
    assert competitors.saved_map(db)[pricing._rk("AC2E-3", "C-N4OD")] == 46 * M
    hist = competitors.history(db, "c-n4od", "ac2e-3")
    assert [q.price for q in hist][:2] == [99 * M, 46 * M] and len(hist) == 4
    price, source = pricing.competitor_price(pricing.Route("AC2E-3", "C-N4OD", 5.661), competitors.saved_map(db))
    assert (price, source) == (46 * M, "quote")


# ------------------------------------------------------------------ snapshots

def test_a_snapshot_keeps_the_three_prices_as_they_stood(db):
    saved = {pricing._rk("AC2E-3", "C-N4OD"): 43_888_800}
    q = pricing.courier_quote(pricing.Route("AC2E-3", "C-N4OD", 5.661), 250_000, 14 * M, saved=saved)
    row = snapshots.record(db, q, label="AC2E-3 → C-N4OD · 250,000 m³", contract_id=77)
    saved[pricing._rk("AC2E-3", "C-N4OD")] = 60 * M                       # the market moves later
    got = snapshots.latest(db, contract_id=77)
    assert got.id == row.id and got.competitor == 43_888_800 and got.rule == "undercut"
    s = snapshots.strip(got)
    assert s["you"] == pytest.approx(41_869_915.2) and s["vs_competitor"] == pytest.approx(-0.046)
    assert s["rate_card"] == 36_750_000 and s["profit"] == pytest.approx(27_869_915.2)
    assert json.loads(got.data)["load_class"] == 3 and snapshots.latest(db, contract_id=78) is None


def test_ledger_totals(db):
    rows = []
    for comp, card, price, fuel, rule in ((50, 60, 45, 10, "undercut"), (30, 36.75, 29.8, 14.8, "lifted"),
                                          (30, 36.75, 37.2, 22.2, "floor"), (100, 100, 80, 20, "undercut")):
        q = pricing.Quote(kind="courier", price=price * M, competitor=comp * M, rate_card=card * M,
                          fuel=fuel * M, rule=rule)
        rows.append(snapshots.record(db, q))
    t = snapshots.totals(rows)
    assert (t["count"], t["under"], t["level"], t["over"]) == (4, 3, 0, 1)
    assert t["floor_over_competitor"] == 1 and t["left_on_table"] == pytest.approx(10 * M)   # 80M vs 90M
    assert t["revenue"] == pytest.approx(192 * M) and t["profit"] == pytest.approx(125 * M)
    assert snapshots.totals([])["avg_vs_competitor"] is None


# ------------------------------------------------------------------ the sweep

def test_the_inbox_and_the_purchase_ping(db):
    from app.models import Notification
    from sqlalchemy import select
    _contract(db, 1, price=50 * M, title="the plates you asked for")              # a purchase, arrived
    _contract(db, 2, issuer=9002, name="Cold Caller", corp=5002)                   # untrusted bulk
    _contract(db, 3, issuer=9003, name="Regular", corp=5003, kind="courier")       # a courier: a job
    _contract(db, 4, issuer=9004, name="Us", corp=HOME)                            # your own: none of v2's business
    _contract(db, 5, issuer=9005, name="Rich", corp=5005, kind="courier", collateral=45e9)
    _contract(db, 6, issuer=9006, name="Flying", corp=5006, kind="courier", collateral=30e9, status="in_progress")
    db.commit()
    assert intake.exposure(db) == 30e9
    rows = {c.contract_id: t for c, _who_, t in intake.sweep(db)}
    assert set(rows) == {1, 2, 3, 5, 6} and rows[3].lane == triage.LANE_JOB
    assert rows[5].over_cap == ["collateral", "exposure"]
    assert sorted(c.contract_id for c, _w, _t in intake.inbox(db)) == [1, 2, 5]
    assert intake.notify_purchases(db) == 1 and intake.notify_purchases(db) == 0   # once per purchase
    note = db.scalar(select(Notification).where(Notification.kind == intake.KIND_PURCHASE_PING))
    assert note.ref == "contract:1" and "Requester" in note.body and "the plates you asked for" in note.body
    from app.models import Contract
    db.get(Contract, 1).status = "finished"                                         # accepted: filed, no new ping
    db.commit()
    assert intake.notify_purchases(db) == 0 and 1 not in {c.contract_id for c, _w, _t in intake.inbox(db)}


# ------------------------------------------------------------------ the migration

def test_the_v2_tables_migrate_up_and_back(tmp_path):
    import sqlite3
    from tests.test_migrations import alembic
    wanted = {"hv2_customer_groups", "hv2_group_members", "hv2_competitor_quotes", "hv2_price_snapshots",
              "hv2_credit_ledger", "hv2_discord_users"}

    def state():
        with sqlite3.connect(tmp_path / "conserve-mass.db") as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            cols = {r[1] for r in con.execute("PRAGMA table_info(contract_items)")}
        return tables, cols
    alembic(tmp_path, "upgrade", "head")
    tables, cols = state()
    assert wanted <= tables and "is_singleton" in cols
    from app import models  # noqa: F401
    from app.db import Base
    with sqlite3.connect(tmp_path / "conserve-mass.db") as con:           # every model column exists in the migrated table
        for t in wanted:
            have = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
            assert {c.name for c in Base.metadata.tables[t].columns} == have, t
    alembic(tmp_path, "downgrade", "0045_audit_indexes")
    tables, cols = state()
    assert not wanted & tables and "is_singleton" not in cols and "contract_items" in tables
    alembic(tmp_path, "upgrade", "head")
    assert wanted <= state()[0]

