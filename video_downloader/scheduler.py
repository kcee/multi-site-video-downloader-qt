from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from .models import DownloadTask, TaskState, WaitReason


@dataclass(slots=True)
class ScheduleDecision:
    start_task_ids: list[str]
    wait_reasons: dict[str, WaitReason]
    next_cursor: int


def build_schedule(
    tasks: list[DownloadTask],
    active_task_ids: set[str],
    global_limit: int,
    provider_limits: dict[str, int],
    cursor: int = 0,
) -> ScheduleDecision:
    """以網站輪流挑選工作，並同時保留全域及網站名額。"""
    by_id = {task.task_id: task for task in tasks}
    active = [by_id[task_id] for task_id in active_task_ids if task_id in by_id]
    active_counts = Counter(task.provider_id for task in active)
    active_identities = {task.identity_key for task in active}
    global_used = len(active)

    groups: dict[str, list[DownloadTask]] = defaultdict(list)
    for task in sorted(tasks, key=lambda item: (item.created_at, item.task_id)):
        if task.state == TaskState.QUEUED and task.task_id not in active_task_ids:
            groups[task.provider_id].append(task)

    provider_ids = sorted(groups)
    if provider_ids:
        cursor %= len(provider_ids)
        provider_ids = provider_ids[cursor:] + provider_ids[:cursor]

    starts: list[str] = []
    waiting: dict[str, WaitReason] = {}
    made_progress = True
    while global_used < max(1, global_limit) and made_progress:
        made_progress = False
        for provider_id in provider_ids:
            queue = groups[provider_id]
            if not queue or global_used >= max(1, global_limit):
                continue
            site_limit = max(0, provider_limits.get(provider_id, 1))
            if site_limit == 0 or active_counts[provider_id] >= site_limit:
                continue
            candidate_index = next(
                (
                    index
                    for index, task in enumerate(queue)
                    if task.identity_key not in active_identities
                ),
                None,
            )
            if candidate_index is None:
                continue
            task = queue.pop(candidate_index)
            starts.append(task.task_id)
            active_counts[provider_id] += 1
            active_identities.add(task.identity_key)
            global_used += 1
            made_progress = True

    for provider_id, queue in groups.items():
        site_limit = max(0, provider_limits.get(provider_id, 1))
        for task in queue:
            if site_limit == 0:
                reason = WaitReason.SITE_DISABLED
            elif task.identity_key in active_identities:
                reason = WaitReason.DUPLICATE_ACTIVE
            elif active_counts[provider_id] >= site_limit:
                reason = WaitReason.SITE_LIMIT
            else:
                reason = WaitReason.GLOBAL_LIMIT
            waiting[task.task_id] = reason

    next_cursor = (cursor + 1) % len(provider_ids) if provider_ids else 0
    return ScheduleDecision(starts, waiting, next_cursor)
