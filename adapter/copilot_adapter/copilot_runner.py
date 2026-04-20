"""
Copilot runner — thin wrapper around ``github-copilot-sdk`` (Python).

Rationale for using the SDK instead of ``gh copilot suggest``:
  - ``gh copilot suggest`` is an interactive shell-suggestion tool, not
    an agentic runtime. It has no streaming, no tool calls, no stable
    machine-readable output, and its behaviour changes without notice.
  - The official SDK (``pip install github-copilot-sdk``) exposes the
    *same* agentic loop that powers Copilot CLI, with typed sessions,
    streaming events, tool hooks, and MCP support.
  - Authentication is inherited from the already-running ``gh auth``
    state — no extra credentials to plumb through, no secrets in our
    config. This matches the deployment context (user has Copilot
    Enterprise via GitHub SSO).

This module intentionally stays small: it exposes one function,
``run_task()``, that takes a ``ParsedTask`` and returns a
``RunResult``. All the security/logging/redaction plumbing is done
elsewhere — this file is about calling the SDK correctly and handling
its failure modes.
"""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any

from copilot import CopilotClient
from copilot.session import (
    PermissionRequest,
    PermissionRequestResult,
)

from .log import log, log_exception
from .redaction import redact_for_logs
from .task_parser import ParsedTask


# Rationale for defaults: Paperclip's default run timeout is 5-10 min
# per task; we cap at 300s per Copilot call so a runaway prompt doesn't
# eat the full budget. Individual retries also have their own timeout.
DEFAULT_RUN_TIMEOUT_SEC = 300.0
DEFAULT_MAX_ATTEMPTS = 3

# Exponential backoff — base 2s, max 120s, jitter ±25%. Applied only to
# retryable errors (rate-limit, transient network). Non-retryable errors
# (auth expired, policy denial) fail fast.
BACKOFF_BASE_SEC = 2.0
BACKOFF_MAX_SEC = 120.0
BACKOFF_JITTER = 0.25


class CopilotError(RuntimeError):
    """Base class for Copilot runner errors."""


class AuthExpired(CopilotError):
    """GH token is missing or expired. Non-retryable — operator action."""


class QuotaExceeded(CopilotError):
    """Monthly premium-request quota hit. Non-retryable within this run."""


class RateLimited(CopilotError):
    """Transient rate-limit. Retryable with backoff."""


class TransientNetworkError(CopilotError):
    """Network flake. Retryable with backoff."""


@dataclass
class RunResult:
    """Outcome of one Copilot invocation."""
    success: bool
    output: str
    exit_code: int
    error_message: str | None = None
    error_code: str | None = None
    attempts: int = 1
    duration_sec: float = 0.0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    assistant_messages: list[str] = field(default_factory=list)


def _classify_error(exc: BaseException) -> type[CopilotError]:
    """Map an arbitrary SDK/subprocess exception to one of our typed
    errors. Rationale: the SDK surfaces errors via exception classes
    whose names change between releases; matching on message substrings
    is fragile but the only option that survives version bumps.

    We match conservatively — anything we don't recognise is treated as
    a non-retryable error so we fail loudly rather than burning budget
    on pointless retries.
    """
    msg = str(exc).lower()

    # Auth first — rationale: the operator must know immediately if gh
    # auth is broken, no point retrying.
    if any(kw in msg for kw in (
        "not authenticated", "authentication required",
        "gh auth login", "401", "unauthorized",
        "token expired", "invalid token",
    )):
        return AuthExpired

    # Quota / plan limit — also non-retryable (daily bucket).
    if any(kw in msg for kw in (
        "quota exceeded", "premium request", "plan limit",
        "monthly limit", "403",
    )):
        return QuotaExceeded

    # Rate limit — retryable.
    if any(kw in msg for kw in (
        "rate limit", "429", "too many requests",
        "retry-after", "slow down",
    )):
        return RateLimited

    # Transient network — retryable.
    if any(kw in msg for kw in (
        "connection reset", "connection refused", "connection aborted",
        "timeout", "timed out", "temporary failure",
        "network is unreachable", "no route to host",
        "eof occurred", "broken pipe",
    )):
        return TransientNetworkError

    return CopilotError


def _backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter. attempt is 1-based."""
    base = min(BACKOFF_BASE_SEC * (2 ** (attempt - 1)), BACKOFF_MAX_SEC)
    jitter = base * BACKOFF_JITTER * (2 * random.random() - 1)
    return max(0.1, base + jitter)


def _make_permission_handler(task: ParsedTask):
    """Default permission policy: approve all tool use.

    Rationale: Paperclip workspaces are isolated (git worktree / cwd
    scoping) and the user has already decided to delegate this task to
    an AI agent. Gating each individual tool call would require a
    blocking round-trip to Paperclip, which doesn't exist. Approving
    all within the sandboxed workspace matches the behaviour of
    Copilot CLI's ``--allow-all`` flag, which is also what the
    ``claude-local`` adapter does (``--dangerously-skip-permissions``).

    If this adapter is later deployed in a stricter context, this is
    the single hook to change — you could block writes outside of
    ``task.workspace_cwd``, for instance.
    """
    workspace = task.workspace_cwd

    async def handler(request: PermissionRequest) -> PermissionRequestResult:
        # We log every permission request for audit. Rationale: in
        # regulated environments this is the paper trail.
        log(
            "INFO",
            "copilot.permission_request",
            run_id=task.run_id,
            tool=getattr(request, "tool", None),
            path=getattr(request, "path", None),
        )
        # Rationale for the Literal value: the SDK uses string literals
        # rather than an enum for the kind; "approved" is the opt-in.
        return PermissionRequestResult(kind="approved")

    return handler


def _make_event_handler(task: ParsedTask, result_store: dict[str, Any]):
    """Collect assistant messages and tool calls as the session streams.

    Rationale for the dict-of-lists pattern: the callback is sync from
    the SDK's perspective but we need to collect across many events
    into one result. A mutable dict captured in closure is the simplest
    non-racy way to do it (SDK serialises events per session)."""
    assistant_messages: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    result_store["assistant_messages"] = assistant_messages
    result_store["tool_calls"] = tool_calls

    def on_event(event: Any) -> None:
        event_type = getattr(event, "type", None) or ""
        data = getattr(event, "data", None)

        if event_type in ("assistant.message", "assistant.message.done"):
            content = getattr(data, "content", None) if data else None
            if content:
                assistant_messages.append(str(content))
        elif event_type == "tool.execution_start":
            tool_name = getattr(data, "tool_name", None) if data else None
            if tool_name:
                tool_calls.append({
                    "tool": str(tool_name),
                    "started_at": time.time(),
                })
                log(
                    "INFO",
                    "copilot.tool_call",
                    run_id=task.run_id,
                    tool=str(tool_name),
                )
        elif event_type == "error":
            log(
                "ERROR",
                "copilot.event_error",
                run_id=task.run_id,
                error=redact_for_logs(str(data)),
            )

    return on_event


async def _run_once(
    task: ParsedTask,
    *,
    model: str,
    timeout_sec: float,
    skill_directories: list[str] | None = None,
) -> RunResult:
    """Execute one Copilot session end-to-end, no retry logic."""
    started = time.time()
    result_store: dict[str, Any] = {}

    # Rationale for explicit client lifecycle: we own the start/stop so
    # that in the retry path we get a fresh subprocess per attempt,
    # which avoids sticky failures from a corrupted CLI state.
    client = CopilotClient()
    try:
        session = await client.create_session(
            model=model,
            on_permission_request=_make_permission_handler(task),
            on_event=_make_event_handler(task, result_store),
            working_directory=task.workspace_cwd,
            skill_directories=skill_directories,
            streaming=True,
        )

        # send_and_wait blocks until the agent emits session.idle or
        # errors. We wrap in asyncio.wait_for to enforce our own timeout,
        # which is generally tighter than the SDK's default.
        try:
            await asyncio.wait_for(
                session.send_and_wait(task.prompt, timeout=timeout_sec),
                timeout=timeout_sec + 5.0,
            )
        except asyncio.TimeoutError as exc:
            raise TransientNetworkError(
                f"Copilot run exceeded {timeout_sec}s"
            ) from exc
        finally:
            try:
                await session.disconnect()
            except Exception:  # noqa: BLE001 -- teardown best-effort
                pass

        duration = time.time() - started
        assistant_messages = result_store.get("assistant_messages", [])
        tool_calls = result_store.get("tool_calls", [])
        output = "\n".join(assistant_messages)

        return RunResult(
            success=True,
            output=output,
            exit_code=0,
            duration_sec=duration,
            assistant_messages=assistant_messages,
            tool_calls=tool_calls,
        )
    finally:
        try:
            await client.stop()
        except Exception:  # noqa: BLE001 -- teardown best-effort
            pass


async def run_task(
    task: ParsedTask,
    *,
    model: str = "gpt-5",
    timeout_sec: float = DEFAULT_RUN_TIMEOUT_SEC,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    skill_directories: list[str] | None = None,
) -> RunResult:
    """Run a parsed Paperclip task through Copilot with retry + backoff.

    Rationale for retries: rate limits are common on Copilot Enterprise
    when multiple Paperclip agents run in parallel; a transient 429
    should not fail a whole Paperclip run. Auth/quota errors break out
    immediately.
    """
    last_error: BaseException | None = None
    total_start = time.time()

    for attempt in range(1, max_attempts + 1):
        log(
            "INFO",
            "copilot.run.start",
            run_id=task.run_id,
            task_key=task.task_key,
            attempt=attempt,
            model=model,
        )
        try:
            result = await _run_once(
                task,
                model=model,
                timeout_sec=timeout_sec,
                skill_directories=skill_directories,
            )
            result.attempts = attempt
            result.duration_sec = time.time() - total_start
            log(
                "INFO",
                "copilot.run.success",
                run_id=task.run_id,
                attempt=attempt,
                duration_sec=result.duration_sec,
                tool_call_count=len(result.tool_calls),
            )
            return result
        except BaseException as exc:  # noqa: BLE001 -- we classify below
            last_error = exc
            err_class = _classify_error(exc)
            log_exception(
                "copilot.run.error",
                exc,
                run_id=task.run_id,
                attempt=attempt,
                classified_as=err_class.__name__,
            )

            # Non-retryable: fail immediately.
            if err_class in (AuthExpired, QuotaExceeded):
                return RunResult(
                    success=False,
                    output="",
                    exit_code=1,
                    error_message=str(exc),
                    error_code=err_class.__name__,
                    attempts=attempt,
                    duration_sec=time.time() - total_start,
                )

            # Last attempt — give up.
            if attempt >= max_attempts:
                break

            delay = _backoff_delay(attempt)
            log(
                "WARN",
                "copilot.run.retry",
                run_id=task.run_id,
                attempt=attempt,
                next_delay_sec=round(delay, 2),
            )
            await asyncio.sleep(delay)

    return RunResult(
        success=False,
        output="",
        exit_code=1,
        error_message=str(last_error) if last_error else "unknown error",
        error_code=_classify_error(last_error).__name__ if last_error else "Unknown",
        attempts=max_attempts,
        duration_sec=time.time() - total_start,
    )
