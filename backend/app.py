from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, StrictBool

from backend.codex_summaries import SUMMARY_FIELDS, SummaryKind, generate_task_summary, needs_summary
from backend.db import get_task, init_db, list_task_events
from backend.podcast_search import search_podcasts
from backend.rss import fetch_episodes
from backend.summarizer import (
    SummaryAlreadyExistsError,
    SummaryNotConfiguredError,
    SummaryProviderError,
    SummaryTaskNotFoundError,
    SummaryTranscriptMissingError,
    generate_task_summarize,
)
from backend.tasks import (
    TaskCreate,
    enqueue_task,
    get_task_detail,
    get_task_summary,
    get_task_text_file,
    list_task_details,
    migrate_shownotes_to_files,
    remove_task,
    restart_task,
    set_task_favorite,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT_DIR / "frontend"


class SummarizeGenerateRequest(BaseModel):
    lang: str = "zh-CN"
    kind: SummaryKind = "detail"


class FavoriteUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    favorite: StrictBool


def _episode_list_item(episode: dict[str, Any]) -> dict[str, Any]:
    item = {
        "title": episode.get("title", ""),
        "guid": episode.get("guid"),
        "audio_url": episode.get("audio_url", ""),
        "published": episode.get("published", ""),
    }
    if episode.get("audio_duration_seconds") is not None:
        item["audio_duration_seconds"] = episode["audio_duration_seconds"]
    return item


def create_app(db_path: str | Path | None = None, executor: ThreadPoolExecutor | None = None) -> FastAPI:
    app = FastAPI(title="Podcast Notebook")
    app.state.db_path = Path(db_path) if db_path is not None else None
    app.state.executor = executor or ThreadPoolExecutor(max_workers=2, thread_name_prefix="podcast-task")
    init_db(app.state.db_path)
    migrate_shownotes_to_files(app.state.db_path)

    @app.get("/api/health")
    def healthcheck() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/search/podcasts")
    def podcast_search(q: str) -> dict[str, list[dict[str, Any]]]:
        try:
            results = search_podcasts(q)
        except Exception:
            results = []
        return {"items": results}

    @app.get("/api/search/episodes")
    def episode_search(rss_url: str, q: str = "", limit: int | None = None) -> dict[str, list[dict[str, Any]]]:
        results = fetch_episodes(rss_url, q)
        if limit is not None and limit > 0:
            results = results[:limit]
        return {"items": [_episode_list_item(episode) for episode in results]}

    @app.get("/api/tasks")
    def task_list() -> dict[str, list[dict[str, Any]]]:
        return {"items": list_task_details(app.state.db_path)}

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: int) -> dict[str, Any]:
        task = get_task_detail(task_id, app.state.db_path)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @app.get("/api/tasks/{task_id}/events")
    def task_events(task_id: int) -> dict[str, list[dict[str, Any]]]:
        if get_task(task_id, app.state.db_path) is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"items": list_task_events(task_id, app.state.db_path)}

    @app.get("/api/tasks/{task_id}/summary")
    def task_summary(task_id: int) -> dict[str, Any]:
        summary = get_task_summary(task_id, app.state.db_path)
        if summary is None:
            raise HTTPException(status_code=404, detail="Summary not found")
        return summary

    @app.get("/api/tasks/{task_id}/shownotes")
    def task_shownotes(task_id: int) -> dict[str, Any]:
        shownotes = get_task_text_file(task_id, "shownotes", app.state.db_path)
        if shownotes is None:
            raise HTTPException(status_code=404, detail="Shownotes not found")
        return shownotes

    @app.get("/api/tasks/{task_id}/summarize")
    def task_summarize(task_id: int, lang: str = "zh-CN") -> dict[str, Any]:
        field = "summarize_en" if lang == "en" else "summarize"
        summarize = get_task_text_file(task_id, field, app.state.db_path)
        if lang != "en":
            brief = get_task_text_file(task_id, "summarize_brief", app.state.db_path)
            if brief is not None:
                if summarize is None:
                    summarize = {"title": brief["title"], "content": "", "path": ""}
                summarize["brief_content"] = brief["content"]
        if summarize is None:
            raise HTTPException(status_code=404, detail="Summarize not found")
        return summarize

    @app.post("/api/tasks/{task_id}/summarize")
    def task_generate_summarize(task_id: int, payload: SummarizeGenerateRequest) -> dict[str, Any]:
        try:
            if payload.lang == "en":
                if payload.kind != "detail":
                    raise HTTPException(status_code=422, detail="English only supports detail summaries")
                task = generate_task_summarize(task_id, payload.lang, app.state.db_path)
            else:
                existing = get_task(task_id, app.state.db_path)
                if existing is None:
                    raise SummaryTaskNotFoundError("Task not found")
                if existing.get(SUMMARY_FIELDS[payload.kind]):
                    raise SummaryAlreadyExistsError("Summary already exists")
                if not needs_summary(existing, payload.kind):
                    raise SummaryTranscriptMissingError("A completed task with a transcript is required")
                task = generate_task_summary(task_id, payload.kind, app.state.db_path)
                if task is None:
                    raise SummaryAlreadyExistsError("Task changed during summary generation; refresh and retry")
        except SummaryTaskNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SummaryAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SummaryTranscriptMissingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except SummaryNotConfiguredError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except SummaryProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"task": task, "result": "generated"}

    @app.post("/api/tasks", status_code=201)
    def task_create(payload: TaskCreate):
        result = enqueue_task(payload, app.state.db_path, app.state.executor)
        if result["result"] == "existing":
            return JSONResponse(result, status_code=200)
        return result

    @app.put("/api/tasks/{task_id}/favorite")
    def task_favorite(task_id: int, payload: FavoriteUpdateRequest) -> dict[str, Any]:
        task = set_task_favorite(task_id, payload.favorite, app.state.db_path)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"task": task, "result": "updated"}

    @app.delete("/api/tasks/{task_id}")
    def task_delete(task_id: int):
        result = remove_task(task_id, app.state.db_path)
        if result is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return result

    @app.post("/api/tasks/{task_id}/restart")
    def task_restart(task_id: int, automatic: bool = False):
        result = restart_task(task_id, app.state.db_path, app.state.executor, automatic=automatic)
        if result is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return result

    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(
            FRONTEND_DIR / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    return app
