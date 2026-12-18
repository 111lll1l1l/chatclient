"""Sessions: one JSON file per conversation, owned by the server."""

from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from .storage import atomic_write_json, now_iso, read_json

DEFAULT_TITLE = "New chat"
TITLE_LENGTH = 40
MAX_TITLE_LENGTH = 200

# Session ids are uuid4 hex strings. Anything else is rejected before it can
# be turned into a file name.
_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# How hard the model should think, sent upstream as ``reasoning_effort``.
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]

# Sessions saved before "none" was known used "off" for the same thing.
_LEGACY_EFFORT = {"off": "none"}


class SessionNotFound(LookupError):
    """No session file exists for the given id."""


class InvalidSessionId(ValueError):
    """The id cannot name a session file."""


class CorruptSession(ValueError):
    """The session file exists but cannot be parsed."""


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    created_at: str
    # Set on assistant messages: the model that produced this reply.
    model: str | None = None
    # Set on assistant messages: the thinking text some providers stream
    # alongside the answer (DeepSeek's reasoning_content and friends).
    reasoning: str | None = None


class Session(BaseModel):
    id: str
    title: str = DEFAULT_TITLE
    created_at: str
    updated_at: str
    profile_id: str | None = None
    # The model used for the next reply.
    model: str = ""
    system_prompt: str = ""
    # None means "auto": the provider's own default, sent as no temperature at all.
    temperature: float | None = None
    # How hard the model should think, when the provider supports it. None
    # means the provider's own default: nothing is sent.
    reasoning_effort: ReasoningEffort | None = None
    messages: list[Message] = Field(default_factory=list)

    @field_validator("reasoning_effort", mode="before")
    @classmethod
    def _accept_legacy_effort(cls, value: object) -> object:
        if isinstance(value, str):
            return _LEGACY_EFFORT.get(value, value)
        return value


class SessionSummary(BaseModel):
    id: str
    title: str
    created_at: str
    updated_at: str
    profile_id: str | None = None
    model: str = ""
    message_count: int = 0


def make_title(content: str) -> str:
    """A short single-line title for a session, from its first user message."""
    text = " ".join(content.split())
    if not text:
        return DEFAULT_TITLE
    if len(text) > TITLE_LENGTH:
        return text[: TITLE_LENGTH - 1].rstrip() + "…"
    return text


def make_snippet(text: str, needle: str, width: int = 90) -> str:
    """A one-line fragment of ``text`` around the first match of ``needle``."""
    flat = " ".join(text.split())
    index = flat.lower().find(needle.lower())
    if index == -1:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, index - width // 3)
    end = min(len(flat), start + width)
    start = max(0, end - width)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _sort_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


class SessionStore:
    """CRUD over ``<directory>/<id>.json``.

    Every mutation re-reads the file, applies the change and writes it back
    atomically, all under a per-session lock. Reads are not locked.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _path(self, session_id: str) -> Path:
        if not isinstance(session_id, str) or not _ID_RE.match(session_id):
            raise InvalidSessionId(session_id)
        return self.directory / f"{session_id}.json"

    def _lock(self, session_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(session_id)
            if lock is None:
                lock = self._locks[session_id] = threading.Lock()
            return lock

    def _read(self, path: Path, session_id: str) -> Session:
        try:
            data = read_json(path)
        except FileNotFoundError:
            raise SessionNotFound(session_id) from None
        except ValueError as exc:
            raise CorruptSession(f"{path.name}: {exc}") from exc
        try:
            return Session.model_validate(data)
        except ValueError as exc:
            raise CorruptSession(f"{path.name}: {exc}") from exc

    def _write(self, session: Session) -> None:
        atomic_write_json(self._path(session.id), session.model_dump(mode="json"))

    def create(
        self,
        *,
        profile_id: str | None = None,
        model: str = "",
        system_prompt: str = "",
        temperature: float | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> Session:
        timestamp = now_iso()
        session = Session(
            id=uuid.uuid4().hex,
            created_at=timestamp,
            updated_at=timestamp,
            profile_id=profile_id,
            model=model,
            system_prompt=system_prompt,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        with self._lock(session.id):
            self._write(session)
        return session

    def get(self, session_id: str) -> Session:
        return self._read(self._path(session_id), session_id)

    def list(self) -> tuple[list[SessionSummary], list[str]]:
        """All sessions, newest first, plus a warning for each unreadable file."""
        summaries: list[SessionSummary] = []
        warnings: list[str] = []
        if self.directory.exists():
            for path in sorted(self.directory.glob("*.json")):
                try:
                    session = self._read(path, path.stem)
                except SessionNotFound:
                    continue  # deleted between listing and reading
                except CorruptSession as exc:
                    warnings.append(str(exc))
                    continue
                summaries.append(
                    SessionSummary(
                        id=session.id,
                        title=session.title,
                        created_at=session.created_at,
                        updated_at=session.updated_at,
                        profile_id=session.profile_id,
                        model=session.model,
                        message_count=len(session.messages),
                    )
                )
        summaries.sort(key=lambda summary: _sort_time(summary.updated_at), reverse=True)
        return summaries, warnings

    def search(
        self, query: str, *, limit: int = 50, matches_per_session: int = 3
    ) -> list[dict[str, Any]]:
        """Sessions whose title or messages contain ``query`` (case-insensitive).

        Newest first, with a snippet for each matching message and a flag for a
        title match. Unreadable files are skipped, like in :meth:`list`.
        """
        needle = query.strip()
        if not needle:
            return []
        hits: list[dict[str, Any]] = []
        if not self.directory.exists():
            return []
        for path in sorted(self.directory.glob("*.json")):
            try:
                session = self._read(path, path.stem)
            except (SessionNotFound, CorruptSession):
                continue
            title_match = needle.lower() in session.title.lower()
            matches: list[dict[str, str]] = []
            for message in session.messages:
                if needle.lower() in message.content.lower():
                    matches.append({
                        "role": message.role,
                        "snippet": make_snippet(message.content, needle),
                    })
                    if len(matches) >= matches_per_session:
                        break
            if title_match or matches:
                hits.append({
                    "id": session.id,
                    "title": session.title,
                    "updated_at": session.updated_at,
                    "title_match": title_match,
                    "matches": matches,
                })
        hits.sort(key=lambda hit: _sort_time(hit["updated_at"]), reverse=True)
        return hits[:limit]

    def update(self, session_id: str, **fields: Any) -> Session:
        """Change session settings. Unknown or protected fields are refused."""
        path = self._path(session_id)
        with self._lock(session_id):
            current = self._read(path, session_id)
            data = current.model_dump()
            for key in fields:
                if key not in {"title", "profile_id", "model", "system_prompt", "temperature", "reasoning_effort"}:
                    raise ValueError(f"Cannot update field {key!r}")
            # A field sent back with the value it already has is not a change:
            # it must not touch the file or move the session in the list.
            changed = {key: value for key, value in fields.items() if data.get(key) != value}
            if not changed:
                return current
            data.update(changed)
            # Renaming is not a conversation event: it must not reorder the
            # session list.
            if set(changed) - {"title"}:
                data["updated_at"] = now_iso()
            session = Session.model_validate(data)
            self._write(session)
            return session

    def append_message(self, session_id: str, message: Message) -> Session:
        path = self._path(session_id)
        with self._lock(session_id):
            session = self._read(path, session_id)
            session.messages.append(message)
            session.updated_at = now_iso()
            self._write(session)
            return session

    def duplicate(self, session_id: str, *, title: str | None = None) -> Session:
        """A new session with the same settings, messages, title and times.

        Only the id is new; the copy looks exactly like the original in the
        list, and the original is untouched.
        """
        with self._lock(session_id):
            source = self._read(self._path(session_id), session_id)
        copy = Session(
            id=uuid.uuid4().hex,
            title=(title or source.title)[:MAX_TITLE_LENGTH],
            created_at=source.created_at,
            updated_at=source.updated_at,
            profile_id=source.profile_id,
            model=source.model,
            system_prompt=source.system_prompt,
            temperature=source.temperature,
            reasoning_effort=source.reasoning_effort,
            messages=[message.model_copy() for message in source.messages],
        )
        with self._lock(copy.id):
            self._write(copy)
        return copy

    def branch(self, session_id: str, up_to: int) -> Session:
        """A new session with the same settings and messages through ``up_to``.

        ``up_to`` is a 0-based message index, inclusive. The copy keeps the
        source's title, settings and ``created_at``, and its ``updated_at`` is
        the time of the last copied message; each copied message keeps its own
        timestamp. The source is untouched.
        """
        with self._lock(session_id):
            source = self._read(self._path(session_id), session_id)
        if not 0 <= up_to < len(source.messages):
            raise ValueError("Message index out of range.")
        copy = Session(
            id=uuid.uuid4().hex,
            title=source.title,
            created_at=source.created_at,
            updated_at=source.messages[up_to].created_at,
            profile_id=source.profile_id,
            model=source.model,
            system_prompt=source.system_prompt,
            temperature=source.temperature,
            reasoning_effort=source.reasoning_effort,
            messages=[message.model_copy() for message in source.messages[: up_to + 1]],
        )
        with self._lock(copy.id):
            self._write(copy)
        return copy

    def delete(self, session_id: str) -> None:
        path = self._path(session_id)
        with self._lock(session_id):
            try:
                path.unlink()
            except FileNotFoundError:
                raise SessionNotFound(session_id) from None
        with self._guard:
            self._locks.pop(session_id, None)
