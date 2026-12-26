"""Google OAuth 2.0 for a Web application client: login, token refresh, revocation.

Follows https://developers.google.com/identity/protocols/oauth2/web-server. PKCE is left out on
purpose: that page does not document it for web clients (Google recommends it for desktop clients).
The code is protected by the client secret, `state` and a loopback-only listener.

httpx errors carry the request (and so the secret) and JSON errors carry the response body, so
ghsync errors are always raised outside the `except` block that caught them.
"""
from __future__ import annotations

import getpass
import hmac
import logging
import re
import secrets
import socket
import socketserver
import threading
import time
import warnings
import webbrowser
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .credentials import (CLIENT_ID, CLIENT_SECRET, ENV_NAMES, GRANTED_SCOPES, REFRESH_EXPIRES_AT,
                          REFRESH_TOKEN, CredentialStore, env_shadows)
from .errors import ApiError, AuthError, NotAuthorizedError, ReauthRequiredError, ScopeError

log = logging.getLogger(__name__)

_PREFIX = "https://www.googleapis.com/auth/googlehealth."
SCOPES: tuple[str, ...] = (
    _PREFIX + "activity_and_fitness.readonly",
    _PREFIX + "health_metrics_and_measurements.readonly",
    _PREFIX + "sleep.readonly",
    _PREFIX + "nutrition.readonly",
)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
ISSUER = "https://accounts.google.com"
CONNECTIONS_URL = "https://myaccount.google.com/connections"

DEFAULT_PORT = 8765
CALLBACK_PATH = "/oauth2callback"
EARLY_REFRESH_SECONDS = 60
EXPIRES_SOON_SECONDS = 2 * 86400

_CLIENT_HINT = "Run: ghsync auth set-client"
_CLIENT_ERRORS = {"invalid_client", "unauthorized_client", "deleted_client"}
_KNOWN_ERRORS = _CLIENT_ERRORS | {
    "access_denied", "admin_policy_enforced", "client_user_mismatch", "invalid_grant",
    "invalid_request", "invalid_scope", "invalid_token", "org_internal", "redirect_uri_mismatch",
    "server_error", "temporarily_unavailable", "unsupported_grant_type",
}


# --- HTTP -------------------------------------------------------------------------------------

@contextmanager
def _client(http: httpx.Client | None):
    if http is not None:
        yield http
        return
    # trust_env=False: secrets never go through an environment proxy, and .netrc is not read.
    with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as own:
        yield own


def _post(http: httpx.Client, url: str, data: dict[str, str]) -> httpx.Response:
    try:
        # Secrets go in the body, never in the URL. Redirects are never followed.
        return http.post(url, data=data, follow_redirects=False)
    except httpx.RequestError:
        pass
    raise ApiError("Could not reach Google's sign-in service.", reason="network", retryable=True,
                   hint="Check the internet connection and try again.")


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


def _known_error(value: object) -> str:
    """Only fixed error names are ever repeated; anything else could be arbitrary text."""
    return value if isinstance(value, str) and value in _KNOWN_ERRORS else "unknown_error"


def _token_request(http: httpx.Client, data: dict[str, str]) -> dict:
    response = _post(http, TOKEN_URL, data)
    status, body = response.status_code, _json(response)
    if status == 200:
        if not isinstance(body.get("access_token"), str) or not body["access_token"]:
            raise ApiError("Google's token response was not usable.", status=status,
                           reason="bad_response")
        return body
    error = _known_error(body.get("error"))
    if status in (408, 429) or status >= 500:
        raise ApiError(f"Google's sign-in service is unavailable (HTTP {status}).",
                       status=status, reason=error, retryable=True)
    if error == "invalid_grant":
        raise ReauthRequiredError("Google no longer accepts the saved authorization.")
    if error in _CLIENT_ERRORS:
        raise AuthError(f"Google rejected the OAuth client ({error}).", hint=_CLIENT_HINT)
    raise ApiError(f"Google's sign-in service refused the request (HTTP {status}, {error}).",
                   status=status, reason=error)


# --- scopes -----------------------------------------------------------------------------------

def _check_scopes(raw: object) -> frozenset[str]:
    """The granted scopes. Refuses anything beyond the four read-only ones, or none at all."""
    granted = frozenset(raw.split()) if isinstance(raw, str) else frozenset()
    extra = granted - set(SCOPES)
    if extra:
        named = sorted(s for s in extra
                       if re.fullmatch(r"https://www\.googleapis\.com/auth/[a-z_.]{1,80}", s))
        detail = ", ".join(named) or "unrecognized names"
        raise ScopeError(f"Google granted access beyond ghsync's four read-only scopes: {detail}.",
                         hint=f"Remove ghsync at {CONNECTIONS_URL}, then run: ghsync auth login")
    if not granted:
        raise ScopeError("Google did not report any granted ghsync permission.",
                         hint="Run ghsync auth login and tick the permissions on Google's page.")
    return granted


def _positive_int(value: object) -> int | None:
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 else None


def _expiry_warning(seconds: int) -> str:
    return (f"This Google sign-in expires in about {max(1, round(seconds / 86400))} day(s). That "
            "usually means the Google Cloud app is still in Testing, where sign-ins last 7 days. "
            "See docs/GOOGLE_CLOUD_SETUP.md, then run ghsync auth login again.")


def _require(store: CredentialStore, name: str) -> str:
    value = store.get(name)
    if not value:
        if name == REFRESH_TOKEN:
            raise NotAuthorizedError("ghsync is not connected to Google Health yet.")
        raise NotAuthorizedError("The Google OAuth client is not set up yet.", hint=_CLIENT_HINT)
    return value


# --- access tokens ----------------------------------------------------------------------------

class TokenProvider:
    """Access tokens, kept in memory only. Safe to share between threads."""

    def __init__(self, store: CredentialStore, http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time):
        self._store = store
        self._http = http
        self._clock = clock
        self._lock = threading.Lock()
        self._access: str | None = None
        self._expires_at = 0.0
        self._generation = 0
        self._scopes: frozenset[str] | None = None
        self._rejected: str | None = None  # refresh token Google answered invalid_grant to
        self._rotated: tuple[str, str] | None = None  # (stored value, its replacement)
        self._warned = False

    def __repr__(self) -> str:
        return "TokenProvider(<redacted>)"

    def access_token(self, force_refresh: bool = False) -> str:
        seen = self._generation
        with self._lock:
            fresh = self._access and self._clock() < self._expires_at - EARLY_REFRESH_SECONDS
            # If another thread refreshed while this one waited, its token is new enough.
            if fresh and (not force_refresh or self._generation != seen):
                return self._access  # type: ignore[return-value]
            return self._refresh()

    def granted_scopes(self) -> frozenset[str]:
        """Scopes from the last login or refresh. Makes no request; empty when unknown."""
        if self._scopes is not None:
            return self._scopes
        return frozenset((self._store.get(GRANTED_SCOPES) or "").split()) & frozenset(SCOPES)

    def _refresh(self) -> str:
        self._access = None
        client_id = _require(self._store, CLIENT_ID)
        client_secret = _require(self._store, CLIENT_SECRET)
        stored = token = _require(self._store, REFRESH_TOKEN)
        if self._rotated and self._rotated[0] == stored:
            token = self._rotated[1]
        if token == self._rejected:
            raise ReauthRequiredError("Google no longer accepts the saved authorization.")
        try:
            with _client(self._http) as http:
                body = _token_request(http, {
                    "client_id": client_id, "client_secret": client_secret,
                    "refresh_token": token, "grant_type": "refresh_token"})
        except ReauthRequiredError:
            self._rejected = token
            raise
        # A refresh response without `scope` means the scopes are unchanged (RFC 6749, 5.1).
        scopes = _check_scopes(body.get("scope") or self._store.get(GRANTED_SCOPES))
        now = self._clock()
        self._save_rotation(stored, token, body.get("refresh_token"))
        self._note_expiry(now, _positive_int(body.get("refresh_token_expires_in")))
        self._scopes = scopes
        self._access = body["access_token"]
        self._expires_at = now + (_positive_int(body.get("expires_in")) or 300)
        self._generation += 1
        return self._access

    def _save_rotation(self, stored: str, used: str, new: object) -> None:
        if not isinstance(new, str) or not new or new == used:
            return
        self._rotated = (stored, new)
        try:
            if self._store.get(REFRESH_TOKEN) != stored:
                return  # a login elsewhere saved a newer grant; keep that one
            self._store.set(REFRESH_TOKEN, new)
            saved = self._store.get(REFRESH_TOKEN) == new
        except AuthError:
            saved = False
        if not saved:
            log.warning("Google replaced the refresh token but it could not be saved for the next "
                        "run. Unset %s if it is set, then run: ghsync auth login",
                        ENV_NAMES[REFRESH_TOKEN])

    def _note_expiry(self, now: float, seconds: int | None) -> None:
        if seconds is None:
            return
        try:
            if not env_shadows(self._store, REFRESH_TOKEN):
                self._store.set(REFRESH_EXPIRES_AT, str(int(now + seconds)))
        except AuthError:
            pass  # informational only
        if not self._warned:
            self._warned = True
            log.warning("%s", _expiry_warning(seconds))


# --- login ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class LoginResult:
    """Outcome of a login. Holds no secrets."""
    granted: frozenset[str]
    missing: frozenset[str]
    expires_in_days: float | None = None  # set when Google put a time limit on the grant
    warnings: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing


class _Handler(BaseHTTPRequestHandler):
    timeout = 10
    server: _Listener

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == CALLBACK_PATH and not _state_matches(url.query, self.server.state):
            # Any web page can request this address, so a stray request must not end the login.
            self.server.mismatched = True
            self._reply(400, "This request does not match the sign-in in progress.")
        elif url.path == CALLBACK_PATH and self.server.claim():
            self.server.query = url.query
            try:
                # Google advises redirecting so the code does not stay in the address bar.
                self._reply(303, "", location="/done")
            finally:
                self.server.received.set()
        elif url.path == "/done":
            self._reply(200, "ghsync received Google's answer. Close this tab and go back to the "
                             "terminal to see the result.")
            self.server.page_shown.set()
        else:
            self._reply(404, "Nothing here.")

    def _reply(self, status: int, text: str, location: str | None = None) -> None:
        body = f"<!doctype html><meta charset=utf-8><title>ghsync</title><p>{text}</p>".encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None) -> None:
        # The stock page repeats the request line, which can contain the code.
        self.close_connection = True
        self._reply(int(code), "Request not accepted.")

    def version_string(self) -> str:
        return "ghsync"

    def log_message(self, format, *args) -> None:
        pass  # the request line contains the authorization code


class _Listener(socketserver.ThreadingTCPServer):
    """Accepts one OAuth callback, the one carrying `state`, on 127.0.0.1 only."""
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(self, port: int, state: str):
        self.state = state
        self.mismatched = False
        self.query: str | None = None
        self.received = threading.Event()
        self.page_shown = threading.Event()
        self._claim = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)

    def claim(self) -> bool:
        return self._claim.acquire(blocking=False)

    def handle_error(self, request, client_address) -> None:
        pass  # the default prints a traceback


def _ipv6_loopback_in_use(port: int) -> bool:
    try:
        socket.create_connection(("::1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


@contextmanager
def _listen(port: int, state: str):
    server = None
    # Browsers may try ::1 before 127.0.0.1, so another program there would receive the callback.
    if not (port and _ipv6_loopback_in_use(port)):
        try:
            server = _Listener(port, state)
        except OSError:
            pass
    if server is None:
        raise AuthError(f"Port {port} on this computer is already in use.",
                        hint="Close the program using it (or another ghsync login) and retry.")
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _authorization_url(client_id: str, redirect_uri: str, state: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })


def _state_matches(query: str, state: str) -> bool:
    values = parse_qs(query, keep_blank_values=True).get("state", [])
    return len(values) == 1 and hmac.compare_digest(values[0].encode("utf-8", "replace"),
                                                    state.encode())


def _code_from_callback(query: str) -> str:
    """The code from a callback whose state the listener has already checked."""
    params = parse_qs(query, keep_blank_values=True)

    def single(name: str) -> str:
        values = params.get(name, [])
        return values[0] if len(values) == 1 else ""

    if "iss" in params and single("iss") != ISSUER:
        raise AuthError("The sign-in response did not come from Google, so it was ignored.",
                        hint="Run: ghsync auth login")
    if "error" in params:
        error = _known_error(single("error"))
        if error == "access_denied":
            raise AuthError("Access was not granted on Google's page. Nothing was saved.",
                            hint="Run ghsync auth login to try again.")
        raise AuthError(f"Google could not complete the sign-in ({error}).",
                        hint="Check the steps in docs/GOOGLE_CLOUD_SETUP.md.")
    code = single("code")
    if not code:
        raise AuthError("Google's sign-in response had no authorization code.",
                        hint="Run: ghsync auth login")
    return code


def login(store: CredentialStore, *, open_browser: bool = True, port: int = DEFAULT_PORT,
          timeout: float = 300, http: httpx.Client | None = None,
          clock: Callable[[], float] = time.time,
          browser: Callable[[str], bool] = webbrowser.open,
          echo: Callable[[str], object] = print) -> LoginResult:
    """Run the consent flow and save the refresh token.

    The caller should check `users/me/identity` afterwards. An existing authorization is left
    alone unless Google's answer passes every check.
    """
    client_id = _require(store, CLIENT_ID)
    client_secret = _require(store, CLIENT_SECRET)
    if env_shadows(store, REFRESH_TOKEN):
        raise AuthError(f"{ENV_NAMES[REFRESH_TOKEN]} is set and would override a new login.",
                        hint=f"Unset {ENV_NAMES[REFRESH_TOKEN]}, then run: ghsync auth login")
    store.get(REFRESH_TOKEN)  # an unusable keychain should fail before the browser opens

    state = secrets.token_urlsafe(32)
    with _listen(port, state) as server:
        redirect_uri = f"http://localhost:{server.server_address[1]}{CALLBACK_PATH}"
        url = _authorization_url(client_id, redirect_uri, state)
        try:
            opened = open_browser and browser(url)
        except Exception:  # webbrowser backends can raise anything; the printed URL still works
            opened = False
        echo("Continue in your browser." if opened
             else f"Open this address in a browser on this computer:\n{url}")
        if not server.received.wait(timeout):
            if server.mismatched:
                raise AuthError("The only sign-in responses that arrived did not match this login "
                                "attempt (state mismatch), so they were ignored. Nothing was saved.",
                                hint="Run ghsync auth login and use the page it opens.")
            raise AuthError("No sign-in response arrived in time. Nothing was saved.",
                            hint="Run: ghsync auth login")
        server.page_shown.wait(2)
        query = server.query or ""
    code = _code_from_callback(query)

    body = None
    try:
        with _client(http) as client:
            body = _token_request(client, {
                "client_id": client_id, "client_secret": client_secret, "code": code,
                "grant_type": "authorization_code", "redirect_uri": redirect_uri})
    except ReauthRequiredError:
        pass
    if body is None:
        raise ReauthRequiredError("Google did not accept the authorization code (used or expired).")

    granted = _check_scopes(body.get("scope"))
    refresh_token = body.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise AuthError("Google did not return a refresh token, so nightly runs could not work. "
                        "Nothing was saved.",
                        hint=f"Remove ghsync at {CONNECTIONS_URL}, then run: ghsync auth login")

    seconds = _positive_int(body.get("refresh_token_expires_in"))
    store.set(REFRESH_TOKEN, refresh_token)
    store.set(GRANTED_SCOPES, " ".join(sorted(granted)))
    if seconds:
        store.set(REFRESH_EXPIRES_AT, str(int(clock() + seconds)))
    else:
        store.delete(REFRESH_EXPIRES_AT)

    missing = frozenset(SCOPES) - granted
    notes = []
    if missing:
        names = ", ".join(sorted(s.removeprefix(_PREFIX) for s in missing))
        notes.append(f"Not granted: {names}. Those fields stay empty. Run ghsync auth login again "
                     "to add them.")
    if seconds:
        notes.append(_expiry_warning(seconds))
    return LoginResult(granted, missing, round(seconds / 86400, 1) if seconds else None,
                       tuple(notes))


# --- client setup, revocation, status ---------------------------------------------------------

def set_client_interactive(store: CredentialStore, *,
                           prompt: Callable[[str], str] = getpass.getpass,
                           echo: Callable[[str], object] = print) -> None:
    """Ask for the OAuth client with hidden input and save it in the keychain."""
    client_id = client_secret = None
    try:
        with warnings.catch_warnings():
            # getpass falls back to visible input when there is no terminal; refuse that.
            warnings.simplefilter("error", getpass.GetPassWarning)
            client_id = prompt("Client ID (hidden while you paste): ").strip()
            client_secret = prompt("Client secret (hidden while you paste): ").strip()
    except (getpass.GetPassWarning, EOFError):
        pass
    if client_id is None or client_secret is None:
        raise AuthError("Input cannot be hidden here, so nothing was saved.",
                        hint="Run ghsync auth set-client directly in the Terminal app.")
    save_client(store, client_id, client_secret)
    echo("Client saved in the keychain. Next, run: ghsync auth login")


def save_client(store: CredentialStore, client_id: str, client_secret: str) -> None:
    """Check and save the OAuth client. A different client drops the old sign-in."""
    for name in (CLIENT_ID, CLIENT_SECRET):
        if env_shadows(store, name):
            raise AuthError(f"{ENV_NAMES[name]} is set and would override the saved client.",
                            hint=f"Unset {ENV_NAMES[name]} and try again.")
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", client_id):
        raise AuthError("That does not look like a Google client ID. Nothing was saved.",
                        hint="It ends in .apps.googleusercontent.com")
    if not re.fullmatch(r"[\x21-\x7e]{8,}", client_secret) or client_secret == client_id:
        raise AuthError("That does not look like a client secret. Nothing was saved.")

    if store.get(CLIENT_ID) != client_id:
        # A refresh token only works with the client it was issued to.
        for name in (REFRESH_TOKEN, GRANTED_SCOPES, REFRESH_EXPIRES_AT):
            store.delete(name)
    store.set(CLIENT_ID, client_id)
    store.set(CLIENT_SECRET, client_secret)


def revoke(store: CredentialStore, *, http: httpx.Client | None = None) -> None:
    """Withdraw Google's grant, then forget it locally. The OAuth client stays saved.

    If Google cannot be reached the token is kept, so the command can be run again.
    """
    token = _require(store, REFRESH_TOKEN)
    with _client(http) as client:
        response = _post(client, REVOKE_URL, {"token": token})
    status = response.status_code
    # invalid_token means the token is already revoked or expired (RFC 6749 style error body).
    if status != 200 and _known_error(_json(response).get("error")) != "invalid_token":
        raise ApiError(f"Google did not confirm the revocation (HTTP {status}).", status=status,
                       retryable=status in (408, 429) or status >= 500,
                       hint=f"Try again, or remove ghsync at {CONNECTIONS_URL}")
    from_env = env_shadows(store, REFRESH_TOKEN)
    try:
        for name in (REFRESH_TOKEN, GRANTED_SCOPES, REFRESH_EXPIRES_AT):
            store.delete(name)
    except AuthError:
        if not from_env:
            raise
        log.warning("Access is revoked, but the keychain could not be checked for an old sign-in.")
    if from_env:
        log.warning("Access is revoked, but %s is still set. Unset it.", ENV_NAMES[REFRESH_TOKEN])


def auth_status(store: CredentialStore, *, clock: Callable[[], float] = time.time) -> dict:
    """What is stored, as booleans and scope names. Makes no request.

    The scope lists are None when unknown (never signed in, or a token supplied by environment).
    Raises AuthError when a value is needed from the keychain and it cannot be read.
    """
    stored = bool(store.get(REFRESH_TOKEN))
    raw = store.get(GRANTED_SCOPES) if stored else None
    granted = set(raw.split()) if raw else None
    expires_at = _positive_int(store.get(REFRESH_EXPIRES_AT)) if stored else None
    left = expires_at - clock() if expires_at else None
    return {
        "client_configured": bool(store.get(CLIENT_ID) and store.get(CLIENT_SECRET)),
        "refresh_token_stored": stored,
        "granted_scopes": None if granted is None else [s for s in SCOPES if s in granted],
        "missing_scopes": None if granted is None else [s for s in SCOPES if s not in granted],
        "sign_in_time_limited": left is not None,  # usually: the Cloud app is still in Testing
        "sign_in_expires_soon": left is not None and left < EXPIRES_SOON_SECONDS,
        "sign_in_expired": left is not None and left <= 0,
    }
