from __future__ import annotations

import json
from pathlib import Path

from .models import DownloadTask
from .storage import atomic_write_json


class TaskStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[DownloadTask]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw.get("version") != 1:
                return []
            return [DownloadTask.from_dict(item) for item in raw.get("tasks", [])]
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return []

    def save(self, tasks: list[DownloadTask]) -> None:
        atomic_write_json(
            self.path,
            {"version": 1, "tasks": [task.to_dict() for task in tasks]},
        )
