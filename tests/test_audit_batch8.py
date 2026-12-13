"""Audit batch 8 (wallet, planets, characters, the contract poller)."""
import asyncio
from datetime import timedelta

from sqlalchemy import func, select

from tests.test_blueprints_esi import NOW, _add_char, fake  # noqa: F401 (fixture)

CORP = 98000001
SCOPE_CONTRACTS = "esi-contracts.read_corporation_contracts.v1"


# ------------------------------------------------------------------ W1: a transfer keeps both sides

def test_both_sides_of_a_transfer_between_your_wallets_are_kept(db):
    from app.models import WalletJournal
    from app.services import market
    line = {"id": 777, "date": "2026-12-01T10:00:00Z", "ref_type": "player_donation", "amount": -5e8, "balance": 1e9}
    assert market.store_journal(db, "character", 1, [line]) == 1
    assert market.store_journal(db, "corporation", CORP, [{**line, "amount": 5e8, "balance": 3e9}], 1) == 1
    assert market.store_journal(db, "corporation", CORP, [{**line, "amount": -2e8}], 2) == 1      # another division
    assert market.store_journal(db, "character", 1, [line]) == 0                                     # the same line again: no
    db.commit()
    assert db.scalar(select(func.count()).select_from(WalletJournal).where(WalletJournal.id == 777)) == 3
    assert db.scalar(select(func.sum(WalletJournal.amount)).where(WalletJournal.id == 777, WalletJournal.division < 2)) == 0


def test_the_journal_migration_keeps_lines_both_ways(tmp_path):
    import sqlite3

    from tests.test_migrations import alembic
    alembic(tmp_path, "upgrade", "0054_quote_who_and_route")
    db = sqlite3.connect(tmp_path / "conserve-mass.db")
    db.execute("INSERT INTO wallet_journal (id, owner_type, owner_id, division, date, ref_type, amount, context_id_type, "
               "description) VALUES (5, 'character', 1, 0, '2026-12-01 10:00:00', 'bounty_prizes', 10, '', '')")
    db.commit()
    db.close()
    alembic(tmp_path, "upgrade", "head")
    db = sqlite3.connect(tmp_path / "conserve-mass.db")
    db.execute("INSERT INTO wallet_journal (id, owner_type, owner_id, division, date, ref_type, amount, context_id_type, "
               "description) VALUES (5, 'corporation', 2, 1, '2026-12-01 10:00:00', 'player_donation', 10, '', '')")
    db.commit()
    assert db.execute("SELECT count(*) FROM wallet_journal").fetchone()[0] == 2
    idx = {r[1] for r in db.execute("PRAGMA index_list(wallet_journal)")}
    assert {"ix_wallet_journal_owner_id", "ix_wallet_journal_date", "ix_wallet_journal_ref_type"} <= idx
    db.close()
    alembic(tmp_path, "downgrade", "0054_quote_who_and_route")
    db = sqlite3.connect(tmp_path / "conserve-mass.db")
    assert db.execute("SELECT count(*) FROM wallet_journal").fetchone()[0] == 1          # one line per id, as it was
    db.close()


# ------------------------------------------------------------------ W2: contract polling never stops without a word

def _corp(db, poller=None):
    from app.models import Corporation
    corp = db.get(Corporation, CORP)
    corp.is_home, corp.sync_character_id = True, poller
    db.commit()
    return corp


def test_removing_the_poller_hands_contracts_to_another_character(db):
    from app.models import Corporation
    from app.services import characters
    _add_char(db, 11, "Poller", SCOPE_CONTRACTS)
    _add_char(db, 12, "Alt Without Scope", "esi-skills.read_skills.v1")
    _add_char(db, 13, "Backup", SCOPE_CONTRACTS)
    db.commit()
    _corp(db, 11)
    characters.remove(db, db.get(__import__("app.models", fromlist=["Character"]).Character, 11))
    db.commit()
    db.expire_all()
    assert db.get(Corporation, CORP).sync_character_id == 13


def test_contract_sync_picks_a_new_poller_or_says_why_it_cannot(db, monkeypatch):
    from app.esi import client as esi
    from app.models import Corporation, EsiToken, SyncState
    from app.services import contract_sync
    _add_char(db, 11, "Poller", SCOPE_CONTRACTS)
    db.commit()
    _corp(db, None)
    asked = []

    async def token(_db, cid):
        asked.append(cid)
        raise esi.NoValidToken("stop here")
    monkeypatch.setattr(esi, "access_token", token)
    asyncio.run(contract_sync.sync_corporation_contracts())
    db.expire_all()
    assert db.get(Corporation, CORP).sync_character_id == 11 and asked == [11]       # picked, then used
    db.get(EsiToken, 11).is_valid = False                                            # its login is revoked
    db.commit()
    asked.clear()
    asyncio.run(contract_sync.sync_corporation_contracts())
    db.expire_all()
    state = db.get(SyncState, f"corp_contracts:{CORP}")
    assert asked == [] and "No character" in (state.last_error or "")                # shown, not silent


# ------------------------------------------------------------------ W3: planets are read again after a failed detail

def test_a_failed_planet_read_makes_the_next_sync_try_again(db, monkeypatch):
    from app.esi import client as esi
    from app.models import PiColony, SyncState
    from app.services import market, pi, prices
    _add_char(db, 11, "Planeteer", "esi-planets.manage_planets.v1")
    db.commit()

    async def token(_db, _cid):
        return "tok"

    async def listing(db, key, path, **_k):
        state = db.get(SyncState, key) or SyncState(key=key)
        db.add(state)
        state.etag, state.expires_at = "E1", NOW + timedelta(minutes=10)
        return esi.EsiResult(data=[{"planet_id": 40_000_001, "solar_system_id": 30_000_001, "planet_type": "barren"}],
                             not_modified=False, expires_at=state.expires_at)
    detail = {"fail": True}

    async def get(path, **_k):
        if detail["fail"]:
            raise esi.EsiError(502, "bad gateway")
        return {"pins": []}

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(market, "_tokens_with", lambda db, scope: [db.get(__import__("app.models", fromlist=["EsiToken"]).EsiToken, 11)])
    monkeypatch.setattr(esi, "access_token", token)
    monkeypatch.setattr(esi, "get_cached_paged", listing)
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(pi, "resolve_schematics", nothing)
    monkeypatch.setattr(prices, "ensure", nothing)
    asyncio.run(market.sync_planets())
    db.expire_all()
    assert db.get(SyncState, "planets:11").etag is None                              # not "nothing changed"
    detail["fail"] = False
    asyncio.run(market.sync_planets())
    db.expire_all()
    assert db.get(SyncState, "planets:11").etag == "E1"
    assert db.scalar(select(func.count()).select_from(PiColony)) == 1


# ------------------------------------------------------------------ W4: a full page of trades is read further back

def test_a_full_page_of_transactions_reads_further_back(db, monkeypatch):
    from app.esi import client as esi
    from app.models import WalletTransaction
    from app.services import market
    monkeypatch.setattr(market, "TX_PAGE", 3)

    def tx(i):
        return {"transaction_id": i, "date": "2026-12-01T10:00:00Z", "type_id": 34, "quantity": 1, "unit_price": 5.0,
                "is_buy": False}
    older = {9: [tx(8), tx(7), tx(6)], 6: [tx(5), tx(4)]}
    asked = []

    async def get(path, token=None, params=None):
        asked.append(params["from_id"])
        return older.get(params["from_id"] + 1, [])
    monkeypatch.setattr(esi, "get", get)
    first = [tx(11), tx(10), tx(9)]
    market.store_transactions(db, "character", 1, first)
    added = asyncio.run(market._older_transactions(db, "character", 1, 0, first, "/x", "tok"))
    db.commit()
    assert added == 5 and asked == [8, 5]
    assert db.scalar(select(func.count()).select_from(WalletTransaction)) == 8


# ------------------------------------------------------------------ W5: nobody removes someone else's main

def test_nobody_removes_another_accounts_main(db):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.main import app
    from app.models import Account, Character
    from app.web.templating import csrf_token
    db.add(Character(character_id=21, name="My Main", account_id="mine"))
    db.add(Character(character_id=31, name="Their Main", account_id="theirs"))
    db.add_all([Account(id="mine", main_character_id=21), Account(id="theirs", main_character_id=31)])
    db.commit()
    seen = {}

    async def login(request: Request):
        request.session["user"] = {"character_id": 21, "name": "My Main", "account_id": "mine"}
        seen["csrf"] = csrf_token(request)
        return {}
    app.add_api_route("/__test/b8-login", login)
    try:
        c = TestClient(app)
        c.get("/__test/b8-login")
        c.post("/characters/31/delete", data={"csrf": seen["csrf"]})
        db.expire_all()
        assert db.get(Character, 31) is not None
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/b8-login"]
