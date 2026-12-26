import logging
import multiprocessing
import os
import signal
import sqlite3
import stat

import pytest

from reliability_fakes import NOON, d
from ghsync.errors import LockedError
from ghsync.ledger import Ledger, LedgerError, is_locked, run_lock

DAY = d("2031-01-05")
MP = multiprocessing.get_context("spawn")


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_record_and_read_back(tmp_path):
    led = Ledger(tmp_path / "s")
    led.record(DAY, "failed", at=NOON, error="api_error")
    led.record(DAY, "partial", at=NOON, error="missing_scope", changed=True, settled=True)
    row = Ledger(tmp_path / "s").get(DAY)
    assert (row.status, row.error, row.attempts, row.settled) == ("partial", "missing_scope", 2, False)
    assert row.last_checked and row.last_changed
    changed = row.last_changed
    led.record(DAY, "queued", at=NOON, error="vault_unavailable")
    assert led.get(DAY).attempts == 2 and led.get(DAY).last_checked       # queueing is not an attempt
    led.record(DAY, "ok", at=NOON, settled=True)
    row = led.get(DAY)
    assert (row.status, row.error, row.attempts, row.settled) == ("ok", None, 0, True)
    assert row.last_changed == changed                                     # checked again, not changed


def test_files_are_private_even_if_the_folder_was_open(tmp_path):
    state = tmp_path / "s"
    state.mkdir(mode=0o755)
    led = Ledger(state)
    with run_lock(state):
        led.record(DAY, "ok", at=NOON)
    assert mode(state) == 0o700
    assert {mode(p) for p in state.iterdir()} == {0o600}


def test_reading_creates_nothing(tmp_path):
    led = Ledger(tmp_path / "s")
    assert led.days() == {} and led.runs() == [] and led.nightly_through() is None
    assert not is_locked(tmp_path / "s")
    assert not (tmp_path / "s").exists()


def test_schema_has_no_place_for_health_values(tmp_path):
    led = Ledger(tmp_path)
    led.record(DAY, "ok", at=NOON)
    with sqlite3.connect(led.path) as c:
        cols = {r[1] for t in ("days", "runs") for r in c.execute(f"PRAGMA table_info({t})")}
    assert cols == {"date", "status", "last_checked", "last_changed", "attempts", "error", "settled",
                    "run_id", "kind", "start", "end", "started_at", "finished_at", "ok"}


@pytest.mark.parametrize("damage", ["garbage", "torn"])
def test_corrupt_database_is_kept_and_reported(tmp_path, caplog, damage):
    led = Ledger(tmp_path)
    for i in range(1, 29):
        for m in range(1, 13):
            led.record(d(f"2031-{m:02}-{i:02}"), "ok", at=NOON) if m < 3 else None
    raw = led.path.read_bytes()
    bad = b"not a database" * 500 if damage == "garbage" else raw[:4096] + b"\xff" * (len(raw) - 4096)
    led.path.write_bytes(bad)

    reader = Ledger(tmp_path)
    assert reader.days() == {} and "damaged" in reader.warnings[0]
    assert led.path.read_bytes() == bad                                     # reading repairs nothing

    fresh = Ledger(tmp_path)
    with caplog.at_level(logging.WARNING):
        fresh.record(DAY, "ok", at=NOON)
    kept = list(tmp_path.glob("ledger.corrupt-*.sqlite3"))
    assert len(kept) == 1 and kept[0].read_bytes() == bad and mode(kept[0]) == 0o600
    assert "damaged" in caplog.text and kept[0].name in caplog.text
    assert list(fresh.days()) == [DAY] and fresh.meta("recovered_from") == kept[0].name


def test_newer_schema_is_refused_not_replaced(tmp_path):
    led = Ledger(tmp_path)
    led.record(DAY, "ok", at=NOON)
    with sqlite3.connect(led.path) as c:
        c.execute("PRAGMA user_version=99")
    with pytest.raises(LedgerError, match="newer"):
        Ledger(tmp_path).record(DAY, "ok", at=NOON)
    assert not list(tmp_path.glob("*corrupt*"))


def _hold(state, ready):
    with run_lock(state):
        ready.set()
        signal.pause()


def test_lock_excludes_other_processes_and_dies_with_its_owner(tmp_path):
    ready = MP.Event()
    p = MP.Process(target=_hold, args=(tmp_path, ready))
    p.start()
    try:
        assert ready.wait(20)
        assert is_locked(tmp_path)
        with pytest.raises(LockedError), run_lock(tmp_path, wait=0.1):
            pass
    finally:
        os.kill(p.pid, signal.SIGKILL)
        p.join()
    assert not is_locked(tmp_path)
    with run_lock(tmp_path, wait=0):
        pass


def test_lock_is_released_after_an_error(tmp_path):
    with pytest.raises(RuntimeError), run_lock(tmp_path):
        raise RuntimeError
    with run_lock(tmp_path, wait=0):
        pass
