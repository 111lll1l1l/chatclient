"""The HTTP API, exercised in-process against a fake upstream provider."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from chatclient.store import Message, Session, SessionStore
from conftest import Upstream, add_profile, add_session, chat, parse_events, sse_body, token


def stream(*texts: str) -> httpx.Response:
    body = sse_body([token(text) for text in texts])
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


async def saved_session(client: httpx.AsyncClient, session_id: str) -> dict:
    response = await client.get(f"/api/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


# --- chat -------------------------------------------------------------------


async def test_chat_streams_tokens_and_saves_the_reply(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("Hello", " world")
    await add_profile(client)
    session = await add_session(client, model="test-model")

    response = await chat(client, session["id"], {"content": "hi"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = parse_events(response.text)
    assert [name for name, _ in events] == ["token", "token", "done"]
    assert [data["text"] for _, data in events[:2]] == ["Hello", " world"]

    saved = await saved_session(client, session["id"])
    assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "Hello world")]
    assert saved["messages"][0]["model"] is None
    assert saved["messages"][1]["model"] == "test-model"
    assert saved["title"] == "hi"  # the first question names the chat


async def test_upstream_request_carries_the_conversation(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client)
    session = await add_session(client, model="test-model", system_prompt="be brief", temperature=0.3)

    await chat(client, session["id"], {"content": "hi"})

    request = upstream.requests[-1]
    assert request.url == "https://api.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert json.loads(request.content) == {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
        ],
        "temperature": 0.3,
        "stream": True,
    }


async def test_a_legacy_profile_flag_becomes_a_session_header(
    client: httpx.AsyncClient, upstream: Upstream, data_dir: Path
) -> None:
    upstream.handler = lambda request: stream("ok")
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.json").write_text(
        json.dumps({
            "active_profile_id": "go",
            "profiles": [{
                "id": "go",
                "name": "Go",
                "base_url": "https://api.test/v1",
                "api_key": "sk-test",
                "default_model": "test-model",
                "opencode_session": True,
            }],
        }),
        encoding="utf-8",
    )

    session = await add_session(client, profile_id="go", model="test-model")
    await chat(client, session["id"], {"content": "hi"})
    assert upstream.requests[-1].headers["x-opencode-session"] == session["id"]


async def test_custom_headers_follow_the_profile(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client)  # no custom headers by default
    plain = await add_session(client, model="test-model")
    await chat(client, plain["id"], {"content": "hi"})
    assert "x-opencode-session" not in upstream.requests[-1].headers

    created = await add_profile(
        client,
        name="OpenCode Go",
        base_url="https://opencode.ai/inference/go/v1",
        headers={"x-opencode-session": "{session_id}", "x-route": "eu"},
    )
    assert [p["headers"] for p in created["profiles"]] == [
        {},
        {"x-opencode-session": "{session_id}", "x-route": "eu"},
    ]
    go = await add_session(client, profile_id="opencode-go", model="test-model")
    await chat(client, go["id"], {"content": "hi"})
    assert upstream.requests[-1].headers["x-opencode-session"] == go["id"]
    assert upstream.requests[-1].headers["x-route"] == "eu"

    # Replacing the headers changes what is sent.
    response = await client.put("/api/profiles/opencode-go", json={"headers": {"x-only": "1"}})
    assert response.json()["profiles"][1]["headers"] == {"x-only": "1"}
    other = await add_session(client, profile_id="opencode-go", model="test-model")
    await chat(client, other["id"], {"content": "hi"})
    assert "x-opencode-session" not in upstream.requests[-1].headers
    assert upstream.requests[-1].headers["x-only"] == "1"

    # An invalid header name is refused.
    bad = await client.put("/api/profiles/opencode-go", json={"headers": {"bad name": "1"}})
    assert bad.status_code == 422


async def test_switching_model_keeps_the_record_on_earlier_replies(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client)
    session = await add_session(client, model="model-a")
    await chat(client, session["id"], {"content": "first"})

    patched = await client.patch(f"/api/sessions/{session['id']}", json={"model": "model-b"})
    assert patched.json()["model"] == "model-b"
    await chat(client, session["id"], {"content": "second"})

    saved = await saved_session(client, session["id"])
    assert [m["model"] for m in saved["messages"]] == [None, "model-a", None, "model-b"]
    assert [json.loads(r.content)["model"] for r in upstream.requests] == ["model-a", "model-b"]


async def test_provider_error_gives_an_error_event_and_saves_no_reply(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: httpx.Response(401, json={"error": {"message": "Invalid key"}})
    await add_profile(client)
    session = await add_session(client, model="test-model")

    response = await chat(client, session["id"], {"content": "hi"})
    events = parse_events(response.text)
    assert [name for name, _ in events] == ["error"]
    assert "Invalid key" in events[0][1]["message"]
    assert events[0][1]["saved"] is False

    saved = await saved_session(client, session["id"])
    assert [m["role"] for m in saved["messages"]] == ["user"]


async def test_retry_resends_the_question_without_duplicating_it(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: httpx.Response(401, json={"error": {"message": "Invalid key"}})
    await add_profile(client)
    session = await add_session(client, model="test-model")
    await chat(client, session["id"], {"content": "hi"})

    upstream.handler = lambda request: stream("hello")
    response = await chat(client, session["id"], {"retry": True})
    assert [name for name, _ in parse_events(response.text)] == ["token", "done"]

    saved = await saved_session(client, session["id"])
    assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "hello")]
    assert len(upstream.requests) == 2


async def test_retry_needs_a_trailing_user_message(client: httpx.AsyncClient, upstream: Upstream) -> None:
    await add_profile(client)
    session = await add_session(client, model="test-model")

    response = await chat(client, session["id"], {"retry": True})
    assert response.status_code == 409
    assert upstream.requests == []


async def test_a_branch_at_a_user_message_is_answered_by_retry(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: stream("first answer")
    await add_profile(client)
    session = await add_session(client, model="test-model")
    await chat(client, session["id"], {"content": "question"})

    # Branch at the user message: the copy ends on that unanswered question.
    branch = (await client.post(f"/api/sessions/{session['id']}/branch", json={"up_to": 0})).json()
    assert [(m["role"], m["content"]) for m in branch["messages"]] == [("user", "question")]

    upstream.handler = lambda request: stream("branched answer")
    response = await chat(client, branch["id"], {"retry": True})
    assert [name for name, _ in parse_events(response.text)] == ["token", "done"]
    saved = await saved_session(client, branch["id"])
    assert [(m["role"], m["content"]) for m in saved["messages"]] == [
        ("user", "question"),
        ("assistant", "branched answer"),
    ]
    # The question was resent, not appended a second time; the original is untouched.
    sent = json.loads(upstream.requests[-1].content)
    assert [m["role"] for m in sent["messages"]] == ["user"]
    assert len((await saved_session(client, session["id"]))["messages"]) == 2


async def test_empty_message_is_rejected(client: httpx.AsyncClient) -> None:
    await add_profile(client)
    session = await add_session(client, model="test-model")

    response = await chat(client, session["id"], {"content": "   "})
    assert response.status_code == 422
    assert (await saved_session(client, session["id"]))["messages"] == []


async def test_chat_without_a_profile(client: httpx.AsyncClient) -> None:
    session = await add_session(client, model="test-model")

    response = await chat(client, session["id"], {"content": "hi"})
    assert response.status_code == 400
    assert "profile" in response.json()["detail"].lower()
    assert (await saved_session(client, session["id"]))["messages"] == []


async def test_chat_without_a_model(client: httpx.AsyncClient) -> None:
    await add_profile(client, default_model="")
    session = await add_session(client)

    response = await chat(client, session["id"], {"content": "hi"})
    assert response.status_code == 400
    assert "model" in response.json()["detail"].lower()


async def test_empty_reply_is_reported_as_an_error(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n"
    )
    await add_profile(client)
    session = await add_session(client, model="test-model")

    events = parse_events((await chat(client, session["id"], {"content": "hi"})).text)
    assert events == [("error", {"message": "The provider returned an empty reply.", "saved": False})]
    assert [m["role"] for m in (await saved_session(client, session["id"]))["messages"]] == ["user"]


async def test_partial_reply_is_kept_when_the_provider_fails_mid_stream(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = b'data: {"choices": [{"delta": {"content": "partial"}}]}\n\ndata: {"error": {"message": "boom"}}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    upstream.handler = handler
    await add_profile(client)
    session = await add_session(client, model="test-model")

    events = parse_events((await chat(client, session["id"], {"content": "hi"})).text)
    assert [name for name, _ in events] == ["token", "error"]
    assert "boom" in events[1][1]["message"]
    assert events[1][1]["saved"] is True

    saved = await saved_session(client, session["id"])
    assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "partial")]


async def test_save_failure_is_reported(
    client: httpx.AsyncClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream.handler = lambda request: stream("Hello")
    await add_profile(client)
    session = await add_session(client, model="test-model")

    original = SessionStore.append_message

    def failing(self: SessionStore, session_id: str, message: Message) -> Session:
        if message.role == "assistant":
            raise OSError("disk full")
        return original(self, session_id, message)

    monkeypatch.setattr(SessionStore, "append_message", failing)

    events = parse_events((await chat(client, session["id"], {"content": "hi"})).text)
    assert [name for name, _ in events] == ["token", "error"]
    assert "disk full" in events[1][1]["message"]
    assert events[1][1]["saved"] is False
    assert [m["role"] for m in (await saved_session(client, session["id"]))["messages"]] == ["user"]


async def test_whitespace_only_reasoning_is_not_stored(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = sse_body(
            [
                {"choices": [{"delta": {"reasoning_content": "   "}}]},
                {"choices": [{"delta": {"reasoning_content": "\n\t"}}]},
                token("Answer"),
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    upstream.handler = handler
    await add_profile(client)
    session = await add_session(client, model="test-model")

    await chat(client, session["id"], {"content": "hi"})
    reply = (await saved_session(client, session["id"]))["messages"][-1]
    assert reply["content"] == "Answer"
    assert reply["reasoning"] is None


async def test_reasoning_is_streamed_and_saved(client: httpx.AsyncClient, upstream: Upstream) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = sse_body(
            [
                {"choices": [{"delta": {"reasoning_content": "Step one. "}}]},
                {"choices": [{"delta": {"reasoning_content": "Step two."}}]},
                token("The answer"),
            ]
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    upstream.handler = handler
    await add_profile(client)
    session = await add_session(client, model="test-model")

    events = parse_events((await chat(client, session["id"], {"content": "hi"})).text)
    assert [name for name, _ in events] == ["reasoning", "reasoning", "token", "done"]
    assert [data["text"] for _, data in events[:2]] == ["Step one. ", "Step two."]

    saved = await saved_session(client, session["id"])
    reply = saved["messages"][-1]
    assert reply["content"] == "The answer"
    assert reply["reasoning"] == "Step one. Step two."


async def test_a_reply_without_reasoning_stores_none(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("plain")
    await add_profile(client)
    session = await add_session(client, model="test-model")
    await chat(client, session["id"], {"content": "hi"})

    assert (await saved_session(client, session["id"]))["messages"][-1]["reasoning"] is None


async def test_thinking_level_is_default_until_picked(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client)
    session = await add_session(client, model="test-model")
    assert session["reasoning_effort"] is None

    await chat(client, session["id"], {"content": "one"})
    assert "reasoning_effort" not in json.loads(upstream.requests[-1].content)

    for level in ("none", "minimal", "xhigh", "max"):
        picked = await client.patch(f"/api/sessions/{session['id']}", json={"reasoning_effort": level})
        assert picked.json()["reasoning_effort"] == level
        await chat(client, session["id"], {"content": f"with {level}"})
        assert json.loads(upstream.requests[-1].content)["reasoning_effort"] == level

    back_to_default = await client.patch(f"/api/sessions/{session['id']}", json={"reasoning_effort": None})
    assert back_to_default.json()["reasoning_effort"] is None
    await chat(client, session["id"], {"content": "plain"})
    assert "reasoning_effort" not in json.loads(upstream.requests[-1].content)

    for bogus in ("off", "maximum", "HIGH", "x-high", 3):
        rejected = await client.patch(f"/api/sessions/{session['id']}", json={"reasoning_effort": bogus})
        assert rejected.status_code == 422, bogus


async def test_renaming_a_chat_keeps_its_position_in_the_list(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(
        [
            "2026-12-10T10:00:00+08:00",
            "2026-12-10T10:00:01+08:00",
            "2026-12-10T10:00:02+08:00",
        ]
    )
    monkeypatch.setattr("chatclient.store.now_iso", lambda: next(clock))
    first = await add_session(client, model="m")
    second = await add_session(client, model="m")
    before = (await client.get(f"/api/sessions/{first['id']}")).json()["updated_at"]

    renamed = await client.patch(f"/api/sessions/{first['id']}", json={"title": "Renamed"})
    assert renamed.json()["updated_at"] == before

    # Sending the values a chat already has changes nothing, not even the time.
    same = await client.patch(
        f"/api/sessions/{first['id']}",
        json={
            "title": "Renamed",
            "model": "m",
            "system_prompt": "",
            "temperature": None,
            "reasoning_effort": None,
        },
    )
    assert same.status_code == 200
    assert same.json()["updated_at"] == before

    listed = (await client.get("/api/sessions")).json()["sessions"]
    assert [s["id"] for s in listed] == [second["id"], first["id"]]
    assert listed[1]["title"] == "Renamed"

    # A real setting change still counts and moves the chat to the top.
    changed = await client.patch(f"/api/sessions/{first['id']}", json={"model": "other"})
    assert changed.json()["updated_at"] == "2026-12-10T10:00:02+08:00"
    listed = (await client.get("/api/sessions")).json()["sessions"]
    assert [s["id"] for s in listed] == [first["id"], second["id"]]


async def test_a_cut_stream_is_reported_and_the_partial_reply_kept(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # The provider ends the body without a finish marker.
        body = b'data: {"choices": [{"delta": {"content": "half"}}]}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    upstream.handler = handler
    await add_profile(client)
    session = await add_session(client, model="test-model")

    events = parse_events((await chat(client, session["id"], {"content": "hi"})).text)
    assert [name for name, _ in events] == ["token", "error"]
    assert "closed the stream before the reply finished" in events[1][1]["message"]
    assert events[1][1]["saved"] is True

    saved = await saved_session(client, session["id"])
    assert [(m["role"], m["content"]) for m in saved["messages"]] == [("user", "hi"), ("assistant", "half")]


async def test_temperature_is_auto_until_a_number_is_set(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client)
    session = await add_session(client, model="test-model")
    assert session["temperature"] is None

    await chat(client, session["id"], {"content": "one"})
    assert "temperature" not in json.loads(upstream.requests[-1].content)

    manual = await client.patch(f"/api/sessions/{session['id']}", json={"temperature": 1.1})
    assert manual.json()["temperature"] == 1.1
    await chat(client, session["id"], {"content": "two"})
    assert json.loads(upstream.requests[-1].content)["temperature"] == 1.1

    back_to_auto = await client.patch(f"/api/sessions/{session['id']}", json={"temperature": None})
    assert back_to_auto.json()["temperature"] is None
    await chat(client, session["id"], {"content": "three"})
    assert "temperature" not in json.loads(upstream.requests[-1].content)

    # An untouched patch leaves the value alone.
    untouched = await client.patch(f"/api/sessions/{session['id']}", json={"title": "Renamed"})
    assert untouched.json()["temperature"] is None


async def test_temperature_out_of_range_is_rejected(client: httpx.AsyncClient) -> None:
    session = await add_session(client, model="test-model")
    for value in (-0.1, 2.1):
        response = await client.patch(f"/api/sessions/{session['id']}", json={"temperature": value})
        assert response.status_code == 422
    assert (await client.get(f"/api/sessions/{session['id']}")).json()["temperature"] is None


async def test_session_files_contain_no_secrets(
    client: httpx.AsyncClient, upstream: Upstream, data_dir: Path
) -> None:
    upstream.handler = lambda request: stream("ok")
    await add_profile(client, api_key="sk-secret")
    session = await add_session(client, model="test-model")
    await chat(client, session["id"], {"content": "hi"})

    text = (data_dir / "sessions" / f"{session['id']}.json").read_text(encoding="utf-8")
    assert "sk-secret" not in text
    assert "api.test" not in text


# --- sessions ---------------------------------------------------------------


@pytest.mark.parametrize("session_id", ["0" * 32, "not-an-id", "..%2Fconfig", ".."])
async def test_unknown_session_is_404(client: httpx.AsyncClient, session_id: str) -> None:
    assert (await client.get(f"/api/sessions/{session_id}")).status_code == 404
    assert (await client.delete(f"/api/sessions/{session_id}")).status_code == 404


async def test_session_list_reports_unreadable_files(client: httpx.AsyncClient, data_dir: Path) -> None:
    await add_profile(client)
    session = await add_session(client, model="m")
    (data_dir / "sessions" / f"{'1' * 32}.json").write_text("{broken", encoding="utf-8")

    listed = (await client.get("/api/sessions")).json()
    assert [s["id"] for s in listed["sessions"]] == [session["id"]]
    assert listed["sessions"][0]["message_count"] == 0
    assert len(listed["warnings"]) == 1


async def test_searching_all_sessions(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("a reply about tokens")
    await add_profile(client)
    session = await add_session(client, model="test-model")
    await chat(client, session["id"], {"content": "Explain prompt caching"})

    response = await client.get("/api/search", params={"q": "tokens"})
    assert response.status_code == 200
    data = response.json()
    assert data["query"] == "tokens"
    assert [hit["id"] for hit in data["sessions"]] == [session["id"]]
    hit = data["sessions"][0]
    assert hit["title_match"] is False
    assert hit["matches"][0]["role"] == "assistant"
    assert "tokens" in hit["matches"][0]["snippet"]

    # The question text is searchable too.
    assert [h["id"] for h in (await client.get("/api/search", params={"q": "caching"})).json()["sessions"]] == [
        session["id"]
    ]

    # Nothing, and an empty query.
    assert (await client.get("/api/search", params={"q": "zebra"})).json()["sessions"] == []
    assert (await client.get("/api/search", params={"q": "  "})).json()["sessions"] == []


async def test_groups_and_their_chats(client: httpx.AsyncClient) -> None:
    first = await add_session(client, model="m")
    second = await add_session(client, model="m")

    empty = (await client.get("/api/groups")).json()
    assert empty == {"groups": [], "assignments": {}}

    created = await client.post("/api/groups", json={"name": "Work"})
    assert created.status_code == 201
    assert created.json()["groups"] == [{"id": "work", "name": "Work"}]

    assigned = await client.put(f"/api/sessions/{first['id']}/group", json={"group_id": "work"})
    assert assigned.status_code == 204
    assert (await client.get("/api/groups")).json()["assignments"] == {first["id"]: "work"}

    renamed = await client.patch("/api/groups/work", json={"name": "Job"})
    assert renamed.json()["groups"] == [{"id": "work", "name": "Job"}]

    # Unknown group or session is refused.
    assert (await client.put(f"/api/sessions/{first['id']}/group", json={"group_id": "nope"})).status_code == 404
    assert (await client.put(f"/api/sessions/{'0' * 32}/group", json={"group_id": "work"})).status_code == 404

    # Taking a chat out of its group.
    assert (await client.put(f"/api/sessions/{first['id']}/group", json={"group_id": None})).status_code == 204
    assert (await client.get("/api/groups")).json()["assignments"] == {}

    # Deleting a group ungroups its chats.
    await client.put(f"/api/sessions/{second['id']}/group", json={"group_id": "work"})
    assert (await client.delete("/api/groups/work")).status_code == 204
    data = (await client.get("/api/groups")).json()
    assert data == {"groups": [], "assignments": {}}

    # Deleting a chat removes its assignment.
    await client.post("/api/groups", json={"name": "Temp"})
    await client.put(f"/api/sessions/{second['id']}/group", json={"group_id": "temp"})
    assert (await client.delete(f"/api/sessions/{second['id']}")).status_code == 204
    assert (await client.get("/api/groups")).json()["assignments"] == {}

    assert (await client.delete("/api/groups/nope")).status_code == 404


async def test_reordering_groups(client: httpx.AsyncClient) -> None:
    session = await add_session(client, model="m")
    for name in ("Work", "Life", "Play"):
        await client.post("/api/groups", json={"name": name})
    await client.put(f"/api/sessions/{session['id']}/group", json={"group_id": "work"})

    response = await client.put("/api/groups/order", json={"ids": ["life", "play", "work"]})
    assert response.status_code == 200
    assert [g["id"] for g in response.json()["groups"]] == ["life", "play", "work"]
    listed = (await client.get("/api/groups")).json()
    assert [g["id"] for g in listed["groups"]] == ["life", "play", "work"]
    assert listed["assignments"] == {session["id"]: "work"}

    # The order must list every group exactly once.
    for bad in (["life", "work"], ["life", "life", "work"], ["life", "work", "nope"], []):
        response = await client.put("/api/groups/order", json={"ids": bad})
        assert response.status_code == 422, bad
    assert [g["id"] for g in (await client.get("/api/groups")).json()["groups"]] == ["life", "play", "work"]


async def test_bulk_assign_and_delete(client: httpx.AsyncClient) -> None:
    first = await add_session(client, model="m")
    second = await add_session(client, model="m")
    third = await add_session(client, model="m")
    await client.post("/api/groups", json={"name": "Work"})

    # Several chats into one group, in a single call.
    response = await client.post(
        "/api/sessions/bulk/group", json={"ids": [first["id"], second["id"]], "group_id": "work"}
    )
    assert response.status_code == 204
    assert (await client.get("/api/groups")).json()["assignments"] == {
        first["id"]: "work",
        second["id"]: "work",
    }

    # A bulk move replaces the earlier group for those chats and leaves others alone.
    await client.post("/api/groups", json={"name": "Life"})
    await client.post(
        "/api/sessions/bulk/group", json={"ids": [first["id"], third["id"]], "group_id": "life"}
    )
    assert (await client.get("/api/groups")).json()["assignments"] == {
        first["id"]: "life",
        second["id"]: "work",
        third["id"]: "life",
    }

    # Bulk ungroup.
    assert (
        await client.post("/api/sessions/bulk/group", json={"ids": [first["id"], third["id"]], "group_id": None})
    ).status_code == 204
    assert (await client.get("/api/groups")).json()["assignments"] == {second["id"]: "work"}

    # Unknown group or session is refused and nothing changes.
    assert (
        await client.post("/api/sessions/bulk/group", json={"ids": [first["id"]], "group_id": "nope"})
    ).status_code == 404
    assert (
        await client.post("/api/sessions/bulk/group", json={"ids": [first["id"], "0" * 32], "group_id": "life"})
    ).status_code == 404
    assert (await client.get("/api/groups")).json()["assignments"] == {second["id"]: "work"}

    # Bulk delete removes the chats and their group assignments; unknown ids are skipped.
    response = await client.post(
        "/api/sessions/bulk/delete", json={"ids": [first["id"], second["id"], "0" * 32]}
    )
    assert response.status_code == 200
    assert response.json() == {"deleted": 2}
    listed = (await client.get("/api/sessions")).json()["sessions"]
    assert [session["id"] for session in listed] == [third["id"]]
    assert (await client.get("/api/groups")).json()["assignments"] == {}
    assert (await client.get(f"/api/sessions/{first['id']}")).status_code == 404

    # An empty list is refused.
    assert (await client.post("/api/sessions/bulk/delete", json={"ids": []})).status_code == 422


async def test_patch_and_delete_a_session(client: httpx.AsyncClient) -> None:
    session = await add_session(client, model="m")

    response = await client.patch(
        f"/api/sessions/{session['id']}", json={"title": "Renamed", "temperature": 1.2, "system_prompt": "x"}
    )
    assert response.status_code == 200
    assert (response.json()["title"], response.json()["temperature"]) == ("Renamed", 1.2)
    assert response.json()["model"] == "m"  # untouched

    too_hot = await client.patch(f"/api/sessions/{session['id']}", json={"temperature": 5})
    assert too_hot.status_code == 422

    assert (await client.delete(f"/api/sessions/{session['id']}")).status_code == 204
    assert (await client.get(f"/api/sessions/{session['id']}")).status_code == 404


async def test_duplicating_a_session(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: stream("answer")
    await add_profile(client)
    session = await add_session(client, model="test-model", system_prompt="be brief")
    await chat(client, session["id"], {"content": "question"})
    renamed = await client.patch(f"/api/sessions/{session['id']}", json={"title": "Original"})
    assert renamed.status_code == 200

    response = await client.post(f"/api/sessions/{session['id']}/duplicate")
    assert response.status_code == 201
    copy = response.json()
    assert copy["id"] != session["id"]
    assert copy["title"] == "Original"
    assert (copy["created_at"], copy["updated_at"]) == (renamed.json()["created_at"], renamed.json()["updated_at"])
    assert copy["system_prompt"] == "be brief"
    assert [(m["role"], m["content"]) for m in copy["messages"]] == [
        ("user", "question"),
        ("assistant", "answer"),
    ]

    listed = (await client.get("/api/sessions")).json()["sessions"]
    assert {s["id"] for s in listed} == {session["id"], copy["id"]}
    # The copy is a session in its own right.
    assert (await client.get(f"/api/sessions/{copy['id']}")).status_code == 200
    assert (await client.post(f"/api/sessions/{'0' * 32}/duplicate")).status_code == 404


async def test_branching_a_session_from_the_middle(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: stream("answer")
    await add_profile(client)
    session = await add_session(client, model="test-model", system_prompt="be brief")
    await chat(client, session["id"], {"content": "question"})
    source = (await client.get(f"/api/sessions/{session['id']}")).json()

    # Branch after the first message: only the question is copied. The copy's
    # update time is the time of that message, and it keeps the source's creation time.
    response = await client.post(f"/api/sessions/{session['id']}/branch", json={"up_to": 0})
    assert response.status_code == 201
    copy = response.json()
    assert copy["id"] != session["id"]
    assert [(m["role"], m["content"]) for m in copy["messages"]] == [("user", "question")]
    assert (copy["title"], copy["model"], copy["system_prompt"]) == (
        source["title"], "test-model", "be brief"
    )
    assert copy["updated_at"] == source["messages"][0]["created_at"]
    assert copy["created_at"] == source["created_at"]
    assert copy["title"] == "question"

    # Branch at the end: both messages are copied; its time is the answer's time.
    full = await client.post(f"/api/sessions/{session['id']}/branch", json={"up_to": 1})
    assert full.status_code == 201
    assert [(m["role"], m["content"]) for m in full.json()["messages"]] == [
        ("user", "question"),
        ("assistant", "answer"),
    ]
    assert full.json()["updated_at"] == source["messages"][1]["created_at"]

    # The source is untouched and the copies are real sessions.
    original = await client.get(f"/api/sessions/{session['id']}")
    assert len(original.json()["messages"]) == 2
    assert (await client.get(f"/api/sessions/{copy['id']}")).status_code == 200
    ids = {s["id"] for s in (await client.get("/api/sessions")).json()["sessions"]}
    assert {session["id"], copy["id"], full.json()["id"]} <= ids

    # Out-of-range and negative indexes are refused; unknown sessions are 404.
    assert (
        await client.post(f"/api/sessions/{session['id']}/branch", json={"up_to": 2})
    ).status_code == 422
    assert (
        await client.post(f"/api/sessions/{session['id']}/branch", json={"up_to": -1})
    ).status_code == 422
    assert (
        await client.post(f"/api/sessions/{'0' * 32}/branch", json={"up_to": 0})
    ).status_code == 404


# --- profiles ---------------------------------------------------------------


async def test_profiles_never_expose_the_key(client: httpx.AsyncClient) -> None:
    created = await add_profile(client, api_key="sk-secret")
    assert created["profiles"][0]["has_key"] is True
    assert created["active_profile_id"] == "test"
    assert "sk-secret" not in json.dumps(created)

    listed = (await client.get("/api/profiles")).json()
    assert "sk-secret" not in json.dumps(listed)
    assert "api_key" not in listed["profiles"][0]


async def test_editing_a_profile_without_a_key_keeps_the_key(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    await add_profile(client, api_key="sk-secret")

    response = await client.put("/api/profiles/test", json={"name": "Renamed"})
    assert response.status_code == 200
    assert response.json()["profiles"][0]["name"] == "Renamed"
    assert response.json()["profiles"][0]["has_key"] is True

    upstream.handler = lambda request: stream("ok")
    session = await add_session(client, model="m")  # no profile_id: uses the active one
    await chat(client, session["id"], {"content": "hi"})
    assert upstream.requests[-1].headers["authorization"] == "Bearer sk-secret"


async def test_delete_and_activate_profiles(client: httpx.AsyncClient) -> None:
    await add_profile(client, name="One", base_url="https://one.test/v1")
    await add_profile(client, name="Two", base_url="https://two.test/v1")

    activated = await client.post("/api/profiles/two/activate")
    assert activated.json()["active_profile_id"] == "two"

    assert (await client.delete("/api/profiles/two")).status_code == 204
    listed = (await client.get("/api/profiles")).json()
    assert [p["id"] for p in listed["profiles"]] == ["one"]
    assert listed["active_profile_id"] == "one"
    assert (await client.delete("/api/profiles/two")).status_code == 404


async def test_invalid_base_url_is_rejected(client: httpx.AsyncClient) -> None:
    response = await client.post("/api/profiles", json={"name": "Bad", "base_url": "api.test"})
    assert response.status_code == 422

    await add_profile(client)
    response = await client.put("/api/profiles/test", json={"base_url": "ftp://api.test"})
    assert response.status_code == 422
    listed = (await client.get("/api/profiles")).json()
    assert listed["profiles"][0]["base_url"] == "https://api.test/v1"


async def test_models_are_proxied_with_the_profile_key(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: httpx.Response(
        200,
        json={
            "data": [
                {"id": "b", "capabilities": {"reasoning": {"effort": ["low", "high"]}}},
                {"id": "a"},
            ]
        },
    )
    await add_profile(client, api_key="sk-secret")

    response = await client.get("/api/profiles/test/models")
    body = response.json()
    assert body["models"] == [
        {"id": "a", "reasoning_efforts": None},
        {"id": "b", "reasoning_efforts": ["low", "high"]},
    ]
    assert body["cached"] is False
    assert body["fetched_at"]
    assert upstream.requests[-1].url == "https://api.test/v1/models"
    assert upstream.requests[-1].headers["authorization"] == "Bearer sk-secret"


async def test_models_are_saved_and_reused(client: httpx.AsyncClient, upstream: Upstream, data_dir: Path) -> None:
    upstream.handler = lambda request: httpx.Response(200, json={"data": [{"id": "a"}]})
    await add_profile(client)

    first = (await client.get("/api/profiles/test/models")).json()
    assert first["cached"] is False
    assert (data_dir / "models" / "test.json").exists()

    second = (await client.get("/api/profiles/test/models")).json()
    assert second["cached"] is True
    assert second["models"] == first["models"]
    assert second["fetched_at"] == first["fetched_at"]
    assert len(upstream.requests) == 1, "the saved list should answer without the provider"

    refreshed = (await client.get("/api/profiles/test/models?refresh=1")).json()
    assert refreshed["cached"] is False
    assert len(upstream.requests) == 2


async def test_a_saved_list_is_used_when_the_provider_is_unreachable(
    client: httpx.AsyncClient, upstream: Upstream
) -> None:
    upstream.handler = lambda request: httpx.Response(200, json={"data": [{"id": "a"}]})
    await add_profile(client)
    await client.get("/api/profiles/test/models")

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 11001] getaddrinfo failed")

    upstream.handler = unreachable
    response = await client.get("/api/profiles/test/models?refresh=1")
    body = response.json()
    assert response.status_code == 200
    assert body["cached"] is True
    assert body["models"] == [{"id": "a", "reasoning_efforts": None}]
    assert "host name could not be resolved" in body["warning"]


async def test_deleting_a_profile_removes_its_saved_list(
    client: httpx.AsyncClient, upstream: Upstream, data_dir: Path
) -> None:
    upstream.handler = lambda request: httpx.Response(200, json={"data": [{"id": "a"}]})
    await add_profile(client)
    await client.get("/api/profiles/test/models")
    assert (data_dir / "models" / "test.json").exists()

    assert (await client.delete("/api/profiles/test")).status_code == 204
    assert not (data_dir / "models" / "test.json").exists()


async def test_models_failure_is_a_bad_gateway(client: httpx.AsyncClient, upstream: Upstream) -> None:
    upstream.handler = lambda request: httpx.Response(401, json={"error": {"message": "Invalid key"}})
    await add_profile(client)

    response = await client.get("/api/profiles/test/models")
    assert response.status_code == 502
    assert "Invalid key" in response.json()["detail"]
    assert (await client.get("/api/profiles/nope/models")).status_code == 404


# --- UI ---------------------------------------------------------------------


async def test_ui_and_static_files_are_served(client: httpx.AsyncClient) -> None:
    index = await client.get("/")
    assert index.status_code == 200
    # The page and its assets are revalidated on each load, so a refreshed UI
    # never mixes a stale stylesheet with new markup or script.
    assert index.headers.get("cache-control") == "no-cache"
    assert (await client.get("/static/style.css")).headers.get("cache-control") == "no-cache"
    assert '<div id="app">' in index.text
    # The model field is a combobox with its own list, not a datalist (browsers
    # show no dropdown for those, so fetched models were unreachable).
    assert 'id="model-menu"' in index.text
    assert 'aria-controls="model-menu"' in index.text
    assert "<datalist" not in index.text
    assert 'id="session-temperature-auto"' in index.text
    assert 'id="session-thinking"' in index.text
    assert 'id="rename-chat"' not in index.text
    for path in ("/static/app.js", "/static/style.css", "/static/vendor/marked.min.js"):
        assert (await client.get(path)).status_code == 200, path
    # KaTeX is vendored with its stylesheet and fonts, so formulas render offline.
    for path in (
        "/static/vendor/katex.min.js",
        "/static/vendor/auto-render.min.js",
        "/static/vendor/katex.min.css",
        "/static/vendor/fonts/KaTeX_Main-Regular.woff2",
    ):
        assert (await client.get(path)).status_code == 200, path
    assert "/static/vendor/katex.min.js" in index.text
    # The browser asks for this on its own; answering keeps the console clean.
    assert (await client.get("/favicon.ico")).status_code == 204
