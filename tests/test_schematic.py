"""The in-game 2D map layout, read out of CCP's static-data zip."""
import asyncio
import io
import json
import os
import zipfile

import httpx
import pytest

ROWS = [{"_key": 30000142, "position2D": {"x": 1.5e17, "y": -2.0e17}},
        {"_key": 30000144, "position2D": {"x": 1.6e17, "y": -2.1e17}}]


def _zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("types.jsonl", os.urandom(300_000), compress_type=zipfile.ZIP_STORED)  # big
        z.writestr("mapSolarSystems.jsonl", "\n".join(json.dumps(r) for r in ROWS))
        z.writestr("zzz.jsonl", "y" * 10)
    return buf.getvalue()


def _client(monkeypatch, data, ranges=True, seen=None):
    real = httpx.AsyncClient

    def handler(request):
        url = str(request.url)
        if url.endswith("latest.jsonl"):
            return httpx.Response(200, text='{"_key": "sde", "buildNumber": 3100000}\n')
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data))})
        rng = request.headers.get("range")
        if rng and ranges:
            a, b = (int(x) for x in rng.split("=")[1].split("-"))
            if seen is not None:
                seen.append(b - a + 1)
            return httpx.Response(206, content=data[a:b + 1])
        return httpx.Response(200, content=data)

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(httpx, "AsyncClient", factory)


@pytest.mark.parametrize("ranges", [True, False])
def test_reads_one_file_from_the_zip(monkeypatch, tmp_path, ranges):
    from app.config import get_settings
    from app.services import jump
    data, seen = _zip(), []
    _client(monkeypatch, data, ranges, seen)
    monkeypatch.setattr(get_settings(), "config_dir", tmp_path, raising=False)
    raw = asyncio.run(jump.fetch_zip_member("https://example.test/sde.zip", "mapSolarSystems.jsonl"))
    assert jump.parse_schematic(raw.decode()) == {30000142: (1.5e17, -2.0e17), 30000144: (1.6e17, -2.1e17)}
    if ranges:
        assert sum(seen) < len(data)                   # never the whole zip
    assert not list(tmp_path.glob("*.zip"))            # the fallback cleans up


def test_import_sets_positions_and_map_offers_both_layouts(db, monkeypatch):
    from app.models import MapSystem
    from app.services import jump
    for sid, name in ((30000142, "Jita"), (30000144, "Perimeter")):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1,
                         region_name="The Forge", security=0.9, x=0.0, y=0.0, z=0.0))
    db.commit()
    _client(monkeypatch, _zip())
    assert asyncio.run(jump.import_schematic()) == 2
    db.expire_all()
    assert db.get(MapSystem, 30000142).sx == 1.5e17
    assert jump.schematic_status(db)["state"] == "done"
