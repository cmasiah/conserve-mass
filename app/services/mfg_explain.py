"""Why the build costs what it costs: the material cost and the job fees taken apart.

Everything here reads a finished mfg.Result (the whole build, as if nothing were on hand)
and explains it: where each bought material's price comes from, how the job quantities
come out of ME, the structure and its rigs, and what every job fee is made of. Pure
arithmetic on the result; no database.
"""
from __future__ import annotations

from app.services import mfg
from app.services import mfg_calc as calc

SEC_LABEL = {"high": "highsec", "low": "lowsec", "null": "nullsec / w-space"}
RIG_LABEL = {"t1": "T1", "t2": "T2", "none": "no"}
ACT_LABEL = {"manufacturing": "Manufacturing", "reaction": "Reaction"}
INDEX_SRC = {"esi": "from ESI", "override": "your own figure (Settings)", "missing": "missing"}


def _pct(x: float) -> str:
    return f"{x * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _fac_key(st: calc.Step) -> tuple:
    f = st.facility
    return (st.recipe.activity, f.name, f.system, f.structure, f.me_rig, f.te_rig, f.tax,
            round(f.cost_index, 8))


def _fac_info(activity: str, f: calc.Facility) -> dict:
    """A structure in plain words: what it is, where, and every bonus it gives."""
    _kind, s_me, s_te, s_cost = f.role()
    sec = (calc.MFG_SEC if activity == "manufacturing" else calc.REACTION_SEC)[f.band]
    rig_base = calc.RIGS.get(f.me_rig, calc.RIGS["none"])[0]
    npc = f.structure == "NPC"
    return {
        "activity": activity, "act_label": ACT_LABEL.get(activity, activity),
        "name": f.name or "—", "system": f.system or "—", "structure": f.structure,
        "npc": npc, "band": SEC_LABEL.get(f.band, f.band), "sec_mult": sec,
        "struct_me": s_me if activity == "manufacturing" else 0.0, "struct_te": s_te,
        "struct_cost": s_cost,
        "me_rig": f.me_rig, "te_rig": f.te_rig, "rig_label": RIG_LABEL.get(f.me_rig, f.me_rig),
        "te_rig_label": RIG_LABEL.get(f.te_rig, f.te_rig),
        "rig_base": rig_base, "rig_me": f.rig_me(activity) if f.rigged else 0.0,
        "rig_me_if": rig_base * sec,           # what the rig gives when it covers the item
        "rigged": f.rigged, "tax": f.tax, "index": f.cost_index,
        "index_src": f.index_src or ("esi" if f.cost_index else "missing"),
        "index_src_label": INDEX_SRC.get(f.index_src or "", f.index_src or ""),
        "scc": f.scc,
        # the share of EIV a job pays here
        "rate": f.cost_index * (1 - s_cost) + f.tax / 100 + f.scc / 100,
    }


def _where(fi: dict) -> str:
    """A structure's name, with its kind and system only where the name doesn't say them."""
    extra = [x for x in (fi["structure"], fi["system"]) if x and x != "—" and x.lower() not in fi["name"].lower()]
    return fi["name"] + (f" ({', '.join(extra)})" if extra else "")


def _modifier(activity: str, me: int, f: calc.Facility, *, no_me=False, no_struct=False,
              rig: float | None = None) -> float:
    """The material modifier with one bonus taken out (or a different rig bonus)."""
    r = f.rig_me(activity) if rig is None else rig
    if activity == "reaction":
        return 1 - r
    _k, s_me, _t, _c = f.role()
    return (1 - (0 if no_me else me) / 100) * (1 - (0 if no_struct else s_me)) * (1 - r)


def explain(res, data: dict | None = None) -> dict:
    """{"materials": {...}, "fees": {...}} for the Costs pop-up."""
    data = data or {}
    plan = res.before
    names = res.names
    price = res.price
    made = {st.type_id for st in plan.steps}
    # Made inputs are worth what they cost to build; bought ones their buying price.
    unit = dict(price)
    unit.update(mfg.build_costs(plan, price, made))

    def nm(t):
        return names.get(t, str(t))

    def cost(mats, jobs, mod):
        return calc.material_cost(mats, jobs, mod, unit)

    # ---------------------------------------------------------------- facilities
    facs: dict[tuple, dict] = {}
    for st in plan.steps:
        k = _fac_key(st)
        if k not in facs:
            facs[k] = _fac_info(st.recipe.activity, st.facility) | {
                "key": len(facs), "steps": 0, "jobs": 0, "eiv": 0.0, "gross": 0.0, "bonus": 0.0,
                "tax_isk": 0.0, "scc_isk": 0.0, "fees": 0.0, "mats": 0.0,
                "save_struct": 0.0, "save_rig": 0.0, "could_rig": 0.0, "t2_more": 0.0,
                "uncovered": []}

    # ---------------------------------------------------------------- steps
    steps = []
    save_me = waste = 0.0
    me_levels: dict[int, int] = {}
    low_me: list[tuple[str, int, float]] = []          # (item, ME, what ME 10 would save)
    moved = set((res.build_in or {}).keys())
    for st in plan.steps:
        act = st.recipe.activity
        f = st.facility
        fi = facs[_fac_key(st)]
        mats_isk = cost(st.recipe.materials, st.jobs, st.modifier)
        s_me = s_struct = s_rig = could = t2_more = 0.0
        if act == "manufacturing":
            s_me = cost(st.recipe.materials, st.jobs, _modifier(act, st.me, f, no_me=True)) - mats_isk
            s_struct = cost(st.recipe.materials, st.jobs, _modifier(act, st.me, f, no_struct=True)) - mats_isk
            me_levels[st.me] = me_levels.get(st.me, 0) + 1
            if st.me < calc.MAX_ME:
                more = mats_isk - cost(st.recipe.materials, st.jobs,
                                       _modifier(act, calc.MAX_ME, f))
                if more > 0:
                    low_me.append((nm(st.type_id), st.me, more))
        if f.rigged and fi["rig_me"]:
            s_rig = cost(st.recipe.materials, st.jobs, _modifier(act, st.me, f, rig=0.0)) - mats_isk
            if f.me_rig == "t1":
                t2 = calc.RIGS["t2"][0] * fi["sec_mult"]
                t2_more = mats_isk - cost(st.recipe.materials, st.jobs, _modifier(act, st.me, f, rig=t2))
        elif not f.rigged and fi["rig_me_if"] and not fi["npc"]:
            could = mats_isk - cost(st.recipe.materials, st.jobs, _modifier(act, st.me, f, rig=fi["rig_me_if"]))
            fam = mfg.MFG_FAMILIES.get(st.recipe.family) or mfg.REACTION_FAMILIES.get(st.recipe.family) or st.recipe.family
            if fam and fam not in fi["uncovered"]:
                fi["uncovered"].append(fam)
        w = 0.0
        for tid, base in st.recipe.materials.items():
            for r in st.jobs:
                w += max(0.0, calc.job_quantity(base, r, st.modifier) - r * base * st.modifier) * (unit.get(tid) or 0.0)
        save_me += s_me
        waste += w
        fi["save_struct"] += s_struct
        fi["save_rig"] += s_rig
        fi["could_rig"] += could
        fi["t2_more"] += t2_more
        fi["mats"] += mats_isk
        fee = st.fee
        fi["steps"] += 1
        fi["jobs"] += len(st.jobs)
        if fee:
            fi["eiv"] += fee.eiv
            fi["gross"] += fee.gross
            fi["bonus"] += fee.structure_bonus
            fi["tax_isk"] += fee.facility_tax
            fi["scc_isk"] += fee.scc
            fi["fees"] += fee.total
        missing = [nm(t) for t in st.recipe.materials if not res.adjusted.get(t)]
        steps.append({
            "type_id": st.type_id, "name": nm(st.type_id), "activity": act,
            "act_label": ACT_LABEL.get(act, act), "runs": st.runs, "jobs": len(st.jobs),
            "job_sizes": st.jobs, "units": st.runs * st.recipe.units_per_run, "excess": st.excess,
            "me": st.me if act == "manufacturing" else None, "bpo": st.bpo, "fac": fi["key"],
            "where": f"{f.name} · {f.system}" if f.system else f.name, "moved": st.type_id in moved,
            "modifier": st.modifier, "mats": mats_isk, "waste": w,
            "save_me": s_me, "save_struct": s_struct, "save_rig": s_rig, "could_rig": could,
            "top": st.row is not None, "depth": st.depth,
            "eiv": fee.eiv if fee else 0.0, "index": fee.cost_index if fee else 0.0,
            "gross": fee.gross if fee else 0.0, "bonus": fee.structure_bonus if fee else 0.0,
            "tax": fee.facility_tax if fee else 0.0, "scc": fee.scc if fee else 0.0,
            "fee": fee.total if fee else 0.0, "missing_adj": missing,
        })
    fac_list = sorted(facs.values(), key=lambda x: (-x["fees"] - x["mats"]))

    # ---------------------------------------------------------------- bought materials
    rows = []
    bought = 0.0
    no_price = []
    by_src: dict[str, dict] = {}
    for tid, n in plan.buy.items():
        if n <= 0:
            continue
        d = res.price_detail.get(tid) or {}
        each = price.get(tid)
        if not each:
            no_price.append(nm(tid))
        isk = n * (each or 0.0)
        bought += isk
        short = d.get("short") or ("—" if not each else "Price")
        src = by_src.setdefault(short, {"short": short, "count": 0, "isk": 0.0, "ship": 0.0})
        src["count"] += 1
        src["isk"] += isk
        src["ship"] += n * (d.get("ship") or 0.0)
        uses = sorted(nm(u) for u in plan.uses.get(tid, ()))
        dep = d.get("depth") or {}
        rows.append({"type_id": tid, "name": nm(tid), "qty": n, "each": each or 0.0,
                     "base": d.get("base") or 0.0, "ship": d.get("ship") or 0.0,
                     "short": short, "source": d.get("source") or "no price found",
                     "fixed": bool(d.get("fixed")), "depth": dep, "thin": bool(dep.get("short")),
                     "isk": isk, "uses": uses, "never": tid in (res.never or set()),
                     "flipped": tid in set(data.get("buy") or []),
                     "from_stock": res.plan.from_stock.get(tid, 0)})
    for r in rows:
        r["share"] = (r["isk"] / bought * 100) if bought else 0.0
    rows.sort(key=lambda r: -r["isk"])
    credit = bought - res.material_cost_before
    srcs = sorted(by_src.values(), key=lambda x: -x["isk"])
    for s_ in srcs:
        s_["share"] = (s_["isk"] / bought * 100) if bought else 0.0
    ship_total = sum(s_["ship"] for s_ in srcs)

    # ---------------------------------------------------------------- what moves the material cost
    mat_notes = []
    if save_me > 0:
        lv = ", ".join(f"ME {k}" + (f" on {v} item{'s' if v != 1 else ''}" if len(me_levels) > 1 else "")
                       for k, v in sorted(me_levels.items(), reverse=True))
        mat_notes.append({"kind": "good", "title": "Blueprint research",
                          "text": f"{lv}: each ME level is 1% less of every material.", "isk": save_me})
    if low_me:
        low_me.sort(key=lambda x: -x[2])
        mat_notes.append({"kind": "warn", "title": "Blueprints below ME 10",
                          "text": ", ".join(f"{n} (ME {m})" for n, m, _ in low_me[:5])
                                  + ("…" if len(low_me) > 5 else "") + ". At ME 10 they'd save:",
                          "isk": sum(x[2] for x in low_me), "neg": True})
    for fi in fac_list:
        where = _where(fi)
        if fi["npc"]:
            mat_notes.append({"kind": "warn", "title": f"{fi['act_label']} in {fi['system']}: no structure marked",
                              "text": "Priced as an NPC station: no structure bonus and no rigs. "
                                      "Mark a structure for this job type in Settings.", "isk": None})
            continue
        if fi["save_struct"] > 0:
            mat_notes.append({"kind": "good", "title": f"{fi['structure']} role bonus",
                              "text": f"{where}: {_pct(fi['struct_me'])} less material on every manufacturing job.",
                              "isk": fi["save_struct"]})
        if fi["save_rig"] > 0:
            mat_notes.append({"kind": "good", "title": f"{fi['rig_label']} ME rig · {fi['act_label'].lower()}",
                              "text": f"{where}: {_pct(fi['rig_base'])} × {fi['sec_mult']:g} for {fi['band']} "
                                      f"= {_pct(fi['rig_me'])} less material.", "isk": fi["save_rig"]})
        elif fi["me_rig"] != "none" and fi["activity"] == "reaction" and not fi["rig_me_if"]:
            mat_notes.append({"kind": "info", "title": f"{fi['rig_label']} reactor rig gives nothing in highsec",
                              "text": f"{where}: reactor rigs only work in lowsec and nullsec.", "isk": None})
        if fi["me_rig"] == "none" and fi["rig_base"] == 0 and not fi["npc"]:
            mat_notes.append({"kind": "warn", "title": f"No ME rig · {fi['act_label'].lower()}",
                              "text": f"{where} has no material rig set. A T2 rig there would cut "
                                      f"{_pct(calc.RIGS['t2'][0] * fi['sec_mult'])} of the material "
                                      f"(Settings › structures, if it has one).", "isk": None})
        if fi["could_rig"] > 0:
            mat_notes.append({"kind": "warn", "title": "Rigs don't cover these items",
                              "text": f"{where}: its {fi['rig_label']} rigs are set for other items, so "
                                      f"{', '.join(fi['uncovered'])} get no rig bonus. Covered, they'd save:",
                              "isk": fi["could_rig"], "neg": True})
        if fi["t2_more"] > 0:
            mat_notes.append({"kind": "info", "title": "T1 → T2 rig",
                              "text": f"{where}: T2 rigs ({_pct(calc.RIGS['t2'][0] * fi['sec_mult'])} "
                                      f"instead of {_pct(fi['rig_me'])}) would save another:",
                              "isk": fi["t2_more"], "neg": True})
    if waste > 0:
        mat_notes.append({"kind": "info", "title": "Rounding up",
                          "text": "Each job rounds every material up to a whole unit (and never below 1 per run). "
                                  "Copies split into many small jobs round more often.", "isk": waste, "neg": True})
    if credit > 1:
        mat_notes.append({"kind": "good", "title": "Unrefined reactions",
                          "text": "Reprocessing the unrefined products gives inputs back; counted as money back.",
                          "isk": credit})
    gas = [o for o in (res.gas or []) if o.get("use")]
    if gas:
        mat_notes.append({"kind": "good", "title": "Compressed gas",
                          "text": f"{len(gas)} gas{'es' if len(gas) != 1 else ''} bought compressed and decompressed, "
                                  "because it works out cheaper.", "isk": None})
    never = [r["name"] for r in rows if r["never"]]
    if never:
        mat_notes.append({"kind": "info", "title": "Bought, not built (Never build list)",
                          "text": ", ".join(never[:6]) + ("…" if len(never) > 6 else ""), "isk": None})
    flipped = [r["name"] for r in rows if r["flipped"] and not r["never"]]
    if flipped:
        mat_notes.append({"kind": "info", "title": "Set to Buy on the production tree",
                          "text": ", ".join(flipped[:6]) + ("…" if len(flipped) > 6 else ""), "isk": None})
    thin = [r["name"] for r in rows if r["thin"]]
    if thin:
        mat_notes.append({"kind": "warn", "title": "Not enough on the market",
                          "text": "Jita doesn't list enough of " + ", ".join(thin[:6])
                                  + ": the price is the whole order book, the rest may cost more.", "isk": None})
    if no_price:
        mat_notes.append({"kind": "warn", "title": "No price",
                          "text": ", ".join(no_price[:6]) + " count as 0 ISK: no Jita or CCP price yet.", "isk": None})
    if ship_total > 0:
        mat_notes.append({"kind": "info", "title": "Shipping in",
                          "text": "Items priced \"+ ship\" include the import haul to your build system.",
                          "isk": ship_total, "neg": True})
    stock_part = max(0.0, res.material_cost_before - res.material_cost)
    if stock_part:
        mat_notes.append({"kind": "info", "title": "Stock counts at market value",
                          "text": "What you already own is in the total at today's price: it has to be restocked "
                                  "for the next build.", "isk": stock_part})

    # ---------------------------------------------------------------- job fee notes
    fee_total = res.job_cost_before
    fee_notes = []
    for fi in fac_list:
        if not fi["steps"]:
            continue
        where = _where(fi)
        if fi["index_src"] == "missing":
            fee_notes.append({"kind": "warn", "title": f"No cost index for {fi['system']}",
                              "text": f"{fi['act_label']} jobs there are counted with only tax and SCC, so the fee "
                                      "reads low. It fills in at the next ESI refresh, or set it in Settings.", "isk": None})
        elif fi["index_src"] == "override":
            fee_notes.append({"kind": "info", "title": f"Your own cost index for {fi['system']}",
                              "text": f"{fi['act_label']} uses {_pct(fi['index'])}, set in Settings, not ESI's figure.",
                              "isk": None})
        if fi["npc"]:
            fee_notes.append({"kind": "warn", "title": f"No structure marked in {fi['system']}",
                              "text": f"{fi['act_label']} jobs are priced as an NPC station: no role bonus on the fee.",
                              "isk": None})
        elif fi["bonus"] > 0:
            fee_notes.append({"kind": "good", "title": f"{fi['structure']} role bonus",
                              "text": f"{where}: {_pct(fi['struct_cost'])} off the cost-index part of every "
                                      f"{fi['act_label'].lower()} fee.", "isk": fi["bonus"]})
        if fi["tax_isk"] > 0:
            fee_notes.append({"kind": "info", "title": f"Facility tax {fi['tax']:g}%",
                              "text": f"{where}: the owner's tax, charged on EIV.", "isk": fi["tax_isk"], "neg": True})
    rigged = [f"{fi['rig_label']} in {_where(fi)}" for fi in fac_list
              if fi["steps"] and not fi["npc"] and fi["me_rig"] != "none"]
    if rigged:
        fee_notes.append({"kind": "info", "title": "Rigs don't change the fee",
                          "text": "Your rigs (" + "; ".join(rigged) + ") cut materials and time only. "
                                  "The fee comes from EIV, the cost index, the structure's role bonus, tax and SCC.",
                          "isk": None})
    scc_isk = sum(fi["scc_isk"] for fi in fac_list)
    if scc_isk:
        fee_notes.append({"kind": "info", "title": f"SCC surcharge {calc.SCC_SURCHARGE:g}%",
                          "text": "CCP's fixed charge on EIV for every manufacturing and reaction job, anywhere.",
                          "isk": scc_isk, "neg": True})
    for act in ("manufacturing", "reaction"):
        same = [fi for fi in fac_list if fi["steps"] and fi["activity"] == act]
        if len({round(fi["index"], 6) for fi in same}) < 2:
            continue
        hi = max(same, key=lambda x: x["index"])
        fee_notes.append({"kind": "info", "title": f"Highest index: {hi['system']} ({_pct(hi['index'])})",
                          "text": f"{hi['act_label']} there pays {_pct(hi['rate'])} of EIV in all. "
                                  "Where to build (Money) compares other hubs.", "isk": None})
    miss = sorted({m for s_ in steps for m in s_["missing_adj"]})
    if miss:
        fee_notes.append({"kind": "warn", "title": "CCP price missing for some inputs",
                          "text": "EIV leaves out " + ", ".join(miss[:6]) + ("…" if len(miss) > 6 else "")
                                  + ", so those fees read low.", "isk": None})
    if moved:
        fee_notes.append({"kind": "info", "title": "Moved to another hub",
                          "text": ", ".join(nm(t) for t in sorted(moved, key=nm)[:6])
                                  + " run in another system (Where to build), at its index and structure.", "isk": None})

    tot = {k: sum(fi[k] for fi in fac_list) for k in ("eiv", "gross", "bonus", "tax_isk", "scc_isk", "fees")}
    for s_ in steps:
        s_["fee_share"] = (s_["fee"] / fee_total * 100) if fee_total else 0.0
    return {
        "materials": {"total": res.material_cost_before, "bought": bought, "credit": credit,
                      "rows": rows, "sources": srcs, "steps": steps, "notes": mat_notes,
                      "ship": ship_total, "waste": waste, "save_me": save_me},
        "fees": {"total": fee_total, "facs": [fi for fi in fac_list if fi["steps"]], "steps": steps,
                 "notes": fee_notes, "tot": tot, "scc_pct": calc.SCC_SURCHARGE,
                 "jobs": sum(s_["jobs"] for s_ in steps)},
    }
