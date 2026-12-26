"""Exit codes, output and argument handling. The engine is faked; test_e2e.py runs the real one."""
import json
import subprocess
import sys
from datetime import date

import pytest

import qa_helpers as qa
from ghsync import cli
from ghsync.credentials import MemoryStore
from ghsync.errors import (
    AccountNotLinkedError, ApiError, AuthError, ConfigError, LockedError, NotAuthorizedError, ReauthRequiredError,
)
from ghsync.models import DayOutcome, HealthDay, NoteResult, RunReport

D = date(2031, 3, 14)
SECRET = "fake-CANARY-secret"
VALUE = "4321987"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN"):
        monkeypatch.delenv(f"GHSYNC_{name}", raising=False)
    monkeypatch.setenv("GHSYNC_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("GHSYNC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GHSYNC_VAULT_PATH", str(tmp_path / "vault"))
    qa.freeze_config_clock(monkeypatch)
    store = MemoryStore({})
    monkeypatch.setattr(cli, "_store", lambda: store)
    return store


def report(status="ok", error=None, dry_run=False, **kw):
    note = NoteResult(D, f"16 Health/Daily/{D}.md", "would_update" if dry_run else "updated", f"+steps: {VALUE}")
    return RunReport("fake-run", "sync", D, D, dry_run, "2031-03-14T00:00:00Z",
                     outcomes=[DayOutcome(D, status, note, **kw)], error=error)


class Engine:
    def __init__(self, result):
        self.result, self.calls = result, []

    def _run(self, *args, **kw):
        self.calls.append((args, kw))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result
    sync = backfill = nightly = _run


@pytest.fixture
def engine(monkeypatch):
    def install(result):
        e = Engine(result)
        monkeypatch.setattr("ghsync.engine.build_engine", lambda config, store: e)
        return e
    return install


# -- usage -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [], ["fake"], ["auth"], ["day"], ["day", "14-03-2031"], ["day", "../../etc"], ["range", "2031-03-14"],
    ["sync", "2031-03-14", "2031-02-30"], ["auth", "set-client", "--secret", SECRET], ["nightly", "--dry-run"],
])
def test_wrong_usage_exits_2(argv, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2 and "Traceback" not in capsys.readouterr().err


def test_impossible_ranges_exit_2(capsys):
    assert cli.main(["range", "2031-03-14", "2031-03-10"]) == 2
    assert cli.main(["day", "2031-12-31"]) == 2          # the future
    assert "invalid_date" in capsys.readouterr().err


# -- writing commands ------------------------------------------------------------------------------

@pytest.mark.parametrize("result, code", [
    (report(), 0), (report("partial", failed_data_types={"sleep": "missing_scope"}), 1), (report("failed"), 1),
    (report("queued", error={"code": "vault_unavailable", "message": "m", "hint": "h"}), 1),
    (report("queued", error={"code": "reauth_required", "message": "m", "hint": "h"}), 3),
    (report("queued", error={"code": "not_authorized", "message": "m", "hint": "h"}), 3),
    (LockedError("busy"), 1), (ConfigError("no vault"), 2), (NotAuthorizedError("x"), 3), (AuthError("x"), 3),
    (RuntimeError(SECRET), 1),
])
@pytest.mark.parametrize("argv", [["sync", str(D), str(D)], ["backfill", str(D), str(D)], ["nightly"]])
def test_exit_codes_and_no_values_or_secrets(engine, capsys, result, code, argv):
    engine(result)
    assert cli.main(argv) == code
    out = "".join(capsys.readouterr())
    assert VALUE not in out and "CANARY" not in out and "Traceback" not in out


def test_dry_run_shows_the_diff(engine, capsys):
    e = engine(report(dry_run=True))
    assert cli.main(["sync", str(D), str(D), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert VALUE in out and "nothing was written" in out
    assert e.calls == [((D, D), {"dry_run": True})]
    cli.main(["backfill", str(D), str(D), "--force", "--dry-run"])
    assert e.calls[-1] == ((D, D), {"force": True, "dry_run": True})


def test_skipped_backfill_date_says_so(engine, capsys):
    r = report()
    r.outcomes[0].note = None
    engine(r)
    assert cli.main(["backfill", str(D), str(D)]) == 0 and "already complete" in capsys.readouterr().out


# -- reading commands ------------------------------------------------------------------------------

def fake_read(monkeypatch, **kw):
    monkeypatch.setattr("ghsync.fetch.read_range", lambda config, store, start, end: {
        start: HealthDay(start, values={"steps": 0, "exercise_sessions": ["07:15 Fake Run, 32 min"]}, **kw)})


def test_day_text_and_json(monkeypatch, capsys):
    fake_read(monkeypatch)
    assert cli.main(["day", str(D), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["groups"]["activity"]["steps"] == 0 and data["groups"]["sleep"]["sleep_hours"] is None
    assert cli.main(["day", str(D)]) == 0
    assert "Fake Run" in capsys.readouterr().out
    assert cli.main(["range", str(D), str(D), "--json"]) == 0
    assert [d["date"] for d in json.loads(capsys.readouterr().out)] == [str(D)]


def test_partial_read_exits_1_and_keeps_json_clean(monkeypatch, capsys):
    fake_read(monkeypatch, failed={"sleep": "missing_scope"})
    assert cli.main(["day", str(D), "--json"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["failed_data_types"] == {"sleep": "missing_scope"} and "missing_scope" in err


def test_not_signed_in_exits_3(capsys):
    assert cli.main(["day", str(D)]) == 3
    assert "Run: ghsync auth" in capsys.readouterr().err


# -- auth ------------------------------------------------------------------------------------------

CLIENT = {"client_id": "fake-1.apps.googleusercontent.com", "client_secret": SECRET}


@pytest.mark.parametrize("key", ["web", "installed"])
def test_set_client_from_file(isolated, tmp_path, capsys, key):
    path = tmp_path / "client.json"
    path.write_text(json.dumps({key: CLIENT}))
    assert cli.main(["auth", "set-client", "--file", str(path)]) == 0
    assert isolated.get("client_secret") == SECRET and "CANARY" not in "".join(capsys.readouterr())


@pytest.mark.parametrize("content", [SECRET, "[]", json.dumps({"web": {"client_id": SECRET}}), None])
def test_bad_client_file(tmp_path, capsys, content):
    path = tmp_path / "client.json"
    if content is not None:
        path.write_text(content)
    assert cli.main(["auth", "set-client", "--file", str(path)]) == 2
    assert "CANARY" not in "".join(capsys.readouterr())


@pytest.fixture
def login(monkeypatch):
    def install(identity, missing=frozenset(), warnings=()):
        from ghsync.auth import LoginResult

        def identity_ok(self):
            if isinstance(identity, Exception):
                raise identity
            return identity
        monkeypatch.setattr("ghsync.auth.login",
                            lambda store, **kw: LoginResult(frozenset(), missing, warnings=warnings))
        monkeypatch.setattr("ghsync.client.HealthClient.identity_ok", identity_ok)
    return install


@pytest.mark.parametrize("identity, code", [
    (True, 0), (False, 1), (AccountNotLinkedError("x"), 1), (ReauthRequiredError("x"), 3), (ApiError("x"), 1)])
def test_login_checks_the_account(login, identity, code, capsys):
    login(identity)
    assert cli.main(["auth", "login"]) == code
    err = capsys.readouterr().err
    if identity is False or isinstance(identity, AccountNotLinkedError):
        assert "ACCOUNT_NOT_LINKED" in err and "Google Health app" in err


def test_login_with_a_missing_permission_warns(login, capsys):
    login(True, frozenset({"fake-scope"}), ("Not granted: sleep.",))
    assert cli.main(["auth", "login"]) == 1 and "Not granted: sleep." in capsys.readouterr().err


def test_auth_status(isolated, capsys):
    assert cli.main(["auth", "status"]) == 3
    for name, value in {**CLIENT, "refresh_token": SECRET}.items():
        isolated.set(name, value)
    assert cli.main(["auth", "status"]) == 0
    assert "CANARY" not in capsys.readouterr().out


# -- status, doctor, pilot, module entry -----------------------------------------------------------

@pytest.mark.parametrize("argv, online", [(["status"], False), (["doctor"], False), (["doctor", "--online"], True)])
def test_status_and_doctor(monkeypatch, capsys, argv, online):
    seen = []
    monkeypatch.setattr("ghsync.health.health_check",
                        lambda config, store, online: seen.append(online) or {"ok": not online})
    assert cli.main(argv) == int(online) and seen == [online]
    assert "ok" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("error, ok, code", [
    (None, True, 0), (None, False, 1), ({"code": "reauth_required"}, False, 3)])
def test_pilot(monkeypatch, error, ok, code):
    from ghsync.pilot import PilotResult
    seen = []
    monkeypatch.setattr("ghsync.pilot.run_pilot",
                        lambda config, store, day: seen.append(day) or PilotResult(D, ok=ok, error=error))
    assert cli.main(["pilot"]) == code and cli.main(["pilot", str(D)]) == code
    assert seen == [None, D]


def test_runs_as_a_module():
    r = subprocess.run([sys.executable, "-m", "ghsync.cli", "--help"], capture_output=True, text=True,
                       env={"PYTHONPATH": str(qa.SRC)})
    assert r.returncode == 0 and "nightly" in r.stdout
