from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class TaskState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    CANCELING = "canceling"
    PAUSED = "paused"
    RETRY_WAIT = "retry_wait"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELED = "canceled"


class TaskPhase(StrEnum):
    NONE = "none"
    CHECKING = "checking"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    MERGING = "merging"
    CLEANING = "cleaning"


class WaitReason(StrEnum):
    NONE = "none"
    GLOBAL_LIMIT = "global_limit"
    SITE_LIMIT = "site_limit"
    USER_PAUSED = "user_paused"
    RETRY_BACKOFF = "retry_backoff"
    DUPLICATE_ACTIVE = "duplicate_active"
    SITE_DISABLED = "site_disabled"


TERMINAL_STATES = {
    TaskState.COMPLETED,
    TaskState.SKIPPED,
    TaskState.FAILED,
    TaskState.CANCELED,
}


@dataclass(slots=True)
class DownloadPlan:
    provider_id: str
    identity_key: str
    original_url: str
    effective_url: str
    slug: str
    playlist_url: str
    referer: str
    segments: list[str]
    headers: dict[str, str]


@dataclass(slots=True)
class DownloadTask:
    url: str
    provider_id: str
    output_root: str
    identity_key: str
    task_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    state: TaskState = TaskState.QUEUED
    phase: TaskPhase = TaskPhase.NONE
    wait_reason: WaitReason = WaitReason.NONE
    slug: str = ""
    progress_done: int = 0
    progress_total: int = 0
    bytes_downloaded: int = 0
    speed_bps: float = 0.0
    eta_seconds: float = 0.0
    retry_count: int = 0
    max_retries: int = 2
    retry_at: float = 0.0
    error: str = ""
    final_path: str = ""
    status_detail: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    logs: list[str] = field(default_factory=list)

    def touch(self) -> None:
        self.updated_at = time.time()

    @property
    def output_path(self) -> Path:
        return Path(self.output_root).expanduser().resolve()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["state"] = self.state.value
        data["phase"] = self.phase.value
        data["wait_reason"] = self.wait_reason.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DownloadTask":
        values = dict(data)
        values["state"] = TaskState(values.get("state", TaskState.PAUSED))
        values["phase"] = TaskPhase(values.get("phase", TaskPhase.NONE))
        values["wait_reason"] = WaitReason(
            values.get("wait_reason", WaitReason.NONE)
        )
        if values["state"] in {
            TaskState.RUNNING,
            TaskState.PAUSING,
            TaskState.RETRY_WAIT,
            TaskState.CANCELING,
        }:
            values["state"] = TaskState.PAUSED
            values["phase"] = TaskPhase.NONE
            values["wait_reason"] = WaitReason.USER_PAUSED
            values["status_detail"] = "程式上次關閉，等待手動恢復"
        return cls(**values)
