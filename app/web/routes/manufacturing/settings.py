"""Industry › Manufacturing: manufacturing settings, price settings, structures and data refreshes."""
from app.db import get_db
from app.models import Location
from app.models import MapSystem
from app.models import MfgStructure
from app.security import require_csrf
from app.services import mfg
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services import sde
from app.web.templating import flash
from fastapi import Depends
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session
import asyncio
import json
from fastapi import APIRouter
from app.web.routes.manufacturing._common import _back, _float, _int, _isk_amount, _resolve_rule, _split_days, _tasks, rule_label

router = APIRouter()


# ------------------------------------------------------------------ settings

@router.post("/settings")
async def save_settings(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals = {}
    for k in ("me", "te", "capital_me", "capital_te", "reaction_runs"):
        v = _int(form.get(k))
        if v is not None:
            vals[k] = max(0, v)
    vals["me"] = min(vals.get("me", 10), 10)
    vals["capital_me"] = min(vals.get("capital_me", 0), 10)
    vals["te"] = min(vals.get("te", 20), 20)
    vals["capital_te"] = min(vals.get("capital_te", 0), 20)
    vals["reaction_runs"] = max(1, vals.get("reaction_runs", 250))
    _split_days(vals, form)
    if "slot_reserve_shown" in form:
        vals["slot_reserve"] = form.get("slot_reserve") == "1"
    hubs = [h.strip() for h in str(form.get("hubs", "")).replace(",", "\n").splitlines() if h.strip()]
    if hubs:
        vals["hubs"] = hubs[:8]
    for k in ("build_hub", "reaction_hub"):
        if form.get(k):
            vals[k] = str(form.get(k))
    over = {}
    for key, v in form.items():
        if key.startswith("idx_") and str(v).strip():
            f = _float(v)
            if f is not None:
                over[key[4:]] = f
    vals["index_overrides"] = over
    mfg.save_settings(db, vals)
    db.commit()
    flash(request, "Manufacturing settings saved.")
    return _back(request, "settings")


@router.post("/settings/prices")
async def save_price_settings(request: Request, db: Session = Depends(get_db, scope="function")):
    """Buying (price source per material group, shipping per hub) and selling (markets,
    fees, how you sell)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals = {}
    bad: list[str] = []
    if form.get("price_source") in supply.BUY_SOURCES:
        vals["price_source"] = str(form.get("price_source"))
    cats = {}
    for key, _label in supply.CATEGORIES:
        v = str(form.get("cs_" + key, ""))
        if v in supply.SOURCE_CHOICES and v != supply.CATEGORY_DEFAULTS.get(key, "buy"):
            cats[key] = v
    if any(k.startswith("cs_") for k in form.keys()):
        vals["cat_sources"] = cats

    def rate(prefix):
        return {"isk_m3": _float(form.get(prefix + "_m3")) or 0.0,
                "collateral_pct": _float(form.get(prefix + "_coll")) or 0.0,
                "discount_pct": _float(form.get(prefix + "_disc")) or 0.0}
    if "imp_m3" in form:
        vals["import"] = rate("imp")
        vals["export_same"] = form.get("export_same") == "1"
        if not vals["export_same"]:
            vals["export"] = rate("exp")
    markets = []
    for i in range(supply.MAX_MARKETS + 1):
        name = str(form.get(f"mk_name_{i}", "")).strip()
        if name:
            markets.append({"name": name[:40], "broker": _float(form.get(f"mk_broker_{i}")) or 0.0,
                            "tax": _float(form.get(f"mk_tax_{i}")) or 0.0})
    if markets:
        vals["markets"] = markets[:supply.MAX_MARKETS]
    if "home_market" in form:
        from app.models import Location
        txt = str(form.get("home_market", "")).strip()
        loc = None
        if txt.isdigit():
            loc = db.get(Location, int(txt))
        elif txt:
            loc = db.scalar(select(Location).where(Location.name.like(f"%{txt}%")).order_by(Location.name))
        if loc is not None:
            vals["home_market"] = {"location_id": loc.location_id, "name": loc.name or str(loc.location_id)}
        elif txt.isdigit():
            vals["home_market"] = {"location_id": int(txt), "name": txt}
        elif not txt:
            vals["home_market"] = {}
        else:
            bad.append(f"{txt} (no structure by that name; paste its ID)")
    if "buy_buffer_pct" in form:
        vals["buy_buffer_pct"] = max(0.0, min(_float(form.get("buy_buffer_pct")) or 0.0, 200.0))
    cur = mfg.settings(db)
    known = {rule_label(db, e): e for e in list(cur.get("never_build") or []) + list((cur.get("fixed_buy") or {}))}
    if "never_build" in form:
        entries = []
        for line in str(form.get("never_build")).splitlines():
            e = _resolve_rule(db, line) or known.get(line.strip())
            if e:
                entries.append(e)
            elif line.strip():                  # kept, and flagged as matching nothing
                entries.append(" ".join(line.split()))
        vals["never_build"] = list(dict.fromkeys(entries))
    if "fixed_buy" in form:
        fixed = {}
        for line in str(form.get("fixed_buy")).splitlines():
            line = line.strip()
            if not line:
                continue
            name, _, price = line.rpartition(" ")
            e, v = _resolve_rule(db, name) or known.get(name.strip()), _isk_amount(price)
            if e and v:
                fixed[e] = v
            else:
                bad.append(line)
        vals["fixed_buy"] = fixed
    if form.get("item_src_clear"):
        srcs = dict(mfg.settings(db).get("item_sources") or {})
        srcs.pop(str(form.get("item_src_clear")), None)
        vals["item_sources"] = srcs
    if bad:
        flash(request, "Not an item or group: " + "; ".join(bad[:5]) + ". The rest was saved.", "error")
    for k, lo, hi in (("decompress_yield", 1, 100), ("alchemy_yield", 1, 100)):
        v = _float(form.get(k))
        if v is not None:
            vals[k] = max(lo, min(v, hi))
    for k in ("auto_compressed_gas", "auto_unrefined", "buy_order_fee", "auto_fountain"):        # on / off buttons
        if k in form:
            vals[k] = str(form.get(k)) == "1"
    if "reaction_runs" in form and _int(form.get("reaction_runs")):
        vals["reaction_runs"] = max(1, min(_int(form.get("reaction_runs")), 10000))
    _split_days(vals, form)
    mfg.save_settings(db, vals)
    db.commit()
    if not bad:
        flash(request, "Prices and fees saved.")
    if form.get("back") == "build":
        return _back(request, anchor="plan")
    return _back(request, "settings", "prices")


@router.post("/structures/add")
async def add_structure(request: Request, db: Session = Depends(get_db, scope="function")):
    """Add a known structure (from your assets / jobs), one by its ID, or describe one."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    sid = _int(form.get("structure_id"))
    if form.get("manual"):
        system = db.scalar(select(MapSystem).where(MapSystem.name == str(form.get("system", ""))))
        kind = str(form.get("kind", "Sotiyo"))
        tid = next((t for t, n in mfg.structure_type_ids(db).items() if n == kind), None)
        if system is None or tid is None:
            flash(request, "Pick a system and a structure type.", "error")
            return _back(request, "settings")
        if sid is None:
            used = [s.structure_id for s in mfg.structures(db) if s.structure_id < 0]
            sid = min(used + [0]) - 1                # made up: negative ids
        name = str(form.get("name") or f"{system.name} {kind}")
        mfg.add_structure(db, sid, name, tid, system.system_id, by_hand=True)
    else:
        loc = db.get(Location, sid) if sid else None
        if loc is None or not loc.name:
            if sid:
                from app.esi import resolver
                loc = await resolver.resolve_location(db, sid, None, source="manufacturing settings")
            if loc is None or not loc.name:
                flash(request, "Couldn't look that structure up (no character has docking access, or the ID is wrong). Add it by hand instead.", "error")
                db.commit()
                return _back(request, "settings")
        mfg.add_structure(db, loc.location_id, loc.name, loc.type_id, loc.system_id)
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/structures/{sid}")
async def edit_structure(request: Request, sid: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = db.get(MfgStructure, sid)
    if row is None:
        raise HTTPException(404)
    if form.get("delete"):
        db.delete(row)
    elif form.get("pin"):
        mfg.pin(db, sid, str(form.get("pin")))
    else:
        tax = _float(form.get("tax", row.tax))
        if tax is not None:
            row.tax = max(0.0, min(tax, 100.0))
        for k in ("me_rig", "te_rig"):
            if form.get(k) in calc.RIGS:
                setattr(row, k, str(form.get(k)))
        if form.get("research_rig") in calc.RESEARCH_RIGS:
            row.research_rig = str(form.get("research_rig"))
        fams = form.getlist("families")
        row.rig_families = json.dumps(sorted(fams)) if fams or form.get("families_sent") else row.rig_families
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/refresh")
async def refresh(request: Request, csrf: str = Form(""), what: str = Form("public")):
    require_csrf(request, csrf)
    loop = asyncio.get_running_loop()
    t = loop.create_task(sde.import_sde(force=True) if what == "sde" else mfg.refresh_public())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading CCP's blueprint data (a minute or two). Refresh to see progress."
          if what == "sde" else "Fetching cost indices and adjusted prices; refresh in a few seconds.")
    return _back(request, "settings")
