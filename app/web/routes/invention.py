"""Invention & Blueprint Advisor: odds and decryptor comparison for a Tech I blueprint,
plus where idle research slots and unfinished blueprints are best spent."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db, session_scope, utcnow
from app.security import require_user
from app.services import mfg, industry, invention_advisor as adv, invention_scan as scan, research_cost as rc
from app.web.routes.manufacturing._common import bind_owner
from app.web.templating import render

router = APIRouter(prefix="/industry/invention", dependencies=[Depends(require_user), Depends(bind_owner)])

PRESETS = (("ships", "High-Margin T2 Ships"), ("modules", "Fast-Turnover Modules / Rigs"),
           ("research", "Idle Slot BPO Research"))
EXTRA = (("/industry/invention/research", "Blank BPO Research Cost"),)


def _num(v: str | None, lo: float, hi: float) -> float | None:
    try:
        return None if v in (None, "") else max(lo, min(hi, float(v)))
    except ValueError:
        return None


def _manual(sci1: str | None, sci2: str | None, enc: str | None) -> dict:
    out = {}
    for k, v in (("sci1", sci1), ("sci2", sci2), ("enc", enc)):
        n = _num(v, 0, 5)
        if n is not None:
            out[k] = int(n)
    return out


def _chars(db: Session) -> list[tuple[int, str]]:
    return [(r.character.character_id, r.character.name) for r in industry.character_overview(db) if r.has_skills]


def _kpi(db: Session) -> dict:
    slots = scan.idle_slots(db)
    return {"free": sum(s["free"] for s in slots), "cap": sum(s["cap"] for s in slots),
            "gaps": len(scan.bpo_gaps(db, limit=500))}


def _view(v: str) -> str:
    """A partial's address to open the page on (what the browser's Back button returns to)."""
    return v if v.startswith("/industry/invention/") and "//" not in v and "\\" not in v else ""


def _build_needs(db: Session) -> list[dict]:
    """The invented copies the build on your list needs: one row per item, with the runs and
    copies, what a run costs (yours if you typed one, else the advisor's) and the Tech I
    blueprint it is invented from. Empty with nothing on the list."""
    data = mfg.project_data(mfg.draft(db))
    if not data["rows"]:
        return []
    res = mfg.compute(db, data, compare_split=False)
    steps = [st for st in res.plan.steps if not st.bpo and st.recipe.activity == "manufacturing"]
    src = adv.invented_from(db, {st.type_id for st in steps})
    out = []
    for st in steps:
        if st.type_id not in src:
            continue
        auto = (res.bpc_auto or {}).get(st.type_id)
        out.append({"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)), "runs": st.runs,
                    "copies": len(st.jobs), "t1": src[st.type_id][1], "per_run": res.bpc_each.get(st.type_id) or 0.0,
                    "auto": auto, "total": (res.bpc_each.get(st.type_id) or 0.0) * st.runs})
    return sorted(out, key=lambda r: -r["total"])


@router.get("")
async def page(request: Request, bp: int = 0, view: str = "", db: Session = Depends(get_db, scope="function")):
    view = _view(view) or (f"/industry/invention/calc?bp={bp}" if bp else "/industry/invention/preset?name=ships")
    return render(request, "invention_advisor.html", presets=PRESETS, extra=EXTRA, bps=adv.invention_blueprints(db),
                  needs=_build_needs(db),
                  index=adv.invention_index(db), chars=_chars(db), decs=adv.decryptors(db), defaults=adv.DEFAULTS,
                  bp=bp, view=view, kpi=_kpi(db), now=utcnow())


@router.get("/calc")
async def calc(request: Request, bp: int = 0, target: int = 0, char: int = 0, dec: str = "",
               sci1: str | None = None, sci2: str | None = None, enc: str | None = None,
               t1: str | None = None, basis: str = "jita",
               db: Session = Depends(get_db, scope="function")):
    rt = adv.route(db, bp) if bp else None
    if rt:
        ids = set(rt.datacores) | {d.type_id for d in adv.decryptors(db)}
        from app.services import mfg
        rec = mfg.recipes(db)
        for t in rt.targets:
            ids |= {t.item_id} | (set(rec[t.item_id].materials) if t.item_id in rec else set())
        await adv.ensure_prices(ids)
    ev = adv.evaluate(db, bp, target or None, char or None, int(dec) if dec.isdigit() else None, _manual(sci1, sci2, enc),
                      _num(t1, 0, 1e12), basis if basis in adv.BASES else "jita") if bp else None
    return render(request, "partials/invention_calc.html", ev=ev, kpi=_kpi(db), now=utcnow(),
                  bp=bp)


@router.get("/preset")
async def preset(request: Request, name: str = "ships", basis: str = "jita", scope: str = "", db: Session = Depends(get_db, scope="function")):
    name = name if name in dict(PRESETS) else "ships"
    rows, slots, gaps = [], [], []
    if name == "research":
        slots, gaps = scan.idle_slots(db), scan.bpo_gaps(db)
    else:
        scope = scope if scope in ("all", "mine", "not") else ("all" if name == "ships" else "mine")
        rows = await scan.rank(session_scope, name, basis if basis in adv.BASES else "jita", scope=scope)
    return render(request, "partials/invention_preset.html", kind=name, label=dict(PRESETS)[name], scope=scope,
                  rows=rows, slots=slots, gaps=gaps, kpi=_kpi(db), now=utcnow())


@router.get("/research")
async def research(request: Request, bp: int = 0, char: int = 0, price: str | None = None,
                   metallurgy: str | None = None, research: str | None = None, advind: str | None = None,
                   tbonus: str | None = None, cbonus: str | None = None, tax: str | None = None,
                   index: str | None = None, hub: str = "", db: Session = Depends(get_db, scope="function")):
    manual = {}
    for k, v in (("metallurgy", metallurgy), ("research", research), ("advind", advind)):
        n = _num(v, 0, 5)
        if n is not None:
            manual[k] = int(n)
    ev = rc.evaluate(db, bp, char or None, manual, _num(price, 0, 1e13) or 0.0, _num(tbonus, 0, 100),
                     _num(cbonus, 0, 100), _num(tax, 0, 100), _num(index, 0, 100), hub or None) if bp else None
    return render(request, "partials/invention_research.html", rs=ev, ev=None, bps=rc.researchable(db), hubs=[h.name for h in mfg.hub_systems(db)], fac=rc.facility(db, hub or None), chars=_chars(db),
                  bp=bp, q=dict(request.query_params), kpi=_kpi(db), now=utcnow())


@router.get("/source")
async def source(request: Request, bp: int = 0):
    """Where the nearest NPC sells this blueprint original (inline, under its row)."""
    from app.services import npc_bpo
    res = await npc_bpo.offers(session_scope, bp) if bp else {"home": None, "offers": [], "note": ""}
    return render(request, "partials/invention_source.html", res=res)
