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
