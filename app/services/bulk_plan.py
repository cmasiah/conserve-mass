"""Jump-freighter fits, jump fatigue, item volumes and haul pricing, shared by the haul
planner (haul_plan) and the bulk job pages.

Fits: 0 to 3 ORE expanders, the other low slots economizers (empty legs fly on 3
economizers). Jump fatigue (CCP's rules; JFs count 10% of the distance): fatigue becomes
max(10 x (1 + LY), fatigue x (1 + LY)) minutes, capped at 5 h; the cooldown is
max(1 + LY, fatigue before / 10) minutes, capped at 30. Fatigue counts down in real time.
Docking, loading and refitting take STOP_MIN minutes.
"""
from dataclasses import dataclass

from app.services.jump import BONUS_DEFAULTS, LOW_SLOTS, Profile, economizer_factor

STOP_MIN = 5.0           # minutes to dock, load or unload, refit and undock
JF_FATIGUE = 0.1         # JFs: 90% less effective distance for fatigue
FATIGUE_CAP = 300.0      # minutes (5 hours)
COOLDOWN_CAP = 30.0
VOLUMES_KEY = "bulk:volumes"
PRICING_KEYS = {"isk_per_jump": ("bulk:isk_per_jump", 0.0), "risk_pct": ("bulk:risk_pct", 0.0)}
LADDER = (15, 25, 50, 100)


@dataclass
class Fit:
    ore: int                  # ORE expanders fitted
    econ: int                 # economizers fitted
    carried: int              # economizers riding in the hold (to refit when empty)
    cap: float                # m3 you can load
    per_ly: float             # isotopes per LY

    @property
    def label(self) -> str:
        if not self.ore:
            return f"{self.econ} economizers"
        bits = [f"{self.ore} ORE expander{'s' if self.ore != 1 else ''}"]
        if self.econ:
            bits.append(f"{self.econ} economizer{'s' if self.econ != 1 else ''}")
        return " + ".join(bits)


def _hulls(p: Profile) -> tuple[float, float]:
    """Cargo and isotopes/LY of the bare hull (after skills, before modules); worked back
    from your numbers when you overrode them on Pilots & ships."""
    b = p.bonus or BONUS_DEFAULTS
    cargo = p.hull_cargo
    if not cargo or "cargo_m3" in p.overridden:
        cargo = p.cargo_m3 / ((1 + b["ore_expander_cargo"]) ** p.ore
                              * (1 + b["t2_expander_cargo"]) ** p.t2)
    fuel = p.hull_fuel
    if not fuel or "fuel_per_ly" in p.overridden:
        fuel = p.fuel_per_ly / economizer_factor(b["economizer_fuel"], p.economizers)
    return cargo, fuel


def fits(p: Profile) -> list[Fit]:
    """Loaded fits from 0 to 3 ORE expanders, the other lows economizers."""
    b = p.bonus or BONUS_DEFAULTS
    cargo, fuel = _hulls(p)
    vol = b.get("economizer_volume", BONUS_DEFAULTS["economizer_volume"])
    out = []
    for k in range(LOW_SLOTS + 1):
        cap = cargo * (1 + b["ore_expander_cargo"]) ** k - k * vol
        out.append(Fit(k, LOW_SLOTS - k, k, max(0.0, cap),
                       fuel * economizer_factor(b["economizer_fuel"], LOW_SLOTS - k)))
    return out


def empty_fit(p: Profile) -> Fit:
    return fits(p)[0]


def smallest_fit(p: Profile, m3: float) -> Fit:
    opts = fits(p)
    return next((f for f in opts if f.cap + 1e-6 >= m3), opts[-1])


def jump_fatigue(fatigue: float, ly: float) -> tuple[float, float]:
    """(cooldown, fatigue after) in minutes for a JF jump of `ly` with `fatigue` now."""
    eff = 1 + ly * JF_FATIGUE
    cooldown = min(COOLDOWN_CAP, max(eff, fatigue / 10))
    return cooldown, min(FATIGUE_CAP, max(10 * eff, fatigue * eff))


async def fill_unit_volumes(type_ids: set[int]) -> dict[int, float]:
    """Packaged m3 per unit by type id (ESI /universe/types, cached in settings)."""
    from app.db import session_scope
    from app.esi import client as esi
    from app.services.jump import _get_json, _set_json
    with session_scope() as db:
        cache = {int(k): v for k, v in _get_json(db, VOLUMES_KEY, {}).items()}
    for tid in sorted(type_ids - set(cache)):
        try:
            info = await esi.get(f"/universe/types/{tid}")
        except Exception:  # noqa: BLE001 — unknown volume: falls back to the contract's
            continue
        cache[tid] = float(info.get("packaged_volume") or info.get("volume") or 0)
    with session_scope() as db:
        _set_json(db, VOLUMES_KEY, {str(k): v for k, v in cache.items()})
        db.commit()
    return cache


def pricing_settings(db) -> dict[str, float]:
    from app.models import Setting
    out = {}
    for k, (key, default) in PRICING_KEYS.items():
        row = db.get(Setting, key)
        try:
            out[k] = float(row.value) if row else default
        except ValueError:
            out[k] = default
    return out


def save_pricing(db, isk_per_jump: float, risk_pct: float) -> None:
    from app.models import Setting
    for k, v in (("isk_per_jump", max(0.0, isk_per_jump)), ("risk_pct", max(0.0, min(100.0, risk_pct)))):
        key = PRICING_KEYS[k][0]
        row = db.get(Setting, key) or Setting(key=key, value="0")
        row.value = str(v)
        db.merge(row)


def price_breakdown(db, totals: dict, value: float, m3: float) -> dict:
    """Cost of a tour (fuel at Jita buy + your ISK per jump + a risk share of the cargo
    value) and suggested charges at each markup."""
    from app.services import prices
    from app.services.jump import ISOTOPES
    fuel = {int(k): v for k, v in (totals or {}).get("fuel_by_type", {}).items() if k}
    price = prices.jita_buy(db, set(fuel))
    fuel_isk = sum(v * price.get(k, 0) for k, v in fuel.items())
    s = pricing_settings(db)
    jumps = (totals or {}).get("jumps", 0)
    time_isk = s["isk_per_jump"] * jumps
    risk_isk = s["risk_pct"] / 100 * (value or 0)
    total = fuel_isk + time_isk + risk_isk
    return {"fuel": [(ISOTOPES.get(k, f"Type {k}"), v, v * price.get(k, 0)) for k, v in fuel.items()],
            "fuel_isk": fuel_isk, "fuel_priced": all(k in price for k in fuel),
            "time_isk": time_isk, "risk_isk": risk_isk, "total": total, "jumps": jumps,
            "value": value, "m3": m3,
            "ladder": [{"pct": pct, "charge": total * (1 + pct / 100),
                        "per_m3": total * (1 + pct / 100) / m3 if m3 else 0} for pct in LADDER],
            **s}
