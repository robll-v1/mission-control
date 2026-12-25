from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from agent_mission_control.core.db import Database
from agent_mission_control.core.validation import ValidationService
from agent_mission_control.services.artifact_store import ArtifactStore
from agent_mission_control.services.diff_service import DiffService
from agent_mission_control.services.summary_service import SummaryService


def get_db() -> Database:
    from agent_mission_control.api.app import db
    return db


def get_validation() -> ValidationService:
    from agent_mission_control.api.app import validation
    return validation


def get_summaries() -> SummaryService:
    from agent_mission_control.api.app import summaries
    return summaries


def get_diffs() -> DiffService:
    from agent_mission_control.api.app import diffs
    return diffs


def get_artifacts() -> ArtifactStore:
    from agent_mission_control.api.app import artifacts
    return artifacts


router = APIRouter(prefix='/api/tasks', tags=['artifacts'])


class ValidateRequest(BaseModel):
    mode: str | None = None

    @field_validator('mode')
    @classmethod
    def _validate_mode(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) > 64 or '\x00' in cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError('invalid validation mode')
        return cleaned or None


@router.post('/{task_id}/validate')
def validate_task(task_id: str, request: ValidateRequest, validation: ValidationService = Depends(get_validation)):
    try:
        validation.start_validation(task_id, mode=request.mode)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {'ok': True}


@router.post('/{task_id}/export-summary')
def export_summary(task_id: str, summaries: SummaryService = Depends(get_summaries)):
    try:
        path = summaries.export_summary(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {'path': path}


@router.post('/{task_id}/export-diff')
def export_diff(task_id: str, db: Database = Depends(get_db), diffs: DiffService = Depends(get_diffs)):
    task = db.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task not found')
    if not task.worktree_path or not Path(task.worktree_path).is_dir() or Path(task.worktree_path).is_symlink():
        raise HTTPException(status_code=409, detail='task has no worktree')
    try:
        diff_path = diffs.export_diff(task_id=task.id, worktree_path=task.worktree_path)
        files_path = diffs.export_changed_files(task_id=task.id, worktree_path=task.worktree_path)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {'diff_path': diff_path, 'changed_files_path': files_path}


@router.get('/{task_id}/artifacts')
def list_artifacts(
    task_id: str,
    db: Database = Depends(get_db),
    artifacts: ArtifactStore = Depends(get_artifacts),
):
    task = db.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail='task not found')
    try:
        return artifacts.list_files(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
