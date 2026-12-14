"""Your own contracts (characters' and the corp's): accepted, and expiring unaccepted."""
from datetime import timedelta

from sqlalchemy import select

from app.db import utcnow
from app.models import EntityName, Notification
from app.services import char_contracts


def _row(cid, status, expires_in_h=72, **kw):
    now = utcnow()
    return dict(contract_id=cid, type="item_exchange", status=status, issuer_id=2112000001, assignee_id=2112000099,
                price=250_000_000, title="Nomad hull", date_issued=(now - timedelta(days=5)).isoformat(),
                date_expired=(now + timedelta(hours=expires_in_h)).isoformat(), **kw)


def test_accepted_and_expiring_contracts_each_send_one_dm(db):
    db.add(EntityName(entity_id=2112000099, name="Corp Mate", category="character"))
    db.commit()
    owners = {2112000001: "Aldois"}
    # first look: remember, don't alert about what was already done
    assert char_contracts.evaluate(db, [_row(1, "finished"), _row(2, "outstanding")], owners) == 0
    # contract 2 accepted; contract 3 is new and expires in 20h (inside the 24h window)
    rows = [_row(1, "finished"), _row(2, "finished", acceptor_id=2112000099), _row(3, "outstanding", expires_in_h=20)]
    assert char_contracts.evaluate(db, rows, owners) == 2
    assert char_contracts.evaluate(db, rows, owners) == 0                # once each
    notes = {n.kind: n for n in db.scalars(select(Notification))}
    assert "Corp Mate" in notes["char_accepted"].body and "250" in notes["char_accepted"].body
    assert "to **Corp Mate**" in notes["char_expiring"].body and "up 5 days" in notes["char_expiring"].body


def test_the_accepted_dm_lists_the_items(db):
    db.add(EntityName(entity_id=2112000099, name="Corp Mate", category="character"))
    db.commit()
    owners = {2112000001: "Aldois"}
    char_contracts.evaluate(db, [_row(4, "outstanding")], owners)
    rows = [_row(4, "finished", acceptor_id=2112000099)]
    assert [r["contract_id"] for r in char_contracts.accepting(db, rows)] == [4]
    text = char_contracts.items_text(
        [{"type_id": 1, "quantity": 2, "is_included": True}, {"type_id": 2, "quantity": 5000, "is_included": False}],
        {1: "Nomad", 2: "Tritanium"})
    assert char_contracts.evaluate(db, rows, owners, items={4: text}) == 1
    body = db.scalars(select(Notification).where(Notification.kind == "char_accepted")).one().body
    assert "**Items:**\n• **2×** Nomad" in body and "**In return:**\n• **5,000×** Tritanium" in body


def test_like_items_are_one_line_and_the_list_stays_short():
    """ESI lists each blueprint copy on its own: five Providence copies are one line, "5×"."""
    from app.services.char_contracts import items_text
    rows = ([{"type_id": 1, "quantity": 1}] * 5 + [{"type_id": 2, "quantity": 1}] * 3
            + [{"type_id": t, "quantity": 1} for t in range(3, 9)])
    names = {1: "Providence Blueprint", 2: "Obelisk Blueprint", **{t: f"Thing {t}" for t in range(3, 9)}}
    lines = items_text(rows, names).split("\n")
    assert lines[:3] == ["**Items:**", "• **5×** Providence Blueprint", "• **3×** Obelisk Blueprint"]
    assert len(lines) == 7 and lines[-1] == "+3 more kinds (3 items)"
