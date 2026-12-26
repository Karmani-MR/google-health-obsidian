"""One real day, shown and not saved: `python -m ghsync.pilot [--date YYYY-MM-DD] [--out FOLDER]`.

Never writes to the vault, the ledger, the logs or the reports. The output contains health values, so
it goes to the terminal, and to `--out` only when asked.
"""
from __future__ import annotations

import argparse
import difflib
import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .config import Config, check_range, load_config, parse_day
from .engine import describe, partial_code
from .errors import ConfigError, GhsyncError
from .models import DATA_TYPES, FIELD_GROUPS, FIELD_TO_DATA_TYPE, METRIC_FIELDS, HealthDay

ALL_SOURCES = "all-sources"


@dataclass
class PilotResult:
    day: date
    ok: bool = False
    error: dict | None = None
    vault_note: str = "not_checked"       # exists | new | unreachable | not_checked
    note_path: str = ""                   # vault-relative
    failed_data_types: dict[str, str] = field(default_factory=dict)
    all_sources_adds: list[str] | None = None   # field names only; None = could not be compared
    out_file: str = ""


def _summary(day: HealthDay) -> list[str]:
    lines = []
    for group, fields in FIELD_GROUPS.items():
        lines.append(f"{group}:")
        for f in fields:
            value, code = day.values[f], day.failed.get(FIELD_TO_DATA_TYPE[f])
            if code:
                text = f"could not be read ({code})"
            elif value is None:
                text = "no data"
            else:
                text = "; ".join(map(str, value)) if isinstance(value, list) else str(value)
                text += "  (Google estimate)" if f in day.estimated else ""
            lines.append(f"  {f:<22}{text}")
    return lines


def _existing(config: Config, relative: str) -> tuple[str, bytes | None]:
    """(state, bytes) of the note already in the vault. Read only."""
    vault = config.vault_path
    if vault is None:
        return "unreachable", None
    try:
        if not vault.is_dir():
            return "unreachable", None
        note = vault / relative
        if not note.exists():
            return "new", None
        if not note.resolve().is_relative_to(vault.resolve()):
            return "unreachable", None
        return "exists", note.read_bytes()
    except OSError:
        return "unreachable", None


def _render(config: Config, day: HealthDay) -> tuple[str, str, bytes, bytes | None]:
    """The real writer runs on a throwaway private folder holding a copy of the existing note, if any."""
    from .notes import NoteWriter

    with tempfile.TemporaryDirectory(prefix="ghsync-pilot-") as tmp:
        root = Path(tmp) / "vault"
        (root / config.daily_dir).mkdir(parents=True)
        writer = NoteWriter(root, config.daily_dir, now=lambda: datetime.now(config.tz),
                            backup_dir=Path(tmp) / "backups")
        relative = writer.plan(day).path
        state, before = _existing(config, relative)
        if before is not None:
            (root / relative).write_bytes(before)
        writer.write(day)
        return state, relative, (root / relative).read_bytes(), before


def _write_preview(config: Config, out: Path, day: date, content: bytes) -> Path:
    folder = out.expanduser().resolve()
    if config.vault_path and folder.is_relative_to(config.vault_path.expanduser().resolve()):
        raise ConfigError("--out must not be inside the vault: a pilot never writes there.")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / f"{day}.preview.md"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return target


def _default_client(store) -> Callable[[str], object]:
    from .auth import TokenProvider
    from .client import HealthClient

    tokens = TokenProvider(store)  # shared, so the second read needs no second token
    return lambda family: HealthClient(tokens, source_family=family)


def _all_sources_adds(make_client, fetch, config: Config, day: date, base: HealthDay) -> list[str] | None:
    """Names of fields only `all-sources` would fill. Extra information: any failure means None."""
    try:
        other = fetch(make_client(ALL_SOURCES), day, day, config.tz)[day]
    except Exception:
        return None
    if other.failed:
        return None
    return [f for f in METRIC_FIELDS
            if base.values[f] is None and f not in base.unknown_fields and other.values[f] is not None]


def _sheet_pilot(config: Config, data, result: PilotResult, emit: Callable[[str], None]) -> PilotResult:
    """Google's values next to the row already in the spreadsheet."""
    from .engine import make_writer

    writer = make_writer(config, lambda: datetime.now(config.tz))
    plan = writer.plan(data)
    saved = writer.row(data.day)
    emit(f"\n{'column':<24}{'saved now':<16}from Google")
    for c in dict.fromkeys([*saved, *data.cells]):
        emit(f"{c:<24}{str(saved.get(c, '-')):<16}{data.cells.get(c, '-')}")
    for w in data.workouts:
        emit(f"workout: {w}")
    emit(f"\n== Changes to {plan.path} ==\n{plan.diff or 'None, it is already up to date.'}")
    for t, code in sorted(data.failed.items()):
        emit(f"Could not be read: {t} ({code})")
    emit("\nPilot finished. Nothing was written to the vault.")
    result.note_path, result.vault_note = plan.path, "exists" if saved else "new"
    result.ok = not data.failed
    return result


def run_pilot(config: Config, store, day: date | None = None, *, out: Path | None = None,
              emit: Callable[[str], None] = print, make_client=None, fetch=None) -> PilotResult:
    """Read one day (default yesterday) and show what would be written. Errors are printed and returned."""
    day = day or config.yesterday()
    result = PilotResult(day)
    try:
        check_range(day, day, today=config.today())
        if fetch is None:
            if config.spreadsheet:
                from .sheet import fetch_sheet as fetch
            else:
                from .fetch import fetch_range as fetch
        make_client = make_client or _default_client(store)
        emit(f"Pilot for {day}: reading Google Health. Nothing will be written to the vault.")
        data = fetch(make_client(config.source_family), day, day, config.tz)[day]
        result.failed_data_types = dict(data.failed)

        if config.spreadsheet:
            return _sheet_pilot(config, data, result, emit)
        emit(f"\n== What Google returned ({config.source_family}) ==")
        for line in _summary(data):
            emit(line)
        if set(DATA_TYPES) <= set(data.failed):
            result.error = {"code": partial_code(data.failed), "message": "No data type could be read.",
                            "hint": "Run: ghsync doctor --online"}
            emit(f"\nPilot stopped: {result.error['code']}. {result.error['message']}")
            return result

        result.vault_note, result.note_path, content, before = _render(config, data)
        text = content.decode("utf-8")
        emit(f"\n== Note that would be saved as {result.note_path} ==\n{text}")
        if before is not None:
            diff = "".join(difflib.unified_diff(
                before.decode("utf-8", "replace").splitlines(True), text.splitlines(True),
                "note now", "note after sync"))
            emit("== Changes to your existing note ==\n" + (diff or "None, it is already up to date."))
        elif result.vault_note == "new":
            emit("== Changes ==\nThere is no note for this date yet; the whole note above is new.")
        else:
            emit("== Changes ==\nThe vault is not configured or cannot be reached, so an existing note "
                 "could not be compared.")

        if config.source_family != ALL_SOURCES:
            adds = result.all_sources_adds = _all_sources_adds(make_client, fetch, config, day, data)
            emit("\n== Would all-sources fill more? ==")
            if adds is None:
                emit("Could not be compared this time. The result above is not affected.")
            elif adds:
                emit("Only all-sources would fill: " + ", ".join(adds))
                emit("To switch, set GHSYNC_SOURCE_FAMILY=all-sources or source_family = \"all-sources\" "
                     "in config.toml. Nothing switches by itself.")
            else:
                emit("No. all-sources fills no extra fields for this date.")

        if out is not None:
            result.out_file = str(_write_preview(config, out, day, content))
            emit(f"\nPreview saved to {result.out_file}. It contains health data; delete it when done.")
        result.ok = not data.failed
        if data.failed:
            emit(f"\nPilot finished, but {len(data.failed)} data types could not be read: "
                 + ", ".join(f"{t} ({c})" for t, c in sorted(data.failed.items())))
        else:
            emit("\nPilot finished. Nothing was written to the vault.")
    except Exception as e:  # never a traceback: it could quote health data
        result.error = describe(e)
        emit(f"\nPilot stopped: {result.error['code']}. {result.error['message']}")
        if result.error["hint"]:
            emit(result.error["hint"])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ghsync-pilot", description="Read one real day and show the "
                                     "note it would produce. Writes nothing to the vault.")
    parser.add_argument("--date", help="YYYY-MM-DD, default yesterday")
    parser.add_argument("--out", type=Path, help="also save the preview in this folder (outside the vault)")
    args = parser.parse_args(argv)
    try:
        from .credentials import default_store
        result = run_pilot(load_config(), default_store(), parse_day(args.date) if args.date else None,
                           out=args.out)
    except GhsyncError as e:
        print(f"Pilot stopped: {e.code}. {e} {e.hint}".rstrip(), file=sys.stderr)
        return 1
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
