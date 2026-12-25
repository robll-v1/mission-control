from __future__ import annotations

from pathlib import Path

from agent_mission_control.core.worktree import WorktreeManager
from agent_mission_control.services.artifact_store import ArtifactStore


def _validate_worktree_dir(worktree_path: str) -> str:
    raw = (worktree_path or '').strip()
    if not raw or '\x00' in raw:
        raise ValueError('invalid worktree_path')
    path = Path(raw)
    if path.is_symlink() or not path.is_dir():
        raise ValueError('worktree directory does not exist')
    return str(path.resolve())


class DiffService:
    EXPORT_DIFF_REL = 'artifacts/diff.patch'
    EXPORT_CHANGED_FILES_REL = 'artifacts/changed_files.txt'

    def __init__(self, artifacts: ArtifactStore):
        self.artifacts = artifacts

    def export_diff(self, *, task_id: str, worktree_path: str) -> str:
        safe_wt = _validate_worktree_dir(worktree_path)
        diff = WorktreeManager.get_diff(safe_wt)
        return self.artifacts.write_text(task_id, self.EXPORT_DIFF_REL, diff)

    def export_changed_files(self, *, task_id: str, worktree_path: str) -> str:
        safe_wt = _validate_worktree_dir(worktree_path)
        changed = '\n'.join(WorktreeManager.get_changed_files(safe_wt))
        return self.artifacts.write_text(task_id, self.EXPORT_CHANGED_FILES_REL, changed)
