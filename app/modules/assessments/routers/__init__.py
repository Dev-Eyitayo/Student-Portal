"""Composed FastAPI router for Assessments & Scores."""

from fastapi import APIRouter

from app.modules.assessments.routers.definitions import router as definitions_router
from app.modules.assessments.routers.scores import router as scores_router

router = APIRouter(prefix="/assessments", tags=["Assessments & Scores"])
router.include_router(definitions_router)
router.include_router(scores_router)
