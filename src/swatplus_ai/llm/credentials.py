"""Provider credentials: provider ids, key names, the token store, backends.

The ``config`` sub-app (writes keys) and ``check`` (reads keys to build a
backend) share everything in here, so the provider list, the keychain
naming scheme and the default store live in exactly one place.

* :data:`PROVIDERS`: providers that take an API key. :data:`PROVIDER_CHOICES`
  adds the offline ``mock`` backend for ``--provider``.
* :func:`key_name`: the token-store key for a provider (``<provider>_api_key``
  inside the ``swatplus-ai`` keyring service).
* :func:`default_store`: the production token store. Callers go through
  this module attribute (``credentials.default_store()``), never a copied
  reference, so tests swap the store with a single monkeypatch of
  ``swatplus_ai.llm.credentials.default_store``.
* :func:`build_backend`: the real backend for a provider and its key.
* :func:`stored_backend`: the backend of the AI the user chose in the app
  (:func:`choose`, kept between starts), or None (the desktop app, which
  has no mock fallback).
* :func:`saved_credentials`: which providers have a credential saved, never
  its value.
* :data:`DEFAULT_MODELS`: each backend's built-in model, for help texts.

The choice. The app answers with the AI the user chose, and with no AI
after "off": signing out of ChatGPT or removing the key in use turns the
AI off, and another saved credential is never picked in its place (it
would send the project's context to another provider, and an API key is
billed per request). An installation from before the choice existed has
no choice saved: it keeps the credential the former order picked
(ChatGPT, then Anthropic, then OpenAI), once, saved as its choice. The
CLI is not affected: ``--provider`` and its own auto-detect stay as they
were.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from swatplus_ai.llm.backends.api_key import AnthropicBackend, OpenAIBackend
from swatplus_ai.llm.backends.mock import MockBackend
from swatplus_ai.llm.interface import LLMBackend, LLMError
from swatplus_ai.llm.tokens import KeyringTokenStore, TokenStore

PROVIDERS: tuple[str, ...] = ("anthropic", "openai")
MOCK_PROVIDER = "mock"
PROVIDER_CHOICES: tuple[str, ...] = (*PROVIDERS, MOCK_PROVIDER)
CHATGPT = "chatgpt"
OFF = "off"
# What the app may answer with, in the order an installation without a
# choice used them.
AI_CHOICES: tuple[str, ...] = (CHATGPT, *PROVIDERS)

DEFAULT_MODELS: dict[str, str] = {
    "anthropic": AnthropicBackend.DEFAULT_MODEL,
    "openai": OpenAIBackend.DEFAULT_MODEL,
    MOCK_PROVIDER: MockBackend.DEFAULT_MODEL,
}


def key_name(provider: str) -> str:
    """Token-store key holding ``provider``'s API key."""
    return f"{provider}_api_key"


def default_store() -> TokenStore:
    """Build the production token store (the OS keychain).

    A function rather than an import-time singleton so tests can patch
    it to a :class:`~swatplus_ai.llm.tokens.MemoryTokenStore` without
    importing ``keyring``. Raises :class:`LLMError` when the optional
    ``keyring`` package is missing or no keychain backend is usable.
    """
    return KeyringTokenStore()


def build_backend(provider: str, api_key: str) -> LLMBackend:
    """Return the real backend for ``provider``, authenticated with ``api_key``."""
    if provider == "anthropic":
        return AnthropicBackend(api_key=api_key)
    if provider == "openai":
        return OpenAIBackend(api_key=api_key)
    raise LLMError(f"unknown provider {provider!r}; expected one of {', '.join(PROVIDERS)}")


def choice_file() -> Path:
    """Where the app keeps the user's choice of AI: in the user's own folder, not a project."""
    from swatplus_ai.paths import user_dir

    return user_dir() / "assistant.json"


def read_choice() -> str | None:
    """The AI the user chose (:data:`AI_CHOICES` or :data:`OFF`), or None before any choice."""
    try:
        data = json.loads(choice_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    choice = data.get("provider") if isinstance(data, dict) else None
    return choice if choice in (*AI_CHOICES, OFF) else None


def choose(provider: str) -> None:
    """Keep ``provider`` (or :data:`OFF`) as the AI the app answers with, from now on."""
    if provider not in (*AI_CHOICES, OFF):
        raise ValueError(
            f"unknown AI {provider!r}; expected one of {', '.join((*AI_CHOICES, OFF))}"
        )
    path = choice_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps({"provider": provider}), encoding="utf-8")
    os.replace(partial, path)


@dataclass(frozen=True)
class SavedCredentials:
    """The providers with a credential saved on this computer (never the values)."""

    providers: tuple[str, ...]
    problem: str | None
    """Why the credential store could not be read, when it could not."""


def saved_credentials() -> SavedCredentials:
    """Which of :data:`AI_CHOICES` have a ChatGPT session or an API key saved."""
    from swatplus_ai.llm.backends import chatgpt

    found: list[str] = []
    if chatgpt.SessionStore().load() is not None:
        found.append(CHATGPT)
    try:
        store = default_store()
    except LLMError as exc:
        return SavedCredentials(tuple(found), str(exc))
    problem = None
    for provider in PROVIDERS:
        try:
            if store.get(key_name(provider)):
                found.append(provider)
        except LLMError as exc:
            problem = str(exc)
    return SavedCredentials(tuple(found), problem)


def backend_for(provider: str) -> LLMBackend | None:
    """The backend of ``provider``'s saved credential, or None when none is saved."""
    from swatplus_ai.llm.backends import chatgpt

    if provider == CHATGPT:
        return chatgpt.stored_backend()
    if provider not in PROVIDERS:
        return None
    try:
        key = default_store().get(key_name(provider))
    except LLMError:
        return None
    return build_backend(provider, key) if key else None


def stored_backend() -> LLMBackend | None:
    """The backend of the AI the user chose, or None ("off", or its credential is gone).

    Without a choice (an installation from before it existed), the first
    saved credential in :data:`AI_CHOICES` order answers and is kept as the
    choice, so a later sign-out or removal cannot move the app to another.
    """
    choice = read_choice()
    if choice == OFF:
        return None
    if choice is not None:
        return backend_for(choice)
    for candidate in AI_CHOICES:
        backend = backend_for(candidate)
        if backend is not None:
            choose(candidate)
            return backend
    return None


__all__ = [
    "AI_CHOICES",
    "CHATGPT",
    "DEFAULT_MODELS",
    "MOCK_PROVIDER",
    "OFF",
    "PROVIDERS",
    "PROVIDER_CHOICES",
    "SavedCredentials",
    "backend_for",
    "build_backend",
    "choice_file",
    "choose",
    "default_store",
    "key_name",
    "read_choice",
    "saved_credentials",
    "stored_backend",
]
