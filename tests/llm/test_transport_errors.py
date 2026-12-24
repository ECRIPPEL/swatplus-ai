"""Transport-level failures surface as :class:`LLMError`, never raw httpx errors.

The :class:`~swatplus_ai.llm.interface.LLMBackend` contract promises
``LLMError`` (or a subclass) for every failure, so callers can catch one
type. These tests drive both API-key backends through ``httpx.MockTransport``
with connect errors, timeouts, mid-stream read errors and undecodable
bodies, and pin that the mapped error names the provider and endpoint and
keeps the original exception as ``__cause__``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from swatplus_ai.llm.backends.api_key import AnthropicBackend, OpenAIBackend
from swatplus_ai.llm.interface import AuthError, LLMError, Message, RateLimitError

_MESSAGES = [Message(role="user", content="hi")]

Handler = Callable[[httpx.Request], httpx.Response]
BackendFactory = Callable[[httpx.AsyncClient], AnthropicBackend | OpenAIBackend]

_BACKENDS: list[tuple[str, BackendFactory, str]] = [
    (
        "anthropic",
        lambda client: AnthropicBackend(api_key="sk-test", client=client),
        AnthropicBackend.API_URL,
    ),
    (
        "openai",
        lambda client: OpenAIBackend(api_key="sk-test", client=client),
        OpenAIBackend.API_URL,
    ),
]


async def _complete(factory: BackendFactory, handler: Handler) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await factory(client).complete(_MESSAGES)
    finally:
        await client.aclose()


async def _drain_stream(factory: BackendFactory, handler: Handler) -> list[str]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    chunks: list[str] = []
    try:
        async for chunk in factory(client).stream(_MESSAGES):
            chunks.append(chunk)
    finally:
        await client.aclose()
    return chunks


def _connect_refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def _read_timeout(request: httpx.Request) -> httpx.Response:
    # httpx raises timeouts with an empty message in practice.
    raise httpx.ReadTimeout("", request=request)


def _not_json(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"<html>502 Bad Gateway</html>")


def _assert_names_target(exc: LLMError, provider: str, url: str) -> None:
    message = str(exc)
    assert message, "mapped LLMError must carry a message"
    assert provider in message
    assert url in message


@pytest.mark.parametrize(("provider", "factory", "url"), _BACKENDS)
async def test_complete_maps_connect_error(
    provider: str, factory: BackendFactory, url: str
) -> None:
    with pytest.raises(LLMError) as excinfo:
        await _complete(factory, _connect_refused)
    assert type(excinfo.value) is LLMError
    _assert_names_target(excinfo.value, provider, url)
    assert "ConnectError" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)


@pytest.mark.parametrize(("provider", "factory", "url"), _BACKENDS)
async def test_complete_maps_empty_message_timeout(
    provider: str, factory: BackendFactory, url: str
) -> None:
    with pytest.raises(LLMError) as excinfo:
        await _complete(factory, _read_timeout)
    _assert_names_target(excinfo.value, provider, url)
    assert "ReadTimeout" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, httpx.ReadTimeout)


@pytest.mark.parametrize(("provider", "factory", "url"), _BACKENDS)
async def test_complete_maps_non_json_body(
    provider: str, factory: BackendFactory, url: str
) -> None:
    with pytest.raises(LLMError) as excinfo:
        await _complete(factory, _not_json)
    _assert_names_target(excinfo.value, provider, url)
    assert "not valid JSON" in str(excinfo.value)
    assert "502 Bad Gateway" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, ValueError)


@pytest.mark.parametrize(("provider", "factory", "url"), _BACKENDS)
async def test_stream_maps_connect_error(provider: str, factory: BackendFactory, url: str) -> None:
    with pytest.raises(LLMError) as excinfo:
        await _drain_stream(factory, _connect_refused)
    _assert_names_target(excinfo.value, provider, url)
    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)


class _BreaksMidStream(httpx.AsyncByteStream):
    """Response body that delivers ``chunks`` and then fails like a dropped connection."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        raise httpx.ReadError("connection reset by peer")

    async def aclose(self) -> None:
        return None


async def test_stream_maps_mid_stream_read_error_after_partial_text() -> None:
    first = b'data: {"type": "response.output_text.delta", "delta": "par"}\n\n'

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_BreaksMidStream([first]),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    chunks: list[str] = []
    try:
        backend = OpenAIBackend(api_key="sk-test", client=client)
        with pytest.raises(LLMError) as excinfo:
            async for chunk in backend.stream(_MESSAGES):
                chunks.append(chunk)
    finally:
        await client.aclose()
    # Text that arrived before the failure was still delivered.
    assert chunks == ["par"]
    _assert_names_target(excinfo.value, "openai", OpenAIBackend.API_URL)
    assert isinstance(excinfo.value.__cause__, httpx.ReadError)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, AuthError), (403, AuthError), (429, RateLimitError), (500, LLMError)],
)
async def test_http_status_mapping_is_unchanged(status: int, expected: type[LLMError]) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": "nope"}})

    with pytest.raises(expected):
        await _complete(_BACKENDS[0][1], handler)


@pytest.mark.parametrize("backend_cls", [AnthropicBackend, OpenAIBackend])
def test_empty_key_is_rejected_before_an_http_client_exists(
    backend_cls: type[AnthropicBackend | OpenAIBackend], monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Any] = []

    class _RecordingClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created.append((args, kwargs))

    monkeypatch.setattr(httpx, "AsyncClient", _RecordingClient)
    with pytest.raises(LLMError, match="non-empty api_key"):
        backend_cls(api_key="")
    # No client was built, so nothing is left unclosed.
    assert created == []
