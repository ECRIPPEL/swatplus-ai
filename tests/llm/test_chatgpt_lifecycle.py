"""The ChatGPT sign-in over time, as OpenAI's guide for open-source clients asks.

(https://developers.openai.com/siwc/token-sharing-open-source, "Registration
and sign-in" and "Accounts and sessions"): the account's registration (its
issued client id and identity) is kept apart from the tokens and survives a
sign-out; signing in again to the same account reuses it; a callback for
another client or an ID token for another account is refused; sign-out
tries the revocation again on a network failure or a 5xx and clears the
tokens either way; a sign-in can be cancelled; and two processes do not
renew the same rotating refresh token at once. Every OpenAI answer is
simulated.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import urllib.parse
from pathlib import Path

import httpx
import pytest

from swatplus_ai.llm.backends import chatgpt
from swatplus_ai.llm.interface import AuthError, Message
from tests.llm.test_chatgpt import _ISSUED, _b64, _Browser, _plain_store, _session, _sse


def _id_token(nonce: str, *, client_id: str = _ISSUED, sub: str = "user-1") -> str:
    claims = {
        "iss": "https://auth.openai.com",
        "aud": client_id,
        "nonce": nonce,
        "exp": time.time() + 600,
        "sub": sub,
        "email": "someone@example.org",
    }
    return f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.signature"


def _service(
    browser: _Browser, *, sub: str = "user-1", client_id: str = _ISSUED
) -> httpx.MockTransport:
    forms: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.TOKEN_URL:
            forms.append(dict(urllib.parse.parse_qsl(request.content.decode())))
            return httpx.Response(
                200,
                json={
                    "access_token": "access-1",
                    "refresh_token": "refresh-1",
                    "id_token": _id_token(browser.query["nonce"], client_id=client_id, sub=sub),
                    "expires_in": 3600,
                    "scope": chatgpt.SCOPE,
                },
            )
        if request.url == chatgpt.MODELS_URL:
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-plan", "visibility": "list"}]}
            )
        raise AssertionError(f"unexpected request {request.url}")

    transport = httpx.MockTransport(handler)
    transport.forms = forms  # type: ignore[attr-defined]
    return transport


async def _sign_in(
    store: chatgpt.SessionStore, browser: _Browser, **kwargs: object
) -> chatgpt.ChatGPTSession:
    sub = str(kwargs.pop("sub", "user-1"))
    async with httpx.AsyncClient(transport=_service(browser, sub=sub)) as client:
        return await chatgpt.sign_in(
            store, client=client, open_browser=browser, timeout=10, **kwargs
        )  # type: ignore[arg-type]


def _revocation(*answers: int | type[Exception]) -> tuple[httpx.MockTransport, list[int]]:
    """A revocation endpoint answering ``answers`` in turn (an exception class: a network failure)."""
    calls: list[int] = []
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.OIDC_CONFIG_URL:
            return httpx.Response(200, json={"revocation_endpoint": "https://auth.example/revoke"})
        calls.append(1)
        answer = queue.pop(0)
        if isinstance(answer, type):
            raise httpx.ConnectError("no network", request=request)
        return httpx.Response(answer)

    return httpx.MockTransport(handler), calls


async def _no_pause(_seconds: float) -> None:
    return None


async def test_signing_in_again_reuses_the_registered_client(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    first = _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE)
    await _sign_in(store, first)
    assert first.query["client_id"] == "dynamic_agent_client"

    transport, _ = _revocation(200)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await chatgpt.sign_out(store, client=client, pause=_no_pause) is True
    assert store.load() is None
    (account,) = store.accounts()
    assert (account.client_id, account.subject) == (_ISSUED, "user-1")

    # The reauthorization's callback may omit the client id.
    again = _Browser(code="code-2", scope=chatgpt.SCOPE)
    session = await _sign_in(store, again)
    assert again.query["client_id"] == _ISSUED
    assert "agent_name_hint" not in again.query
    assert again.query["ext_agent_host_id"] == first.query["ext_agent_host_id"]
    assert again.query["login_hint"] == "someone@example.org"
    assert "id_token_hint" not in again.query  # left out after a sign-out
    assert session.client_id == _ISSUED
    assert len(store.accounts()) == 1


async def test_a_callback_for_another_client_is_refused(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    await _sign_in(store, _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE))
    kept = store.load()
    with pytest.raises(AuthError, match="another registration"):
        await _sign_in(
            store, _Browser(code="code-2", client_id="client_other", scope=chatgpt.SCOPE)
        )
    assert store.load() == kept, "the account's credentials are not replaced"


async def test_another_account_is_refused_on_reauthorization(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    await _sign_in(store, _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE))
    kept = store.load()
    with pytest.raises(AuthError, match="another ChatGPT account"):
        await _sign_in(store, _Browser(code="code-2", scope=chatgpt.SCOPE), sub="user-2")
    assert store.load() == kept
    assert [a.subject for a in store.accounts()] == ["user-1"]


async def test_another_account_registers_as_new_when_asked(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    await _sign_in(store, _Browser(code="code-1", client_id=_ISSUED, scope=chatgpt.SCOPE))
    browser = _Browser(code="code-2", client_id=_ISSUED, scope=chatgpt.SCOPE)
    await _sign_in(store, browser, new_account=True)
    assert browser.query["client_id"] == "dynamic_agent_client"
    assert browser.query["agent_name_hint"] == "SWAT+ai"


async def test_a_session_saved_before_the_accounts_keeps_its_client(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.save(_session())  # as an earlier version saved it: no accounts file
    assert not store.accounts_file.exists()
    transport, _ = _revocation(200)
    async with httpx.AsyncClient(transport=transport) as client:
        await chatgpt.sign_out(store, client=client, pause=_no_pause)
    assert [a.client_id for a in store.accounts()] == [_ISSUED]


async def test_sign_out_tries_again_on_a_network_failure_or_a_5xx(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.save(_session())
    transport, calls = _revocation(httpx.ConnectError, 503, 200)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await chatgpt.sign_out(store, client=client, pause=_no_pause) is True
    assert len(calls) == 3
    assert store.load() is None


async def test_an_unconfirmed_sign_out_still_clears_the_tokens(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.save(_session())
    transport, calls = _revocation(503, 503, 503)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await chatgpt.sign_out(store, client=client, pause=_no_pause) is False
    assert len(calls) == 3
    assert store.load() is None
    assert store.accounts(), "the account is kept for the next sign-in"


async def test_a_refused_revocation_is_not_tried_again(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.save(_session())
    transport, calls = _revocation(400)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await chatgpt.sign_out(store, client=client, pause=_no_pause) is False
    assert len(calls) == 1
    assert store.load() is None


async def test_a_sign_in_can_be_cancelled_while_it_waits(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    cancel = threading.Event()
    opened: list[str] = []

    async def cancel_soon() -> None:
        await asyncio.sleep(0.3)
        cancel.set()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as client:
        started = time.monotonic()
        with pytest.raises(chatgpt.SignInCancelled):
            await asyncio.gather(
                chatgpt.sign_in(
                    store, client=client, open_browser=opened.append, timeout=30, cancel=cancel
                ),
                cancel_soon(),
            )
    assert time.monotonic() - started < 5
    assert opened and store.load() is None


async def test_two_processes_do_not_renew_the_same_refresh_token(tmp_path: Path) -> None:
    folder = tmp_path / "app"
    expired = _session(expires_at=time.time() - 1)
    _plain_store(tmp_path).save(expired)
    renewals: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url == chatgpt.TOKEN_URL:
            form = dict(urllib.parse.parse_qsl(request.content.decode()))
            renewals.append(form["refresh_token"])
            return httpx.Response(
                200,
                json={"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 3600},
            )
        assert request.headers["authorization"] == "Bearer access-2"
        return httpx.Response(200, content=_sse(("response.completed", {"response": {}})))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Two windows (two processes), each with the session it read at start.
        one = chatgpt.ChatGPTBackend(
            chatgpt.SessionStore(folder, protect=bytes, unprotect=bytes), expired, client=client
        )
        two = chatgpt.ChatGPTBackend(
            chatgpt.SessionStore(folder, protect=bytes, unprotect=bytes), expired, client=client
        )
        _ = [d async for d in one.stream([Message(role="user", content="hi")])]
        _ = [d async for d in two.stream([Message(role="user", content="hi")])]
    assert renewals == ["refresh-1"], "the second takes the session the first renewed"
    kept = chatgpt.SessionStore(folder, protect=bytes, unprotect=bytes).load()
    assert kept is not None and kept.refresh_token == "refresh-2"


def test_the_accounts_file_holds_no_token(tmp_path: Path) -> None:
    store = _plain_store(tmp_path)
    store.remember(
        chatgpt.ChatGPTAccount(client_id=_ISSUED, subject="user-1", email=None, registered_at=1.0)
    )
    raw = json.loads(store.accounts_file.read_bytes())
    assert raw == [dataclasses.asdict(store.accounts()[0])]
    assert "token" not in store.accounts_file.read_text(encoding="utf-8")


async def test_a_sign_in_service_error_does_not_repeat_its_body() -> None:
    body = '{"error": "invalid_grant", "error_description": "refresh token expired", "refresh_token": "leaked-123"}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=body, headers={"content-type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(AuthError) as caught:
            await chatgpt.refresh(_plain_store(Path(".")), _session(), client=client)
    message = str(caught.value)
    assert "invalid_grant" in message and "refresh token expired" in message
    assert "leaked-123" not in message
