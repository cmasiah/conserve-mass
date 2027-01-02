"""Who gets which job when slots are busy now and the job starts later."""
from types import SimpleNamespace as NS

from app.services import mfg_slots
from tests.test_characters import client, seeded  # noqa: F401
from tests.test_manufacturing import _as_logged_in_pilot  # noqa: F401

H = 3600.0


def _plan(monkeypatch, db, people, steps, ready=None, reserve=True):
    """people: {name: (slots free now, [hours until a busy one is free])}; steps: [(type, depth, [hours per job], {made input: 1})]."""
    def crew(_db, _out, _all):
        return [mfg_slots.Builder(NS(character_id=i, name=n), {}, {}, {"manufacturing": free}, {"manufacturing": len(busy)},
                                  {"manufacturing": 1.0, "reaction": 1.0}, home=True, capacity={"manufacturing": free + len(busy)},
                                  frees={"manufacturing": [h * H for h in busy]}) for i, (n, (free, busy)) in enumerate(people.items(), 1)], []
    monkeypatch.setattr(mfg_slots, "builders", crew)
    monkeypatch.setattr(mfg_slots.calc, "job_time", lambda _t, hours, *_a: hours * H)
    monkeypatch.setattr(mfg_slots, "_multiplier", lambda *_a: 1.0)
    st = [NS(type_id=t, depth=d, jobs=jobs, te=0, facility=None, materials=mats, units_needed=len(jobs),
             recipe=NS(blueprint_type_id=t + 1000, activity="manufacturing", time=1, materials=mats)) for t, d, jobs, mats in steps]
    sp = mfg_slots.plan_slots(db, NS(steps=st), {}, reserve=reserve, ready=ready)
    assert not sp.unassigned
    return sp, {b.character.name: sorted((j["type_id"], round(j["start"] / H, 2)) for j in b.jobs) for b in sp.builders}


def test_hulls_of_one_kind_stay_with_whoever_has_room_for_them(seeded, monkeypatch):  # noqa: F811
    """Ann: 10 slots, 3 busy past the start. Bea: 10 slots, 1 busy. 13 hulls start together in
    3.7 hours. Ann has room for 6: the five biggest and ONE of the three next ones, while Bea
    could take all three at the same time. They stay together."""
    steps = [(1, 0, [129] * 5, {}), (2, 0, [120] * 3, {}), (3, 0, [116] * 5, {})]
    sp, got = _plan(monkeypatch, seeded, {"Ann": (7, [12.4] * 3), "Bea": (9, [7.6])}, steps,
                    {t: [3.7 * H] * n for t, n in ((1, 5), (2, 3), (3, 5))})
    assert [t for t, _s in got["Ann"]] == [1] * 5 and [t for t, _s in got["Bea"]] == [2] * 3 + [3] * 5
    assert {s for rows in got.values() for _t, s in rows} == {3.7}         # nobody waits for it
    assert round(sp.total_seconds / H, 1) == 132.7


def test_a_slot_busy_now_is_used_once_its_job_is_done(seeded, monkeypatch):  # noqa: F811
    """Every slot is busy now and free again before the hulls can start: all of them count."""
    _sp, got = _plan(monkeypatch, seeded, {"Ann": (0, [1, 2, 3, 30])}, [(1, 0, [100] * 3, {})], {1: [5 * H] * 3})
    assert got["Ann"] == [(1, 5.0)] * 3


def test_a_job_for_later_leaves_the_slot_free_now_to_one_that_can_start_now(seeded, monkeypatch):  # noqa: F811
    """Two slots: one free now, one in 50 hours. The part that waits 60 hours takes the second
    one, so the job that needs nothing from it starts now and not after it."""
    sp, got = _plan(monkeypatch, seeded, {"Ann": (1, [50])}, [(1, 1, [10], {}), (2, 0, [40], {})], {1: [60 * H]}, reserve=False)
    assert got["Ann"] == [(1, 60.0), (2, 0.0)] and sp.total_seconds == 70 * H


def test_a_builders_hover_says_what_is_busy_and_until_when(client, seeded, monkeypatch):  # noqa: F811
    from datetime import timedelta

    from app.db import utcnow
    from app.models import Character, IndustryJob
    from app.services import mfg
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _naglfar_x2, _skills
    _naglfar_x2(client, seeded, monkeypatch)
    me, now = CHARS[0], utcnow()
    seeded.get(Character, me).track_slots = True
    _skills(seeded, me, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 5, "Reactions": 5, "Capital Ship Construction": 3})
    for i, h in enumerate((5, 12.5)):
        seeded.add(IndustryJob(job_id=70 + i, owner_type="character", owner_id=me, installer_id=me, activity_id=1, blueprint_id=i, blueprint_type_id=777,
                               product_type_id=778, runs=1, status="active", start_date=now, end_date=now + timedelta(hours=h)))
    seeded.commit()
    mfg.clear_caches()
    page = client.get("/industry/build/build").text
    row = page.split("Building now")[1][:80].replace("&#34;", '"')
    assert '"2 slots"' in row and "free in 12h" in row
