"""Tests for MemoryTokenStore + KeyringTokenStore fallback behavior."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from swatplus_ai.llm.interface import LLMError
from swatplus_ai.llm.tokens import KeyringTokenStore, MemoryTokenStore


def test_memory_store_round_trip() -> None:
    store = MemoryTokenStore()
    assert store.get("a") is None
    store.set("a", "alpha")
    assert store.get("a") == "alpha"
    store.set("a", "alpha2")
    assert store.get("a") == "alpha2"
    store.delete("a")
    assert store.get("a") is None
    # delete on missing key is a no-op
    store.delete("a")


def test_memory_store_isolates_keys() -> None:
    store = MemoryTokenStore()
    store.set("anthropic_api_key", "sk-a")
    store.set("openai_api_key", "sk-o")
    assert store.get("anthropic_api_key") == "sk-a"
    assert store.get("openai_api_key") == "sk-o"


def test_keyring_store_raises_when_keyring_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate `keyring` not being importable.
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "keyring" or name.startswith("keyring."):
            raise ImportError("No module named 'keyring'")
        return real_import(name, *args, **kwargs)

    # Clear any cached keyring modules so the ImportError fires fresh.
    for mod_name in list(sys.modules):
        if mod_name == "keyring" or mod_name.startswith("keyring."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(LLMError) as excinfo:
        KeyringTokenStore()
    # Hint should name the install command so users aren't left guessing.
    assert "keyring" in str(excinfo.value).lower()
    assert "pip install" in str(excinfo.value).lower()


class _FakeKeyringError(Exception):
    """Stands in for ``keyring.errors.KeyringError``."""


class _FakePasswordDeleteError(_FakeKeyringError):
    """Stands in for ``keyring.errors.PasswordDeleteError``."""


class _FakeFailKeyring:
    """Stands in for ``keyring.backends.fail.Keyring`` (no usable backend)."""


def _install_fake_keyring(
    monkeypatch: pytest.MonkeyPatch,
    *,
    backend: object | None = None,
    get_keyring_error: Exception | None = None,
    op_error: Exception | None = None,
) -> types.ModuleType:
    """Put a scripted ``keyring`` package in ``sys.modules``.

    The real package is never touched, so these tests run the same with
    or without the optional dependency installed and never reach the
    developer's keychain.
    """
    errors = types.ModuleType("keyring.errors")
    errors.KeyringError = _FakeKeyringError  # type: ignore[attr-defined]
    errors.PasswordDeleteError = _FakePasswordDeleteError  # type: ignore[attr-defined]
    fail = types.ModuleType("keyring.backends.fail")
    fail.Keyring = _FakeFailKeyring  # type: ignore[attr-defined]
    backends = types.ModuleType("keyring.backends")
    backends.fail = fail  # type: ignore[attr-defined]

    keyring = types.ModuleType("keyring")
    stored: dict[tuple[str, str], str] = {}

    def get_keyring() -> object:
        if get_keyring_error is not None:
            raise get_keyring_error
        return backend if backend is not None else object()

    def _maybe_fail() -> None:
        if op_error is not None:
            raise op_error

    def get_password(service: str, key: str) -> str | None:
        _maybe_fail()
        return stored.get((service, key))

    def set_password(service: str, key: str, value: str) -> None:
        _maybe_fail()
        stored[(service, key)] = value

    def delete_password(service: str, key: str) -> None:
        _maybe_fail()
        if (service, key) not in stored:
            raise _FakePasswordDeleteError("not found")
        del stored[(service, key)]

    keyring.get_keyring = get_keyring  # type: ignore[attr-defined]
    keyring.get_password = get_password  # type: ignore[attr-defined]
    keyring.set_password = set_password  # type: ignore[attr-defined]
    keyring.delete_password = delete_password  # type: ignore[attr-defined]
    keyring.errors = errors  # type: ignore[attr-defined]
    keyring.backends = backends  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setitem(sys.modules, "keyring.errors", errors)
    monkeypatch.setitem(sys.modules, "keyring.backends", backends)
    monkeypatch.setitem(sys.modules, "keyring.backends.fail", fail)
    return keyring


def test_keyring_store_round_trip_with_working_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_keyring(monkeypatch)
    store = KeyringTokenStore()
    assert store.get("anthropic_api_key") is None
    store.set("anthropic_api_key", "sk-a")
    assert store.get("anthropic_api_key") == "sk-a"
    store.delete("anthropic_api_key")
    # Deleting an absent entry stays a no-op.
    store.delete("anthropic_api_key")
    assert store.get("anthropic_api_key") is None


def test_keyring_store_rejects_fail_backend_at_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Headless Linux / WSL without a Secret Service: keyring falls back to
    # its "fail" backend. Construction reports it, before any prompt.
    _install_fake_keyring(monkeypatch, backend=_FakeFailKeyring())
    with pytest.raises(LLMError) as excinfo:
        KeyringTokenStore()
    message = str(excinfo.value)
    assert "OS keychain is not available" in message
    assert "no recommended keyring backend" in message


def test_keyring_store_maps_backend_init_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    boom = RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown")
    _install_fake_keyring(monkeypatch, get_keyring_error=boom)
    with pytest.raises(LLMError) as excinfo:
        KeyringTokenStore()
    assert "DBus" in str(excinfo.value)
    assert excinfo.value.__cause__ is boom


@pytest.mark.parametrize("operation", ["get", "set", "delete"])
def test_keyring_store_maps_runtime_keyring_errors(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    locked = _FakeKeyringError("Failed to unlock the collection!")
    _install_fake_keyring(monkeypatch, op_error=locked)
    store = KeyringTokenStore()
    with pytest.raises(LLMError) as excinfo:
        if operation == "get":
            store.get("anthropic_api_key")
        elif operation == "set":
            store.set("anthropic_api_key", "sk-a")
        else:
            store.delete("anthropic_api_key")
    assert "Failed to unlock the collection!" in str(excinfo.value)
    assert excinfo.value.__cause__ is locked


def test_keyring_store_lets_non_keyring_errors_through(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only keyring's own error family is translated; a programming error
    # must not be disguised as "keychain unavailable".
    _install_fake_keyring(monkeypatch, op_error=TypeError("bug"))
    store = KeyringTokenStore()
    with pytest.raises(TypeError):
        store.get("anthropic_api_key")
