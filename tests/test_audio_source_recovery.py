from concurrent.futures import Executor
from datetime import datetime, timedelta, timezone
import wave

from fastapi.testclient import TestClient

from backend import audio_sources, tasks
from backend.app import create_app
from backend.db import create_task, get_task, init_db, list_tasks, update_task
from backend.downloads import AudioDownloadError
from backend.maintenance import maintain_tasks


class RecordingExecutor(Executor):
    def __init__(self):
        self.pending = []

    def submit(self, fn, *args, **kwargs):
        self.pending.append((fn, args, kwargs))


def podcast_task(db_path, **overrides):
    init_db(db_path)
    return create_task({
        "podcast_title": "商业就是这样",
        "episode_title": "Vol.284 什么公司能同时做行车记录仪、电动拖钓马达和马用心率监测器？",
        "rss_url": "https://example.com/feed.xml",
        "audio_url": "https://example.com/original.m4a",
        "audio_duration_seconds": 40.0,
        "episode_guid": "original-guid",
        "episode_published_at": "2026-12-03T00:00:00Z",
        **overrides,
    }, db_path)


def write_wave(path, seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        out.writeframes(b"\0\0" * (8000 * seconds))


def test_audio_source_resolution_checks_identity_and_uses_fresh_rss(monkeypatch, tmp_path):
    task = podcast_task(tmp_path / "app.db")
    calls = []

    def load_feed(url, *, refresh):
        calls.append((url, refresh))
        return [{
            "guid": "original-guid", "published": "Thu, 03 Dec 2026 00:00:00 GMT",
            "audio_url": "https://example.com/refreshed.m4a", "audio_duration_seconds": 40,
        }]

    good = {
        "title": "Vol.284 什么公司能同时做行车记录仪、电动拖钓马达、航空驾驶舱显示器和马用心率监测器？",
        "pubDate": "2026-12-02T23:00:00Z", "duration": 40,
        "enclosure": {"url": "https://media.xyzcdn.net/show/episode.m4a"},
    }
    stale = {**good, "pubDate": "2026-10-01T00:00:00Z"}
    short = {**good, "duration": 8}
    similar_other_episode = {**good, "title": good["title"].replace("284", "285")}
    monkeypatch.setattr(audio_sources, "fetch_episodes", load_feed)
    monkeypatch.setattr(audio_sources, "_xiaoyuzhou_episodes", lambda show: [stale, short, similar_other_episode, good])

    assert [source.url for source in audio_sources.fallback_audio_sources(task)] == [
        "https://example.com/refreshed.m4a", "https://media.xyzcdn.net/show/episode.m4a",
    ]
    assert calls == [(task["rss_url"], True)]
    monkeypatch.setattr(audio_sources, "_xiaoyuzhou_episodes", lambda show: [good, dict(good)])
    assert len(list(audio_sources.fallback_audio_sources(task))) == 1


def test_task_skips_short_audio_and_persists_the_working_source(monkeypatch, tmp_path):
    db_path = tmp_path / "app.db"
    task = podcast_task(db_path)
    short_url = "https://alternate.example/placeholder.wav"
    good_url = "https://media.xyzcdn.net/show/episode.wav"
    calls = []

    def download(url, path, **kwargs):
        calls.append(url)
        if url == task["audio_url"]:
            raise AudioDownloadError("HTTP 403")
        write_wave(path, 8 if url == short_url else 40)
        return path

    def transcribe(path, title, **kwargs):
        assert path.is_file()
        output = tmp_path / "transcript.txt"
        output.write_text("transcribed full episode")
        return output

    monkeypatch.setattr(tasks, "DOWNLOADS_DIR", tmp_path / "downloads")
    monkeypatch.setattr(tasks, "download_audio", download)
    monkeypatch.setattr(tasks, "transcribe_audio", transcribe)
    monkeypatch.setattr(tasks, "fallback_audio_sources", lambda task: iter((
        audio_sources.AudioSource(short_url, 40),
        audio_sources.AudioSource(good_url, 40),
    )))
    tasks.run_task(task["id"], db_path)

    result = get_task(task["id"], db_path)
    assert calls == [task["audio_url"], short_url, good_url]
    assert result["status"] == "completed"
    assert result["audio_url"] == good_url
    assert result["audio_duration_seconds"] == 40
    assert not list((tmp_path / "downloads").glob("*placeholder.wav"))
    assert [row["id"] for row in list_tasks(db_path)] == [task["id"]]


def test_waiting_for_source_rechecks_same_task_only_when_due(monkeypatch, tmp_path):
    db_path = tmp_path / "app.db"
    task = podcast_task(db_path)
    executor = RecordingExecutor()
    monkeypatch.setattr(tasks, "DOWNLOADS_DIR", tmp_path / "downloads")

    def unavailable(*args, **kwargs):
        raise AudioDownloadError("HTTP 403")

    monkeypatch.setattr(tasks, "download_audio", unavailable)
    monkeypatch.setattr(tasks, "fallback_audio_sources", lambda task: iter(()))
    tasks.run_task(task["id"], db_path)
    waiting = get_task(task["id"], db_path)
    assert waiting["status"] == "waiting_for_source"
    assert waiting["source_retry_count"] == 1
    due = datetime.fromisoformat(waiting["source_retry_at"])
    assert due - datetime.fromisoformat(waiting["finished_at"]) == timedelta(hours=12)

    first = maintain_tasks(db_path=db_path, now=due - timedelta(seconds=1), executor=executor)
    assert first.restarted_task_ids == []
    client = TestClient(create_app(db_path=db_path, executor=executor))
    assert client.post(f"/api/tasks/{task['id']}/restart?automatic=true").json()["result"] == "skipped"
    result = maintain_tasks(db_path=db_path, now=due + timedelta(seconds=1), executor=executor)
    assert result.restarted_task_ids == [task["id"]]
    assert result.replacement_task_ids == []
    assert len(executor.pending) == 1
    fn, args, kw = executor.pending.pop()
    fn(*args, **kw)
    waiting = get_task(task["id"], db_path)
    assert waiting["status"] == "waiting_for_source"
    assert waiting["source_retry_count"] == 2
    assert datetime.fromisoformat(waiting["source_retry_at"]) - datetime.fromisoformat(waiting["finished_at"]) == timedelta(days=1)


def test_old_download_failure_retries_in_place_from_the_app(tmp_path):
    db_path = tmp_path / "app.db"
    task = podcast_task(db_path)
    finished = datetime.now(timezone.utc) - timedelta(hours=2)
    update_task(task["id"], {
        "status": "failed", "progress_stage": "failed",
        "error_message": "Command ['/usr/bin/curl'] returned non-zero exit status 56.",
        "started_at": finished.isoformat(), "finished_at": finished.isoformat(), "is_favorite": 1,
    }, db_path)
    executor = RecordingExecutor()
    client = TestClient(create_app(db_path=db_path, executor=executor))
    result = client.post(f"/api/tasks/{task['id']}/restart?automatic=true").json()
    assert result["task"]["id"] == task["id"]
    assert result["task"]["is_favorite"] == 1
    assert result["task"]["status"] == "queued"
    assert client.post(f"/api/tasks/{task['id']}/restart?automatic=true").json()["result"] == "skipped"
    assert client.post(f"/api/tasks/{task['id']}/restart").json()["result"] == "skipped"
    assert len(executor.pending) == 1
