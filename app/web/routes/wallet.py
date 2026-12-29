"""Wallet: personal and corp balances, history, and income by area."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.security import require_user
from app.services import wallet as svc
from app.web.templating import render

router = APIRouter(dependencies=[Depends(require_user)])


@router.get("/wallet")
def page(request: Request, range: str = "30d", who: str = "all", item: str = "", side: str = "all", more: int = 0,
         db: Session = Depends(get_db, scope="function")):
    days = dict(svc.RANGES).get(range, 30)
    range = range if range in dict(svc.RANGES) else "30d"
    who = who if who in dict(svc.SCOPES) else "all"
    side = side if side in dict(svc.SIDES) else "all"
    item = item.strip()[:80]
    ws = svc.wallets(db)
    pts = svc.series(db, days, who)
    fl = svc.flows(db, days, who)
    every = svc.series(db, 0, who)
    return render(request, "wallet.html", ranges=[r for r, _ in svc.RANGES], scopes=svc.SCOPES, range=range, who=who,
                  sides=svc.SIDES, side=side, find=item, deals=svc.dealings(db, item, side, who, more=bool(more)), more=1 if more else 0,
                  wallets=ws, tot=svc.totals(ws), chart=svc.chart(pts), flows=fl,
                  chart_data=svc.chart_data(pts, svc.day_moves(db, days, who)), months=svc.monthly(db, who),
                  career=svc.career(db, every), journal=svc.journal(db, days, who, limit=(svc.JOURNAL_MAX if more else svc.JOURNAL_SHOWN) + 1),
                  journal_cap=svc.JOURNAL_MAX if more else svc.JOURNAL_SHOWN, start=pts[0] if pts else None,
                  end=pts[-1] if pts else None, now=utcnow(), copies=svc.corp_copies(db))
