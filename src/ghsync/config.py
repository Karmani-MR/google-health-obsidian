"""Non-secret settings, from environment variables or a config file. Secrets never live here."""
from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError, InvalidDateError

DAILY_DIR = "16 Health/Daily"
SHEET_DIR = "Health/System"
OUTPUTS = ("notes", "spreadsheet")
SOURCE_FAMILIES = ("google-sources", "google-wearables", "all-sources")


def default_state_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/ghsync"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "ghsync"


def config_file() -> Path:
    return Path(os.environ.get("GHSYNC_CONFIG", default_state_dir() / "config.toml")).expanduser()


@dataclass(frozen=True)
class Config:
    vault_path: Path | None
    state_dir: Path
    timezone: str = "America/New_York"
    daily_dir: str = DAILY_DIR
    source_family: str = "google-sources"
    recheck_days: int = 7
    output: str = "notes"             # or "spreadsheet": daily.json and workouts.json in sheet_dir
    sheet_dir: str = SHEET_DIR

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def yesterday(self) -> date:
        return self.today() - timedelta(days=1)

    @property
    def spreadsheet(self) -> bool:
        return self.output == "spreadsheet"

    @property
    def output_dir(self) -> str:
        return self.sheet_dir if self.spreadsheet else self.daily_dir

    def require_vault(self) -> Path:
        if self.vault_path is None:
            raise ConfigError("No vault path configured.",
                              hint="Set GHSYNC_VAULT_PATH or vault_path in config.toml.")
        return self.vault_path


def load_config(**overrides) -> Config:
    """Precedence: explicit override > environment (GHSYNC_*) > config.toml > default."""
    raw: dict = {}
    path = config_file()
    if path.is_file():
        try:
            raw = tomllib.loads(path.read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise ConfigError(f"Cannot read config file {path}: {type(e).__name__}") from e
    allowed = {"vault_path", "state_dir", "timezone", "daily_dir", "source_family", "recheck_days",
               "output", "sheet_dir"}
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"Unknown settings in {path}: {sorted(unknown)}. Secrets do not belong here.")

    def get(name: str, default=None):
        if overrides.get(name) is not None:
            return overrides[name]
        env = os.environ.get(f"GHSYNC_{name.upper()}")
        return env if env else raw.get(name, default)

    vault = get("vault_path")
    tz = str(get("timezone", "America/New_York"))
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"Unknown timezone: {tz}") from e
    family = str(get("source_family", "google-sources"))
    if family not in SOURCE_FAMILIES:
        raise ConfigError(f"source_family must be one of {SOURCE_FAMILIES}")
    try:
        recheck = int(get("recheck_days", 7))
    except (TypeError, ValueError) as e:
        raise ConfigError("recheck_days must be a whole number") from e
    if not 1 <= recheck <= 14:
        raise ConfigError("recheck_days must be between 1 and 14")
    daily = str(get("daily_dir", DAILY_DIR))
    if Path(daily).is_absolute() or ".." in Path(daily).parts:
        raise ConfigError("daily_dir must be a relative path inside the vault")
    sheet = str(get("sheet_dir", SHEET_DIR))
    if Path(sheet).is_absolute() or ".." in Path(sheet).parts:
        raise ConfigError("sheet_dir must be a relative path inside the vault")
    output = str(get("output", "notes"))
    if output not in OUTPUTS:
        raise ConfigError(f"output must be one of {OUTPUTS}")
    return Config(
        vault_path=Path(vault).expanduser() if vault else None,
        state_dir=Path(get("state_dir", default_state_dir())).expanduser(),
        timezone=tz, daily_dir=daily, source_family=family, recheck_days=recheck,
        output=output, sheet_dir=sheet,
    )


def parse_day(text: str) -> date:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):  # fromisoformat alone also takes week dates
            raise ValueError
        return date.fromisoformat(text)
    except (ValueError, TypeError) as e:
        raise InvalidDateError("Dates must look like YYYY-MM-DD.") from e


EARLIEST_DAY = date(2000, 1, 1)  # before any Fitbit data; also keeps date arithmetic safe


def check_range(start: date, end: date, *, today: date) -> None:
    if start < EARLIEST_DAY:
        raise InvalidDateError(f"start {start} is before {EARLIEST_DAY}.")
    if start > end:
        raise InvalidDateError(f"start {start} is after end {end}.")
    if end > today:
        raise InvalidDateError(f"end {end} is in the future (today is {today}).")


def days_between(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]
