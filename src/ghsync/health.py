"""Is everything in place, and is the nightly run still running? Reads only: no files, no repairs."""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from .config import Config
from .engine import describe, make_writer, probe_vault
from .ledger import Ledger, is_locked

STALE_AFTER = timedelta(hours=36)   # one missed night plus the later catch-up run


def _ok(detail: str) -> dict:
    return {"ok": True, "code": "ok", "detail": detail, "hint": ""}


def _bad(code: str, detail: str, hint: str = "") -> dict:
    return {"ok": False, "code": code, "detail": detail, "hint": hint}


def _guard(check) -> dict:
    try:
        return check()
    except Exception as e:
        error = describe(e)
        return _bad(error["code"], error["message"], error["hint"])


def _config(config: Config) -> dict:
    config.require_vault()
    return _ok(f"timezone {config.timezone}, source family {config.source_family}, "
               f"recheck {config.recheck_days} days, output {config.output}")


def _vault(config: Config) -> dict:
    vault = config.require_vault()
    probe_vault(config, make_writer(config, lambda: datetime.now(config.tz)))
    folder = vault / config.output_dir
    while not folder.exists() and folder != vault:
        folder = folder.parent
    if not os.access(folder, os.W_OK | os.X_OK):
        return _bad("vault_not_writable", "The vault can be read but not written.",
                    "Check the folder's permissions.")
    return _ok("reachable and writable from this program")


def _auth(store, warnings: list[str]) -> tuple[dict, dict]:
    from .auth import auth_status

    status = auth_status(store)
    if not status.get("client_configured"):
        credentials = _bad("not_authorized", "No Google client is stored.", "Run: ghsync auth set-client")
    elif not status.get("refresh_token_stored"):
        credentials = _bad("not_authorized", "Not signed in to Google.", "Run: ghsync auth login")
    elif status.get("sign_in_expired"):
        credentials = _bad("reauth_required", "The Google sign-in has expired.", "Run: ghsync auth login")
    else:
        credentials = _ok("client and sign-in are stored")
        if status.get("sign_in_expires_soon"):
            warnings.append("The Google sign-in expires soon. Run: ghsync auth login")
        if status.get("sign_in_time_limited"):
            warnings.append("Google limits how long this sign-in lasts, usually 7 days while the Cloud app is "
                            "in Testing. Publish the app, then sign in again.")
    return credentials, _scopes(status.get("granted_scopes"))


def _scopes(granted) -> dict:
    from .auth import SCOPES

    if not granted:
        return _ok("not known offline. Run: ghsync doctor --online")
    names = [s.rsplit("/", 1)[-1] for s in SCOPES]
    have = {s.rsplit("/", 1)[-1] for s in granted}
    extra, missing = sorted(have - set(names)), [n for n in names if n not in have]
    if extra:
        return _bad("scope_error", "Unexpected permissions: " + ", ".join(extra),
                    "Run: ghsync auth revoke, then ghsync auth login")
    if missing:
        return _bad("missing_scope", "Permissions not granted: " + ", ".join(missing),
                    "Run: ghsync auth login and tick every box")
    return _ok("the four read-only permissions")


def _online(config: Config, store, checks: dict) -> None:
    from .auth import TokenProvider
    from .client import HealthClient

    tokens = TokenProvider(store)

    def token() -> dict:
        tokens.access_token(force_refresh=True)
        return _ok("Google accepted the sign-in")

    def identity() -> dict:
        with HealthClient(tokens, source_family=config.source_family) as client:
            linked = client.identity_ok()
        if linked:
            return _ok("a Google Health account is linked")
        return _bad("account_not_linked", "Google returned no Google Health account.",
                    "Open the Google Health app with the same personal Google Account.")

    checks["token"] = _guard(token)
    if checks["token"]["ok"]:
        checks["scopes"] = _guard(lambda: _scopes(tokens.granted_scopes()))
        checks["identity"] = _guard(identity)
    else:
        checks["identity"] = _bad("not_checked", "Needs a working sign-in first.")


def health_check(config: Config, store, *, online: bool = False, now: datetime | None = None) -> dict:
    now = now or datetime.now(config.tz)
    warnings: list[str] = []
    checks = {"config": _guard(lambda: _config(config)), "vault": _guard(lambda: _vault(config))}
    try:
        checks["credentials"], checks["scopes"] = _auth(store, warnings)
    except Exception as e:
        error = describe(e)
        checks["credentials"] = _bad(error["code"], error["message"], error["hint"])
        checks["scopes"] = _bad("not_checked", "Needs stored credentials first.")
    if online:
        _online(config, store, checks)

    ledger = Ledger(config.state_dir)
    days = ledger.days()
    nightlies = [r for r in ledger.runs("nightly") if r["finished_at"]]
    recovered = ledger.meta("recovered_from")
    if ledger.warnings:
        checks["ledger"] = _bad("ledger_error", ledger.warnings[0],
                                "The next real run keeps a copy and starts a new ledger if it is damaged.")
    elif not ledger.path.exists():
        checks["ledger"] = _ok("no sync has run yet")
    else:
        checks["ledger"] = _ok(f"{len(days)} dates recorded")
    if recovered:
        warnings.append(f"The sync ledger was damaged earlier and restarted (old copy: {recovered}). "
                        "Run a backfill for the period you care about.")

    open_dates = {s: [d.isoformat() for d, row in days.items() if row.status == s]
                  for s in ("queued", "failed", "partial")}
    for status, dates in open_dates.items():
        if dates:
            codes = sorted({row.error for row in days.values() if row.status == status and row.error})
            warnings.append(f"{len(dates)} dates {status} ({', '.join(codes)}). They are retried by the next "
                            "nightly run.")
    for run in ledger.unfinished_runs() if not is_locked(config.state_dir) else ():
        warnings.append(f"A {run['kind']} ({run['start']} to {run['end']}) did not finish. "
                        "Run it again; finished dates are kept.")

    good = next((r for r in nightlies if r["error"] is None), None)
    if good and now - datetime.fromisoformat(good["finished_at"]) > STALE_AFTER:
        warnings.append(f"No good nightly run since {good['finished_at']}. See scheduler/README.md.")
    elif nightlies and not good:
        warnings.append("No nightly run has worked yet.")
    if nightlies and nightlies[0]["error"]:
        warnings.append(f"The last nightly run was stopped by {nightlies[0]['error']}.")

    return {
        "ok": all(c["ok"] for c in checks.values()),
        "checks": checks,
        "warnings": warnings,
        "last_nightly": {k: nightlies[0][k] for k in ("finished_at", "ok", "error")} if nightlies else None,
        "last_good_nightly": good["finished_at"] if good else None,
        "open_dates": open_dates,
    }
