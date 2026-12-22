"""Grouping chats into folders."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatclient.groups import GroupNotFound, GroupStore


@pytest.fixture
def store(tmp_path: Path) -> GroupStore:
    return GroupStore(tmp_path / "groups.json")


def test_no_file_means_no_groups(store: GroupStore) -> None:
    data = store.load()
    assert data.groups == []
    assert data.assignments == {}


def test_create_names_and_ids(store: GroupStore) -> None:
    first = store.create("Work")
    assert [(g.id, g.name) for g in first.groups] == [("work", "Work")]

    second = store.create("Work")
    assert [g.id for g in second.groups] == ["work", "work-2"]

    third = store.create("  Personal  ")
    assert third.groups[2].name == "Personal"
    assert store.load().groups[2].id == "personal"


def test_rename(store: GroupStore) -> None:
    store.create("Work")
    data = store.rename("work", "Job")
    assert data.groups[0].name == "Job"
    assert store.load().groups[0].name == "Job"


def test_rename_unknown_group(store: GroupStore) -> None:
    with pytest.raises(GroupNotFound):
        store.rename("nope", "x")


def test_reorder_groups(store: GroupStore) -> None:
    for name in ("Work", "Life", "Play"):
        store.create(name)
    store.assign("a", "work")

    data = store.reorder(["life", "play", "work"])
    assert [g.id for g in data.groups] == ["life", "play", "work"]
    assert [g.id for g in store.load().groups] == ["life", "play", "work"]
    # Reordering only changes the list order; names and assignments stay.
    assert [g.name for g in data.groups] == ["Life", "Play", "Work"]
    assert store.load().assignments == {"a": "work"}


def test_reorder_groups_refuses_an_incomplete_or_unknown_order(store: GroupStore) -> None:
    for name in ("Work", "Life"):
        store.create(name)
    for bad in (["work"], ["work", "work"], ["work", "life", "nope"], [], ["nope", "life"]):
        with pytest.raises(ValueError):
            store.reorder(bad)
    assert [g.id for g in store.load().groups] == ["work", "life"]


def test_assign_and_unassign(store: GroupStore) -> None:
    store.create("Work")
    store.assign("session-1", "work")
    assert store.load().assignments == {"session-1": "work"}

    store.assign("session-1", None)
    assert store.load().assignments == {}


def test_assigning_to_an_unknown_group(store: GroupStore) -> None:
    with pytest.raises(GroupNotFound):
        store.assign("session-1", "nope")


def test_deleting_a_group_ungroups_its_sessions(store: GroupStore) -> None:
    store.create("Work")
    store.create("Life")
    store.assign("a", "work")
    store.assign("b", "work")
    store.assign("c", "life")

    data = store.delete("work")
    assert [g.id for g in data.groups] == ["life"]
    assert data.assignments == {"c": "life"}
    assert store.load().assignments == {"c": "life"}


def test_unassign_removes_only_that_session(store: GroupStore) -> None:
    store.create("Work")
    store.assign("a", "work")
    store.assign("b", "work")
    store.unassign("a")
    assert store.load().assignments == {"b": "work"}


def test_assign_many_puts_everything_in_one_group(store: GroupStore) -> None:
    store.create("Work")
    store.assign("old", "work")
    store.assign_many(["a", "b", "c"], "work")
    assert store.load().assignments == {"old": "work", "a": "work", "b": "work", "c": "work"}

    store.assign_many(["a", "b"], None)
    assert store.load().assignments == {"old": "work", "c": "work"}


def test_assign_many_checks_the_group(store: GroupStore) -> None:
    with pytest.raises(GroupNotFound):
        store.assign_many(["a", "b"], "nope")
    store.unassign("missing")  # harmless


def test_assignments_survive_a_reload(store: GroupStore) -> None:
    store.create("Work")
    store.assign("a", "work")
    on_disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert on_disk["groups"] == [{"id": "work", "name": "Work"}]
    assert on_disk["assignments"] == {"a": "work"}
    assert store.load().assignments == {"a": "work"}


def test_a_corrupt_file_is_set_aside(store: GroupStore) -> None:
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{not json", encoding="utf-8")

    data = store.load()
    assert data.groups == []
    backups = list(store.path.parent.glob("groups.json.corrupt-*"))
    assert len(backups) == 1
