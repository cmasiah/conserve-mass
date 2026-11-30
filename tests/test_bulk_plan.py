"""Jump-freighter fits and jump fatigue (shared by the haul planner)."""
import pytest

from app.services.bulk_plan import fits, jump_fatigue, smallest_fit

HULL = 354_203.7 / 1.29 ** 3          # a Nomad: 3 ORE expanders = 354,203.7 m3


def nomad(name, cid=1):
    from app.services.jump import BONUS_DEFAULTS, Profile
    p = Profile(cid, name, ship_name="Nomad", hull_cargo=HULL, hull_fuel=1000, range_ly=10,
                fuel_per_ly=1000, ore=3, bonus=dict(BONUS_DEFAULTS))
    p.fuel_type = 16274
    return p


def test_fits_match_the_game_and_the_cheapest_split():
    f = fits(nomad("A"))
    assert f[3].cap == pytest.approx(354_203.7 - 3 * 3500, abs=1)    # 343,703.7
    assert f[0].cap == pytest.approx(HULL) and f[0].label == "3 economizers"
    assert f[1].label == "1 ORE expander + 2 economizers"
    assert f[0].per_ly < f[1].per_ly < f[3].per_ly
    assert smallest_fit(nomad("A"), 150_000).ore == 0 and smallest_fit(nomad("A"), 200_000).ore == 1
    assert smallest_fit(nomad("A"), 300_000).ore == 3


def test_jump_fatigue_follows_ccp_rules():
    cd, fat = jump_fatigue(0, 7.0)               # JF: 7 LY counts as 0.7
    assert (cd, fat) == (pytest.approx(1.7), pytest.approx(17.0))
    cd2, fat2 = jump_fatigue(fat - cd, 7.0)      # jump again as soon as the cooldown ends
    assert cd2 == pytest.approx(1.7) and fat2 == pytest.approx(max(17.0, (17 - 1.7) * 1.7))
    assert jump_fatigue(299, 10)[1] == 300 and jump_fatigue(1000, 10)[0] == 30
