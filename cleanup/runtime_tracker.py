"""Track internal directories created by the currently executing task."""

import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator

from security.path_resolution import resolve_path


_ACTIVE_TRACKER: ContextVar["TaskRunDirectoryTracker | None"] = ContextVar(
    "game_archive_active_directory_tracker", default=None
)


class TaskRunDirectoryTracker:
    """Record only directories explicitly created by participating modules."""

    def __init__(self, task_root: str | Path) -> None:
        self.task_root = Path(task_root).expanduser().resolve()
        self._created: list[Path] = []
        self._identities: dict[Path, tuple[int, int]] = {}
        self._attempt_payloads: dict[Path, Path] = {}

    def register(self, directory: str | Path) -> None:
        requested = Path(directory).expanduser()
        identity = self._identity(requested)
        if identity is None:
            return
        path = resolve_path(requested)
        if path == self.task_root or self.task_root not in path.parents:
            return
        if path in self._identities or self._identity(path) != identity:
            return
        self._identities[path] = identity
        self._created.append(path)

    @staticmethod
    def _identity(directory: Path) -> tuple[int, int] | None:
        try:
            info = directory.lstat()
        except OSError:
            return None
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        return info.st_dev, info.st_ino

    def top_level_directories(self) -> list[Path]:
        existing = self.owned_directories()
        return [
            path
            for path in existing
            if not any(other != path and other in path.parents for other in existing)
        ]

    def owned_directories(self) -> list[Path]:
        """Return only live paths whose identity still belongs to this run."""
        return [
            path for path in self._created
            if self._identity(path) == self._identities[path]
        ]

    def owns(self, directory: str | Path) -> bool:
        """Check exact ownership without inferring it from a directory name."""
        requested = Path(directory).expanduser()
        identity = self._identity(requested)
        if identity is None:
            return False
        path = resolve_path(requested)
        return self._identities.get(path) == identity

    def register_attempt_payload(self, wrapper: Path, payload: Path) -> None:
        if wrapper in payload.parents and self.owns(wrapper) and self.owns(payload):
            self._attempt_payloads[wrapper] = payload

    def residual_payload(self, directory: Path) -> Path:
        """Show the winner in reports while retaining the wrapper for cleanup."""
        payload = self._attempt_payloads.get(directory)
        return payload if payload is not None and self.owns(payload) else directory


@contextmanager
def activate_directory_tracker(
    tracker: TaskRunDirectoryTracker,
) -> Iterator[TaskRunDirectoryTracker]:
    token = _ACTIVE_TRACKER.set(tracker)
    try:
        yield tracker
    finally:
        _ACTIVE_TRACKER.reset(token)


def register_created_directory(directory: str | Path) -> None:
    tracker = _ACTIVE_TRACKER.get()
    if tracker is not None:
        tracker.register(directory)


def register_attempt_payload(wrapper: Path, payload: Path) -> None:
    tracker = _ACTIVE_TRACKER.get()
    if tracker is not None:
        tracker.register_attempt_payload(wrapper, payload)
