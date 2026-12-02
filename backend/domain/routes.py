"""Register the roastery's business modules with the API service."""
from fastapi import APIRouter

from domain import batches, dispatch, model_versions, panel, reference, scoring, traces

router = APIRouter()
for module in (batches, traces, reference, scoring, panel, dispatch, model_versions):
    router.include_router(module.router)
    if hasattr(module, "kebab_router"):
        router.include_router(module.kebab_router)
    if hasattr(module, "top_router"):
        router.include_router(module.top_router)
