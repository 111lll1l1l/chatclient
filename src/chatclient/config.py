"""Provider profiles and API keys, stored in ``data/config.json``.

A profile is a saved connection to a provider: name, base URL, API key and
default model. The key is stored in plain text on the local machine and is
never sent to the browser; API responses expose ``has_key`` instead.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from .storage import atomic_write_json, now_iso, read_json

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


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
    # OpenCode Go rejects chat requests without a stable session id: when this
    # is on, every chat request carries ``x-opencode-session: <session id>``.
    opencode_session: bool = False

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return normalise_base_url(value)


class ProfileView(BaseModel):
    """A profile as the browser sees it: no API key."""

    id: str
    name: str
    base_url: str
    default_model: str
    has_key: bool
    opencode_session: bool


def profile_view(profile: Profile) -> ProfileView:
    return ProfileView(
        id=profile.id,
        name=profile.name,
        base_url=profile.base_url,
        default_model=profile.default_model,
        has_key=bool(profile.api_key),
        opencode_session=profile.opencode_session,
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
        opencode_session: bool = False,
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
                    opencode_session=opencode_session,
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
        opencode_session: bool | None = None,
    ) -> Config:
        """Update a profile. ``api_key=None`` keeps the stored key; ``""`` clears it."""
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
            if opencode_session is not None:
                profile.opencode_session = opencode_session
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
