"""HTTP behaviour: the read-only guard, paging, chunking, error mapping, and that nothing leaks."""
import json
import traceback
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from ghsync.client import HealthClient, check_read_only
from ghsync.errors import (
    AccountNotLinkedError, ApiError, ConfigError, MissingScopeError, ReadOnlyViolation, ReauthRequiredError,
)

API = Path(__file__).parent / "fixtures" / "api"
ROOT = "https://health.googleapis.com/v4/users/me"
TOKEN = "fake-CANARY-access"
BODY = "fake-CANARY-body"
START = date(2031, 1, 1)


class Tokens:
    def __init__(self):
        self.forced = 0

    def access_token(self, force_refresh=False):
        self.forced += force_refresh
        return f"{TOKEN}-{self.forced}"


class Setup:
    def __init__(self, handler, **kw):
        self.requests, self.sleeps, self.tokens = [], [], Tokens()

        def handle(request):
            self.requests.append(request)
            return handler(request)
        self.client = HealthClient(self.tokens, http=httpx.Client(transport=httpx.MockTransport(handle)),
                                   sleep=self.sleeps.append, rng=lambda: 0.5, **kw)

    def bodies(self):
        return [json.loads(r.content) for r in self.requests]


def replies(*responses):
    queue = list(responses)
    return lambda _: queue.pop(0) if len(queue) > 1 else queue[0]


def fixture(name, status=None):
    body = json.loads((API / f"{name}.json").read_text())
    return httpx.Response(status or body.get("error", {}).get("code", 200), json=body)


# -- guard -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("method, url", [
    ("GET", f"{ROOT}/identity"),
    ("GET", f"{ROOT}/dataTypes/sleep/dataPoints:reconcile?filter=x&pageSize=25&pageToken=y&dataSourceFamily=z"),
    ("POST", f"{ROOT}/dataTypes/steps/dataPoints:dailyRollUp"),
])
def test_guard_allows_the_three_reads(method, url):
    check_read_only(method, url)


@pytest.mark.parametrize("method, url", [
    ("POST", f"{ROOT}/dataTypes/weight/dataPoints"),
    ("POST", f"{ROOT}/dataTypes/weight/dataPoints:batchDelete"),
    ("PATCH", f"{ROOT}/dataTypes/weight/dataPoints/fake-1"),
    ("DELETE", f"{ROOT}/dataTypes/weight/dataPoints/fake-1"),
    ("PUT", f"{ROOT}/identity"), ("POST", f"{ROOT}/identity"), ("get", f"{ROOT}/identity"),
    ("PATCH", f"{ROOT}/settings"), ("GET", f"{ROOT}/profile"),
    ("POST", f"{ROOT}/dataTypes/sleep/dataPoints:reconcile"),
    ("GET", f"{ROOT}/dataTypes/steps/dataPoints:dailyRollUp"),
    ("POST", f"{ROOT}/dataTypes/steps/dataPoints:dailyRollUp?alt=media"),
    ("POST", f"{ROOT}/dataTypes/steps/dataPoints:dailyRollUp/../../x"),
    ("POST", f"{ROOT}/dataTypes/steps%2FdataPoints:batchDelete%3F/dataPoints:dailyRollUp"),
    ("GET", f"{ROOT}/identity?access_token=fake"), ("GET", f"{ROOT}/identity\n"),
    ("GET", "http://health.googleapis.com/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com:8443/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com.example.com/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com@example.com/v4/users/me/identity"),
    ("GET", "https://fake@health.googleapis.com/v4/users/me/identity"),
])
def test_guard_blocks_everything_else(method, url):
    with pytest.raises((ReadOnlyViolation, httpx.InvalidURL)):
        check_read_only(method, url)


def test_a_blocked_request_never_reaches_the_network():
    s = Setup(replies(httpx.Response(200, json={})))
    for call in (lambda: s.client._send("DELETE", f"{ROOT}/dataTypes/weight/dataPoints/fake-1"),
                 lambda: s.client.reconcile("weight/dataPoints:batchDelete?", "x"),
                 lambda: s.client.daily_rollup("heart-rate", START, START + timedelta(1))):
        with pytest.raises(ReadOnlyViolation):
            call()
    assert not s.requests


# -- requests --------------------------------------------------------------------------------------

@pytest.mark.parametrize("data_type, days, chunks", [
    ("active-minutes", 14, [14]), ("active-minutes", 15, [14, 1]), ("total-calories", 30, [14, 14, 2]),
    ("steps", 90, [90]), ("steps", 91, [90, 1]), ("steps", 1, [1]), ("steps", 0, []),
])
def test_chunks_touch_without_gap_or_overlap(data_type, days, chunks):
    s = Setup(replies(httpx.Response(200, json={})))
    assert s.client.daily_rollup(data_type, START, START + timedelta(days)) == []
    spans = [[date(**b["range"][k]["date"]) for k in ("start", "end")] for b in s.bodies()]
    assert [(b - a).days for a, b in spans] == chunks
    assert [a for a, _ in spans[1:]] == [b for _, b in spans[:-1]]
    if spans:
        assert (spans[0][0], spans[-1][1]) == (START, START + timedelta(days))


def test_source_family_is_per_client():
    for family in ("google-sources", "all-sources"):
        s = Setup(replies(httpx.Response(200, json={})), source_family=family)
        s.client.daily_rollup("steps", START, START + timedelta(1))
        s.client.reconcile("sleep", "x")
        full = f"users/me/dataSourceFamilies/{family}"
        assert s.client.source_family == family
        assert json.loads(s.requests[0].content)["dataSourceFamily"] == full
        assert s.requests[1].url.params["dataSourceFamily"] == full
        assert s.requests[1].url.params["pageSize"] == "25"
    with pytest.raises(ConfigError):
        Setup(replies(), source_family="fake")


def test_pages_are_followed_for_both_kinds():
    s = Setup(replies(fixture("sleep.page1"), fixture("sleep.page2")))
    assert len(s.client.reconcile("sleep", "x")) > 1
    assert [r.url.params.get("pageToken") for r in s.requests] == [None, "fake-page-token-2"]
    s = Setup(replies(fixture("steps.page1"), fixture("steps.page2")))
    s.client.daily_rollup("steps", START, START + timedelta(3))
    first, second = s.bodies()
    assert second == {**first, "pageToken": "fake-page-token-2"}


def test_repeated_page_token_stops():
    s = Setup(replies(httpx.Response(200, json={"dataPoints": [], "nextPageToken": "fake-same"})))
    with pytest.raises(ApiError) as e:
        s.client.reconcile("sleep", "x")
    assert e.value.reason == "PAGINATION_LOOP" and len(s.requests) == 2


# -- errors ----------------------------------------------------------------------------------------

def test_401_refreshes_once_then_works_or_gives_up():
    s = Setup(replies(httpx.Response(401), fixture("identity.normal")))
    assert s.client.identity_ok() is True
    assert [r.headers["authorization"] for r in s.requests] == [f"Bearer {TOKEN}-0", f"Bearer {TOKEN}-1"]
    s = Setup(replies(fixture("error.401")))
    with pytest.raises(ReauthRequiredError):
        s.client.identity_ok()
    assert len(s.requests) == 2 and s.tokens.forced == 1


@pytest.mark.parametrize("name, error", [
    ("error.400_account_not_linked", AccountNotLinkedError), ("error.403_missing_scope", MissingScopeError),
    ("error.403_missing_scope_detailed_reasons", MissingScopeError),
    ("error.400_invalid_filter", ApiError),
])
def test_permanent_errors_are_not_retried(name, error):
    s = Setup(replies(fixture(name)))
    with pytest.raises(ApiError) as e:
        s.client.reconcile("sleep", "x")
    assert type(e.value) is error and not e.value.retryable and len(s.requests) == 1


@pytest.mark.parametrize("metadata", [{"fakeKey": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"},
                                      {"detailedReasons": ["MISSING_OAUTH_SCOPE"]},
                                      {"detailedReasons": "[FAKE_OTHER, MISSING_OAUTH_SCOPE]"}])
def test_missing_scope_is_found_anywhere_in_metadata(metadata):
    s = Setup(replies(httpx.Response(403, json={"error": {"details": [{"reason": "FAKE", "metadata": metadata}]}})))
    with pytest.raises(MissingScopeError):
        s.client.identity_ok()


@pytest.mark.parametrize("name", ["error.429", "error.503", "error.504"])
def test_temporary_errors_are_retried(name):
    s = Setup(replies(fixture(name), fixture("identity.normal")))
    assert s.client.identity_ok() and len(s.sleeps) == 1


def test_retry_after_is_honoured():
    s = Setup(replies(httpx.Response(429, headers={"retry-after": "7"}), fixture("identity.normal")))
    assert s.client.identity_ok() and s.sleeps[0] >= 7


def test_redirect_is_not_followed():
    s = Setup(replies(httpx.Response(302, headers={"location": "https://example.com/"})))
    with pytest.raises(ApiError):
        s.client.identity_ok()
    assert len(s.requests) == 1


def _offline(request):
    raise httpx.ConnectError(f"{BODY} {request.headers['authorization']}", request=request)


@pytest.mark.parametrize("handler", [
    _offline,
    replies(httpx.Response(500, text=BODY)), replies(httpx.Response(200, text=BODY)),
    replies(httpx.Response(200, json=[BODY])), replies(httpx.Response(200, json={"dataPoints": BODY})),
    replies(httpx.Response(403, json={"error": {"message": BODY, "status": BODY, "details": [{"reason": BODY}]}})),
])
def test_errors_never_contain_the_token_or_body(handler, caplog):
    caplog.set_level(0)
    s = Setup(handler)
    with pytest.raises(ApiError) as e:
        s.client.reconcile("sleep", "x")
    seen = "".join(traceback.format_exception(e.value)) + repr(e.value.__dict__) + caplog.text + repr(s.client)
    assert "CANARY" not in seen
    assert e.value.__cause__ is None


def test_default_client_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    with HealthClient(Tokens()) as client:
        assert client._http.trust_env is False and client._http.follow_redirects is False
        assert not any(client._http._mounts.values())
