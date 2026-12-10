"""Daily downtime: ESI isn't asked, and the errors around it are folded away on System."""
import asyncio
import time
from datetime import datetime, timezone

import pytest

from app.esi import client as esi, usage


def test_calls_pause_through_daily_downtime(monkeypatch):
    at = datetime(2026, 12, 9, 11, 5, tzinfo=timezone.utc)
    assert esi.in_downtime(at) and not esi.in_downtime(at.replace(hour=11, minute=20))
    assert esi.in_downtime(at.replace(hour=10, minute=58)) and not esi.in_downtime(at.replace(hour=10, minute=57))
    monkeypatch.setattr(esi, "in_downtime", lambda now=None: True)
    monkeypatch.setattr(esi, "DOWNTIME_PAUSE", True)
    with pytest.raises(esi.EsiError) as e:
        asyncio.run(esi.get("/status/"))
    assert e.value.status == 503 and "downtime" in str(e.value)


def test_same_errors_fold_into_one_row_and_downtime_ones_are_marked(monkeypatch):
    usage.reset()
    base = datetime(2026, 12, 9, 11, 3, tzinfo=timezone.utc).timestamp()
    for i, path in enumerate(["/characters/1/blueprints", "/characters/2/blueprints", "/characters/1/blueprints"]):
        usage._failures.append(usage.Failure(base + i, "GET", path, "Personal blueprints", 502, "unroutable"))
    usage._failures.append(usage.Failure(base + 7200, "GET", "/characters/1/assets", "Personal assets", 504, "Timeout"))
    rows = usage.recent_failures()
    assert [(r["family"], r["count"], r["downtime"]) for r in rows] == [("Personal assets", 1, False), ("Personal blueprints", 3, True)]
    assert rows[1]["paths"] == ["/characters/1/blueprints", "/characters/2/blueprints"]
    usage.reset()
