"""Industry › Manufacturing: the old page is gone (Industry › Build took its place). Its
address still answers, so an old link or bookmark lands on the Build page."""
from fastapi import APIRouter
from fastapi.responses import RedirectResponse

router = APIRouter()
MOVED = {"settings": "/industry/build/settings", "prices": "/industry/build/prices"}


@router.get("")
def moved(tab: str = ""):
    return RedirectResponse(MOVED.get(tab, "/industry/build"), status_code=308)
