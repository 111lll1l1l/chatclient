"""Provider profiles and API keys."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from chatclient.config import ConfigStore, ProfileNotFound, profile_view


@pytest.fixture
def store(tmp_path: Path) -> ConfigStore:
    return ConfigStore(tmp_path / "config.json")


def test_first_profile_becomes_active(store: ConfigStore) -> None:
    config = store.create(name="DeepSeek", base_url="https://api.deepseek.com/v1/", api_key="sk-1", default_model="chat")

    assert [p.id for p in config.profiles] == ["deepseek"]
    assert config.active_profile_id == "deepseek"
    assert config.profiles[0].base_url == "https://api.deepseek.com/v1"  # trailing slash removed
    assert store.get("deepseek").api_key == "sk-1"


def test_duplicate_names_get_distinct_ids(store: ConfigStore) -> None:
    store.create(name="Local", base_url="http://localhost:11434/v1")
    config = store.create(name="Local", base_url="http://localhost:11435/v1")
    assert [p.id for p in config.profiles] == ["local", "local-2"]


def test_update_keeps_or_clears_the_key(store: ConfigStore) -> None:
    store.create(name="Test", base_url="https://api.test/v1", api_key="sk-1")

    kept = store.update("test", name="Renamed", api_key=None)
    assert kept.profiles[0].name == "Renamed"
    assert kept.profiles[0].api_key == "sk-1"

    cleared = store.update("test", api_key="")
    assert cleared.profiles[0].api_key == ""


def test_headers_are_kept_and_can_be_replaced_or_cleared(store: ConfigStore) -> None:
    created = store.create(name="Test", base_url="https://api.test/v1")
    assert created.profiles[0].headers == {}
    assert profile_view(created.profiles[0]).headers == {}

    headers = {"x-opencode-session": "{session_id}", "x-route": "eu"}
    saved = store.create(name="Go", base_url="https://opencode.ai/inference/go/v1", headers=headers)
    assert saved.profiles[1].headers == headers
    assert store.get("go").headers == headers
    assert profile_view(store.get("go")).headers == headers

    # An update that does not mention headers leaves them alone.
    renamed = store.update("go", name="Renamed")
    assert renamed.profiles[1].headers == headers

    replaced = store.update("go", headers={"x-only": "1"})
    assert replaced.profiles[1].headers == {"x-only": "1"}

    cleared = store.update("go", headers={})
    assert cleared.profiles[1].headers == {}


def test_header_names_and_values_are_checked(store: ConfigStore) -> None:
    for bad_name in ("x bad", "x:y", "naïve"):
        with pytest.raises(ValidationError):
            store.create(name="Bad", base_url="https://api.test/v1", headers={bad_name: "1"})
    with pytest.raises(ValidationError):
        store.create(name="Bad", base_url="https://api.test/v1", headers={"x-a": "one\ntwo"})

    # Surrounding whitespace is trimmed, empty names dropped.
    config = store.create(
        name="Spaced",
        base_url="https://api.test/v1",
        headers={"  x-a  ": " 1 ", "": "dropped"},
    )
    assert config.profiles[0].headers == {"x-a": "1"}


def test_a_profile_saved_with_the_old_session_flag_gets_a_header(store: ConfigStore) -> None:
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(
        json.dumps({
            "active_profile_id": "go",
            "profiles": [{
                "id": "go",
                "name": "Go",
                "base_url": "https://opencode.ai/inference/go/v1",
                "api_key": "",
                "default_model": "kimi-k3",
                "opencode_session": True,
            }],
        }),
        encoding="utf-8",
    )

    profile = store.get("go")
    assert profile.headers == {"x-opencode-session": "{session_id}"}
    assert "opencode_session" not in profile.model_dump()

    # A profile with the flag off gains no header.
    store.path.write_text(
        json.dumps({"profiles": [{"id": "plain", "name": "Plain", "base_url": "https://api.test/v1"}]}),
        encoding="utf-8",
    )
    assert store.get("plain").headers == {}


def test_delete_moves_the_active_profile(store: ConfigStore) -> None:
    store.create(name="One", base_url="https://one.test/v1")
    store.create(name="Two", base_url="https://two.test/v1")
    assert store.activate("two").active_profile_id == "two"

    config = store.delete("two")
    assert [p.id for p in config.profiles] == ["one"]
    assert config.active_profile_id == "one"

    config = store.delete("one")
    assert config.profiles == []
    assert config.active_profile_id is None


def test_unknown_profile(store: ConfigStore) -> None:
    with pytest.raises(ProfileNotFound):
        store.get("nope")
    with pytest.raises(ProfileNotFound):
        store.activate("nope")


@pytest.mark.parametrize("bad_url", ["api.test/v1", "ftp://api.test", "", "https://"])
def test_base_url_must_be_http(store: ConfigStore, bad_url: str) -> None:
    with pytest.raises(ValidationError):
        store.create(name="Bad", base_url=bad_url)


def test_missing_file_is_an_empty_config(store: ConfigStore) -> None:
    config = store.load()
    assert config.profiles == []
    assert config.active_profile_id is None


def test_corrupt_file_is_set_aside_not_lost(store: ConfigStore) -> None:
    store.path.write_text("{ not json", encoding="utf-8")

    config = store.load()
    assert config.profiles == []
    backups = list(store.path.parent.glob("config.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{ not json"


def test_key_is_stored_but_never_in_the_view(store: ConfigStore) -> None:
    config = store.create(name="Test", base_url="https://api.test/v1", api_key="sk-secret")
    on_disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert on_disk["profiles"][0]["api_key"] == "sk-secret"

    view = profile_view(config.profiles[0]).model_dump()
    assert view["has_key"] is True
    assert "sk-secret" not in json.dumps(view)
    assert "api_key" not in view
