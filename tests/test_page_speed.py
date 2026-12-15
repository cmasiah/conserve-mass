"""Pages that were slow on real data: Discord (a request per channel), Cherry Orchard (the hulls
and parts worked out over and over, from every item type in EVE) and Doctrines (waiting on Jita
prices that were merely an hour old)."""
import asyncio
from types import SimpleNamespace

from sqlalchemy import event

from app.models import SdeType
from tests.test_cherry import _fill, sde  # noqa: F401


# ---------------------------------------------------------------- Discord

class _Perms:
    def __init__(self, value):
        self.value = value


def _bot(perms_by_channel):
    from app.services import discord_posts as dp
    channels = {cid: SimpleNamespace(name=f"ch{cid}", permissions_for=lambda me, v=v: _Perms(v))
                for cid, v in perms_by_channel.items()}
    guild = SimpleNamespace(me=object(), get_channel=channels.get)

    class Http:
        async def get_channel(self, _cid):
            raise AssertionError("asked Discord although the server is in memory")
    return SimpleNamespace(is_ready=lambda: True, user=SimpleNamespace(id=1), get_guild=lambda _g: guild,
                           http=Http()), dp


def test_channel_checks_read_the_bots_memory_not_discord(monkeypatch):
    from app.services import discord_posts as dp
    monkeypatch.setattr(dp, "get_settings", lambda: SimpleNamespace(discord_guild_id=5))
    dp._checks.clear()
    view_send = dp.PERM["View Channel"] | dp.PERM["Send Messages"]
    bot, _ = _bot({10: view_send, 11: dp.PERM["View Channel"]})
    got = asyncio.run(dp.channel_checks({10: dp.BASE_NEEDS, 11: dp.BASE_NEEDS, 12: dp.BASE_NEEDS}, bot=bot))
    assert got[10]["state"] == "ok"
    assert got[11]["state"] == "bad" and "Send Messages" in got[11]["text"]
    assert got[12]["state"] == "bad"                                  # gone, or out of the bot's sight
    dp._checks.clear()


def test_the_bot_keeps_the_server_in_memory():
    from app.discord_bot import ConserveMassBot
    import inspect
    assert "intents.guilds = True" in inspect.getsource(ConserveMassBot.__init__)


# ---------------------------------------------------------------- Cherry Orchard

def test_cherry_works_out_hulls_once_per_request_and_never_reads_every_type(db, sde):  # noqa: F811
    from app.services import cherry
    db.bulk_insert_mappings(SdeType, [{"type_id": 2_000_000 + i, "name": f"Filler {i}", "group_id": 7000,
                                       "category_id": 7, "volume": 1.0, "published": True} for i in range(300)])
    db.commit()
    _fill(db, "Box A", "Naglfar Blueprint\t3\nLadar-FTL Interlink Communicator\t7")
    loaded = []
    listen = lambda session, ctx: loaded.extend(  # noqa: E731
        o for o in session.identity_map.values() if isinstance(o, SdeType) and o.type_id >= 2_000_000)
    event.listen(db, "loaded_as_persistent", listen)
    calls = []
    real = cherry._hull_groups
    cherry._hull_groups = lambda d: calls.append(1) or real(d)
    try:
        cherry.hull_groups(db)
        db.commit()                     # the first read may settle contract relevance (a write)
        calls.clear()
        cherry.critical(db), cherry.part_groups(db), cherry.hull_groups(db), cherry.low_parts(db)
        assert len(calls) == 1 and not loaded
        def naglfar():
            return next(h for g in cherry.hull_groups(db) for h in g["hulls"] if h["name"] == "Naglfar")
        assert naglfar()["count"] == 3
        naglfar()["count"] = -99                                   # callers get copies
        assert naglfar()["count"] == 3
        _fill(db, "Box A", "Naglfar Blueprint\t1")                 # a write: worked out again
        assert naglfar()["count"] == 1 and len(calls) >= 2
    finally:
        cherry._hull_groups = real
        event.remove(db, "loaded_as_persistent", listen)


# ---------------------------------------------------------------- Doctrines

def test_old_prices_draw_the_page_now_and_refresh_behind_it(db, monkeypatch):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import prices
    db.add(MarketPrice(type_id=34, jita_sell=5.0, source="fuzzwork", updated_at=utcnow() - timedelta(hours=3)))
    db.commit()
    started = []

    async def slow(ids, force=False):
        started.append(ids)
        await asyncio.sleep(30)
    monkeypatch.setattr(prices, "ensure", slow)

    async def go():
        t = asyncio.get_running_loop().time()
        await prices.ensure_quick({34})
        took = asyncio.get_running_loop().time() - t
        await asyncio.sleep(0)                                     # let the background refresh start
        for task in list(prices._refreshing):
            task.cancel()
        return took
    assert asyncio.run(go()) < 1 and started == [{34}]

    async def never_priced():
        try:
            await prices.ensure_quick({35}, wait=0.05)
        except asyncio.TimeoutError:
            return "waited"
    assert asyncio.run(never_priced()) == "waited"            # an item never priced is still waited for


def test_janice_counts_price_checks_and_appraisals_apart(db):
    """The panel's 7-day count was mostly the app's own hourly Jita price checks, which read as
    if someone had pasted that many Janice links."""
    from app.services import janice_usage
    janice_usage._pending.clear()
    for _ in range(5):
        janice_usage.note(200)                          # Jita price checks
    janice_usage.note(200, kind="appraisals")           # one Janice link
    janice_usage.flush(db)
    db.commit()
    s = janice_usage.summary(db)
    assert (s["week"], s["week_prices"], s["week_appraisals"], s["today_appraisals"]) == (6, 5, 1, 1)


def test_jita_prices_come_from_fuzzwork_even_with_a_janice_key(db, monkeypatch):
    from app.models import MarketPrice
    from app.services import janice_usage, prices
    prices.set_janice_key(db, "saved-key")
    db.commit()
    asked = []

    async def fuzz(ids):
        asked.append(list(ids))
        return {t: (1.0, 2.0) for t in ids}
    monkeypatch.setattr(prices, "_fuzzwork", fuzz)
    janice_usage._pending.clear()
    asyncio.run(prices.ensure({34, 35}))
    db.expire_all()
    assert asked == [[34, 35]] and not janice_usage._pending          # no Janice call counted
    assert db.get(MarketPrice, 34).source == "fuzzwork"
