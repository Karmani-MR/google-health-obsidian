"""One minimal test per finding of the adversarial review (docs/SECURITY_REVIEW.md)."""
from __future__ import annotations

import json
import os
import signal
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from qa_helpers import CREDS, D, NOW, World, freeze_config_clock, mg, split_note, tree


@pytest.fixture
def w(tmp_path, monkeypatch):
    for k, v in CREDS.items():
        monkeypatch.setenv(k, v)
    freeze_config_clock(monkeypatch)
    return World(tmp_path)


def kill_child_at(w, patch, run):
    """Run `run` in a forked process that is SIGKILLed where `patch` puts die()."""
    pid = os.fork()
    if pid == 0:
        try:
            patch(lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL))
            run()
        finally:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, "the crash point was not reached"


# ---- crash safety ------------------------------------------------------------------------------

@pytest.mark.parametrize("legacy", [None, b"---\nmood: ok\n---\nmine\n"])
def test_kill_between_note_and_ledger_heals(w, legacy):
    from ghsync.ledger import Ledger
    mg.seed_day(w.google, D)
    if legacy:
        w.path(D).write_bytes(legacy)
    kill_child_at(w, lambda die: setattr(Ledger, "record", die), lambda: w.engine().sync(D, D))
    written = w.path(D).read_bytes()
    assert D not in Ledger(w.state).days()
    report = w.engine().nightly()
    assert report.error is None and w.path(D).read_bytes() == written
    assert Ledger(w.state).days()[D].status == "ok"
    if legacy:
        backups = [p.read_bytes() for p in (w.state / "backups").iterdir()]
        assert backups == [legacy]


def test_kill_before_ledger_in_old_backfill_is_still_reported_after_a_nightly(w):
    """nightly_through is already set, so nightly never revisits the backfill's unrecorded dates."""
    from ghsync.health import health_check
    from ghsync.ledger import Ledger
    from ghsync.credentials import MemoryStore
    assert w.engine().nightly().error is None
    start = D - timedelta(days=60)
    kill_child_at(w, lambda die: setattr(Ledger, "record", die),
                  lambda: w.engine().backfill(start, start + timedelta(days=2)))
    def told():
        return "did not finish" in " ".join(health_check(w.config(), MemoryStore(), now=NOW)["warnings"])
    assert told()
    w.engine().nightly()
    assert start in Ledger(w.state).days() or told(), "interrupted backfill forgotten without a trace"


def test_kill_while_publishing_leaves_no_orphan_after_next_run(w):
    mg.seed_day(w.google, D)
    from ghsync.notes import NoteWriter
    real = NoteWriter._publish_new

    def patch(die):
        def publish(temp, target):
            real(temp, target)
            die()
        NoteWriter._publish_new = staticmethod(publish)
    kill_child_at(w, patch, lambda: w.engine().sync(D, D))
    w.engine().sync(D, D)
    assert [p.name for p in w.daily.iterdir()] == [f"{D}.md"]


def test_unreadable_ledger_does_not_advance_the_nightly_mark(w, monkeypatch):
    from ghsync.ledger import Ledger
    w.engine().nightly()
    before = Ledger(w.state).nightly_through()
    w.now = NOW + timedelta(days=30)
    real = Ledger._read

    def flaky(self, sql, args=()):
        self._warn("The sync ledger is unreadable; its history was not used.")
        return []
    monkeypatch.setattr(Ledger, "_read", flaky)
    try:
        w.engine().nightly()
    except Exception:
        pass
    monkeypatch.setattr(Ledger, "_read", real)
    led = Ledger(w.state)
    gap = NOW.date() + timedelta(days=5)
    assert led.nightly_through() == before or gap in led.days(), "a 3 week gap was marked as handled"


def test_backfill_notices_that_a_settled_note_is_gone(w):
    d = D - timedelta(days=30)
    mg.seed_day(w.google, d)
    w.engine().sync(d, d)
    w.path(d).unlink()
    w.engine().backfill(d, d)
    assert w.path(d).exists()


# ---- auth ---------------------------------------------------------------------------------------

def test_default_http_clients_ignore_the_environment(monkeypatch):
    """client.py promises that env vars cannot reroute traffic; the token endpoint gets the bigger secret."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    from ghsync import auth
    with auth._client(None) as c:
        assert c.trust_env is False


def test_over_broad_grant_is_not_kept_anywhere(w):
    from ghsync import auth
    from ghsync.credentials import CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, MemoryStore
    from ghsync.errors import ScopeError
    calls = []

    def google(req):
        calls.append((str(req.url), req.content.decode()))
        if "revoke" in str(req.url):
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"access_token": "fake-CANARY-access", "expires_in": 3599,
                                         "refresh_token": "fake-CANARY-broad",
                                         "scope": " ".join(mg.FOUR_SCOPES) + " " + mg.PREFIX + "sleep.writeonly"})
    store = MemoryStore({CLIENT_ID: mg.CLIENT_ID, CLIENT_SECRET: mg.CLIENT_SECRET, REFRESH_TOKEN: "fake-old"})

    def browser(url):
        import threading
        q = httpx.URL(url).params
        threading.Thread(target=lambda: httpx.get(
            q["redirect_uri"], params={"state": q["state"], "code": "fake-code"}, trust_env=False)).start()
        return True
    with pytest.raises(ScopeError) as e:
        auth.login(store, port=0, http=httpx.Client(transport=httpx.MockTransport(google)), browser=browser,
                   echo=lambda s: None)
    for token in ("fake-CANARY-access", "fake-CANARY-broad"):
        assert token not in str(store._values) and token not in repr(e.value)
    assert store.get(REFRESH_TOKEN) == "fake-old"
    # Same for a refresh that suddenly returns more: no access token is handed out or remembered.
    tokens = auth.TokenProvider(store, http=httpx.Client(transport=httpx.MockTransport(google)))
    for _ in range(2):
        with pytest.raises(ScopeError):
            tokens.access_token()
    assert tokens._access is None and store.get(REFRESH_TOKEN) == "fake-old"


def test_status_works_when_every_credential_comes_from_the_environment(w):
    import keyring
    from keyring.backends import fail
    from ghsync.auth import auth_status
    from ghsync.credentials import default_store
    before = keyring.get_keyring()
    keyring.set_keyring(fail.Keyring())
    try:
        w.client().identity_ok()                  # signing in works without a keychain...
        assert auth_status(default_store())["refresh_token_stored"]     # ...so status must too
    finally:
        keyring.set_keyring(before)


def test_login_survives_a_stray_request_to_the_callback(w):
    """Any web page can load http://localhost:8765/oauth2callback while the user signs in."""
    from ghsync import auth
    from ghsync.credentials import CLIENT_ID, CLIENT_SECRET, MemoryStore
    g = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        "access_token": "fake-a", "expires_in": 3599, "refresh_token": "fake-r", "scope": " ".join(mg.FOUR_SCOPES)})))

    def browser(url):
        import threading
        q = httpx.URL(url).params

        def go():
            httpx.get(q["redirect_uri"], params={"x": "1"}, trust_env=False)
            try:
                httpx.get(q["redirect_uri"], params={"state": q["state"], "code": "fake-code"}, trust_env=False)
            except httpx.HTTPError:
                pass
        threading.Thread(target=go).start()
        return True
    auth.login(MemoryStore({CLIENT_ID: mg.CLIENT_ID, CLIENT_SECRET: mg.CLIENT_SECRET}), port=0, http=g,
               browser=browser, echo=lambda s: None, timeout=5)


# ---- client, fetch ----------------------------------------------------------------------------------

def test_error_reason_cannot_carry_an_id():
    from ghsync.client import _api_error
    e = _api_error(httpx.Response(500, json={"error": {"status": "INTERNAL", "details": [
        {"metadata": {"user": "CV5TKH", "consumer": "projects/123"}}]}}))
    assert "CV5TKH" not in str(e) + e.reason


def test_one_malformed_record_does_not_blank_other_dates(w):
    g = w.google
    g.session("exercise", f"{D}T12:00:00Z", f"{D}T12:30:00Z", exerciseType="OTHER", displayName="Good",
              metricsSummary={})
    bad = D - timedelta(days=5)
    g.session("exercise", f"{bad}T12:00:00Z", f"{bad}T12:30:00Z", exerciseType="OTHER", displayName="Bad",
              metricsSummary={"distanceMillimeters": -1})
    got = w.fetch(bad, D)
    assert got[D].values["exercise_sessions"], got[D].failed


# ---- hostile text -----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["<%* app.vault.delete(x) %>", "![x](https://evil.test/p.png)",
                                  "<img src=https://evil.test/p.png>", "`$= dv.x`"])
def test_exercise_name_carries_no_active_markup(w, name):
    w.google.session("exercise", f"{D}T12:00:00Z", f"{D}T12:30:00Z", exerciseType="OTHER", displayName=name,
                     metricsSummary={})
    w.engine().sync(D, D)
    text = split_note(w.path(D).read_bytes())[0]["exercise_sessions"][0]
    assert not any(t in text for t in ("<%", "![", "<img", "`")), text


# ---- MCP ---------------------------------------------------------------------------------------------

def _tool(name):
    import asyncio
    from ghsync.mcp_server import build_server
    return next(t for t in asyncio.run(build_server().list_tools()) if t.name == name)


def test_mcp_backfill_preview_writes_nothing_and_warns(w):
    """Owner decision: backfill_health(start, end) writes. dry_run is an optional third argument."""
    from test_e2e import _mcp
    tool = _tool("backfill_health")
    assert set(tool.input_schema["required"]) == {"start", "end"}
    assert tool.input_schema["properties"]["dry_run"]["default"] is False
    text = tool.description.lower()
    assert "confirm" in text and "92" in text
    mg.seed_day(w.google, D)
    before, state = tree(w.vault), w.state.exists() and tree(w.state)
    _, (preview, too_long) = _mcp(w, [
        ("backfill_health", {"start": str(D), "end": str(D), "dry_run": True}),
        ("backfill_health", {"start": str(D - timedelta(days=92)), "end": str(D)})])
    assert not preview.is_error and preview.structured_content["dry_run"] is True
    assert too_long.is_error, "93 days must be refused"
    assert tree(w.vault) == before and (w.state.exists() and tree(w.state)) == state
    _, (real,) = _mcp(w, [("backfill_health", {"start": str(D), "end": str(D)})])
    assert not real.is_error and w.fields(D)["steps"]


def test_mcp_tells_the_model_that_names_are_data():
    from ghsync.mcp_server import INSTRUCTIONS
    text = (INSTRUCTIONS + (_tool("get_health_day").description or "")).lower()
    assert "instructions" in text and "exercise" in text


# ---- limits, packaging -----------------------------------------------------------------------------------

def test_absurd_start_date_is_a_clean_usage_error(w):
    with w.google.serve() as served:
        p = w.cli(served, "day", "0001-01-01")
    assert p.returncode == 2, p.stderr


def test_shim_is_not_shipped_or_importable():
    import importlib.util
    import subprocess
    import sys
    root = Path(__file__).resolve().parent.parent
    code = "import sys, sitecustomize as s; print(getattr(s,'__file__',''))"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, text=True, capture_output=True)
    assert "_shim" not in out.stdout
    for p in (root / "src").rglob("*.py"):
        assert not any(x in p.read_text("utf-8") for x in ("QA_MOCK_URL", "QA_NOW", "_shim")), p
    import tomllib
    wheel = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/ghsync"]


# ---- note writing with real processes ----------------------------------------------------------

def test_two_real_processes_never_write_a_note_twice_or_corrupt_it(w):
    import subprocess
    import sys
    mg.seed_day(w.google, D)
    legacy = b"---\nmood: ok\n---\nmine\n"
    w.path(D).write_bytes(legacy)
    with w.google.serve() as served:
        cmd = [sys.executable, "-m", "ghsync.cli", "sync", str(D), str(D)]
        runs = [subprocess.Popen(cmd, env=w.env(served), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(4)]
        out = [(*p.communicate(timeout=120), p.returncode) for p in runs]
    assert any(code == 0 for *_, code in out), out
    assert all("Traceback" not in o + e for o, e, _ in out), out
    fields, body = split_note(w.path(D).read_bytes())
    assert fields["mood"] == "ok" and fields["steps"] and body == b"mine\n"
    assert [p.name for p in w.daily.iterdir()] == [w.path(D).name]
    assert [p.read_bytes() for p in (w.state / "backups").iterdir()] == [legacy]


def test_an_edit_between_fetch_and_write_survives(w):
    from ghsync.notes import NoteWriter
    mg.seed_day(w.google, D)
    w.path(D).write_bytes(b"---\nmood: ok\n---\nold\n")
    writer, real = w.writer(), NoteWriter._temp_file
    edited = b"---\nmood: great\n---\nnew words\n"

    def edit_first(target, content, mode):
        temp = real(target, content, mode)
        if target == w.path(D):
            target.write_bytes(edited)
        return temp
    writer._temp_file = edit_first
    report = w.engine(writer).sync(D, D)
    assert w.path(D).read_bytes() == edited
    assert D in [o.day for o in report.outcomes if o.status != "ok"]
    w.engine().nightly()
    fields, body = split_note(w.path(D).read_bytes())
    assert fields["mood"] == "great" and fields["steps"] and body == b"new words\n"


def test_private_note_is_never_readable_by_others_even_briefly(w):
    from ghsync.notes import NoteWriter
    mg.seed_day(w.google, D)
    w.path(D).write_bytes(b"---\nmood: ok\n---\nmine\n")
    w.path(D).chmod(0o600)
    writer, real, modes = w.writer(), NoteWriter._temp_file, []

    def watch(target, content, mode):
        temp = real(target, content, mode)
        modes.append(temp.stat().st_mode & 0o077)
        return temp
    writer._temp_file = watch
    w.engine(writer).sync(D, D)
    assert w.path(D).stat().st_mode & 0o777 == 0o600
    assert modes and not any(modes)
