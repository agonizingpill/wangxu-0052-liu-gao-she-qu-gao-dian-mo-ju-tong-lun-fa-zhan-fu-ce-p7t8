from fastapi import APIRouter
from domain import allocation_routes,catalog_routes,release_routes,trial_routes

router=APIRouter()
for module in (catalog_routes,trial_routes,release_routes,allocation_routes):
    router.include_router(module.router)
