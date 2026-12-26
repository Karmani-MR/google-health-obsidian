"""Security properties: scope, read-only guard, no leaks, repository hygiene. Written from the contract."""
from __future__ import annotations

import ast
import json
import logging
import re
import subprocess
import traceback
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from qa_helpers import CREDS, D, ROOT, SRC, World, freeze_config_clock, mg

PKG = SRC / "ghsync"
SOURCES = sorted(PKG.rglob("*.py"))
SECRETS = [mg.CLIENT_SECRET, mg.REFRESH_TOKEN, mg.AUTH_CODE, "fake-CANARY-access", mg.BODY_CANARY,
           mg.ACCOUNT_CANARY]
# Distinctive invented readings. None of these may appear outside the note itself.
VALUES = {"steps": "918273", "kcal": "8765", "weight": "193.7", "name": "CanaryWorkoutName"}


@pytest.fixture
def w(tmp_path, monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    freeze_config_clock(monkeypatch)
    return World(tmp_path)


def seed_canaries(w, d=D):
    g = w.google
    mg.seed_day(g, d)
    g.rollup("steps", d, {"countSum": VALUES["steps"]})
    g.rollup("total-calories", d, {"kcalSum": int(VALUES["kcal"])})
    g.points["weight"].clear()
    g.sample("weight", f"{d}T11:00:00Z", "-14400s", weightGrams=87861)      # 193.7 lb
    g.points["exercise"].clear()
    g.session("exercise", f"{d}T12:00:00Z", f"{d}T12:30:00Z", exerciseType="OTHER",
              displayName=VALUES["name"], metricsSummary={})


def assert_clean(text: str, where: str, *, values=True):
    for s in SECRETS + (list(VALUES.values()) if values else []):
        assert s not in text, f"{s!r} leaked into {where}"


# ---- scope and read-only ---------------------------------------------------------------------

def test_exactly_four_readonly_scopes():
    from ghsync.auth import SCOPES
    assert len(SCOPES) == 4 and set(SCOPES) == set(mg.FOUR_SCOPES)


def test_no_write_scope_anywhere_in_shipped_files():
    shipped = SOURCES + [p for d in ("scripts", "scheduler") for p in (ROOT / d).rglob("*") if p.is_file()]
    for p in shipped:
        assert "writeonly" not in p.read_text("utf-8").lower(), p


def test_only_known_scopes_in_source():
    for p in SOURCES:
        for s in re.findall(r"googlehealth\.[\w.]+", p.read_text("utf-8")):
            assert "https://www.googleapis.com/auth/" + s in mg.FOUR_SCOPES, (p, s)


def _discovery():
    return json.loads((ROOT / "tests/_shim/discovery_methods.json").read_text())["methods"]


ALLOWED = {"users.getIdentity", "users.dataTypes.dataPoints.reconcile", "users.dataTypes.dataPoints.dailyRollUp"}


def _concrete(name, path):
    name_part = {"users.getIdentity": "users/me/identity"}.get(name, "users/me/dataTypes/steps/dataPoints/fake-1")
    parent = "projects/fake" if name.startswith("projects.") else "users/me/dataTypes/%s" % (
        "sleep" if name.endswith("reconcile") else "steps")
    path = path.replace("{+name}", name_part).replace("{+parent}", parent)
    return "https://health.googleapis.com/" + re.sub(r"\{[^}]+\}", "fake", path)


@pytest.mark.parametrize("name,method,path", _discovery())
def test_guard_blocks_every_documented_method_except_three(name, method, path):
    from ghsync.client import check_read_only
    from ghsync.errors import ReadOnlyViolation
    url = _concrete(name, path)
    if name in ALLOWED:
        check_read_only(method, url)
        for other in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} - {method}:
            with pytest.raises(ReadOnlyViolation):
                check_read_only(other, url)
    else:
        for m in {method, "GET", "POST", "PATCH", "DELETE"}:
            with pytest.raises(ReadOnlyViolation):
                check_read_only(m, url)


@pytest.mark.parametrize("method,url", [
    ("GET", "http://health.googleapis.com/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com.evil.test/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com@evil.test/v4/users/me/identity"),
    ("GET", "https://evil@health.googleapis.com/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com:8443/v4/users/me/identity"),
    ("GET", "https://health.googleapis.com/v4/users/me/identity?access_token=x"),
    ("GET", "https://health.googleapis.com/v4/users/me/identity/../profile"),
    ("GET", "https://health.googleapis.com/v4/users/someone/identity"),
    ("GET", "https://health.googleapis.com/v4/users/me/dataTypes/electrocardiogram/dataPoints:reconcile"),
    ("GET", "https://health.googleapis.com/v4/users/me/dataTypes/sleep%2F..%2Fx/dataPoints:reconcile"),
    ("POST", "https://health.googleapis.com/v4/users/me/dataTypes/steps/dataPoints:dailyRollUp%3FbatchDelete"),
    ("POST", "https://health.googleapis.com/v4/users/me/dataTypes/steps/dataPoints:batchDelete#:dailyRollUp"),
    ("POST", "https://health.googleapis.com/v4/users/me/dataTypes/steps/dataPoints:dailyRollUp\n"),
    ("post", "https://health.googleapis.com/v4/users/me/dataTypes/steps/dataPoints"),
])
def test_guard_blocks_tricks(method, url):
    from ghsync.client import check_read_only
    with pytest.raises(Exception) as e:
        check_read_only(method, url)
    assert type(e.value).__name__ in ("ReadOnlyViolation", "InvalidURL")


def test_method_override_and_redirects_do_not_escape(w):
    seen = []

    def evil(req):
        seen.append(str(req.url))
        return httpx.Response(307, headers={"location": "https://evil.test/steal"})
    from ghsync.client import HealthClient
    from ghsync.errors import ApiError

    class T:
        def access_token(self, force_refresh=False):
            return "fake-CANARY-access"
    for follow in (False, True):
        http = httpx.Client(transport=httpx.MockTransport(evil), follow_redirects=follow)
        with pytest.raises(ApiError) as e:
            HealthClient(T(), http=http, sleep=lambda s: None).identity_ok()
        assert_clean(repr(e.value) + str(e.value.to_dict()), "redirect error")
    assert not any("evil" in u for u in seen)


def _strings(tree):
    """String constants that are not docstrings."""
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]


def test_no_foreign_host_in_source():
    ok = re.compile(r"(health|oauth2|www)\.googleapis\.com|accounts\.google\.com|localhost|127\.0\.0\.1|"
                    r"(myaccount|console\.cloud|developers)\.google\.com")
    for p in SOURCES:
        for s in _strings(ast.parse(p.read_text("utf-8"))):
            for host in re.findall(r"https?://([^/\s\"'{:?]+)", s.replace("\\", "")):
                assert ok.fullmatch(host), (p.name, host)


def test_no_shell_scheduler_eval_or_other_http_stack():
    banned_imports = {"subprocess", "requests", "urllib3", "aiohttp", "ftplib", "smtplib", "telnetlib", "pickle"}
    banned_calls = {"eval", "exec", "compile", "system", "popen"}
    for p in SOURCES:
        text = p.read_text("utf-8")
        for n in ast.walk(ast.parse(text)):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else \
                [n.module or ""] if isinstance(n, ast.ImportFrom) else []
            assert not {x.split(".")[0] for x in names} & banned_imports, (p.name, names)
            if isinstance(n, ast.Call):
                f = n.func
                called = f.id if isinstance(f, ast.Name) else ""
                attr = f"{getattr(f.value, 'id', '')}.{f.attr}" if isinstance(f, ast.Attribute) else ""
                assert called not in banned_calls and attr not in ("os.system", "os.popen"), (p.name, n.lineno)
        assert not re.search(r"launchctl|crontab -|LaunchAgents|systemctl|schtasks", text), p.name


def test_scripts_do_not_enable_a_scheduler():
    for p in (ROOT / "scripts").rglob("*"):
        if p.is_file():
            assert not re.search(r"launchctl|crontab|systemctl", p.read_text("utf-8")), p


def test_no_tls_or_yaml_shortcuts():
    for p in SOURCES:
        t = p.read_text("utf-8")
        assert not re.search(r"verify\s*=\s*False|CERT_NONE|_create_unverified|yaml\.(unsafe_load|full_load)", t), p


# ---- leaks -----------------------------------------------------------------------------------

def _state_text(w) -> str:
    """Everything ghsync left outside the vault, except the deliberate backup copies of notes."""
    if not w.state.exists():
        return ""
    return "\n".join(p.read_bytes().decode("latin-1") for p in w.state.rglob("*")
                     if p.is_file() and "backups" not in p.parts)


def test_no_leak_on_success(w, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    seed_canaries(w)
    from ghsync.runlog import report_to_dict
    report = w.engine().sync(D, D)
    assert report.ok
    assert VALUES["steps"] in w.path(D).read_text(), "canary never made it into the note: test is blind"
    assert VALUES["name"] in w.path(D).read_text()
    out = capfd.readouterr()
    assert_clean(caplog.text, "logging at DEBUG")
    assert_clean(out.out + out.err, "stdout/stderr")
    assert_clean(_state_text(w), "state folder")
    assert_clean(json.dumps(report_to_dict(report)), "report")


@pytest.mark.parametrize("break_it", [
    lambda g: g.fail(500, times=None), lambda g: g.fail(400, times=None, reason="CANARY-response-body-9f31"),
    lambda g: g.fail(401, times=None), lambda g: g.fail(403, times=None), lambda g: g.fail(429, times=None),
    lambda g: setattr(g, "revoked", True), lambda g: setattr(g, "token_status", 500),
    lambda g: setattr(g, "linked", False), lambda g: setattr(g, "granted", ()),
    lambda g: setattr(g, "granted", (*mg.FOUR_SCOPES, mg.PREFIX + "ecg.readonly")),
], ids=["500", "400", "401", "403", "429", "revoked", "token500", "unlinked", "noscopes", "extrascope"])
def test_no_leak_on_failure(w, caplog, capfd, break_it):
    caplog.set_level(logging.DEBUG)
    seed_canaries(w)
    break_it(w.google)
    from ghsync.errors import GhsyncError
    from ghsync.runlog import report_to_dict
    try:
        report = w.engine().sync(D, D)
        text = repr(report) + json.dumps(report_to_dict(report))
        assert not report.ok
    except GhsyncError as e:      # anything else is a bug in itself
        text = "".join(traceback.format_exception(e)) + repr(e)
    out = capfd.readouterr()
    assert_clean(text, "report or traceback")
    assert_clean(caplog.text + out.out + out.err, "logs")
    assert_clean(_state_text(w), "state folder")


def test_scope_wider_than_four_is_refused(w):
    w.google.granted = (*mg.FOUR_SCOPES, mg.PREFIX + "ecg.readonly")
    report = w.engine().sync(D, D)
    assert report.error and report.error["code"] == "scope_error"
    assert not any("health.googleapis.com" in u for _, u in w.google.requests)


def test_exception_chain_does_not_carry_the_request(w):
    """httpx exceptions keep the request, whose headers hold the bearer token."""
    def boom(req):
        if "oauth2" in str(req.url):
            return httpx.Response(200, json={"access_token": "fake-CANARY-access", "expires_in": 3599,
                                             "scope": " ".join(mg.FOUR_SCOPES)})
        raise httpx.ConnectError("CANARY-response-body-9f31", request=req)
    from ghsync.auth import TokenProvider
    from ghsync.client import HealthClient
    from ghsync.credentials import default_store
    http = httpx.Client(transport=httpx.MockTransport(boom))
    with pytest.raises(Exception) as e:
        HealthClient(TokenProvider(default_store(), http=http), http=http, sleep=lambda s: None).identity_ok()
    assert_clean("".join(traceback.format_exception(e.value)), "traceback")


def test_reprs_hide_secrets(w):
    from ghsync.auth import TokenProvider, auth_status
    from ghsync.credentials import CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, MemoryStore, default_store
    store = MemoryStore({CLIENT_ID: mg.CLIENT_ID, CLIENT_SECRET: mg.CLIENT_SECRET, REFRESH_TOKEN: mg.REFRESH_TOKEN})
    assert_clean(repr(default_store()), "default store")
    tokens = TokenProvider(store, http=w.google.client())
    tokens.access_token()
    client = w.client()
    client.identity_ok()
    for o in (store, tokens, client, w.engine()):
        assert_clean(repr(o) + str(o), type(o).__name__)
    assert_clean(json.dumps(auth_status(store), default=str), "auth_status")


def test_plaintext_keyring_backends_are_refused(monkeypatch):
    for k in CREDS:
        monkeypatch.delenv(k, raising=False)
    import keyring
    from keyring.backends import fail, null
    from ghsync.credentials import default_store
    from ghsync.errors import GhsyncError
    before = keyring.get_keyring()
    try:
        for backend in (fail.Keyring(), null.Keyring()):
            keyring.set_keyring(backend)
            with pytest.raises(GhsyncError):
                default_store().set("refresh_token", mg.REFRESH_TOKEN)
    finally:
        keyring.set_keyring(before)


def test_state_files_are_private(w):
    seed_canaries(w)
    w.path(D).write_text("---\nmood: ok\n---\nprivate\n")
    w.engine().sync(D, D)
    for p in [w.state, *w.state.rglob("*")]:
        assert p.stat().st_mode & 0o077 == 0, f"{p} is readable by others"


# ---- file system -----------------------------------------------------------------------------

def test_note_symlink_out_of_vault_is_refused(w, tmp_path):
    seed_canaries(w)
    outside = tmp_path / "outside.md"
    outside.write_text("do not touch\n")
    w.path(D).symlink_to(outside)
    assert not w.engine().sync(D, D).ok
    assert outside.read_text() == "do not touch\n" and w.path(D).is_symlink()


def test_daily_folder_symlink_out_of_vault_is_refused(w, tmp_path):
    seed_canaries(w)
    out = tmp_path / "elsewhere"
    out.mkdir()
    w.daily.rmdir()
    w.daily.symlink_to(out)
    assert not w.engine().sync(D, D).ok
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("text", ["../../etc/x", "2031-3-14", "2031-03-14/..", "2031-02-30", "", "20310314",
                                  "2031-03-1\n", "２０３１-03-14", "2031-W11-5", "0000-00-00"])
def test_date_input_cannot_be_a_path(text):
    from ghsync.config import parse_day
    from ghsync.errors import InvalidDateError
    with pytest.raises(InvalidDateError):
        parse_day(text)


# ---- repository hygiene ------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    ".env", ".env.local", "client_secret_123.json", "client_secret.json", "credentials.json", "token.json",
    "x.pem", "x.key", ".venv/x", "src/ghsync/__pycache__/x.pyc", "state/ledger.sqlite3", "ledger.sqlite3",
    "ledger.sqlite3-journal", "ledger.sqlite3-wal", "logs/x", "ghsync.log", "ghsync.log.1", "reports/x.json",
    "vault/x.md", "a/16 Health/Daily/2031-03-14.md", "2031-03-14.preview.md", "pilot-output/x.md",
])
def test_gitignore_covers(path):
    r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
    assert r.returncode == 0, f"{path} could be committed"


def _repo_files():
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, text=True,
                         capture_output=True, check=True).stdout.splitlines()
    return [ROOT / f for f in out if (ROOT / f).is_file()]


def test_no_real_secret_or_personal_data_in_repo():
    pats = [r"ya29\.[\w-]{20,}", r"\b1//0[\w-]{20,}", r"GOCSPX-[\w-]{10,}", r"AIza[\w-]{30,}",
            r"-----BEGIN [A-Z ]*PRIVATE KEY", r"\b\d{8,}-[a-z0-9]{20,}\.apps\.googleusercontent\.com",
            r"/Users/(?!you|me|name|<)[a-z]+/", r"[\w.]+@(gmail|perplexity|icloud)\."]
    for p in _repo_files():
        text = p.read_bytes().decode("utf-8", "replace")
        for pat in pats:
            m = re.search(pat, text)
            assert not m or "fake" in m[0].lower() or "example" in m[0].lower(), (p, pat)


def test_fixtures_are_fake():
    for p in (ROOT / "tests/fixtures").rglob("*.json"):
        text = p.read_text("utf-8")
        years = set(re.findall(r'"(\d{4})-\d\d-\d\dT', text)) | set(re.findall(r'"year":\s*(\d+)', text))
        assert years <= {"2030", "2031", "2032"}, (p.name, years)
        for ident in re.findall(r'"(?:healthUserId|legacyUserId|id|externalId)":\s*"([^"]+)"', text):
            assert "fake" in ident.lower() or len(set(ident)) == 1, (p.name, ident)   # 1111111111
        for ident in re.findall(r"users/([^/\"]+)/", text):
            assert ident == "me" or "fake" in ident.lower(), (p.name, ident)
