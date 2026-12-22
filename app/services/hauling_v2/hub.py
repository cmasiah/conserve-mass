"""The customer hub (Discord → Customers): one record per person. A customer is a customer
group: its characters, alt characters and alt corps, the Discord accounts and site sign-ins of
those characters, and every setting (price tier, discount, random raise, quote block) set once
on it. Also what isn't anyone's yet (the Unassigned inbox) and each customer's history."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    BulkJob,
    Character,
    Contract,
    Customer,
    HaulCustomerGroup,
    HaulDiscordUser,
    HaulWebCustomer,
)
from app.services.hauling_v2 import customers, records, setup
from app.db import utcnow
from app.services.customers import FINISHED

TIER_LABEL = {"cherry": "CDSY", "initiative": "Initiative", "outside": "Outside"}
INBOX_DAYS = 60          # contract senders without a customer: those seen this recently
INBOX_CAP = 40           # per kind; the rest are counted


def _corp_of(db: Session, character_id: int) -> int | None:
    cust = db.get(Customer, character_id)
    if cust is not None and cust.corporation_id:
        return cust.corporation_id
    web = db.get(HaulWebCustomer, character_id)
    if web is not None and web.corporation_id:
        return web.corporation_id
    return db.scalar(select(HaulDiscordUser.corporation_id).where(HaulDiscordUser.character_id == character_id).limit(1))


def auto_tier(db: Session, group: HaulCustomerGroup) -> str:
    """The tier this customer gets with none chosen: CDSY when any member is in a Cherry
    corporation, Initiative when any is in an alliance you serve, else Outside."""
    if customers._group_is_cherry(db, group):
        return "cherry"
    for m in group.members:
        corp = m.entity_id if m.kind == "corporation" else _corp_of(db, m.entity_id)
        if corp and customers.in_alliance(db, corp):
            return "initiative"
    return "outside"


def fold_discord(db: Session) -> int:
    """One record per person: a raise or block set on a logged-in Discord account is taken onto
    the customer its character belongs to (a new one when it has none). The account keeps a
    copy (see sync_accounts), so the block holds even if it later logs in as someone else.
    Accounts that never signed in to EVE keep theirs alone. Returns how many customers changed."""
    moved = 0
    for u in db.scalars(select(HaulDiscordUser).where(HaulDiscordUser.character_id.is_not(None))):
        lifted = not u.quotes_blocked and not (u.markup_max or 0) > 0
        group = customers.group_of(db, "character", u.character_id, u.corporation_id)
        if lifted:
            continue
        if group is None:
            group = customers.create_group(db)
            customers.link(db, group, "character", u.character_id, u.character_name, head=True)
        changed = False
        if u.quotes_blocked and not group.quotes_blocked:
            customers.set_group_block(db, group, True, u.block_message)
            changed = True
        if (u.markup_max or 0) > 0 and not (group.markup_max or 0) > 0:
            group.markup_min, group.markup_max = u.markup_min or 0.0, u.markup_max
            changed = True
        if changed:
            moved += 1
            sync_accounts(db, group)
    if moved:
        db.flush()
    return moved


def fold_cherry(db: Session) -> int:
    """Every Cherry member who has signed in, on the site or on Discord, gets a customer record
    of their own (customers.cherry_record), so none waits in Unassigned. Returns how many."""
    made = 0
    for w in db.scalars(select(HaulWebCustomer)):
        made += customers.cherry_record(db, w.character_id, w.character_name, w.corporation_id) is not None
    for u in db.scalars(select(HaulDiscordUser).where(HaulDiscordUser.character_id.is_not(None))):
        made += customers.cherry_record(db, u.character_id, u.character_name, u.corporation_id) is not None
    if made:
        db.flush()
    return made


def accounts_of(db: Session, group: HaulCustomerGroup) -> list[HaulDiscordUser]:
    """The Discord accounts logged in as one of this customer's characters (or from its corp)."""
    return [u for u in setup.discord_users(db) if u.character_id and
            customers.group_of(db, "character", u.character_id, u.corporation_id) is group]


def sync_accounts(db: Session, group: HaulCustomerGroup) -> None:
    """Give each of the customer's Discord accounts the customer's block and raise, so the
    customer is the one place they're set and an account can't shed them by switching character."""
    for u in accounts_of(db, group):
        u.quotes_blocked = bool(group.quotes_blocked)
        u.block_message = group.block_message if group.quotes_blocked else None
        u.markup_min, u.markup_max = group.markup_min or 0.0, group.markup_max or 0.0
    db.flush()


def _own_ids(db: Session) -> set[int]:
    return set(db.scalars(select(Character.character_id)))


def _members_index(groups: list[HaulCustomerGroup]) -> tuple[dict[int, HaulCustomerGroup], dict[int, HaulCustomerGroup]]:
    chars, corps = {}, {}
    for g in groups:
        for m in g.members:
            (corps if m.kind == "corporation" else chars)[m.entity_id] = g
    return chars, corps


def _owner(chars, corps, character_id: int | None, corp_id: int | None) -> HaulCustomerGroup | None:
    return chars.get(character_id) or corps.get(corp_id)


def overview(db: Session) -> dict:
    """Everything the hub's list and inbox show, in one pass over contracts and accounts."""
    groups = setup.groups(db)
    chars, corps = _members_index(groups)
    stats = {g.id: {"hauls": 0, "m3": 0.0, "paid": 0.0, "open": 0, "last": None} for g in groups}
    names = {g.id: {g.display_name} | {m.name for m in g.members if m.name} for g in groups}
    for cid, corp_name in db.execute(select(Customer.character_id, Customer.corporation_name)
                                     .where(Customer.character_id.in_(list(chars)))):
        if corp_name:
            names[chars[cid].id].add(corp_name)          # found by their character's corporation too
    accounts = {g.id: 0 for g in groups}
    alerts = {g.id: {"delivery": 0, "pickup": 0} for g in groups}      # accounts with each DM switched on
    seen_site = {g.id: None for g in groups}
    own = _own_ids(db)
    since = utcnow() - timedelta(days=INBOX_DAYS)
    senders: dict[int, dict] = {}
    for c in db.scalars(select(Contract).where(Contract.type == "courier")):
        g = _owner(chars, corps, c.issuer_id, c.issuer_corp_id)
        at = c.date_completed or c.date_issued
        if g is not None:
            s = stats[g.id]
            s["hauls"] += 1
            if c.status in FINISHED:                     # volume and pay count once it's hauled
                s["m3"] += c.volume_m3 or 0.0
                s["paid"] += c.reward_isk or 0.0
            s["open"] += c.status in ("outstanding", "in_progress")
            if at and (s["last"] is None or at > s["last"]):
                s["last"] = at
        elif c.issuer_id not in own and at and at >= since:
            row = senders.setdefault(c.issuer_id, {"id": c.issuer_id, "name": c.customer.name if c.customer else str(c.issuer_id),
                                                   "hauls": 0, "last": at})
            row["hauls"] += 1
            row["last"] = max(row["last"], at)
    for j in db.scalars(select(BulkJob)):              # bulk jobs: one haul each, by whoever sent it
        g = _owner(chars, corps, j.issuer_id, next((x.issuer_corp_id for x in j.contracts if x.issuer_corp_id), None))
        if g is None:
            continue
        s, at = stats[g.id], j.last_issued_at
        s["hauls"] += 1
        if j.status == "delivered" or (j.status == "closed" and (j.returns or any(x.status in FINISHED for x in j.contracts))):
            s["m3"] += j.m3 or 0.0
            s["paid"] += j.earned_isk or 0.0
        else:
            s["open"] += j.status in ("new", "accepted", "hauling")
        if at and (s["last"] is None or at > s["last"]):
            s["last"] = at
    for r in records.counted(db, set(stats)):               # hauls done by hand, counted for a customer
        s, at = stats[r["gid"]], r["at"]
        s["hauls"] += 1
        s["m3"] += r["m3"] or 0.0
        s["paid"] += r["paid"] or 0.0
        if at and (s["last"] is None or at > s["last"]):
            s["last"] = at
    site, discord_in, discord_out = [], [], []
    for w in db.scalars(select(HaulWebCustomer).order_by(HaulWebCustomer.last_seen.desc())):
        g = _owner(chars, corps, w.character_id, w.corporation_id)
        if g is None:
            if w.character_id not in own:
                site.append({"id": w.character_id, "name": w.character_name, "last": w.last_seen})
            senders.pop(w.character_id, None)
        else:
            names[g.id].add(w.character_name)
            if seen_site[g.id] is None or (w.last_seen and w.last_seen > seen_site[g.id]):
                seen_site[g.id] = w.last_seen
    for u in setup.discord_users(db):
        g = _owner(chars, corps, u.character_id, u.corporation_id) if u.character_id else None
        if g is not None:
            accounts[g.id] += 1
            alerts[g.id]["delivery"] += bool(u.delivery_alerts)
            alerts[g.id]["pickup"] += bool(u.pickup_alerts)
            names[g.id] |= {n for n in (u.discord_name, u.character_name) if n}
        elif u.character_id:
            if u.character_id not in own:
                discord_in.append(u)
            senders.pop(u.character_id, None)
        else:
            discord_out.append(u)
    rows = []
    for g in groups:
        s = stats[g.id]
        last = max((d for d in (s["last"], seen_site[g.id]) if d), default=None)
        rows.append({"g": g, "tier": g.tier or "", "auto": auto_tier(db, g) if not g.tier else g.tier,
                     "raise": customers.show_markup(g), "accounts": accounts[g.id], "alerts": alerts[g.id], **s, "last": last,
                     "search": " ".join(sorted(n for n in names[g.id] if n)).casefold()})
    sends = sorted(senders.values(), key=lambda r: r["last"], reverse=True)
    from app.services.hauling_v2 import alt_links
    inbox = {"alts": alt_links.pending(db), "site": site[:INBOX_CAP], "discord": discord_in[:INBOX_CAP],
             "senders": sends[:INBOX_CAP], "unlinked": discord_out[:INBOX_CAP],
             "more": max(0, len(site) - INBOX_CAP) + max(0, len(discord_in) - INBOX_CAP) + max(0, len(sends) - INBOX_CAP)}
    inbox["count"] = len(inbox["alts"]) + len(site) + len(discord_in) + len(sends)
    return {"rows": rows, "inbox": inbox}


def detail(db: Session, group: HaulCustomerGroup) -> dict:
    """One customer: who they are on every channel, their figures and their history."""
    chars = [m.entity_id for m in group.members if m.kind == "character"]
    corp_ids = [m.entity_id for m in group.members if m.kind == "corporation"]
    rows = records._jobs(db, chars) if chars else []
    for corp in corp_ids:
        rows += records._jobs(db, [], corp_id=corp)
    rows += records.counted(db, {group.id})                # hauls done by hand for them
    seen, jobs = set(), []
    for r in sorted(rows, key=lambda r: r["at"] or utcnow(), reverse=True):
        if r["href"] not in seen:
            seen.add(r["href"])
            jobs.append(r)
    from app.services.hauling_v2.portal import order_stage
    for j in jobs:
        st = order_stage(db, j["kind"], j["status"], j.get("obj"))
        j["label"], j["done"], j["gone"] = st["label"], st["done"], st.get("cancelled", False)
        j["hauled"] = st["hauled"]                       # a bulk job counts as hauled once delivered
    done = [j for j in jobs if j["hauled"]]
    figures = {"hauls": len(jobs), "done": len(done), "open": sum(not j["hauled"] and not j["gone"] for j in jobs),
               "m3": sum(j["m3"] or 0 for j in done), "paid": sum(j["paid"] or 0 for j in done),
               "profit": sum(j["profit"] or 0 for j in done if j["profit"] is not None),
               "first": min((j["at"] for j in jobs if j["at"]), default=None), "last": jobs[0]["at"] if jobs else None}
    accounts = accounts_of(db, group)
    from app.models import HaulCustomerDM
    last_dm = {}
    if accounts:
        for dm in db.scalars(select(HaulCustomerDM).where(HaulCustomerDM.discord_user_id.in_([u.discord_user_id for u in accounts]))
                             .order_by(HaulCustomerDM.id.desc())):
            last_dm.setdefault(dm.discord_user_id, dm)
    site = [w for w in db.scalars(select(HaulWebCustomer).order_by(HaulWebCustomer.last_seen.desc()))
            if customers.group_of(db, "character", w.character_id, w.corporation_id) is group]
    return {"g": group, "auto": auto_tier(db, group), "raise": customers.show_markup(group), "figures": figures,
            "jobs": jobs[:40], "more": max(0, len(jobs) - 40), "accounts": accounts, "site": site, "last_dm": last_dm,
            "block_default": customers.default_block_message(db)}


def assign(db: Session, kind: str, entity_id: int, name: str | None, gid: int) -> HaulCustomerGroup:
    """Put a character or corporation from the inbox into a customer (gid), or a new one (0)."""
    group = db.get(HaulCustomerGroup, gid) if gid else None
    if group is None:
        group = setup.member_group(db, kind, entity_id) or customers.create_group(db)
    customers.link(db, group, kind, entity_id, name, head=not group.members)
    db.flush()
    return group

