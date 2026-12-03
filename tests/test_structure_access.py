"""Structures no character can dock at: lookups back off instead of repeating 403s."""
import asyncio
from datetime import timedelta

STRUCT = 1_046_043_866_205


def test_structure_403s_back_off_and_skip_characters_already_refused(db, monkeypatch):
    from app.db import utcnow
    from app.esi import client as esi
    from app.esi import resolver
    from app.esi.usage import hint
    from app.models import Location

    calls = []

    async def fake_get(path, token=None, **kw):
        calls.append(token)
        raise esi.EsiError(403, "Forbidden")

    async def fake_token(db, cid):
        return f"tok{cid}"
    monkeypatch.setattr(esi, "get", fake_get)
    monkeypatch.setattr(esi, "access_token", fake_token)
    monkeypatch.setattr(resolver, "structure_readers",
                        lambda db, prefer=(): [(1, "A"), (2, "B"), (3, "C")])

    def lookup():
        asyncio.run(resolver.resolve_location(db, STRUCT))
        return db.get(Location, STRUCT)

    loc = lookup()
    assert calls == ["tok1", "tok2", "tok3"] and loc.access_fails == 1 and loc.denied == "1,2,3"
    # Within the wait: nothing is asked.
    calls.clear()
    lookup()
    assert calls == []
    # After the wait only one refused character is asked again, not all three.
    loc.resolved_at = utcnow() - timedelta(hours=13)
    lookup()
    assert len(calls) == 1 and loc.access_fails == 2
    # Each failure doubles the wait; after five failed rounds it stops asking for good.
    assert resolver.retry_wait(loc) == timedelta(days=1)
    loc.access_fails = 4
    assert resolver.retry_wait(loc) == timedelta(days=4)
    loc.access_fails = resolver.GIVE_UP_AFTER
    assert resolver.retry_wait(loc) == resolver.NEVER and resolver.gave_up(loc)
    calls.clear()
    loc.resolved_at = utcnow() - timedelta(days=400)
    lookup()
    assert calls == []                      # nobody new to ask: it stays stopped
    # A new character gets asked; one that can dock clears the record.
    monkeypatch.setattr(resolver, "structure_readers",
                        lambda db, prefer=(): [(1, "A"), (2, "B"), (3, "C"), (4, "D")])

    async def ok_for_4(path, token=None, **kw):
        calls.append(token)
        if token == "tok4":
            return {"name": "AC2E-3 - Sotiyo", "solar_system_id": 30000001, "type_id": 35827}
        raise esi.EsiError(403, "Forbidden")

    async def system(sid):
        return "AC2E-3", -0.38
    monkeypatch.setattr(esi, "get", ok_for_4)
    monkeypatch.setattr(resolver, "_system", system)
    loc.resolved_at = utcnow() - timedelta(days=31)
    calls.clear()
    loc = lookup()
    assert calls[0] == "tok4" and loc.name == "AC2E-3 - Sotiyo"
    assert loc.access_fails == 0 and loc.denied == ""
    assert "access list" in hint(403, f"/universe/structures/{STRUCT}")
    assert "Director" in hint(403, "/corporations/1/blueprints")
