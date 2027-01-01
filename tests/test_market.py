"""Wallet, market orders, planets (ESI sync) and the Discord alerts built on them."""
import asyncio
import json
from datetime import timedelta

from sqlalchemy import func, select

from tests.test_assets import client  # noqa: F401 (fixture)
from tests.test_blueprints_esi import ALL_SCOPES, NOW, _add_char, fake  # noqa: F401

MORE = " esi-wallet.read_character_wallet.v1 esi-markets.read_character_orders.v1 esi-planets.manage_planets.v1"
JITA44 = 60003760
PILOT = 2117000001


def _routes():
    return {
        ("GET", f"/characters/{PILOT}/wallet"): 2.5e9,
        ("GET", f"/characters/{PILOT}/wallet/transactions"): [
            {"transaction_id": 1, "date": "2026-11-29T10:00:00Z", "type_id": 34, "quantity": 1000,
             "unit_price": 4.5, "is_buy": True, "location_id": JITA44, "journal_ref_id": 11},
            {"transaction_id": 2, "date": "2026-11-29T11:00:00Z", "type_id": 2001, "quantity": 1,
             "unit_price": 3.4e9, "is_buy": False, "location_id": JITA44, "journal_ref_id": 12}],
        ("GET", f"/characters/{PILOT}/wallet/journal"): [
            {"id": 21, "date": "2026-11-29T11:00:00Z", "ref_type": "transaction_tax", "amount": -1.1e8,
             "context_id": 2, "context_id_type": "market_transaction_id"},
            {"id": 22, "date": "2026-11-29T09:00:00Z", "ref_type": "industry_job_tax", "amount": -2e6,
             "context_id": 501, "context_id_type": "industry_job_id"}],
        ("GET", f"/characters/{PILOT}/orders"): [
            {"order_id": 77, "type_id": 2001, "location_id": JITA44, "region_id": 10000002,
             "price": 3.5e9, "volume_remain": 2, "volume_total": 3, "issued": "2026-11-28T00:00:00Z",
             "duration": 90}],
        ("GET", "/markets/10000002/orders"): [
            {"order_id": 77, "type_id": 2001, "location_id": JITA44, "price": 3.5e9, "is_buy_order": False},
            {"order_id": 78, "type_id": 2001, "location_id": JITA44, "price": 3.45e9, "is_buy_order": False},
            {"order_id": 79, "type_id": 2001, "location_id": 1, "price": 1.0, "is_buy_order": False},
            {"order_id": 80, "type_id": 2001, "location_id": JITA44, "price": 3.1e9, "is_buy_order": True}],
        ("GET", f"/characters/{PILOT}/planets"): [
            {"planet_id": 40000001, "planet_type": "barren", "solar_system_id": 30000142,
             "upgrade_level": 5, "num_pins": 9, "last_update": "2026-11-29T00:00:00Z"}],
        ("GET", f"/characters/{PILOT}/planets/40000001"): {"pins": [
            {"pin_id": 1, "type_id": 3060, "expiry_time": (NOW + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "extractor_details": {"product_type_id": 2268, "qty_per_cycle": 5000, "cycle_time": 1800,
                                   "heads": [{}, {}]}},
            {"pin_id": 2, "type_id": 2480, "schematic_id": 121}]},
    }


def test_wallet_orders_and_planets_sync(db, fake):
    from app.models import MarketBest, MarketOrder, PiColony, WalletJournal, WalletTransaction
    from app.services import market
    _add_char(db, PILOT, "Trader", ALL_SCOPES + MORE)
    _add_char(db, PILOT + 1, "No extra scopes", ALL_SCOPES)
    db.commit()
    f = fake(_routes())
    asyncio.run(market.sync_wallets())
    asyncio.run(market.sync_orders())
    asyncio.run(market.sync_planets())
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(WalletTransaction)) == 2
    assert db.get(WalletJournal, (22, "character", PILOT, 0)).context_id == 501
    from app.models import WalletBalance
    assert [b.balance for b in db.scalars(select(WalletBalance))] == [2.5e9]       # one snapshot per sync that changed it
    o = db.get(MarketOrder, 77)
    assert o.price == 3.5e9 and not o.is_buy and o.character_id == PILOT
    b = db.get(MarketBest, (JITA44, 2001))
    assert b.best_sell == 3.45e9 and b.sell_ids == "78" and b.best_buy == 3.1e9
    col = db.get(PiColony, (PILOT, 40000001))
    pins = json.loads(col.pins)
    assert col.upgrade_level == 5 and pins[0]["product_type_id"] == 2268 and pins[0]["heads"] == 2
    assert not [c for c in f.calls if str(PILOT + 1) in c[1]]          # no scopes, not asked
    # Again: transactions aren't stored twice.
    asyncio.run(market.sync_wallets())
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(WalletTransaction)) == 2


def test_alerts_fire_once_per_occurrence(db, fake):
    from app.models import Notification
    from app.services import alerts, market
    _add_char(db, PILOT, "Trader", ALL_SCOPES + MORE)
    db.commit()
    fake(_routes())
    asyncio.run(market.sync_orders())
    asyncio.run(market.sync_planets())
    db.expire_all()
    alerts.queue_alerts(db)
    db.commit()
    kinds = {n.kind for n in db.scalars(select(Notification))}
    assert {"order_undercut", "pi_extractor"} <= kinds
    n_before = db.scalar(select(func.count()).select_from(Notification))
    alerts.queue_alerts(db)                      # still true: nothing new
    db.commit()
    assert db.scalar(select(func.count()).select_from(Notification)) == n_before
    # The undercut clears (we're cheapest again), then happens again: a second alert.
    from app.models import MarketBest
    b = db.get(MarketBest, (JITA44, 2001))
    b.best_sell, b.sell_ids = 3.5e9, "77"
    db.commit()
    alerts.queue_alerts(db)
    b.best_sell, b.sell_ids = 3.3e9, "99"
    db.commit()
    alerts.queue_alerts(db)
    db.commit()
    undercuts = db.scalars(select(Notification).where(Notification.kind == "order_undercut")).all()
    assert len(undercuts) == 2 and "3,300,000,000.00" in undercuts[-1].title


def test_market_and_planets_pages(client, db, fake):
    from app.models import CharacterSkill, EntityName
    from app.services import market
    _add_char(db, PILOT, "Trader", ALL_SCOPES + MORE)
    for i, (name, lvl) in enumerate((("Interplanetary Consolidation", 4), ("Command Center Upgrades", 5),
                                     ("Planetology", 3), ("Advanced Planetology", 0), ("Remote Sensing", 2))):
        db.add(EntityName(entity_id=2400 + i, name=name, category="inventory_type"))
        db.add(CharacterSkill(character_id=PILOT, skill_id=2400 + i, trained_level=lvl, active_level=lvl))
    db.commit()
    fake(_routes())
    asyncio.run(market.sync_wallets())
    asyncio.run(market.sync_orders())
    asyncio.run(market.sync_planets())
    html = client.get("/industry/market").text
    assert "undercut 1.43%" in html and "3,450,000,000.00" in html
    html = client.get("/industry/pi?view=planets").text
    assert "64%" in html and "1 of 5" in html and '["Command centre", "5 of 5", ""]' in html and "2h" in html and "Deluge" in html
    from app.web.routes.market import pi_readiness
    full = pi_readiness({n: 5 for n in ("Interplanetary Consolidation", "Command Center Upgrades", "Planetology",
                                        "Advanced Planetology", "Remote Sensing")})
    assert full["pct"] == 100 and full["planets"] == 6


def test_pi_alert_is_one_line_per_character_without_its_planets(db):
    import json as _j
    from datetime import timedelta as td

    from app.db import utcnow
    from app.models import PiColony
    from app.services import alerts
    now = utcnow()
    iso = lambda h: (now + td(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _add_char(db, PILOT, "Aldois", ALL_SCOPES + MORE)
    for pid, h in ((1, 3), (2, 3.5), (3, -1), (4, 9)):          # 3 inside 4h (one stopped), 1 later
        db.add(PiColony(character_id=PILOT, planet_id=pid, planet_type="gas", solar_system_id=30000142, upgrade_level=5,
                        num_pins=1, pins=_j.dumps([{"pin_id": 1, "product_type_id": 2268, "expiry_time": iso(h)}])))
    db.commit()
    got = alerts.pi_alerts(db, now)
    assert len(got) == 1
    a = got[0]
    assert a.title == "🪐 Aldois: 3 planets ending within 4h (1 already stopped)"
    assert a.body == "" and a.group == "pi" and a.line == "**Aldois**: 3 planets ending within 4h (1 already stopped)"


def test_planet_alerts_for_several_characters_go_out_as_one_message(db):
    """Two characters' extractors ending together = ONE DM with a line each, no planet list.
    A character who joins later gets its own; nobody already told is repeated."""
    import json as _j
    from datetime import timedelta as td

    from sqlalchemy import select
    from app.db import utcnow
    from app.models import PiColony
    from app.models.core import Notification
    from app.services import alerts
    now = utcnow()
    iso = lambda h: (now + td(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")   # noqa: E731

    def colonies(cid, count, start):
        for n in range(count):
            db.add(PiColony(character_id=cid, planet_id=start + n, planet_type="gas", solar_system_id=30000142, upgrade_level=5,
                            num_pins=1, pins=_j.dumps([{"pin_id": 1, "product_type_id": 2268, "expiry_time": iso(3)}])))
    _add_char(db, PILOT, "Atari", ALL_SCOPES + MORE)
    _add_char(db, PILOT + 1, "Aucie", ALL_SCOPES + MORE)
    _add_char(db, PILOT + 2, "Third", ALL_SCOPES + MORE)
    colonies(PILOT, 6, 100)
    colonies(PILOT + 1, 4, 200)
    db.commit()
    alerts.queue_alerts(db)
    db.commit()
    sent = db.scalars(select(Notification).where(Notification.kind == "pi_extractor")).all()
    assert len(sent) == 1 and sent[0].title == "🪐 PI extractors need a restart"
    assert sent[0].body == "• **Atari**: 6 planets ending within 4h\n• **Aucie**: 4 planets ending within 4h"
    alerts.queue_alerts(db)                                   # nothing new: nothing sent
    colonies(PILOT + 2, 1, 300)
    db.commit()
    alerts.queue_alerts(db)
    db.commit()
    sent = db.scalars(select(Notification).where(Notification.kind == "pi_extractor").order_by(Notification.id)).all()
    assert len(sent) == 2 and sent[1].title == "🪐 Third: 1 planet ending within 4h" and not sent[1].body


def test_a_character_due_a_little_later_rides_along_and_is_not_sent_again(db):
    """Extractors set minutes apart cross the 4h line on different checks. Whoever is due within
    the next hour joins the first message, and is not messaged again when their turn comes."""
    import json as _j
    from datetime import timedelta as td

    from sqlalchemy import select
    from app.db import utcnow
    from app.models import PiColony
    from app.models.core import Notification
    from app.services import alerts
    now = utcnow()
    iso = lambda h: (now + td(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")   # noqa: E731

    def colonies(cid, count, start, hours):
        for n in range(count):
            db.add(PiColony(character_id=cid, planet_id=start + n, planet_type="gas", solar_system_id=30000142, upgrade_level=5,
                            num_pins=1, pins=_j.dumps([{"pin_id": 1, "product_type_id": 2268, "expiry_time": iso(hours)}])))
    _add_char(db, PILOT, "Atari", ALL_SCOPES + MORE)
    _add_char(db, PILOT + 1, "Nyxx", ALL_SCOPES + MORE)
    colonies(PILOT + 1, 6, 200, 4.2)                          # just outside the 4h window
    db.commit()
    alerts.queue_alerts(db)
    db.commit()
    assert not db.scalars(select(Notification).where(Notification.kind == "pi_extractor")).all()   # early alone: silence
    colonies(PILOT, 6, 100, 3.9)
    db.commit()
    alerts.queue_alerts(db)
    db.commit()
    (one,) = db.scalars(select(Notification).where(Notification.kind == "pi_extractor")).all()
    assert one.body == "• **Atari**: 6 planets ending within 4h\n• **Nyxx**: 6 planets ending within 5h"
    later = alerts.pi_alerts(db, now + td(minutes=20))        # Nyxx is now inside 4h: the same key, so nothing new
    armed = _j.loads(db.get(alerts.Setting, alerts.STATE_KEY).value)
    assert all(a.key in armed for a in later) and not any(a.early for a in later)


def test_the_paid_notice_leads_with_the_isk_in_big_type():
    """Return contract accepted: the ISK earned is a headline on the card, not a small field."""
    from app.discord_bot import COLORS, dm_card
    from app.services.bulk import fmt_isk
    body = f"# +{fmt_isk(40_500_000)} ISK\n**Zero gotime 11** accepted the return contract."
    card = dm_card("💰 Paid: return contract accepted", body, None, "status_accepted")["embed"]
    assert card.description.startswith("# +40.50M ISK\n") and not card.fields and card.colour.value == COLORS["status_accepted"] == 0x22C55E
