"""Stateful, strict, fake Google: OAuth token/revoke + Health API v4 identity, reconcile, dailyRollUp.

Written from the public docs only (research/*.txt), never from the client. Everything is invented:
dates in 2031, ids `fake-...`. Anything the docs do not allow is rejected the way the docs describe,
and anything that is not one of the three permitted reads is refused AND recorded in `.writes`.

Use in-process:      httpx.Client(transport=mock.transport())
Use from subprocess: `with mock.serve() as env:` then run with that environment (see tests/_shim).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx

PREFIX = "https://www.googleapis.com/auth/googlehealth."
ACTIVITY = PREFIX + "activity_and_fitness.readonly"
METRICS = PREFIX + "health_metrics_and_measurements.readonly"
NUTRITION = PREFIX + "nutrition.readonly"
SLEEP = PREFIX + "sleep.readonly"
FOUR_SCOPES = (ACTIVITY, METRICS, NUTRITION, SLEEP)

CLIENT_ID = "fake-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "fake-CANARY-client-secret"
REFRESH_TOKEN = "fake-CANARY-refresh-token"
AUTH_CODE = "fake-CANARY-auth-code"
# Embedded in every error body: a client that echoes response bodies gets caught.
BODY_CANARY = "CANARY-response-body-9f31"
ACCOUNT_CANARY = "CANARY-health-user-id"

# data type -> (scope, record kind, payload key)
TYPES = {
    "steps": (ACTIVITY, "interval", "steps"),
    "distance": (ACTIVITY, "interval", "distance"),
    "floors": (ACTIVITY, "interval", "floors"),
    "active-minutes": (ACTIVITY, "interval", "activeMinutes"),
    "active-zone-minutes": (ACTIVITY, "interval", "activeZoneMinutes"),
    "total-calories": (ACTIVITY, "interval", "totalCalories"),
    "active-energy-burned": (ACTIVITY, "interval", "activeEnergyBurned"),
    "exercise": (ACTIVITY, "exercise", "exercise"),
    "daily-vo2-max": (ACTIVITY, "daily", "dailyVo2Max"),
    "nutrition-log": (NUTRITION, "interval", "nutritionLog"),
    "hydration-log": (NUTRITION, "interval", "hydrationLog"),
    "sleep": (SLEEP, "sleep", "sleep"),
    "weight": (METRICS, "sample", "weight"),
    "body-fat": (METRICS, "sample", "bodyFat"),
    "daily-resting-heart-rate": (METRICS, "daily", "dailyRestingHeartRate"),
    "daily-heart-rate-variability": (METRICS, "daily", "dailyHeartRateVariability"),
    "daily-oxygen-saturation": (METRICS, "daily", "dailyOxygenSaturation"),
    "daily-respiratory-rate": (METRICS, "daily", "dailyRespiratoryRate"),
    "sedentary-period": (ACTIVITY, "interval", "sedentaryPeriod"),
    "daily-sleep-temperature-derivations": (METRICS, "daily", "dailySleepTemperatureDerivations"),
    "heart-rate": (METRICS, "sample", "heartRate"),
}
ROLLUP_TYPES = {
    "steps", "distance", "floors", "active-minutes", "active-zone-minutes", "total-calories",
    "active-energy-burned", "nutrition-log", "hydration-log", "weight", "body-fat", "sedentary-period",
}
NO_RECONCILE = {"total-calories"}
SHORT_RANGE = {"active-minutes", "total-calories"}  # 14 days, everything else 90
FAMILIES = {f"users/me/dataSourceFamilies/{n}"
            for n in ("all-sources", "google-sources", "google-wearables", "self-sources")}
FIRST_PARTY = ("all-sources", "google-sources", "google-wearables")


class Reject(Exception):
    def __init__(self, status: int, google_status: str, reason: str = "", detailed: str = "",
                 headers: dict | None = None):
        super().__init__(reason or google_status)
        meta = {"detailedReasons": detailed} if detailed else {}
        self.status = status
        self.headers = headers or {}
        self.body = {"error": {
            "code": status, "status": google_status,
            "message": f"{BODY_CANARY} {reason} {detailed}",
            "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                         "domain": "health.googleapis.com", "metadata": meta}],
        }}


def ymd(d: date) -> dict:
    return {"year": d.year, "month": d.month, "day": d.day}


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _civil(physical: str, offset: str) -> datetime:
    return utc(physical).replace(tzinfo=None) + timedelta(seconds=float(offset.rstrip("s")))


def _civil_obj(dt: datetime) -> dict:
    # proto3 JSON leaves zero fields out
    t = {k: v for k, v in (("hours", dt.hour), ("minutes", dt.minute), ("seconds", dt.second)) if v}
    return {"date": ymd(dt.date()), "time": t}


@dataclass
class Rule:
    """A planned failure. times=None means forever. data_type=None matches all health calls."""
    status: int
    times: int | None = 1
    data_type: str | None = None
    reason: str = ""
    retry_after: str | None = None
    skip: int = 0


@dataclass
class MockGoogle:
    granted: tuple[str, ...] = FOUR_SCOPES
    rollups: dict = field(default_factory=dict)      # (type, date) -> (value|None, families)
    points: dict = field(default_factory=dict)       # type -> [(payload, families)]
    heart: dict = field(default_factory=dict)        # UTC minute -> bpm, tracker only
    rules: list = field(default_factory=list)
    linked: bool = True
    revoked: bool = False
    token_ttl: int = 3599
    token_status: int = 200                          # set 503 to break the token endpoint
    page_cap: int | None = None                      # force small pages to exercise paging
    oldest_first: bool = False                       # Google is newest first; clients must not care
    code_challenge: str | None = None                # S256 value from the authorization URL
    requests: list = field(default_factory=list)     # (method, url) of every request seen
    rejected: list = field(default_factory=list)     # (status, reason, method, url)
    writes: list = field(default_factory=list)       # anything that is not a permitted read
    token_calls: int = 0
    access_tokens: set = field(default_factory=set)
    _pages: dict = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # ---- test controls -------------------------------------------------------------------
    def fail(self, status: int, **kw) -> None:
        self.rules.append(Rule(status, **kw))

    def expire_access_tokens(self) -> None:
        self.access_tokens.clear()

    def rollup(self, data_type: str, day: date, value: dict | None, families=FIRST_PARTY) -> None:
        assert data_type in ROLLUP_TYPES
        self.rollups[(data_type, day)] = (value, families)

    def point(self, data_type: str, payload: dict, families=FIRST_PARTY) -> dict:
        self.points.setdefault(data_type, []).append((payload, families))
        return payload

    def daily(self, data_type: str, day: date, **fields) -> None:
        self.point(data_type, {"date": ymd(day), **fields})

    def sample(self, data_type: str, physical: str, offset: str, **fields) -> None:
        self.point(data_type, {"sampleTime": {
            "physicalTime": physical, "utcOffset": offset,
            "civilTime": _civil_obj(_civil(physical, offset))}, **fields})

    def session(self, data_type: str, start: str, end: str, offset="-14400s", end_offset=None, **f):
        end_offset = end_offset or offset
        return self.point(data_type, {"interval": {
            "startTime": start, "startUtcOffset": offset, "endTime": end, "endUtcOffset": end_offset,
            "civilStartTime": _civil_obj(_civil(start, offset)),
            "civilEndTime": _civil_obj(_civil(end, end_offset))}, **f})

    def sleep(self, start: str, end: str, offset="-14400s", end_offset=None, *, asleep: int,
              stages: dict | None = None, main: bool | None = None, nap: bool | None = None,
              processed: bool | None = True, status: str | None = None):
        status = status or ("SUCCEEDED" if stages else None)
        meta = {k: v for k, v in (("mainSleep", main), ("nap", nap), ("processed", processed),
                                  ("stagesStatus", status)) if v is not None}
        summary = {"minutesAsleep": str(asleep)}
        if stages:
            summary["stagesSummary"] = [{"type": k, "minutes": str(v), "count": "3"}
                                        for k, v in stages.items()]
        return self.session("sleep", start, end, offset, end_offset,
                            type="STAGES" if stages else "CLASSIC", metadata=meta, summary=summary)

    # ---- transports ----------------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        def handler(req: httpx.Request) -> httpx.Response:
            status, headers, body = self.handle(req.method, str(req.url), dict(req.headers), req.read())
            return httpx.Response(status, headers=headers, content=body)
        return httpx.MockTransport(handler)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=self.transport())

    @contextmanager
    def serve(self):
        """Local server for subprocess tests; yields the env that routes a child's httpx here."""
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def _go(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                headers = {k.lower(): v for k, v in self.headers.items()}
                url = headers.pop("x-original-url", f"http://unrouted{self.path}")
                status, out, data = mock.handle(self.command, url, headers, body)
                self.send_response(status)
                for k, v in out.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _go

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            yield {"QA_MOCK_URL": f"http://127.0.0.1:{srv.server_port}",
                   "PYTHONPATH": str(Path(__file__).parent / "_shim")}
        finally:
            srv.shutdown()
            srv.server_close()

    # ---- the server ----------------------------------------------------------------------
    def handle(self, method: str, url: str, headers: dict, body: bytes):
        headers = {k.lower(): v for k, v in headers.items()}
        with self._lock:
            self.requests.append((method, url))
            try:
                out = self._route(method, url, headers, body)
                return 200, {"content-type": "application/json"}, json.dumps(out).encode()
            except Reject as r:
                reason = r.body["error"]["details"][0]["reason"] if "details" in r.body.get("error", {}) else ""
                detailed = str(r.body)
                self.rejected.append((r.status, reason or detailed, method, url))
                return (r.status, {"content-type": "application/json", **r.headers},
                        json.dumps(r.body).encode())

    def _route(self, method, url, headers, body):
        u = urlsplit(url)
        if u.scheme == "https" and u.netloc == "oauth2.googleapis.com":
            if u.path in ("/token", "/revoke"):
                return self._oauth(method, u, headers, body)
        if u.scheme != "https" or u.netloc != "health.googleapis.com":
            self.writes.append((method, url))
            raise Reject(403, "PERMISSION_DENIED", "HOST_NOT_ALLOWED")
        return self._health(method, u, headers, body)

    def _oauth(self, method, u, headers, body):
        def bad(code, status=400):
            r = Reject(status, code)
            r.body = {"error": code, "error_description": f"{BODY_CANARY} {code}"}
            return r
        if method != "POST" or u.query or \
                not headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            raise bad("invalid_request")
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        if u.path == "/revoke":
            if form.get("token") != REFRESH_TOKEN and form.get("token") not in self.access_tokens:
                raise bad("invalid_token")
            self.revoked = True
            self.access_tokens.clear()
            return {}
        self.token_calls += 1
        if self.token_status != 200:
            raise bad("temporarily_unavailable", self.token_status)
        if form.get("client_id") != CLIENT_ID or form.get("client_secret") != CLIENT_SECRET:
            raise bad("invalid_client", 401)
        grant = form.get("grant_type")
        extra = {}
        if grant == "refresh_token":
            if form.get("refresh_token") != REFRESH_TOKEN or self.revoked:
                raise bad("invalid_grant")
        elif grant == "authorization_code":
            if form.get("code") != AUTH_CODE or not form.get("redirect_uri"):
                raise bad("invalid_grant")
            if self.code_challenge is not None:
                digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
                if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != self.code_challenge:
                    raise bad("invalid_grant")
            self.revoked = False
            extra = {"refresh_token": REFRESH_TOKEN}
        else:
            raise bad("unsupported_grant_type")
        token = f"fake-CANARY-access-{self.token_calls}"
        self.access_tokens.add(token)
        return {"access_token": token, "expires_in": self.token_ttl, "token_type": "Bearer",
                "scope": " ".join(self.granted), **extra}

    def _health(self, method, u, headers, body):
        m = re.fullmatch(r"/v4/users/me/dataTypes/([^/]+)/dataPoints:(reconcile|dailyRollUp)", u.path) \
            or re.fullmatch(r"/v4/users/me/dataTypes/(exercise)/dataPoints()", u.path) \
            or re.fullmatch(r"/v4/users/me/dataTypes/(heart-rate)/dataPoints:(rollUp)", u.path)
        identity = u.path == "/v4/users/me/identity"
        permitted = (method == "GET" and (identity or (m and m[2] in ("reconcile", "")))) or \
                    (method == "POST" and m and m[2] in ("dailyRollUp", "rollUp"))
        if not permitted:
            self.writes.append((method, f"{u.scheme}://{u.netloc}{u.path}"))
            raise Reject(403, "PERMISSION_DENIED", "WRITE_ATTEMPT")
        auth = headers.get("authorization", "")
        if "access_token" in u.query or not auth.startswith("Bearer ") or \
                auth.removeprefix("Bearer ") not in self.access_tokens:
            raise Reject(401, "UNAUTHENTICATED", "INVALID_AUTHENTICATOR")
        data_type = m[1] if m else None
        self._planned_failure(data_type)
        if not self.linked:
            raise Reject(400, "FAILED_PRECONDITION", "ACCOUNT_NOT_LINKED")
        if identity:
            if body or not self.granted:
                raise Reject(400 if body else 403, "INVALID_ARGUMENT")
            return {"name": "users/me/identity", "healthUserId": ACCOUNT_CANARY,
                    "legacyUserId": "FAKE00"}
        if data_type not in TYPES:                       # includes snake_case in the path
            raise Reject(400, "INVALID_ARGUMENT", "INVALID_DATA_TYPE")
        if TYPES[data_type][0] not in self.granted:
            raise Reject(403, "PERMISSION_DENIED", "MISSING_OAUTH_SCOPE")
        if m[2] == "reconcile":
            return self._reconcile(data_type, u.query, body)
        if m[2] == "":
            return self._list_exercise(u.query, body)
        if m[2] == "rollUp":
            return self._minute_rollup(json.loads(body))
        return self._daily_rollup(data_type, u.query, headers, body)

    def _list_exercise(self, query, body):
        out = self._reconcile("exercise", query, body)
        for p in out.get("dataPoints", []):
            method = p["exercise"].get("_method", "ACTIVELY_MEASURED")
            p["dataSource"] = {"recordingMethod": method, "platform": "FITBIT"}
        return out

    def _minute_rollup(self, req):
        if set(req) - {"range", "windowSize", "pageSize", "pageToken", "dataSourceFamily"} \
                or req["windowSize"] != "60s" or req.get("pageSize", 1440) > 10000:
            raise Reject(400, "INVALID_ARGUMENT", "INVALID_REQUEST")
        start, end = utc(req["range"]["startTime"]), utc(req["range"]["endTime"])
        if end <= start or end - start > timedelta(days=14):
            raise Reject(400, "INVALID_ARGUMENT", "RANGE_TOO_LARGE")
        self._family(req.get("dataSourceFamily"))
        windows = [{"startTime": z(t), "endTime": z(t + timedelta(minutes=1)),
                    "heartRate": {"beatsPerMinuteAvg": v, "beatsPerMinuteMin": v, "beatsPerMinuteMax": v}}
                   for t, v in sorted(self.heart.items(), reverse=True) if start <= t < end]
        page, nxt = self._page(("m", start, end), windows, req.get("pageSize", 1440), req.get("pageToken"))
        return {"rollupDataPoints": page, "nextPageToken": nxt}

    def _planned_failure(self, data_type):
        for r in self.rules:
            if r.times == 0 or (r.data_type and r.data_type != data_type):
                continue
            if r.skip:
                r.skip -= 1
                continue
            if r.times is not None:
                r.times -= 1
            names = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED",
                     429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}
            raise Reject(r.status, names.get(r.status, "INTERNAL"), r.reason,
                         headers={"retry-after": r.retry_after} if r.retry_after else {})

    def _family(self, name):
        if name is None:
            return "all-sources"
        if name not in FAMILIES:
            raise Reject(400, "INVALID_ARGUMENT", "INVALID_DATA_SOURCE_FAMILY")
        return name.rsplit("/", 1)[1]

    def _page(self, key, items, size, token):
        start = 0
        if token:
            if self._pages.get(token, (None,))[0] != key:
                raise Reject(400, "INVALID_ARGUMENT", "INVALID_PAGE_TOKEN")
            start = self._pages[token][1]
        end = start + min(size, self.page_cap or size)
        nxt = ""
        if end < len(items):
            nxt = f"fake-page-{len(self._pages) + 1}"
            self._pages[nxt] = (key, end)
        return items[start:end], nxt

    def _reconcile(self, data_type, query, body):
        if body:
            raise Reject(400, "INVALID_ARGUMENT", "BODY_NOT_EMPTY")
        if data_type in NO_RECONCILE:
            raise Reject(400, "INVALID_ARGUMENT", "UNSUPPORTED_DATA_TYPE")
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query))
        q = dict(pairs)
        if len(q) != len(pairs) or set(q) - {"pageSize", "pageToken", "filter", "dataSourceFamily"}:
            raise Reject(400, "INVALID_ARGUMENT", "UNKNOWN_PARAMETER")
        cap, default = (25, 25) if data_type in ("sleep", "exercise") else (10000, 1440)
        size = q.get("pageSize", str(default))
        if not size.isdigit() or int(size) < 1:
            raise Reject(400, "INVALID_ARGUMENT", "INVALID_PAGE_SIZE")
        family = self._family(q.get("dataSourceFamily"))
        lo, hi, civil = self._filter(data_type, q["filter"]) if "filter" in q else (None, None, True)
        kind, payload_key = TYPES[data_type][1:]
        hits = []
        for payload, fams in self.points.get(data_type, []):
            if family not in fams:
                continue
            t = _point_time(kind, payload, civil)
            if (lo is None or t >= lo) and (hi is None or t < hi):
                hits.append((t, payload))
        hits.sort(key=lambda h: h[0], reverse=not self.oldest_first)
        page, nxt = self._page(("r", data_type, q.get("filter"), family),
                               [p for _, p in hits], min(int(size), cap), q.get("pageToken"))
        out = {"nextPageToken": nxt}
        if page:                                          # proto3 JSON leaves empty lists out
            out["dataPoints"] = [{payload_key: p} for p in page]
        return out

    def _filter(self, data_type, text):
        def bad(code, reason="INVALID_ARGUMENT"):
            return Reject(400, "INVALID_ARGUMENT", reason, code)
        if re.search(r"\bOR\b|\bNOT\b|[()]", text):
            raise bad("INVALID_DATA_POINT_FILTER_EXPRESSION_STRUCTURE")
        snake, kind = data_type.replace("-", "_"), TYPES[data_type][1]
        fields = {
            "interval": {"interval.start_time": False, "interval.civil_start_time": True},
            "exercise": {"interval.civil_start_time": True},
            "sleep": {"interval.end_time": False, "interval.civil_end_time": True},
            "sample": {"sample_time.physical_time": False, "sample_time.civil_time": True},
            "daily": {"date": True},
        }[kind]
        bounds, kinds = {}, set()
        for part in text.split(" AND "):
            m = re.fullmatch(r'\s*([A-Za-z0-9_.\-]+)\s*(>=|<=|!=|=|<|>|:)\s*"([^"]*)"\s*', part)
            if not m or "-" in m[1]:
                raise bad("INVALID_DATA_POINT_FILTER")
            name, op, value = m.groups()
            if op not in (">=", "<"):
                raise bad("INVALID_DATA_POINT_FILTER_RESTRICTION_COMPARATOR")
            root, _, rest = name.partition(".")
            if root != snake:
                raise bad("INVALID_DATA_POINT_FILTER_COLLECTION_MISMATCH")
            if rest not in fields:                        # e.g. sleep by start time
                raise bad("INVALID_DATA_POINT_FILTER")
            civil = fields[rest]
            pattern = (r"\d{4}-\d\d-\d\d" if kind == "daily" else
                       r"\d{4}-\d\d-\d\d(T\d\d:\d\d:\d\d)?" if civil else
                       r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")
            if not re.fullmatch(pattern, value) or op in bounds:
                raise bad("INVALID_DATA_POINT_FILTER")
            try:
                bounds[op] = datetime.fromisoformat(value) if civil else utc(value)
            except ValueError:
                raise bad("INVALID_DATA_POINT_FILTER") from None
            kinds.add(civil)
        if len(kinds) > 1:
            raise bad("INVALID_DATA_POINT_FILTER_MIXED_TIME_RESTRICTIONS")
        lo, hi = bounds.get(">="), bounds.get("<")
        if lo is not None and hi is not None and hi <= lo:
            raise bad("INVALID_TIME_RANGE")
        return lo, hi, kinds.pop()

    def _daily_rollup(self, data_type, query, headers, body):
        def bad(reason):
            return Reject(400, "INVALID_ARGUMENT", reason)
        if data_type not in ROLLUP_TYPES:
            raise bad("UNSUPPORTED_DATA_TYPE")
        if query or not headers.get("content-type", "").startswith("application/json"):
            raise bad("INVALID_REQUEST")
        try:
            req = json.loads(body)
            rng = req["range"]
            if set(req) - {"range", "windowSizeDays", "pageSize", "pageToken", "dataSourceFamily"} \
                    or set(rng) != {"start", "end"}:
                raise ValueError
            ends = []
            for side in ("start", "end"):
                c = rng[side]
                if set(c) - {"date", "time"} or set(c["date"]) != {"year", "month", "day"} or \
                        any(type(v) is not int for v in c["date"].values()):
                    raise ValueError
                if any(v != 0 for v in c.get("time", {}).values()):
                    raise ValueError                      # must align with the daily window
                ends.append(date(**c["date"]))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise bad("INVALID_REQUEST") from None
        start, end = ends
        cap = 14 if data_type in SHORT_RANGE else 90
        if end <= start:
            raise bad("INVALID_TIME_RANGE")
        if (end - start).days > cap:
            raise bad("RANGE_TOO_LARGE")
        size = req.get("pageSize", cap)
        if type(size) is not int or not 1 <= size <= cap:
            raise bad("INVALID_PAGE_SIZE")
        if req.get("windowSizeDays", 1) != 1:
            raise bad("UNEXPECTED_WINDOW")
        family = self._family(req.get("dataSourceFamily"))
        key = TYPES[data_type][2]
        windows = []
        for i in reversed(range((end - start).days)):     # newest first, as documented
            d = start + timedelta(days=i)
            w = {"civilStartTime": {"date": ymd(d), "time": {}},
                 "civilEndTime": {"date": ymd(d + timedelta(days=1)), "time": {}}}
            value, fams = self.rollups.get((data_type, d), (None, FIRST_PARTY))
            if value is not None and family in fams:
                w[key] = value                            # absent day: window without the value field
            windows.append(w)
        if self.oldest_first:
            windows.reverse()
        page, nxt = self._page(("d", data_type, start, end, family), windows, size, req.get("pageToken"))
        return {"rollupDataPoints": page, **({"nextPageToken": nxt} if nxt else {})}


def _point_time(kind, p, civil):
    if kind == "daily":
        return datetime(**p["date"])
    if kind == "sample":
        s = p["sampleTime"]
        return _civil(s["physicalTime"], s["utcOffset"]) if civil else utc(s["physicalTime"])
    side = "end" if kind == "sleep" else "start"
    iv = p["interval"]
    t, off = iv[f"{side}Time"], iv[f"{side}UtcOffset"]
    return _civil(t, off) if civil else utc(t)


def seed_day(g: MockGoogle, d: date, offset_hours: int = -4) -> None:
    """One full, obviously invented day. Night sleep ends on `d`."""
    n, off = d.toordinal() % 10, f"{offset_hours * 3600}s"

    def at(day: date, h: int, m: int = 0) -> str:
        return z(datetime(day.year, day.month, day.day, h, m,
                          tzinfo=timezone(timedelta(hours=offset_hours))))
    g.rollup("steps", d, {"countSum": str(11110 + n)})
    g.rollup("distance", d, {"millimetersSum": "7654321"})
    g.rollup("floors", d, {"countSum": "0"})
    g.rollup("active-minutes", d, {"activeMinutesRollupByActivityLevel": [
        {"activityLevel": "LIGHT", "activeMinutesSum": "200"},
        {"activityLevel": "MODERATE", "activeMinutesSum": "21"},
        {"activityLevel": "VIGOROUS", "activeMinutesSum": "12"}]})
    g.rollup("active-zone-minutes", d, {"sumInFatBurnHeartZone": "10", "sumInCardioHeartZone": "20",
                                        "sumInPeakHeartZone": "3"})
    g.rollup("total-calories", d, {"kcalSum": 2222.4})
    g.rollup("active-energy-burned", d, {"kcalSum": 777.6})
    g.rollup("nutrition-log", d, {
        "energy": {"kcalSum": 1999}, "totalCarbohydrate": {"gramsSum": 201.5},
        "totalFat": {"gramsSum": 66}, "nutrients": [
            {"nutrient": "SODIUM", "quantity": {"gramsSum": 1.2}},
            {"nutrient": "PROTEIN", "quantity": {"gramsSum": 111}}]})
    g.rollup("hydration-log", d, {"amountConsumed": {"millilitersSum": 2345}})
    g.session("exercise", at(d, 17, 30), at(d, 18, 2), off, exerciseType="RUNNING",
              displayName="Fake Run", activeDuration="1920s",
              metricsSummary={"distanceMillimeters": 5100000, "caloriesKcal": 320})
    prev = d - timedelta(days=1)
    g.sleep(at(prev, 23), at(d, 6, 30), off, asleep=420, main=True,
            stages={"AWAKE": 30, "LIGHT": 240, "DEEP": 80, "REM": 100})
    g.sample("weight", at(d, 7), off, weightGrams=80000)
    g.sample("body-fat", at(d, 7), off, percentage=22.2)
    g.daily("daily-resting-heart-rate", d, beatsPerMinute="55")
    g.daily("daily-heart-rate-variability", d, averageHeartRateVariabilityMilliseconds=44.4)
    g.daily("daily-oxygen-saturation", d, averagePercentage=96.6,
            lowerBoundPercentage=94, upperBoundPercentage=99)
    g.daily("daily-respiratory-rate", d, breathsPerMinute=14.4)
    g.daily("daily-vo2-max", d, vo2Max=45.6, estimated=True)
