"""Where secrets live: environment variables first (read-only), then the OS keychain.

Nothing here writes a secret to a file, and no exception or repr contains a stored value.
"""
from __future__ import annotations

import os
from typing import Protocol

from .errors import AuthError

SERVICE = "ghsync"

CLIENT_ID = "client_id"
CLIENT_SECRET = "client_secret"
REFRESH_TOKEN = "refresh_token"
# Not secret, but kept next to the token they describe.
GRANTED_SCOPES = "granted_scopes"
REFRESH_EXPIRES_AT = "refresh_token_expires_at"
_TOKEN_DETAILS = {GRANTED_SCOPES, REFRESH_EXPIRES_AT}

ENV_NAMES = {
    CLIENT_ID: "GHSYNC_CLIENT_ID",
    CLIENT_SECRET: "GHSYNC_CLIENT_SECRET",
    REFRESH_TOKEN: "GHSYNC_REFRESH_TOKEN",
}

# An allowlist, so plaintext, null, fail and unknown third-party backends are all refused.
_SECURE_BACKENDS = {
    "keyring.backends.macOS",
    "keyring.backends.SecretService",
    "keyring.backends.libsecret",
    "keyring.backends.kwallet",
    "keyring.backends.Windows",
}


class CredentialStore(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, value: str) -> None: ...
    def delete(self, name: str) -> None: ...


class MemoryStore:
    """For tests. Nothing is persisted."""

    def __init__(self, values: dict[str, str] | None = None):
        self._values = dict(values or {})

    def get(self, name: str) -> str | None:
        return self._values.get(name)

    def set(self, name: str, value: str) -> None:
        self._values[name] = value

    def delete(self, name: str) -> None:
        self._values.pop(name, None)

    def __repr__(self) -> str:
        return "MemoryStore(<redacted>)"


def _secure_backend():
    """The active keyring backend, or AuthError when it is not a real OS keychain."""
    import keyring

    try:
        backend = keyring.get_keyring()
    except Exception:  # a broken PYTHON_KEYRING_BACKEND or keyringrc.cfg can raise anything
        backend = None
    # The chainer would fall through to a plaintext backend, so pick its secure member directly.
    candidates = (list(backend.backends)
                  if type(backend).__module__ == "keyring.backends.chainer" else [backend])
    for candidate in candidates:
        if type(candidate).__module__ in _SECURE_BACKENDS:
            return candidate
    raise AuthError("No secure OS keychain is available, so ghsync will not store credentials.",
                    hint="On a Mac, run ghsync as your normal logged-in user and check that "
                         "PYTHON_KEYRING_BACKEND is not set.")


class KeychainStore:
    """The OS keychain (macOS Keychain). The backend is checked on first use."""

    def __init__(self, service: str = SERVICE):
        self._service = service
        self._backend = None

    def _call(self, action: str, method: str, *args):
        if self._backend is None:
            self._backend = _secure_backend()
        try:
            return getattr(self._backend, method)(self._service, *args)
        except Exception:
            pass
        # Raised outside the except block so the original error is not attached.
        raise AuthError(f"The OS keychain refused to {action} a ghsync credential.",
                        hint="Unlock the login keychain, allow access when asked, and retry.")

    def get(self, name: str) -> str | None:
        return self._call("read", "get_password", name) or None

    def set(self, name: str, value: str) -> None:
        self._call("save", "set_password", name, value)

    def delete(self, name: str) -> None:
        if self.get(name) is not None:  # backends raise when there is nothing to delete
            self._call("delete", "delete_password", name)

    def __repr__(self) -> str:
        return f"KeychainStore(service={self._service!r})"


class EnvFirstStore:
    """Environment values win and are read-only. Writes and deletes go to `fallback`."""

    def __init__(self, fallback: CredentialStore, environ=None):
        self._fallback = fallback
        self._environ = os.environ if environ is None else environ

    def is_env(self, name: str) -> bool:
        return bool(self._environ.get(ENV_NAMES.get(name, ""), "").strip())

    def get(self, name: str) -> str | None:
        if self.is_env(name):
            return self._environ[ENV_NAMES[name]].strip()
        if name in _TOKEN_DETAILS and self.is_env(REFRESH_TOKEN):
            return None  # the keychain's details describe its own token, not the environment's
        return self._fallback.get(name)

    def set(self, name: str, value: str) -> None:
        self._fallback.set(name, value)

    def delete(self, name: str) -> None:
        self._fallback.delete(name)

    def __repr__(self) -> str:
        return f"EnvFirstStore({self._fallback!r})"


def default_store() -> CredentialStore:
    return EnvFirstStore(KeychainStore())


def env_shadows(store: CredentialStore, name: str) -> bool:
    """True when an environment variable would hide a newly saved value."""
    check = getattr(store, "is_env", None)
    return bool(check and check(name))
