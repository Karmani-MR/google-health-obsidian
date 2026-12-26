"""Error types. Messages must never contain tokens, secrets, response bodies or health values."""
from __future__ import annotations


class GhsyncError(Exception):
    """Base class. `code` is stable and machine readable; `hint` says what to do next."""

    code = "error"
    hint = ""

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        if hint is not None:
            self.hint = hint

    def to_dict(self) -> dict:
        return {"code": self.code, "message": str(self), "hint": self.hint}


class ConfigError(GhsyncError):
    code = "config_error"


class InvalidDateError(GhsyncError):
    code = "invalid_date"


class AuthError(GhsyncError):
    """Credentials missing or unusable."""
    code = "auth_error"


class NotAuthorizedError(AuthError):
    """No client credentials or no refresh token stored yet."""
    code = "not_authorized"
    hint = "Run: ghsync auth login"


class ReauthRequiredError(AuthError):
    """Refresh token revoked or expired (invalid_grant). Never retried."""
    code = "reauth_required"
    hint = "Run: ghsync auth login"


class ScopeError(AuthError):
    """Granted scopes contain something outside the four read-only scopes."""
    code = "scope_error"


class ReadOnlyViolation(GhsyncError):
    """Code tried to make a request that is not on the read-only allowlist."""
    code = "read_only_violation"


class ApiError(GhsyncError):
    """Google Health API returned an error. Carries status/reason only, never the body."""
    code = "api_error"

    def __init__(self, message: str, *, status: int | None = None, reason: str = "",
                 retryable: bool = False, hint: str | None = None):
        super().__init__(message, hint=hint)
        self.status = status
        self.reason = reason
        self.retryable = retryable


class MissingScopeError(ApiError):
    """403 for a data type whose scope was not granted. Degrade, do not crash."""
    code = "missing_scope"


class AccountNotLinkedError(ApiError):
    code = "account_not_linked"
    hint = "Open the Google Health app and sign in with the same personal Google Account, then retry."


class VaultUnavailableError(GhsyncError):
    code = "vault_unavailable"
    hint = "The dates stay queued and are written on the next run once the vault is reachable."


class NoteError(GhsyncError):
    """An existing note cannot be merged safely (e.g. broken frontmatter). Note is left untouched."""
    code = "note_error"


class NoteConflictError(NoteError):
    """The note changed on disk while it was being merged."""
    code = "note_conflict"


class LockedError(GhsyncError):
    code = "locked"
    hint = "Another ghsync run is in progress."
