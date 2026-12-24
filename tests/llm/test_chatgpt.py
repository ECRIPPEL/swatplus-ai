"""Tests for the ChatGPT sign-in: sign-in, storage, refresh, streaming."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import httpx
import pytest

from swatplus_ai.llm.backends import chatgpt
from swatplus_ai.llm.interface import AuthError, Message, RateLimitError

_ISSUED = "client_issued_123"


def _plain_store(tmp_path: Path) -> chatgpt.SessionStore:
    return chatgpt.SessionStore(tmp_path / "app", protect=bytes, unprotect=bytes)


def _b64(data: dict[str, object]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def _id_token(nonce: str, *, client_id: str = _ISSUED) -> str:
    claims = {
        "iss": "https://auth.openai.com",
        "aud": client_id,
        "nonce": nonce,
        "exp": time.time() + 600,
        "sub": "user-1",
        "email": "someone@example.org",
    }
    return f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.signature"


def _session(**changes: object) -> chatgpt.ChatGPTSession:
    base = chatgpt.ChatGPTSession(
        client_id=_ISSUED,
        access_token="access-1",
        refresh_token="refresh-1",
        id_token="id",
        expires_at=time.time() + 3600,
        scope=chatgpt.SCOPE,
        subject="user-1",
        email=None,
        model="gpt-plan",
        saved_at=time.time(),
    )
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


class _Browser:
    """Opens nothing: answers the authorize URL by calling the redirect, as the provider would.

    With ``intruder``, a request with another ``state`` reaches the port
    first, as a web page or another program could send; its HTTP status is
    kept in ``intruder_status``.
    """

    def __init__(self, *, intruder: bool = False, **answer: str) -> None:
        self.answer = answer
        self.intruder = intruder
        self.intruder_status: int | None = None
        self.query: dict[str, str] = {}

    def __call__(self, url: str) -> None:
        self.query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        redirect = self.query["redirect_uri"]
        params = {"state": self.query["state"], **self.answer}
        target = f"{redirect}?{urllib.parse.urlencode(params)}"

        def answer() -> None:
            if self.intruder:
                forged = urllib.parse.urlencode({**params, "state": "someone-else"})
                try:
                    urllib.request.urlopen(f"{redirect}?{forged}", timeout=5).read()
                except urllib.error.HTTPError as exc:
                    self.intruder_status = exc.code
                    exc.close()
            with urllib.request.urlopen(target, timeout=5) as answered:
                answered.read()

        threading.Thread(target=answer).start()


_CATALOG = {
    # The plan's catalog: "models", each with "slug", "display_name" and "visibility".
    "models": [
        {"slug": "hidden-model", "display_name": "Hidden", "visibility": "hide"},
        {"slug": "gpt-plan", "display_name": "GPT plan", "visibility": "list"},
        {"slug": "gpt-other", "display_name": "GPT other", "visibility": "list"},
    ]
}


def _auth_service(
    browser: _Browser, *, scope: str = chatgpt.SCOPE, catalog_status: int = 200
) -> httpx.MockTransport:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.TOKEN_URL:
            form = dict(urllib.parse.parse_qsl(request.content.decode()))
            forms.append(form)
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "id_token": _id_token(browser.query["nonce"]),
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": scope,
                },
            )
        if request.url == chatgpt.MODELS_URL:
            assert request.headers["authorization"] == "Bearer access-1"
            return httpx.Response(catalog_status, json=_CATALOG)
        raise AssertionError(f"unexpected request {request.url}")

    transport = httpx.MockTransport(handler)
    transport.forms = forms  # type: ignore[attr-defined]
    return transport


def test_authorize_url_asks_for_the_plan_as_the_guide_shows() -> None:
    url = chatgpt.authorize_url(
        host_id="host-1",
        redirect_uri="http://127.0.0.1:1455/auth/callback",
        state="s",
        nonce="n",
        challenge=chatgpt.code_challenge("verifier"),
    )
    assert url.startswith(chatgpt.AUTH_URL + "?")
    assert "%20chatgpt.tokens.use.direct" in url  # spaces encoded as %20, not +
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert query["client_id"] == "dynamic_agent_client"
    assert query["agent_name_hint"] == "SWAT+ai"
    assert query["ext_agent_host_id"] == "host-1"
    assert query["resource"] == "https://api.openai.com/v1"
    assert query["code_challenge_method"] == "S256"
    digest = hashlib.sha256(b"verifier").digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def test_sign_in_keeps_the_issued_client_and_the_listed_model(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    browser = _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE)
    transport = _auth_service(browser)
    async with httpx.AsyncClient(transport=transport) as client:
        session = await chatgpt.sign_in(store, client=client, open_browser=browser, timeout=10)

    assert browser.query["redirect_uri"].startswith("http://127.0.0.1:")
    assert browser.query["redirect_uri"].endswith("/auth/callback")
    (form,) = transport.forms  # type: ignore[attr-defined]
    assert form["grant_type"] == "authorization_code"
    assert form["client_id"] == _ISSUED
    assert form["redirect_uri"] == browser.query["redirect_uri"]
    assert form["resource"] == chatgpt.RESOURCE
    assert session.client_id == _ISSUED
    assert session.model == "gpt-plan"
    assert session.email == "someone@example.org"
    assert store.load() == session


async def test_an_answer_to_another_request_is_ignored(tmp_path: Path) -> None:
    browser = _Browser(intruder=True, code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE)
    async with httpx.AsyncClient(transport=_auth_service(browser)) as client:
        session = await chatgpt.sign_in(
            _plain_store(tmp_path), client=client, open_browser=browser, timeout=10
        )
    assert browser.intruder_status == 400
    assert session.client_id == _ISSUED, "the real answer still completes the sign-in"


async def test_sign_in_needs_the_plan_scope(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    browser = _Browser(code="code-1", client_id=_ISSUED)
    transport = _auth_service(browser, scope="openid profile email offline_access")
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(AuthError, match="Plus or Pro"):
            await chatgpt.sign_in(store, client=client, open_browser=browser, timeout=10)
    assert store.load() is None


def _sse(*events: tuple[str, dict[str, object]]) -> bytes:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


async def test_stream_speaks_the_plan_route_of_the_responses_api(tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == chatgpt.RESPONSES_URL
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=_sse(
                ("response.output_text.delta", {"delta": "Hel"}),
                ("response.output_text.delta", {"delta": "lo"}),
                (
                    "response.completed",
                    {"response": {"usage": {"input_tokens": 5, "output_tokens": 2}}},
                ),
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(_plain_store(tmp_path), _session(), client=client)
        messages = [Message(role="system", content="be terse"), Message(role="user", content="hi")]
        text = "".join([d async for d in backend.stream(messages)])

    assert text == "Hello"
    assert seen["auth"] == "Bearer access-1"
    assert seen["body"] == {
        "model": "gpt-plan",
        "input": [{"role": "user", "content": "hi"}],
        "store": False,
        "stream": True,
        "instructions": "be terse",
    }


async def test_an_expired_session_is_renewed_and_saved_first(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.TOKEN_URL:
            forms.append(dict(urllib.parse.parse_qsl(request.content.decode())))
            return httpx.Response(
                200,
                json={"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 3600},
            )
        assert request.headers["authorization"] == "Bearer access-2"
        return httpx.Response(200, content=_sse(("response.completed", {"response": {}})))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(store, _session(expires_at=time.time() - 1), client=client)
        assert [d async for d in backend.stream([Message(role="user", content="hi")])] == []

    (form,) = forms
    assert form == {
        "grant_type": "refresh_token",
        "client_id": _ISSUED,
        "refresh_token": "refresh-1",
        "resource": chatgpt.RESOURCE,
    }
    kept = store.load()
    assert kept is not None
    assert (kept.access_token, kept.refresh_token) == ("access-2", "refresh-2")


async def test_a_used_up_plan_is_a_rate_limit(tmp_path: Path) -> None:
    failed = {
        "response": {
            "error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(("response.failed", failed)))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(_plain_store(tmp_path), _session(), client=client)
        with pytest.raises(RateLimitError, match="used up"):
            _ = [d async for d in backend.stream([Message(role="user", content="hi")])]


async def test_sign_out_revokes_the_refresh_token_and_forgets_the_session(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.save(_session())
    posted: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.OIDC_CONFIG_URL:
            return httpx.Response(200, json={"revocation_endpoint": "https://auth.example/revoke"})
        posted.update(urllib.parse.parse_qsl(request.content.decode()))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await chatgpt.sign_out(store, client=client) is True
    assert posted == {
        "token": "refresh-1",
        "token_type_hint": "refresh_token",
        "client_id": _ISSUED,
    }
    assert store.load() is None
    assert chatgpt.stored_backend(store) is None


def test_the_host_id_is_a_urn_uuid_made_once(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    host = store.host_id()
    assert host == store.host_id() == _plain_store(tmp_path).host_id()
    assert re.fullmatch(r"urn:uuid:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", host)


def test_a_bare_hex_host_id_is_rewritten_as_a_urn_uuid(tmp_path: Path) -> None:
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "chatgpt_host_id.txt").write_text(
        "8ac91a2d404d4fadb8b8528d3d9e0f11", encoding="utf-8"
    )
    store = _plain_store(tmp_path)
    assert store.host_id() == "urn:uuid:8ac91a2d-404d-4fad-b8b8-528d3d9e0f11"


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is a Windows service")
def test_the_session_file_is_encrypted_for_the_windows_user(tmp_path: Path) -> None:
    store = chatgpt.SessionStore(tmp_path / "app")
    session = _session()
    store.save(session)
    assert b"refresh-1" not in store.session_file.read_bytes()
    assert store.load() == session


def test_a_second_listener_never_shares_the_callback_port() -> None:
    first = chatgpt._Callback("s")
    second = chatgpt._Callback("s")
    try:
        assert first.redirect_uri != second.redirect_uri
    finally:
        first._server.server_close()
        second._server.server_close()


async def test_a_catalog_problem_keeps_the_sign_in_and_the_model_is_found_later(
    tmp_path: Path,
) -> None:
    store = _plain_store(tmp_path)
    browser = _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE)
    async with httpx.AsyncClient(transport=_auth_service(browser, catalog_status=503)) as client:
        session = await chatgpt.sign_in(store, client=client, open_browser=browser, timeout=10)
    assert session.model == ""
    assert store.load() == session, "the sign-in (and its issued client) is kept"

    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.MODELS_URL:
            return httpx.Response(200, json=_CATALOG)
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(200, content=_sse(("response.completed", {"response": {}})))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        backend = chatgpt.ChatGPTBackend(store, session, client=client)
        _ = [d async for d in backend.stream([Message(role="user", content="hi")])]
    assert asked == ["gpt-plan"], "the first listed model, by its slug"
    kept = store.load()
    assert kept is not None and kept.model == "gpt-plan"
