from __future__ import annotations

import re
from abc import ABC, abstractmethod
from pathlib import Path

from ..models import DownloadPlan


INVALID_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_slug(value: str) -> str:
    cleaned = INVALID_FILENAME.sub("_", value.strip()).rstrip(" .")
    return cleaned or "video"


class BaseProvider(ABC):
    api_version = 1
    provider_id = ""
    display_name = ""
    default_limit = 1

    @abstractmethod
    def match(self, url: str) -> int:
        """0 表示不支援，數值較高者優先。"""

    @abstractmethod
    def normalize_url(self, url: str) -> str:
        pass

    @abstractmethod
    def suggest_slug(self, url: str) -> str:
        pass

    @abstractmethod
    def resolve(self, url: str) -> DownloadPlan:
        pass

    def identity_key(self, url: str) -> str:
        return f"{self.provider_id}:{self.normalize_url(url)}"

    def segment_filename(self, segment_url: str, index: int) -> str:
        return f"{index:06d}.ts"

    def validate_url(self, url: str) -> None:
        if self.match(url) <= 0:
            raise RuntimeError(f"{self.display_name} 無法處理這個網址")

    def expected_output(self, output_root: Path, url: str) -> Path:
        return output_root / f"{self.suggest_slug(url)}.mp4"
