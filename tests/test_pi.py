

def test_a_factory_cycling_when_eve_last_saw_it_still_counts_while_fed():
    """EVE only refreshes a colony when it's opened in game: two days later the last cycle
    start is old, but a fed factory that was cycling then is still cycling."""
    from datetime import datetime, timedelta, timezone
    from app.services.pi import factory_running
    now = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    seen = now - timedelta(hours=46)
    mid = seen - timedelta(minutes=10)                          # 10 minutes into a 30-minute cycle then
    assert factory_running(1800, mid, now, seen, fed=True)
    assert not factory_running(1800, mid, now, seen, fed=False)                  # extractors done: it stops
    assert not factory_running(1800, seen - timedelta(hours=2), now, seen, fed=True)   # idle back then: idle
    assert factory_running(1800, now - timedelta(minutes=5), now, None, fed=False)      # mid-cycle now
    assert not factory_running(0, mid, now, seen, fed=True)
