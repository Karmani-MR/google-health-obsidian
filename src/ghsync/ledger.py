"""What has been synced: dates, statuses and error codes in SQLite. Never health values.

Also the cross-process run lock. Nothing is created on disk until the first write, so a dry run or a
health check leaves no trace.
"""
from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from .config import days_between
from .errors import GhsyncError, LockedError

log = logging.getLogger("ghsync")

DB_NAME = "ledger.sqlite3"
LOCK_NAME = "run.lock"
SCHEMA_VERSION = 1
STATUSES = ("ok", "partial", "failed", "queued")
_CORRUPT = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
  date TEXT PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN ('ok','partial','failed','queued')),
  last_checked TEXT,              -- last time Google was read successfully or partly
  last_changed TEXT,              -- last time the note changed
  attempts INTEGER NOT NULL DEFAULT 0,   -- unsuccessful tries since the last ok
  error TEXT,                     -- error code of the last try, NULL when ok
  settled INTEGER NOT NULL DEFAULT 0     -- 1 = ok and read again after the late-sync window
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, kind TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
  started_at TEXT NOT NULL, finished_at TEXT, ok INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class LedgerError(GhsyncError):
    code = "ledger_error"
    hint = "Check that the ghsync state folder is writable and the disk is not full."


@dataclass(frozen=True)
class LedgerDay:
    day: date
    status: str
    last_checked: str | None
    last_changed: str | None
    attempts: int
    error: str | None
    settled: bool


def ensure_private_dir(path: Path) -> Path:
    """Create `path` (0700) or tighten it if group/others can reach it."""
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.stat().st_mode & 0o077:
            path.chmod(0o700)
    except OSError as e:
        raise LedgerError(f"Cannot prepare the state folder: {type(e).__name__}") from e
    return path


@contextmanager
def run_lock(state_dir: Path, *, wait: float = 1.0) -> Iterator[None]:
    """Exclusive lock held by an open file descriptor, so the OS releases it if the process dies.

    The empty lock file stays behind on purpose: deleting it would let two runs lock different files.
    The short wait only rides out `is_locked` probes.
    """
    ensure_private_dir(state_dir)
    try:
        fd = os.open(state_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise LedgerError(f"Cannot open the run lock: {type(e).__name__}") from e
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockedError("Another ghsync run holds the lock.") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def is_locked(state_dir: Path) -> bool:
    try:
        fd = os.open(state_dir / LOCK_NAME, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def _is_corrupt(e: sqlite3.Error) -> bool:
    return (getattr(e, "sqlite_errorcode", 0) & 0xFF) in _CORRUPT


class Ledger:
    """Reads never create or change anything. Writes commit one at a time."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / DB_NAME
        self.warnings: list[str] = []
        self._ready = False

    # -- connections ---------------------------------------------------------------------------
    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
            log.warning("%s", text)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _prepare(self) -> None:
        if self._ready and self.path.exists():
            return
        ensure_private_dir(self.state_dir)
        recovered = None
        for _ in range(2):
            try:
                os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
                self.path.chmod(0o600)
                conn = sqlite3.connect(self.path, timeout=10)  # reads nothing yet, so damage shows below
            except (OSError, sqlite3.Error) as e:
                raise LedgerError(f"Cannot open the ledger: {type(e).__name__}") from e
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise LedgerError("The ledger was written by a newer ghsync.", hint="Update ghsync.")
                if conn.execute("PRAGMA quick_check").fetchone()[0] == "ok":
                    conn.executescript(_SCHEMA + f"PRAGMA user_version={SCHEMA_VERSION};")
                    if recovered:
                        with conn:
                            conn.execute("INSERT OR REPLACE INTO meta VALUES ('recovered_from', ?)",
                                         (recovered,))
                    self._ready = True
                    return
            except sqlite3.Error as e:
                if not _is_corrupt(e):
                    raise LedgerError(f"Cannot use the ledger: {type(e).__name__}") from e
            finally:
                conn.close()
            recovered = self._move_aside()
        raise LedgerError("The ledger is damaged and could not be replaced.")

    def _move_aside(self) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        target = self.state_dir / f"ledger.corrupt-{stamp}.sqlite3"
        try:
            os.replace(self.path, target)
            journal = Path(f"{self.path}-journal")
            if journal.exists():
                os.replace(journal, f"{target}-journal")
        except OSError as e:
            raise LedgerError(f"Cannot move the damaged ledger aside: {type(e).__name__}") from e
        self._warn(f"The sync ledger was damaged. It was kept as {target.name} and a new one was started. "
                   "Notes are unaffected, but older failed or queued dates are forgotten: "
                   "run a backfill for the period you care about.")
        return target.name

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self._prepare()
        conn = None
        try:
            conn = self._connect()
            with conn:
                yield conn
        except sqlite3.Error as e:
            raise LedgerError(f"Cannot write the ledger: {type(e).__name__}") from e
        finally:
            if conn is not None:
                conn.close()

    def _read(self, sql: str, args: tuple = ()) -> list[tuple]:
        if not self.path.exists():
            return []
        try:
            conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
            try:
                return conn.execute(sql, args).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as e:
            what = "damaged" if _is_corrupt(e) else "unreadable"
            self._warn(f"The sync ledger is {what}; its history was not used.")
            return []

    def open_for_run(self) -> None:
        """Create or repair the ledger. Call with the run lock held."""
        self._prepare()

    # -- days ----------------------------------------------------------------------------------
    def record(self, day: date, status: str, *, at: datetime, error: str | None = None,
               changed: bool = False, settled: bool = False) -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        stamp = at.isoformat(timespec="seconds")
        checked = stamp if status in ("ok", "partial") else None
        tried = 1 if status in ("partial", "failed") else 0
        with self._write() as conn:
            conn.execute(
                """INSERT INTO days (date, status, last_checked, last_changed, attempts, error, settled)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(date) DO UPDATE SET
                     status=excluded.status,
                     last_checked=COALESCE(excluded.last_checked, last_checked),
                     last_changed=COALESCE(excluded.last_changed, last_changed),
                     attempts=CASE WHEN excluded.status='ok' THEN 0 ELSE attempts+excluded.attempts END,
                     error=excluded.error, settled=excluded.settled""",
                (day.isoformat(), status, checked, stamp if changed else None, tried,
                 None if status == "ok" else error, int(settled and status == "ok")))

    def days(self, start: date | None = None, end: date | None = None) -> dict[date, LedgerDay]:
        rows = self._read(
            "SELECT date,status,last_checked,last_changed,attempts,error,settled FROM days "
            "WHERE date>=? AND date<=? ORDER BY date",
            ((start or date.min).isoformat(), (end or date.max).isoformat()))
        return {date.fromisoformat(r[0]): LedgerDay(date.fromisoformat(r[0]), *r[1:6], bool(r[6]))
                for r in rows}

    def get(self, day: date) -> LedgerDay | None:
        return self.days(day, day).get(day)

    # -- runs and meta -------------------------------------------------------------------------
    def begin_run(self, run_id: str, kind: str, start: date, end: date, at: str) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO runs (run_id,kind,start,end,started_at) VALUES (?,?,?,?,?)",
                         (run_id, kind, start.isoformat(), end.isoformat(), at))
            conn.execute("DELETE FROM runs WHERE run_id NOT IN "
                         "(SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 500)")

    def finish_run(self, run_id: str, at: str, *, ok: bool, error: str | None,
                   nightly_through: date | None = None) -> None:
        with self._write() as conn:
            conn.execute("UPDATE runs SET finished_at=?, ok=?, error=? WHERE run_id=?",
                         (at, int(ok), error, run_id))
            if nightly_through:
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('nightly_through', ?)",
                             (nightly_through.isoformat(),))

    def runs(self, kind: str | None = None, limit: int = 50) -> list[dict]:
        """Newest first."""
        keys = ("run_id", "kind", "start", "end", "started_at", "finished_at", "ok", "error")
        rows = self._read(f"SELECT {','.join(keys)} FROM runs WHERE ? IS NULL OR kind=? "
                          "ORDER BY rowid DESC LIMIT ?", (kind, kind, limit))
        return [dict(zip(keys, r)) | {"ok": None if r[6] is None else bool(r[6])} for r in rows]

    def unfinished_runs(self) -> list[dict]:
        """Killed runs: the latest one, and older ones with dates that nothing has recorded since."""
        known = self.days()

        def lost(run: dict) -> bool:
            return any(d not in known for d in days_between(date.fromisoformat(run["start"]),
                                                            date.fromisoformat(run["end"])))
        return [r for i, r in enumerate(self.runs(limit=500)) if not r["finished_at"]
                and (i == 0 or (r["kind"] != "nightly" and lost(r)))]

    def meta(self, key: str) -> str | None:
        rows = self._read("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0][0] if rows else None

    def nightly_through(self) -> date | None:
        """Every date up to here had been handled by a nightly run that got to its end."""
        value = self.meta("nightly_through")
        return date.fromisoformat(value) if value else None
