"""Icons served from the local cache (see services/imgcache.py)."""
from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, Response

from app.security import require_user
from app.services import imgcache

router = APIRouter(prefix="/img", dependencies=[Depends(require_user)])
LONG = {"Cache-Control": "private, max-age=2592000, immutable"}
SHORT = {"Cache-Control": "private, max-age=60"}


@router.get("/{kind}/{type_id}/{variant}")
async def image(kind: str, type_id: int, variant: str, size: int = 64):
    if not imgcache.valid(kind, type_id, variant, size):
        return Response(status_code=404)
    path = await imgcache.get(kind, type_id, variant, size)
    if path is None:      # CCP is slow or has no such image: a quiet placeholder, retried soon
        return Response(imgcache.PLACEHOLDER, media_type="image/svg+xml", headers=SHORT)
    return FileResponse(path, media_type="image/png" if path.suffix == ".png" else "image/jpeg", headers=LONG)
