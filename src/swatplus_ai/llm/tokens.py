"""Secret storage for LLM credentials.

Two implementations ship:

- :class:`MemoryTokenStore` — ephemeral dict, safe for tests and short-lived
  dev sessions where OS-keychain integration is not desired.
- :class:`KeyringTokenStore` — OS-keychain-backed (Windows Credential
  Manager, macOS Keychain, Linux Secret Service) via the ``keyring``
  package. Keyring is loaded lazily because it is an optional dependency:
  constructing the store without the package installed raises
  :class:`LLMError` with an install hint rather than failing at import.
  Runtime keychain failures (no usable backend on a headless Linux box or
  WSL, a locked or misconfigured keychain) are also re-raised as
  :class:`LLMError`, so callers handle one exception type.

Both stores share the same small protocol (``get`` / ``set`` / ``delete``
keyed by string), so every credential lives in one place. API keys are
stored under one key per provider: ``<provider>_api_key``.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Protocol, runtime_checkable

from swatplus_ai.llm.interface import LLMError

_SERVICE_NAME = "swatplus-ai"

_KEYRING_INSTALL_HINT = (
    "KeyringTokenStore requires the optional 'keyring' package. "
    "Install it with:  pip install 'swatplus-studio[secrets]'  "
    "(or directly:  pip install keyring)."
)

_KEYCHAIN_UNAVAILABLE_HINT = (
    "The OS keychain is not available ({detail}). On a headless Linux box or "
    "WSL, install and unlock a Secret Service provider (e.g. gnome-keyring), "
    "or configure another keyring backend; see https://pypi.org/project/keyring/."
)


def _unavailable(cause: BaseException | str) -> LLMError:
    if isinstance(cause, str):
        detail = cause
    else:
        detail = f"{type(cause).__name__}: {cause}" if str(cause) else type(cause).__name__
    return LLMError(_KEYCHAIN_UNAVAILABLE_HINT.format(detail=detail))


@runtime_checkable
class TokenStore(Protocol):
    """Minimum persistence surface for credentials."""

    def get(self, key: str) -> str | None:
        """Return the stored value for ``key`` or ``None`` if unset."""
        ...

    def set(self, key: str, value: str) -> None:
        """Overwrite the stored value for ``key``."""
        ...

    def delete(self, key: str) -> None:
        """Remove ``key`` if present. No-op when absent."""
        ...


class MemoryTokenStore:
    """In-process token store. Values live only for the lifetime of this object."""

    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> None:
        self._data.pop(key, None)


class KeyringTokenStore:
    """OS-keychain-backed token store.

    ``keyring`` is imported lazily so the rest of the LLM package works
    without the optional dependency installed. If ``keyring`` is missing,
    constructing this store raises :class:`LLMError` with the install hint.

    Construction also resolves the active keyring backend, so a machine
    without a usable keychain fails here, before ``config set-key`` asks
    for a secret, rather than on the first read. Any later
    ``keyring.errors.KeyringError`` from ``get`` / ``set`` / ``delete`` is
    re-raised as :class:`LLMError` too.
    """

    def __init__(self, service: str = _SERVICE_NAME) -> None:
        self._service = service
        try:
            import keyring
        except ImportError as exc:  # pragma: no cover - tested via monkeypatch
            raise LLMError(_KEYRING_INSTALL_HINT) from exc
        try:
            from keyring.backends import fail

            backend = keyring.get_keyring()
        except Exception as exc:
            # Backend discovery runs third-party plugin code (DBus, config
            # files, entry points); any failure there means "no keychain".
            raise _unavailable(exc) from exc
        if isinstance(backend, fail.Keyring):
            # keyring's last-resort backend: every call would raise
            # ``NoKeyringError``. Report it now with the remediation hint.
            raise _unavailable("no recommended keyring backend was found")

    @contextlib.contextmanager
    def _keychain_errors(self) -> Iterator[None]:
        from keyring.errors import KeyringError

        try:
            yield
        except KeyringError as exc:
            raise _unavailable(exc) from exc

    def get(self, key: str) -> str | None:
        import keyring

        with self._keychain_errors():
            value: str | None = keyring.get_password(self._service, key)
        return value

    def set(self, key: str, value: str) -> None:
        import keyring

        with self._keychain_errors():
            keyring.set_password(self._service, key, value)

    def delete(self, key: str) -> None:
        import keyring
        from keyring.errors import PasswordDeleteError

        # Deleting an absent entry is a no-op by contract. ``PasswordDeleteError``
        # is a ``KeyringError``, so it is suppressed before the mapping applies.
        with self._keychain_errors(), contextlib.suppress(PasswordDeleteError):
            keyring.delete_password(self._service, key)
