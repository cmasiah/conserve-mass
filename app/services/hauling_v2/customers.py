"""Hauling v2 customers: who a contract is from, which customer that is, and what that
customer gets (trust, price tier, discount, tolerance, quote block).

- The sender is who the contract shows as its sender: the corporation when it was issued on
  a corp's behalf, otherwise the character.
- Characters and corporations can be linked into one customer group. A corporation in a
  group stands for itself and for its members' own contracts (an alt corp), so link alt
  corps, not a whole large corp.
- Price tier: a group's own when set; otherwise Cherry Defence Shipyards members get 'cherry',
  alliance members 'initiative', everyone else 'outside'.
- A quote block replaces the quote with a message. It is set on a group or on a Discord
  account, and applies to quotes only.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Character, Contract, Corporation, HaulCustomerGroup, HaulDiscordUser, HaulGroupMember,
)
from app.services.hauling_v2.pricing import TIER_CHERRY, TIER_INITIATIVE, TIER_OUTSIDE

log = logging.getLogger(__name__)

ALLIANCES_KEY = "hv2:alliances"            # alliance ids that count as "ours"; empty = the owner's own
SCOPE_KEY = "hv2:served_scope"             # who is quoted: "alliance" (the default) or "corps" (hub-price corps only)
CHERRY_KEY = "hv2:cherry_corps"            # corporation names (or ids) that get the hub prices
CORP_ALLIANCE_KEY = "hv2:corp_alliance"    # {corporation id: alliance id, 0 = none}, from ESI
BLOCK_MESSAGE_KEY = "hv2:block_message"
DEFAULT_CHERRY = ["Cherry Defence Shipyards"]
DEFAULT_BLOCK_MESSAGE = "Quotes aren't available for this account."
REPLIES_KEY = "hv2:bot_replies"            # {which: text}: the bot's wording when it gives no quote
REPLY_LABELS = (("unlinked", "Not logged in yet"), ("outside", "Not in an alliance served"), ("closed", "Quotes closed to others"),
                ("corps", "Not in a corporation served"),
                ("jammed", "Pickup or drop in a jammed system (use {system} and {why})"),
                ("paused", "Login turned off (new people)"))
DEFAULT_REPLIES = {"unlinked": "Log in with your EVE character first using /login, then ask again.",
                   "outside": "This service is for alliance members.", "closed": "Not authorized.",
                   "corps": "This service is for corporation members right now.",
                   "jammed": "No cyno can be lit in {system} right now ({why}), so we can't pick up or deliver there. "
                             "Pick another system, or ask again once it clears.",
                   "paused": "We're not taking on new customers right now."}


def _json(db: Session, key: str, default):
    from app.services.jump import _get_json
    return _get_json(db, key, default)


# ------------------------------------------------------------------ who it is from

def sender_of(c: Contract) -> tuple[str, int, str]:
    """(kind, id, name) of who a contract is from, as the game shows it."""
    if c.for_corporation and c.issuer_corp_id:
        return "corporation", c.issuer_corp_id, c.from_name
    return "character", c.issuer_id, c.from_name


def _kept_for_request(db: Session) -> bool:
    """A page's own session with nothing unsaved: what is read once can be reused for every
    contract on the page (see services/memo.py)."""
    return bool(db.info.get("memo_on")) and not (db.new or db.dirty or db.deleted)


def _groups_by_member(db: Session) -> dict[tuple[str, int], HaulCustomerGroup]:
    """{(kind, id): group} for every member of every customer group, read once for the page
    (two queries). The board looks a sender up for each of several hundred contracts; asking
    the database each time was most of its time."""
    from sqlalchemy.orm import selectinload

    from app.services import memo

    def load():
        groups = db.scalars(select(HaulCustomerGroup).options(selectinload(HaulCustomerGroup.members))).all()
        return {(m.kind, m.entity_id): g for g in groups for m in g.members}
    return memo.remember(db, ("hv2", "groups-by-member"), load)


def group_of(db: Session, kind: str, entity_id: int, corp_id: int | None = None) -> HaulCustomerGroup | None:
    """The customer group this sender belongs to: its own link, else (for a character) its
    corporation's."""
    if _kept_for_request(db):
        index = _groups_by_member(db)
        group = index.get((kind, entity_id))
        if group is None and kind == "character" and corp_id:
            group = index.get(("corporation", corp_id))
        return group
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == kind,
                                                  HaulGroupMember.entity_id == entity_id))
    if row is None and kind == "character" and corp_id:
        row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == "corporation",
                                                      HaulGroupMember.entity_id == corp_id))
    return row.group if row is not None else None


# ------------------------------------------------------------------ alliance and tier

def our_alliances(db: Session) -> set[int]:
    """Alliances that are served. Unless set by hand: the alliance of the owner's own
    characters in the home corporation. Read once for a page (the result is not to be changed)."""
    from app.services import memo
    return memo.remember(db, ("hv2", "our-alliances"), lambda: _our_alliances(db))


def _home_corp_id(db: Session) -> int | None:
    from app.services import memo
    return memo.remember(db, ("hv2", "home-corp"), lambda: db.scalar(
        select(Corporation.corporation_id).where(Corporation.is_home.is_(True))))


def _our_alliances(db: Session) -> set[int]:
    saved = {int(a) for a in (_json(db, ALLIANCES_KEY, []) or [])}
    if saved:
        return saved
    home = _home_corp_id(db)
    q = select(Character.alliance_id).where(Character.alliance_id.is_not(None))
    if home:
        q = q.where(Character.corporation_id == home)
    return {a for a in db.scalars(q) if a}


def corps_only(db: Session) -> bool:
    """True when only the hub-price corporations (and customers marked Trusted) are quoted."""
    return _json(db, SCOPE_KEY, "alliance") == "corps"


def alliance_of_corp(db: Session, corp_id: int | None) -> int | None:
    """The corporation's alliance (0 = none), or None when it hasn't been looked up yet."""
    if not corp_id:
        return None
    known = _json(db, CORP_ALLIANCE_KEY, {}) or {}
    value = known.get(str(corp_id))
    return int(value) if value is not None else None


def in_alliance(db: Session, corp_id: int | None) -> bool | None:
    """True / False, or None while the sender's alliance is still unknown."""
    ally = alliance_of_corp(db, corp_id)
    if ally is None:
        home = _home_corp_id(db)
        return True if corp_id and corp_id == home else None
    return ally in our_alliances(db)


CORP_CHECKED_KEY = "hv2:corp_alliance_at"   # {corporation id: when its alliance was last asked}
RECHECK_DAYS = 7                            # corporations join and leave alliances: ask again weekly
LOOKUPS_PER_RUN = 40                        # public ESI calls a run, one per corporation


def corps_to_check(db: Session, days: int = 45) -> set[int]:
    """The corporations of everyone who sent a contract lately: the ones whose alliance decides
    a tier or a flag."""
    from datetime import timedelta

    from app.db import utcnow
    from app.models import Contract
    since = utcnow() - timedelta(days=days)
    return {int(c) for c in db.scalars(select(Contract.issuer_corp_id).where(
        Contract.issuer_corp_id.is_not(None), Contract.last_seen_at >= since).distinct()) if c}


async def refresh_alliances(corp_ids: set[int]) -> int:
    """Look up the alliance of these corporations (public ESI, one call each) and remember it:
    the ones never asked first, then the ones last asked over a week ago, at most
    LOOKUPS_PER_RUN a run. Network first, one short write after. Called at the end of every
    contract sync. Returns how many answers are new or changed."""
    from datetime import timedelta

    from app.db import session_scope, utcnow
    from app.esi import client as esi
    from app.services.jump import change_json
    with session_scope() as db:
        known = dict(_json(db, CORP_ALLIANCE_KEY, {}) or {})
        asked = dict(_json(db, CORP_CHECKED_KEY, {}) or {})
    now = utcnow()
    stale = (now - timedelta(days=RECHECK_DAYS)).isoformat()
    want = {int(c) for c in corp_ids if c}
    todo = sorted(c for c in want if str(c) not in known)
    todo += sorted((c for c in want if str(c) in known and asked.get(str(c), "") < stale),
                   key=lambda c: asked.get(str(c), ""))
    found: dict[str, int] = {}
    for cid in todo[:LOOKUPS_PER_RUN]:
        try:
            info = await esi.get(f"/corporations/{cid}/")
        except esi.EsiError as e:
            log.info("Alliance lookup for corporation %s failed: %s", cid, e)
            continue
        found[str(cid)] = int((info or {}).get("alliance_id") or 0)
    if found:
        with session_scope() as db:
            change_json(db, CORP_ALLIANCE_KEY, {}, lambda cur: {**cur, **found})
            change_json(db, CORP_CHECKED_KEY, {}, lambda cur: {**cur, **{k: now.isoformat() for k in found}})
    return sum(1 for k, v in found.items() if known.get(k) != v)


def is_cherry(db: Session, corp_id: int | None, corp_name: str | None) -> bool:
    wanted = _json(db, CHERRY_KEY, None) or DEFAULT_CHERRY
    names = {str(w).casefold() for w in wanted}
    return bool((corp_name and corp_name.casefold() in names) or (corp_id and str(corp_id) in names))


# ------------------------------------------------------------------ what a customer gets

@dataclass(frozen=True)
class Profile:
    """Everything pricing and triage need to know about who sent a contract."""
    kind: str                       # character | corporation
    entity_id: int
    name: str
    group_id: int | None = None
    group_name: str | None = None
    tier: str = TIER_OUTSIDE
    trusted: bool = False
    discount: float = 0.0
    upfront_tolerant: bool = False
    in_alliance: bool | None = None          # None = not looked up yet
    quotes_blocked: bool = False
    block_message: str | None = None
    corp_id: int | None = None
    corp_name: str | None = None
    auto_tier: str = TIER_OUTSIDE            # what it would be with no tier set on its group
    chosen_tier: str = ""                    # the tier set on its group ('' = automatic)

    @property
    def key(self) -> tuple[str, int]:
        """What jobs are grouped by: the customer group when there is one, else the sender."""
        return ("group", self.group_id) if self.group_id else (self.kind, self.entity_id)


def reply(db: Session, which: str) -> str:
    """The bot's wording for one kind of no (edited on the Discord page, else the built-in)."""
    from app.services.hauling_v2 import bot_texts
    return bot_texts.render(db, which, {})[1]


def default_block_message(db: Session) -> str:
    from app.services.hauling_v2 import bot_texts
    return bot_texts.render(db, "blocked", {})[1]


def profile_of(db: Session, c: Contract, legacy_allowed: set[str] | None = None) -> Profile:
    """The sender of a contract and what applies to them. `legacy_allowed` is the current
    Hauls page's list of allowed requesters: anyone on it stays trusted in v2."""
    kind, entity_id, name = sender_of(c)
    cust = c.customer
    corp_id = c.issuer_corp_id or (cust.corporation_id if cust is not None else None)
    corp_name = cust.corporation_name if cust is not None else None
    group = group_of(db, kind, entity_id, corp_id)
    member = in_alliance(db, corp_id)
    if is_cherry(db, corp_id, corp_name) or (group is not None and _group_is_cherry(db, group)):
        auto = TIER_CHERRY
    elif member:
        auto = TIER_INITIATIVE
    else:
        auto = TIER_OUTSIDE
    tier = group.tier if group is not None and group.tier else auto
    trusted = bool(group and group.trusted)
    if not trusted and legacy_allowed:
        from app.services.bulk import is_authorized
        trusted = is_authorized(c, legacy_allowed)
    blocked = bool(group and group.quotes_blocked)
    return Profile(kind, entity_id, name, group.id if group else None,
                   group.display_name if group else None, tier, trusted,
                   float(group.discount or 0.0) if group else 0.0,
                   bool(group and group.upfront_tolerant), member, blocked,
                   (group.block_message or default_block_message(db)) if blocked else None,
                   corp_id, corp_name, auto, (group.tier or "") if group is not None else "")


def _group_is_cherry(db: Session, group: HaulCustomerGroup) -> bool:
    """Alts and alt corps linked to a Cherry member get Cherry prices: true when any member
    of the group is a Cherry corporation, or a character known to be in one. Worked out once
    for a page: a group's contracts all ask the same thing."""
    from app.services import memo
    if group.id is None:
        return _is_cherry_group(db, group)
    return memo.remember(db, ("hv2", "cherry-group", group.id), lambda: _is_cherry_group(db, group))


def _is_cherry_group(db: Session, group: HaulCustomerGroup) -> bool:
    for m in group.members:
        if m.kind == "corporation" and is_cherry(db, m.entity_id, m.name):
            return True
        if m.kind == "character":
            from app.models import Customer
            cust = db.get(Customer, m.entity_id)
            if cust is not None and is_cherry(db, cust.corporation_id, cust.corporation_name):
                return True
            # a main who logged in on Discord but has never sent a contract themselves
            # or one who has logged in on Discord, or only signed in on the hauling site (the
            # Cherry list holds corp names, so the corp's name is looked up)
            from app.models import HaulWebCustomer
            from app.services.hauling_v2.discord_quotes import _corp_name
            web = db.get(HaulWebCustomer, m.entity_id)
            seen = {db.scalar(select(HaulDiscordUser.corporation_id).where(HaulDiscordUser.character_id == m.entity_id)),
                    web.corporation_id if web is not None else None} - {None}
            if any(is_cherry(db, corp, _corp_name(db, corp)) for corp in seen):
                return True
    return False


# ------------------------------------------------------------------ groups

def set_rates(db: Session, c: Contract, *, tier: str | None = None, trusted: bool | None = None) -> HaulCustomerGroup:
    """From a job's card: how this sender is priced (tier, '' = automatic) and whether their
    bulk contracts come in by themselves. Saved on their customer group; a sender without one
    gets one, holding their corporation (so every character in it is covered) or, without a
    known corporation, the character."""
    kind, entity_id, name = sender_of(c)
    cust = c.customer
    corp_id = c.issuer_corp_id or (cust.corporation_id if cust is not None else None)
    group = group_of(db, kind, entity_id, corp_id)
    if group is None:
        group = create_group(db)
        if kind == "character" and corp_id:
            link(db, group, "corporation", corp_id, cust.corporation_name if cust is not None else None)
        else:
            link(db, group, kind, entity_id, name)
    if tier is not None:
        group.tier = tier or None
    if trusted is not None:
        group.trusted = trusted
    db.flush()
    return group


class LinkError(ValueError):
    pass


def create_group(db: Session, *, name: str | None = None, **settings) -> HaulCustomerGroup:
    group = HaulCustomerGroup(name=(name or "").strip() or None, **settings)
    db.add(group)
    db.flush()
    return group


def link(db: Session, group: HaulCustomerGroup, kind: str, entity_id: int, name: str | None = None,
         *, head: bool = False) -> HaulGroupMember:
    """Attach a character or corporation to a group. Someone already in another group is
    moved (a group left empty is removed); linking twice changes nothing."""
    if kind not in ("character", "corporation"):
        raise LinkError(f"Unknown kind: {kind}")
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == kind,
                                                  HaulGroupMember.entity_id == entity_id))
    if row is None:
        row = HaulGroupMember(kind=kind, entity_id=entity_id)
        group.members.append(row)
    elif row.group_id != group.id:
        old = row.group
        old.members.remove(row)
        group.members.append(row)
        db.flush()
        if not old.members:
            db.delete(old)
    if name:
        row.name = name[:96]
    if head:
        for m in group.members:
            m.is_head = m is row
    db.flush()
    return row


def unlink(db: Session, kind: str, entity_id: int) -> bool:
    """Detach from its group. The group goes too when it was the last member."""
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == kind,
                                                  HaulGroupMember.entity_id == entity_id))
    if row is None:
        return False
    group = row.group
    group.members.remove(row)
    db.flush()
    if not group.members:
        db.delete(group)
        db.flush()
    return True


def trust_sender(db: Session, c: Contract) -> HaulCustomerGroup:
    """"Trust bulk requester": the sender's group (made now if they have none) is trusted,
    so this and later contracts go straight to the planner."""
    kind, entity_id, name = sender_of(c)
    cust = c.customer
    group = group_of(db, kind, entity_id, c.issuer_corp_id or (cust.corporation_id if cust else None))
    if group is None:
        group = create_group(db)
        link(db, group, kind, entity_id, name)
    group.trusted = True
    db.flush()
    return group


def cherry_record(db: Session, character_id: int, name: str | None, corp_id: int | None) -> HaulCustomerGroup | None:
    """A Cherry member who signs in (site or Discord) is a customer at once: a record of their
    own, priced automatically (so Cherry), without waiting for an alt corp or for you. Not for
    your own characters, nor anyone already on a record. Returns the new record, if one."""
    from app.services.hauling_v2.discord_quotes import _corp_name
    if not character_id or not corp_id or db.get(Character, character_id) is not None:
        return None
    if not is_cherry(db, corp_id, _corp_name(db, corp_id)):
        return None
    if group_of(db, "character", character_id, corp_id) is not None:
        return None
    group = create_group(db)
    link(db, group, "character", character_id, name, head=True)
    return group


# ------------------------------------------------------------------ quote block

def set_group_block(db: Session, group: HaulCustomerGroup, blocked: bool, message: str | None = None) -> None:
    group.quotes_blocked = blocked
    group.block_message = ((message or "").strip() or None) if blocked else None
    db.flush()


def set_discord_block(db: Session, discord_user_id: int, blocked: bool, message: str | None = None,
                      discord_name: str | None = None) -> HaulDiscordUser:
    """Block (or unblock) a Discord account whether or not it ever linked a character."""
    row = db.get(HaulDiscordUser, discord_user_id)
    if row is None:
        row = HaulDiscordUser(discord_user_id=discord_user_id)
        db.add(row)
    if discord_name:
        row.discord_name = discord_name[:64]
    row.quotes_blocked = blocked
    row.block_message = ((message or "").strip() or None) if blocked else None    # lifted: its message goes too
    db.flush()
    return row


def quote_block(db: Session, *, discord_user_id: int | None = None, character_id: int | None = None,
                corporation_id: int | None = None) -> str | None:
    """The message to send instead of a quote, or None when this person may be quoted.
    Checked by Discord account, then by the customer group of the character or corporation
    (the linked character of the Discord account counts too)."""
    user = db.get(HaulDiscordUser, discord_user_id) if discord_user_id else None
    if user is not None and user.quotes_blocked:
        return user.block_message or default_block_message(db)
    if user is not None:
        character_id = character_id or user.character_id
        corporation_id = corporation_id or user.corporation_id
    group = None
    if character_id:
        group = group_of(db, "character", character_id, corporation_id)
    if group is None and corporation_id:
        group = group_of(db, "corporation", corporation_id)
    if group is not None and group.quotes_blocked:
        return group.block_message or default_block_message(db)
    return None


# ------------------------------------------------------------------ randomized quotes
# Instead of a block: this person is quoted as usual, but the price is quietly raised by an
# amount between two percentages. The amount is fixed per account and route (not re-rolled on
# every ask), so asking twice gives the same number and nothing looks off.

def parse_markup(text: str) -> tuple[float, float] | None:
    """"30-80" or "50" as fractions (0.3, 0.8); None when it isn't one or two percentages. "" or "0" = off."""
    parts = [p for p in str(text or "").replace("%", " ").replace("–", "-").replace("-", " ").split() if p]
    if not parts:
        return 0.0, 0.0
    try:
        nums = sorted(float(p) for p in parts)
    except ValueError:
        return None
    if len(nums) > 2 or nums[0] < 0 or nums[-1] > 1000:
        return None
    return nums[0] / 100, nums[-1] / 100


def show_markup(row) -> str:
    lo, hi = (row.markup_min or 0.0), (row.markup_max or 0.0)
    return "" if hi <= 0 else (f"{lo * 100:g}" if lo == hi else f"{lo * 100:g}-{hi * 100:g}")


def set_discord_markup(db: Session, discord_user_id: int, lo: float, hi: float,
                       discord_name: str | None = None) -> HaulDiscordUser:
    row = db.get(HaulDiscordUser, discord_user_id)
    if row is None:
        row = HaulDiscordUser(discord_user_id=discord_user_id)
        db.add(row)
    if discord_name:
        row.discord_name = discord_name[:64]
    row.markup_min, row.markup_max = lo, hi
    db.flush()
    return row


def quote_markup(db: Session, discord_user_id: int) -> tuple[float, float] | None:
    """The (low, high) raise for this Discord account: its own, else its customer group's."""
    user = db.get(HaulDiscordUser, discord_user_id)
    if user is None:
        return None
    if (user.markup_max or 0) > 0:
        return user.markup_min or 0.0, user.markup_max
    group = None
    if user.character_id:
        group = group_of(db, "character", user.character_id, user.corporation_id)
    if group is None and user.corporation_id:
        group = group_of(db, "corporation", user.corporation_id)
    if group is not None and (group.markup_max or 0) > 0:
        return group.markup_min or 0.0, group.markup_max
    return None


def markup_for(lo: float, hi: float, discord_user_id: int | str, frm: str, to: str) -> float:
    """The raise for one account on one route: anywhere between lo and hi, the same every time
    it is asked, and not guessable without this server's secret."""
    import hashlib
    import hmac

    from app.services.hauling_v2 import linking
    key = linking.key().encode()            # SESSION_SECRET, or a key made up for this run: never a fixed one
    route = "|".join(sorted((frm.strip().lower(), to.strip().lower())))
    digest = hmac.new(key, f"{discord_user_id}:{route}".encode(), hashlib.sha256).digest()
    return lo + (hi - lo) * (int.from_bytes(digest[:8], "big") / 2 ** 64)
