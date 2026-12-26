"""Rotating log and JSON run reports in the state folder. Error codes yes, health values never.

Diffs contain health values, so reports drop them. The redaction here is a second line of defence:
callers must already avoid logging secrets and values.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .ledger import ensure_private_dir
from .models import METRIC_FIELDS, RunReport

LOG_NAME = "ghsync.log"
REPORT_DIR = "reports"
KEEP_REPORTS = 90
REDACTED = "[redacted]"

_PATTERNS = (
    re.compile(r"\bya29\.[\w.\-]+"),                    # access token
    re.compile(r"\b1//[\w\-]+"),                        # refresh token
    re.compile(r"\b4/[\w\-]{10,}"),                     # authorization code
    re.compile(r"\bGOCSPX-[\w\-]+"),                    # client secret
    re.compile(r"\beyJ[\w\-]+\.[\w\-]+\.[\w\-]*"),      # JWT
    re.compile(r"(?i)\bbearer\s+[^\s,;\"']+"),
    re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+"),         # email address
)
_KEYED = re.compile(
    r"(?i)([\"']?\b(?:access_token|refresh_token|id_token|client_secret|authorization|code_verifier|code|"
    + "|".join(sorted(METRIC_FIELDS, key=len, reverse=True))
    + r")\b[\"']?\s*[:=]\s*)(\[[^\]]*\]?|\"[^\"]*\"|'[^']*'|[^\s,;}&]+)")


def redact(text: str) -> str:
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return _KEYED.sub(lambda m: m.group(1) + REDACTED, text)


def _redact_all(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _redact_all(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_all(v) for v in value]
    return value


class RedactingFormatter(logging.Formatter):
    """Redacts the finished line, and reduces exceptions to their type (messages can quote data)."""

    def format(self, record: logging.LogRecord) -> str:
        clean = logging.makeLogRecord(record.__dict__)
        clean.exc_info = clean.exc_text = clean.stack_info = None
        line = super().format(clean)
        if record.exc_info and record.exc_info[0]:
            line += f" [{record.exc_info[0].__name__}]"
        return redact(line).replace("\r", " ").replace("\n", " ")


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, self.mode, encoding=self.encoding)


@contextmanager
def run_logging(state_dir: Path) -> Iterator[logging.Logger]:
    """Attach the file log to the `ghsync` logger for the duration of one real run."""
    logger = logging.getLogger("ghsync")
    ensure_private_dir(state_dir)
    handler = _PrivateRotatingFileHandler(state_dir / LOG_NAME, maxBytes=1_000_000, backupCount=5,
                                          encoding="utf-8")
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S%z"))
    previous = logger.level
    logger.addHandler(handler)
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
        handler.close()


def report_to_dict(report: RunReport) -> dict:
    """JSON-safe report without diffs. Safe to store, print or return over MCP."""
    counts: dict[str, int] = {}
    for o in report.outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
    return {
        "run_id": report.run_id, "kind": report.kind, "ok": report.ok, "dry_run": report.dry_run,
        "start": report.start.isoformat(), "end": report.end.isoformat(),
        "started_at": report.started_at, "finished_at": report.finished_at,
        "error": _redact_all(report.error), "counts": counts,
        "days": [{
            "date": o.day.isoformat(), "status": o.status,
            "note": {"path": o.note.path, "status": o.note.status} if o.note else None,
            "error": _redact_all(o.error), "failed_data_types": dict(o.failed_data_types),
        } for o in report.outcomes],
    }


def write_report(state_dir: Path, report: RunReport) -> Path:
    folder = ensure_private_dir(ensure_private_dir(state_dir) / REPORT_DIR)
    path = folder / f"{report.run_id}.json"
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(report_to_dict(report), f, indent=2)
    os.replace(tmp, path)
    for old in sorted(folder.glob("*.json"))[:-KEEP_REPORTS]:
        old.unlink(missing_ok=True)
    return path
