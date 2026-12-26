"""Auth tests. Every value is fake; no request leaves the machine."""
import getpass
import http.client
import logging
import threading
import traceback
import warnings
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import keyring
import keyring.backends.chainer
import keyring.backends.fail
import keyring.backends.null
import pytest

from ghsync import auth, credentials
from ghsync.auth import SCOPES, TokenProvider
from ghsync.credentials import EnvFirstStore, KeychainStore, MemoryStore
from ghsync.errors import (ApiError, AuthError, GhsyncError, NotAuthorizedError,
                           ReauthRequiredError, ScopeError)

CLIENT = "fake-client.apps.googleusercontent.com"
SECRET = "fake-secret-SENTINEL"
REFRESH = "fake-refresh-SENTINEL"
ACCESS = "fake-access-SENTINEL"
CODE = "fake-code-SENTINEL"
ALL = " ".join(SCOPES)
WRITE = "https://www.googleapis.com/auth/googlehealth.sleep.writeonly"


def client_store(**extra):
    return MemoryStore({"client_id": CLIENT, "client_secret": SECRET, **extra})


def authorized_store(**extra):
    return client_store(**{"refresh_token": REFRESH, "granted_scopes": ALL, **extra})


def token_body(**changes):
    body = {"access_token": ACCESS, "expires_in": 3599, "scope": ALL, "token_type": "Bearer"}
    body.update(changes)
    return {k: v for k, v in body.items() if v is not None}


class Google:
    """Scripted token endpoint. Each reply is a dict, (status, dict), Response or exception."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.http = httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=body)

    def form(self, index=-1):
        return {k: v[0] for k, v in parse_qs(self.requests[index].content.decode()).items()}


class Clock:
    now = 1_930_000_000.0

    def __call__(self):
        return self.now


def everything(error):
    """All text reachable from an exception, including any chained one."""
    parts = []
    while error is not None:
        parts += [str(error), repr(error), repr(getattr(error, "__dict__", ""))]
        parts += traceback.format_exception(error)
        error = error.__cause__ or error.__context__
    return "\n".join(parts)


def assert_clean(text):
    assert "SENTINEL" not in text


class Browser:
    """Plays the user's browser against the real loopback listener."""

    def __init__(self, **params):
        self.params = params
        self.pages = []

    def __call__(self, url):
        self.url = url
        self.asked = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        threading.Thread(target=self._visit, daemon=True).start()
        return True

    def _visit(self):
        params = {"state": self.asked["state"], "iss": auth.ISSUER, **self.params}
        params = {k: v for k, v in params.items() if v is not None}
        port = urlsplit(self.asked["redirect_uri"]).port
        # http.client, because httpx would log this side's URL and hide a leak on ghsync's side.
        for path in ("/favicon.ico", "/oauth2callback?" + urlencode(params), "/done"):
            self.pages.append(raw_request(port, "GET", path))


def run_login(store, google, browser=None, timeout=5, **kwargs):
    echoed = []
    browser = browser or Browser(code=CODE)
    result = auth.login(store, port=0, timeout=timeout, http=google.http, browser=browser,
                        echo=echoed.append, clock=Clock(), **kwargs)
    return result, browser, echoed


# --- login ---

def test_scopes_are_exactly_four_and_read_only():
    assert len(set(SCOPES)) == 4
    assert all(s.startswith("https://www.googleapis.com/auth/googlehealth.")
               and s.endswith(".readonly") for s in SCOPES)


def test_login_end_to_end(caplog, capfd):
    caplog.set_level(logging.DEBUG)
    store, google = client_store(), Google(token_body(refresh_token=REFRESH))
    result, browser, echoed = run_login(store, google)

    assert result.complete and result.granted == set(SCOPES)
    assert result.expires_in_days is None and result.warnings == ()
    assert store.get("refresh_token") == REFRESH

    asked = browser.asked
    assert browser.url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert asked["scope"].split() == list(SCOPES)
    assert (asked["access_type"], asked["prompt"], asked["response_type"]) == (
        "offline", "consent", "code")
    assert "include_granted_scopes" not in asked and "code_challenge" not in asked
    assert len(asked["state"]) >= 32

    assert str(google.requests[0].url) == "https://oauth2.googleapis.com/token"
    assert google.form() == {"client_id": CLIENT, "client_secret": SECRET, "code": CODE,
                             "grant_type": "authorization_code",
                             "redirect_uri": asked["redirect_uri"]}

    assert [response.status for response, _ in browser.pages] == [404, 303, 200]
    assert browser.pages[1][0].getheader("location") == "/done"
    assert browser.pages[2][0].getheader("cache-control") == "no-store"
    out, err = capfd.readouterr()
    assert_clean("".join(text for _, text in browser.pages) + "".join(echoed) + caplog.text + out + err)
    assert_clean(repr(result) + repr(store))


def test_production_redirect_uri(monkeypatch):
    seen = {}

    class Stop(BaseException):
        pass

    class FakeServer:
        server_address = ("127.0.0.1", 8765)

    class FakeListen:
        def __init__(self, port, state):
            seen["port"] = port

        def __enter__(self):
            return FakeServer()

        def __exit__(self, *args):
            return False

    def browser(url):
        seen["uri"] = parse_qs(urlsplit(url).query)["redirect_uri"][0]
        raise Stop

    monkeypatch.setattr(auth, "_listen", FakeListen)
    with pytest.raises(Stop):
        auth.login(client_store(), browser=browser)
    assert seen == {"port": 8765, "uri": "http://localhost:8765/oauth2callback"}


@pytest.mark.parametrize("params, text", [
    ({"code": CODE, "state": "fake-wrong"}, "state mismatch"),
    ({"code": CODE, "state": None}, "state mismatch"),
    ({"code": CODE, "state": "é"}, "state mismatch"),
    ({"error": "access_denied", "state": "fake-wrong"}, "state mismatch"),
    ({"error": "access_denied"}, "not granted"),
    ({"error": "SENTINEL"}, "unknown_error"),
    ({"code": CODE, "iss": "https://evil.example"}, "did not come from Google"),
    ({}, "no authorization code"),
])
def test_bad_callback_is_refused_without_an_exchange(params, text):
    store, google = authorized_store(), Google(token_body())
    with pytest.raises(AuthError, match=text) as caught:
        # A mismatched state is ignored until the timeout, so keep that wait short.
        run_login(store, google, Browser(**params), timeout=0.5 if "mismatch" in text else 5)
    assert google.requests == []
    assert store.get("refresh_token") == REFRESH  # the earlier authorization survives
    assert_clean(everything(caught.value))


def test_partial_consent_is_kept_and_reported():
    store = client_store()
    google = Google(token_body(scope=SCOPES[0], refresh_token=REFRESH))
    result, _, _ = run_login(store, google)
    assert not result.complete
    assert result.granted == {SCOPES[0]} and result.missing == set(SCOPES[1:])
    assert "nutrition.readonly" in result.warnings[0]
    status = auth.auth_status(store)
    assert status["refresh_token_stored"] and status["missing_scopes"] == list(SCOPES[1:])


@pytest.mark.parametrize("scope", [ALL + " " + WRITE, WRITE, ALL + " openid", None, ""])
def test_unexpected_or_empty_grant_is_not_stored(scope):
    store = client_store()
    with pytest.raises(ScopeError) as caught:
        run_login(store, Google(token_body(scope=scope, refresh_token=REFRESH)))
    assert store.get("refresh_token") is None
    assert_clean(everything(caught.value))


def test_missing_refresh_token_is_refused():
    store = client_store()
    with pytest.raises(AuthError, match="refresh token"):
        run_login(store, Google(token_body()))
    assert store.get("refresh_token") is None and store.get("granted_scopes") is None


def test_used_code_is_reported():
    with pytest.raises(ReauthRequiredError, match="authorization code") as caught:
        run_login(client_store(), Google((400, {"error": "invalid_grant"})))
    assert_clean(everything(caught.value))


def test_testing_mode_expiry_is_flagged_then_cleared():
    store, clock = client_store(), Clock()
    google = Google(token_body(refresh_token=REFRESH, refresh_token_expires_in=604800))
    result, _, _ = run_login(store, google)
    assert result.expires_in_days == 7.0 and "Testing" in result.warnings[0]
    status = auth.auth_status(store, clock=clock)
    assert status["sign_in_time_limited"] and not status["sign_in_expires_soon"]
    clock.now += 6 * 86400
    assert auth.auth_status(store, clock=clock)["sign_in_expires_soon"]
    clock.now += 2 * 86400
    assert auth.auth_status(store, clock=clock)["sign_in_expired"]

    run_login(store, Google(token_body(refresh_token=REFRESH)))
    assert not auth.auth_status(store, clock=clock)["sign_in_time_limited"]


def test_login_times_out_and_prints_the_url_when_no_browser_opens():
    echoed = []
    with pytest.raises(AuthError, match="in time"):
        auth.login(client_store(), open_browser=False, port=0, timeout=0.05, echo=echoed.append)
    assert "https://accounts.google.com/" in echoed[0]
    assert_clean(echoed[0])


def test_login_needs_a_client_and_no_env_refresh_token():
    with pytest.raises(NotAuthorizedError) as caught:
        auth.login(MemoryStore())
    assert "set-client" in caught.value.hint
    store = EnvFirstStore(client_store(), {"GHSYNC_REFRESH_TOKEN": REFRESH})
    with pytest.raises(AuthError, match="GHSYNC_REFRESH_TOKEN") as caught:
        auth.login(store)
    assert_clean(everything(caught.value))


# --- loopback listener ---

def raw_request(port, method, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path)
    response = conn.getresponse()
    body = response.read().decode()
    conn.close()
    return response, body


def test_listener_is_loopback_only_and_takes_one_callback(capfd):
    with auth._listen(0, "a") as server:
        host, port = server.server_address
        assert host == "127.0.0.1"
        post, text = raw_request(port, "POST", f"/oauth2callback?code={CODE}")
        assert post.status == 501 and not server.received.is_set()
        assert_clean(text)
        for stray in ("", "?x=1", f"?state=b&code={CODE}", "?state=a&state=a"):
            refused, text = raw_request(port, "GET", "/oauth2callback" + stray)
            assert refused.status == 400 and not server.received.is_set()
            assert_clean(text)
        assert raw_request(port, "GET", "/oauth2callback?state=a")[0].status == 303
        assert raw_request(port, "GET", "/oauth2callback?state=a&code=second")[0].status == 404
        assert server.query == "state=a"
    with pytest.raises(OSError):
        raw_request(port, "GET", "/done")
    out, err = capfd.readouterr()
    assert out + err == ""


def test_busy_port_is_a_clear_error():
    with auth._listen(0, "a") as server:
        port = server.server_address[1]
        with pytest.raises(AuthError, match=f"Port {port}"):
            with auth._listen(port, "a"):
                pass


# --- refresh ---

def test_refresh_request_cache_and_early_expiry():
    clock, google = Clock(), Google(token_body())
    provider = TokenProvider(authorized_store(), google.http, clock)
    assert provider.access_token() == ACCESS == provider.access_token()
    assert len(google.requests) == 1
    assert google.form() == {"client_id": CLIENT, "client_secret": SECRET,
                             "refresh_token": REFRESH, "grant_type": "refresh_token"}
    clock.now += 3599 - 61
    provider.access_token()
    assert len(google.requests) == 1
    clock.now += 1
    provider.access_token()
    assert len(google.requests) == 2
    provider.access_token(force_refresh=True)
    assert len(google.requests) == 3


def test_invalid_grant_is_never_retried_until_a_new_login():
    store = authorized_store()
    google = Google((400, {"error": "invalid_grant", "error_description": "SENTINEL"}),
                    token_body())
    provider = TokenProvider(store, google.http, Clock())
    for _ in range(2):
        with pytest.raises(ReauthRequiredError) as caught:
            provider.access_token()
        assert_clean(everything(caught.value))
    assert len(google.requests) == 1
    store.set("refresh_token", "fake-new-refresh")
    assert provider.access_token() == ACCESS


@pytest.mark.parametrize("reply, retryable", [
    (httpx.ConnectError("SENTINEL"), True),
    (httpx.ReadTimeout("SENTINEL"), True),
    ((500, {"error": "SENTINEL"}), True),
    ((503, {}), True),
    ((429, {}), True),
    ((400, {"error": "invalid_request", "error_description": "SENTINEL"}), False),
    ((302, {}), False),
    (httpx.Response(200, text="SENTINEL not json"), False),
    ((200, {"token_type": "SENTINEL"}), False),
])
def test_transport_and_server_errors(reply, retryable, caplog):
    caplog.set_level(logging.DEBUG)
    google = Google(reply)
    provider = TokenProvider(authorized_store(), google.http, Clock())
    with pytest.raises(ApiError) as caught:
        provider.access_token()
    assert caught.value.retryable is retryable
    assert len(google.requests) == 1
    assert_clean(everything(caught.value) + caplog.text + repr(caught.value.to_dict()))


def test_bad_client_points_to_set_client():
    provider = TokenProvider(authorized_store(), Google((401, {"error": "invalid_client"})).http)
    with pytest.raises(AuthError) as caught:
        provider.access_token()
    assert "set-client" in caught.value.hint


def test_redirect_is_not_followed():
    google = Google(httpx.Response(307, headers={"location": "https://evil.example/"}))
    http = httpx.Client(transport=google.http._transport, follow_redirects=True)
    with pytest.raises(ApiError):
        TokenProvider(authorized_store(), http).access_token()
    assert len(google.requests) == 1


def test_missing_credentials_make_no_request():
    google = Google(token_body())
    for store in (MemoryStore(), client_store()):
        with pytest.raises(NotAuthorizedError):
            TokenProvider(store, google.http).access_token()
    assert google.requests == []


def test_refresh_rejects_a_write_scope():
    store = authorized_store()
    provider = TokenProvider(store, Google(token_body(scope=f"{ALL} {WRITE}",
                                                      refresh_token="fake-other")).http)
    with pytest.raises(ScopeError, match="writeonly"):
        provider.access_token()
    assert store.get("refresh_token") == REFRESH


def test_refresh_without_scope_uses_the_stored_ones():
    google = Google(token_body(scope=None))
    provider = TokenProvider(authorized_store(granted_scopes=SCOPES[2]), google.http)
    assert provider.granted_scopes() == {SCOPES[2]}
    provider.access_token()
    assert provider.granted_scopes() == {SCOPES[2]}
    with pytest.raises(ScopeError):  # nothing to check against
        TokenProvider(client_store(refresh_token=REFRESH), google.http).access_token()


def test_rotated_refresh_token_is_saved_and_used():
    store = authorized_store()
    google = Google(token_body(refresh_token="fake-rotated"), token_body())
    provider = TokenProvider(store, google.http, Clock())
    provider.access_token()
    assert store.get("refresh_token") == "fake-rotated"
    provider.access_token(force_refresh=True)
    assert google.form()["refresh_token"] == "fake-rotated"


def test_rotation_with_an_env_token_works_in_memory_and_warns(caplog):
    keychain = client_store(granted_scopes=ALL)
    store = EnvFirstStore(keychain, {"GHSYNC_REFRESH_TOKEN": REFRESH})
    google = Google(token_body(refresh_token="fake-rotated-SENTINEL"), token_body())
    provider = TokenProvider(store, google.http, Clock())
    provider.access_token()
    provider.access_token(force_refresh=True)
    assert google.form()["refresh_token"] == "fake-rotated-SENTINEL"
    assert "GHSYNC_REFRESH_TOKEN" in caplog.text
    assert_clean(caplog.text)


def test_refresh_expiry_is_recorded_and_warned_once(caplog):
    store, clock = authorized_store(), Clock()
    google = Google(token_body(refresh_token_expires_in=112154))
    provider = TokenProvider(store, google.http, clock)
    provider.access_token()
    provider.access_token(force_refresh=True)
    assert caplog.text.count("Testing") == 1
    assert auth.auth_status(store, clock=clock)["sign_in_expires_soon"]


def test_threads_share_one_refresh():
    entered, release = threading.Event(), threading.Event()
    calls, results = [], []

    def handle(request):
        calls.append(1)
        entered.set()
        release.wait(5)
        return httpx.Response(200, json=token_body())

    provider = TokenProvider(authorized_store(),
                             httpx.Client(transport=httpx.MockTransport(handle)), Clock())
    threads = [threading.Thread(target=lambda: results.append(provider.access_token(True)))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    assert entered.wait(5)
    # Let the others reach the lock before the first refresh completes.
    threading.Event().wait(0.2)
    release.set()
    for thread in threads:
        thread.join(5)
    assert results == [ACCESS] * 8 and len(calls) == 1


def test_provider_repr_is_redacted():
    provider = TokenProvider(authorized_store(), Google(token_body()).http)
    provider.access_token()
    assert_clean(repr(provider))


# --- revoke and client setup ---

@pytest.mark.parametrize("reply", [(200, {}), (400, {"error": "invalid_token"})])
def test_revoke_forgets_the_grant_but_keeps_the_client(reply):
    store, google = authorized_store(), Google(reply)
    auth.revoke(store, http=google.http)
    assert str(google.requests[0].url) == "https://oauth2.googleapis.com/revoke"
    assert google.form() == {"token": REFRESH}
    assert store.get("refresh_token") is None and store.get("client_id") == CLIENT


@pytest.mark.parametrize("reply, retryable", [
    (httpx.ConnectError("SENTINEL"), True), ((503, {}), True), ((400, {"error": "x"}), False)])
def test_failed_revoke_keeps_the_token(reply, retryable):
    store = authorized_store()
    with pytest.raises(ApiError) as caught:
        auth.revoke(store, http=Google(reply).http)
    assert caught.value.retryable is retryable and store.get("refresh_token") == REFRESH
    assert_clean(everything(caught.value))


def set_client(store, *answers):
    answers, echoed = list(answers), []
    auth.set_client_interactive(store, prompt=lambda _: answers.pop(0), echo=echoed.append)
    return "".join(echoed)


def test_set_client_saves_and_drops_the_old_grant_only_when_the_client_changes():
    store = authorized_store()
    assert_clean(set_client(store, f" {CLIENT}\n", SECRET))
    assert store.get("refresh_token") == REFRESH
    set_client(store, "fake-other.apps.googleusercontent.com", SECRET)
    assert store.get("refresh_token") is None and store.get("client_secret") == SECRET


@pytest.mark.parametrize("answers", [
    ("SENTINEL", SECRET), (CLIENT, ""), (CLIENT, "SENTINEL with spaces"), (CLIENT, CLIENT)])
def test_set_client_rejects_bad_input_without_repeating_it(answers):
    store = MemoryStore()
    with pytest.raises(AuthError) as caught:
        set_client(store, *answers)
    assert store.get("client_id") is None and store.get("client_secret") is None
    assert_clean(everything(caught.value))


def test_set_client_refuses_visible_input():
    def prompt(_):
        warnings.warn("echo", getpass.GetPassWarning)
        return SECRET

    with pytest.raises(AuthError, match="hidden"):
        auth.set_client_interactive(MemoryStore(), prompt=prompt)


def test_save_client_refuses_when_env_would_override():
    keychain = MemoryStore()
    store = EnvFirstStore(keychain, {"GHSYNC_CLIENT_ID": CLIENT})
    with pytest.raises(AuthError, match="GHSYNC_CLIENT_ID"):
        auth.save_client(store, CLIENT, SECRET)
    assert keychain.get("client_id") is None


def test_status_is_unknown_before_login():
    status = auth.auth_status(client_store())
    assert status["client_configured"] and not status["refresh_token_stored"]
    assert status["granted_scopes"] is None and status["missing_scopes"] is None


ENV = {"GHSYNC_CLIENT_ID": CLIENT, "GHSYNC_CLIENT_SECRET": SECRET, "GHSYNC_REFRESH_TOKEN": REFRESH}


@pytest.fixture
def no_keychain():
    before = keyring.get_keyring()
    keyring.set_keyring(keyring.backends.fail.Keyring())
    yield
    keyring.set_keyring(before)


def test_environment_only_works_without_a_keychain(no_keychain, caplog):
    store = EnvFirstStore(KeychainStore(), ENV)
    status = auth.auth_status(store)
    assert status["client_configured"] and status["refresh_token_stored"]
    assert status["granted_scopes"] is None and status["missing_scopes"] is None
    assert not status["sign_in_time_limited"]

    provider = TokenProvider(store, http=Google(token_body()).http)
    assert provider.granted_scopes() == frozenset()
    assert provider.access_token() == ACCESS
    assert provider.granted_scopes() == frozenset(SCOPES)

    # Scopes unknown on both sides: refuse, because read-only access cannot be confirmed.
    with pytest.raises(ScopeError):
        TokenProvider(store, http=Google(token_body(scope=None)).http).access_token()

    auth.revoke(store, http=Google({}).http)
    assert "GHSYNC_REFRESH_TOKEN" in caplog.text
    assert_clean(caplog.text)


def test_status_still_fails_when_a_needed_value_is_unreadable(no_keychain):
    env = {k: v for k, v in ENV.items() if k != "GHSYNC_CLIENT_SECRET"}
    with pytest.raises(AuthError):
        auth.auth_status(EnvFirstStore(KeychainStore(), env))


def test_keychain_details_are_not_applied_to_an_environment_token():
    keychain = authorized_store(refresh_token_expires_at="1")
    store = EnvFirstStore(keychain, ENV)
    status = auth.auth_status(store)
    assert status["granted_scopes"] is None and not status["sign_in_expired"]
    TokenProvider(store, http=Google(token_body(refresh_token_expires_in=600000)).http).access_token()
    assert keychain.get("refresh_token_expires_at") == "1"


def test_default_client_ignores_proxies_and_netrc(monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine oauth2.googleapis.com login fake password fake-SENTINEL\n")
    monkeypatch.setenv("NETRC", str(netrc))
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    sent = []

    def direct(self, request):  # only reached when no proxy transport is mounted
        sent.append((self, request))
        return httpx.Response(200, json=token_body())

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", direct)
    seen = []
    original = httpx.Client._transport_for_url

    def pick(self, url):
        transport = original(self, url)
        seen.append(transport is self._transport)
        return transport

    monkeypatch.setattr(httpx.Client, "_transport_for_url", pick)
    assert TokenProvider(authorized_store()).access_token() == ACCESS
    assert seen == [True]
    assert "authorization" not in sent[0][1].headers


# --- stores ---

def test_env_wins_is_read_only_and_ignores_blanks():
    fallback = MemoryStore({"client_secret": "fake-stored"})
    environ = {"GHSYNC_CLIENT_ID": CLIENT, "GHSYNC_CLIENT_SECRET": " "}
    store = EnvFirstStore(fallback, environ)
    assert store.get("client_id") == CLIENT and store.get("client_secret") == "fake-stored"
    store.set("client_id", "fake-new")
    assert store.get("client_id") == CLIENT and fallback.get("client_id") == "fake-new"
    assert environ["GHSYNC_CLIENT_ID"] == CLIENT
    assert CLIENT not in repr(store) and "fake-stored" not in repr(store)


class FakeKeychain:
    def __init__(self):
        self.data = {}

    def get_password(self, service, name):
        return self.data.get((service, name))

    def set_password(self, service, name, value):
        self.data[service, name] = value

    def delete_password(self, service, name):
        del self.data[service, name]


FakeKeychain.__module__ = "keyring.backends.macOS"


class PlaintextKeyring(FakeKeychain):
    pass


PlaintextKeyring.__module__ = "keyrings.alt.file"


def test_keychain_round_trip(monkeypatch):
    backend = FakeKeychain()
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)
    monkeypatch.delenv("GHSYNC_REFRESH_TOKEN", raising=False)
    store = credentials.default_store()
    store.delete("refresh_token")  # absent is fine
    store.set("refresh_token", REFRESH)
    assert backend.data == {("ghsync", "refresh_token"): REFRESH}
    assert store.get("refresh_token") == REFRESH
    assert_clean(repr(store))
    store.delete("refresh_token")
    assert store.get("refresh_token") is None


@pytest.mark.parametrize("backend", [
    keyring.backends.fail.Keyring(), keyring.backends.null.Keyring(), PlaintextKeyring()])
def test_insecure_backends_are_refused(monkeypatch, backend):
    monkeypatch.setattr(keyring, "get_keyring", lambda: backend)
    with pytest.raises(AuthError, match="No secure OS keychain") as caught:
        KeychainStore().set("refresh_token", REFRESH)
    assert_clean(everything(caught.value))


def test_chainer_never_falls_through_to_plaintext(monkeypatch):
    plain, secure = PlaintextKeyring(), FakeKeychain()
    members = [plain, secure]
    monkeypatch.setattr(keyring.backends.chainer.ChainerBackend, "backends", members)
    chainer = object.__new__(keyring.backends.chainer.ChainerBackend)
    monkeypatch.setattr(keyring, "get_keyring", lambda: chainer)
    KeychainStore().set("refresh_token", REFRESH)
    assert secure.data and not plain.data
    members.remove(secure)
    with pytest.raises(AuthError):
        KeychainStore().set("refresh_token", REFRESH)
    assert not plain.data


def test_keychain_failure_hides_the_cause(monkeypatch):
    class Locked(FakeKeychain):
        def set_password(self, service, name, value):
            raise RuntimeError(value)

    Locked.__module__ = "keyring.backends.macOS"
    monkeypatch.setattr(keyring, "get_keyring", Locked)
    with pytest.raises(GhsyncError, match="refused to save") as caught:
        KeychainStore().set("refresh_token", REFRESH)
    assert_clean(everything(caught.value))
