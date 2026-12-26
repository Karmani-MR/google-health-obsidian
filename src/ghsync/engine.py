"""Decides which dates to read, writes them one by one and records what happened."""
from __future__ import annotations

import errno
import logging
import os
import secrets
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone

import httpx

from .config import Config, check_range, days_between
from .errors import (
    AccountNotLinkedError, ApiError, GhsyncError, NoteError, VaultUnavailableError,
)
from .ledger import Ledger, LedgerError, run_lock
from .models import DATA_TYPES, DayOutcome, HealthDay, RunReport
from .runlog import run_logging, write_report

log = logging.getLogger("ghsync")

CHUNK_DAYS = 14          # one read covers at most this many days, so a crash loses little
MAX_FAILED_READS = 2     # whole reads failing in a row before the run gives up and queues the rest
MISSING_SCOPE = "missing_scope"
TCC_HINT = ("macOS privacy settings may be blocking this program from the vault folder. "
            "See scheduler/README.md, section 'Vault in Documents'.")


def _error(code: str, message: str, hint: str = "") -> dict:
    return {"code": code, "message": message, "hint": hint}


def describe(exc: Exception) -> dict:
    """Error dict for any exception. Unknown exceptions give only their type: messages can quote data."""
    if isinstance(exc, GhsyncError):
        return exc.to_dict()
    if isinstance(exc, httpx.TransportError):
        return _error("network_error", f"Could not reach Google ({type(exc).__name__}).",
                      "Retried on the next run.")
    if isinstance(exc, OSError):
        name = errno.errorcode.get(exc.errno or 0, "unknown")
        return _error("io_error", f"File operation failed ({name}).",
                      TCC_HINT if exc.errno == errno.EPERM else "")
    return _error("internal_error", f"Unexpected {type(exc).__name__}.", "Please report this as a bug.")


def probe_vault(config: Config, writer) -> None:
    """Raise VaultUnavailableError unless the vault can really be used. Creates nothing.

    macOS privacy blocks let a program see that a folder exists and only refuse to open it, so this
    lists the folder instead of only testing for it.
    """
    try:
        writer.check_vault()
        folder = config.require_vault() / config.output_dir
        while not folder.exists() and folder != config.vault_path:
            folder = folder.parent
        for attempt in range(3):
            try:
                with os.scandir(folder) as entries:
                    next(entries, None)
                break
            except InterruptedError:    # macOS does this when its permission prompt is answered
                if attempt == 2:
                    raise
    except OSError as e:
        name = errno.errorcode.get(e.errno or 0, "unknown")
        raise VaultUnavailableError(f"The vault cannot be read ({name}).",
                                    hint=TCC_HINT if e.errno == errno.EPERM else None) from e


def chunk_days(days: Iterable[date], size: int = CHUNK_DAYS) -> list[list[date]]:
    """Split dates into consecutive stretches of at most `size` days, oldest first."""
    out: list[list[date]] = []
    for day in sorted(set(days)):
        if out and len(out[-1]) < size and out[-1][-1] + timedelta(days=1) == day:
            out[-1].append(day)
        else:
            out.append([day])
    return out


def partial_code(failed: dict[str, str]) -> str:
    """One code for the ledger. `missing_scope` only if nothing else went wrong."""
    others = [c for c in failed.values() if c != MISSING_SCOPE]
    return Counter(others).most_common(1)[0][0] if others else MISSING_SCOPE


class SyncEngine:
    def __init__(self, config: Config, client, writer, ledger: Ledger, *,
                 now: Callable[[], datetime] | None = None,
                 fetch: Callable[..., dict[date, HealthDay]] | None = None):
        self.config, self.client, self.writer, self.ledger = config, client, writer, ledger
        self._now = now or (lambda: datetime.now(config.tz))
        self._fetch_range = fetch

    # -- public API ----------------------------------------------------------------------------
    def sync(self, start: date, end: date, *, dry_run: bool = False, kind: str = "sync") -> RunReport:
        today = self._today()
        check_range(start, end, today=today)
        return self._run(kind, start, end, lambda: (days_between(start, end), []), today, dry_run)

    def backfill(self, start: date, end: date, *, force: bool = False, dry_run: bool = False) -> RunReport:
        """Like sync, but settled dates are not read again while their note exists. They appear as `ok` with no note."""
        today = self._today()
        check_range(start, end, today=today)

        def pick():
            wanted = days_between(start, end)
            known = {} if force else self.ledger.days(start, end)
            done = [d for d in wanted if d in known and known[d].settled and self._note_present(d)]
            return sorted(set(wanted) - set(done)), done

        return self._run("backfill", start, end, pick, today, dry_run)

    def _note_present(self, day: date) -> bool:
        """False only if the vault is there and the note is not."""
        vault = self.config.vault_path
        if vault is None or not vault.is_dir():
            return True
        if self.config.spreadsheet:
            return self.writer.has_day(day)
        folder = vault / self.config.daily_dir
        return (folder / f"{day}.md").exists() or (folder / f".{day}.md.icloud").exists()

    def nightly(self, *, dry_run: bool = False) -> RunReport:
        today = self._today()
        days = self.nightly_dates(today)
        return self._run("nightly", days[0], days[-1], lambda: (self.nightly_dates(today), []), today,
                         dry_run)

    def nightly_dates(self, today: date) -> list[date]:
        """Recheck window + every date not settled yet + every unrecorded date since the last nightly."""
        yesterday = today - timedelta(days=1)
        known = self.ledger.days(end=yesterday)
        days = set(days_between(today - timedelta(days=self.config.recheck_days), yesterday))
        days |= {d for d, row in known.items() if not row.settled}
        since = self.ledger.nightly_through() or max(known, default=None)
        if since and since < yesterday:
            days |= set(days_between(since + timedelta(days=1), yesterday)) - set(known)
        if self.config.spreadsheet:     # last night's sleep; today's activity stays blank until tomorrow
            days.add(today)
        return sorted(days)

    def _no_gap(self, today: date) -> bool:
        """Is every date up to yesterday recorded? If not, or if unknown, the nightly mark stays put."""
        yesterday = today - timedelta(days=1)
        known = self.ledger.days(end=yesterday)
        since = self.ledger.nightly_through() or max(known, default=yesterday)
        return not self.ledger.warnings and all(
            d in known for d in days_between(since + timedelta(days=1), yesterday))

    # -- one run -------------------------------------------------------------------------------
    def _today(self) -> date:
        return self._now().astimezone(self.config.tz).date()

    def _stamp(self) -> str:
        return self._now().astimezone(self.config.tz).isoformat(timespec="seconds")

    def _run(self, kind: str, start: date, end: date, pick, today: date, dry_run: bool) -> RunReport:
        run_id = (f"{self._now().astimezone(timezone.utc):%Y%m%dT%H%M%SZ}-{kind}-{secrets.token_hex(3)}")
        report = RunReport(run_id, kind, start, end, dry_run, self._stamp())
        if dry_run:  # no lock, ledger, log or report
            self._pick_and_process(report, pick, today)
            report.finished_at = self._stamp()
            return report

        with run_lock(self.config.state_dir), run_logging(self.config.state_dir):
            self.ledger.open_for_run()
            self.ledger.warnings.clear()
            self.ledger.begin_run(run_id, kind, start, end, report.started_at)
            log.info("run %s started: %s to %s", run_id, start, end)
            try:
                self._pick_and_process(report, pick, today)
            except BaseException as e:  # incl. Ctrl-C: finished days are committed, the run stays open
                log.error("run %s stopped early: %s", run_id, type(e).__name__)
                raise
            report.finished_at = self._stamp()
            code = report.error["code"] if report.error else None
            complete = kind == "nightly" and self._no_gap(today)
            self.ledger.finish_run(
                run_id, report.finished_at, ok=report.ok, error=code,
                nightly_through=today - timedelta(days=1) if complete else None)
            counts = Counter(o.status for o in report.outcomes)
            log.info("run %s finished: %s%s", run_id,
                     ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "nothing to do",
                     f", stopped by {code}" if code else "")
            for run in self.ledger.unfinished_runs():
                log.warning("a %s from %s to %s did not finish; run it again", run["kind"], run["start"], run["end"])
            try:
                write_report(self.config.state_dir, report)
            except (OSError, GhsyncError) as e:  # the notes and ledger are already safe
                log.error("run %s: report not written (%s)", run_id, type(e).__name__)
        return report

    def _pick_and_process(self, report: RunReport, pick, today: date) -> None:
        days, done = pick()
        if self.ledger.warnings and not report.dry_run:
            # Going on without the history would mark missed and queued dates as handled.
            raise LedgerError("The sync ledger could not be read, so nothing was synced.",
                              hint="Run again. If it keeps failing, run: ghsync status")
        if done:
            log.info("%d dates already complete, not read again", len(done))
        report.outcomes += [DayOutcome(d, "ok") for d in done]
        if report.kind == "nightly":
            self._process_nightly(report, days, today)
        else:
            self._process(report, chunk_days(days), today)
        report.outcomes.sort(key=lambda o: o.day)
        if report.outcomes and report.kind == "nightly":
            report.start, report.end = report.outcomes[0].day, report.outcomes[-1].day

    def _process_nightly(self, report: RunReport, days: list[date], today: date) -> None:
        """Newest first, so yesterday is served even if Google stops answering half way.

        Old dates that only miss an ungranted scope are read again once that scope works for recent
        dates. Otherwise they would pile up and be read in vain every night.
        """
        known = self.ledger.days(end=today)
        recent = today - timedelta(days=self.config.recheck_days)
        waiting = [d for d in days if d < recent and d in known
                   and known[d].status == "partial" and known[d].error == MISSING_SCOPE]
        self._process(report, chunk_days(set(days) - set(waiting))[::-1], today)
        if not waiting:
            return
        if report.error is None and not any(
                MISSING_SCOPE in o.failed_data_types.values() for o in report.outcomes):
            self._process(report, chunk_days(waiting)[::-1], today)
            return
        log.warning("%d older dates still wait for a missing scope", len(waiting))
        error = _error(MISSING_SCOPE, "Not read again: a permission is still missing.",
                       "Run: ghsync auth login and tick every box")
        report.outcomes += [DayOutcome(d, "partial", error=error) for d in waiting]

    def _process(self, report: RunReport, chunks: list[list[date]], today: date) -> None:
        failed_reads = 0
        for i, chunk in enumerate(chunks):
            left = [d for c in chunks[i:] for d in c]
            try:
                probe_vault(self.config, self.writer)  # first: without a vault no health data is requested at all
            except VaultUnavailableError as e:
                return self._stop(report, left, "queued", e.to_dict())
            try:
                fetched = self._fetch(chunk[0], chunk[-1])
            except Exception as e:
                error = describe(e)
                if isinstance(e, GhsyncError) and (
                        not isinstance(e, ApiError) or isinstance(e, AccountNotLinkedError)):
                    return self._stop(report, left, "failed", error)  # sign-in etc.: affects every date
                for day in chunk:
                    self._record(report, DayOutcome(day, "failed", error=error))
                failed_reads += 1
            else:
                for n, day in enumerate(chunk):
                    try:
                        self._record(report, self._write_day(day, fetched.get(day), report.dry_run), today)
                    except VaultUnavailableError as e:  # unmounted during the run
                        return self._stop(report, left[n:], "queued", e.to_dict())
                unread = [o for o in report.outcomes[-len(chunk):] if o.status == "failed"
                          and (len(o.failed_data_types) == len(DATA_TYPES)
                               or o.error["code"] == VaultUnavailableError.code)]
                failed_reads = failed_reads + 1 if len(unread) == len(chunk) else 0
                if failed_reads:
                    error = unread[0].error
            if failed_reads >= MAX_FAILED_READS and chunks[i + 1:]:
                return self._stop(report, left[len(chunk):], "queued", error)

    def _fetch(self, start: date, end: date) -> dict[date, HealthDay]:
        if self._fetch_range is None:
            if self.config.spreadsheet:
                from .sheet import fetch_sheet as fetch_range
            else:
                from .fetch import fetch_range
            self._fetch_range = fetch_range
        return self._fetch_range(self.client, start, end, self.config.tz)

    def _write_day(self, day: date, data: HealthDay | None, dry_run: bool) -> DayOutcome:
        if data is None:
            return DayOutcome(day, "failed", error=_error("internal_error", "The read skipped this date."))
        failed = dict(data.failed)
        if set(DATA_TYPES) <= set(failed):  # nothing is known: do not create an empty note
            return DayOutcome(day, "failed", failed_data_types=failed,
                              error=_error(partial_code(failed), "No data type could be read."))
        try:
            note = self.writer.plan(data) if dry_run else self.writer.write(data)
        except Exception as e:
            if not isinstance(e, NoteError):
                probe_vault(self.config, self.writer)  # is it this one note, or did the vault go away?
            return DayOutcome(day, "failed", error=describe(e), failed_data_types=failed)
        if failed:
            return DayOutcome(day, "partial", note, failed_data_types=failed,
                              error=_error(partial_code(failed), "Some data types could not be read.",
                                           "Retried on the next run."))
        return DayOutcome(day, "ok", note)

    def _stop(self, report: RunReport, days: list[date], status: str, error: dict) -> None:
        if report.dry_run and status == "queued":
            status, error = "failed", error | {"hint": "Dry run: nothing was queued."}
        report.error = error
        for day in days:
            self._record(report, DayOutcome(day, status, error=error))

    def _record(self, report: RunReport, outcome: DayOutcome, today: date | None = None) -> None:
        report.outcomes.append(outcome)
        if report.dry_run:
            return
        code = outcome.error["code"] if outcome.error else None
        # Settled = read again once the late-sync window had passed. Never true for recent dates.
        settled = today is not None and outcome.day + timedelta(days=self.config.recheck_days) <= today
        self.ledger.record(
            outcome.day, outcome.status, at=self._now().astimezone(self.config.tz), error=code,
            changed=bool(outcome.note and outcome.note.status in ("created", "updated")), settled=settled)
        if outcome.status != "ok":
            types = " ".join(f"{t}({c})" for t, c in sorted(outcome.failed_data_types.items()))
            log.warning("%s %s [%s] %s", outcome.day, outcome.status, code, types)


def make_writer(config: Config, now: Callable[[], datetime]):
    if config.spreadsheet:
        from .sheet import SheetWriter as Writer
    else:
        from .notes import NoteWriter as Writer
    return Writer(config.require_vault(), config.output_dir, now=now, backup_dir=config.state_dir / "backups")


def build_engine(config: Config, store) -> SyncEngine:
    from .auth import TokenProvider
    from .client import HealthClient

    def now() -> datetime:
        return datetime.now(config.tz)

    writer = make_writer(config, now)
    client = HealthClient(TokenProvider(store), source_family=config.source_family)
    return SyncEngine(config, client, writer, Ledger(config.state_dir), now=now)
