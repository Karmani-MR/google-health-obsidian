"""Shared by the QA test files: an isolated world (tmp vault, tmp state, fake Google, frozen clock)."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
for p in (str(SRC), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import mock_google as mg  # noqa: E402

NOW = datetime(2031, 3, 20, 16, 0, tzinfo=timezone.utc)   # noon in New York, 11 days after DST began
D = date(2031, 3, 14)
CREDS = {"GHSYNC_CLIENT_ID": mg.CLIENT_ID, "GHSYNC_CLIENT_SECRET": mg.CLIENT_SECRET,
         "GHSYNC_REFRESH_TOKEN": mg.REFRESH_TOKEN}


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def split_note(raw: bytes) -> tuple[dict, bytes]:
    """Frontmatter as a dict, body as raw bytes."""
    sep = b"\r\n" if raw.startswith(b"---\r\n") else b"\n"
    assert raw.startswith(b"---" + sep), "note has no frontmatter"
    head, body = raw[3 + len(sep):].split(sep + b"---" + sep, 1)
    return yaml.safe_load(head.decode()) or {}, body


class World:
    def __init__(self, tmp: Path, google: mg.MockGoogle | None = None):
        self.google = google or mg.MockGoogle()
        self.vault, self.state = tmp / "vault", tmp / "state"
        self.daily = self.vault / "16 Health" / "Daily"
        self.daily.mkdir(parents=True)
        self.now = NOW
        self.sleeps: list[float] = []

    # in-process ---------------------------------------------------------------------------
    def config(self):
        from ghsync.config import Config
        return Config(vault_path=self.vault, state_dir=self.state)

    def client(self, **kw):
        from ghsync.auth import TokenProvider
        from ghsync.client import HealthClient
        from ghsync.credentials import default_store
        tokens = TokenProvider(default_store(), http=self.google.client())
        return HealthClient(tokens, http=self.google.client(), sleep=self.sleeps.append,
                            rng=lambda: 0.5, **kw)

    def writer(self):
        from ghsync.notes import NoteWriter
        return NoteWriter(self.vault, "16 Health/Daily", now=lambda: self.now,
                          backup_dir=self.state / "backups")

    def engine(self, writer=None):
        """Brand new objects every time, like a new process."""
        from ghsync.engine import SyncEngine
        from ghsync.ledger import Ledger
        return SyncEngine(self.config(), self.client(), writer or self.writer(),
                          Ledger(self.state), now=lambda: self.now)

    def fetch(self, start: date, end: date | None = None):
        from ghsync.fetch import fetch_range
        return fetch_range(self.client(), start, end or start, self.config().tz)

    # notes --------------------------------------------------------------------------------
    def path(self, d: date) -> Path:
        return self.daily / f"{d.isoformat()}.md"

    def fields(self, d: date) -> dict:
        return split_note(self.path(d).read_bytes())[0]

    # subprocess ---------------------------------------------------------------------------
    def env(self, served: dict) -> dict:
        keep = {k: v for k, v in os.environ.items() if not k.startswith("GHSYNC_")}
        return {**keep, **CREDS, **served,
                "PYTHONPATH": served["PYTHONPATH"] + os.pathsep + str(SRC),
                "QA_NOW": self.now.isoformat(), "HOME": str(self.state.parent),
                "GHSYNC_VAULT_PATH": str(self.vault), "GHSYNC_STATE_DIR": str(self.state),
                "GHSYNC_CONFIG": str(self.state.parent / "no-config.toml"),
                "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"}

    def cli(self, served: dict, *args: str, **env) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "ghsync.cli", *args], text=True, timeout=120,
                              capture_output=True, env={**self.env(served), **env}, cwd=ROOT)


def freeze_config_clock(monkeypatch, now=NOW):
    """Config.today() reads the wall clock; 2031 must not be 'the future'."""
    import ghsync.config as c

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(c, "datetime", Frozen)
