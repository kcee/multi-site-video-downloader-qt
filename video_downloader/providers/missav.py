from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

from ..models import DownloadPlan
from .base import BaseProvider, safe_slug


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
MIRRORS = ("missav.ai", "missav.live", "missav.ws")
LOCALES = {"cn", "en", "ja", "ko", "ms", "th", "de", "fr", "vi", "id", "fil", "pt"}
NON_VIDEO = {
    "search", "legacy", "actresses", "genres", "makers", "vip", "saved",
    "history", "playlists", "klive", "clive", "pop", "login",
}


def _segments_without_locales(url: str) -> list[str]:
    parts = [p for p in urlparse(url.strip()).path.split("/") if p]
    while parts and parts[0].lower() in LOCALES:
        parts.pop(0)
    return parts


def _page_candidates(url: str) -> list[str]:
    parsed = urlparse(url.strip())
    current = parsed.hostname or ""
    result: list[str] = []
    for host in (current, *MIRRORS):
        if not host:
            continue
        candidate = parsed._replace(scheme="https", netloc=host).geturl()
        if candidate not in result:
            result.append(candidate)
    return result


def _has_stream_hint(html: str) -> bool:
    return bool(re.search(r"m3u8\|[a-f0-9|]+\|com\|surrit\|https\|video", html, re.I))


def _fetch_playwright(url: str, timeout_ms: int = 45_000) -> tuple[str, str]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as engine:
        browser = engine.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(user_agent=UA, locale="zh-TW")
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(8000)
        html = page.content()
        effective = page.url
        browser.close()
        return html, effective


def _fetch_page(url: str) -> tuple[str, str]:
    headers = {"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"}
    failures: list[str] = []
    candidates = _page_candidates(url)
    for candidate in candidates:
        try:
            response = requests.get(candidate, headers=headers, timeout=45)
            response.raise_for_status()
            if _has_stream_hint(response.text):
                return response.text, response.url
            failures.append(f"{candidate}：頁面沒有播放來源")
        except requests.RequestException as exc:
            failures.append(f"{candidate}：{type(exc).__name__}")

    playwright_missing = False
    for candidate in candidates:
        try:
            html, effective = _fetch_playwright(candidate)
            if _has_stream_hint(html):
                return html, effective
            failures.append(f"{candidate}：瀏覽器頁面沒有播放來源")
        except ImportError:
            playwright_missing = True
            break
        except Exception as exc:
            failures.append(f"{candidate}：Playwright {type(exc).__name__}")
    hint = "；可安裝 playwright 並執行 playwright install chromium" if playwright_missing else ""
    raise RuntimeError(f"所有 MissAV 鏡像均無法取得影片：{'；'.join(failures)}{hint}")


def _headers(referer: str) -> dict[str, str]:
    parsed = urlparse(referer)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": referer,
        "Origin": origin,
    }


def _best_variant(text: str) -> str:
    lines = [line.strip() for line in text.splitlines()]
    variants: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        resolution = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        bandwidth = re.search(r"BANDWIDTH=(\d+)", line)
        uri = next((x for x in lines[index + 1 :] if x and not x.startswith("#")), "")
        if uri:
            area = int(resolution.group(1)) * int(resolution.group(2)) if resolution else 0
            variants.append((area, int(bandwidth.group(1)) if bandwidth else 0, uri))
    if not variants:
        raise RuntimeError("Master playlist 找不到可用畫質")
    return max(variants)[2]


class MissAVProvider(BaseProvider):
    provider_id = "missav"
    display_name = "MissAV"
    default_limit = 1

    def match(self, url: str) -> int:
        return 100 if "missav" in (urlparse(url.strip()).hostname or "").lower() else 0

    def normalize_url(self, url: str) -> str:
        parsed = urlparse(url.strip())
        path = "/" + "/".join(_segments_without_locales(url))
        return f"missav:{path.rstrip('/').lower()}"

    def suggest_slug(self, url: str) -> str:
        parts = _segments_without_locales(url)
        return safe_slug(parts[-1] if parts else "video")

    def _validate_watch_url(self, url: str) -> None:
        parts = _segments_without_locales(url)
        if not parts or parts[0].lower() in NON_VIDEO:
            raise RuntimeError("這不是 MissAV 的單一影片播放頁")

    def resolve(self, url: str) -> DownloadPlan:
        self._validate_watch_url(url)
        html, effective = _fetch_page(url)
        match = re.search(
            r"m3u8\|([a-f0-9|]+)\|com\|surrit\|https\|video", html, re.I
        )
        if not match:
            raise RuntimeError("頁面中找不到 Surrit 影片識別碼")
        uuid = "-".join(reversed([p for p in match.group(1).split("|") if p]))
        master_url = f"https://surrit.com/{uuid}/playlist.m3u8"
        headers = _headers(effective)
        session = requests.Session()
        master = session.get(master_url, headers=headers, timeout=120)
        master.raise_for_status()
        playlist_url = urljoin(master_url, _best_variant(master.text))
        media = session.get(playlist_url, headers=headers, timeout=120)
        media.raise_for_status()
        segments = [
            line.strip() for line in media.text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not segments:
            raise RuntimeError("Media playlist 沒有任何影片分片")
        return DownloadPlan(
            provider_id=self.provider_id,
            identity_key=self.identity_key(url),
            original_url=url,
            effective_url=effective,
            slug=self.suggest_slug(url),
            playlist_url=playlist_url,
            referer=effective,
            segments=segments,
            headers=headers,
        )

    def segment_filename(self, segment_url: str, index: int) -> str:
        name = Path(urlparse(segment_url).path).name
        if re.search(r"\.jpe?g$", name, re.I):
            return re.sub(r"\.jpe?g$", ".ts", name, flags=re.I)
        return name if name.lower().endswith(".ts") else f"{index:06d}.ts"
