"""Window build: a whole build staged for a hub that only opens in a short window (L-A5XP's
15 minutes at the start of each month-long lockdown).

You pick the hub, when the window opens and which items run there (the top product, its
components, or both). Everything under them is built at home as usual. The engine already
plans those items in the window hub (mfg.window_of), so the hauls into its structure, the
hand-overs into each builder's hangar and the job fees there come from the normal plan.
This module lays it out as one checklist so nothing is missed on the day:

  1. Home builds: done before the window opens?
  2. Hauls into the window structure (and what's already there)
  3. Each builder's hangar: hand-overs in the window structure
  4. Blueprints to bring, slots free, every job under 30 days, ISK for the fees
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.services import mfg_calc as calc

WINDOW_DAYS = 30


def parse_at(s: str) -> datetime | None:
    """'2026-12-15T18:00' (EVE time, UTC) -> aware datetime."""
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.strip().replace("Z", ""))
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def candidates(res, cmp_rows: list[dict], hub: int) -> list[dict]:
    """Every manufacturing item in the build, with what running it in the window hub saves
    against your build hub (fee and materials), and runs one slot fits in 30 days there."""
    by_t = {c["type_id"]: c for c in cmp_rows}
    finals = {st.type_id for st in res.before.steps if st.row is not None}
    picked = set((res.window or {}).get("items") or [])
    out = []
    seen = set()
    for st in sorted(res.before.steps, key=lambda s: (s.depth, res.names.get(s.type_id, ""))):
        if st.recipe.activity != "manufacturing" or st.type_id in seen:
            continue
        seen.add(st.type_id)
        c = by_t.get(st.type_id) or {}
        opts = c.get("options") or []
        win = next((o for o in opts if o["system_id"] == hub), None)
        home = next((o for o in opts if o["default"]), None)
        save = (home["cost"] - win["cost"]) if (win and home) else None
        out.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)),
                    "runs": st.runs, "depth": st.depth, "top": st.type_id in finals,
                    "on": st.type_id in picked, "save": save,
                    "save_each": (save / (st.runs * st.recipe.units_per_run)) if save is not None and st.runs else None,
                    "runs_30d": win["runs_30d"] if win else 0, "structure": bool(win and win["structure"])})
    return out


def plan(res, slots, handover: dict, cmp_rows: list[dict], hub_name: str, home_label: str,
         now: datetime | None = None, coverage: list[dict] | None = None) -> dict | None:
    w = res.window
    if not w:
        return None
    now = now or datetime.now(timezone.utc)
    at = parse_at(w.get("at") or "")
    items = set(w["items"])
    site = None
    steps = [st for st in res.plan.steps if st.type_id in items and st.recipe.activity == "manufacturing"]
    if steps:
        site = (res.item_site or {}).get(steps[0].type_id)
    wsteps_all = [st for st in res.before.steps if st.type_id in items and st.recipe.activity == "manufacturing"]

    # Who runs each window job, and how long it takes them.
    jobs_by_t: dict[int, list[dict]] = {}
    per_char: dict[int, dict] = {}
    for b in slots.builders if slots else []:
        for j in b.jobs:
            if j["type_id"] not in items:
                continue
            cid = b.character.character_id
            jobs_by_t.setdefault(j["type_id"], []).append({**j, "who": b.character.name, "cid": cid})
            pc = per_char.setdefault(cid, {"name": b.character.name, "jobs": 0, "fees": 0.0,
                                           "slots": b.capacity.get("manufacturing", 0), "home": b.home,
                                           "longest": 0.0})
            pc["jobs"] += 1
            pc["longest"] = max(pc["longest"], j["seconds"])
    rows = []
    fee_total = 0.0
    for st in wsteps_all:
        fee = st.fee.total if st.fee else 0.0
        fee_total += fee
        js = jobs_by_t.get(st.type_id, [])
        runs_all = sum(j["runs"] for j in js) or st.runs
        for j in js:
            per_char[j["cid"]]["fees"] += fee * j["runs"] / runs_all
        longest = max((j["seconds"] for j in js), default=st.seconds)
        per_run = (longest / max(1, max((j["runs"] for j in js), default=st.runs)))
        rows.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)),
                     "runs": st.runs, "jobs": len(st.jobs), "fee": fee, "made": st.runs * st.recipe.units_per_run,
                     "builders": js, "longest": longest, "fits": longest <= WINDOW_DAYS * 86400,
                     "runs_30d": int(WINDOW_DAYS * 86400 // per_run) if per_run else 0,
                     "unassigned": not js, "top": st.row is not None})
    unassigned = [u for u in (slots.unassigned if slots else []) if u["type_id"] in items]

    # Home: everything not in the window, made before it opens.
    home_secs = 0.0
    if slots:
        ends = [j["end"] for b in slots.builders for j in b.jobs if j["type_id"] not in items]
        home_secs = max(ends, default=0.0)
    left = (at - now).total_seconds() if at else None

    hauls_in = [h for h in res.hauls if site and h["to_site"] == site]
    hauls_out = [h for h in res.hauls if site and h["site_id"] == site]
    hands = [m for m in (handover or {}).get("moves") or [] if site and m["site"] == site]
    # Everything the window jobs take, and where it comes from.
    need: dict[int, int] = {}
    for st in steps:
        for m, q in st.materials.items():
            need[m] = need.get(m, 0) + q
    hauled: dict[int, int] = {}
    for h in hauls_in:
        for r in h["items"]:
            hauled[r["type_id"]] = hauled.get(r["type_id"], 0) + r["qty"]
    made_home = {st.type_id for st in res.plan.steps if st.type_id not in items}
    pack = []
    for t, n in sorted(need.items(), key=lambda kv: res.names.get(kv[0], "")):
        h = min(n, hauled.get(t, 0))
        bought = res.plan.buy.get(t, 0)
        pack.append({"type_id": t, "name": res.names.get(t, str(t)), "qty": n, "hauled": h,
                     "made": t in made_home, "buy": t in res.plan.buy and bought > 0,
                     "there": max(0, n - h - (bought if t in res.plan.buy else 0))})
    # Window-hub blueprints: they have to be in the structure too.
    bps = []
    cov = {d["blueprint_type_id"]: d for d in coverage or []}
    for st in wsteps_all:
        d = cov.get(st.recipe.blueprint_type_id)
        bps.append({"type_id": st.recipe.blueprint_type_id, "name": res.names.get(st.recipe.blueprint_type_id)
                    or res.names.get(st.type_id, "") + " Blueprint", "runs": st.runs,
                    "copies": 0 if st.bpo else len(st.jobs), "bpo": st.bpo,
                    "status": d["status"] if d else "", "for": res.names.get(st.type_id, "")})
    m3_in = sum(h["m3"] for h in hauls_in)
    checks = []

    def chk(ok, title, text, go=None):
        checks.append({"ok": ok, "title": title, "text": text, "go": go})
    chk(bool(site), "Window structure", (f"Jobs run in {hub_name}'s structure marked Manufacturing."
                                         if site else f"Mark a Manufacturing structure in {hub_name} "
                                         "(Settings › hubs), and use watched stock with a build structure, "
                                         "so hauls can be planned."))
    chk(bool(at), "Window time", (f"Opens {at:%Y-%m-%d %H:%M} EVE." if at else "Set when the window opens."))
    if at and left is not None:
        chk(home_secs <= left, "Home builds done in time",
            f"Home builds take about {_dur(home_secs)}; the window opens in {_dur(max(0, left))}."
            if left > 0 else "The window time has passed: set the next one.", "plan")
    chk(not unassigned and all(not r["unassigned"] for r in rows), "Someone builds every window job",
        "Every window job has a builder." if not unassigned else
        f"{len(unassigned)} job{'s' if len(unassigned) != 1 else ''} with no builder: "
        + "; ".join(f"{n} ({why})" + (f" ×{k}" if k > 1 else "") for (n, why), k in _count(unassigned)[:4]), "plan")
    over = [pc for pc in per_char.values() if pc["slots"] and pc["jobs"] > pc["slots"]]
    chk(not over, "Slots at the window",
        "Each builder has a slot for every window job." if not over else
        "; ".join(f"{pc['name']}: {pc['jobs']} jobs, {pc['slots']} slots" for pc in over)
        + ". Jobs past the slots wait for the next window.", "plan")
    long_ = [r for r in rows if not r["fits"]]
    chk(not long_, f"Every job fits in {WINDOW_DAYS} days",
        "All window jobs finish inside the lockdown." if not long_ else
        "; ".join(f"{r['name']}: {_dur(r['longest'])} (≤ {r['runs_30d']} runs fit)" for r in long_[:4]), "window")
    chk(True, f"Haul in: {len(hauls_in)} haul{'s' if len(hauls_in) != 1 else ''}",
        (f"{m3_in:,.0f} m³ into {hub_name}; each is a task." if hauls_in else "Nothing to haul in yet."), "haul")
    chk(not hands, "Materials in the builders' hangars",
        "Every builder can reach their materials there." if not hands else
        f"{len(hands)} hand-over{'s' if len(hands) != 1 else ''} in {hub_name} (tasks made).", "haul")
    bp_short = [b for b in bps if b["status"] in ("short", "missing")]
    chk(not bp_short, "Blueprints",
        f"Bring {len(bps)} blueprint{'s' if len(bps) != 1 else ''} to {hub_name} with the haul." if not bp_short else
        "Short: " + ", ".join(b["name"] for b in bp_short[:4]), "blueprints")
    split = "; ".join(f"{pc['name']} {pc['fees']:,.0f}" for pc in per_char.values())
    chk(True, "ISK for fees", f"{fee_total:,.0f} ISK in job fees at the window" + (f": {split}." if split else "."))
    return {"hub": w["hub"], "hub_name": hub_name, "at": at, "left": left, "site": site, "home_label": home_label,
            "rows": rows, "per_char": sorted(per_char.values(), key=lambda p: (-p["jobs"], p["name"])),
            "fee_total": fee_total, "hauls_in": hauls_in, "hauls_out": hauls_out, "hands": hands, "pack": pack,
            "m3_in": m3_in, "bps": bps, "checks": checks, "home_secs": home_secs,
            "ready": all(c["ok"] for c in checks)}


def _count(unassigned: list[dict]) -> list[tuple[tuple[str, str], int]]:
    out: dict[tuple[str, str], int] = {}
    for u in unassigned:
        k = (u["name"], u["why"])
        out[k] = out.get(k, 0) + 1
    return list(out.items())


def _dur(s: float) -> str:
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    return (f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m")
