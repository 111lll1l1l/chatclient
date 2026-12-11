"""The saved model list per profile."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatclient.model_cache import ModelCache

MODELS = [{"id": "a", "reasoning_efforts": ["low"]}, {"id": "b", "reasoning_efforts": None}]


@pytest.fixture
def cache(tmp_path: Path) -> ModelCache:
    return ModelCache(tmp_path / "models")


def test_save_then_load(cache: ModelCache) -> None:
    entry = cache.save("test", "https://api.test/v1", MODELS)

    assert entry["profile_id"] == "test"
    assert entry["base_url"] == "https://api.test/v1"
    assert entry["models"] == MODELS
    assert entry["fetched_at"]
    assert cache.load("test", "https://api.test/v1") == entry
    assert json.loads((cache.directory / "test.json").read_text(encoding="utf-8")) == entry


def test_a_missing_file_is_no_cache(cache: ModelCache) -> None:
    assert cache.load("test", "https://api.test/v1") is None


def test_a_different_base_url_ignores_the_old_list(cache: ModelCache) -> None:
    cache.save("test", "https://api.test/v1", MODELS)
    assert cache.load("test", "https://other.test/v1") is None


def test_a_corrupt_file_is_no_cache(cache: ModelCache) -> None:
    cache.directory.mkdir(parents=True, exist_ok=True)
    (cache.directory / "test.json").write_text("{not json", encoding="utf-8")
    assert cache.load("test", "https://api.test/v1") is None


def test_an_entry_without_models_is_no_cache(cache: ModelCache) -> None:
    cache.directory.mkdir(parents=True, exist_ok=True)
    (cache.directory / "test.json").write_text(
        json.dumps({"profile_id": "test", "base_url": "https://api.test/v1", "models": "nope"}),
        encoding="utf-8",
    )
    assert cache.load("test", "https://api.test/v1") is None


def test_profiles_are_separate(cache: ModelCache) -> None:
    cache.save("one", "https://one.test/v1", [{"id": "one-model", "reasoning_efforts": None}])
    cache.save("two", "https://two.test/v1", [{"id": "two-model", "reasoning_efforts": None}])

    assert cache.load("one", "https://one.test/v1")["models"][0]["id"] == "one-model"
    assert cache.load("two", "https://two.test/v1")["models"][0]["id"] == "two-model"


def test_remove_deletes_the_file(cache: ModelCache) -> None:
    cache.save("test", "https://api.test/v1", MODELS)
    cache.remove("test")
    assert cache.load("test", "https://api.test/v1") is None
    cache.remove("test")  # removing twice is harmless


@pytest.mark.parametrize("bad_id", ["../config", "a/b", "Test", "", "-x", "a b"])
def test_ids_that_cannot_name_a_file_are_ignored(cache: ModelCache, bad_id: str) -> None:
    assert cache.load(bad_id, "https://api.test/v1") is None
    assert cache.save(bad_id, "https://api.test/v1", MODELS)["models"] == MODELS
    cache.remove(bad_id)
