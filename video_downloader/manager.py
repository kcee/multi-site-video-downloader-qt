from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from .models import (
    TERMINAL_STATES,
    DownloadTask,
    TaskPhase,
    TaskState,
    WaitReason,
)
from .persistence import TaskStore
from .providers.registry import ProviderRegistry
from .scheduler import build_schedule
from .storage import safe_remove_work_dir
from .worker import TaskControl, TaskWorker


@dataclass(slots=True)
class TaskRuntime:
    run_id: str
    thread: QThread
    worker: TaskWorker
    control: TaskControl


class TaskManager(QObject):
    task_added = Signal(str)
    task_changed = Signal(str)
    task_removed = Signal(str)
    log_added = Signal(str, str)

    def __init__(self, registry: ProviderRegistry, store: TaskStore) -> None:
        super().__init__()
        self.registry = registry
        self.store = store
        self.tasks: dict[str, DownloadTask] = {
            task.task_id: task for task in store.load()
        }
        self.runtimes: dict[str, TaskRuntime] = {}
        self.global_limit = 2
        self.provider_limits = {
            provider.provider_id: provider.default_limit
            for provider in registry.providers.values()
        }
        self._cursor = 0
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def ordered_tasks(self) -> list[DownloadTask]:
        return sorted(
            self.tasks.values(), key=lambda task: (task.created_at, task.task_id)
        )

    def set_limits(
        self, global_limit: int, provider_limits: dict[str, int]
    ) -> None:
        self.global_limit = max(1, global_limit)
        self.provider_limits.update(
            {
                provider_id: max(0, value)
                for provider_id, value in provider_limits.items()
            }
        )
        self.pump()

    def add_task(self, url: str, output_root: Path) -> DownloadTask:
        provider = self.registry.match(url)
        if provider is None:
            raise RuntimeError("不支援這個網址；目前支援 MissAV 與 123AV")
        task = DownloadTask(
            url=url.strip(),
            provider_id=provider.provider_id,
            output_root=str(output_root.expanduser().resolve()),
            identity_key=provider.identity_key(url),
            slug=provider.suggest_slug(url),
        )
        self.tasks[task.task_id] = task
        self._append_log(task, "已加入任務佇列")
        self.task_added.emit(task.task_id)
        self._save()
        self.pump()
        return task

    def start_or_resume(self, task_id: str) -> None:
        task = self.tasks[task_id]
        if task.state in {TaskState.COMPLETED, TaskState.SKIPPED}:
            return
        if task_id in self.runtimes:
            return
        if task.state in {TaskState.FAILED, TaskState.CANCELED}:
            task.retry_count = 0
        task.state = TaskState.QUEUED
        task.phase = TaskPhase.NONE
        task.wait_reason = WaitReason.NONE
        task.error = ""
        task.retry_at = 0.0
        task.speed_bps = 0.0
        task.eta_seconds = 0.0
        task.status_detail = "等待排程"
        self._append_log(task, "已要求啟動／恢復")
        self._changed(task)
        self.pump()

    def pause(self, task_id: str) -> None:
        task = self.tasks[task_id]
        runtime = self.runtimes.get(task_id)
        if runtime is not None:
            task.state = TaskState.PAUSING
            task.status_detail = "等待目前安全中斷點"
            runtime.control.request_pause()
            self._append_log(task, "已要求暫停")
        elif task.state in {TaskState.QUEUED, TaskState.RETRY_WAIT}:
            task.state = TaskState.PAUSED
            task.phase = TaskPhase.NONE
            task.wait_reason = WaitReason.USER_PAUSED
            task.status_detail = "使用者暫停"
            self._append_log(task, "任務已暫停")
        self._changed(task)

    def cancel(self, task_id: str) -> None:
        task = self.tasks[task_id]
        runtime = self.runtimes.get(task_id)
        if runtime is not None:
            task.state = TaskState.CANCELING
            task.status_detail = "等待工作執行緒停止"
            runtime.control.request_cancel()
            self._append_log(task, "已要求取消並清除暫存資料")
            self._changed(task)
            return
        task.state = TaskState.CANCELED
        task.phase = TaskPhase.NONE
        task.wait_reason = WaitReason.NONE
        task.status_detail = "已取消"
        self._cleanup(task)
        self._changed(task)
        self.pump()

    def remove(self, task_id: str) -> None:
        task = self.tasks.get(task_id)
        if task is None or task_id in self.runtimes:
            return
        if task.state not in TERMINAL_STATES and task.state != TaskState.PAUSED:
            return
        del self.tasks[task_id]
        self._save()
        self.task_removed.emit(task_id)

    def pause_all(self) -> None:
        for task in list(self.tasks.values()):
            if task.state in {
                TaskState.QUEUED,
                TaskState.RUNNING,
                TaskState.RETRY_WAIT,
            }:
                self.pause(task.task_id)

    def start_all(self) -> None:
        for task in list(self.tasks.values()):
            if task.state in {
                TaskState.PAUSED,
                TaskState.FAILED,
                TaskState.CANCELED,
            }:
                self.start_or_resume(task.task_id)
        self.pump()

    def pump(self) -> None:
        decision = build_schedule(
            self.ordered_tasks(),
            set(self.runtimes),
            self.global_limit,
            self.provider_limits,
            self._cursor,
        )
        self._cursor = decision.next_cursor
        for task_id, reason in decision.wait_reasons.items():
            task = self.tasks[task_id]
            if task.wait_reason != reason:
                task.wait_reason = reason
                task.status_detail = self._wait_text(task, reason)
                self._changed(task)
        for task_id in decision.start_task_ids:
            self._launch(self.tasks[task_id])

    def _launch(self, task: DownloadTask) -> None:
        provider = self.registry.get(task.provider_id)
        run_id = str(uuid.uuid4())
        control = TaskControl()
        worker = TaskWorker(task, provider, run_id, control)
        thread = QThread(self)
        worker.moveToThread(thread)
        worker.phase_changed.connect(self._on_phase)
        worker.progress.connect(self._on_progress)
        worker.log_line.connect(self._on_log)
        worker.finished.connect(self._on_finished)
        thread.started.connect(worker.run)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(
            lambda task_id=task.task_id, run_id=run_id: self._runtime_closed(
                task_id, run_id
            )
        )
        self.runtimes[task.task_id] = TaskRuntime(
            run_id, thread, worker, control
        )
        task.state = TaskState.RUNNING
        task.phase = TaskPhase.CHECKING
        task.wait_reason = WaitReason.NONE
        task.status_detail = "檢查既有下載結果"
        self._changed(task)
        thread.start()

    @Slot(str, str, str)
    def _on_phase(self, task_id: str, run_id: str, payload: str) -> None:
        if not self._is_current(task_id, run_id):
            return
        phase_value, _, detail = payload.partition("|")
        task = self.tasks[task_id]
        task.phase = TaskPhase(phase_value)
        task.status_detail = detail
        self._changed(task)

    @Slot(str, str, int, int, object, float, float)
    def _on_progress(
        self,
        task_id: str,
        run_id: str,
        done: int,
        total: int,
        nbytes: object,
        speed: float,
        eta: float,
    ) -> None:
        if not self._is_current(task_id, run_id):
            return
        task = self.tasks[task_id]
        task.progress_done = done
        task.progress_total = total
        task.bytes_downloaded = int(nbytes)
        task.speed_bps = speed
        task.eta_seconds = eta
        task.status_detail = f"{done}/{total} 分片"
        task.touch()
        self.task_changed.emit(task_id)

    @Slot(str, str, str)
    def _on_log(self, task_id: str, run_id: str, message: str) -> None:
        if self._is_current(task_id, run_id):
            self._append_log(self.tasks[task_id], message)

    @Slot(str, str, str, object)
    def _on_finished(
        self, task_id: str, run_id: str, outcome: str, payload: object
    ) -> None:
        if not self._is_current(task_id, run_id):
            return
        task = self.tasks[task_id]
        data = payload if isinstance(payload, dict) else {}
        message = str(data.get("message", ""))
        result = data.get("data")
        if outcome == "completed":
            task.state = TaskState.COMPLETED
            task.phase = TaskPhase.NONE
            task.final_path = str(result or "")
            task.status_detail = "下載完成"
        elif outcome == "skipped":
            task.state = TaskState.SKIPPED
            task.phase = TaskPhase.NONE
            task.final_path = str(result or "")
            task.status_detail = "輸出資料夾已有成功結果，已略過"
        elif outcome == "paused":
            task.state = TaskState.PAUSED
            task.phase = TaskPhase.NONE
            task.wait_reason = WaitReason.USER_PAUSED
            task.status_detail = "使用者暫停"
            task.speed_bps = 0.0
            task.eta_seconds = 0.0
        elif outcome == "canceled":
            task.state = TaskState.CANCELED
            task.phase = TaskPhase.NONE
            task.status_detail = "已取消並清除暫存資料"
            self._cleanup(task)
        elif outcome == "failed":
            task.retry_count += 1
            task.error = message
            failure_info = result if isinstance(result, dict) else {}
            preserve_work = bool(failure_info.get("preserve_work"))
            if preserve_work:
                task.state = TaskState.FAILED
                task.phase = TaskPhase.NONE
                task.wait_reason = WaitReason.NONE
                task.retry_at = 0.0
                task.status_detail = (
                    "合併失敗，完整分片已保留；按「重試」會略過下載並重新合併"
                )
            elif task.retry_count <= task.max_retries:
                delay = min(60, 5 * (2 ** (task.retry_count - 1)))
                task.state = TaskState.RETRY_WAIT
                task.phase = TaskPhase.NONE
                task.wait_reason = WaitReason.RETRY_BACKOFF
                task.retry_at = time.time() + delay
                task.status_detail = f"{delay} 秒後自動重試"
            else:
                task.state = TaskState.FAILED
                task.phase = TaskPhase.NONE
                task.wait_reason = WaitReason.NONE
                task.status_detail = "重試次數用盡，已清除暫存資料"
                self._cleanup(task)
        if message:
            self._append_log(task, message)
        self._changed(task)
        runtime = self.runtimes.get(task_id)
        if runtime is not None:
            runtime.thread.quit()

    def _runtime_closed(self, task_id: str, run_id: str) -> None:
        if self._is_current(task_id, run_id):
            self.runtimes.pop(task_id, None)
        self._save()
        QTimer.singleShot(0, self.pump)

    def _tick(self) -> None:
        now = time.time()
        changed = False
        for task in self.tasks.values():
            if task.state == TaskState.RETRY_WAIT and task.retry_at <= now:
                task.state = TaskState.QUEUED
                task.wait_reason = WaitReason.NONE
                task.status_detail = "等待重試排程"
                task.touch()
                self.task_changed.emit(task.task_id)
                changed = True
        if changed:
            self._save()
        self.pump()

    def _cleanup(self, task: DownloadTask) -> None:
        try:
            safe_remove_work_dir(task.output_path, task.task_id)
        except Exception as exc:
            task.status_detail += f"；暫存清理失敗：{exc}"
            self._append_log(task, f"暫存清理失敗：{exc}")

    def _is_current(self, task_id: str, run_id: str) -> bool:
        runtime = self.runtimes.get(task_id)
        return runtime is not None and runtime.run_id == run_id

    def _append_log(self, task: DownloadTask, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {message.rstrip()}"
        task.logs.append(line)
        if len(task.logs) > 1000:
            del task.logs[:-1000]
        self.log_added.emit(task.task_id, line)

    def _changed(self, task: DownloadTask) -> None:
        task.touch()
        self._save()
        self.task_changed.emit(task.task_id)

    def _save(self) -> None:
        try:
            self.store.save(self.ordered_tasks())
        except OSError:
            pass

    def _wait_text(
        self, task: DownloadTask, reason: WaitReason
    ) -> str:
        if reason == WaitReason.GLOBAL_LIMIT:
            return f"達整體同時任務上限 {self.global_limit}"
        if reason == WaitReason.SITE_LIMIT:
            return (
                f"{self.registry.get(task.provider_id).display_name} "
                f"已達上限 {self.provider_limits.get(task.provider_id, 1)}"
            )
        if reason == WaitReason.DUPLICATE_ACTIVE:
            return "相同影片已有任務執行中"
        if reason == WaitReason.SITE_DISABLED:
            return "此網站的同時任務數設為 0"
        return "等待排程"

    def shutdown(self, timeout_ms: int = 8000) -> None:
        for task_id in list(self.runtimes):
            self.pause(task_id)
        deadline = time.monotonic() + timeout_ms / 1000
        for runtime in list(self.runtimes.values()):
            remaining = max(
                0, int((deadline - time.monotonic()) * 1000)
            )
            runtime.thread.quit()
            runtime.thread.wait(remaining)
        self._save()
