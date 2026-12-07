"""Jump fatigue, and the test Nomad the v2 planner tests use."""
import pytest

from app.services.bulk_plan import jump_fatigue

HULL = 354_203.7 / 1.29 ** 3          # a Nomad: 3 ORE expanders = 354,203.7 m3


def nomad(name, cid=1):
    from app.services.jump import BONUS_DEFAULTS, Profile
    p = Profile(cid, name, ship_name="Nomad", hull_cargo=HULL, hull_fuel=1000, range_ly=10,
                fuel_per_ly=1000, ore=3, bonus=dict(BONUS_DEFAULTS))
    p.fuel_type = 16274
    return p


def test_jump_fatigue_follows_ccp_rules():
    cd, fat = jump_fatigue(0, 7.0)               # JF: 7 LY counts as 0.7
    assert (cd, fat) == (pytest.approx(1.7), pytest.approx(17.0))
    cd2, fat2 = jump_fatigue(fat - cd, 7.0)      # jump again as soon as the cooldown ends
    assert cd2 == pytest.approx(1.7) and fat2 == pytest.approx(max(17.0, (17 - 1.7) * 1.7))
    assert jump_fatigue(299, 10)[1] == 300 and jump_fatigue(1000, 10)[0] == 30

