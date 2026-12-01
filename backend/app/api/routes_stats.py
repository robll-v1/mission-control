from fastapi import APIRouter, Depends, Query

from app.api.routes_tasks import get_engine
from app.core.mission_engine import MissionEngine
from app.services.stats_service import compute_review_stats

router = APIRouter(prefix='/api/stats', tags=['stats'])


@router.get('')
def review_stats(
    repo_path: str | None = Query(default=None),
    mission: MissionEngine = Depends(get_engine),
):
    return compute_review_stats(mission.db, repo_path=repo_path)
