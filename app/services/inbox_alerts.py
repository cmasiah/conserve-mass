"""The "new contract in your Contracts inbox" DM, with what is actually in the contract.

Contracts are noticed while they're stored (no item list yet), so the alert is parked here and
sent once the sync has read the items: who it's from, what's offered or wanted, the price or
reward, what the goods are worth, volume and expiry. Long lists stop at MAX_LINES with "more…".
"""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.models import Contract, ContractItem
from app.services import prices
from app.services.jump import _get_json, _set_json
from app.services.notifier import enqueue
from app.utils import fmt_delta, fmt_isk, fmt_m3

log = logging.getLogger(__name__)
PENDING_KEY = "inbox:pending"
MAX_LINES = 12         # lines (one per item type) listed per offer before "more…"
MAX_CONTRACTS = 4      # contracts described per message before "+N more"
FETCH_PER_RUN = 20


def remember(db, contract_id: int) -> None:
    ids = _get_json(db, PENDING_KEY, [])
    if contract_id not in ids:
        _set_json(db, PENDING_KEY, ids + [contract_id])


def _units(n: int) -> str:
    return f"{n:,}"


def _grouped(items: list[ContractItem]) -> list[tuple[int, bool, int]]:
    """(type, copy?, units): ESI lists each blueprint as its own item, so 8 copies of one
    blueprint are 8 rows. Here they are one line, "8×"."""
    n: dict[tuple[int, bool], int] = {}
    for i in items:
        n[(i.type_id, bool(i.is_bpc))] = n.get((i.type_id, bool(i.is_bpc)), 0) + i.quantity
    return [(t, bpc, q) for (t, bpc), q in n.items()]


def _item_lines(label: str, items: list[ContractItem], names: dict[int, str],
                worth: dict[int, float], fill=None) -> list[str]:
    """DM lines for what a contract offers or wants: "• **8×** Name", the count first and bold.
    Orchard blueprints go under a label per category, in the order you fill them in game
    (hulls, capital components, FTLs, ...); anything else is listed biggest value first."""
    rows = _grouped(items)
    name = lambda t, bpc: names.get(t, f"Type {t}") + (" (copy)" if bpc else "")   # noqa: E731
    known = fill is not None and any(t in fill.cat for t, _b, _q in rows)
    if known:
        rows.sort(key=lambda r: fill.key(r[0], name(r[0], r[1])))
    else:
        rows.sort(key=lambda r: -(worth.get(r[0], 0) * r[2]))
    out, cur = [], None
    for t, bpc, q in rows[:MAX_LINES]:
        head = f"{label} · {fill.label(t)}" if known else label
        if head != cur:
            out.append(f"**{head}:**")
            cur = head
        out.append(f"• **{_units(q)}×** {name(t, bpc)}")
    if len(rows) > MAX_LINES:
        out.append(f"… and {len(rows) - MAX_LINES} more")
    return out


def describe(c: Contract, names: dict[int, str], worth: dict[int, float], fill=None) -> str:
    out = [f"**From:** {c.from_name}"]
    if c.title:
        out.append(f"**Note:** {c.title}")
    offered = [i for i in c.items if i.is_included]
    wanted = [i for i in c.items if not i.is_included]
    for label, rows in (("Offers", offered), ("Wants", wanted)):
        if rows:
            out += _item_lines(label, rows, names, worth, fill)
    if c.items:
        units = sum(i.quantity for i in offered)
        kinds = len({i.type_id for i in offered})
        bits = [f"{kinds} item type{'s' if kinds != 1 else ''}"] if offered else []
        if offered and units != kinds:
            bits.append(f"{_units(units)} units")
        if c.volume_m3:
            bits.append(fmt_m3(c.volume_m3))
        val = sum(worth.get(i.type_id, 0) * i.quantity for i in offered if not i.is_bpc)
        if val:
            bits.append(f"≈ {fmt_isk(val)} ISK at Jita sell")
        if bits:
            out.append("**Contents:** " + " · ".join(bits))
    elif c.volume_m3:
        out.append(f"**Volume:** {fmt_m3(c.volume_m3)}")
    money = []
    if c.price_isk:
        money.append(f"**You pay:** {fmt_isk(c.price_isk)} ISK")
    if c.reward_isk:
        money.append(f"**You receive:** {fmt_isk(c.reward_isk)} ISK")
    out.append(" · ".join(money) if money else "**Price:** free (0 ISK)")
    if c.status == "outstanding" and c.date_expired:
        out.append(f"**Expires:** {fmt_delta(c.date_expired)}")
    return "\n".join(out)


async def flush(corp_id: int, token: str) -> None:
    """Read the items of parked inbox contracts, then send one DM per sender."""
    with session_scope() as db:
        ids = _get_json(db, PENDING_KEY, [])
        have = {i for i in db.scalars(select(ContractItem.contract_id).distinct())}
        todo = [i for i in ids if i not in have][:FETCH_PER_RUN]
    if not ids:
        return
    ready = set(ids) - (set(ids) - have - set(todo))     # read already, or read this run
    deferred = [i for i in ids if i not in ready]
    fetched: dict[int, list[dict]] = {}
    for cid in todo:
        try:
            fetched[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items",
                                         token=token) or []
        except esi.EsiError as e:       # gone or hidden: describe it without items
            log.info("Items for inbox contract %s unavailable: %s", cid, e)
            fetched[cid] = []
    type_ids = {r["type_id"] for rows in fetched.values() for r in rows}
    if type_ids:
        try:
            await prices.ensure(type_ids)
            with session_scope() as db:
                await resolver.resolve_names(db, type_ids)
                db.commit()
        except Exception as e:  # noqa: BLE001 — names and prices are extras
            log.info("Inbox contract names/prices unavailable: %s", e)
    with session_scope() as db:
        from app.services.bulk import store_items
        for cid, rows in fetched.items():
            store_items(db, cid, rows)
        db.flush()
        contracts = [c for c in db.scalars(select(Contract).where(Contract.contract_id.in_(ready)))
                     if c.status == "outstanding"
                     and (c.date_expired is None or c.date_expired > utcnow())
                     and not (c.customer and c.customer.silenced)]
        all_types = {i.type_id for c in contracts for i in c.items}
        from app.services.assets import type_names
        names = type_names(db, all_types) if all_types else {}
        worth = prices.jita_sell(db, all_types) if all_types else {}
        try:
            from app.services.orchard import ItemOrder
            fill = ItemOrder(db) if all_types else None
        except Exception:  # noqa: BLE001 — the fill order is a nicety; value order still works
            log.debug("No Orchard fill order for the inbox alert", exc_info=True)
            fill = None
        by_issuer: dict[int, list[Contract]] = {}
        for c in sorted(contracts, key=lambda c: c.date_issued):
            by_issuer.setdefault(c.issuer_id, []).append(c)
        base = get_settings().base_url
        for issuer, group in by_issuer.items():
            shown = group[:MAX_CONTRACTS]
            body = "\n\n".join(describe(c, names, worth, fill) for c in shown)
            if len(group) > len(shown):
                body += f"\n\n…and {len(group) - len(shown)} more from them."
            who = group[0].from_name
            n = len(group)
            enqueue(db, ref=f"inbox:{issuer}:{group[0].contract_id}", kind="inbox_contract",
                    title=("📥 New contract in your Contracts inbox" if n == 1
                           else f"📥 {n} new contracts in your Contracts inbox"),
                    body=body + "\n\nNot from a requester on your bulk list: open Contracts › Inbox to take it in.",
                    url=f"{base}/contracts?view=inbox",
                    line=f"Inbox: {n} contract{'s' if n != 1 else ''} from {who}",
                    subject_id=issuer)
        _set_json(db, PENDING_KEY, deferred)      # the rest wait for the next sync
        db.commit()
