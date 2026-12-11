"""Shared test helpers: a fake upstream provider and an in-process app client."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from chatclient.app import create_app


def token(text: str) -> dict[str, Any]:
    """One streaming chunk carrying a piece of the reply."""
    return {"choices": [{"delta": {"content": text}}]}


def sse_body(chunks: list[dict[str, Any]]) -> bytes:
    """An OpenAI-style event stream: one `data:` line per chunk, then `[DONE]`."""
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"


def parse_events(body: str) -> list[tuple[str, Any]]:
    """The (event name, data) pairs of an SSE body produced by the app."""
    events = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        name = None
        data = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        events.append((name, data))
    return events


class Upstream:
    """Records requests and answers them with whatever ``handler`` returns."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handler: Callable[[httpx.Request], httpx.Response] = lambda request: httpx.Response(
            200, json={"data": []}
        )
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._dispatch))

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def json_bodies(self) -> list[Any]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
async def upstream():
    fake = Upstream()
    yield fake
    await fake.client.aclose()


@pytest.fixture
async def client(data_dir: Path, upstream: Upstream):
    app = create_app(data_dir=data_dir, http_client=upstream.client)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def add_profile(
    client: httpx.AsyncClient,
    *,
    name: str = "Test",
    base_url: str = "https://api.test/v1",
    api_key: str = "sk-test",
    default_model: str = "test-model",
    opencode_session: bool = False,
) -> dict[str, Any]:
    response = await client.post(
        "/api/profiles",
        json={
            "name": name,
            "base_url": base_url,
            "api_key": api_key,
            "default_model": default_model,
            "opencode_session": opencode_session,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def add_session(client: httpx.AsyncClient, **fields: Any) -> dict[str, Any]:
    response = await client.post("/api/sessions", json=fields)
    assert response.status_code == 201, response.text
    return response.json()


async def chat(client: httpx.AsyncClient, session_id: str, body: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/api/sessions/{session_id}/chat", json=body)
