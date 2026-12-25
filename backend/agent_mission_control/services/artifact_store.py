from __future__ import annotations

import errno
import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

_MAX_TASK_ID_LEN = 256


def _validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not task_id or len(task_id) > _MAX_TASK_ID_LEN:
        raise ValueError('invalid task_id')
    if task_id in ('.', '..') or '/' in task_id or '\\' in task_id or '\x00' in task_id:
        raise ValueError('invalid task_id')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in task_id):
        raise ValueError('invalid task_id')
    if PureWindowsPath(task_id).drive:
        raise ValueError('invalid task_id')
    return task_id


def _validate_relative_parts(relative_path: str) -> list[str]:
    if not isinstance(relative_path, str) or not relative_path or '\x00' in relative_path:
        raise ValueError('invalid artifact path')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in relative_path):
        raise ValueError('invalid artifact path')
    if relative_path.startswith(('\\\\', '//')):
        raise ValueError('artifact path must be relative')
    win_path = PureWindowsPath(relative_path)
    if win_path.drive or win_path.is_absolute() or PurePosixPath(relative_path).is_absolute():
        raise ValueError('artifact path must be relative')
    normalized = relative_path.replace('\\', '/')
    parts = [part for part in normalized.split('/') if part not in ('', '.')]
    if not parts or any(part == '..' for part in parts):
        raise ValueError('artifact path escapes task directory')
    return parts


class ArtifactStore:
    def __init__(self, runtime_root: str):
        self.runtime_root = Path(runtime_root)
        self.runtime_root.mkdir(parents=True, exist_ok=True)

    def _task_entry(self, task_id: str) -> tuple[Path, Path]:
        safe_id = _validate_task_id(task_id)
        tasks_root = self.runtime_root / 'tasks'
        if tasks_root.is_symlink():
            raise ValueError('refusing symlinked tasks artifact directory')
        entry = tasks_root / safe_id
        if entry.is_symlink():
            raise ValueError('refusing symlinked task artifact directory')
        return tasks_root, entry

    def task_dir(self, task_id: str) -> Path:
        tasks_root, root = self._task_entry(task_id)
        tasks_root.mkdir(parents=True, exist_ok=True)
        if tasks_root.is_symlink():
            raise ValueError('refusing symlinked tasks artifact directory')
        root.mkdir(exist_ok=True)
        if root.is_symlink() or not root.is_dir():
            raise ValueError('refusing non-directory task artifact root')
        return root

    def _resolve_target(self, task_id: str, relative_path: str, *, create_parents: bool) -> Path:
        parts = _validate_relative_parts(relative_path)
        if create_parents:
            root = self.task_dir(task_id)
        else:
            _, root = self._task_entry(task_id)
        resolved_root = root.resolve()
        current = resolved_root
        for part in parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise ValueError('refusing symlinked artifact subdirectory')
            if create_parents:
                current.mkdir(exist_ok=True)
                if current.is_symlink() or not current.is_dir():
                    raise ValueError('refusing non-directory artifact subdirectory')
        target = current / parts[-1]
        if target.is_symlink():
            raise ValueError('refusing symlinked artifact file')
        try:
            target.resolve(strict=False).relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError('artifact path escapes task directory') from exc
        return target

    def write_text(self, task_id: str, relative_path: str, content: str) -> str:
        """Persist an artifact as UTF-8.

        Artifacts routinely carry non-ASCII text — PR bodies, commit subjects,
        diffs of source files. Without an explicit encoding this uses the locale
        codepage, which on a non-English Windows install raises
        ``UnicodeEncodeError`` and aborts the whole review.
        """
        path = self._resolve_target(task_id, relative_path, create_parents=True)
        data = content.encode('utf-8')
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_NONBLOCK', 0)
            | getattr(os, 'O_BINARY', 0)
        )
        fd = -1
        try:
            fd = os.open(str(path), flags, 0o644)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('artifact target is not a regular file')
            with os.fdopen(fd, 'wb') as handle:
                fd = -1
                handle.write(data)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('refusing symlinked artifact file') from exc
            if exc.errno == getattr(errno, 'ENXIO', -1):
                raise ValueError('artifact target is not a regular file') from exc
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return str(path)

    def read_text(self, task_id: str, relative_path: str, *, max_bytes: int | None = None) -> str:
        """Read back an artifact written by :meth:`write_text`."""
        path = self._resolve_target(task_id, relative_path, create_parents=False)
        flags = (
            os.O_RDONLY
            | getattr(os, 'O_NOFOLLOW', 0)
            | getattr(os, 'O_NONBLOCK', 0)
            | getattr(os, 'O_BINARY', 0)
        )
        fd = -1
        try:
            fd = os.open(str(path), flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('artifact target is not a regular file')
            if max_bytes is not None and st.st_size > max_bytes:
                raise ValueError('artifact exceeds maximum allowed size')
            with os.fdopen(fd, 'rb') as handle:
                fd = -1
                raw = handle.read(max_bytes + 1) if max_bytes is not None else handle.read()
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError('refusing symlinked artifact file') from exc
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if max_bytes is not None and len(raw) > max_bytes:
            raise ValueError('artifact exceeds maximum allowed size')
        return raw.decode('utf-8')

    def list_files(self, task_id: str) -> list[dict[str, str]]:
        _, root = self._task_entry(task_id)
        try:
            lst = root.lstat()
        except FileNotFoundError:
            return []
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return []
        resolved_root = root.resolve()
        items: list[dict[str, str]] = []
        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            current_dir = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not (current_dir / d).is_symlink()
            )
            for fname in sorted(filenames):
                candidate = current_dir / fname
                try:
                    flst = candidate.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(flst.st_mode) or not stat.S_ISREG(flst.st_mode):
                    continue
                try:
                    rel = candidate.relative_to(resolved_root)
                except ValueError:
                    continue
                items.append({'path': str(candidate), 'relative_path': rel.as_posix()})
        items.sort(key=lambda item: item['relative_path'])
        return items
