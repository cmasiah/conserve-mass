"""Hauling v2 triage: what a contract is, where it goes on the Board, and which contracts
belong to one job.

Sorted by who pays whom:

    courier                               -> a haul job
    item exchange, the corp pays a price  -> a purchase: Inbox + a ping on arrival, never a haul
    item exchange, 0 ISK                  -> a bulk haul order
    item exchange, the sender pays        -> a haul paid up front

A haul from a trusted sender goes straight to the jobs; anything else waits in the Inbox
for the owner (untrusted, outside the alliance, over a cap). The owner's own marks on a
contract ("haul" / "not a haul") always win.

Pure functions over a contract and its sender's profile; nothing here writes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta

from app.models import Contract
from app.models.couriers import CLOSED_STATUSES
from app.services.hauling_v2.customers import Profile
from app.services.hauling_v2.pricing import DEFAULTS, Settings

KIND_COURIER = "courier"
KIND_PURCHASE = "purchase"
KIND_BULK = "bulk"
KIND_UPFRONT = "upfront"
KIND_OTHER = "other"            # the corp's own hand-offs, auctions, anything else

LANE_INBOX = "inbox"            # needs the owner
LANE_JOB = "job"                # on the Board as work
LANE_FILED = "filed"            # done with, kept for the record
LANE_IGNORED = "ignored"

PILL_PURCHASE = "PURCHASE"
PILL_UNTRUSTED = "UNTRUSTED"
PILL_OUTSIDE = "OUTSIDE ALLIANCE"
PILL_OVER_CAP = "OVER CAP"
PILL_UPFRONT = "PAID UP FRONT"

GAP = timedelta(minutes=20)     # each contract within this of the previous one: same job

_ACCEPTED = {"finished", "finished_issuer", "finished_contractor"}
_DEAD = CLOSED_STATUSES - _ACCEPTED


def kind_of(c: Contract, home_corp_id: int | None) -> str:
    """What a contract is, by who pays whom."""
    if c.type == "courier":
        return KIND_COURIER
    if c.type != "item_exchange":
        return KIND_OTHER
    if home_corp_id and c.issuer_corp_id == home_corp_id:
        return KIND_OTHER                       # your own haulers' hand-offs and returns
    if (c.price_isk or 0) > 0:
        return KIND_PURCHASE                    # the corp pays for the items: not a haul
    from app.services.bulk import nothing_to_haul
    if nothing_to_haul(c):
        return KIND_OTHER                       # blueprint copies or nothing: a hand-out, not cargo
    return KIND_UPFRONT if (c.reward_isk or 0) > 0 else KIND_BULK


@dataclass
class Triage:
    kind: str
    lane: str
    pills: list[str] = field(default_factory=list)
    over_cap: list[str] = field(default_factory=list)      # 'volume' | 'collateral' | 'exposure'

    @property
    def needs_owner(self) -> bool:
        return self.lane == LANE_INBOX


def triage(c: Contract, who: Profile, *, home_corp_id: int | None = None,
           exposure_isk: float = 0.0, s: Settings = DEFAULTS) -> Triage:
    """`exposure_isk` is the collateral already held across open jobs, without this one."""
    kind = kind_of(c, home_corp_id)
    if kind == KIND_OTHER or c.haul_mark in ("not_haul", "loan"):     # your mark, or a lent ship: not work
        return Triage(kind, LANE_IGNORED)

    if kind == KIND_PURCHASE:
        if c.status == "outstanding":
            return Triage(kind, LANE_INBOX, [PILL_PURCHASE])       # arrived, waiting on you
        return Triage(kind, LANE_FILED if c.status in _ACCEPTED else LANE_IGNORED, [PILL_PURCHASE])

    if c.status in _DEAD:
        return Triage(kind, LANE_IGNORED)

    t = Triage(kind, LANE_JOB)
    if kind == KIND_UPFRONT:
        t.pills.append(PILL_UPFRONT)
    if kind == KIND_COURIER:
        coll = c.collateral_isk or 0.0
        if (c.volume_m3 or 0.0) > s.courier_max_m3 + 1e-6:
            t.over_cap.append("volume")
        if coll > s.courier_max_collateral + 1e-6:
            t.over_cap.append("collateral")
        if exposure_isk + coll > s.exposure_cap + 1e-6:
            t.over_cap.append("exposure")
        if t.over_cap:
            t.pills.append(PILL_OVER_CAP)
    if who.in_alliance is False:
        t.pills.append(PILL_OUTSIDE)

    if c.haul_mark == "haul":
        return t                                # you took it in yourself: it is work
    accepted = c.status in _ACCEPTED or c.status == "in_progress"
    if kind == KIND_COURIER:
        # Every courier is a job; it only waits on you while it is still open and something
        # about it needs a decision.
        if not accepted and (t.over_cap or (who.in_alliance is False and not who.trusted)):
            t.lane = LANE_INBOX
        return t
    if not who.trusted:
        t.pills.insert(0, PILL_UNTRUSTED)
        t.lane = LANE_INBOX
    return t


# ------------------------------------------------------------------ one job or two

def chain(contracts: list[Contract], key_of, gap: timedelta = GAP) -> list[list[Contract]]:
    """Contracts as jobs: the same requester (`key_of(contract)`), each issued within `gap`
    of the one before it. A chain can run as long as contracts keep arriving in time."""
    by_key: dict = {}
    for c in sorted(contracts, key=lambda c: (c.date_issued, c.contract_id)):
        by_key.setdefault(key_of(c), []).append(c)
    groups: list[list[Contract]] = []
    for rows in by_key.values():
        current = [rows[0]]
        for c in rows[1:]:
            if c.date_issued - current[-1].date_issued <= gap:
                current.append(c)
            else:
                groups.append(current)
                current = [c]
        groups.append(current)
    groups.sort(key=lambda g: (g[0].date_issued, g[0].contract_id))
    return groups


def joins(c: Contract, last_issued_at, started: bool, gap: timedelta = GAP) -> bool:
    """Does a newly arrived contract join an existing job? Only inside the window, and never
    once the job is accepted or being hauled (a late one starts a new job)."""
    return not started and timedelta(0) <= c.date_issued - last_issued_at <= gap


# ------------------------------------------------------------------ where it goes

def hub_aliases(name: str) -> list[str]:
    """How a hub is written in a contract title: 'C-N4OD' as 'C-N', 'AC2E-3' as 'AC2',
    'R3W-XU' as 'R3W', 'L-A5XP' as 'L-A', '6F-H3W' as '6F'. Longest first."""
    n = name.strip().lower()
    out = {n, n.replace("-", "")}
    head, _, tail = n.partition("-")
    if tail:
        if len(head) == 1:
            lead = re.match(r"[a-z]+", tail)
            if lead:
                out.add(f"{head}-{lead.group(0)}")
        else:
            out.add(head)
            if len(head) > 3:
                out.add(head[:3])
    return sorted(out, key=lambda a: (-len(a), a))


def hubs_in_title(title: str | None, hubs) -> list[str]:
    """The hubs a contract title names, in the order they appear ([] when none). Whole
    words only: 'AC2' is not found inside another system's name."""
    text = (title or "").lower()
    found: list[tuple[int, str]] = []
    for hub in hubs:
        for alias in hub_aliases(hub):
            m = re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", text)
            if m:
                found.append((m.start(), hub))
                break
    return [hub for _pos, hub in sorted(found)]


def destination(title: str | None, s: Settings = DEFAULTS) -> str | None:
    """The hub a title names, when it names exactly one. None = fall back to the nearest
    hub; two or more = the caller splits the batch into a job per hub."""
    named = hubs_in_title(title, s.hubs)
    return named[0] if len(named) == 1 else None


# ------------------------------------------------------------------ items

def needs_repackaging(items, is_ship=lambda type_id: True) -> list:
    """Assembled ships on a bulk order: they can't ride loose in a hold, so they are flagged
    REPACKAGE. (A courier package is opaque, so this is for item exchanges only.) `is_ship`
    tells a ship from an assembled container; items read before the flag was kept (None)
    are not flagged."""
    return [i for i in items if getattr(i, "is_singleton", None) and is_ship(i.type_id)]
