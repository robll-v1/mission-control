from __future__ import annotations

import time

from agent_mission_control.core.db import Database
from agent_mission_control.core.event_bus import EventBus
from agent_mission_control.core.models import Event, EventLevel, Task, TaskStatus


class MissionEngine:
    def __init__(self, db: Database, event_bus: EventBus | None = None):
        self.db = db
        self.event_bus = event_bus if event_bus is not None else EventBus()

    def create_task(
        self,
        *,
        title: str,
        repo_path: str,
        description: str = '',
        source_type: str = 'pull_request',
        source_url: str | None = None,
        backend: str = 'opencode',
        model: str | None = None,
        reasoning: str | None = None,
        language: str | None = None,
        review_focus: str = '',
        pr_owner: str | None = None,
        pr_repo: str | None = None,
        pr_number: int | None = None,
        pr_head_ref: str | None = None,
        pr_head_sha: str | None = None,
        pr_base_ref: str | None = None,
        review_paths: list[str] | None = None,
        uncovered_submodules: list[str] | None = None,
        local_head_sha: str | None = None,
        local_snapshot_sha: str | None = None,
    ) -> Task:
        now = time.time()
        task = Task(
            title=title,
            description=description,
            source_type=source_type,
            source_url=source_url,
            repo_path=repo_path,
            backend=backend,
            model=model,
            reasoning=reasoning,
            language=language,
            review_focus=review_focus,
            pr_owner=pr_owner,
            pr_repo=pr_repo,
            pr_number=pr_number,
            pr_head_ref=pr_head_ref,
            pr_head_sha=pr_head_sha,
            pr_base_ref=pr_base_ref,
            review_paths=review_paths or [],
            uncovered_submodules=uncovered_submodules or [],
            local_head_sha=local_head_sha,
            local_snapshot_sha=local_snapshot_sha,
            created_at=now,
            updated_at=now,
        )
        self.db.save_task(task)
        self.append_event(
            task_id=task.id,
            kind='task.created',
            payload={
                'title': task.title,
                'repo_path': task.repo_path,
                'source_url': task.source_url,
                'pr_number': task.pr_number,
            },
        )
        return task

    def set_stage(self, task_id: str, *, status: TaskStatus, stage: str) -> Task:
        with self.db.locked():
            task = self.db.get_task(task_id)
            if task is None:
                raise KeyError(f'task not found: {task_id}')
            if task.status == TaskStatus.ABORTED and status != TaskStatus.INGESTING:
                # An accepted abort is final for the round. Worker finalisation
                # racing the abort (exit handling, result extraction) must not
                # repaint the task as failed; only starting a new round may.
                return task
            task.status = status
            task.current_stage = stage
            task.updated_at = time.time()
            self.db.save_task(task)
            self.append_event(
                task_id=task.id,
                kind='task.stage_changed',
                payload={'status': task.status, 'stage': task.current_stage},
            )
            return task

    def update_task(self, task_id: str, **changes) -> Task:
        """Change fields on the freshest copy of the task and save it.

        Saving a Task object read earlier also writes back its stale status,
        which rolls back anything that changed meanwhile, such as an abort.
        Status and stage go through set_stage, which owns the ABORTED rule.
        """
        if {'status', 'current_stage'} & changes.keys():
            raise ValueError('use set_stage() to change status or stage')
        unknown = changes.keys() - Task.model_fields.keys()
        if unknown:
            raise ValueError(f'unknown task fields: {sorted(unknown)}')
        with self.db.locked():
            task = self.db.get_task(task_id)
            if task is None:
                raise KeyError(f'task not found: {task_id}')
            task = task.model_copy(update={**changes, 'updated_at': time.time()})
            self.db.save_task(task)
            return task

    def append_event(
        self,
        *,
        task_id: str,
        kind: str,
        payload: dict,
        level: EventLevel = EventLevel.INFO,
        run_id: str | None = None,
        touch_task: bool = True,
    ) -> Event:
        event = self.db.append_event_auto_seq(
            task_id=task_id,
            kind=kind,
            payload=payload,
            level=level,
            run_id=run_id,
            touch_task=touch_task,
        )
        # Publish AFTER the DB commit so any subscriber that queries SQLite
        # (e.g. overflow resync or gap catch-up) is guaranteed to see it.
        self.event_bus.publish(event)
        return event
