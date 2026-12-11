"""Saved model lists, one JSON file per provider profile.

The list changes rarely, and the provider may be unreachable when the UI opens
(a laptop that is offline, a flaky DNS server). Keeping the last good answer on
disk means the model picker and the thinking levels work without a network
round trip, and Fetch only has to refresh it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .storage import atomic_write_json, now_iso, read_json

# Profile ids come from slugify(); anything else never becomes a file name.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class ModelCache:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _path(self, profile_id: str) -> Path | None:
        if not _ID_RE.match(profile_id):
            return None
        return self.directory / f"{profile_id}.json"

    def load(self, profile_id: str, base_url: str) -> dict[str, Any] | None:
        """The saved entry for a profile, or None if missing, unreadable or stale."""
        path = self._path(profile_id)
        if path is None or not path.exists():
            return None
        try:
            data = read_json(path)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        # The profile now points somewhere else: the old list is not about it.
        if data.get("base_url") != base_url:
            return None
        if not isinstance(data.get("models"), list):
            return None
        return data

    def save(self, profile_id: str, base_url: str, models: list[dict[str, Any]]) -> dict[str, Any]:
        entry = {
            "profile_id": profile_id,
            "base_url": base_url,
            "fetched_at": now_iso(),
            "models": models,
        }
        path = self._path(profile_id)
        if path is not None:
            atomic_write_json(path, entry)
        return entry

    def remove(self, profile_id: str) -> None:
        path = self._path(profile_id)
        if path is not None:
            path.unlink(missing_ok=True)
