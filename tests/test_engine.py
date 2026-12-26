import json
import logging
import multiprocessing
import os
import signal
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from reliability_fakes import CANARY, TODAY, World, d
from ghsync.config import days_between
from ghsync.engine import CHUNK_DAYS, chunk_days
from ghsync.errors import (
    AccountNotLinkedError, ApiError, InvalidDateError, LockedError, NoteConflictError, ReauthRequiredError,
    VaultUnavailableError,
)
from ghsync.ledger import Ledger, LedgerError, run_lock
from ghsync.models import DATA_TYPES
from ghsync.runlog import LOG_NAME, RedactingFormatter, redact

MP = multiprocessing.get_context("spawn")
YESTERDAY = TODAY - timedelta(days=1)
OLD = d("2031-01-10")          # far outside the recheck window


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def statuses(report):
    return {o.day: o.status for o in report.outcomes}


# ---- which dates -------------------------------------------------------------------------------

def test_first_nightly_is_the_recheck_window(w):
    report = w.engine().nightly()
    assert report.ok and w.google.dates == days_between(d("2031-03-13"), YESTERDAY)
    assert (report.start, report.end) == (d("2031-03-13"), YESTERDAY)


def test_mac_off_for_three_weeks_leaves_no_gap(w):
    w.engine().nightly()
    w.later(21)
    assert w.engine().nightly().ok
    assert set(days_between(d("2031-03-13"), d("2031-04-09"))) == set(w.ledger.days())
    assert max(b - a for a, b in w.google.calls) < timedelta(days=CHUNK_DAYS)
    assert YESTERDAY in w.google.dates, "last night's newest date was never final"


def test_a_manual_sync_of_a_recent_date_does_not_hide_a_gap(w):
    w.engine().nightly()
    w.later(21)
    w.engine().sync(d("2031-04-09"), d("2031-04-09"))
    w.engine().nightly()
    assert set(days_between(d("2031-03-13"), d("2031-04-09"))) <= set(w.ledger.days())


def test_backfilling_old_dates_does_not_make_nightly_fill_everything_since(w):
    w.engine().nightly()
    w.engine().backfill(d("2030-01-01"), d("2030-01-03"))
    w.later(1)
    w.engine().nightly()
    assert w.google.dates == days_between(d("2031-03-14"), d("2031-03-20"))


def test_recent_dates_are_read_again_until_the_window_has_passed(w):
    day = YESTERDAY
    w.engine().sync(day, day)
    assert w.ledger.get(day).status == "ok" and not w.ledger.get(day).settled
    w.later(5)          # one day short of a full window
    w.engine().nightly()
    assert day in w.google.dates and not w.ledger.get(day).settled
    w.later(1)
    w.engine().nightly()
    assert w.ledger.get(day).settled
    w.later(1)
    w.engine().nightly()
    assert day not in w.google.dates


def test_late_sync_from_the_phone_is_picked_up(w):
    w.google.steps[YESTERDAY] = 11
    w.engine().nightly()
    first = w.ledger.get(YESTERDAY).last_changed
    w.later(2)
    w.google.steps[YESTERDAY] = 22
    report = w.engine().nightly()
    outcome = next(o for o in report.outcomes if o.day == YESTERDAY)
    assert outcome.note.status == "updated" and "22" in (w.daily / f"{YESTERDAY}.md").read_text()
    row = w.ledger.get(YESTERDAY)
    assert row.last_changed > first and row.last_checked == row.last_changed


def test_today_only_on_request_and_never_final(w):
    w.engine().nightly()
    assert TODAY not in w.google.dates
    assert w.engine().sync(TODAY, TODAY).ok
    assert not w.ledger.get(TODAY).settled
    w.google.calls.clear()
    w.engine().backfill(TODAY, TODAY)
    assert w.google.dates == [TODAY]
    with pytest.raises(InvalidDateError):
        w.engine().sync(TODAY, TODAY + timedelta(days=1))
    with pytest.raises(InvalidDateError):
        w.engine().backfill(TODAY, YESTERDAY)


@pytest.mark.parametrize("utc, yesterday", [
    ("2031-03-20T03:59", "2031-03-18"),        # 23:59 on the 19th in New York
    ("2031-03-20T04:01", "2031-03-19"),
    ("2031-01-01T04:30", "2030-12-30"),        # still 2030 in New York
    ("2031-01-01T05:30", "2030-12-31"),
])
def test_yesterday_follows_the_owners_timezone(tmp_path, utc, yesterday):
    w = World(tmp_path, now=datetime.fromisoformat(utc).replace(tzinfo=timezone.utc))
    w.engine().nightly()
    assert w.google.dates[-1] == d(yesterday)


@pytest.mark.parametrize("start, end, count", [
    ("2030-12-20", "2031-01-12", 24),          # year boundary
    ("2031-02-25", "2031-03-15", 19),          # clocks go forward on 9 March
    ("2030-10-28", "2030-11-10", 14),          # clocks go back on 3 November
    ("2028-02-20", "2028-03-05", 15),          # leap day
])
def test_ranges_have_every_date_once(w, start, end, count):
    report = w.engine().backfill(d(start), d(end))
    assert report.ok and len(w.google.dates) == count
    assert w.google.dates == days_between(d(start), d(end)) == [o.day for o in report.outcomes]
    assert w.notes() == [str(x) for x in w.google.dates]


def test_chunk_days():
    days = days_between(d("2031-01-01"), d("2031-01-30"))
    assert [len(c) for c in chunk_days(days)] == [14, 14, 2]
    assert [len(c) for c in chunk_days(days[:3] + days[5:7] + days[:1])] == [3, 2]
    assert chunk_days([]) == []


# ---- backfill ------------------------------------------------------------------------------------

def test_backfill_skips_settled_dates_unless_forced(w):
    end = OLD + timedelta(days=19)
    w.engine().backfill(OLD, end)
    w.google.calls.clear()
    again = w.engine().backfill(OLD, end)
    assert again.ok and len(again.outcomes) == 20 and w.google.calls == []
    w.engine().backfill(OLD, end, force=True)
    assert len(w.google.dates) == 20


def _backfill_until_killed(tmp, start, end, after):
    w = World(tmp)
    real, done = w.writer.write, []

    def write(day):
        if len(done) == after:
            os.kill(os.getpid(), signal.SIGKILL)
        done.append(day)
        return real(day)
    w.writer.write = write
    w.engine().backfill(start, end)


def test_killed_backfill_resumes_where_it_stopped(tmp_path, w):
    end = OLD + timedelta(days=39)
    p = MP.Process(target=_backfill_until_killed, args=(tmp_path, OLD, end, 20))
    p.start()
    p.join(60)
    assert p.exitcode == -signal.SIGKILL
    assert len(w.notes()) == 20 and len(w.ledger.days()) == 20
    assert w.ledger.runs(limit=1)[0]["finished_at"] is None
    report = w.engine().backfill(OLD, end)
    assert report.ok and len(report.outcomes) == 40
    assert w.google.dates == days_between(OLD + timedelta(days=20), end)
    assert len(w.notes()) == 40


def test_kill_between_note_and_ledger_only_repeats_that_date(w):
    w.writer.write(w.google(None, OLD, OLD, None)[OLD])       # note saved, ledger row lost
    report = w.engine().backfill(OLD, OLD)
    assert report.outcomes[0].note.status == "unchanged" and w.ledger.get(OLD).settled


def _backfill(tmp, start, end, ready, go, out):
    w = World(tmp)
    real = w.google.__call__

    def slow(*a):
        ready.set()
        go.wait(30)
        return real(*a)
    w.google = slow
    w.engine().backfill(start, end)
    out.put("finished")


def test_second_run_is_refused_while_one_is_working(tmp_path, w):
    ready, go, out = MP.Event(), MP.Event(), MP.Queue()
    p = MP.Process(target=_backfill, args=(tmp_path, OLD, OLD, ready, go, out))
    p.start()
    try:
        assert ready.wait(30)
        with pytest.raises(LockedError):
            w.engine().nightly()
        assert w.google.calls == [] and w.notes() == []
        assert w.engine().sync(OLD, OLD, dry_run=True).ok      # a preview needs no lock
    finally:
        go.set()
        p.join(30)
    assert out.get(timeout=5) == "finished"
    assert w.engine().nightly().ok


def test_backfill_writes_a_settled_date_again_if_its_note_is_gone(w):
    w.engine().backfill(OLD, OLD + timedelta(days=2))
    (w.daily / f"{OLD}.md").unlink()
    w.google.calls.clear()
    w.engine().backfill(OLD, OLD + timedelta(days=2))
    assert w.google.dates == [OLD] and str(OLD) in w.notes()
    w.google.calls.clear()
    w.vault.rename(w.vault.with_name("away"))
    w.engine().backfill(OLD, OLD)
    assert w.google.calls == [] and w.ledger.get(OLD).settled      # an unmounted vault proves nothing


def test_unreadable_ledger_stops_the_run_and_keeps_the_gap(w, monkeypatch):
    w.engine().nightly()
    before = w.ledger.nightly_through()
    w.later(21)

    def unreadable(self, sql, args=()):
        self._warn("The sync ledger is unreadable; its history was not used.")
        return []
    with monkeypatch.context() as m:
        m.setattr(Ledger, "_read", unreadable)
        with pytest.raises(LedgerError):
            w.engine().nightly()
    assert w.google.calls == [] and w.ledger.nightly_through() == before
    assert w.engine().nightly().ok
    assert set(days_between(d("2031-03-13"), d("2031-04-09"))) <= set(w.ledger.days())


def test_nightly_mark_stays_if_a_gap_date_was_not_recorded(w, monkeypatch):
    w.engine().nightly()
    before = w.ledger.nightly_through()
    w.later(21)
    real = Ledger.record
    with monkeypatch.context() as m:
        m.setattr(Ledger, "record", lambda self, day, *a, **k: None if day == d("2031-03-25")
                  else real(self, day, *a, **k))
        w.engine().nightly()
    assert w.ledger.nightly_through() == before
    w.engine().nightly()
    assert w.ledger.get(d("2031-03-25")).status == "ok" and w.ledger.nightly_through() == d("2031-04-09")


# ---- vault ---------------------------------------------------------------------------------------

def test_vault_unmounted_then_back(w):
    away = w.vault.rename(w.vault.with_name("away"))
    report = w.engine().sync(OLD, OLD + timedelta(days=1))
    nightly = w.engine().nightly()
    assert w.google.calls == [] and not w.vault.exists()
    assert set(statuses(report).values()) | set(statuses(nightly).values()) == {"queued"}
    assert report.error["code"] == nightly.error["code"] == "vault_unavailable"
    away.rename(w.vault)
    w.later(1)
    assert w.engine().nightly().ok
    assert {str(OLD), str(OLD + timedelta(days=1)), str(YESTERDAY)} <= set(w.notes())
    assert w.ledger.get(OLD).settled


def test_vault_lost_in_the_middle(w):
    real = w.writer.write

    def write(day):
        if day.day == OLD + timedelta(days=5):
            w.vault.rename(w.vault.with_name("away"))
        return real(day)
    w.writer.write = write
    report = w.engine().backfill(OLD, OLD + timedelta(days=29))
    got = list(statuses(report).values())
    assert got == ["ok"] * 5 + ["queued"] * 25 and len(w.google.calls) == 1
    assert not w.vault.exists()


def test_macos_privacy_block_is_queued_with_a_hint(w):
    def blocked():
        raise PermissionError(1, "Operation not permitted")
    w.writer.check_vault = blocked
    report = w.engine().sync(OLD, OLD)
    assert report.outcomes[0].status == "queued" and w.google.calls == []
    assert "EPERM" in report.error["message"] and "privacy" in report.error["hint"]


# ---- failures ------------------------------------------------------------------------------------

def test_one_bad_note_does_not_stop_the_others(w):
    w.writer.errors = {OLD: NoteConflictError("changed"), OLD + timedelta(days=1): OSError(28, "full"),
                       OLD + timedelta(days=2): ValueError(f"steps {CANARY}")}
    report = w.engine().backfill(OLD, OLD + timedelta(days=4))
    assert [o.status for o in report.outcomes] == ["failed"] * 3 + ["ok"] * 2 and report.error is None
    codes = [o.error["code"] for o in report.outcomes[:3]]
    assert codes == [NoteConflictError.code, "io_error", "internal_error"]
    assert "ENOSPC" in report.outcomes[1].error["message"]
    w.writer.errors = {}
    w.google.calls.clear()
    assert w.engine().nightly().ok
    assert set(days_between(OLD, OLD + timedelta(days=2))) <= set(w.google.dates)
    assert not {OLD + timedelta(days=3), OLD + timedelta(days=4)} & set(w.google.dates)


def test_partial_day_is_written_and_read_again(w):
    w.google.failed[OLD] = {"sleep": "api_error", "weight": "missing_scope"}
    report = w.engine().sync(OLD, OLD)
    out = report.outcomes[0]
    assert (out.status, out.error["code"], out.failed_data_types) == ("partial", "api_error",
                                                                     w.google.failed[OLD])
    assert w.notes() == [str(OLD)] and not w.ledger.get(OLD).settled
    w.google.failed.clear()
    w.engine().nightly()
    assert w.ledger.get(OLD).settled


def test_day_with_nothing_readable_writes_no_note(w):
    w.google.failed[OLD] = dict.fromkeys(DATA_TYPES, "api_error")
    report = w.engine().sync(OLD, OLD)
    assert report.outcomes[0].status == "failed" and w.notes() == []


def test_missing_permission_does_not_reread_old_dates_every_night(w):
    every = days_between(OLD, TODAY)
    w.google.failed = {x: {"sleep": "missing_scope"} for x in every}
    w.engine().backfill(OLD, OLD + timedelta(days=9))
    w.google.calls.clear()
    report = w.engine().nightly()
    assert OLD not in w.google.dates and statuses(report)[OLD] == "partial"
    w.google.failed = {}
    w.google.calls.clear()
    assert w.engine().nightly().ok and OLD in w.google.dates


@pytest.mark.parametrize("error, code", [(ReauthRequiredError("signed out"), "reauth_required"),
                                         (AccountNotLinkedError("none", status=400), "account_not_linked")])
def test_sign_in_failure_accounts_for_every_date(w, error, code):
    w.google.raises = [None, error]
    report = w.engine().backfill(OLD, OLD + timedelta(days=39))
    assert report.error["code"] == code and len(w.google.calls) == 2
    assert list(statuses(report).values()) == ["ok"] * 14 + ["failed"] * 26
    rows = w.ledger.days()
    assert len(rows) == 40 and {r.error for r in rows.values() if r.status == "failed"} == {code}
    w.google.calls.clear()
    assert w.engine().nightly().ok                  # signed in again: everything is caught up
    assert w.notes() == [str(x) for x in days_between(OLD, YESTERDAY)]


def test_one_failed_read_does_not_stop_the_rest_but_an_outage_does(w):
    w.google.raises = [ApiError("busy", status=503, retryable=True)]
    report = w.engine().backfill(OLD, OLD + timedelta(days=39))
    assert report.error is None
    assert list(statuses(report).values()) == ["failed"] * 14 + ["ok"] * 26

    w.google.always, w.google.calls = httpx.ConnectError("offline"), []
    report = w.engine().backfill(OLD, OLD + timedelta(days=59), force=True)
    assert len(w.google.calls) == 2 and report.error["code"] == "network_error"
    assert list(statuses(report).values()) == ["failed"] * 28 + ["queued"] * 32


def test_nightly_serves_yesterday_before_old_dates(w):
    w.google.raises = [ReauthRequiredError("x")]
    w.engine().sync(OLD, OLD)
    w.google.raises = [None, ReauthRequiredError("x")]
    report = w.engine().nightly()
    assert statuses(report)[YESTERDAY] == "ok" and statuses(report)[OLD] == "failed"


def test_damaged_ledger_does_not_stop_the_night(w):
    w.engine().nightly()
    (w.state / "ledger.sqlite3").write_bytes(b"garbage" * 999)
    assert w.engine().nightly().ok
    assert len(list(w.state.glob("ledger.corrupt-*"))) == 1 and w.ledger.days()
    assert "damaged" in (w.state / LOG_NAME).read_text()


# ---- dry run and privacy ---------------------------------------------------------------------------

@pytest.mark.parametrize("call", [lambda e: e.sync(OLD, OLD, dry_run=True),
                                  lambda e: e.backfill(OLD, OLD, dry_run=True),
                                  lambda e: e.nightly(dry_run=True)])
def test_dry_run_leaves_no_trace(w, call):
    report = call(w.engine())
    assert report.ok and report.dry_run
    assert {o.note.status for o in report.outcomes} == {"would_create"} and report.outcomes[0].note.diff
    assert w.notes() == [] and not w.state.exists()


def test_dry_run_without_a_vault_says_nothing_was_queued(w):
    w.vault.rmdir()
    report = w.engine().sync(OLD, OLD, dry_run=True)
    assert report.outcomes[0].status == "failed" and "nothing was queued" in report.error["hint"]
    assert not w.state.exists() and not w.vault.exists()


def test_reports_and_logs_have_codes_but_no_values(w):
    w.google.failed[YESTERDAY] = {"sleep": "api_error"}
    w.writer.errors[d("2031-03-18")] = ValueError(f"cannot store {CANARY}")
    report = w.engine().nightly()
    assert str(CANARY) in report.outcomes[0].note.diff                 # the caller may show it
    assert str(CANARY).encode() not in w.state_bytes()
    saved = json.loads((w.state / "reports" / f"{report.run_id}.json").read_text())
    assert saved["counts"] == {"ok": 5, "partial": 1, "failed": 1} and saved["ok"] is False
    assert saved["days"][-1]["failed_data_types"] == {"sleep": "api_error"}
    assert saved["days"][-2]["error"]["code"] == "internal_error"
    log = (w.state / LOG_NAME).read_text()
    assert "sleep(api_error)" in log and "internal_error" in log
    for p in w.state.rglob("*"):
        assert p.stat().st_mode & 0o077 == 0, p


def test_interrupted_run_is_logged_and_releases_everything(w):
    def stop(day):
        raise KeyboardInterrupt
    w.writer.write = stop
    handlers = list(logging.getLogger("ghsync").handlers)
    with pytest.raises(KeyboardInterrupt):
        w.engine().sync(OLD, OLD)
    assert logging.getLogger("ghsync").handlers == handlers
    assert "stopped early: KeyboardInterrupt" in (w.state / LOG_NAME).read_text()
    with run_lock(w.state, wait=0):
        assert Ledger(w.state).runs()[0]["finished_at"] is None


@pytest.mark.parametrize("text", [
    "token ya29.fake-Token_1", "1//0fake-refresh", "GOCSPX-fakeSecret", "Authorization: Bearer fakeSecret",
    "eyJfake.fakeSecret.fake", "fake.person@example.com", '{"refresh_token": "fakeSecret"}',
    f"steps: {CANARY}", f'"weight_kg": {CANARY}', f"weight_kg={CANARY}",
])
def test_redaction(text):
    clean = redact(f"before {text} after")
    assert "[redacted]" in clean and clean.startswith("before")
    for leak in ("fake", str(CANARY)):
        assert leak not in clean


def test_log_lines_drop_exception_text():
    try:
        raise ValueError(f"value {CANARY}")
    except ValueError:
        import sys
        record = logging.LogRecord("ghsync", 40, "f", 1, "bad\nline", (), sys.exc_info())
    line = RedactingFormatter("%(message)s").format(record)
    assert line == "bad line [ValueError]"


def test_one_unwritable_note_does_not_stop_the_others(w):
    """The writer calls any failed write `vault_unavailable`, for example for a locked note."""
    w.writer.errors[OLD + timedelta(days=1)] = VaultUnavailableError("The note could not be written.")
    report = w.engine().backfill(OLD, OLD + timedelta(days=2))
    assert list(statuses(report).values()) == ["ok", "failed", "ok"] and report.error is None
    assert w.ledger.get(OLD + timedelta(days=1)).error == "vault_unavailable"


def test_a_vault_that_refuses_every_write_stops_the_reading(w):
    for x in days_between(OLD, OLD + timedelta(days=59)):
        w.writer.errors[x] = VaultUnavailableError("The note could not be written.")
    report = w.engine().backfill(OLD, OLD + timedelta(days=59))
    assert len(w.google.calls) == 2 and report.error["code"] == "vault_unavailable"
    assert list(statuses(report).values()) == ["failed"] * 28 + ["queued"] * 32


def test_vault_that_exists_but_may_not_be_listed(w, monkeypatch):
    def blocked(path):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr("ghsync.engine.os.scandir", blocked)
    report = w.engine().sync(OLD, OLD)
    assert report.outcomes[0].status == "queued" and w.google.calls == []
    assert "EPERM" in report.error["message"] and "privacy" in report.error["hint"]


# ---- with the real note writer ---------------------------------------------------------------------

def test_real_writer_locked_note_and_rerun(w, monkeypatch):
    from ghsync.notes import NoteWriter
    daily = w.daily
    daily.mkdir(parents=True)
    w.writer = NoteWriter(w.vault, w.config.daily_dir, now=lambda: w.now, backup_dir=w.state / "backups")
    (daily / f"{OLD}.md").write_text("mine\n")
    real = os.replace

    def replace(src, dst):
        if str(dst).endswith(f"{OLD}.md"):
            raise PermissionError(1, "Operation not permitted")
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    report = w.engine().backfill(OLD, OLD + timedelta(days=2))
    assert list(statuses(report).values()) == ["failed", "ok", "ok"]
    monkeypatch.setattr(os, "replace", real)
    report = w.engine().backfill(OLD, OLD + timedelta(days=2), force=True)
    assert [o.note.status for o in report.outcomes] == ["updated", "unchanged", "unchanged"]
    assert sorted(p.name for p in daily.iterdir()) == [f"2031-01-{n}.md" for n in (10, 11, 12)]
