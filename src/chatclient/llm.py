"""Client for OpenAI-compatible providers: chat completions and model lists."""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator

import httpx

from . import __version__
from .config import SESSION_ID_PLACEHOLDER, Profile
from .store import Session

logger = logging.getLogger(__name__)

_ERROR_BODY_LIMIT = 400

# OpenCode Go asks clients to identify themselves with their own name instead
# of the HTTP library's default.
USER_AGENT = f"chatclient/{__version__}"


class UpstreamError(Exception):
    """The provider could not be reached or refused the request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def chat_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/chat/completions"


def models_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/models"


def build_headers(
    api_key: str,
    session_id: str | None = None,
    custom: dict[str, str] | None = None,
) -> dict[str, str]:
    """Headers for an upstream request.

    ``custom`` comes from the profile. A value containing ``{session_id}`` gets
    the chat's session id, which is how OpenCode Go's ``x-opencode-session``
    works; outside a chat (model lists) such a header is left out.
    """
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for name, template in (custom or {}).items():
        value = template
        if SESSION_ID_PLACEHOLDER in value:
            if not session_id:
                continue
            value = value.replace(SESSION_ID_PLACEHOLDER, session_id)
        headers[name] = value
    return headers


def build_payload(session: Session, *, stream: bool = True) -> dict[str, Any]:
    """The request body for a session: system prompt (if any) plus all messages.

    ``temperature`` is left out entirely when it is None (auto), so the provider
    applies its own default; several reasoning models reject the parameter.
    """
    messages: list[dict[str, str]] = []
    if session.system_prompt.strip():
        messages.append({"role": "system", "content": session.system_prompt})
    messages.extend({"role": message.role, "content": message.content} for message in session.messages)
    payload: dict[str, Any] = {"model": session.model, "messages": messages, "stream": stream}
    if session.temperature is not None:
        payload["temperature"] = session.temperature
    if session.reasoning_effort is not None:
        payload["reasoning_effort"] = session.reasoning_effort
    return payload


def parse_data_line(line: str) -> dict[str, Any] | None:
    """The JSON object of one SSE ``data:`` line, or None for anything else.

    Returns None for blank lines, comments, other fields, ``[DONE]`` and
    lines whose payload is not JSON.
    """
    line = line.strip()
    if not line.startswith("data:"):
        return None
    data = line[len("data:") :].strip()
    if not data or data == "[DONE]":
        return None
    try:
        parsed = json.loads(data)
    except ValueError:
        logger.debug("Ignoring non-JSON SSE data line: %r", data[:120])
        return None
    return parsed if isinstance(parsed, dict) else None


def _delta(chunk: dict[str, Any]) -> dict[str, Any]:
    """The delta object of one streaming chunk, or an empty dict."""
    choices = chunk.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return {}
    delta = choices[0].get("delta") or {}
    return delta if isinstance(delta, dict) else {}


def extract_delta(chunk: dict[str, Any]) -> str:
    """The answer text added by one streaming chunk ("" for keep-alives and usage chunks)."""
    content = _delta(chunk).get("content")
    return content if isinstance(content, str) else ""


# Field names providers use for thinking text that is not part of the answer.
REASONING_FIELDS = ("reasoning_content", "reasoning")


def extract_reasoning(chunk: dict[str, Any]) -> str:
    """The thinking text added by one streaming chunk, if the provider sends any.

    DeepSeek and OpenCode Go use ``reasoning_content``; some gateways use
    ``reasoning``. The search order matters if a provider ever sends both.
    """
    delta = _delta(chunk)
    for field in REASONING_FIELDS:
        value = delta.get(field)
        if isinstance(value, str) and value:
            return value
    return ""


def extract_finish_reason(chunk: dict[str, Any]) -> str | None:
    """The finish reason of one streaming chunk, if it carries one.

    Providers mark the end of a reply with a non-null ``finish_reason`` and/or
    a ``data: [DONE]`` line. Without either, the stream was cut short.
    """
    choices = chunk.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) and reason else None


def describe_error(status: int, body: str) -> str:
    """A one-line message for a provider error response."""
    detail = ""
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or error)
        elif isinstance(error, str):
            detail = error
        elif isinstance(parsed.get("message"), str):
            detail = parsed["message"]
    if not detail:
        detail = " ".join(body.split())
    if len(detail) > _ERROR_BODY_LIMIT:
        detail = detail[:_ERROR_BODY_LIMIT] + "…"
    return f"Provider returned HTTP {status}: {detail}" if detail else f"Provider returned HTTP {status}."


async def stream_chat(
    client: httpx.AsyncClient, profile: Profile, session: Session
) -> AsyncIterator[tuple[str, str]]:
    """Yield ("reasoning" | "content", text) pieces as the provider streams them.

    Raises UpstreamError if the provider refuses the request or the connection
    fails. Cancelling the iterator closes the upstream connection.
    """
    payload = build_payload(session)
    headers = build_headers(profile.api_key, session.id, profile.headers)
    try:
        async with client.stream(
            "POST",
            chat_url(profile.base_url),
            json=payload,
            headers=headers,
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "replace")
                raise UpstreamError(describe_error(response.status_code, body), response.status_code)

            content_type = response.headers.get("content-type", "")
            if "text/event-stream" not in content_type:
                # The provider ignored stream=true and answered with one JSON body.
                content, reasoning = _whole_reply(await response.aread())
                if reasoning:
                    yield "reasoning", reasoning
                if content:
                    yield "content", content
                return

            finished = False
            produced = False
            async for line in response.aiter_lines():
                if line.strip() == "data: [DONE]":
                    finished = True
                    break
                chunk = parse_data_line(line)
                if chunk is None:
                    continue
                if chunk.get("error") and not chunk.get("choices"):
                    raise UpstreamError(f"Provider error: {chunk['error']}")
                if extract_finish_reason(chunk):
                    finished = True
                reasoning = extract_reasoning(chunk)
                if reasoning:
                    produced = True
                    yield "reasoning", reasoning
                text = extract_delta(chunk)
                if text:
                    produced = True
                    yield "content", text
            if produced and not finished:
                # A closed socket looks like a normal end of stream, so the
                # missing finish marker is the only sign the reply was cut.
                raise UpstreamError("The provider closed the stream before the reply finished.")
    except httpx.HTTPError as exc:
        raise UpstreamError(describe_connection_error(profile.base_url, exc)) from exc


def describe_connection_error(base_url: str, exc: Exception) -> str:
    """A readable message for a request that never reached the provider."""
    text = str(exc)
    lowered = text.lower()
    if "getaddrinfo" in lowered or "name or service not known" in lowered or "nodename nor servname" in lowered:
        return (
            f"Could not reach {base_url}: the host name could not be resolved. "
            "Check your network or DNS, then try again."
        )
    if "timed out" in lowered or "timeout" in lowered:
        return f"Could not reach {base_url}: the connection timed out."
    if "connection refused" in lowered or "connect" in lowered:
        return f"Could not reach {base_url}: the connection was refused."
    return f"Could not reach {base_url}: {text}"


def _whole_reply(body: bytes) -> tuple[str, str]:
    """The (content, reasoning) of a provider that answered with one JSON body."""
    try:
        parsed = json.loads(body)
    except ValueError:
        raise UpstreamError("The provider returned neither an event stream nor JSON.") from None
    choices = parsed.get("choices") if isinstance(parsed, dict) else None
    if not choices:
        raise UpstreamError("The provider returned no choices.")
    message = choices[0].get("message") or {}
    content = message.get("content")
    reasoning = ""
    for field in REASONING_FIELDS:
        value = message.get(field)
        if isinstance(value, str) and value:
            reasoning = value
            break
    return (content if isinstance(content, str) else ""), reasoning


def extract_reasoning_efforts(item: dict[str, Any]) -> list[str] | None:
    """The thinking levels one model reports, or None when it says nothing.

    OpenCode's model list (and models.dev data in general) puts them in
    ``capabilities.reasoning.effort``. An empty list means the model supports
    reasoning but no levels, or no reasoning at all; None means "unknown", and
    the UI then offers every level.
    """
    capabilities = item.get("capabilities")
    if not isinstance(capabilities, dict):
        return None
    reasoning = capabilities.get("reasoning")
    if not isinstance(reasoning, dict):
        return None
    efforts = reasoning.get("effort")
    if isinstance(efforts, list):
        return [effort for effort in efforts if isinstance(effort, str) and effort]
    if reasoning.get("supported") is False:
        return []
    return None


async def list_models(client: httpx.AsyncClient, profile: Profile) -> list[dict[str, Any]]:
    """Models from the provider's ``/models`` endpoint, sorted by id.

    Each entry is ``{"id": ..., "reasoning_efforts": [...] | None}``.
    """
    try:
        response = await client.get(
            models_url(profile.base_url), headers=build_headers(profile.api_key, None, profile.headers)
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(describe_connection_error(profile.base_url, exc)) from exc
    if response.status_code >= 400:
        raise UpstreamError(describe_error(response.status_code, response.text), response.status_code)
    try:
        parsed = response.json()
    except ValueError:
        raise UpstreamError("The provider's /models response is not JSON.") from None
    items = parsed.get("data") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        raise UpstreamError("The provider's /models response has no model list.")
    models: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id or model_id in models:
            continue
        models[model_id] = {"id": model_id, "reasoning_efforts": extract_reasoning_efforts(item)}
    return [models[model_id] for model_id in sorted(models)]
