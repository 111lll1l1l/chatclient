"""FastAPI application: JSON API, SSE chat stream and the static web UI."""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .config import ConfigStore, Profile, ProfileNotFound, normalise_base_url, profile_view
from .groups import GroupNotFound, GroupStore
from .llm import UpstreamError, list_models, stream_chat
from .model_cache import ModelCache
from .storage import now_iso
from .store import (
    DEFAULT_TITLE,
    CorruptSession,
    InvalidSessionId,
    Message,
    ReasoningEffort,
    Session,
    SessionNotFound,
    SessionStore,
    make_title,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def default_data_dir() -> Path:
    """``$CHATCLIENT_DATA_DIR`` if set, otherwise ``./data``."""
    return Path(os.environ.get("CHATCLIENT_DATA_DIR", "data")).resolve()


# --- request bodies ---------------------------------------------------------


class ProfileBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    base_url: str
    api_key: str = ""
    default_model: str = ""
    # Extra request headers; a value may contain {session_id}.
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return normalise_base_url(value)


class ProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    base_url: str | None = None
    # None keeps the stored key; "" clears it.
    api_key: str | None = None
    default_model: str | None = None
    # None keeps the stored headers; {} clears them.
    headers: dict[str, str] | None = None

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str | None) -> str | None:
        return None if value is None else normalise_base_url(value)


class SessionCreate(BaseModel):
    profile_id: str | None = None
    model: str = ""
    system_prompt: str = ""
    # None means "auto": use the provider's own default.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    reasoning_effort: ReasoningEffort | None = None


class SessionPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    profile_id: str | None = None
    model: str | None = None
    system_prompt: str | None = None
    # Sending null switches to auto.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    # Sending null switches to the provider's default.
    reasoning_effort: ReasoningEffort | None = None


class ChatBody(BaseModel):
    content: str = ""
    # Resend the trailing user message instead of adding a new one.
    retry: bool = False


class BranchBody(BaseModel):
    # 0-based index of the last message kept in the copy.
    up_to: int = Field(ge=0)


class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class GroupOrder(BaseModel):
    # Every current group id, in the desired order.
    ids: list[str] = Field(default_factory=list, max_length=1000)


class GroupAssign(BaseModel):
    # None takes the session out of its group.
    group_id: str | None = None


class BulkIds(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)


class BulkGroupAssign(BulkIds):
    # None takes every listed session out of its group.
    group_id: str | None = None


# --- helpers ----------------------------------------------------------------


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _load_session(sessions: SessionStore, session_id: str) -> Session:
    try:
        return sessions.get(session_id)
    except (SessionNotFound, InvalidSessionId):
        raise HTTPException(status_code=404, detail="Session not found.") from None
    except CorruptSession as exc:
        raise HTTPException(status_code=500, detail=f"Session file is unreadable: {exc}") from None


def _load_config(config_store: ConfigStore):
    try:
        return config_store.load()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Cannot read the config file: {exc}") from None


def _config_response(config) -> dict[str, Any]:
    return {
        "active_profile_id": config.active_profile_id,
        "profiles": [profile_view(profile).model_dump() for profile in config.profiles],
    }


def _require_profile(config_store: ConfigStore, profile_id: str) -> Profile:
    try:
        return config_store.get(profile_id)
    except ProfileNotFound:
        raise HTTPException(status_code=404, detail="Profile not found.") from None


def _resolve_profile(config_store: ConfigStore, session: Session) -> Profile | None:
    """The session's profile, falling back to the active one, then to the first."""
    config = _load_config(config_store)
    by_id = {profile.id: profile for profile in config.profiles}
    if session.profile_id in by_id:
        return by_id[session.profile_id]
    if config.active_profile_id in by_id:
        return by_id[config.active_profile_id]
    return config.profiles[0] if config.profiles else None


# --- application ------------------------------------------------------------


def create_app(data_dir: Path | None = None, http_client: httpx.AsyncClient | None = None) -> FastAPI:
    """Build the application.

    ``data_dir`` defaults to :func:`default_data_dir`. ``http_client`` lets
    tests inject a client with a mock transport; in that case the app does not
    own it and never closes it.
    """
    data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
    config_store = ConfigStore(data_dir / "config.json")
    sessions = SessionStore(data_dir / "sessions")
    model_cache = ModelCache(data_dir / "models")
    groups = GroupStore(data_dir / "groups.json")
    owns_client = http_client is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        data_dir.mkdir(parents=True, exist_ok=True)
        if owns_client:
            # No read timeout: a long reply may pause between tokens.
            app.state.http = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
                follow_redirects=True,
            )
        try:
            yield
        finally:
            if owns_client:
                await app.state.http.aclose()

    app = FastAPI(title="BYOK chat client", lifespan=lifespan)
    app.state.http = http_client
    # Sessions with a reply being generated right now.
    app.state.busy: set[str] = set()

    # The browser should check the page and its static files for changes on
    # every load, so a refreshed UI never mixes an old stylesheet with new code.
    @app.middleware("http")
    async def revalidate_ui(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # --- UI ---

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        # The page has no icon; answer so the browser does not log a 404.
        return Response(status_code=204)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # --- profiles ---

    @app.get("/api/profiles")
    async def get_profiles() -> dict[str, Any]:
        return _config_response(_load_config(config_store))

    @app.post("/api/profiles", status_code=201)
    async def create_profile(body: ProfileBody) -> dict[str, Any]:
        config = config_store.create(
            name=body.name,
            base_url=body.base_url,
            api_key=body.api_key,
            default_model=body.default_model,
            headers=body.headers,
        )
        return _config_response(config)

    @app.put("/api/profiles/{profile_id}")
    async def update_profile(profile_id: str, body: ProfileUpdate) -> dict[str, Any]:
        _require_profile(config_store, profile_id)
        try:
            config = config_store.update(profile_id, **body.model_dump(exclude_unset=True))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return _config_response(config)

    @app.delete("/api/profiles/{profile_id}", status_code=204)
    async def delete_profile(profile_id: str) -> Response:
        _require_profile(config_store, profile_id)
        config_store.delete(profile_id)
        model_cache.remove(profile_id)
        return Response(status_code=204)

    @app.post("/api/profiles/{profile_id}/activate")
    async def activate_profile(profile_id: str) -> dict[str, Any]:
        _require_profile(config_store, profile_id)
        return _config_response(config_store.activate(profile_id))

    @app.get("/api/profiles/{profile_id}/models")
    async def get_models(profile_id: str, refresh: bool = False) -> dict[str, Any]:
        """The provider's model list, saved on disk between calls.

        Without ``refresh`` a saved list is returned as is; with it, the
        provider is asked again and the saved list replaced. If the provider
        cannot be reached, a saved list is still better than nothing.
        """
        profile = _require_profile(config_store, profile_id)
        saved = model_cache.load(profile.id, profile.base_url)
        if saved is not None and not refresh:
            return {
                "models": saved["models"],
                "cached": True,
                "fetched_at": saved["fetched_at"],
            }
        try:
            models = await list_models(app.state.http, profile)
        except UpstreamError as exc:
            if saved is not None:
                return {
                    "models": saved["models"],
                    "cached": True,
                    "fetched_at": saved["fetched_at"],
                    "warning": str(exc),
                }
            raise HTTPException(status_code=502, detail=str(exc)) from None
        entry = model_cache.save(profile.id, profile.base_url, models)
        return {"models": entry["models"], "cached": False, "fetched_at": entry["fetched_at"]}

    # --- groups ---

    @app.get("/api/groups")
    async def list_groups() -> dict[str, Any]:
        data = groups.list()
        return {
            "groups": [group.model_dump() for group in data.groups],
            "assignments": data.assignments,
        }

    @app.post("/api/groups", status_code=201)
    async def create_group(body: GroupBody) -> dict[str, Any]:
        data = groups.create(body.name)
        return {
            "groups": [group.model_dump() for group in data.groups],
            "assignments": data.assignments,
        }

    @app.patch("/api/groups/{group_id}")
    async def rename_group(group_id: str, body: GroupBody) -> dict[str, Any]:
        try:
            data = groups.rename(group_id, body.name)
        except GroupNotFound:
            raise HTTPException(status_code=404, detail="Group not found.") from None
        return {
            "groups": [group.model_dump() for group in data.groups],
            "assignments": data.assignments,
        }

    @app.put("/api/groups/order")
    async def reorder_groups(body: GroupOrder) -> dict[str, Any]:
        try:
            data = groups.reorder(body.ids)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {
            "groups": [group.model_dump() for group in data.groups],
            "assignments": data.assignments,
        }

    @app.delete("/api/groups/{group_id}", status_code=204)
    async def delete_group(group_id: str) -> Response:
        try:
            groups.delete(group_id)
        except GroupNotFound:
            raise HTTPException(status_code=404, detail="Group not found.") from None
        return Response(status_code=204)

    @app.put("/api/sessions/{session_id}/group", status_code=204)
    async def assign_session_group(session_id: str, body: GroupAssign) -> Response:
        _load_session(sessions, session_id)
        try:
            groups.assign(session_id, body.group_id)
        except GroupNotFound:
            raise HTTPException(status_code=404, detail="Group not found.") from None
        return Response(status_code=204)

    # --- sessions ---

    @app.get("/api/search")
    async def search_sessions(q: str = "", limit: int = 50) -> dict[str, Any]:
        limit = max(1, min(limit, 200))
        return {"query": q, "sessions": sessions.search(q, limit=limit)}

    @app.get("/api/sessions")
    async def list_sessions() -> dict[str, Any]:
        summaries, warnings = sessions.list()
        return {"sessions": [summary.model_dump() for summary in summaries], "warnings": warnings}

    @app.post("/api/sessions", status_code=201)
    async def create_session(body: SessionCreate) -> Session:
        return sessions.create(
            profile_id=body.profile_id,
            model=body.model,
            system_prompt=body.system_prompt,
            temperature=body.temperature,
            reasoning_effort=body.reasoning_effort,
        )

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> Session:
        return _load_session(sessions, session_id)

    @app.patch("/api/sessions/{session_id}")
    async def patch_session(session_id: str, body: SessionPatch) -> Session:
        _load_session(sessions, session_id)
        try:
            return sessions.update(session_id, **body.model_dump(exclude_unset=True))
        except (SessionNotFound, InvalidSessionId):
            raise HTTPException(status_code=404, detail="Session not found.") from None

    @app.delete("/api/sessions/{session_id}", status_code=204)
    async def delete_session(session_id: str) -> Response:
        try:
            sessions.delete(session_id)
        except (SessionNotFound, InvalidSessionId):
            raise HTTPException(status_code=404, detail="Session not found.") from None
        groups.unassign(session_id)
        return Response(status_code=204)

    @app.post("/api/sessions/bulk/group", status_code=204)
    async def assign_sessions_group(body: BulkGroupAssign) -> Response:
        for session_id in body.ids:
            _load_session(sessions, session_id)
        try:
            groups.assign_many(body.ids, body.group_id)
        except GroupNotFound:
            raise HTTPException(status_code=404, detail="Group not found.") from None
        return Response(status_code=204)

    @app.post("/api/sessions/bulk/delete")
    async def delete_sessions(body: BulkIds) -> dict[str, int]:
        deleted = 0
        for session_id in body.ids:
            try:
                sessions.delete(session_id)
                deleted += 1
            except (SessionNotFound, InvalidSessionId):
                continue
            groups.unassign(session_id)
        return {"deleted": deleted}

    @app.post("/api/sessions/{session_id}/duplicate", status_code=201)
    async def duplicate_session(session_id: str) -> Session:
        try:
            return sessions.duplicate(session_id)
        except (SessionNotFound, InvalidSessionId):
            raise HTTPException(status_code=404, detail="Session not found.") from None
        except CorruptSession as exc:
            raise HTTPException(status_code=500, detail=f"Session file is unreadable: {exc}") from None

    @app.post("/api/sessions/{session_id}/branch", status_code=201)
    async def branch_session(session_id: str, body: BranchBody) -> Session:
        try:
            return sessions.branch(session_id, body.up_to)
        except (SessionNotFound, InvalidSessionId):
            raise HTTPException(status_code=404, detail="Session not found.") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except CorruptSession as exc:
            raise HTTPException(status_code=500, detail=f"Session file is unreadable: {exc}") from None

    # --- chat ---

    @app.post("/api/sessions/{session_id}/chat")
    async def chat(session_id: str, body: ChatBody) -> StreamingResponse:
        session = _load_session(sessions, session_id)
        if session_id in app.state.busy:
            raise HTTPException(status_code=409, detail="A reply is already being generated for this session.")
        if not body.retry and not body.content.strip():
            raise HTTPException(status_code=422, detail="The message is empty.")
        if body.retry and (not session.messages or session.messages[-1].role != "user"):
            raise HTTPException(status_code=409, detail="There is no user message to retry.")

        profile = _resolve_profile(config_store, session)
        if profile is None:
            raise HTTPException(status_code=400, detail="No provider profile is configured. Add one in Settings.")
        if not session.model.strip():
            raise HTTPException(status_code=400, detail="No model is selected for this session.")

        if not body.retry:
            # Save the question first, so that a crash mid-stream keeps it.
            session = sessions.append_message(
                session_id, Message(role="user", content=body.content, created_at=now_iso())
            )
            if session.title == DEFAULT_TITLE:
                session = sessions.update(session_id, title=make_title(body.content))

        # Marked busy before the first await, so two requests cannot both pass.
        app.state.busy.add(session_id)

        def save_reply(parts: list[str], thinking: list[str]) -> Message:
            reasoning = "".join(thinking)
            updated = sessions.append_message(
                session_id,
                Message(
                    role="assistant",
                    content="".join(parts),
                    created_at=now_iso(),
                    model=session.model,
                    # Whitespace-only thinking is no thinking at all.
                    reasoning=reasoning if reasoning.strip() else None,
                ),
            )
            return updated.messages[-1]

        async def events() -> AsyncIterator[str]:
            parts: list[str] = []
            thinking: list[str] = []
            saved: Message | None = None
            save_attempted = False
            try:
                error: str | None = None
                try:
                    async for kind, text in stream_chat(app.state.http, profile, session):
                        if kind == "reasoning":
                            thinking.append(text)
                            yield sse("reasoning", {"text": text})
                        else:
                            parts.append(text)
                            yield sse("token", {"text": text})
                except UpstreamError as exc:
                    error = str(exc)
                except Exception as exc:  # never leave the UI waiting on an unexpected failure
                    logger.exception("Unexpected error while streaming a reply")
                    error = f"Unexpected error: {exc}"

                if parts or thinking:
                    save_attempted = True
                    try:
                        saved = save_reply(parts, thinking)
                    except Exception as exc:
                        logger.exception("Could not save the reply for session %s", session_id)
                        error = f"Could not save the reply: {exc}"
                if error is not None:
                    yield sse("error", {"message": error, "saved": saved is not None})
                elif saved is None:
                    yield sse("error", {"message": "The provider returned an empty reply.", "saved": False})
                else:
                    yield sse("done", {"message": saved.model_dump()})
            finally:
                if saved is None and (parts or thinking) and not save_attempted:
                    # Stop was pressed, or the browser went away: keep what arrived.
                    try:
                        save_reply(parts, thinking)
                    except Exception:
                        logger.exception("Could not save the partial reply for session %s", session_id)
                app.state.busy.discard(session_id)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app
