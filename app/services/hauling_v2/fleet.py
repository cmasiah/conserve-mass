"""Hauling v2 fleet: who can fly a jump freighter, what each hull really carries and burns,
and where it is right now.

- Pilots are detected, not configured: any linked character with a jump freighter in its
  hangar that it has the skills for. (A pilot switched off on Pilots & ships stays off.)
- Each pilot carries three ORE expanders and three economizers and swaps them as the load
  needs, so a hull has four load classes: 3, 2, 1 or 0 economizers fitted. The hold of each
  class is worked out from the pilot's own hull and skills, less the modules riding in it.
- Economizers differ: the type a pilot carries sets the saving (Prototype 10%,
  Experimental 7%, Limited 4%), stacking-penalized like in game.
- Live jump fatigue needs one more ESI scope; without it fatigue is taken as zero.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Asset, Character, EntityName, JumpPilot
from app.services import jump
from app.services.hauling_v2.pricing import DEFAULTS, Settings

log = logging.getLogger(__name__)

FATIGUE_SCOPE = "esi-characters.read_fatigue.v1"
FATIGUE_SCOPES = [FATIGUE_SCOPE]                 # an optional scope group, asked for on re-link
EXPANDER_M3 = 5.0                                # one unfitted ORE expander in the hold
# Saving per economizer by the word in its name. Second-best first so "Prototype" wins when
# a pilot somehow carries both.
ECONOMIZER_SAVING = (("prototype", 0.10), ("experimental", 0.07), ("limited", 0.04))


def fatigue_key(cid: int) -> str:
    return f"hv2:fatigue:{cid}"


def has_fatigue_scope(char: Character | None) -> bool:
    return bool(char and char.token and char.token.is_valid and FATIGUE_SCOPE in char.token.scope_set)


# ------------------------------------------------------------------ a pilot

@dataclass
class Pilot:
    profile: jump.Profile
    econ_saving: float = 0.10
    econ_name: str | None = None                 # the module type it carries, when seen
    system_id: int | None = None                 # where it is (live), else None = at home
    system: str | None = None
    fatigue_min: float = 0.0                     # blue (fatigue) timer left, minutes
    fatigue_known: bool = False
    limits: tuple[float, ...] = field(default_factory=tuple)   # usable hold per load class

    @property
    def id(self) -> int:
        return self.profile.character_id

    @property
    def name(self) -> str:
        return self.profile.name

    @property
    def hull(self) -> str:
        return (self.profile.ship_name or "JF").split()[0]

    @property
    def fuel_type(self) -> int | None:
        return self.profile.fuel_type

    @property
    def range_ly(self) -> float:
        return self.profile.range_ly

    @property
    def hold(self) -> float:
        """The most it can carry: every low slot an expander."""
        return self.limits[-1] if self.limits else self.profile.hold_m3

    def per_ly(self, economizers: int) -> float:
        """Isotopes per light year with this many economizers fitted."""
        p = self.profile
        if p.hull_fuel:
            return p.hull_fuel * jump.economizer_factor(self.econ_saving, economizers)
        # Only an overridden figure is known: that is the current fit; scale from it.
        return (p.fuel_per_ly * jump.economizer_factor(self.econ_saving, economizers)
                / jump.economizer_factor(self.econ_saving, p.economizers))

    def load_class(self, m3: float) -> int | None:
        """1 to 4 for a load this hull can take in one trip; None when it doesn't fit."""
        for i, limit in enumerate(self.limits):
            if m3 <= limit + 1e-6:
                return i + 1
        return None

    @property
    def bare_hold(self) -> float:
        """The hold with every low slot an expander and no economizers riding in it (they
        were left at home): the full hold plus the room the three economizers took."""
        econ_vol = (self.profile.bonus or jump.BONUS_DEFAULTS).get("economizer_volume",
                                                                   jump.BONUS_DEFAULTS["economizer_volume"])
        return self.hold + econ_vol * jump.LOW_SLOTS

    def economizers_for(self, m3: float) -> int:
        """Economizers that stay fitted with this load aboard (3 when empty)."""
        cls = self.load_class(m3) or len(self.limits)
        return len(self.limits) - cls if m3 > 0 else jump.LOW_SLOTS


def load_limits(p: jump.Profile, s: Settings = DEFAULTS) -> tuple[float, ...]:
    """Usable hold with 0, 1, 2 and 3 ORE expanders fitted: the hold that fit gives, less
    the economizers taken off (they ride in the hold) and the expanders not yet fitted."""
    if not p.hull_cargo:
        return tuple(s.load_limits)              # hull data not loaded: the reference Nomad
    econ_vol = (p.bonus or jump.BONUS_DEFAULTS).get("economizer_volume",
                                                    jump.BONUS_DEFAULTS["economizer_volume"])
    slots = jump.LOW_SLOTS
    return tuple(p.cargo_with(n) - econ_vol * n - EXPANDER_M3 * (slots - n) for n in range(slots + 1))


def economizer_carried(db: Session, hull_item_id: int | None) -> tuple[float | None, str | None]:
    """(saving, module name) of the economizers on or in a hull, from its assets."""
    if not hull_item_id:
        return None, None
    names = db.execute(select(EntityName.name).join(Asset, Asset.type_id == EntityName.entity_id).where(
        Asset.location_id == hull_item_id)).scalars().all()
    econ = [n for n in names if n and jump.module_kind(n) == "economizer"]
    for word, saving in ECONOMIZER_SAVING:
        hit = next((n for n in econ if word in n.lower()), None)
        if hit:
            return saving, hit
    return (None, econ[0]) if econ else (None, None)


# ------------------------------------------------------------------ detection

def _candidates(db: Session) -> list[tuple[JumpPilot, Character]]:
    """Characters that may be pilots: those set up on Pilots & ships (unless switched off),
    plus anyone else with a jump freighter in their assets."""
    rows = {jp.character_id: jp for jp in db.scalars(select(JumpPilot))}
    owners = set(db.scalars(select(Asset.owner_id).where(
        Asset.owner_type == "character", Asset.type_id.in_(jump.jf_type_ids(db))).distinct()))
    out = []
    for cid in sorted(set(rows) | owners):
        jp = rows.get(cid)
        if jp is not None and not jp.enabled:
            continue
        char = db.get(Character, cid)
        if char is not None:
            out.append((jp or JumpPilot(character_id=cid), char))
    return out


def detect(db: Session, s: Settings = DEFAULTS, now: datetime | None = None) -> list[Pilot]:
    """Every pilot ready to fly, cheapest hull first (see rank)."""
    bonus = jump.bonuses(db)
    pilots = []
    for jp, char in _candidates(db):
        p = jump.profile(db, jp, char, bonus)
        if not p.ready or p.ship_type_id is None:
            continue
        if p.ship_item_id and jump.can_fly(db, char.character_id, p.ship_type_id) is False:
            continue                             # owns the hull, can't fly it yet
        saving, name = economizer_carried(db, p.ship_item_id)
        pilot = Pilot(p, econ_saving=saving if saving is not None else bonus["economizer_fuel"],
                      econ_name=name, limits=load_limits(p, s))
        live = jump._get_json(db, f"jump:live:{char.character_id}", None) or {}
        pilot.system_id, pilot.system = live.get("system_id"), live.get("system")
        pilot.fatigue_min, pilot.fatigue_known = fatigue_minutes(db, char.character_id, now)
        pilots.append(pilot)
    return rank(pilots)


def rank(pilots: list[Pilot], prices: dict[int, float] | None = None) -> list[Pilot]:
    """Cheapest to run first: ISK per light year for a round trip with a full hold (loaded
    with no economizers, back with three). Without prices, isotopes are compared as they
    are, which still puts the better economizers and the thriftier hull first."""
    def cost(p: Pilot) -> tuple:
        price = (prices or {}).get(p.fuel_type or 0, 1.0)
        return ((p.per_ly(0) + p.per_ly(jump.LOW_SLOTS)) * price, p.name.lower())
    return sorted(pilots, key=cost)


def running_costs(pilots: list[Pilot], prices: dict[int, float]) -> list[dict]:
    """Each hull's cost per light year, side by side, so the Anshar can be judged against
    the Nomads on real numbers."""
    out = []
    for p in rank(pilots, prices):
        price = prices.get(p.fuel_type or 0, 0.0)
        out.append({"pilot": p.name, "hull": p.hull, "hold": p.hold, "fuel_type": p.fuel_type,
                    "economizer": p.econ_name, "saving": p.econ_saving,
                    "loaded_per_ly": p.per_ly(0) * price, "empty_per_ly": p.per_ly(jump.LOW_SLOTS) * price,
                    "isk_per_m3_ly": (p.per_ly(0) + p.per_ly(jump.LOW_SLOTS)) * price / p.hold if p.hold else 0.0})
    return out


# ------------------------------------------------------------------ live fatigue

def _when(text) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def fatigue_minutes(db: Session, cid: int, now: datetime | None = None) -> tuple[float, bool]:
    """(blue fatigue timer left in minutes, whether it is known) from the last ESI reading."""
    saved = jump._get_json(db, fatigue_key(cid), None)
    if not saved:
        return 0.0, False
    expires = _when(saved.get("expires"))
    if expires is None:
        return 0.0, True                         # read, and there is no fatigue
    left = (expires - (now or utcnow())).total_seconds() / 60
    return max(0.0, left), True


async def refresh_fatigue(character_ids: list[int]) -> int:
    """Read each pilot's jump fatigue from ESI (pilots who granted the scope only). Network
    first, one short write after. Returns how many were read."""
    from app.db import session_scope
    from app.esi import client as esi
    with session_scope() as db:
        todo = [cid for cid in character_ids if has_fatigue_scope(db.get(Character, cid))]
    read: dict[int, dict] = {}
    for cid in todo:
        try:
            with session_scope() as db:
                token = await esi.access_token(db, cid)
            data = await esi.get(f"/characters/{cid}/fatigue/", token=token)
        except (esi.EsiError, esi.NoValidToken) as e:
            log.info("Fatigue for %s not read: %s", cid, e)
            continue
        read[cid] = {"expires": (data or {}).get("jump_fatigue_expire_date"),
                     "last_jump": (data or {}).get("last_jump_date"), "at": utcnow().isoformat()}
    if read:
        with session_scope() as db:
            for cid, value in read.items():
                jump._set_json(db, fatigue_key(cid), value)
    return len(read)
