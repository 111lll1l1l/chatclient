"""End-to-end tests against a real uvicorn server.

These cover what an in-process client cannot: closing the connection in the
middle of a reply (the Stop button) and a second chat request while one is
still streaming.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from chatclient.app import create_app
from conftest import add_profile, add_session


def chunk(text: str) -> bytes:
    return f'data: {{"choices": [{{"delta": {{"content": {json.dumps(text)}}}}}]}}\n\n'.encode()


class SlowStream(httpx.AsyncByteStream):
    """Sends one chunk, then pauses before the next."""

    def __init__(self, chunks: list[bytes], delay: float) -> None:
        self.chunks = chunks
        self.delay = delay

    async def __aiter__(self):
        for piece in self.chunks:
            yield piece
            await asyncio.sleep(self.delay)


def slow_upstream(chunks: list[bytes], delay: float) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SlowStream(chunks, delay))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class Server:
    """A uvicorn server running in a background thread."""

    def __init__(self, app) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "Server":
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            if not self.thread.is_alive():
                raise RuntimeError("The test server stopped unexpectedly.")
            if time.monotonic() > deadline:
                raise RuntimeError("The test server did not start in time.")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc_info) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=30)


async def wait_for_assistant(client: httpx.AsyncClient, session_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        session = (await client.get(f"/api/sessions/{session_id}")).json()
        if session["messages"] and session["messages"][-1]["role"] == "assistant":
            return session
        if time.monotonic() > deadline:
            raise AssertionError(f"The partial reply was not saved: {session}")
        await asyncio.sleep(0.1)


async def test_closing_the_connection_keeps_the_partial_reply(tmp_path: Path) -> None:
    upstream = slow_upstream([chunk("Hello"), chunk(" world"), b"data: [DONE]\n\n"], delay=1.0)
    app = create_app(data_dir=tmp_path / "data", http_client=upstream)
    try:
        with Server(app) as server:
            async with httpx.AsyncClient(base_url=server.base_url, timeout=30.0) as client:
                await add_profile(client)
                session = await add_session(client, model="test-model")
                session_id = session["id"]

                async with client.stream("POST", f"/api/sessions/{session_id}/chat", json={"content": "hi"}) as reply:
                    assert reply.status_code == 200
                    async for line in reply.aiter_lines():
                        if line.startswith("data: "):
                            assert json.loads(line[len("data: ") :])["text"] == "Hello"
                            break
                    # Leaving the block closes the connection: this is Stop.

                saved = await wait_for_assistant(client, session_id)
                assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "Hello")]
    finally:
        await upstream.aclose()


async def test_second_chat_while_streaming_is_refused(tmp_path: Path) -> None:
    upstream = slow_upstream([chunk("Hello"), b"data: [DONE]\n\n"], delay=1.0)
    app = create_app(data_dir=tmp_path / "data", http_client=upstream)
    try:
        with Server(app) as server:
            async with httpx.AsyncClient(base_url=server.base_url, timeout=30.0) as client:
                await add_profile(client)
                session = await add_session(client, model="test-model")
                url = f"/api/sessions/{session['id']}/chat"

                async with client.stream("POST", url, json={"content": "hi"}) as reply:
                    async for line in reply.aiter_lines():
                        if line.startswith("data: "):
                            break  # the first token: the request is definitely in flight
                    second = await client.post(url, json={"content": "again"})
                    assert second.status_code == 409

                saved = (await client.get(f"/api/sessions/{session['id']}")).json()
                assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "Hello")]
    finally:
        await upstream.aclose()


async def test_two_chats_stream_at_the_same_time(tmp_path: Path) -> None:
    upstream = slow_upstream([chunk("Hello"), b"data: [DONE]\n\n"], delay=0.4)
    app = create_app(data_dir=tmp_path / "data", http_client=upstream)
    try:
        with Server(app) as server:
            async with httpx.AsyncClient(base_url=server.base_url, timeout=30.0) as client:
                await add_profile(client)
                first = await add_session(client, model="test-model")
                second = await add_session(client, model="test-model")

                async def read(session_id: str) -> list[str]:
                    tokens = []
                    event = None
                    async with client.stream(
                        "POST", f"/api/sessions/{session_id}/chat", json={"content": "hi"}
                    ) as reply:
                        assert reply.status_code == 200
                        async for line in reply.aiter_lines():
                            if line.startswith("event: "):
                                event = line[len("event: ") :]
                            elif line.startswith("data: ") and event == "token":
                                tokens.append(json.loads(line[len("data: ") :])["text"])
                    return tokens

                # Both chats start before either ends: the browser can leave a
                # chat generating while it opens another.
                assert await asyncio.gather(read(first["id"]), read(second["id"])) == [["Hello"], ["Hello"]]

                for session in (first, second):
                    saved = await wait_for_assistant(client, session["id"])
                    assert [(m["role"], m["content"]) for m in saved["messages"]] == [
                        ("user", "hi"),
                        ("assistant", "Hello"),
                    ]
    finally:
        await upstream.aclose()
