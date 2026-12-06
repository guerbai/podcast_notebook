from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import av
import httpx

from backend.downloads import AudioDownloadError
from backend.rss import fetch_episodes


XIAOYUZHOU_SHOWS = {
    "商业就是这样": "6022a180ef5fdaddc30bb101",
    "半拿铁 | 商业沉浮录": "62382c1103bea1ebfffa1c00",
    "出逃在即": "5f6d93b483c34e85dd9842fa",
    "百车全说丨别人研究车，而我研究你！": "5e4aa684418a84a046bfcbc0",
    "钱粮胡同FM": "5e7cc056418a84a0469754be",
}
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
EPISODE_NUMBER = re.compile(r"^(?:(?:vol|no)\.?\s*|第\s*)?(\d{1,5})\s*(?:[.．、:：\s]|期)", re.I)


@dataclass(frozen=True)
class AudioSource:
    url: str
    expected_duration: float | None


def _duration(value: object) -> float | None:
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _within_duration(actual: float, expected: float) -> bool:
    return abs(actual - expected) <= min(180, max(2, expected * 0.1))


def validate_episode_audio(path: Path, expected_duration: float | None) -> float:
    try:
        with av.open(str(path)) as container:
            duration = _duration((container.duration or 0) / av.time_base)
            if not container.streams.audio or duration is None:
                raise AudioDownloadError("Response has no readable audio stream")
    except (av.error.InvalidDataError, av.error.EOFError) as exc:
        raise AudioDownloadError("Response is not a readable audio file") from exc
    expected = _duration(expected_duration)
    if expected and not _within_duration(duration, expected):
        raise AudioDownloadError(f"Audio duration {duration:.0f}s differs from expected {expected:.0f}s")
    return duration


def _normalized_title(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _published(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except ValueError:
            return None
    return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date


def _rss_episode(task: dict) -> dict:
    episodes = fetch_episodes(task["rss_url"], refresh=True)
    if task.get("episode_guid"):
        exact_guid = [e for e in episodes if e.get("guid") == task["episode_guid"]]
        if len(exact_guid) == 1:
            return exact_guid[0]
        published = _published(task.get("episode_published_at"))
        episodes = [
            episode for episode in episodes
            if published and (date := _published(episode.get("published"))) and abs(date - published) <= timedelta(days=2)
        ]
    exact_title = [e for e in episodes if e["title"] == task["episode_title"]]
    return exact_title[0] if len(exact_title) == 1 else {}


def _matches_episode(title: str, published: datetime | None, expected: float | None, episode: dict) -> bool:
    other_title = episode.get("title")
    if not isinstance(other_title, str):
        return False
    other_date = _published(episode.get("pubDate"))
    other_duration = _duration(episode.get("duration"))
    if published and other_date and abs(other_date - published) > timedelta(days=2):
        return False
    if expected and other_duration and not _within_duration(other_duration, expected):
        return False
    normalized = _normalized_title(title)
    other_normalized = _normalized_title(other_title)
    if normalized and normalized == other_normalized:
        return bool((published and other_date) or (expected and other_duration))
    number = EPISODE_NUMBER.match(title)
    other_number = EPISODE_NUMBER.match(other_title)
    return bool(
        number and other_number and number.group(1) == other_number.group(1)
        and published and other_date and expected and other_duration
        and SequenceMatcher(None, normalized, other_normalized).ratio() >= 0.8
    )


def _xiaoyuzhou_episodes(show_id: str) -> list[dict]:
    try:
        response = httpx.get(
            f"https://www.xiaoyuzhoufm.com/podcast/{show_id}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=12,
        )
        response.raise_for_status()
        match = NEXT_DATA.search(response.text)
        if not match:
            return []
        show = json.loads(match.group(1))["props"]["pageProps"]["podcast"]
        episodes = show["episodes"]
        if show["pid"] == show_id and isinstance(episodes, list):
            return [episode for episode in episodes if isinstance(episode, dict)]
        return []
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return []


def _is_web_url(url: str, *, host: str | None = None) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if host:
        return parsed.scheme == "https" and parsed.netloc == host
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def fallback_audio_sources(task: dict) -> Iterator[AudioSource]:
    rss_episode = _rss_episode(task)
    expected = _duration(rss_episode.get("audio_duration_seconds")) or _duration(task.get("audio_duration_seconds"))
    refreshed_url = rss_episode.get("audio_url", "")
    if refreshed_url and refreshed_url != task["audio_url"] and _is_web_url(refreshed_url):
        yield AudioSource(refreshed_url, expected)

    show_id = XIAOYUZHOU_SHOWS.get(task["podcast_title"])
    if not show_id:
        return
    published = _published(rss_episode.get("published") or task.get("episode_published_at"))
    matches = [
        episode for episode in _xiaoyuzhou_episodes(show_id)
        if _matches_episode(task["episode_title"], published, expected, episode)
    ]
    if len(matches) != 1 or matches[0].get("isPrivateMedia"):
        return
    episode = matches[0]
    url = (episode.get("enclosure") or {}).get("url", "")
    if isinstance(url, str) and url not in {task["audio_url"], refreshed_url} and _is_web_url(url, host="media.xyzcdn.net"):
        yield AudioSource(url, _duration(episode.get("duration")) or expected)
