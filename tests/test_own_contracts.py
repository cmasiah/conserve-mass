"""Contract news between your own linked characters stays out of Discord; reminders don't."""
from app.models import Notification
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import CHARS, seeded  # noqa: F401 (fixtures)

STRANGER = 2119999999


def _q(db, **kw):
    from app.services.notifier import enqueue
    return enqueue(db, title="t", **kw)


def test_own_characters_news_is_skipped_but_reminders_and_strangers_come(seeded):
    me = CHARS[0]
    assert not _q(seeded, ref="a1", kind="char_accepted", author_id=me)        # your alt took the corp courier
    assert not _q(seeded, ref="a2", kind="inbox_contract", subject_id=me)      # your alt sent an exchange
    assert not _q(seeded, ref="a3", kind="new_contract", subject_id=me)
    assert _q(seeded, ref="b1", kind="char_accepted", author_id=STRANGER)      # someone else: still news
    assert _q(seeded, ref="b2", kind="expiring", subject_id=me)                # a reminder: still comes
    assert _q(seeded, ref="b3", kind="status_failed", subject_id=me)           # a problem: still comes
    seeded.commit()
    assert sorted(n.ref for n in seeded.query(Notification)) == ["b1", "b2", "b3"]


def test_a_contract_accepted_for_your_own_corporation_is_your_own_action(seeded):
    """A contract accepted on behalf of a corporation names the corporation as the one who
    accepted, not the character. Your home corporation (or one the app syncs) taking a
    contract your character put up is you on both sides: no DM. Another corporation is news."""
    from app.models import Corporation
    seeded.add_all([Corporation(corporation_id=98777001, name="Home Corp", is_home=True),
                    Corporation(corporation_id=98777002, name="Synced Corp", is_tracked=True),
                    Corporation(corporation_id=98777003, name="Only Named")])           # known, but not yours
    seeded.flush()
    assert not _q(seeded, ref="d1", kind="char_accepted", author_id=98777001)
    assert not _q(seeded, ref="d2", kind="char_accepted", author_id=98777002)
    assert _q(seeded, ref="d3", kind="char_accepted", author_id=98777003)
    assert _q(seeded, ref="d4", kind="char_accepted", author_id=98777999)              # a stranger's corporation


def test_the_switch_turns_it_off(seeded):
    from app.services import prefs
    prefs.save(seeded, {})                       # page saved with the switch off (and every alert off)
    prefs._set(seeded, "char_accepted", "1"); seeded.commit(); prefs.invalidate()
    assert not prefs.skip_own(seeded)
    assert _q(seeded, ref="c1", kind="char_accepted", author_id=CHARS[0])
    prefs.save(seeded, {"skip_own": "1", "kind_char_accepted": "1"})
    assert prefs.skip_own(seeded)


def test_settings_page_shows_the_switch_on_by_default(client, seeded):
    html = client.get("/settings/notifications").text
    assert 'name="skip_own" value="1" checked' in html
