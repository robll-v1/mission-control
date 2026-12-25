from fastapi import APIRouter, Depends, Query

from agent_mission_control.api.routes_tasks import get_engine
from agent_mission_control.core.mission_engine import MissionEngine
from agent_mission_control.services.stats_service import compute_review_stats

router = APIRouter(prefix='/api/stats', tags=['stats'])


@router.get('')
def review_stats(
    repo_path: str | None = Query(default=None),
    mission: MissionEngine = Depends(get_engine),
):
    return compute_review_stats(mission.db, repo_path=repo_path)
