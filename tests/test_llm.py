"""The upstream client: payload building, SSE parsing, streaming."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from chatclient.config import Profile
from chatclient.llm import (
    USER_AGENT,
    UpstreamError,
    build_headers,
    build_payload,
    chat_url,
    describe_connection_error,
    describe_error,
    extract_delta,
    extract_reasoning,
    extract_reasoning_efforts,
    list_models,
    parse_data_line,
    stream_chat,
)
from chatclient.storage import now_iso
from chatclient.store import Message, Session

from conftest import sse_body, token

PROFILE = Profile(id="test", name="Test", base_url="https://api.test/v1", api_key="sk-test")


def make_session(**fields: Any) -> Session:
    defaults: dict[str, Any] = {
        "id": "0" * 32,
        "created_at": "2026-12-10T10:00:00+08:00",
        "updated_at": "2026-12-10T10:00:00+08:00",
        "model": "test-model",
    }
    return Session(**{**defaults, **fields})


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- pure functions ---------------------------------------------------------


def test_urls() -> None:
    assert chat_url("https://api.test/v1/") == "https://api.test/v1/chat/completions"
    assert chat_url("https://api.test/v1") == "https://api.test/v1/chat/completions"


def test_payload_has_system_prompt_messages_and_settings() -> None:
    session = make_session(
        system_prompt="be brief",
        temperature=0.3,
        messages=[
            Message(role="user", content="hi", created_at=now_iso()),
            Message(role="assistant", content="hello", created_at=now_iso(), model="test-model"),
        ],
    )
    assert build_payload(session) == {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ],
        "temperature": 0.3,
        "stream": True,
    }


def test_payload_skips_a_blank_system_prompt() -> None:
    session = make_session(system_prompt="   ", messages=[Message(role="user", content="hi", created_at=now_iso())])
    assert [m["role"] for m in build_payload(session)["messages"]] == ["user"]


def test_payload_omits_temperature_when_auto() -> None:
    session = make_session(temperature=None, messages=[Message(role="user", content="hi", created_at=now_iso())])
    payload = build_payload(session)
    assert "temperature" not in payload
    assert set(payload) == {"model", "messages", "stream"}


def test_payload_sends_temperature_when_it_is_a_number() -> None:
    session = make_session(temperature=0.0, messages=[Message(role="user", content="hi", created_at=now_iso())])
    assert build_payload(session)["temperature"] == 0.0


def test_payload_sends_the_thinking_level_only_when_set() -> None:
    messages = [Message(role="user", content="hi", created_at=now_iso())]
    assert "reasoning_effort" not in build_payload(make_session(messages=messages))
    for level in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        payload = build_payload(make_session(messages=messages, reasoning_effort=level))
        assert payload["reasoning_effort"] == level


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('data: {"a": 1}', {"a": 1}),
        ('data:{"a": 1}', {"a": 1}),
        ("data: [DONE]", None),
        ("data: ", None),
        (": keep-alive", None),
        ("event: ping", None),
        ("", None),
        ("data: not json", None),
        ("data: [1, 2]", None),
    ],
)
def test_parse_data_line(line: str, expected: Any) -> None:
    assert parse_data_line(line) == expected


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        ({"choices": [{"delta": {"content": "hi"}}]}, "hi"),
        ({"choices": [{"delta": {}}]}, ""),
        ({"choices": [{"delta": {"content": None}}]}, ""),
        ({"choices": [{"delta": {"role": "assistant"}}]}, ""),
        ({"choices": [{"finish_reason": "stop"}]}, ""),
        ({"choices": []}, ""),
        ({"usage": {"total_tokens": 3}}, ""),
        ({}, ""),
    ],
)
def test_extract_delta(chunk: dict[str, Any], expected: str) -> None:
    assert extract_delta(chunk) == expected


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        ({"choices": [{"delta": {"reasoning_content": "thinking"}}]}, "thinking"),
        ({"choices": [{"delta": {"reasoning": "gateway style"}}]}, "gateway style"),
        ({"choices": [{"delta": {"reasoning_content": "first", "reasoning": "second"}}]}, "first"),
        ({"choices": [{"delta": {"reasoning_content": ""}}]}, ""),
        ({"choices": [{"delta": {"content": "answer"}}]}, ""),
        ({"choices": []}, ""),
        ({}, ""),
    ],
)
def test_extract_reasoning(chunk: dict[str, Any], expected: str) -> None:
    assert extract_reasoning(chunk) == expected


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, '{"error": {"message": "Invalid key"}}', "Provider returned HTTP 401: Invalid key"),
        (429, '{"error": "slow down"}', "Provider returned HTTP 429: slow down"),
        (404, '{"message": "no such model"}', "Provider returned HTTP 404: no such model"),
        (500, "<html>oops</html>", "Provider returned HTTP 500: <html>oops</html>"),
        (502, "", "Provider returned HTTP 502."),
    ],
)
def test_describe_error(status: int, body: str, expected: str) -> None:
    assert describe_error(status, body) == expected


def test_describe_error_truncates_long_bodies() -> None:
    message = describe_error(400, "x" * 5000)
    assert len(message) < 500
    assert message.endswith("…")


# --- streaming --------------------------------------------------------------


async def test_stream_yields_tokens_in_order() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.test/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer sk-test"
        assert json.loads(request.content)["stream"] is True
        body = sse_body([token("Hello"), token(" "), token("world"), {"choices": [{"delta": {}}]}])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with client_for(handler) as client:
        parts = [part async for part in stream_chat(client, PROFILE, make_session())]
    assert parts == [("content", "Hello"), ("content", " "), ("content", "world")]


async def test_stream_yields_reasoning_before_the_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = sse_body(
            [
                {"choices": [{"delta": {"reasoning_content": "Think"}}]},
                {"choices": [{"delta": {"reasoning_content": "ing"}}]},
                token("Answer"),
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with client_for(handler) as client:
        parts = [part async for part in stream_chat(client, PROFILE, make_session())]
    assert parts == [("reasoning", "Think"), ("reasoning", "ing"), ("content", "Answer")]


async def test_stream_reads_the_short_reasoning_field_as_well() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = sse_body([{"choices": [{"delta": {"reasoning": "why"}}]}, token("ok")])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with client_for(handler) as client:
        parts = [part async for part in stream_chat(client, PROFILE, make_session())]
    assert parts == [("reasoning", "why"), ("content", "ok")]


async def test_stream_identifies_the_client_and_omits_custom_headers_by_default() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["user-agent"] == USER_AGENT
        assert "x-opencode-session" not in request.headers
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body([token("ok")]))

    async with client_for(handler) as client:
        assert [part async for part in stream_chat(client, PROFILE, make_session())] == [("content", "ok")]


async def test_stream_sends_custom_headers_with_the_session_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-opencode-session"] == "a" * 32
        assert request.headers["x-route"] == "eu"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body([token("ok")]))

    profile = PROFILE.model_copy(
        update={"headers": {"x-opencode-session": "{session_id}", "x-route": "eu"}}
    )
    async with client_for(handler) as client:
        parts = [part async for part in stream_chat(client, profile, make_session(id="a" * 32))]
    assert parts == [("content", "ok")]


def test_build_headers_substitutes_the_session_id() -> None:
    headers = build_headers(
        "sk-1",
        "abc123",
        {"x-opencode-session": "{session_id}", "x-static": "1", "x-prefixed": "chat-{session_id}"},
    )
    assert headers["Authorization"] == "Bearer sk-1"
    assert headers["x-opencode-session"] == "abc123"
    assert headers["x-static"] == "1"
    assert headers["x-prefixed"] == "chat-abc123"


def test_a_session_header_is_left_out_when_there_is_no_session() -> None:
    # Model lists have no chat: a header that only holds a session id is skipped.
    headers = build_headers("", None, {"x-opencode-session": "{session_id}", "x-static": "1"})
    assert "x-opencode-session" not in headers
    assert headers["x-static"] == "1"


async def test_custom_headers_are_not_sent_with_model_lists_that_need_a_session() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "x-opencode-session" not in request.headers
        assert request.headers["x-static"] == "1"
        return httpx.Response(200, json={"data": [{"id": "a"}]})

    profile = PROFILE.model_copy(
        update={"headers": {"x-opencode-session": "{session_id}", "x-static": "1"}}
    )
    async with client_for(handler) as client:
        await list_models(client, profile)


async def test_stream_without_a_key_sends_no_authorization() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body([token("ok")]))

    profile = PROFILE.model_copy(update={"api_key": ""})
    async with client_for(handler) as client:
        assert [part async for part in stream_chat(client, profile, make_session())] == [("content", "ok")]


async def test_stream_reports_a_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid key"}})

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError) as excinfo:
            async for _ in stream_chat(client, PROFILE, make_session()):
                pass
    assert excinfo.value.status == 401
    assert "Invalid key" in str(excinfo.value)


async def test_stream_reports_an_error_chunk() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = b'data: {"error": {"message": "quota exceeded"}}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError, match="quota exceeded"):
            async for _ in stream_chat(client, PROFILE, make_session()):
                pass


async def test_stream_reports_a_connection_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError, match="Could not reach"):
            async for _ in stream_chat(client, PROFILE, make_session()):
                pass


async def test_stream_without_a_finish_marker_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # Tokens, then the body ends: no finish_reason and no [DONE].
        body = b'data: {"choices": [{"delta": {"content": "half"}}]}\n\ndata: {"choices": [{"delta": {"content": " a reply"}}]}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    parts = []
    async with client_for(handler) as client:
        with pytest.raises(UpstreamError, match="closed the stream before the reply finished"):
            async for part in stream_chat(client, PROFILE, make_session()):
                parts.append(part)
    assert parts == [("content", "half"), ("content", " a reply")]


async def test_stream_with_a_finish_reason_needs_no_done_marker() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = (
            b'data: {"choices": [{"delta": {"content": "done"}}]}\n\n'
            b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with client_for(handler) as client:
        assert [part async for part in stream_chat(client, PROFILE, make_session())] == [("content", "done")]


async def test_stream_accepts_a_plain_json_reply() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "whole reply"}}]})

    async with client_for(handler) as client:
        assert [part async for part in stream_chat(client, PROFILE, make_session())] == [("content", "whole reply")]


async def test_plain_json_reply_carries_reasoning() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "answer", "reasoning_content": "because"}}]}
        )

    async with client_for(handler) as client:
        parts = [part async for part in stream_chat(client, PROFILE, make_session())]
    assert parts == [("reasoning", "because"), ("content", "answer")]


async def test_stream_rejects_an_unexpected_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>hello</html>")

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError):
            async for _ in stream_chat(client, PROFILE, make_session()):
                pass


# --- models -----------------------------------------------------------------


async def test_list_models_returns_sorted_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.test/v1/models"
        assert request.headers["user-agent"] == USER_AGENT
        return httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}, {"nope": 1}, {"id": "a"}]})

    async with client_for(handler) as client:
        assert await list_models(client, PROFILE) == [
            {"id": "a", "reasoning_efforts": None},
            {"id": "b", "reasoning_efforts": None},
        ]


async def test_list_models_reads_the_thinking_levels_a_model_reports() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "levels", "capabilities": {"reasoning": {"supported": True, "effort": ["low", "xhigh"]}}},
                    {"id": "no-efforts", "capabilities": {"reasoning": {"supported": True}}},
                    {"id": "no-reasoning", "capabilities": {"reasoning": {"supported": False}}},
                    {"id": "quiet"},
                ]
            },
        )

    async with client_for(handler) as client:
        models = {model["id"]: model["reasoning_efforts"] for model in await list_models(client, PROFILE)}
    assert models == {
        "levels": ["low", "xhigh"],
        "no-efforts": None,
        "no-reasoning": [],
        "quiet": None,
    }


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"capabilities": {"reasoning": {"effort": ["none", "max"]}}}, ["none", "max"]),
        ({"capabilities": {"reasoning": {"effort": ["Low", 3, ""]}}}, ["Low"]),
        ({"capabilities": {"reasoning": {}}}, None),
        ({"capabilities": {}}, None),
        ({}, None),
        ({"capabilities": "nonsense"}, None),
    ],
)
def test_extract_reasoning_efforts(item: dict[str, Any], expected: list[str] | None) -> None:
    assert extract_reasoning_efforts(item) == expected


async def test_list_models_reports_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError, match="forbidden"):
            await list_models(client, PROFILE)


async def test_a_dns_failure_is_explained_plainly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")

    async with client_for(handler) as client:
        with pytest.raises(UpstreamError) as excinfo:
            await list_models(client, PROFILE)
    assert "host name could not be resolved" in str(excinfo.value)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("[Errno 11001] getaddrinfo failed", "host name could not be resolved"),
        ("nodename nor servname provided", "host name could not be resolved"),
        ("timed out", "connection timed out"),
        ("connection refused", "connection was refused"),
        ("something else", "something else"),
    ],
)
def test_describe_connection_error(message: str, expected: str) -> None:
    assert expected in describe_connection_error("https://api.test/v1", Exception(message))
