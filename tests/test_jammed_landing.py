"""A destination that can't be jumped into: land where the fewest gates are left, and when the
freighter is already that close by gate (two jammed systems side by side), just take the gates."""
import pytest

from app.models import MapGate, MapSystem
from app.services import jump
from tests.test_jump import _profile

LY = 9.4607e15


@pytest.fixture()
def map_(db):
    """HOME . . . L (2 gates from J) ... NEAR (closest to K in LY, 6 gates round)
    J and K are jammed, J - X - K by gate (X jammed too)."""
    for sid, name, x, y in ((1, "HOME", 0, 0), (2, "L", 5, 0), (3, "J", 6, 0), (4, "X", 6.3, 0), (5, "K", 6.6, 0),
                            (6, "NEAR", 6.6, 0.8), (7, "G1", 5.5, 1), (8, "G2", 5.8, 1.5), (9, "G3", 6.2, 2), (10, "G4", 6.6, 2)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1, region_name="Fountain",
                         security=-0.3, x=x * LY, y=y * LY, z=0.0))
    for a, b in ((2, 7), (7, 3), (3, 4), (4, 5), (6, 10), (10, 9), (9, 8), (8, 7)):
        db.add(MapGate(from_id=a, to_id=b))
        db.add(MapGate(from_id=b, to_id=a))
    db.commit()
    jump._GRAPHS.clear()
    jump._ADJ.clear()
    for sid in (3, 4, 5):
        jump.set_jammed(db, sid, "jammer")
    db.commit()
    yield db
    jump._ADJ.clear()
    jump._GRAPHS.clear()


def test_land_fewest_gates_away_not_nearest_in_ly(map_):
    r = jump.plan_route(map_, 1, 5, _profile())                 # HOME -> K (jammed)
    assert not r.error and r.landing.name == "G1" and r.gate_jumps == 3  # G1-J-X-K, not NEAR (closest in LY, 6 gates round)


def test_a_pickup_or_drop_in_a_jammed_or_incursion_system_is_refused_everywhere(center):  # noqa: F811
    """One rule for the bot, Quote & Simulate and bulk: nobody lands next door and gates in."""
    from app.services import jump
    from app.services.hauling_v2 import discord_quotes, quoting
    db, _ = center
    jump.set_jammed(db, 2, "incursion")                          # A
    db.commit()
    with pytest.raises(quoting.Blocked, match="No pickups or drops in A right now"):
        quoting.courier(db, "A", "C-N4OD", 200_000)
    with pytest.raises(quoting.Blocked):
        quoting.courier(db, "C-N4OD", "A", 200_000)
    with pytest.raises(quoting.Blocked):
        quoting.bulk(db, [("A", 500_000)], "C-N4OD")
    assert discord_quotes.jammed_end(db, "B", "A") == ("A", "cyno jammer: incursion")
    quote, _plan = quoting.courier(db, "A", "C-N4OD", 200_000, live=False)   # the ledger prices what was flown
    assert quote.price > 0
    jump.set_jammed(db, 2, None)
    db.commit()


def test_same_pickup_and_drop_is_refused(center):  # noqa: F811
    from app.services.hauling_v2 import quoting
    from app.services.hauling_v2.planner import PlanError
    db, _ = center
    with pytest.raises(PlanError, match="both A"):
        quoting.courier(db, "A", "A", 200_000)


from tests.test_hauling_v2_center import center  # noqa: E402,F401 (fixture)
