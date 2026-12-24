"""ChatGPT plan usage through OpenAI's Sign in with ChatGPT.

An open-source client registers itself on the first sign-in (the
``dynamic_agent_client`` client id), then answers through the Responses API
on the user's ChatGPT Plus or Pro plan instead of an API key. The flow and
its rules follow OpenAI's guide for open-source clients
(https://developers.openai.com/siwc/token-sharing-open-source):

* sign-in: Authorization Code with PKCE, ``state`` and ``nonce``, and a
  loopback redirect on 127.0.0.1 that listens before the browser opens;
* the client id issued on the callback is the one kept (never
  ``dynamic_agent_client``), and the granted scopes must include the plan
  scope before any request;
* the account's registration (its issued client id and the ID token's
  ``sub``) is kept apart from the tokens and outlives a sign-out: signing in
  again to the same account reauthorizes that client (its id, the host id,
  the email as ``login_hint``, no ``agent_name_hint``), refuses a callback
  for another client and an ID token for another account, and only "Use
  another ChatGPT account" registers a new client;
* tokens: a one-hour access token and a rotating 30-day refresh token,
  refreshed near expiry and saved together, one process at a time (a lock
  file beside the session; a process that finds the session renewed by
  another takes it instead of renewing it again);
* sign-out: the refresh token is revoked, tried again with a growing pause
  on a network failure or a 5xx answer, and the tokens are cleared whether
  OpenAI confirmed it or not (the caller tells the user when it did not);
* requests: ``POST /v1/responses`` with ``store: false`` and
  ``stream: true``, no ``temperature`` or ``max_output_tokens``, and the
  system text as ``instructions`` (system-role items are refused);
* tools: function tools in the top-level ``tools`` field, the calls back
  as ``function_call`` items; with ``store: false`` every request sends the
  whole history again, the calls and their ``function_call_output`` items
  included (checked on the plan route on 2026-11-24).

The session (tokens and the model picked for the account) is one file in
the app's folder under the user's local app data, encrypted for the
Windows user with DPAPI: the tokens are longer than a Windows credential
can hold, so the credential store that keeps the API keys cannot take them.
The accounts file (client ids and identities, no token) is kept the same
way. Elsewhere (the CLI on Linux or macOS; the desktop app is Windows
only) both are files only their owner can read, as the guide's storage
section describes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, ClassVar, Final

import httpx

from swatplus_ai.llm.backends.api_key import _ResponsesProtocol
from swatplus_ai.llm.interface import (
    AuthError,
    LLMError,
    LLMResponse,
    Message,
    RateLimitError,
    ToolSpec,
)
from swatplus_ai.paths import user_dir

AUTH_URL: Final = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL: Final = "https://auth.openai.com/api/accounts/oauth/token"
OIDC_CONFIG_URL: Final = "https://auth.openai.com/.well-known/openid-configuration"
ISSUER: Final = "https://auth.openai.com"
RESOURCE: Final = "https://api.openai.com/v1"
MODELS_URL: Final = "https://api.openai.com/v1/models"
RESPONSES_URL: Final = "https://api.openai.com/v1/responses"
REGISTRATION_CLIENT_ID: Final = "dynamic_agent_client"
PLAN_SCOPE: Final = "chatgpt.tokens.use.direct"
SCOPE: Final = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
APP_NAME: Final = "SWAT+ai"
CALLBACK_PATH: Final = "/auth/callback"
PREFERRED_PORT: Final = 1455
SIGN_IN_TIMEOUT_S: Final = 300.0
_REFRESH_MARGIN_S: Final = 120.0
_REVOKE_ATTEMPTS: Final = 3
_LOCK_TIMEOUT_S: Final = 60.0
_PLAN_LIMIT_CODES: Final = frozenset(
    {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}
)

_PAGE: Final = (
    "<!doctype html><html><head><meta charset='utf-8'><title>SWAT+ai</title></head>"
    "<body style='font-family:sans-serif;margin:48px'><h2>SWAT+ai</h2><p>{text}</p></body></html>"
)


@dataclasses.dataclass(frozen=True)
class ChatGPTSession:
    """One signed-in ChatGPT account: its issued client id, tokens and model."""

    client_id: str
    access_token: str
    refresh_token: str
    id_token: str
    expires_at: float
    scope: str
    subject: str
    email: str | None
    model: str
    saved_at: float


@dataclasses.dataclass(frozen=True)
class ChatGPTAccount:
    """A ChatGPT account registered on this computer: the client OpenAI issued for it.

    Kept apart from the tokens, and after a sign-out, so that signing in
    again to the same account reuses its client instead of registering a
    new one. ``subject`` is the ID token's ``sub``: the account's identity
    (the email only helps the user recognise it, and is the ``login_hint``).
    """

    client_id: str
    subject: str
    email: str | None
    registered_at: float


class SignInCancelled(AuthError):
    """The user cancelled the sign-in before the browser came back."""


# ----- local storage ------------------------------------------------------------


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _CRYPTPROTECT_UI_FORBIDDEN: Final = 0x1

    def _dpapi(data: bytes, *, protect: bool) -> bytes:
        buffer = ctypes.create_string_buffer(data, len(data))
        blob_in = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        flags = _CRYPTPROTECT_UI_FORBIDDEN
        if not call(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out)):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)

    def _protect(data: bytes) -> bytes:
        return _dpapi(data, protect=True)

    def _unprotect(data: bytes) -> bytes:
        return _dpapi(data, protect=False)

else:  # the file is only readable by its owner (chmod 600 below)

    def _protect(data: bytes) -> bytes:
        return data

    def _unprotect(data: bytes) -> bytes:
        return data


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _lock(fd: int, timeout: float) -> None:
    """Wait for the lock on ``fd``; LLMError when another process keeps it past ``timeout``."""
    deadline = time.monotonic() + timeout
    while not _try_lock(fd):
        if time.monotonic() > deadline:
            raise LLMError("another SWAT+ai window is renewing the ChatGPT session; try again")
        time.sleep(0.05)


def app_data_dir() -> Path:
    """The assistant's own folder (:func:`swatplus_ai.paths.user_dir`), where the session is kept."""
    return user_dir()


class SessionStore:
    """The saved ChatGPT session and this computer's host id, in the app's folder."""

    def __init__(
        self,
        folder: Path | None = None,
        *,
        protect: Callable[[bytes], bytes] = _protect,
        unprotect: Callable[[bytes], bytes] = _unprotect,
    ) -> None:
        self._folder = folder or app_data_dir()
        self._protect = protect
        self._unprotect = unprotect

    @property
    def session_file(self) -> Path:
        return self._folder / "chatgpt_session.bin"

    def host_id(self) -> str:
        """This computer's ``ext_agent_host_id``: made once, then reused for every sign-in.

        OpenAI takes ``urn:uuid:`` and the hyphenated form of a UUIDv4 made
        once per host. A bare hex UUID (kept by the first version of this
        option, which OpenAI refused) is rewritten in that form.
        """
        path = self._folder / "chatgpt_host_id.txt"
        try:
            kept = path.read_text(encoding="utf-8").strip()
        except OSError:
            kept = ""
        if kept.startswith("urn:uuid:"):
            return kept
        try:
            made = f"urn:uuid:{uuid.UUID(hex=kept)}"
        except ValueError:
            made = f"urn:uuid:{uuid.uuid4()}"
        self._folder.mkdir(parents=True, exist_ok=True)
        path.write_text(made, encoding="utf-8")
        return made

    def load(self) -> ChatGPTSession | None:
        """The saved session, or None (none saved, or it cannot be read back)."""
        try:
            raw = json.loads(self._unprotect(self.session_file.read_bytes()).decode("utf-8"))
            return ChatGPTSession(**raw)
        except (OSError, ValueError, TypeError):
            return None

    def save(self, session: ChatGPTSession) -> None:
        """Replace the saved session in one step (written aside, then renamed)."""
        self._write(self.session_file, json.dumps(dataclasses.asdict(session)))

    def clear(self) -> None:
        """Forget the tokens; the accounts and the host id stay."""
        self.session_file.unlink(missing_ok=True)

    def _write(self, path: Path, text: str) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".tmp")
        partial.write_bytes(self._protect(text.encode("utf-8")))
        if sys.platform != "win32":
            partial.chmod(0o600)
        os.replace(partial, path)

    @property
    def accounts_file(self) -> Path:
        return self._folder / "chatgpt_accounts.bin"

    def accounts(self) -> list[ChatGPTAccount]:
        """The accounts registered here, the latest last.

        A session saved before the accounts were kept apart gives its own
        account, written down then, so its client outlives a sign-out.
        """
        try:
            raw = json.loads(self._unprotect(self.accounts_file.read_bytes()).decode("utf-8"))
            return [ChatGPTAccount(**item) for item in raw]
        except (OSError, ValueError, TypeError):
            pass
        session = self.load()
        if session is None:
            return []
        account = ChatGPTAccount(
            client_id=session.client_id,
            subject=session.subject,
            email=session.email,
            registered_at=session.saved_at,
        )
        self._write_accounts([account])
        return [account]

    def last_account(self) -> ChatGPTAccount | None:
        """The account signed in last, which the next sign-in reauthorizes."""
        accounts = self.accounts()
        return accounts[-1] if accounts else None

    def remember(self, account: ChatGPTAccount) -> None:
        """Keep ``account`` (latest last), replacing its earlier record."""
        kept = [
            a
            for a in self.accounts()
            if (a.client_id, a.subject) != (account.client_id, account.subject)
        ]
        self._write_accounts([*kept, account])

    def _write_accounts(self, accounts: list[ChatGPTAccount]) -> None:
        self._write(self.accounts_file, json.dumps([dataclasses.asdict(a) for a in accounts]))

    @contextlib.contextmanager
    def renewing(self, timeout: float = _LOCK_TIMEOUT_S) -> Iterator[None]:
        """Hold this computer's lock on the session (one renewal at a time, across processes)."""
        self._folder.mkdir(parents=True, exist_ok=True)
        with open(self._folder / "chatgpt_session.lock", "a+b") as handle:
            _lock(handle.fileno(), timeout)
            try:
                yield
            finally:
                _unlock(handle.fileno())


# ----- sign-in ------------------------------------------------------------------


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def code_challenge(verifier: str) -> str:
    """The S256 PKCE challenge of ``verifier`` (RFC 7636, 4.2)."""
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def authorize_url(
    *,
    host_id: str,
    redirect_uri: str,
    state: str,
    nonce: str,
    challenge: str,
    client_id: str | None = None,
    login_hint: str | None = None,
    id_token_hint: str | None = None,
) -> str:
    """The authorize URL; every value URL-encoded (spaces as %20).

    Without ``client_id``, a first registration (``dynamic_agent_client``
    and the app's name); with the client issued to a registered account, a
    reauthorization of that account, which leaves the name out and may
    carry the account's email (``login_hint``) and its last ID token
    (``id_token_hint``; never logged, it identifies the account).
    """
    params = {"client_id": client_id or REGISTRATION_CLIENT_ID}
    if client_id is None:
        params["agent_name_hint"] = APP_NAME
    params.update(
        {
            "ext_agent_host_id": host_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": SCOPE,
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
    )
    if id_token_hint:
        params["id_token_hint"] = id_token_hint
    if login_hint:
        params["login_hint"] = login_hint
    return f"{AUTH_URL}?{urllib.parse.urlencode(params, quote_via=urllib.parse.quote)}"


class _LoopbackServer(http.server.HTTPServer):
    """An HTTP server that owns its port alone.

    ``HTTPServer`` sets ``SO_REUSEADDR``, which on Windows lets another
    process bind the same port and receive the sign-in redirect; the port
    is taken exclusively instead.
    """

    allow_reuse_address = False

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _Callback:
    """A one-shot listener for the sign-in redirect, bound before the browser opens.

    It takes port 1455, as OpenAI's guide shows, or any free port when that
    one is busy (only the port of the redirect may change). A request
    without this attempt's ``state`` (a web page or another program calling
    the port) is answered 400 and ignored, so it cannot end the sign-in.
    """

    def __init__(self, state: str) -> None:
        captured: dict[str, str] = {}
        self.params = captured

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != CALLBACK_PATH:
                    self.send_error(404)
                    return
                query = dict(urllib.parse.parse_qsl(parsed.query))
                if query.get("state") != state:
                    self.send_error(400, "not the answer to this sign-in")
                    return
                captured.update(query)
                text = (
                    "Signed in. You can close this tab and go back to SWAT+ai."
                    if "code" in captured
                    else "The sign-in was not completed. You can close this tab."
                )
                body = _PAGE.format(text=text).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        try:
            self._server: http.server.HTTPServer = _LoopbackServer(
                ("127.0.0.1", PREFERRED_PORT), Handler
            )
        except OSError:
            self._server = _LoopbackServer(("127.0.0.1", 0), Handler)
        self.redirect_uri = f"http://127.0.0.1:{self._server.server_port}{CALLBACK_PATH}"

    def wait(self, timeout: float, cancel: threading.Event | None = None) -> dict[str, str]:
        """The redirect's query parameters; AuthError when none comes within ``timeout``.

        :class:`SignInCancelled` when ``cancel`` is set first: the port is
        closed, so a browser that comes back later finds nobody listening.
        """
        self._server.timeout = 0.25
        deadline = time.monotonic() + timeout
        try:
            while not self.params:
                if cancel is not None and cancel.is_set():
                    raise SignInCancelled("the ChatGPT sign-in was cancelled")
                if time.monotonic() > deadline:
                    raise AuthError("the ChatGPT sign-in was not finished in the browser in time")
                self._server.handle_request()
        finally:
            self._server.server_close()
        return dict(self.params)


async def sign_in(
    store: SessionStore,
    *,
    client: httpx.AsyncClient,
    open_browser: Callable[[str], object] = webbrowser.open,
    timeout: float = SIGN_IN_TIMEOUT_S,
    new_account: bool = False,
    cancel: threading.Event | None = None,
) -> ChatGPTSession:
    """Sign in with ChatGPT in the system browser, save the session and return it.

    The account signed in last is reauthorized with the client OpenAI
    issued for it; with ``new_account`` (or none registered yet) a new
    client is registered. Nothing is saved before the ID token is checked,
    for a reauthorization including that it names the same account.
    """
    account = None if new_account else store.last_account()
    current = store.load()
    hint = (
        current.id_token
        if account is not None and current is not None and current.client_id == account.client_id
        else None
    )
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    callback = _Callback(state)
    open_browser(
        authorize_url(
            host_id=store.host_id(),
            redirect_uri=callback.redirect_uri,
            state=state,
            nonce=nonce,
            challenge=code_challenge(verifier),
            client_id=None if account is None else account.client_id,
            login_hint=None if account is None else account.email,
            id_token_hint=hint or None,
        )
    )
    params = await asyncio.to_thread(callback.wait, timeout, cancel)
    if params.get("state") != state:
        raise AuthError("the ChatGPT sign-in answer does not belong to this request; try again")
    if "error" in params:
        detail = params.get("error_description") or params["error"]
        raise AuthError(f"the ChatGPT sign-in was not completed: {detail}")
    code = params.get("code")
    if not code:
        raise AuthError("the ChatGPT sign-in returned no authorization code")
    returned = params.get("client_id")
    if account is not None:
        # A reauthorization may leave the client id out; another one is refused.
        if returned and returned != account.client_id:
            raise AuthError(
                "OpenAI answered for another registration of SWAT+ai; the sign-in was not used"
            )
        issued = account.client_id
    else:
        if not returned or returned == REGISTRATION_CLIENT_ID:
            raise AuthError("OpenAI did not register SWAT+ai as a client (no client id came back)")
        issued = returned
    tokens = await _token_request(
        client,
        {
            "grant_type": "authorization_code",
            "client_id": issued,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": callback.redirect_uri,
            "resource": RESOURCE,
        },
    )
    id_token = _required(tokens, "id_token")
    claims = _id_token_claims(id_token, client_id=issued, nonce=nonce)
    if account is not None and str(claims["sub"]) != account.subject:
        raise AuthError(
            "this is another ChatGPT account than the one SWAT+ai is registered with here; "
            "to use it, choose Use another ChatGPT account"
        )
    scope = str(tokens.get("scope") or params.get("scope") or "")
    if PLAN_SCOPE not in scope.split():
        raise AuthError(
            "this ChatGPT account did not allow its plan to be used here (a Plus or Pro plan is needed)"
        )
    access = _required(tokens, "access_token")
    email = None if claims.get("email") is None else str(claims["email"])
    session = ChatGPTSession(
        client_id=issued,
        access_token=access,
        refresh_token=_required(tokens, "refresh_token"),
        id_token=id_token,
        expires_at=time.time() + float(tokens.get("expires_in", 3600)),
        scope=scope,
        subject=str(claims["sub"]),
        email=email,
        model="",
        saved_at=time.time(),
    )
    # Kept before the model is looked up: a catalog problem must not lose the
    # sign-in (and the client OpenAI just registered); the backend looks the
    # model up again on its first request.
    store.remember(
        ChatGPTAccount(
            client_id=issued,
            subject=session.subject,
            email=email,
            registered_at=time.time() if account is None else account.registered_at,
        )
    )
    store.save(session)
    try:
        session = dataclasses.replace(session, model=await _plan_model(client, access))
    except LLMError:
        return session
    store.save(session)
    return session


def _id_token_claims(id_token: str, *, client_id: str, nonce: str) -> dict[str, Any]:
    """The ID token's claims, checked as OpenID Connect asks of a code-flow client.

    The token came straight from the token endpoint over TLS, so the TLS
    check of that server stands in for the signature check (OpenID Connect
    Core 1.0, section 3.1.3.7, item 6). Issuer, audience, expiry and nonce
    are checked here.
    """
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise AuthError("the ChatGPT sign-in returned an unreadable ID token") from exc
    if not isinstance(claims, dict):
        raise AuthError("the ChatGPT sign-in returned an unreadable ID token")
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    try:
        expired = float(claims.get("exp", 0)) <= time.time()
    except (TypeError, ValueError):
        expired = True
    if (
        str(claims.get("iss", "")).rstrip("/") != ISSUER
        or client_id not in audiences
        or claims.get("nonce") != nonce
        or expired
        or not claims.get("sub")
    ):
        raise AuthError("the ChatGPT sign-in returned an ID token for another request; try again")
    return claims


async def _token_request(client: httpx.AsyncClient, form: dict[str, str]) -> dict[str, Any]:
    try:
        response = await client.post(TOKEN_URL, data=form)
    except httpx.HTTPError as exc:
        raise LLMError(f"cannot reach OpenAI's sign-in service: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        # The OAuth error's code and description only: the raw body is never repeated
        # (it goes to the screen and the log, where nothing of a token may go).
        try:
            failure = response.json()
        except ValueError:
            failure = {}
        reason = ""
        if isinstance(failure, dict):
            parts = [
                str(failure.get(k))[:200] for k in ("error", "error_description") if failure.get(k)
            ]
            reason = ": " + " - ".join(parts) if parts else ""
        raise AuthError(f"OpenAI's sign-in service answered HTTP {response.status_code}{reason}")
    try:
        body = response.json()
    except ValueError as exc:
        raise AuthError("OpenAI's sign-in service answered with a body that is not JSON") from exc
    if not isinstance(body, dict):
        raise AuthError("OpenAI's sign-in service answered with a body that is not an object")
    return body


def _required(tokens: dict[str, Any], name: str) -> str:
    value = tokens.get(name)
    if not value:
        raise AuthError(f"OpenAI's sign-in service did not return {name}")
    return str(value)


async def _plan_model(client: httpx.AsyncClient, access_token: str) -> str:
    """The first model the account's catalog lists for display, in the server's order.

    The plan's catalog is ``{"models": [{"slug", "display_name",
    "visibility"}, ...]}``: the models to offer have ``visibility ==
    "list"``, and ``slug`` is the ``model`` of a Responses request.
    """
    try:
        response = await client.get(MODELS_URL, headers={"Authorization": f"Bearer {access_token}"})
    except httpx.HTTPError as exc:
        raise LLMError(f"cannot read the ChatGPT model list: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        raise AuthError(f"the ChatGPT model list answered HTTP {response.status_code}")
    try:
        body = response.json()
        models = body.get("models") or []
    except (ValueError, AttributeError) as exc:
        raise LLMError("the ChatGPT model list is not readable") from exc
    listed = [
        str(item["slug"])
        for item in models
        if isinstance(item, dict) and item.get("visibility") == "list" and item.get("slug")
    ]
    if not listed:
        seen = ", ".join(sorted(body)) if isinstance(body, dict) else type(body).__name__
        raise LLMError(
            f"this ChatGPT account lists no model it can use here (the list had: {seen})"
        )
    return listed[0]


async def refresh(
    store: SessionStore, session: ChatGPTSession, *, client: httpx.AsyncClient
) -> ChatGPTSession:
    """A renewed session (new access token, rotated refresh token), saved."""
    tokens = await _token_request(
        client,
        {
            "grant_type": "refresh_token",
            "client_id": session.client_id,
            "refresh_token": session.refresh_token,
            "resource": RESOURCE,
        },
    )
    renewed = dataclasses.replace(
        session,
        access_token=_required(tokens, "access_token"),
        refresh_token=str(tokens.get("refresh_token") or session.refresh_token),
        id_token=str(tokens.get("id_token") or session.id_token),
        expires_at=time.time() + float(tokens.get("expires_in", 3600)),
        scope=str(tokens.get("scope") or session.scope),
        saved_at=time.time(),
    )
    store.save(renewed)
    return renewed


async def sign_out(
    store: SessionStore,
    *,
    client: httpx.AsyncClient,
    attempts: int = _REVOKE_ATTEMPTS,
    pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Revoke the session at OpenAI and forget its tokens here; whether OpenAI confirmed it.

    A network failure or a 5xx answer is tried again (``attempts`` in all,
    the pause doubling from half a second); any other answer than 200 is
    final. The tokens are cleared either way; the account (its issued
    client) and this computer's host id stay for the next sign-in. When
    this returns False the caller tells the user that OpenAI did not
    confirm it, and that the app can be disconnected in ChatGPT's settings.
    """
    session = store.load()
    if session is None:
        store.clear()
        return True
    store.accounts()  # a session from an earlier version writes its account down first
    confirmed = False
    endpoint: str | None = None
    try:
        for attempt in range(attempts):
            final = False
            try:
                if endpoint is None:
                    config = await client.get(OIDC_CONFIG_URL)
                    if config.status_code < 500:
                        endpoint = str(config.json()["revocation_endpoint"])
                if endpoint is not None:
                    response = await client.post(
                        endpoint,
                        data={
                            "token": session.refresh_token,
                            "token_type_hint": "refresh_token",
                            "client_id": session.client_id,
                        },
                    )
                    confirmed = response.status_code == 200
                    final = response.status_code < 500
            except httpx.HTTPError:
                final = False
            if confirmed or final:
                break
            if attempt + 1 < attempts:
                await pause(0.5 * 2**attempt)
    except (ValueError, KeyError, TypeError):
        confirmed = False
    finally:
        store.clear()
    return confirmed


# ----- the backend --------------------------------------------------------------


class ChatGPTBackend(_ResponsesProtocol):
    """The Responses API on the signed-in ChatGPT plan (see the module docstring).

    It speaks the protocol of the API-key OpenAI backend, tools included,
    with the plan route's own body: ``store: false``, always streamed, no
    ``temperature`` or ``max_output_tokens``.
    """

    PROVIDER: ClassVar[str] = "chatgpt"

    def __init__(
        self,
        store: SessionStore,
        session: ChatGPTSession,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(client=client)
        self._store = store
        self._session = session
        self._renewing = asyncio.Lock()  # one refresh at a time: the refresh token rotates

    @property
    def model(self) -> str:
        return self._session.model

    async def _fresh(self) -> None:
        """Renew the access token near expiry, and find the model if the sign-in could not.

        One renewal at a time on this computer: under the session's lock the
        saved session is read again, and one another process has renewed
        already is taken instead of renewing its rotated refresh token.
        """
        async with self._renewing:
            if self._session.expires_at - _REFRESH_MARGIN_S <= time.time():
                held = self._store.renewing()
                await asyncio.to_thread(held.__enter__)
                try:
                    kept = self._store.load()
                    if (
                        kept is not None
                        and kept.client_id == self._session.client_id
                        and kept.refresh_token != self._session.refresh_token
                        and kept.expires_at - _REFRESH_MARGIN_S > time.time()
                    ):
                        self._session = kept
                    else:
                        self._session = await refresh(
                            self._store, self._session, client=self._client
                        )
                finally:
                    held.__exit__(None, None, None)
            if not self._session.model:
                model = await _plan_model(self._client, self._session.access_token)
                self._session = dataclasses.replace(self._session, model=model)
                self._store.save(self._session)

    def _endpoint(self) -> str:
        return RESPONSES_URL

    def _error(self, data: dict[str, Any]) -> LLMError:
        return _response_error(data)

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._session.access_token}",
            "content-type": "application/json",
        }

    def _build_body(
        self,
        messages: list[Message],
        model: str,
        max_tokens: int,
        temperature: float,
        *,
        stream: bool,
        tools: Sequence[ToolSpec] = (),
    ) -> dict[str, Any]:
        # max_tokens and temperature are not taken on the plan route, which
        # answers only as a stream and keeps nothing (store: false).
        body = super()._build_body(
            messages, model, max_tokens, temperature, stream=True, tools=tools
        )
        del body["max_output_tokens"], body["temperature"]
        body["store"] = False
        return body

    async def stream(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> AsyncIterator[str]:
        await self._fresh()
        async for delta in super().stream(
            messages,
            model=model or self._session.model,
            max_tokens=max_tokens,
            temperature=temperature,
        ):
            yield delta

    async def respond(
        self,
        messages: list[Message],
        *,
        tools: Sequence[ToolSpec] = (),
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
        on_text: Callable[[str], None] | None = None,
        may_call: bool = True,
    ) -> LLMResponse:
        await self._fresh()
        return await super().respond(
            messages,
            tools=tools,
            model=model or self._session.model,
            max_tokens=max_tokens,
            temperature=temperature,
            on_text=on_text,
            may_call=may_call,
        )

    async def complete(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> LLMResponse:
        """The plan answers only as a stream: the whole stream, collected."""
        resolved = model or self._session.model
        text = "".join([delta async for delta in self.stream(messages, model=resolved)])
        return LLMResponse(
            text=text, model=resolved, input_tokens=0, output_tokens=0, finish_reason="stop"
        )


def _response_error(data: dict[str, Any]) -> LLMError:
    error = data.get("error") or (data.get("response") or {}).get("error") or {}
    code = str(error.get("code") or "") if isinstance(error, dict) else ""
    message = str(error.get("message") or "") if isinstance(error, dict) else str(error)
    if code in _PLAN_LIMIT_CODES:
        return RateLimitError(f"the ChatGPT plan's usage in apps is used up for now ({code})")
    return LLMError(f"ChatGPT answered with an error: {message or code or 'unknown error'}")


def stored_backend(store: SessionStore | None = None) -> ChatGPTBackend | None:
    """The backend of the saved ChatGPT session, or None when nobody is signed in."""
    kept = store or SessionStore()
    session = kept.load()
    return None if session is None else ChatGPTBackend(kept, session)


__all__ = [
    "ChatGPTAccount",
    "ChatGPTBackend",
    "ChatGPTSession",
    "SessionStore",
    "SignInCancelled",
    "authorize_url",
    "code_challenge",
    "refresh",
    "sign_in",
    "sign_out",
    "stored_backend",
]
