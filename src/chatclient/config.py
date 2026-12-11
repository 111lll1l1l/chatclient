"""Provider profiles and API keys, stored in ``data/config.json``.

A profile is a saved connection to a provider: name, base URL, API key, default
model and optional extra request headers. The key is stored in plain text on the
local machine and is never sent to the browser; API responses expose ``has_key``
instead. Custom headers are ordinary settings and are sent to the browser so
they can be edited, so they must not hold secrets.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from .storage import atomic_write_json, now_iso, read_json

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9]+")
# RFC 7230 token characters.
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# Replaced with the chat's session id when a request is sent.
SESSION_ID_PLACEHOLDER = "{session_id}"


class ProfileNotFound(KeyError):
    """No profile with the given id exists."""


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.lower()).strip("-")
    return slug or "profile"


def normalise_base_url(value: str) -> str:
    """Trim whitespace and the trailing slash; reject anything that is not HTTP(S)."""
    value = value.strip().rstrip("/")
    if not re.match(r"^https?://\S+$", value):
        raise ValueError("Base URL must start with http:// or https://")
    return value


class Profile(BaseModel):
    id: str
    name: str
    base_url: str
    api_key: str = ""
    default_model: str = ""
    # Extra headers sent with every request for this profile. A header value
    # may contain {session_id}, replaced with the chat's session id (OpenCode
    # Go wants it in x-opencode-session).
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return normalise_base_url(value)

    @field_validator("headers")
    @classmethod
    def _check_headers(cls, value: dict[str, str]) -> dict[str, str]:
        clean: dict[str, str] = {}
        for raw_name, raw_value in value.items():
            name = str(raw_name).strip()
            if not name:
                continue
            if not _HEADER_NAME_RE.match(name):
                raise ValueError(f"Invalid header name: {raw_name!r}")
            text = str(raw_value).strip()
            if "\r" in text or "\n" in text:
                raise ValueError(f"Header {name!r} must be a single line")
            clean[name] = text
        return clean

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_session_flag(cls, data: object) -> object:
        """Profiles saved before custom headers used an ``opencode_session`` flag."""
        if isinstance(data, dict) and "opencode_session" in data:
            data = dict(data)
            if data.pop("opencode_session"):
                headers = dict(data.get("headers") or {})
                headers.setdefault("x-opencode-session", SESSION_ID_PLACEHOLDER)
                data["headers"] = headers
        return data


class ProfileView(BaseModel):
    """A profile as the browser sees it: no API key."""

    id: str
    name: str
    base_url: str
    default_model: str
    has_key: bool
    headers: dict[str, str]


def profile_view(profile: Profile) -> ProfileView:
    return ProfileView(
        id=profile.id,
        name=profile.name,
        base_url=profile.base_url,
        default_model=profile.default_model,
        has_key=bool(profile.api_key),
        headers=profile.headers,
    )


class Config(BaseModel):
    active_profile_id: str | None = None
    profiles: list[Profile] = Field(default_factory=list)


class ConfigStore:
    """Reads and writes the config file. Every call re-reads the file so that
    hand edits show up on the next request."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def load(self) -> Config:
        with self._lock:
            if not self.path.exists():
                return Config()
            try:
                return Config.model_validate(read_json(self.path))
            except ValueError as exc:
                # Keep the unreadable file for inspection instead of failing
                # every request; the user can restore it by hand.
                backup = self.path.with_name(f"{self.path.name}.corrupt-{now_iso().replace(':', '')}")
                shutil.move(str(self.path), str(backup))
                logger.warning("Config file %s is unreadable (%s); moved to %s", self.path, exc, backup)
                return Config()

    def save(self, config: Config) -> None:
        with self._lock:
            atomic_write_json(self.path, config.model_dump(mode="json"), private=True)

    def get(self, profile_id: str) -> Profile:
        for profile in self.load().profiles:
            if profile.id == profile_id:
                return profile
        raise ProfileNotFound(profile_id)

    def create(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str = "",
        default_model: str = "",
        headers: dict[str, str] | None = None,
    ) -> Config:
        with self._lock:
            config = self.load()
            taken = {profile.id for profile in config.profiles}
            base = slugify(name)
            profile_id, n = base, 2
            while profile_id in taken:
                profile_id = f"{base}-{n}"
                n += 1
            config.profiles.append(
                Profile(
                    id=profile_id,
                    name=name.strip(),
                    base_url=base_url,
                    api_key=api_key,
                    default_model=default_model.strip(),
                    headers=dict(headers or {}),
                )
            )
            if config.active_profile_id is None:
                config.active_profile_id = profile_id
            self.save(config)
            return config

    def update(
        self,
        profile_id: str,
        *,
        name: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        default_model: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Config:
        """Update a profile.

        ``api_key=None`` keeps the stored key; ``""`` clears it. The same holds
        for ``headers``: None keeps them, ``{}`` clears them.
        """
        with self._lock:
            config = self.load()
            profile = _find(config, profile_id)
            if name is not None:
                profile.name = name.strip()
            if base_url is not None:
                profile.base_url = normalise_base_url(base_url)
            if api_key is not None:
                profile.api_key = api_key
            if default_model is not None:
                profile.default_model = default_model.strip()
            if headers is not None:
                profile.headers = Profile(
                    id=profile.id, name=profile.name, base_url=profile.base_url, headers=headers
                ).headers
            self.save(config)
            return config

    def delete(self, profile_id: str) -> Config:
        with self._lock:
            config = self.load()
            profile = _find(config, profile_id)
            config.profiles.remove(profile)
            if config.active_profile_id == profile_id:
                config.active_profile_id = config.profiles[0].id if config.profiles else None
            self.save(config)
            return config

    def activate(self, profile_id: str) -> Config:
        with self._lock:
            config = self.load()
            _find(config, profile_id)
            config.active_profile_id = profile_id
            self.save(config)
            return config


def _find(config: Config, profile_id: str) -> Profile:
    for profile in config.profiles:
        if profile.id == profile_id:
            return profile
    raise ProfileNotFound(profile_id)
