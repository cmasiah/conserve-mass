"""Hauling v2 quote engine: what a haul should cost the customer, and why.

One rule for every job, in plain words:

    price = the competitor's price for that route, less the undercut, raised by load class
            ...but never under the floor: the fuel for every leg flown, plus a minimum profit.

- Courier: target = competitor x (1 - undercut) x (1 + load step); floor = standalone round
  trip fuel + minimum profit; price = the higher. So when the target would leave too little,
  the price moves up toward the competitor's only as far as it has to, and past it only when
  the fuel alone demands it.
- Bulk: every pickup is split into hull-loads, each priced as a courier from its system to
  the hub, summed, plus a handling percentage. Floor = the real plan's fuel + minimum profit
  per load flown.
- Paid up front: the reward is checked against the fuel the job adds and against what the
  standard quote would have been.
- Cherry Defence Shipyards: fixed prices between home and the hubs, either direction.

Every quote also carries what each competitor would have charged (a real saved quote, else
the fitted estimate; and the public rate card), frozen with the quote so old jobs are never
re-priced by later data. Cost, profit and those comparisons are for the owner only.

Pure functions: no database, no network. Fuel is handed in (the planner works it out); the
few helpers at the bottom that read settings or the map are the only ones that take a `db`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

SETTINGS_KEY = "hv2:pricing"

TIER_INITIATIVE = "initiative"      # alliance members: the formula
TIER_CHERRY = "cherry"              # Cherry Defence Shipyards and their linked alts: hub prices
TIER_OUTSIDE = "outside"            # accepted by hand

RULE_UNDERCUT = "undercut"          # the target stood: undercut below the competitor
RULE_LIFTED = "lifted"              # the floor lifted it, still at or under the competitor
RULE_FLOOR = "floor"                # the floor is above the competitor's price
RULE_HUB = "hub_price"              # a fixed hub price
RULE_BULK = "bulk"                  # loads as couriers + handling
RULE_LOCAL = "local"                # inside the home system: a flat rate per m3
RULE_SMALL = "small"                # a small courier: one fixed price
RULE_REFUSED = "refused"


def _rk(a: str, b: str) -> frozenset:
    """A route, the same in either direction."""
    return frozenset((a.strip().lower(), b.strip().lower()))


@dataclass(frozen=True)
class Settings:
    """Every number the owner can change. Defaults are the values agreed on 2026-12-06."""
    undercut: float = 0.10                       # under the competitor's price
    min_profit: float = 15_000_000               # after fuel; per load flown on a bulk job
    # Load classes: a Nomad's usable hold as each economizer comes off for an expander
    # (3, 2, 1, 0 economizers fitted), and what each class adds to the route price.
    load_limits: tuple[float, ...] = (164_985, 209_340, 267_571, 343_703)
    load_steps: tuple[float, ...] = (0.0, 0.03, 0.06, 0.10)
    bulk_handling: float = 0.10                  # collection and sorting, on the sum of the loads
    collateral_free: float = 5_000_000_000       # couriers only
    collateral_rate: float = 0.005               # on the part above collateral_free
    courier_max_m3: float = 340_000
    # Inside the home system (pickup and drop both home): no jumps, a flat rate per m3.
    local_rate: float = 5.0
    # Reprocessing jobs: the loot is reprocessed at the drop-off and the minerals go back.
    # Ore (asteroid category) at the refinery's yield, everything else at the item yield.
    reprocess_ore_yield: float = 0.906           # a rigged null Tatara with a reprocessing implant
    reprocess_item_yield: float = 0.55           # items: 50% base, +10% at Scrapmetal Processing V
    reprocess_station: str = ""                  # where the minerals are moved to first (the Sotiyo)
    reprocess_tax_rate: float = 0.03             # the refinery's tax, for an estimate until it's paid
    # Small couriers: under this volume the price is fixed, with its own collateral allowance.
    small_max_m3: float = 9_000
    small_price: float = 10_000_000
    small_collateral_free: float = 1_000_000_000
    cherry_collateral_free: float = 10_000_000_000  # Cherry's flat home <-> hub runs
    courier_max_collateral: float = 40_000_000_000
    exposure_cap: float = 50_000_000_000         # collateral held across all open jobs
    upfront_tolerance: float = 0.05              # for customers with the tolerance switch on
    contract_expiration: float = 7              # days a customer's courier contract stays up (EVE: 1, 3, 7, 14, 28)
    contract_days: float = 7                    # days to complete, on that contract
    home: str = "AC2E-3"
    hubs: tuple[str, ...] = ("AC2E-3", "C-N4OD", "R3W-XU", "L-A5XP", "6F-H3W")
    # Cherry Defence Shipyards: home <-> hub, either direction.
    hub_prices: tuple[tuple[str, float], ...] = (
        ("L-A5XP", 25_000_000), ("R3W-XU", 25_000_000), ("6F-H3W", 30_000_000), ("C-N4OD", 35_000_000))
    # Competitor 1, fitted to their quotes (2026-12-06). To their hub: base + per LY, plus a
    # step once the run needs a second jump. Not touching their hub: the same, plus a charge
    # that grows with how far the pickup is from their hub.
    comp_hub: str = "C-N4OD"
    # Their advertised rate (2026-12-14): ISK per m3 up to a load size, then an extra they
    # sometimes add for a near-full hull. The second-jump and off-hub charges below still apply.
    # comp_rate_m3 = 0 goes back to the fitted base + per LY estimate.
    comp_rate_m3: float = 160.0
    comp_rate_cap_m3: float = 330_000
    comp_over_cap: float = 0.0
    comp_base: float = 26_000_000
    comp_per_ly: float = 3_200_000
    comp_jump_ly: float = 10.0
    comp_second_jump: float = 25_000_000
    comp_off_base: float = 6_000_000
    comp_off_per_ly: float = 1_550_000
    # Competitor 2, the public rate card (inside Fountain). Comparison only.
    card_split_ly: float = 10.0
    card_rate_near: float = 140.0
    card_rate_far: float = 280.0
    card_min_near: float = 36_750_000
    card_min_far: float = 73_500_000

    def hub_price(self, frm: str, to: str) -> float | None:
        """The fixed price for a run between home and a hub, either direction."""
        ends = _rk(frm, to)
        home = self.home.lower()
        if home not in ends or len(ends) != 2:
            return None
        other = next(iter(ends - {home}))
        return next((p for name, p in self.hub_prices if name.lower() == other), None)


DEFAULTS = Settings()


def days_text(days: float) -> str:
    """7 → "1 week", 14 → "2 weeks", 3 → "3 days": how EVE's contract window names them."""
    d = int(round(days))
    if d and d % 7 == 0:
        return f"{d // 7} week{'s' if d // 7 != 1 else ''}"
    return f"{d} day{'s' if d != 1 else ''}"


def refusal_text(code: str, s: Settings = DEFAULTS) -> str:
    """Why a courier isn't quoted, in words for the customer."""
    if code == "volume":
        return f"A courier is at most {s.courier_max_m3:,.0f} m³. For more, ask for a bulk quote."
    if code == "collateral":
        return f"Collateral is at most {s.courier_max_collateral / 1e9:g}B ISK per contract."
    return code


# ------------------------------------------------------------------ typed numbers

from app.utils import parse_amount, parse_cargo  # noqa: E402,F401 (one reader for the whole app; quoted from here too)


# ------------------------------------------------------------------ loads

def load_class(m3: float, s: Settings = DEFAULTS) -> int:
    """1 to 4: how many economizers had to come off to carry it (0 to 3). More than the
    last limit is still class 4: the caller splits loads before pricing them."""
    for i, limit in enumerate(s.load_limits):
        if m3 <= limit + 1e-6:
            return i + 1
    return len(s.load_limits)


def load_step(m3: float, s: Settings = DEFAULTS) -> float:
    return s.load_steps[load_class(m3, s) - 1]


def economizers_fitted(m3: float, s: Settings = DEFAULTS) -> int:
    return len(s.load_limits) - load_class(m3, s)


def split_loads(m3: float, s: Settings = DEFAULTS) -> list[float]:
    """A pickup as hull-loads: full holds, then what is left. 500k -> [343,703, 156,297]."""
    cap = s.load_limits[-1]
    if m3 <= 0:
        return []
    full = int((m3 + 1e-6) // cap)
    rest = m3 - full * cap
    return [cap] * full + ([rest] if rest > 1e-6 else [])


# ------------------------------------------------------------------ the two competitors

@dataclass(frozen=True)
class Route:
    """One loaded run. `ly` is the straight distance pickup -> drop (what the competitor's
    prices were fitted against); `hub_to_pickup_ly` is how far the competitor's own hub is
    from the farther end of the run, used only when the run does not touch their hub. Either
    end, so a route prices the same both ways, as theirs does."""
    frm: str
    to: str
    ly: float
    hub_to_pickup_ly: float = 0.0


def competitor_price(route: Route, saved: dict | None = None,
                     s: Settings = DEFAULTS, m3: float | None = None) -> tuple[float, str]:
    """(their price, 'quote' | 'estimate'). A real quote on file for the route always wins.
    Otherwise their advertised rate per m3 for this load (when the load is known and a rate
    is set), else the fitted base + per LY; plus the second-jump and off-hub charges."""
    fee = (saved or {}).get(_rk(route.frm, route.to))
    if fee:
        return float(fee), "quote"
    return competitor_model(route, m3, s), "estimate"


def competitor_model(route: Route, m3: float | None, s: Settings = DEFAULTS) -> float:
    """What the model says they charge for this load on this route (no quote on file)."""
    if s.comp_rate_m3 and m3:
        price = s.comp_rate_m3 * m3 + (s.comp_over_cap if m3 > s.comp_rate_cap_m3 + 1e-6 else 0.0)
    else:
        price = s.comp_base + s.comp_per_ly * route.ly
    if route.ly > s.comp_jump_ly + 1e-9:
        price += s.comp_second_jump
    if s.comp_hub.lower() not in _rk(route.frm, route.to):
        price += s.comp_off_base + s.comp_off_per_ly * route.hub_to_pickup_ly
    return price


def rate_card_price(ly: float, m3: float, s: Settings = DEFAULTS) -> float:
    """Competitor 2: a rate per m3 with a minimum, doubling past the split distance."""
    if ly <= s.card_split_ly + 1e-9:
        return max(m3 * s.card_rate_near, s.card_min_near)
    return max(m3 * s.card_rate_far, s.card_min_far)


# ------------------------------------------------------------------ a quote

@dataclass
class Quote:
    kind: str                                   # 'courier' | 'bulk'
    price: float = 0.0                          # what the haul costs, before the collateral fee
    collateral_fee: float = 0.0
    collateral: float = 0.0                     # what the fee was worked out on
    rule: str = RULE_UNDERCUT
    refusal: str = ""                           # why no price is given (rule == 'refused')
    target: float = 0.0                         # the undercut price, with load class
    floor: float = 0.0                          # fuel + minimum profit
    fuel: float = 0.0
    competitor: float = 0.0
    competitor_source: str = "estimate"         # 'quote' | 'estimate' | 'mixed'
    rate_card: float = 0.0
    load_class: int = 1
    step: float = 0.0
    discount: float = 0.0                       # the customer's own, as a fraction
    list_price: float = 0.0                     # the price before that discount (0 when there is none)
    m3: float = 0.0
    flags: list[str] = field(default_factory=list)
    loads: list[dict] = field(default_factory=list)   # bulk: one row per hull-load
    terms: dict = field(default_factory=dict)         # the settings this price was built from (for the breakdown)

    @property
    def collateral_steps(self) -> list[dict]:
        """The fee worked out, for the customer: the rate on the full collateral, the free part
        taken off, then the rate on what's left (the charge). [{text, isk, struck}]; one step when
        nothing is free, none without a rate or collateral."""
        rate, free = self.terms.get("collateral_rate", 0) or 0, self.terms.get("collateral_free", 0) or 0
        if not rate or not self.collateral:
            return []
        r = f"{rate * 100:g}%"
        if not free:
            return [{"text": f"{r} on {short_isk(self.collateral)}", "isk": self.collateral_fee, "struck": False}]
        taken = min(free, self.collateral)
        return [{"text": f"{r} on {short_isk(self.collateral)}", "isk": self.collateral * rate, "struck": True},
                {"text": f"−{short_isk(taken)} free", "isk": None, "struck": False},
                {"text": f"{r} on {short_isk(self.collateral - taken)}", "isk": self.collateral_fee, "struck": False}]

    @property
    def collateral_note(self) -> str:
        """The fee worked out on one line, plain text: "0.5% on 10b − 5b free = 0.5% on 5b"."""
        st = self.collateral_steps
        if not st:
            return ""
        return st[0]["text"] if len(st) == 1 else f"{st[0]['text']} − {st[1]['text'][1:]} = {st[2]['text']}"

    def collateral_md(self) -> str:
        """The same for Discord: the full charge struck through, the free part, then the charge."""
        out = []
        for x in self.collateral_steps:
            isk = "" if x["isk"] is None else f" = {x['isk']:,.0f} ISK"
            out.append(f"~~{x['text']}{isk}~~" if x["struck"] else (f"{x['text']}{isk}" if x["isk"] is None else f"**{x['text']}{isk}**"))
        return "\n".join(out)

    @property
    def cherry_rate(self) -> bool:
        """Priced at Cherry's flat hub rate."""
        return self.rule == RULE_HUB

    @property
    def total(self) -> float:
        return self.price + self.collateral_fee

    @property
    def profit(self) -> float:
        return self.price - self.fuel

    @property
    def vs_competitor(self) -> float:
        """Signed share: -0.10 = ten percent under them."""
        return self.price / self.competitor - 1 if self.competitor else 0.0

    @property
    def vs_rate_card(self) -> float:
        return self.price / self.rate_card - 1 if self.rate_card else 0.0

    def snapshot(self) -> dict:
        """What is frozen with the job: the three prices, the gaps and how the price was
        reached. Private: nothing here is for the customer except `price` and the fee."""
        d = asdict(self)
        d.update(total=self.total, profit=self.profit,
                 vs_competitor=round(self.vs_competitor, 4), vs_rate_card=round(self.vs_rate_card, 4))
        return d


FLAG_HUB_UNDER_FLOOR = "HUB_PRICE_UNDER_FLOOR"
FLAG_OVER_COMPETITOR = "OVER_COMPETITOR"
FLAG_DISCOUNT_CAPPED = "DISCOUNT_STOPPED_AT_FLOOR"


def home_to_home(route: "Route", s: Settings = DEFAULTS) -> bool:
    """Pickup and drop are both the home system."""
    home = s.home.strip().lower()
    return route.frm.strip().lower() == home and route.to.strip().lower() == home


def _settle(target: float, floor: float, competitor: float) -> tuple[float, str]:
    """The price and the rule that set it."""
    if target >= floor:
        return target, RULE_UNDERCUT
    return floor, (RULE_LIFTED if floor <= competitor + 0.5 else RULE_FLOOR)


def _discounted(q: Quote, discount: float) -> None:
    """The customer's own discount, never below the floor."""
    if discount <= 0:
        return
    q.discount = discount
    q.list_price = q.price
    cut = q.price * (1 - discount)
    if cut < q.floor:
        cut = min(q.price, q.floor)
        q.flags.append(FLAG_DISCOUNT_CAPPED)
    q.price = cut


def courier_quote(route: Route, m3: float, fuel_isk: float, *, collateral: float = 0.0,
                  tier: str = TIER_INITIATIVE, discount: float = 0.0,
                  saved: dict | None = None, s: Settings = DEFAULTS) -> Quote:
    """One courier. `fuel_isk` is the fuel for the standalone round trip from home: out to
    the pickup, the loaded run and the way home (the planner supplies it)."""
    q = Quote(kind="courier", m3=m3, fuel=fuel_isk)
    q.competitor, q.competitor_source = competitor_price(route, saved, s, m3)
    q.rate_card = rate_card_price(route.ly, m3, s)
    if m3 > s.courier_max_m3 + 1e-6:
        q.rule, q.refusal = RULE_REFUSED, "volume"
        return q
    if collateral > s.courier_max_collateral + 1e-6:
        q.rule, q.refusal = RULE_REFUSED, "collateral"
        return q
    q.load_class, q.step = load_class(m3, s), load_step(m3, s)
    q.target = q.competitor * (1 - s.undercut) * (1 + q.step)
    q.floor = fuel_isk + s.min_profit
    q.terms = {"undercut": s.undercut, "min_profit": s.min_profit, "collateral_free": s.collateral_free,
               "collateral_rate": s.collateral_rate}
    hub = s.hub_price(route.frm, route.to) if tier == TIER_CHERRY else None
    free = s.collateral_free
    if home_to_home(route, s):
        q.price, q.rule = m3 * s.local_rate, RULE_LOCAL        # a flat rate: no jumps, no floor, no discount
        q.floor, q.target, q.fuel = 0.0, q.price, 0.0
        q.terms.update(local_rate=s.local_rate)
        free = s.collateral_free
    elif m3 < s.small_max_m3 - 1e-6:
        # Everyone, Cherry included: a blockade runner takes it, so there is no fuel to cover.
        q.price, q.rule = s.small_price, RULE_SMALL
        q.floor, q.fuel = 0.0, 0.0
        q.terms.update(small_max_m3=s.small_max_m3, small_collateral_free=s.small_collateral_free)
        free = s.small_collateral_free
    elif hub is not None:
        q.price, q.rule = hub, RULE_HUB
        free = s.cherry_collateral_free
        if hub < q.floor:
            q.flags.append(FLAG_HUB_UNDER_FLOOR)       # shown to the owner; the price stands
    else:
        q.price, q.rule = _settle(q.target, q.floor, q.competitor)
        if q.rule == RULE_FLOOR:
            q.flags.append(FLAG_OVER_COMPETITOR)
        _discounted(q, discount)
    q.terms["collateral_free"] = free
    q.collateral = collateral
    q.collateral_fee = max(0.0, collateral - free) * s.collateral_rate
    return q


def short_isk(v: float) -> str:
    """10,000,000,000 -> "10b", 2,500,000,000 -> "2.5b", 750,000,000 -> "750m"."""
    for n, u in ((1e12, "t"), (1e9, "b"), (1e6, "m"), (1e3, "k")):
        if abs(v) >= n:
            return f"{v / n:,.2f}".rstrip("0").rstrip(".") + u
    return f"{v:,.0f}"


@dataclass(frozen=True)
class Pickup:
    """One pickup system of a bulk job and what waits there."""
    route: Route
    m3: float


def one_time(q: Quote, share: float | None) -> None:
    """Your one-time discount on a job, off the finished quote. Set by hand for this job, so
    nothing holds it back: not the floor, not a fixed hub price. The reprocessing tax you paid
    for the customer isn't part of your price and stays whole."""
    share = min(max(share or 0.0, 0.0), 1.0)
    q.terms["job_base"], q.terms["job_discount"] = q.price, share
    q.price -= (q.price - (q.terms.get("reprocess_tax") or 0.0)) * share


def bulk_quote(pickups: list[Pickup], plan_fuel_isk: float, *, discount: float = 0.0,
               saved: dict | None = None, tier: str = TIER_INITIATIVE, s: Settings = DEFAULTS) -> Quote:
    """A bulk job: every hull-load priced as its own courier, plus handling. `plan_fuel_isk`
    is the real plan's fuel: out from home once, hub-and-back for each load, home once.

    Cherry Defence Shipyards: a load between home and a hub (either way) costs that hub's fixed
    price, as the same load would as a courier: no load class, no handling, no floor, no
    discount. Other loads (hub to hub, anywhere else) use the formula."""
    q = Quote(kind="bulk", fuel=plan_fuel_isk, rule=RULE_BULK)
    sources = set()
    for p in pickups:
        hub = s.hub_price(p.route.frm, p.route.to) if tier == TIER_CHERRY else None
        for vol in split_loads(p.m3, s):
            comp, source = competitor_price(p.route, saved, s, vol)          # each load at its own size
            step = 0.0 if hub is not None else load_step(vol, s)
            price = hub if hub is not None else comp * (1 - s.undercut) * (1 + step)
            q.loads.append({"from": p.route.frm, "to": p.route.to, "ly": round(p.route.ly, 3), "m3": vol,
                            "load_class": load_class(vol, s), "step": step, "competitor": comp,
                            "competitor_source": source, "rate_card": rate_card_price(p.route.ly, vol, s),
                            "price": price, "hub": hub is not None})
            sources.add(source)
    q.m3 = sum(ld["m3"] for ld in q.loads)
    q.competitor = sum(ld["competitor"] for ld in q.loads)
    q.rate_card = sum(ld["rate_card"] for ld in q.loads)
    q.competitor_source = sources.pop() if len(sources) == 1 else ("mixed" if sources else "estimate")
    q.load_class = max((ld["load_class"] for ld in q.loads), default=1)
    fixed = sum(ld["price"] for ld in q.loads if ld["hub"])
    formula = [ld for ld in q.loads if not ld["hub"]]
    q.target = fixed + sum(ld["price"] for ld in formula) * (1 + s.bulk_handling)
    q.floor = plan_fuel_isk + s.min_profit * len(q.loads)
    q.terms = {"undercut": s.undercut, "min_profit": s.min_profit, "handling": s.bulk_handling}
    if q.loads and not formula:                    # every load at a Cherry hub price: it stands
        q.price, q.rule = q.target, RULE_HUB
        if q.price < q.floor:
            q.flags.append(FLAG_HUB_UNDER_FLOOR)
        return q
    if q.target >= q.floor:
        q.price = q.target
    else:
        q.price, q.rule = q.floor, RULE_FLOOR
        if q.floor > q.competitor + 0.5:
            q.flags.append(FLAG_OVER_COMPETITOR)
    _discounted(q, discount)
    return q


def local_bulk_quote(m3: float, *, s: Settings = DEFAULTS) -> Quote:
    """A bulk job with every pickup in the destination's own system: freighter work between
    structures, no jumps. The single-system rate per m³; no fuel, no floor, no competitor
    (nobody quotes in-system moves) and, like the home-system courier rate, no discount."""
    q = Quote(kind="bulk", m3=m3, rule=RULE_LOCAL, price=m3 * s.local_rate)
    q.target = q.price                        # the freighter loads are planned apart (freighters.plans)
    q.terms = {"local_rate": s.local_rate}
    return q


# ------------------------------------------------------------------ paid up front

def upfront_check(reward: float, standard_price: float, added_fuel_isk: float, *,
                  tolerant: bool = False, s: Settings = DEFAULTS) -> dict:
    """A haul the customer already paid for. Two questions: does the reward cover what the
    job adds to tonight's fuel, and how does it compare with what the quote would have been?
    `owed` is what to ask for on the return contract (0 when within a tolerant customer's
    margin, or when they paid enough)."""
    shortfall = max(0.0, standard_price - reward)
    share = shortfall / standard_price if standard_price > 0 else 0.0
    within = tolerant and share <= s.upfront_tolerance + 1e-9
    return {"reward": reward, "standard_price": standard_price,
            "profit": reward - added_fuel_isk, "loses_money": reward < added_fuel_isk,
            "shortfall": shortfall, "shortfall_share": round(share, 4),
            "over": max(0.0, reward - standard_price),
            "flagged": shortfall > 0.5 and not within,
            "owed": 0.0 if within else shortfall}


# ------------------------------------------------------------------ fuel for a standalone run

def standalone_fuel_isk(out_ly: float, loaded_ly: float, back_ly: float, m3: float, *,
                        hull_fuel_per_ly: float, economizer_saving: float, isotope_price: float,
                        s: Settings = DEFAULTS) -> float:
    """Fuel for one hull flying home -> pickup (empty), pickup -> drop (loaded, with as many
    economizers as the load leaves room for), drop -> home (empty). Empty legs fly with all
    three economizers. Distances are what is actually flown, midpoints included."""
    from app.services.jump import economizer_factor
    empty = hull_fuel_per_ly * economizer_factor(economizer_saving, len(s.load_limits) - 1)
    loaded = hull_fuel_per_ly * economizer_factor(economizer_saving, economizers_fitted(m3, s))
    return ((out_ly + back_ly) * empty + loaded_ly * loaded) * isotope_price


# ------------------------------------------------------------------ settings and the map

_TUPLES = ("load_limits", "load_steps", "hubs")


def load_settings(db) -> Settings:
    """The owner's values over the defaults. Unknown or broken entries are ignored, so a
    bad save can never stop a quote."""
    from app.services.jump import _get_json
    raw = _get_json(db, SETTINGS_KEY, {}) or {}
    known = {f: getattr(DEFAULTS, f) for f in DEFAULTS.__dataclass_fields__}
    changes = {}
    for key, value in raw.items():
        if key not in known:
            continue
        try:
            if key == "hub_prices":
                changes[key] = tuple((str(n), float(p)) for n, p in value)
            elif key in _TUPLES:
                cast = str if key == "hubs" else float
                value = tuple(cast(v) for v in value)
                if key != "hubs" and len(value) != len(known[key]):
                    continue                     # the classes and their steps must line up
                changes[key] = value
            else:
                changes[key] = type(known[key])(value)
        except (TypeError, ValueError):
            continue
    return replace(DEFAULTS, **changes)


def save_settings(db, s: Settings) -> None:
    """Store only what differs from the defaults, so a later change of default still
    reaches everyone who never touched that value."""
    from app.services.jump import _set_json
    diff = {k: (list(map(list, v)) if k == "hub_prices" else list(v) if isinstance(v, tuple) else v)
            for k, v in asdict(s).items() if v != getattr(DEFAULTS, k)}
    _set_json(db, SETTINGS_KEY, diff)


def saved_competitor_quotes(db) -> dict:
    """Real quotes on file, by route (the newest for each), from the competitor table."""
    from app.services.hauling_v2 import competitors
    return competitors.saved_map(db)


def route_between(db, frm: str, to: str, s: Settings = DEFAULTS) -> Route | None:
    """The route between two systems by name, with the distances the competitor estimate
    needs. None when either system is unknown."""
    from app.services import jump
    a, b = jump.find_system(db, frm), jump.find_system(db, to)
    if a is None or b is None:
        return None
    hub = jump.find_system(db, s.comp_hub)
    # The competitor charges a route the same in both directions (AC2E-3 <-> MN5N-X: 66.3M either way), so
    # the off-hub charge is measured to the farther end, not to whichever is the pickup.
    off = max(jump.ly(hub, a), jump.ly(hub, b)) if hub is not None else 0.0
    return Route(a.name, b.name, jump.ly(a, b), off)


# ------------------------------------------------------------------ the price, explained

def explain(q: "Quote") -> dict:
    """Why the price is what it is, step by step, for the owner: {"rows": [...], "verdict": "..."}.
    Each row is a label, an operation on the running figure (op), the figure after it (amount),
    a note, and the setting that moves it (lever). Pure: it reads only the quote."""
    t = q.terms or {}
    rows: list[dict] = []

    def row(label, amount, op="", note="", lever="", final=False):
        rows.append({"label": label, "amount": amount, "op": op, "note": note, "lever": lever, "final": final,
                     "per_m3": amount / q.m3 if q.m3 else None})

    if q.refusal:
        return {"rows": [], "verdict": "", "loads": [], "model": {}}
    pct = lambda x: f"{x * 100:+g}%".replace("-", "−")  # noqa: E731
    src = {"quote": "a real quote on file", "estimate": "the fitted estimate", "mixed": "quotes and estimates"}
    if q.rule == RULE_LOCAL:
        row("Single system" if q.kind == "bulk" else "Home system", q.price,
            note=f"{q.m3:,.0f} m³ × {t.get('local_rate', 0):g} ISK: no jumps, no floor", lever="Home-system rate")
    elif q.rule == RULE_HUB:
        n = len(q.loads)
        row("Hub price", q.price, note=(f"CDSY: {n} load{'s' if n != 1 else ''} × the fixed price between home and the hub"
                                        if q.kind == "bulk" else "fixed price between home and the hub"), lever="Hub prices")
        row("Floor", q.floor, note=f"fuel {q.fuel:,.0f} + minimum profit {t.get('min_profit', 0):,.0f}; shown, not applied", lever="Minimum profit")
    elif q.rule == RULE_SMALL:
        row("Small courier", q.price, note=f"under {t.get('small_max_m3', 0):,.0f} m³: one fixed price for everyone, no fuel", lever="Small courier price")
    elif q.kind == "bulk":
        row("Competitor, load by load", q.competitor, note=f"sum of what they would charge for each load ({src.get(q.competitor_source, '')})",
            lever="Competitor quotes")
        fixed = sum(ld["price"] for ld in q.loads if ld.get("hub"))
        row("Undercut and load classes", sum(ld["price"] for ld in q.loads if not ld.get("hub")),
            op=pct(-t.get("undercut", 0)), note="each load priced as its own courier", lever="Undercut %")
        if fixed:
            row("CDSY hub loads", fixed, note="home ↔ hub loads at the fixed price; added after handling", lever="Hub prices")
        row("Bulk handling", q.target, op=pct(t.get("handling", 0)), note="collection and sorting, on the sum", lever="Bulk handling %")
        row("Floor", q.floor, note=f"fuel {q.fuel:,.0f} + {t.get('min_profit', 0):,.0f} × {len(q.loads)} loads", lever="Minimum profit")
    else:
        row("Competitor", q.competitor, note=src.get(q.competitor_source, ""), lever="Competitor quotes")
        row("Undercut", q.competitor * (1 - t.get("undercut", 0)), op=pct(-t.get("undercut", 0)), lever="Undercut %")
        row(f"Load class {q.load_class}", q.target, op=pct(q.step), note="a fuller hold means fewer economizers", lever="Load steps")
        row("Floor", q.floor, note=f"fuel {q.fuel:,.0f} + minimum profit {t.get('min_profit', 0):,.0f}", lever="Minimum profit")
    if q.discount:
        row("List price", q.list_price)
        row("Customer discount", q.price, op=pct(-q.discount), lever="Customer discount")
    if t.get("job_discount"):
        row("Before discount", t["job_base"])
        row("One-time discount", q.price, op=pct(-t["job_discount"]), note="this job only")
    row("Price", q.price, final=True)
    if q.collateral_fee:
        row("Collateral fee", q.collateral_fee, note=q.collateral_note, lever="Collateral fee %")
        row("Total to the customer", q.total, final=True)
    verdict = ""
    if q.competitor and q.rule in (RULE_UNDERCUT, RULE_LIFTED, RULE_FLOOR, RULE_BULK):
        gap = q.target / q.competitor - 1
        side = "above" if gap > 0.0005 else "below" if gap < -0.0005 else "level with"
        verdict = f"The formula alone lands {abs(gap) * 100:.1f}% {side} the competitor"
        if q.rule in (RULE_FLOOR, RULE_LIFTED):
            verdict += f"; the floor (fuel plus minimum profit) then lifted it to {q.price:,.0f}"
        verdict += "."
    formula = q.rule in (RULE_UNDERCUT, RULE_LIFTED, RULE_FLOOR, RULE_BULK)
    loads = [{**ld, "you": ld["price"] * (1 if ld.get("hub") else 1 + t.get("handling", 0))} for ld in q.loads]
    model = {"kind": q.kind, "formula": formula, "m3": q.m3, "fuel": q.fuel, "floor": q.floor, "price": q.price,
             "competitor": q.competitor, "undercut": t.get("undercut", 0), "handling": t.get("handling", 0),
             "discount": q.discount, "fee": q.collateral_fee,
             "loads": [[ld["competitor"], ld["step"]] for ld in q.loads] or [[q.competitor, q.step]]}
    return {"rows": rows, "verdict": verdict, "loads": loads, "model": model}
