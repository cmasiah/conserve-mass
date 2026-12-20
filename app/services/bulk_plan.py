"""Jump fatigue and item volumes, shared by the Hauling v2 planner, the jump finder and the
bulk job pages.

Jump fatigue (CCP's rules; JFs count 10% of the distance): fatigue becomes
max(10 x (1 + LY), fatigue x (1 + LY)) minutes, capped at 5 h; the cooldown is
max(1 + LY, fatigue before / 10) minutes, capped at 30. Fatigue counts down in real time.
"""
JF_FATIGUE = 0.1         # JFs: 90% less effective distance for fatigue
FATIGUE_CAP = 300.0      # minutes (5 hours)
COOLDOWN_CAP = 30.0
VOLUMES_KEY = "bulk:volumes"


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
    for tid in sorted(t for t in type_ids if not cache.get(t))[:200]:   # new ones, and any ESI didn't answer before
        try:
            info = await esi.get(f"/universe/types/{tid}")
        except Exception:  # noqa: BLE001 — unknown volume: falls back to the contract's
            continue
        v = float(info.get("packaged_volume") or info.get("volume") or 0)
        if v:
            cache[tid] = v
    with session_scope() as db:
        _set_json(db, VOLUMES_KEY, {str(k): v for k, v in cache.items()})
        db.commit()
    return cache
