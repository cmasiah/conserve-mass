"""The haul tour search: pickups and drop-offs mixed into the fewest jumps."""
from app.services.haul_plan import Stop, _Item, _search_tour

AC2, RW, CN = 1, 2, 3
D = {(AC2, RW): 4, (AC2, CN): 5, (RW, CN): 4}


def dist(a, b):
    return 0 if a == b else D.get((a, b)) or D.get((b, a))


def stop(key, sysid, m3):
    return Stop(key, sysid, str(sysid), "p", 0.5, None, None, m3=m3)


def test_mixed_drops_chain_into_one_tour():
    items = [_Item(stop(1, AC2, 307_944), AC2, RW, 307_944),
             _Item(stop(2, AC2, 374_908), AC2, RW, 374_908),
             _Item(stop(3, CN, 61_819), CN, RW, 61_819),
             _Item(stop(4, RW, 1_770_000), RW, CN, 1_770_000)]
    cost, visits = _search_tour(items, AC2, 1_050_000, dist, AC2)
    path = [v[0] for v in visits]
    # AC2 → R3W → C-N → R3W → C-N, then home to AC2: five legs of travel
    assert path == [AC2, RW, CN, RW, CN]
    assert round(cost) == 4 + 4 + 4 + 4 + 5
    loaded = [(path[k], sum(m for _i, m in v[2])) for k, v in enumerate(visits)]
    assert loaded[0][1] == 682_852          # both AC2 pickups at once
    assert sum(m for v in visits for _i, m in v[2]) == sum(i.m3 for i in items)


def test_single_drop_round_trip():
    items = [_Item(stop(1, RW, 500_000), RW, CN, 500_000)]
    cost, visits = _search_tour(items, CN, 1_000_000, dist, CN)
    assert [v[0] for v in visits] == [CN, RW, CN]
    assert round(cost) == 8
