from __future__ import annotations

import json
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import urljoin

import requests
from PySide6.QtCore import QObject, Signal, Slot

from .models import DownloadPlan, DownloadTask, TaskPhase
from .mux import mux_ts_to_mp4
from .providers.base import BaseProvider
from .storage import (
    atomic_write_json,
    find_completed_download,
    record_completed_download,
    safe_remove_work_dir,
    task_work_dir,
    ts_file_valid,
    unique_final_path,
    validate_media,
)


class PauseRequested(Exception):
    pass


class CancelRequested(Exception):
    pass


def calculate_run_metrics(
    run_bytes: int,
    run_segments: int,
    remaining_segments: int,
    elapsed_seconds: float,
) -> tuple[float, float]:
    """只依本次啟動後的新下載量計算速度與剩餘時間。"""
    if run_bytes <= 0 or run_segments <= 0 or elapsed_seconds <= 0:
        return 0.0, 0.0
    speed_bps = run_bytes / elapsed_seconds
    eta_seconds = (
        elapsed_seconds * max(0, remaining_segments) / run_segments
    )
    return speed_bps, eta_seconds


class TaskControl:
    def __init__(self) -> None:
        self._pause = threading.Event()
        self._cancel = threading.Event()

    def request_pause(self) -> None:
        self._pause.set()

    def request_cancel(self) -> None:
        self._cancel.set()

    def checkpoint(self) -> None:
        if self._cancel.is_set():
            raise CancelRequested()
        if self._pause.is_set():
            raise PauseRequested()

    def sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.checkpoint()
            time.sleep(min(0.2, deadline - time.monotonic()))


class TaskWorker(QObject):
    phase_changed = Signal(str, str, str)
    progress = Signal(str, str, int, int, object, float, float)
    log_line = Signal(str, str, str)
    finished = Signal(str, str, str, object)

    def __init__(
        self,
        task: DownloadTask,
        provider: BaseProvider,
        run_id: str,
        control: TaskControl,
    ) -> None:
        super().__init__()
        self.task = task
        self.provider = provider
        self.run_id = run_id
        self.control = control

    def _log(self, message: str) -> None:
        self.log_line.emit(self.task.task_id, self.run_id, message)

    def _phase(self, phase: TaskPhase, detail: str = "") -> None:
        self.phase_changed.emit(self.task.task_id, self.run_id, f"{phase.value}|{detail}")

    def _finish(self, outcome: str, message: str = "", data: object = None) -> None:
        self.finished.emit(
            self.task.task_id,
            self.run_id,
            outcome,
            {"message": message, "data": data},
        )

    @Slot()
    def run(self) -> None:
        partial: Path | None = None
        segments_complete = False
        try:
            output_root = self.task.output_path
            output_root.mkdir(parents=True, exist_ok=True)
            self._phase(TaskPhase.CHECKING, "檢查輸出資料夾是否已有成功結果")
            existing = find_completed_download(
                output_root,
                self.task.identity_key,
                self.provider.suggest_slug(self.task.url),
            )
            if existing is not None:
                self._finish("skipped", "輸出資料夾已有成功下載的影片", str(existing))
                return

            self.control.checkpoint()
            self._phase(TaskPhase.RESOLVING, "解析影片來源")
            self._log(f"正在由 {self.provider.display_name} 解析影片來源")
            plan = self.provider.resolve(self.task.url)
            existing = find_completed_download(
                output_root, plan.identity_key, plan.slug
            )
            if existing is not None:
                self._finish("skipped", "解析後確認影片已成功下載", str(existing))
                return

            self.control.checkpoint()
            work_dir = task_work_dir(output_root, self.task.task_id)
            segment_dir = work_dir / "segments"
            segment_dir.mkdir(parents=True, exist_ok=True)
            state_path = work_dir / "state.json"
            done: set[int] = set()
            if state_path.is_file():
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    if (
                        state.get("identity_key") == plan.identity_key
                        and state.get("segments") == plan.segments
                    ):
                        done = {int(value) for value in state.get("done", [])}
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    done = set()

            def segment_path(index: int, segment: str) -> Path:
                url = urljoin(plan.playlist_url, segment)
                name = self.provider.segment_filename(url, index)
                return segment_dir / f"{index:06d}_{name}"

            done = {
                index
                for index in done
                if 1 <= index <= len(plan.segments)
                and ts_file_valid(segment_path(index, plan.segments[index - 1]))
            }
            for index, segment in enumerate(plan.segments, start=1):
                if ts_file_valid(segment_path(index, segment)):
                    done.add(index)

            def save_state() -> None:
                atomic_write_json(
                    state_path,
                    {
                        "version": 1,
                        "identity_key": plan.identity_key,
                        "playlist_url": plan.playlist_url,
                        "segments": plan.segments,
                        "done": sorted(done),
                    },
                )

            save_state()
            total = len(plan.segments)
            bytes_done = sum(
                segment_path(i, plan.segments[i - 1]).stat().st_size
                for i in done
                if ts_file_valid(segment_path(i, plan.segments[i - 1]))
            )
            run_bytes = 0
            run_segments = 0
            run_started = time.monotonic()
            self._phase(TaskPhase.DOWNLOADING, f"{len(done)}/{total} 分片")
            self.progress.emit(
                self.task.task_id, self.run_id, len(done), total,
                bytes_done, 0.0, 0.0,
            )
            session = requests.Session()
            session.headers.update(plan.headers)

            for index, segment in enumerate(plan.segments, start=1):
                self.control.checkpoint()
                destination = segment_path(index, segment)
                if index in done and ts_file_valid(destination):
                    continue

                temp = destination.with_suffix(destination.suffix + ".part")
                last_error: Exception | None = None
                for attempt in range(1, 7):
                    self.control.checkpoint()
                    try:
                        response = session.get(
                            urljoin(plan.playlist_url, segment), timeout=120
                        )
                        response.raise_for_status()
                        if len(response.content) < 188 or response.content[:1] != b"G":
                            raise RuntimeError("伺服器回傳的內容不是 MPEG-TS 分片")
                        temp.write_bytes(response.content)
                        temp.replace(destination)
                        chunk_size = destination.stat().st_size
                        run_bytes += chunk_size
                        run_segments += 1
                        bytes_done += chunk_size
                        done.add(index)
                        save_state()
                        last_error = None
                        break
                    except (PauseRequested, CancelRequested):
                        raise
                    except Exception as exc:
                        last_error = exc
                        try:
                            temp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        if attempt < 6:
                            self._log(
                                f"分片 {index}/{total} 第 {attempt} 次失敗，"
                                f"{min(20, attempt * 2)} 秒後重試：{exc}"
                            )
                            self.control.sleep(min(20, attempt * 2))
                if last_error is not None:
                    raise RuntimeError(
                        f"分片 {index}/{total} 重試後仍下載失敗"
                    ) from last_error
                elapsed = max(0.001, time.monotonic() - run_started)
                speed_bps, eta_seconds = calculate_run_metrics(
                    run_bytes,
                    run_segments,
                    total - len(done),
                    elapsed,
                )
                self.progress.emit(
                    self.task.task_id, self.run_id, len(done), total,
                    bytes_done, speed_bps, eta_seconds,
                )
                if index == 1 or index % 50 == 0 or index == total:
                    self._log(f"已完成分片 {index}/{total}")

            self.control.checkpoint()
            self._phase(TaskPhase.MERGING, "合併為 MP4")
            paths = [segment_path(i, segment) for i, segment in enumerate(plan.segments, 1)]
            if not all(ts_file_valid(path) for path in paths):
                raise RuntimeError("合併前發現缺少或損毀的分片")
            segments_complete = True
            partial = work_dir / f"{plan.slug}.partial.mp4"
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            muxer = mux_ts_to_mp4(
                paths, partial, self.control.checkpoint, self._log
            )
            self._log(f"{muxer} 合併完成，正在驗證 MP4")
            if not validate_media(partial):
                raise RuntimeError("合併後的 MP4 未通過媒體驗證")

            self.control.checkpoint()
            self._phase(TaskPhase.CLEANING, "移動結果並清除分片")
            target = unique_final_path(output_root, plan.slug)
            partial.replace(target)
            partial = None
            record_completed_download(
                output_root,
                plan.identity_key,
                plan.provider_id,
                plan.original_url,
                target,
            )
            safe_remove_work_dir(output_root, self.task.task_id)
            self._finish("completed", "下載、驗證及清理完成", str(target))
        except PauseRequested:
            if partial is not None:
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
            self._finish("paused", "已在安全位置暫停")
        except CancelRequested:
            if partial is not None:
                try:
                    partial.unlink(missing_ok=True)
                except OSError:
                    pass
            self._finish("canceled", "任務已取消")
        except Exception as exc:
            self._log(traceback.format_exc())
            self._finish(
                "failed",
                str(exc),
                {
                    "preserve_work": segments_complete,
                    "failure_phase": (
                        "merging" if segments_complete else self.task.phase.value
                    ),
                },
            )
