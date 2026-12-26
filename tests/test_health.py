import json
import sys
import types
from datetime import timedelta

import pytest

from reliability_fakes import CANARY, FakeWriter, World, d
import ghsync.auth
import ghsync.client
from ghsync.auth import SCOPES
from ghsync.credentials import MemoryStore
from ghsync.errors import AuthError, ReauthRequiredError
from ghsync.health import health_check

SECRETS = {"client_id": "fake-id.apps.example", "client_secret": "GOCSPX-fake", "refresh_token": "1//fake"}


@pytest.fixture
def w(tmp_path, monkeypatch):
    class Writer(FakeWriter):
        def __init__(self, vault, daily_dir, *, now=None, backup_dir=None):
            super().__init__(vault, daily_dir)
    monkeypatch.setitem(sys.modules, "ghsync.notes", types.SimpleNamespace(NoteWriter=Writer))
    world = World(tmp_path)
    world.status = {"client_configured": True, "refresh_token_stored": True, "granted_scopes": list(SCOPES),
                    "missing_scopes": [], "sign_in_time_limited": False, "sign_in_expires_soon": False,
                    "sign_in_expired": False}

    def auth_status(store):
        if isinstance(world.status, Exception):
            raise world.status
        return world.status
    monkeypatch.setattr(ghsync.auth, "auth_status", auth_status)
    world.check = lambda **kw: health_check(world.config, MemoryStore(SECRETS), now=world.now, **kw)
    return world


def test_new_install_is_healthy_and_checking_creates_nothing(w):
    r = w.check()
    assert r["ok"] and r["warnings"] == [] and r["last_nightly"] is None, r
    assert set(r["checks"]) == {"config", "vault", "credentials", "scopes", "ledger"}
    assert not w.state.exists() and list(w.vault.iterdir()) == []


def test_real_auth_status_without_credentials(w, monkeypatch):
    monkeypatch.undo()
    r = health_check(w.config, MemoryStore(), now=w.now)
    assert not r["ok"] and r["checks"]["credentials"]["code"] == "not_authorized"


@pytest.mark.parametrize("change, check, code", [
    ({"client_configured": False}, "credentials", "not_authorized"),
    ({"refresh_token_stored": False, "granted_scopes": None}, "credentials", "not_authorized"),
    ({"sign_in_expired": True}, "credentials", "reauth_required"),
    ({"granted_scopes": list(SCOPES[:3])}, "scopes", "missing_scope"),
    ({"granted_scopes": [*SCOPES, "https://www.googleapis.com/auth/fake.write"]}, "scopes", "scope_error"),
])
def test_sign_in_problems(w, change, check, code):
    w.status |= change
    r = w.check()
    assert not r["ok"] and r["checks"][check]["code"] == code and r["checks"][check]["hint"]


def test_unknown_scopes_offline_are_not_an_error(w):
    w.status["granted_scopes"] = None
    r = w.check()
    assert r["ok"] and "ghsync doctor --online" in r["checks"]["scopes"]["detail"]


def test_testing_mode_sign_in_is_warned_about(w):
    w.status |= {"sign_in_time_limited": True, "sign_in_expires_soon": True}
    r = w.check()
    assert r["ok"] and any("expires soon" in x for x in r["warnings"])
    assert any("Testing" in x for x in r["warnings"])


def test_locked_keychain(w):
    w.status = AuthError("The keychain is locked.", hint="Unlock it.")
    c = w.check()["checks"]
    assert c["credentials"]["code"] == "auth_error" and c["scopes"]["code"] == "not_checked"


def test_vault_missing_or_read_only(w, monkeypatch):
    monkeypatch.setattr("ghsync.health.os.access", lambda *a: False)
    assert w.check()["checks"]["vault"]["code"] == "vault_not_writable"
    w.vault.rmdir()
    assert w.check()["checks"]["vault"]["code"] == "vault_unavailable"
    assert not w.vault.exists()


def test_vault_blocked_by_macos_privacy(w, monkeypatch):
    def blocked(path):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr("ghsync.engine.os.scandir", blocked)
    c = w.check()["checks"]["vault"]
    assert c["code"] == "vault_unavailable" and "privacy" in c["hint"]


def test_open_dates_and_last_nightly(w):
    day = d("2031-01-10")
    w.google.failed[day] = {"sleep": "api_error"}
    w.engine().sync(day, day)
    w.engine().nightly()
    w.google.failed[day] = {"sleep": "api_error"}
    r = w.check()
    assert r["open_dates"] == {"queued": [], "failed": [], "partial": [str(day)]}
    assert any("1 dates partial (api_error)" in x for x in r["warnings"])
    assert r["last_nightly"]["ok"] is False and r["last_good_nightly"]
    assert r["ok"]                      # setup is fine, the date is only waiting


def test_stale_schedule_is_noticed(w):
    w.engine().nightly()
    w.now += timedelta(hours=35)
    assert w.check()["warnings"] == []
    w.now += timedelta(hours=2)
    assert any("No good nightly run since" in x for x in w.check()["warnings"])


def test_failing_nightly_is_noticed(w):
    w.google.always = ReauthRequiredError("x")
    w.engine().nightly()
    r = w.check()
    assert "No nightly run has worked yet." in r["warnings"]
    assert "The last nightly run was stopped by reauth_required." in r["warnings"]


def test_unfinished_run_is_noticed(w):
    def stop(day):
        raise KeyboardInterrupt
    w.writer.write = stop
    with pytest.raises(KeyboardInterrupt):
        w.engine().backfill(d("2031-01-01"), d("2031-01-05"))
    del w.writer.write

    def told():
        return any("backfill (2031-01-01 to 2031-01-05) did not finish" in x for x in w.check()["warnings"])
    assert told()
    w.engine().nightly()
    assert told()                       # later runs do not hide it
    assert "backfill from 2031-01-01 to 2031-01-05 did not finish" in (w.state / "ghsync.log").read_text()
    w.engine().backfill(d("2031-01-01"), d("2031-01-05"))
    assert not told()


def test_damaged_ledger_before_and_after_recovery(w):
    w.engine().nightly()
    db = w.state / "ledger.sqlite3"
    db.write_bytes(b"garbage" * 999)
    r = w.check()
    assert not r["ok"] and r["checks"]["ledger"]["code"] == "ledger_error"
    assert db.read_bytes() == b"garbage" * 999
    w.engine().nightly()
    r = w.check()
    assert r["ok"] and any("Run a backfill" in x for x in r["warnings"])


def test_online(w, monkeypatch):
    seen = {"linked": True, "error": None}

    class Tokens:
        def __init__(self, store): ...
        def access_token(self, *, force_refresh=False):
            assert force_refresh
            if seen["error"]:
                raise seen["error"]
            return "ya29.fake"
        def granted_scopes(self):
            return frozenset(SCOPES[1:])

    class Client:
        def __init__(self, tokens, *, source_family): ...
        def __enter__(self): return self
        def __exit__(self, *a): seen["closed"] = True
        def identity_ok(self): return seen["linked"]
    monkeypatch.setattr(ghsync.auth, "TokenProvider", Tokens)
    monkeypatch.setattr(ghsync.client, "HealthClient", Client)
    c = w.check(online=True)["checks"]
    assert c["token"]["ok"] and c["identity"]["ok"] and seen["closed"]
    assert c["scopes"]["code"] == "missing_scope"            # Google's answer beats the stored one
    seen["linked"] = False
    assert w.check(online=True)["checks"]["identity"]["code"] == "account_not_linked"
    seen["error"] = ReauthRequiredError("expired")
    c = w.check(online=True)["checks"]
    assert c["token"]["code"] == "reauth_required" and c["identity"]["code"] == "not_checked"


def test_output_has_no_secret_or_value(w):
    w.engine().nightly()
    text = json.dumps(w.check())            # also proves it is JSON-safe
    assert not any(s in text for s in (*SECRETS.values(), str(CANARY)))


def test_with_the_real_note_writer(w, monkeypatch):
    monkeypatch.delitem(sys.modules, "ghsync.notes")
    assert w.check()["checks"]["vault"]["code"] == "vault_unavailable"      # no `16 Health` folder
    (w.vault / "16 Health").mkdir()
    assert w.check()["ok"] and list((w.vault / "16 Health").iterdir()) == []
