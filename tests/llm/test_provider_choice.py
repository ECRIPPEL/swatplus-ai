"""The AI the app answers with: the user's explicit choice, kept between starts.

Policy (``credentials.stored_backend``): the saved choice decides, and
"off" means no AI. Signing out of ChatGPT or removing the key in use turns
the AI off; another saved credential is never picked in its place. An
installation from before the choice existed (no choice saved) keeps the
credential the former order picked, once, and from then on that choice.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from swatplus_ai.llm import credentials
from swatplus_ai.llm.backends import chatgpt
from swatplus_ai.llm.backends.api_key import AnthropicBackend, OpenAIBackend
from swatplus_ai.llm.interface import LLMError
from swatplus_ai.llm.tokens import MemoryTokenStore


def _sign_in_chatgpt() -> None:
    chatgpt.SessionStore().save(
        chatgpt.ChatGPTSession(
            client_id="oaiapp_test",
            access_token="access",
            refresh_token="refresh",
            id_token="id",
            expires_at=time.time() + 3600,
            scope=chatgpt.SCOPE,
            subject="user-1",
            email=None,
            model="gpt-test",
            saved_at=time.time(),
        )
    )


def test_two_keys_the_one_chosen_answers_after_a_restart(
    memory_token_store: MemoryTokenStore,
) -> None:
    memory_token_store.set(credentials.key_name("anthropic"), "sk-ant-aaaaaaaa")
    memory_token_store.set(credentials.key_name("openai"), "sk-oooooooo")
    credentials.choose("openai")
    assert isinstance(credentials.stored_backend(), OpenAIBackend)
    assert credentials.read_choice() == "openai"


def test_off_means_no_ai_even_with_keys_saved(memory_token_store: MemoryTokenStore) -> None:
    memory_token_store.set(credentials.key_name("anthropic"), "sk-ant-aaaaaaaa")
    credentials.choose(credentials.OFF)
    assert credentials.stored_backend() is None


def test_a_choice_whose_credential_is_gone_is_no_ai(memory_token_store: MemoryTokenStore) -> None:
    memory_token_store.set(credentials.key_name("openai"), "sk-oooooooo")
    credentials.choose("anthropic")  # no Anthropic key saved
    assert credentials.stored_backend() is None


def test_an_installation_without_a_choice_keeps_what_it_used(
    memory_token_store: MemoryTokenStore,
) -> None:
    # Before the choice existed the order was ChatGPT, Anthropic, OpenAI.
    memory_token_store.set(credentials.key_name("anthropic"), "sk-ant-aaaaaaaa")
    memory_token_store.set(credentials.key_name("openai"), "sk-oooooooo")
    _sign_in_chatgpt()
    assert credentials.read_choice() is None
    assert isinstance(credentials.stored_backend(), chatgpt.ChatGPTBackend)
    assert credentials.read_choice() == "chatgpt"  # kept from now on


def test_nothing_saved_nothing_chosen(memory_token_store: MemoryTokenStore) -> None:
    assert credentials.stored_backend() is None
    assert credentials.read_choice() is None


def test_the_saved_credentials_are_listed_without_their_values(
    memory_token_store: MemoryTokenStore,
) -> None:
    memory_token_store.set(credentials.key_name("openai"), "sk-oooooooo")
    _sign_in_chatgpt()
    saved = credentials.saved_credentials()
    assert saved.providers == ("chatgpt", "openai")
    assert saved.problem is None
    assert "sk-" not in repr(saved)


def test_an_unusable_credential_store_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> MemoryTokenStore:
        raise LLMError("no keychain backend is usable on this computer")

    monkeypatch.setattr(credentials, "default_store", broken)
    _sign_in_chatgpt()
    saved = credentials.saved_credentials()
    assert saved.providers == ("chatgpt",)
    assert saved.problem is not None and "keychain" in saved.problem
    credentials.choose("anthropic")
    assert credentials.stored_backend() is None


def test_an_unreadable_choice_file_is_no_choice(memory_token_store: MemoryTokenStore) -> None:
    credentials.choice_file().parent.mkdir(parents=True, exist_ok=True)
    credentials.choice_file().write_text("{not json", encoding="utf-8")
    assert credentials.read_choice() is None


def test_only_known_choices_are_kept(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown"):
        credentials.choose("gemini")
    assert isinstance(credentials.build_backend("anthropic", "sk-ant-aaaaaaaa"), AnthropicBackend)
