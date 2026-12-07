"""Hauling v2 quoting: a route and a volume in, a price out. This is the one door the
site, the simulator and the Discord bot all use, so they can never disagree.

It joins the parts: the fleet (who can fly, what they burn), the planner (the fuel for the
real trip), the competitor quotes on file and the pricing rules.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.services import jump
from app.services.hauling_v2 import competitors, fleet, pricing
from app.services.hauling_v2.planner import Courier, Plan, PlanError, Planner, Stop


def reference_pilot(s: pricing.Settings = pricing.DEFAULTS) -> fleet.Pilot:
    """A stand-in Nomad with Prototype economizers, for quoting before any pilot is linked
    (or when hull data hasn't loaded): 2,460 isotopes per LY, 10 LY, the reference holds."""
    from app.services import jf_pricing
    p = jump.Profile(0, "Reference Nomad", ship_name="Nomad", hull_fuel=jf_pricing.HULL_FUEL_PER_LY["Nomad"],
                     range_ly=10.0, fuel_per_ly=jf_pricing.HULL_FUEL_PER_LY["Nomad"],
                     bonus=dict(jump.BONUS_DEFAULTS), fuel_type=17889)
    return fleet.Pilot(p, econ_saving=0.10, limits=tuple(s.load_limits))


def planner_for(db: Session, s: pricing.Settings | None = None) -> tuple[Planner, bool]:
    """(a planner over the real fleet, or over the reference Nomad when nobody is ready;
    whether the stand-in was used)."""
    s = s or pricing.load_settings(db)
    pilots = fleet.detect(db, s)
    return Planner(db, pilots or [reference_pilot(s)], s), not pilots


def courier(db: Session, frm: str, to: str, m3: float, *, collateral: float = 0.0,
            tier: str = pricing.TIER_INITIATIVE, discount: float = 0.0,
            s: pricing.Settings | None = None) -> tuple[pricing.Quote, Plan | None]:
    """Price one courier between two systems by name. The plan is the standalone round
    trip from home the floor was built on (None when the quote was refused)."""
    s = s or pricing.load_settings(db)
    route = pricing.route_between(db, frm, to, s)
    if route is None:
        raise PlanError(f"Unknown system: {frm if jump.find_system(db, frm) is None else to}")
    saved = competitors.saved_map(db)
    if m3 > s.courier_max_m3 or collateral > s.courier_max_collateral:
        return pricing.courier_quote(route, m3, 0.0, collateral=collateral, tier=tier, saved=saved, s=s), None
    planner, _stand_in = planner_for(db, s)
    plan = planner.standalone(Courier("quote", planner.system_id(route.frm), planner.system_id(route.to), m3))
    quote = pricing.courier_quote(route, m3, plan.isk, collateral=collateral, tier=tier,
                                  discount=discount, saved=saved, s=s)
    return quote, plan


def bulk(db: Session, pickups: list[tuple[str, float]], hub: str, *, discount: float = 0.0,
         hulls: int | str = "auto", s: pricing.Settings | None = None) -> tuple[pricing.Quote, Plan]:
    """Price a bulk job: [(pickup system, m3)] to one hub, on the real re-based plan."""
    s = s or pricing.load_settings(db)
    planner, _stand_in = planner_for(db, s)
    hub_id = planner.system_id(hub)
    stops, priced = [], []
    for name, m3 in pickups:
        route = pricing.route_between(db, name, hub, s)
        if route is None:
            raise PlanError(f"Unknown system: {name}")
        stops.append(Stop(planner.system_id(route.frm), m3, ((route.frm, m3),)))
        priced.append(pricing.Pickup(route, m3))
    plan = planner.bulk(stops, hub_id, hulls=hulls)
    return pricing.bulk_quote(priced, plan.isk, discount=discount, saved=competitors.saved_map(db), s=s), plan
