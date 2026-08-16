from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any


HISTORY_DIRNAME = ".video-download-history"
WORK_DIRNAME = ".video-download-work"


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.tmp")
    temp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(path)


def validate_media(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 1024:
            return False
        import av

        with av.open(str(path)) as container:
            return any(stream.type == "video" for stream in container.streams)
    except Exception:
        return False


def _history_path(output_root: Path, identity_key: str) -> Path:
    digest = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
    return output_root / HISTORY_DIRNAME / f"{digest}.json"


def find_completed_download(
    output_root: Path,
    identity_key: str,
    suggested_slug: str,
) -> Path | None:
    """先查成功紀錄，再檢查舊版同名 MP4；兩者都必須通過媒體驗證。"""
    root = output_root.expanduser().resolve()
    marker = _history_path(root, identity_key)
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            candidate = Path(str(data["final_path"])).expanduser().resolve()
            candidate.relative_to(root)
            if data.get("identity_key") == identity_key and validate_media(candidate):
                return candidate
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass

    legacy = (root / f"{suggested_slug}.mp4").resolve()
    try:
        legacy.relative_to(root)
    except ValueError:
        return None
    return legacy if validate_media(legacy) else None


def record_completed_download(
    output_root: Path,
    identity_key: str,
    provider_id: str,
    source_url: str,
    final_path: Path,
) -> None:
    atomic_write_json(
        _history_path(output_root.resolve(), identity_key),
        {
            "version": 1,
            "identity_key": identity_key,
            "provider_id": provider_id,
            "source_url": source_url,
            "final_path": str(final_path.resolve()),
            "size": final_path.stat().st_size,
        },
    )


def task_work_dir(output_root: Path, task_id: str) -> Path:
    return (output_root.expanduser().resolve() / WORK_DIRNAME / task_id).resolve()


def _is_reparse_point(path: Path) -> bool:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except OSError:
        return True


def safe_remove_work_dir(output_root: Path, task_id: str) -> None:
    root = output_root.expanduser().resolve()
    work_root = (root / WORK_DIRNAME).resolve()
    target = (work_root / task_id).resolve()
    if target.parent != work_root or not target.is_dir():
        return
    if target.is_symlink() or _is_reparse_point(target):
        raise RuntimeError(f"拒絕刪除連結型暫存資料夾：{target}")
    for item in target.rglob("*"):
        if item.is_symlink() or _is_reparse_point(item):
            raise RuntimeError(f"暫存資料夾含有連結，已停止清理：{item}")
    shutil.rmtree(target)
    try:
        work_root.rmdir()
    except OSError:
        pass


def unique_final_path(output_root: Path, slug: str) -> Path:
    root = output_root.expanduser().resolve()
    candidate = root / f"{slug}.mp4"
    if not candidate.exists():
        return candidate
    index = 1
    while True:
        candidate = root / f"{slug}_{index}.mp4"
        if not candidate.exists():
            return candidate
        index += 1


def ts_file_valid(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 188:
            return False
        with path.open("rb") as stream:
            return stream.read(1) == b"G"
    except OSError:
        return False
