from fastapi import APIRouter

from . import block_requests, creation_requests, crud, update_requests

router = APIRouter(tags=["tasks"])
router.include_router(crud.router)
router.include_router(creation_requests.router)
router.include_router(update_requests.router)
router.include_router(block_requests.router)

__all__ = ["router"]
