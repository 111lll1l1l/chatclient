"""Groups (folders) for sessions, stored in ``data/groups.json``.

A session belongs to at most one group. The sessions themselves stay in their
own files; this file only holds the group names and which session is in which
group, so renaming a group never rewrites a conversation.
"""

from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path

from pydantic import BaseModel, Field

from .config import slugify
from .storage import atomic_write_json, now_iso, read_json

logger = logging.getLogger(__name__)


class GroupNotFound(KeyError):
    """No group with the given id exists."""


class Group(BaseModel):
    id: str
    name: str


class Groups(BaseModel):
    groups: list[Group] = Field(default_factory=list)
    # session id -> group id
    assignments: dict[str, str] = Field(default_factory=dict)


class GroupStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def load(self) -> Groups:
        with self._lock:
            if not self.path.exists():
                return Groups()
            try:
                return Groups.model_validate(read_json(self.path))
            except ValueError as exc:
                backup = self.path.with_name(f"{self.path.name}.corrupt-{now_iso().replace(':', '')}")
                shutil.move(str(self.path), str(backup))
                logger.warning("Group file %s is unreadable (%s); moved to %s", self.path, exc, backup)
                return Groups()

    def save(self, groups: Groups) -> None:
        with self._lock:
            atomic_write_json(self.path, groups.model_dump(mode="json"))

    def list(self) -> Groups:
        return self.load()

    def create(self, name: str) -> Groups:
        with self._lock:
            data = self.load()
            taken = {group.id for group in data.groups}
            base = slugify(name)
            group_id, n = base, 2
            while group_id in taken:
                group_id = f"{base}-{n}"
                n += 1
            data.groups.append(Group(id=group_id, name=name.strip()))
            self.save(data)
            return data

    def rename(self, group_id: str, name: str) -> Groups:
        with self._lock:
            data = self.load()
            group = _find(data, group_id)
            group.name = name.strip()
            self.save(data)
            return data

    def delete(self, group_id: str) -> Groups:
        """Remove a group; its sessions become ungrouped."""
        with self._lock:
            data = self.load()
            group = _find(data, group_id)
            data.groups.remove(group)
            data.assignments = {
                session: assigned for session, assigned in data.assignments.items() if assigned != group_id
            }
            self.save(data)
            return data

    def reorder(self, group_ids: list[str]) -> Groups:
        """Put the groups in the given order; it must list every group once."""
        with self._lock:
            data = self.load()
            by_id = {group.id: group for group in data.groups}
            if len(group_ids) != len(set(group_ids)):
                raise ValueError("Group ids must be unique.")
            if set(group_ids) != set(by_id):
                raise ValueError("The order must list every group exactly once.")
            data.groups = [by_id[group_id] for group_id in group_ids]
            self.save(data)
            return data

    def assign(self, session_id: str, group_id: str | None) -> Groups:
        """Put a session in a group, or in none when ``group_id`` is None."""
        with self._lock:
            data = self.load()
            if group_id is None:
                data.assignments.pop(session_id, None)
            else:
                _find(data, group_id)
                data.assignments[session_id] = group_id
            self.save(data)
            return data

    def assign_many(self, session_ids: list[str], group_id: str | None) -> Groups:
        """Put several sessions in one group (or in none), in a single write."""
        with self._lock:
            data = self.load()
            if group_id is None:
                for session_id in session_ids:
                    data.assignments.pop(session_id, None)
            else:
                _find(data, group_id)
                for session_id in session_ids:
                    data.assignments[session_id] = group_id
            self.save(data)
            return data

    def unassign(self, session_id: str) -> Groups:
        with self._lock:
            data = self.load()
            if data.assignments.pop(session_id, None) is not None:
                self.save(data)
            return data


def _find(data: Groups, group_id: str) -> Group:
    for group in data.groups:
        if group.id == group_id:
            return group
    raise GroupNotFound(group_id)
