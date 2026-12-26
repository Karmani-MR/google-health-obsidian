"""Fakes for the reliability tests. Invented values, 2031 dates, no network, no real vault."""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ghsync.config import DAILY_DIR, Config, days_between  # noqa: E402
from ghsync.engine import SyncEngine  # noqa: E402
from ghsync.errors import VaultUnavailableError  # noqa: E402
from ghsync.ledger import Ledger  # noqa: E402
from ghsync.models import HealthDay, NoteResult  # noqa: E402

CANARY = 98765      # a health value that must never reach ledger, logs or reports
NOON = datetime(2031, 3, 20, 16, 0, tzinfo=timezone.utc)
TODAY = date(2031, 3, 20)


def d(text: str) -> date:
    return date.fromisoformat(text)


class FakeGoogle:
    """Callable with the fetch_range signature."""

    def __init__(self):
        self.calls: list[tuple[date, date]] = []
        self.steps: dict[date, int] = {}
        self.failed: dict[date, dict[str, str]] = {}
        self.raises: list[Exception | None] = []   # one per call, None = answer normally
        self.always: Exception | None = None

    def __call__(self, client, start, end, tz):
        self.calls.append((start, end))
        error = self.always or (self.raises.pop(0) if self.raises else None)
        if error:
            raise error
        return {x: HealthDay(x, {"steps": self.steps.get(x, CANARY)}, dict(self.failed.get(x, {})))
                for x in days_between(start, end)}

    @property
    def dates(self) -> list[date]:
        return sorted(x for a, b in self.calls for x in days_between(a, b))


class FakeWriter:
    def __init__(self, vault: Path, daily_dir: str = DAILY_DIR):
        self.vault, self.daily_dir = vault, daily_dir
        self.errors: dict[date, Exception] = {}

    def check_vault(self):
        if not self.vault.is_dir():
            raise VaultUnavailableError("The vault folder is not there.")

    def _result(self, day, dry):
        self.check_vault()
        if day.day in self.errors:
            raise self.errors[day.day]
        path = self.vault / self.daily_dir / f"{day.day}.md"
        text = f"steps: {day.values['steps']}\n"
        old = path.read_text() if path.exists() else None
        status = "unchanged" if old == text else "created" if old is None else "updated"
        if dry and status != "unchanged":
            status = "would_create" if old is None else "would_update"
        elif not dry:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return NoteResult(day.day, str(path.relative_to(self.vault)), status, "" if status == "unchanged" else "+" + text)

    def plan(self, day):
        return self._result(day, True)

    def write(self, day):
        return self._result(day, False)


class World:
    def __init__(self, tmp: Path, *, recheck_days: int = 7, now: datetime = NOON):
        self.vault, self.state = tmp / "vault", tmp / "state"
        self.vault.mkdir(exist_ok=True)
        self.config = Config(vault_path=self.vault, state_dir=self.state, recheck_days=recheck_days)
        self.google, self.writer, self.now = FakeGoogle(), FakeWriter(self.vault), now

    def engine(self) -> SyncEngine:
        """New objects each time, like a new process."""
        return SyncEngine(self.config, object(), self.writer, Ledger(self.state), now=lambda: self.now,
                          fetch=self.google)

    @property
    def daily(self) -> Path:
        return self.vault / self.config.daily_dir

    @property
    def ledger(self) -> Ledger:
        return Ledger(self.state)

    def later(self, days: int) -> None:
        self.now += timedelta(days=days)
        self.google.calls.clear()

    def notes(self) -> list[str]:
        return sorted(p.stem for p in self.vault.rglob("*.md"))

    def state_bytes(self) -> bytes:
        return b"".join(p.read_bytes() for p in self.state.rglob("*") if p.is_file())
