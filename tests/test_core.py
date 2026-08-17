from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_downloader.models import DownloadTask, TaskState, WaitReason
from PySide6.QtCore import QCoreApplication
from video_downloader.manager import TaskManager
from video_downloader.mux import _safe_stream_time_base
from video_downloader.worker import calculate_run_metrics
from video_downloader.persistence import TaskStore
from video_downloader.providers.registry import ProviderRegistry
from video_downloader.scheduler import build_schedule
from video_downloader.storage import (
    find_completed_download,
    record_completed_download,
    task_work_dir,
)


def make_task(provider: str, identity: str, created: float) -> DownloadTask:
    return DownloadTask(
        url=f"https://example.test/{identity}",
        provider_id=provider,
        output_root=".",
        identity_key=identity,
        created_at=created,
    )


class ProviderRegistryTests(unittest.TestCase):
    def test_builtin_providers_are_discovered(self) -> None:
        registry = ProviderRegistry()
        registry.discover()
        self.assertIn("missav", registry.providers)
        self.assertIn("123av", registry.providers)
        self.assertEqual(
            registry.match("https://missav.ai/abc").provider_id, "missav"
        )
        self.assertEqual(
            registry.match("https://123av.com/en/v/abc").provider_id, "123av"
        )


class SchedulerTests(unittest.TestCase):
    def test_global_and_site_limits(self) -> None:
        tasks = [
            make_task("missav", "m1", 1),
            make_task("missav", "m2", 2),
            make_task("123av", "a1", 3),
        ]
        decision = build_schedule(
            tasks,
            set(),
            global_limit=2,
            provider_limits={"missav": 1, "123av": 2},
        )
        started = {tasks_by_id.provider_id for tasks_by_id in tasks if tasks_by_id.task_id in decision.start_task_ids}
        self.assertEqual(started, {"missav", "123av"})
        waiting_task = next(
            task for task in tasks if task.task_id not in decision.start_task_ids
        )
        self.assertEqual(
            decision.wait_reasons[waiting_task.task_id], WaitReason.SITE_LIMIT
        )

    def test_duplicate_identity_does_not_run_together(self) -> None:
        first = make_task("missav", "same-video", 1)
        second = make_task("missav", "same-video", 2)
        first.state = TaskState.RUNNING
        decision = build_schedule(
            [first, second],
            {first.task_id},
            global_limit=2,
            provider_limits={"missav": 2},
        )
        self.assertEqual(decision.start_task_ids, [])
        self.assertEqual(
            decision.wait_reasons[second.task_id],
            WaitReason.DUPLICATE_ACTIVE,
        )

    def test_disabled_site_stays_queued(self) -> None:
        task = make_task("missav", "m1", 1)
        decision = build_schedule(
            [task], set(), global_limit=3, provider_limits={"missav": 0}
        )
        self.assertEqual(decision.start_task_ids, [])
        self.assertEqual(
            decision.wait_reasons[task.task_id], WaitReason.SITE_DISABLED
        )


class ExistingDownloadTests(unittest.TestCase):
    def test_success_history_is_checked_before_download(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video = root / "sample.mp4"
            video.write_bytes(b"valid-video")
            with patch(
                "video_downloader.storage.validate_media", return_value=True
            ):
                record_completed_download(
                    root,
                    "missav:/sample",
                    "missav",
                    "https://missav.ai/sample",
                    video,
                )
                found = find_completed_download(
                    root, "missav:/sample", "sample"
                )
            self.assertEqual(found, video.resolve())


class MergeRegressionTests(unittest.TestCase):
    def test_time_base_getter_exception_is_tolerated(self) -> None:
        class DecoderContext:
            @property
            def time_base(self):
                raise RuntimeError("Cannot access 'time_base' as a decoder")

        class OutputStream:
            time_base = None
            codec_context = DecoderContext()

        self.assertIsNone(_safe_stream_time_base(OutputStream()))

    def test_merge_failure_preserves_completed_segments(self) -> None:
        QCoreApplication.instance() or QCoreApplication([])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            registry = ProviderRegistry()
            registry.discover()
            manager = TaskManager(registry, TaskStore(root / "tasks.json"))
            task = DownloadTask(
                url="https://missav.ai/sample",
                provider_id="missav",
                output_root=str(root),
                identity_key="missav:sample",
            )
            manager.tasks[task.task_id] = task
            work_dir = task_work_dir(root, task.task_id)
            work_dir.mkdir(parents=True)
            sentinel = work_dir / "segments-preserved.txt"
            sentinel.write_text("keep", encoding="utf-8")

            with patch.object(manager, "_is_current", return_value=True):
                manager._on_finished(
                    task.task_id,
                    "test-run",
                    "failed",
                    {
                        "message": "mux failed",
                        "data": {
                            "preserve_work": True,
                            "failure_phase": "merging",
                        },
                    },
                )

            self.assertEqual(task.state, TaskState.FAILED)
            self.assertTrue(sentinel.is_file())
            self.assertIn("完整分片已保留", task.status_detail)

    def test_resume_metrics_ignore_previous_downloads(self) -> None:
        speed, eta = calculate_run_metrics(
            run_bytes=2_000_000,
            run_segments=2,
            remaining_segments=8,
            elapsed_seconds=4.0,
        )
        self.assertEqual(speed, 500_000.0)
        self.assertEqual(eta, 16.0)


if __name__ == "__main__":
    unittest.main()
