"""Session store: one JSON file per session."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatclient.store import (
    DEFAULT_TITLE,
    CorruptSession,
    InvalidSessionId,
    Message,
    SessionNotFound,
    SessionStore,
    make_snippet,
    make_title,
)
from chatclient.storage import now_iso


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions")


def test_create_writes_one_json_file(store: SessionStore) -> None:
    session = store.create(model="m", system_prompt="be brief", temperature=0.2)

    path = store.directory / f"{session.id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["id"] == session.id
    assert data["title"] == DEFAULT_TITLE
    assert data["model"] == "m"
    assert data["system_prompt"] == "be brief"
    assert data["temperature"] == 0.2
    assert data["messages"] == []
    assert store.get(session.id) == session


def test_append_message_persists(store: SessionStore) -> None:
    session = store.create(model="m")
    store.append_message(session.id, Message(role="user", content="hi", created_at=now_iso()))
    updated = store.append_message(
        session.id, Message(role="assistant", content="hello", created_at=now_iso(), model="m")
    )

    assert [m.role for m in updated.messages] == ["user", "assistant"]
    assert updated.messages[0].model is None
    assert updated.messages[1].model == "m"
    assert store.get(session.id).messages[1].content == "hello"


def test_update_changes_only_the_given_fields(store: SessionStore) -> None:
    session = store.create(model="m", system_prompt="keep me")
    updated = store.update(session.id, model="other", temperature=1.5)

    assert (updated.model, updated.temperature) == ("other", 1.5)
    assert updated.system_prompt == "keep me"
    assert store.get(session.id).model == "other"


def test_thinking_level_defaults_to_default_and_can_change(store: SessionStore) -> None:
    session = store.create(model="m")
    assert session.reasoning_effort is None

    for level in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        updated = store.update(session.id, reasoning_effort=level)
        assert updated.reasoning_effort == level
        assert store.get(session.id).reasoning_effort == level

    cleared = store.update(session.id, reasoning_effort=None)
    assert cleared.reasoning_effort is None


def test_a_thinking_level_must_be_known(store: SessionStore) -> None:
    session = store.create()
    for bad in ("maximum", "HIGH", "medium!", "x-high"):
        with pytest.raises(ValueError):
            store.update(session.id, reasoning_effort=bad)


def test_a_session_saved_with_the_old_off_value_still_loads(store: SessionStore) -> None:
    session = store.create()
    path = store.directory / f"{session.id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["reasoning_effort"] = "off"  # the value the previous version wrote
    path.write_text(json.dumps(data), encoding="utf-8")

    loaded = store.get(session.id)
    assert loaded.reasoning_effort == "none"
    assert [summary.id for summary in store.list()[0]] == [session.id]


def test_renaming_does_not_change_the_update_time(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(["2026-12-10T10:00:00+08:00", "2026-12-10T10:05:00+08:00", "2026-12-10T10:10:00+08:00"])
    monkeypatch.setattr("chatclient.store.now_iso", lambda: next(clock))
    session = store.create()
    assert session.updated_at == "2026-12-10T10:00:00+08:00"

    renamed = store.update(session.id, title="A new name")
    assert renamed.title == "A new name"
    assert renamed.updated_at == "2026-12-10T10:00:00+08:00"

    # Any other change is a conversation event and does move the time.
    changed = store.update(session.id, model="other")
    assert changed.updated_at == "2026-12-10T10:05:00+08:00"


def test_create_accepts_a_thinking_level(store: SessionStore) -> None:
    assert store.create(reasoning_effort="low").reasoning_effort == "low"


def test_updating_to_the_same_values_is_not_a_change(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(["2026-12-10T10:00:00+08:00", "2026-12-10T10:05:00+08:00"])
    monkeypatch.setattr("chatclient.store.now_iso", lambda: next(clock))
    session = store.create(model="m", system_prompt="", temperature=None)

    same = store.update(session.id, model="m", system_prompt="", temperature=None)
    assert same.updated_at == "2026-12-10T10:00:00+08:00"

    # A title sent back unchanged, mixed with no-op settings, changes nothing either.
    mixed = store.update(session.id, title=session.title, reasoning_effort=None)
    assert mixed.updated_at == "2026-12-10T10:00:00+08:00"

    real = store.update(session.id, model="other")
    assert real.updated_at == "2026-12-10T10:05:00+08:00"


@pytest.mark.parametrize("field", ["id", "messages", "created_at", "nonsense"])
def test_update_refuses_protected_fields(store: SessionStore, field: str) -> None:
    session = store.create()
    with pytest.raises(ValueError):
        store.update(session.id, **{field: "x"})


def test_branch_copies_messages_up_to_an_index(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(
        [
            "2026-12-10T10:00:00+08:00",  # create
            "2026-12-10T10:00:01+08:00",  # append 1
            "2026-12-10T10:00:02+08:00",  # append 2
            "2026-12-10T10:00:03+08:00",  # append 3
        ]
    )
    monkeypatch.setattr("chatclient.store.now_iso", lambda: next(clock))
    source = store.create(profile_id="p", model="m", system_prompt="s", temperature=1.1, reasoning_effort="high")
    for role, content, when in (
        ("user", "one", "2026-12-10T10:00:01+08:00"),
        ("assistant", "two", "2026-12-10T10:00:02+08:00"),
        ("user", "three", "2026-12-10T10:00:03+08:00"),
    ):
        store.append_message(source.id, Message(role=role, content=content, created_at=when))
    source = store.get(source.id)

    copy = store.branch(source.id, 1)

    assert copy.id != source.id
    assert [m.content for m in copy.messages] == ["one", "two"]
    assert [m.created_at for m in copy.messages] == [
        "2026-12-10T10:00:01+08:00",
        "2026-12-10T10:00:02+08:00",
    ]
    assert (copy.title, copy.profile_id, copy.model, copy.system_prompt) == (
        source.title, "p", "m", "s"
    )
    assert (copy.temperature, copy.reasoning_effort) == (1.1, "high")
    # The copy is as old as the conversation it holds: its update time is the
    # last copied message's time, and its creation time is the source's.
    assert copy.created_at == source.created_at == "2026-12-10T10:00:00+08:00"
    assert copy.updated_at == "2026-12-10T10:00:02+08:00"
    # The source is untouched.
    assert [m.content for m in store.get(source.id).messages] == ["one", "two", "three"]
    assert store.get(source.id).updated_at == source.updated_at


def test_branch_refuses_a_missing_index(store: SessionStore) -> None:
    session = store.create()
    with pytest.raises(ValueError):
        store.branch(session.id, 0)
    store.append_message(session.id, Message(role="user", content="one", created_at=now_iso()))
    with pytest.raises(ValueError):
        store.branch(session.id, 1)
    with pytest.raises(ValueError):
        store.branch(session.id, -1)


def test_delete_removes_the_file(store: SessionStore) -> None:
    session = store.create()
    store.delete(session.id)
    assert not (store.directory / f"{session.id}.json").exists()
    with pytest.raises(SessionNotFound):
        store.get(session.id)
    with pytest.raises(SessionNotFound):
        store.delete(session.id)


def test_duplicate_copies_the_conversation(store: SessionStore) -> None:
    source = store.create(
        profile_id="p1",
        model="m",
        system_prompt="be brief",
        temperature=1.2,
        reasoning_effort="high",
    )
    store.append_message(source.id, Message(role="user", content="hi", created_at=now_iso()))
    store.append_message(
        source.id,
        Message(role="assistant", content="hello", created_at=now_iso(), model="m", reasoning="why"),
    )

    copy = store.duplicate(source.id)
    current = store.get(source.id)

    assert copy.id != source.id
    assert copy.title == current.title == "New chat"
    assert (copy.created_at, copy.updated_at) == (current.created_at, current.updated_at)
    assert (copy.profile_id, copy.model, copy.system_prompt) == ("p1", "m", "be brief")
    assert (copy.temperature, copy.reasoning_effort) == (1.2, "high")
    assert [(m.role, m.content, m.model, m.reasoning) for m in copy.messages] == [
        ("user", "hi", None, None),
        ("assistant", "hello", "m", "why"),
    ]
    assert store.get(copy.id).messages[1].content == "hello"
    assert (store.directory / f"{copy.id}.json").exists()


def test_duplicate_leaves_the_original_alone(store: SessionStore) -> None:
    source = store.create(model="m")
    store.append_message(source.id, Message(role="user", content="hi", created_at=now_iso()))
    copy = store.duplicate(source.id)

    store.append_message(copy.id, Message(role="user", content="only in the copy", created_at=now_iso()))

    assert [m.content for m in store.get(source.id).messages] == ["hi"]
    assert [m.content for m in store.get(copy.id).messages] == ["hi", "only in the copy"]
    assert store.get(source.id).title == "New chat"


def test_duplicate_of_a_missing_session(store: SessionStore) -> None:
    with pytest.raises(SessionNotFound):
        store.duplicate("0" * 32)


def test_duplicate_title_can_be_given(store: SessionStore) -> None:
    source = store.create()
    assert store.duplicate(source.id, title="Custom copy").title == "Custom copy"


@pytest.mark.parametrize("bad_id", ["../config", "..", "a/b", "", "ABCDEF" * 6, "x" * 32])
def test_ids_that_cannot_name_a_file_are_rejected(store: SessionStore, bad_id: str) -> None:
    with pytest.raises(InvalidSessionId):
        store.get(bad_id)


def test_missing_session(store: SessionStore) -> None:
    with pytest.raises(SessionNotFound):
        store.get("0" * 32)


def test_corrupt_file_is_reported_and_skipped_in_the_list(store: SessionStore) -> None:
    good = store.create()
    (store.directory / f"{'1' * 32}.json").write_text("{not json", encoding="utf-8")
    (store.directory / f"{'2' * 32}.json").write_text('{"id": "wrong shape"}', encoding="utf-8")

    summaries, warnings = store.list()
    assert [s.id for s in summaries] == [good.id]
    assert len(warnings) == 2
    with pytest.raises(CorruptSession):
        store.get("1" * 32)


def test_list_is_newest_first(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(["2026-12-10T10:00:00+08:00", "2026-12-10T10:00:01+08:00", "2026-12-10T10:00:02+08:00"])
    monkeypatch.setattr("chatclient.store.now_iso", lambda: next(clock))
    older = store.create()
    newer = store.create()
    store.update(older.id, model="touched")  # a real change moves it to the top

    summaries, warnings = store.list()
    assert [s.id for s in summaries] == [older.id, newer.id]
    assert warnings == []
    assert summaries[0].message_count == 0


def test_list_on_a_missing_directory(store: SessionStore) -> None:
    assert store.list() == ([], [])


def test_no_temporary_files_are_left_behind(store: SessionStore) -> None:
    session = store.create()
    store.append_message(session.id, Message(role="user", content="hi", created_at=now_iso()))
    assert [p.name for p in store.directory.iterdir()] == [f"{session.id}.json"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("  Explain SSE  ", "Explain SSE"),
        ("line one\nline two", "line one line two"),
        ("", DEFAULT_TITLE),
        ("   \n  ", DEFAULT_TITLE),
        ("x" * 40, "x" * 40),
        ("y" * 60, "y" * 39 + "…"),
    ],
)
def test_make_title(content: str, expected: str) -> None:
    assert make_title(content) == expected


def test_make_snippet_centres_the_match() -> None:
    text = "a" * 200 + " needle " + "b" * 200
    snippet = make_snippet(text, "needle")
    assert "needle" in snippet
    assert snippet.startswith("…") and snippet.endswith("…")
    assert len(snippet) <= 95


def test_make_snippet_flattens_newlines() -> None:
    assert make_snippet("one\ntwo three", "two") == "one two three"


def test_make_snippet_without_a_match_truncates() -> None:
    assert make_snippet("x" * 200, "absent") == "x" * 90 + "…"


def _seed(store: SessionStore) -> tuple[str, str]:
    first = store.create(model="m")
    store.update(first.id, title="Caching notes")
    store.append_message(first.id, Message(role="user", content="How does prompt caching work?", created_at=now_iso()))
    second = store.create(model="m")
    store.update(second.id, title="Unrelated")
    store.append_message(second.id, Message(role="user", content="Tell me about SSE streams", created_at=now_iso()))
    store.append_message(
        second.id,
        Message(role="assistant", content="SSE keeps one connection open.", created_at=now_iso(), model="m"),
    )
    return first.id, second.id


def test_search_matches_titles_and_messages(store: SessionStore) -> None:
    first, second = _seed(store)

    title_hits = store.search("caching")
    assert [hit["id"] for hit in title_hits] == [first]
    assert title_hits[0]["title_match"] is True
    # The question also mentions caching, so it comes with a snippet.
    assert title_hits[0]["matches"][0]["role"] == "user"
    assert "caching" in title_hits[0]["matches"][0]["snippet"].lower()

    content_hits = store.search("sse")
    assert [hit["id"] for hit in content_hits] == [second]
    assert len(content_hits[0]["matches"]) == 2
    assert content_hits[0]["title_match"] is False


def test_search_is_case_insensitive(store: SessionStore) -> None:
    _, second = _seed(store)
    assert [hit["id"] for hit in store.search("sSe")] == [second]


def test_search_without_a_query_returns_nothing(store: SessionStore) -> None:
    _seed(store)
    assert store.search("") == []
    assert store.search("   ") == []


def test_search_respects_the_limit(store: SessionStore) -> None:
    for _ in range(5):
        session = store.create()
        store.append_message(session.id, Message(role="user", content="shared word", created_at=now_iso()))
    assert len(store.search("shared")) == 5
    assert len(store.search("shared", limit=2)) == 2


def test_search_skips_unreadable_files(store: SessionStore) -> None:
    _, second = _seed(store)
    (store.directory / f"{'1' * 32}.json").write_text("{broken", encoding="utf-8")
    assert [hit["id"] for hit in store.search("sse")] == [second]


def test_search_counts_a_title_only_match(store: SessionStore) -> None:
    session = store.create()
    store.update(session.id, title="Deployment checklist")
    hit = store.search("deployment")[0]
    assert hit["title_match"] is True
    assert hit["matches"] == []
