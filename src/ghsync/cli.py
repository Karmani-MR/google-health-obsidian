"""Command line interface. A thin layer: argument checking, calling the modules, printing.

Exit codes: 0 ok, 1 partial or failed, 2 wrong usage or configuration, 3 sign in again.
`day`, `range`, `pilot` and `--dry-run` print health values to the terminal because that is their
purpose. Every other command prints dates, counts, statuses and error codes only, so the output of
`nightly` may safely end up in a log file.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from .config import Config, load_config, parse_day
from .errors import (
    AccountNotLinkedError, AuthError, ConfigError, GhsyncError, InvalidDateError, NotAuthorizedError,
    ReauthRequiredError, ScopeError,
)
from .models import FIELD_GROUPS, HealthDay, RunReport

OK, FAILED, USAGE, REAUTH = 0, 1, 2, 3
_REAUTH_CODES = frozenset(c.code for c in (AuthError, NotAuthorizedError, ReauthRequiredError, ScopeError))
_USAGE_CODES = frozenset(c.code for c in (ConfigError, InvalidDateError))
MAX_LISTED_DAYS = 40


def _store() -> Any:
    from .credentials import default_store
    return default_store()


def _exit_code(error_code: str) -> int:
    return REAUTH if error_code in _REAUTH_CODES else USAGE if error_code in _USAGE_CODES else FAILED


def _print_error(error: dict) -> None:
    print(f"Error ({error['code']}): {error['message']}", file=sys.stderr)
    if error.get("hint"):
        print(error["hint"], file=sys.stderr)


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


# -- auth ------------------------------------------------------------------------------------------

def _client_from_file(path: Path) -> tuple[str, str]:
    """Read the JSON that Google Cloud offers for download. Its content never appears in an error."""
    try:
        data = json.loads(path.expanduser().read_text("utf-8"))
        block = data.get("web") or data["installed"]
        pair = block["client_id"], block["client_secret"]
        if not all(isinstance(v, str) and v for v in pair):
            raise ValueError
        return pair
    except OSError as e:
        raise ConfigError(f"Cannot read the client file: {type(e).__name__}.") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ConfigError("The client file is not an OAuth client JSON from Google Cloud.") from None


def cmd_set_client(args: argparse.Namespace) -> int:
    from .auth import save_client, set_client_interactive
    if args.file:
        client_id, client_secret = _client_from_file(args.file)
        save_client(_store(), client_id, client_secret)
        print("Client saved in the keychain. You can delete the downloaded file now.\n"
              "Next, run: ghsync auth login")
    else:
        set_client_interactive(_store())
    return OK


def cmd_login(args: argparse.Namespace) -> int:
    from .auth import TokenProvider, login
    from .client import HealthClient

    config, store = load_config(), _store()
    result = login(store, open_browser=not args.no_browser, port=args.port)
    for warning in result.warnings:
        print(f"Note: {warning}", file=sys.stderr)
    print("Signed in. Checking access to Google Health...")
    try:
        with HealthClient(TokenProvider(store), source_family=config.source_family) as client:
            linked = client.identity_ok()
    except AccountNotLinkedError:
        linked = False
    if not linked:
        print("Google accepted the sign-in, but this Google Account has no Google Health profile "
              "(ACCOUNT_NOT_LINKED).\nOpen the Google Health app, sign in with the same personal Google "
              "Account and finish its setup. Then run: ghsync doctor --online\n"
              "If you picked the wrong account, run: ghsync auth login", file=sys.stderr)
        return FAILED
    print("Google Health is reachable. Try: ghsync pilot")
    return OK if result.complete else FAILED


def cmd_auth_status(args: argparse.Namespace) -> int:
    from .auth import auth_status
    status = auth_status(_store())
    _print_json(status)
    signed_in = status["client_configured"] and status["refresh_token_stored"] and not status["sign_in_expired"]
    return OK if signed_in else REAUTH


def cmd_revoke(args: argparse.Namespace) -> int:
    from .auth import revoke
    revoke(_store())
    print("Access revoked and the stored sign-in deleted.")
    return OK


# -- reading ---------------------------------------------------------------------------------------

def _print_day(day: HealthDay) -> None:
    print(day.day.isoformat())
    for group, fields in FIELD_GROUPS.items():
        print(f"  {group}")
        for f in fields:
            value = day.values[f]
            if f in day.unknown_fields:
                text = "could not be read"
            elif value is None:
                text = "-"
            else:
                text = "; ".join(value) if isinstance(value, list) else str(value)
                text += " (estimate)" if f in day.estimated else ""
            print(f"    {f:<21}{text}")


def cmd_read(args: argparse.Namespace) -> int:
    from .fetch import read_range
    single = args.command == "day"
    start = args.date if single else args.start
    end = args.date if single else args.end
    days = [d for _, d in sorted(read_range(load_config(), _store(), start, end).items())]
    if args.json:
        _print_json(days[0].to_dict() if single else [d.to_dict() for d in days])
    else:
        for d in days:
            _print_day(d)
    failed = {t: code for d in days for t, code in d.failed.items()}
    if failed:
        print("Could not be read: " + ", ".join(f"{t} ({c})" for t, c in sorted(failed.items())),
              file=sys.stderr)
    return FAILED if failed else OK


# -- writing ---------------------------------------------------------------------------------------

def _print_report(report: RunReport, *, diffs: bool = False) -> int:
    counts: dict[str, int] = {}
    for o in report.outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
    listed = [o for o in report.outcomes
              if o.status != "ok" or (len(report.outcomes) <= MAX_LISTED_DAYS)]
    for o in listed:
        line = f"{o.day}  {o.status:<8}{o.note.status if o.note else ''}"
        if o.status == "ok" and o.note is None:
            line += "already complete"
        if o.error:
            line += f"  {o.error['code']}"
        if o.failed_data_types:
            line += "  not read: " + ", ".join(f"{t} ({c})" for t, c in sorted(o.failed_data_types.items()))
        print(line.rstrip())
        if diffs and o.note and o.note.diff:
            print(o.note.diff)
    if report.dry_run:
        print("Dry run: nothing was written.")
    print(f"{report.kind} {report.start} to {report.end}: "
          + (", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no dates handled"))
    if report.error:
        _print_error(report.error)
        return _exit_code(report.error["code"])
    return OK if report.ok else FAILED


def _engine() -> Any:
    from .engine import build_engine
    return build_engine(load_config(), _store())


def cmd_sync(args: argparse.Namespace) -> int:
    return _print_report(_engine().sync(args.start, args.end, dry_run=args.dry_run), diffs=args.dry_run)


def cmd_backfill(args: argparse.Namespace) -> int:
    report = _engine().backfill(args.start, args.end, force=args.force, dry_run=args.dry_run)
    return _print_report(report, diffs=args.dry_run)


def cmd_nightly(args: argparse.Namespace) -> int:
    return _print_report(_engine().nightly())


def cmd_pilot(args: argparse.Namespace) -> int:
    from .pilot import run_pilot
    result = run_pilot(load_config(), _store(), args.date)
    if result.error:                     # already printed by the pilot
        return _exit_code(result.error["code"])
    return OK if result.ok else FAILED


# -- health ----------------------------------------------------------------------------------------

def cmd_health(args: argparse.Namespace) -> int:
    from .health import health_check
    report = health_check(load_config(), _store(), online=getattr(args, "online", False))
    _print_json(report)
    return OK if report.get("ok") else FAILED


def cmd_init(args: argparse.Namespace) -> int:
    from .setup_vault import init_vault
    result = init_vault(args.vault, folder=args.folder, timezone=args.timezone)
    for path in result.created:
        print(f"created  {path}")
    for path in result.kept:
        print(f"kept     {path} (already there)")
    print("Next: ghsync auth set-client, then ghsync auth login. See docs/GOOGLE_CLOUD_SETUP.md")
    return OK


# -- parser ----------------------------------------------------------------------------------------

def _day(text: str) -> date:
    try:
        return parse_day(text)
    except InvalidDateError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ghsync", description="Copy Google Health data (read-only) into Obsidian.",
        epilog="Exit codes: 0 ok, 1 partial or failed, 2 usage or configuration, 3 sign in again.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(sub, name: str, run: Callable[[argparse.Namespace], int], text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(run=run)
        return p

    def dates(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("start", type=_day, metavar="START", help="first date, YYYY-MM-DD")
        p.add_argument("end", type=_day, metavar="END", help="last date, included")
        return p

    p = add(commands, "init", cmd_init, "add the spreadsheet, charts and Health note to a vault")
    p.add_argument("vault", type=Path, help="your Obsidian vault folder")
    p.add_argument("--folder", default="Health", help="folder inside the vault (default: Health)")
    p.add_argument("--timezone", help="for example Europe/London (default: this computer's)")

    auth = commands.add_parser("auth", help="sign in, sign out, show sign-in status")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True, metavar="ACTION")
    # The secret is never a command argument: those are visible in the process list and shell history.
    p = add(auth_sub, "set-client", cmd_set_client, "store the OAuth client in the keychain")
    p.add_argument("--file", type=Path, help="client JSON downloaded from Google Cloud (default: ask)")
    p = add(auth_sub, "login", cmd_login, "sign in with Google in the browser")
    p.add_argument("--no-browser", action="store_true", help="print the address instead of opening it")
    p.add_argument("--port", type=int, default=8765, help="local port for the reply (default 8765)")
    add(auth_sub, "status", cmd_auth_status, "show what is stored, without secrets")
    add(auth_sub, "revoke", cmd_revoke, "revoke access at Google and delete the stored sign-in")

    p = add(commands, "day", cmd_read, "show one day, write nothing")
    p.add_argument("date", type=_day, metavar="DATE", help="YYYY-MM-DD")
    p.add_argument("--json", action="store_true")
    p = dates(add(commands, "range", cmd_read, "show several days, write nothing"))
    p.add_argument("--json", action="store_true")

    p = dates(add(commands, "sync", cmd_sync, "update the vault for these dates"))
    p.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    p = dates(add(commands, "backfill", cmd_backfill, "write older dates, skipping completed ones"))
    p.add_argument("--force", action="store_true", help="also redo completed dates")
    p.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")
    add(commands, "nightly", cmd_nightly, "the scheduled run: yesterday, recent days and queued dates")

    add(commands, "status", cmd_health, "show setup and last-run status, offline")
    p = add(commands, "doctor", cmd_health, "check the whole setup")
    p.add_argument("--online", action="store_true", help="also contact Google")
    p = add(commands, "pilot", cmd_pilot, "read one real day and show the result, write nothing")
    p.add_argument("date", type=_day, nargs="?", metavar="DATE", help="default: yesterday")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)     # exits with 2 on wrong usage
    try:
        return args.run(args)
    except GhsyncError as e:
        _print_error(e.to_dict())
        return _exit_code(e.code)
    except (KeyboardInterrupt, EOFError):
        print("Stopped.", file=sys.stderr)
        return FAILED
    except Exception as e:  # noqa: BLE001 - no traceback: it could quote health data or a secret
        print(f"Error (internal_error): unexpected {type(e).__name__}. Run: ghsync doctor", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
