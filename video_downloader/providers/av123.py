from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import urljoin, urlparse

import requests

from ..models import DownloadPlan
from .base import BaseProvider, safe_slug


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def _headers(referer: str | None = None) -> dict[str, str]:
    result = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        result["Referer"] = referer
    return result


def _best_playlist(session: requests.Session, master_url: str, referer: str) -> tuple[str, list[str]]:
    headers = _headers(referer)
    master = session.get(master_url, headers=headers, timeout=60)
    master.raise_for_status()
    lines = [line.strip() for line in master.text.splitlines()]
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
    playlist_url = urljoin(master_url, max(variants)[2]) if variants else master_url
    media = session.get(playlist_url, headers=headers, timeout=60)
    media.raise_for_status()
    segments = [
        line.strip() for line in media.text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not segments:
        raise RuntimeError("Media playlist 沒有任何影片分片")
    return playlist_url, segments


class AV123Provider(BaseProvider):
    provider_id = "123av"
    display_name = "123AV"
    default_limit = 1

    def match(self, url: str) -> int:
        host = (urlparse(url.strip()).hostname or "").lower()
        return 100 if host == "123av.com" or host.endswith(".123av.com") else 0

    def normalize_url(self, url: str) -> str:
        parsed = urlparse(url.strip())
        return f"123av:{parsed.path.rstrip('/').lower()}"

    def suggest_slug(self, url: str) -> str:
        value = urlparse(url.strip()).path.rstrip("/").split("/")[-1] or "video"
        return safe_slug(value)

    def resolve(self, url: str) -> DownloadPlan:
        session = requests.Session()
        page = session.get(url, headers=_headers(), timeout=60)
        page.raise_for_status()
        match = re.search(r"player\(JSON\.parse\('(.*?)'\)", page.text, re.S)
        if not match:
            raise RuntimeError("123AV 頁面找不到內嵌播放器")
        encoded = re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda item: chr(int(item.group(1), 16)),
            html_lib.unescape(match.group(1)),
        )
        try:
            episodes = json.loads(encoded)
            player_url = str(episodes[0]["url"]).replace("\\/", "/")
        except (IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("123AV 播放器資料格式無效") from exc
        player_id = re.search(r"/e/([A-Za-z0-9_]+)", urlparse(player_url).path)
        if not player_id:
            raise RuntimeError("無法辨識 123AV 播放器網址")
        stream_response = session.get(
            urljoin(player_url, "/stream"),
            params={"id": player_id.group(1)},
            headers={**_headers(player_url), "Accept": "application/json, text/plain, */*"},
            timeout=60,
        )
        stream_response.raise_for_status()
        try:
            master_url = str(stream_response.json()["media"]["stream"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("123AV 播放器未回傳 HLS 網址") from exc
        playlist_url, segments = _best_playlist(session, master_url, player_url)
        return DownloadPlan(
            provider_id=self.provider_id,
            identity_key=self.identity_key(url),
            original_url=url,
            effective_url=url,
            slug=self.suggest_slug(url),
            playlist_url=playlist_url,
            referer=player_url,
            segments=segments,
            headers=_headers(player_url),
        )
