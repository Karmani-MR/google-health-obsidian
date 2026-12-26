"""Read-only HTTP client for the Google Health API v4.

Every request goes through `HealthClient._send`, which calls `check_read_only` first. The guard is an
exact allowlist (method + scheme + host + path + query keys), so a write cannot leave the process even
if a caller builds one by mistake. `dailyRollUp` and `rollUp` are the only POSTs and they are reads.

Network policy: the default httpx client uses `trust_env=False`. HTTP(S)_PROXY, ALL_PROXY, .netrc and
SSL_CERT_FILE are therefore ignored: health data and the bearer token go straight to Google and an
environment variable cannot reroute them or change the trusted certificates. The cost is that a network
that can only reach the internet through a proxy is not supported. Redirects are never followed.
"""
from __future__ import annotations

import random
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .config import SOURCE_FAMILIES
from .errors import (
    AccountNotLinkedError, ApiError, ConfigError, MissingScopeError, ReadOnlyViolation, ReauthRequiredError,
)
from .retry import call_with_retry

HOST = "health.googleapis.com"
BASE_URL = f"https://{HOST}/v4"

ROLLUP_TYPES: tuple[str, ...] = (
    "steps", "distance", "floors", "active-minutes", "active-zone-minutes", "total-calories",
    "active-energy-burned", "nutrition-log", "hydration-log",
)
RECONCILE_TYPES: tuple[str, ...] = (
    "exercise", "sleep", "weight", "body-fat", "daily-resting-heart-rate",
    "daily-heart-rate-variability", "daily-oxygen-saturation", "daily-respiratory-rate", "daily-vo2-max",
)

# Only read when the output is the spreadsheet (sheet.py).
SHEET_ROLLUP_TYPES = ("sedentary-period",)
SHEET_RECONCILE_TYPES = ("daily-sleep-temperature-derivations",)

# https://developers.google.com/health/aggregate-data : per-request range limit (and page size limit).
_MAX_DAYS = 90
_MAX_DAYS_BY_TYPE = {"active-minutes": 14, "total-calories": 14}
# reconcile page size: max (and default) 25 for sessions, up to 10000 otherwise.
_PAGE_SIZE = 1000
_PAGE_SIZE_BY_TYPE = {"exercise": 25, "sleep": 25}
_MAX_PAGES = 1000

_ALLOWED: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    ("GET", re.compile(r"/v4/users/me/identity"), frozenset()),
    ("GET", re.compile(rf"/v4/users/me/dataTypes/(?:{'|'.join(RECONCILE_TYPES + SHEET_RECONCILE_TYPES)})/dataPoints:reconcile"),
     frozenset({"filter", "dataSourceFamily", "pageSize", "pageToken"})),
    ("POST", re.compile(rf"/v4/users/me/dataTypes/(?:{'|'.join(ROLLUP_TYPES + SHEET_ROLLUP_TYPES)})/dataPoints:dailyRollUp"),
     frozenset()),
    ("GET", re.compile(r"/v4/users/me/dataTypes/exercise/dataPoints"),
     frozenset({"filter", "pageSize", "pageToken"})),
    ("POST", re.compile(r"/v4/users/me/dataTypes/heart-rate/dataPoints:rollUp"), frozenset()),
)

_RETRYABLE = frozenset({429, 500, 502, 503, 504})
_MISSING_SCOPE = frozenset({"MISSING_OAUTH_SCOPE", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"})
_KNOWN_REASONS = _MISSING_SCOPE | {"ACCOUNT_NOT_LINKED"}
_REASON = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*")


def check_read_only(method: str, url: httpx.URL | str) -> None:
    """Raise ReadOnlyViolation unless this exact request is on the allowlist."""
    u = httpx.URL(url)
    raw_path = u.raw_path.split(b"?", 1)[0].decode("ascii", "replace")   # undecoded: no %2F tricks
    ok = u.scheme == "https" and u.host == HOST and u.port in (None, 443) and not u.userinfo \
        and any(method == m and p.fullmatch(raw_path) and set(u.params.keys()) <= keys
                for m, p, keys in _ALLOWED)
    if not ok:
        raise ReadOnlyViolation("Blocked a request that is not on the read-only allowlist.",
                                hint="ghsync only reads from Google Health. This is a bug in ghsync.")


def _error_reasons(resp: httpx.Response) -> list[str]:
    """Reason codes from a google.rpc error: ErrorInfo.reason and error.status.

    Metadata can hold ids and project names, so only codes this module knows are picked out of it.
    """
    try:
        error = resp.json()["error"]
        details = error.get("details") or []
        found: list[Any] = [d.get("reason") for d in details]
        for d in details:
            text = str(d.get("metadata") or {})          # e.g. detailedReasons, a string or a list
            found += sorted(_KNOWN_REASONS & set(re.findall(r"[A-Z0-9_]+", text)))
        found.append(error.get("status"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return []
    return [r for r in found if isinstance(r, str) and len(r) <= 80 and _REASON.fullmatch(r)]


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (ValueError, TypeError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _api_error(resp: httpx.Response) -> ApiError:
    status = resp.status_code
    reasons = _error_reasons(resp)
    reason = reasons[0] if reasons else ""
    if "ACCOUNT_NOT_LINKED" in reasons:
        return AccountNotLinkedError("This Google Account is not linked to Google Health.",
                                     status=status, reason="ACCOUNT_NOT_LINKED")
    if status == 403 and (scope := next((r for r in reasons if r in _MISSING_SCOPE), None)):
        return MissingScopeError("Permission for this data type was not granted.", status=status, reason=scope,
                                 hint="Run: ghsync auth login, and leave every box ticked.")
    if 300 <= status < 400:
        return ApiError("Google Health API answered with a redirect, which is not followed.", status=status)
    err = ApiError(f"Google Health API error {status}{f' ({reason})' if reason else ''}.",
                   status=status, reason=reason, retryable=status in _RETRYABLE)
    err.retry_after = _retry_after(resp)  # type: ignore[attr-defined]  # read by retry.call_with_retry
    return err


def _civil(d: date) -> dict:
    # Plain ints: the API rejects zero-padded months and days.
    return {"date": {"year": d.year, "month": d.month, "day": d.day},
            "time": {"hours": 0, "minutes": 0, "seconds": 0, "nanos": 0}}


class HealthClient:
    def __init__(self, token_provider, *, source_family: str = "google-sources",
                 http: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random):
        if source_family not in SOURCE_FAMILIES:
            raise ConfigError(f"source_family must be one of {SOURCE_FAMILIES}")
        self._tokens = token_provider
        self._source_family = source_family
        self._family = f"users/me/dataSourceFamilies/{source_family}"
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                                          follow_redirects=False, trust_env=False)
        self._sleep = sleep
        self._rng = rng

    @property
    def source_family(self) -> str:
        """Fixed per client. To compare families, build a second client with the same token provider."""
        return self._source_family

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> HealthClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- reads ---------------------------------------------------------------------------------

    def identity_ok(self) -> bool:
        """True when the token works and the account has a Google Health profile.

        Raises AccountNotLinkedError (with a hint) when it has none. The ids in the reply are dropped.
        """
        return bool(self._send("GET", f"{BASE_URL}/users/me/identity").get("healthUserId"))

    def reconcile(self, data_type: str, filter_: str) -> list[dict]:
        url = f"{BASE_URL}/users/me/dataTypes/{data_type}/dataPoints:reconcile"
        params = {"filter": filter_, "dataSourceFamily": self._family,
                  "pageSize": str(_PAGE_SIZE_BY_TYPE.get(data_type, _PAGE_SIZE))}
        return self._pages("dataPoints", lambda token: self._send(
            "GET", url, params={**params, "pageToken": token} if token else params))

    def daily_rollup(self, data_type: str, start: date, end_exclusive: date, *,
                     family: str | None = None) -> list[dict]:
        url = f"{BASE_URL}/users/me/dataTypes/{data_type}/dataPoints:dailyRollUp"
        limit = _MAX_DAYS_BY_TYPE.get(data_type, _MAX_DAYS)
        points: list[dict] = []
        while start < end_exclusive:
            stop = min(start + timedelta(days=limit), end_exclusive)
            body = {"range": {"start": _civil(start), "end": _civil(stop)}, "windowSizeDays": 1,
                    "pageSize": limit,
                    "dataSourceFamily": f"users/me/dataSourceFamilies/{family}" if family else self._family}
            points += self._pages("rollupDataPoints", lambda token, body=body: self._send(
                "POST", url, json={**body, "pageToken": token} if token else body))
            start = stop
        return points

    def minute_heart_rate(self, start: datetime, end: datetime) -> list[dict]:
        """One window per minute from the tracker. Times are UTC; the end is exclusive."""
        url = f"{BASE_URL}/users/me/dataTypes/heart-rate/dataPoints:rollUp"
        points: list[dict] = []
        while start < end:
            stop = min(start + timedelta(days=7), end)
            body = {"range": {"startTime": f"{start:%Y-%m-%dT%H:%M:%SZ}", "endTime": f"{stop:%Y-%m-%dT%H:%M:%SZ}"},
                    "windowSize": "60s", "pageSize": 10000,
                    "dataSourceFamily": "users/me/dataSourceFamilies/google-wearables"}
            points += self._pages("rollupDataPoints", lambda token, body=body: self._send(
                "POST", url, json={**body, "pageToken": token} if token else body))
            start = stop
        return points

    def list_exercise(self, filter_: str) -> list[dict]:
        """Raw workouts. Unlike reconcile, these say how each one was recorded."""
        url = f"{BASE_URL}/users/me/dataTypes/exercise/dataPoints"
        params = {"filter": filter_, "pageSize": "25"}
        return self._pages("dataPoints", lambda token: self._send(
            "GET", url, params={**params, "pageToken": token} if token else params))

    # -- plumbing ------------------------------------------------------------------------------

    def _pages(self, key: str, fetch: Callable[[str], dict]) -> list[dict]:
        items: list[dict] = []
        seen: set[str] = set()
        token = ""
        for _ in range(_MAX_PAGES):
            page = fetch(token)
            batch = page.get(key) or []
            token = page.get("nextPageToken") or ""
            if not isinstance(batch, list) or not isinstance(token, str):
                raise ApiError("Google Health API returned an unexpected response shape.",
                               reason="INVALID_RESPONSE")
            items += batch
            if not token:
                return items
            if token in seen:
                break
            seen.add(token)
        raise ApiError("Google Health API pagination did not finish.", reason="PAGINATION_LOOP")

    def _send(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None) -> dict:
        full = httpx.URL(url, params=params) if params else httpx.URL(url)
        check_read_only(method, full)
        try:
            return call_with_retry(lambda: self._once(method, full, json), sleep=self._sleep, rng=self._rng)
        except httpx.RequestError as e:
            # The httpx exception keeps the request, and with it the bearer token. Drop it.
            raise ApiError(f"Could not reach Google Health ({type(e).__name__}).", reason="NETWORK",
                           retryable=True, hint="Check the internet connection and retry.") from None

    def _once(self, method: str, url: httpx.URL, body: dict | None) -> dict:
        for forced in (False, True):
            token = self._tokens.access_token(force_refresh=True) if forced else self._tokens.access_token()
            request = self._http.build_request(method, url, json=body, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json"})
            check_read_only(request.method, request.url)
            resp = self._http.send(request, auth=None, follow_redirects=False)
            if resp.status_code != 401:
                break
        else:
            raise ReauthRequiredError("Google rejected the access token, even after a refresh.")
        if resp.status_code != 200:
            raise _api_error(resp)
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ApiError("Google Health API returned a response that is not a JSON object.",
                           status=200, reason="INVALID_RESPONSE")
        return data
