"""Industry arithmetic against numbers read off the game."""
import pytest

from app.services.mfg_calc import (Facility, Recipe, Settings, breakpoints, exact_runs, job_fee,
                                   job_materials, job_quantity, job_time, material_modifier, plan,
                                   security_band, skill_multiplier, split_runs)

NPC = Facility(structure="NPC", band="high", me_rig="none", te_rig="none", rigged=False)


def test_me10_one_run_matches_the_game():
    # A ship blueprint at ME 10, one run, no structure: (base -> what the job takes)
    mod = material_modifier("manufacturing", 10, NPC)
    for base, want in [(20556, 18501), (3889, 3501), (2222, 2000), (278, 251), (56, 51), (6, 6)]:
        assert job_quantity(base, 1, mod) == want


def test_rounding_is_per_job_not_per_run():
    mod = material_modifier("manufacturing", 10, NPC)
    assert job_quantity(4, 10, mod) == 36 and job_quantity(5, 10, mod) == 45 and job_quantity(5, 1, mod) == 5
    # 1.1 per run: one run takes 2, ten runs take 11 - and ten one-run jobs take 20.
    assert job_quantity(11, 1, 0.1) == 2 and job_quantity(11, 10, 0.1) == 11
    assert job_materials({1: 11}, split_runs(10, 1), 0.1) == {1: 20}
    # Never less than one per run.
    assert job_quantity(1, 7, 0.5) == 7


def test_structure_and_rig_bonuses():
    sotiyo_null_t2 = Facility("Sotiyo", "null", "t2", "t2")
    assert material_modifier("manufacturing", 10, sotiyo_null_t2) == pytest.approx(0.9 * 0.99 * (1 - 0.0504))
    assert Facility("Sotiyo", "low", "t1", "t1").rig_me("manufacturing") == pytest.approx(0.038)
    assert Facility("Sotiyo", "high", "t2", "t2").rig_me("manufacturing") == pytest.approx(0.024)
    tatara_null_t2 = Facility("Tatara", "null", "t2", "t2")
    assert material_modifier("reaction", 10, tatara_null_t2) == pytest.approx(1 - 0.0264)   # no ME on reactions
    assert material_modifier("manufacturing", 10, Facility("Sotiyo", "null", "t2", "t2", rigged=False)) \
        == pytest.approx(0.9 * 0.99)                                                        # rig doesn't cover it
    assert security_band(0.46) == "high" and security_band(0.3) == "low" and security_band(-0.4) == "null"
    assert security_band(0.5, 31000005) == "null"


def test_job_fee():
    fac = Facility("Sotiyo", "null", tax=2.5, cost_index=0.05)
    f = job_fee(1_000_000_000, fac)
    # EIV * (index * (1 - 5%) + tax + 4% SCC)
    assert f.total == pytest.approx(1e9 * (0.05 * 0.95 + 0.025 + 0.04))
    assert (f.gross, f.structure_bonus, f.facility_tax, f.scc) == pytest.approx((5e7, 2.5e6, 2.5e7, 4e7))


def test_time_and_skills():
    fac = Facility("Sotiyo", "null", "t2", "t2")
    t = job_time(3600, 10, "manufacturing", 20, fac)
    assert t == pytest.approx(36000 * 0.8 * 0.7 * (1 - 0.24 * 2.1))
    assert skill_multiplier("manufacturing", {"Industry": 5, "Advanced Industry": 5}) == pytest.approx(0.8 * 0.85)
    assert skill_multiplier("reaction", {"Reactions": 5}) == pytest.approx(0.8)
    assert job_time(3600, 1, "reaction", 0, Facility("Tatara", "null", "t2", "t2")) == \
        pytest.approx(3600 * 0.75 * (1 - 0.24 * 1.1))


def test_breakpoint_finds_a_cheaper_run_count():
    # 1.05 per run after bonuses: 19 runs take 20 (19.95), 20 runs take exactly 21.
    mats = {34: 105}
    bp = breakpoints(mats, 19, None, 0.01, {34: 100.0})
    assert bp is not None and bp.better == 20 and bp.per_unit_better < bp.per_unit_now
    assert exact_runs(mats, 0.01) == 20
    assert breakpoints({34: 100}, 10, None, 0.01, {34: 1.0}) is None    # no rounding: nothing to gain


def _recipes():
    # Hull (2001) needs 10 parts (3001) per run + 100 minerals; parts need minerals.
    return {
        2001: Recipe(9001, "manufacturing", 1, {3001: 10, 34: 100}, 3600, 1, "ships"),
        3001: Recipe(9002, "manufacturing", 1, {34: 50, 4001: 2}, 600, 40, "components"),
        4001: Recipe(9003, "reaction", 200, {16634: 100}, 10800, 1, "composite"),
    }


def test_plan_adds_up_intermediates_and_splits_copies():
    fac = Facility("NPC", "high", "none", "none", rigged=False)
    p = plan([{"type_id": 2001, "units": 2, "me": 0, "te": 0},
              {"type_id": 2001, "units": 3, "me": 0, "te": 0}],
             _recipes(), {3001: Settings(me=10, te=20)}, lambda r: fac, {}, {})
    hulls = [s for s in p.steps if s.type_id == 2001]
    assert [h.runs for h in hulls] == [2, 3]
    parts = p.step_for(3001)
    assert parts.units_needed == 50 and parts.jobs == [40, 10]              # one 40-run copy + 10
    assert parts.materials[34] == job_quantity(50, 40, 0.9) + job_quantity(50, 10, 0.9)
    gel = p.step_for(4001)
    assert gel.runs == 1 and gel.excess == 200 - parts.materials[4001]
    assert p.buy[34] == 500 + parts.materials[34] and p.buy[16634] == 100
    assert 2001 in p.uses[3001]


def test_buying_an_intermediate_cuts_its_tree():
    fac = Facility("NPC", "high", "none", "none", rigged=False)
    p = plan([{"type_id": 2001, "units": 1}], _recipes(), {}, lambda r: fac, {}, {}, buy={3001})
    assert p.step_for(3001) is None and p.buy[3001] == 9 and 16634 not in p.buy   # ME 10 default


def test_breakpoint_ignores_runs_that_are_just_more_output():
    # 0.88 per run: 1 run takes 1, 2 runs take 2 (1.76), ... the extra run is nearly full price.
    assert breakpoints({34: 88}, 1, None, 0.01, {34: 1.0}) is None
