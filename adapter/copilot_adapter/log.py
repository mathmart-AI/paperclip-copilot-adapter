"""
Structured JSON logging with redaction baked in.

Rationale: free-text logging is forbidden by the brief (SIEM consumption,
regulated env). We emit one JSON object per line, redacting every value
through ``redact_for_logs`` before it hits stdout. Anything containing
secrets that slips into a log field is caught by the redaction pass —
this is our defence in depth against any upstream code we might add
later that forgets to redact.

Note we do NOT use the ``logging`` module's ``extra`` dict because it
silently drops fields with reserved names (e.g. ``message``). Doing
JSON directly is ~40 lines and predictable.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from typing import Any

from .redaction import redact_for_logs

# Levels we support. Rationale: matches syslog / stdlib ordering.
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40, "CRITICAL": 50}


def _current_level() -> int:
    """Level threshold read from env on each call — rationale: operators
    can flip verbosity without a restart by ``systemctl set-environment``
    + a SIGHUP handler in main.py."""
    name = os.environ.get("PAPERCLIP_COPILOT_LOG_LEVEL", "INFO").upper()
    return _LEVELS.get(name, 20)


def _redact_value(value: Any) -> Any:
    """Recursively redact every string value. Rationale: any field could
    carry a token — URLs, headers, prompt fragments — and writing
    redaction at every call site is the kind of discipline that breaks
    the day someone adds a log line in a hurry."""
    if isinstance(value, str):
        return redact_for_logs(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in value]
    return value


def log(level: str, event: str, **fields: Any) -> None:
    """Emit one JSON log line. ``event`` is a machine-readable slug that
    downstream SIEM rules can match against.

    Example: ``log("INFO", "task.started", task_id="t_123", agent="copilot")``

    Rationale for the fixed schema (ts, level, event, +fields): SIEMs
    work best with a stable, shallow schema. Anything contextual goes
    in ``fields``.
    """
    if _LEVELS.get(level.upper(), 0) < _current_level():
        return

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S.", time.gmtime())
              + f"{int((time.time() % 1) * 1000):03d}Z",
        "level": level.upper(),
        "event": event,
        "pid": os.getpid(),
        **_redact_value(fields),
    }
    # One write syscall per line — rationale: keeps log lines atomic
    # when multiple worker threads log concurrently. json.dumps with
    # default=str handles datetimes/Path/enum gracefully.
    sys.stdout.write(json.dumps(record, default=str) + "\n")
    sys.stdout.flush()


def log_exception(event: str, exc: BaseException, **fields: Any) -> None:
    """Log an exception with a redacted traceback."""
    log(
        "ERROR",
        event,
        error_type=type(exc).__name__,
        error_msg=str(exc),
        traceback=traceback.format_exc(),
        **fields,
    )
