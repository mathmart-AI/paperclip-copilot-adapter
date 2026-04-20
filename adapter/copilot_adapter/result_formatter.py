"""
Result formatter — renders a ``RunResult`` into the stdout / stderr /
exit-code triple that Paperclip's ``process`` adapter consumes.

Design: Paperclip's ``process`` adapter (see
``server/src/adapters/process/execute.ts``) captures stdout/stderr
streams verbatim and relays them into ``AdapterExecutionResult`` as
``resultJson: { stdout, stderr }``. The exit code drives success/failure
classification. So all we need to do is:

  - Write the agent's final answer to **stdout** (that's what downstream
    Paperclip UI/skill consumers will render to the user).
  - Write structured diagnostics and a JSON sidecar summary to **stderr**
    (Paperclip captures it but doesn't show it by default — perfect for
    operator debug).
  - Exit with 0 for success, non-zero for failure, and use a specific
    code per error class so orchestration can key off it.

Rationale for NOT using the ``question`` / ``resultJson`` fields of
``AdapterExecutionResult``: those are for the in-process TS adapter
API. We're a subprocess invoked by the ``process`` adapter, so we only
have the three stream channels available to us.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from .copilot_runner import RunResult
from .log import log
from .redaction import redact_for_logs
from .task_parser import ParsedTask


# Exit codes. Rationale: use ranges so the operator can tell at a glance
# whether a failure is retryable (2x) or terminal (3x).
EXIT_SUCCESS = 0
EXIT_TRANSIENT = 20        # Paperclip may retry the whole task
EXIT_AUTH_EXPIRED = 30     # operator action required
EXIT_QUOTA_EXCEEDED = 31   # billing/plan issue
EXIT_HARD_SECRET = 32      # task rejected before send — caller must scrub
EXIT_INTERNAL_ERROR = 40   # bug in adapter itself


_EXIT_CODE_FOR_ERROR = {
    "AuthExpired": EXIT_AUTH_EXPIRED,
    "QuotaExceeded": EXIT_QUOTA_EXCEEDED,
    "RateLimited": EXIT_TRANSIENT,
    "TransientNetworkError": EXIT_TRANSIENT,
    "CopilotError": EXIT_INTERNAL_ERROR,
}


def format_and_emit(task: ParsedTask, result: RunResult) -> int:
    """Print the agent's output to stdout, a structured summary to
    stderr, and return the process exit code. Caller is expected to
    ``sys.exit(code)`` with the return value.

    Rationale for the two-channel split: Paperclip treats stdout as the
    "agent said this" channel and stderr as the operational channel.
    Mixing them means the final user-facing message ends up polluted
    with timing info, and the operator loses clean diagnostics.
    """
    # --- stdout: the answer.
    if result.success:
        # Rationale: stdout is what humans (and potentially downstream
        # tooling) will read. We emit the assistant's final content
        # without any decoration — no JSON envelope, no markdown fences
        # — so it can be piped, grepped, or captured raw.
        sys.stdout.write(result.output)
        if not result.output.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    else:
        # On failure we still emit *something* on stdout so a consumer
        # who only reads stdout has a clue. But we keep it minimal.
        sys.stdout.write(
            f"[copilot-adapter] Run failed: "
            f"{redact_for_logs(result.error_message or 'unknown')}\n"
        )
        sys.stdout.flush()

    # --- stderr: the structured summary. Rationale: one JSON blob on
    # the last stderr line is trivially parseable by Paperclip's
    # heartbeat/skill loops if they want to key off it, while remaining
    # human-readable.
    summary: dict[str, Any] = {
        "schema": "paperclip-copilot-adapter.summary/v1",
        "run_id": task.run_id,
        "agent_id": task.agent_id,
        "task_key": task.task_key,
        "task_type": task.task_type.value,
        "success": result.success,
        "attempts": result.attempts,
        "duration_sec": round(result.duration_sec, 3),
        "tool_call_count": len(result.tool_calls),
        "tool_calls": [
            # Only the tool name — no arguments, which could carry
            # redacted-but-still-sensitive data.
            {"tool": call.get("tool")} for call in result.tool_calls
        ],
        "error_code": result.error_code,
        # error_message deliberately goes through the log redactor one
        # more time — belt & braces since SDK errors can contain URLs.
        "error_message": redact_for_logs(result.error_message)
                         if result.error_message else None,
    }
    # Migration step metadata surfaces here too so downstream Paperclip
    # skills can check "are we on the last step?" etc.
    if task.step_number and task.step_total:
        summary["migration_step"] = {
            "number": task.step_number,
            "total": task.step_total,
        }

    sys.stderr.write(json.dumps(summary) + "\n")
    sys.stderr.flush()

    # Also log the summary through our structured logger for the
    # shared-volume case. Rationale: systemd journal + shared Docker
    # volume readers pick it up there too.
    log("INFO", "task.completed", **summary)

    if result.success:
        return EXIT_SUCCESS
    return _EXIT_CODE_FOR_ERROR.get(
        result.error_code or "", EXIT_INTERNAL_ERROR
    )
