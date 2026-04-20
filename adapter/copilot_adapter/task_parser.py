"""
Task parser — turns a Paperclip invocation (task title + description
+ ancestry + context) into a structured prompt for the Copilot agent.

Design: Paperclip, when it invokes a ``process`` adapter, sets a number
of ``PAPERCLIP_*`` environment variables (see
``packages/adapter-utils/src/server-utils.ts :: buildPaperclipEnv``) and
typically passes the rendered prompt via stdin or a single argv. We
read both:

  - ``PAPERCLIP_AGENT_ID``, ``PAPERCLIP_RUN_ID``, ``PAPERCLIP_COMPANY_ID``,
    ``PAPERCLIP_TASK_KEY``, ``PAPERCLIP_TASK_TITLE``, ``PAPERCLIP_SESSION_ID``,
    ``PAPERCLIP_WORKSPACE_CWD``
  - the prompt body from stdin (or ``--prompt-file`` if provided).

Rationale for this split: it matches how the existing ``claude-local``
adapter works in Paperclip (the process adapter passes template-rendered
stdin to Claude Code). We stay drop-in compatible so swapping from
``claude-local`` to this adapter is config-only.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from .redaction import contains_hard_secret, redact_for_prompt
from .log import log


# Rationale for 4 chars/token: brief requirement. It's a pessimistic
# upper bound — actual GPT/Claude tokenisation averages ~3.5-4 chars/token
# for English and ~1-2 for code. 4 keeps us safely under limits.
CHARS_PER_TOKEN_ESTIMATE = 4
DEFAULT_PROMPT_TOKEN_BUDGET = 2000
MAX_PROMPT_CHARS = DEFAULT_PROMPT_TOKEN_BUDGET * CHARS_PER_TOKEN_ESTIMATE


class TaskType(str, Enum):
    CODE_GENERATION = "code_generation"
    CODE_REVIEW = "code_review"
    MIGRATION = "migration"
    DOCUMENTATION = "documentation"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParsedTask:
    agent_id: str
    run_id: str
    company_id: str
    task_key: str | None
    task_title: str | None
    session_id: str | None
    workspace_cwd: str | None
    task_type: TaskType
    step_number: int | None      # migration tasks only
    step_total: int | None       # migration tasks only
    raw_body: str                # already redacted
    prompt: str                  # final prompt to send to Copilot


# Detection is done by keyword matching on title + first 500 chars of body.
# Rationale: lightweight, explainable, no dependency on an LLM classifier
# (which would add latency and cost for every task).
_TYPE_KEYWORDS: dict[TaskType, Iterable[str]] = {
    TaskType.MIGRATION: (
        "migration", "migrate", "upgrade from",
        "helm v2", "helm v3", "port to", "refactor to",
    ),
    TaskType.CODE_REVIEW: (
        "review", "audit", "lint", "code review",
        "security review", "check if",
    ),
    TaskType.DOCUMENTATION: (
        "document", "docs for", "write docstring",
        "readme", "api documentation",
    ),
    TaskType.CODE_GENERATION: (
        "implement", "add a", "create a", "write a function",
        "new endpoint", "build a",
    ),
}


# Migration step patterns like "Step 3/12" or "3 of 12" in title/body.
# Rationale: the Helm skill uses these conventions in its task titles.
import re  # noqa: E402  -- kept near its use
STEP_PATTERNS = [
    re.compile(r"\bstep\s+(\d+)\s*[/of]+\s*(\d+)\b", re.IGNORECASE),
    re.compile(r"\((\d+)\s*/\s*(\d+)\)"),
]


def _detect_type(title: str, body: str) -> TaskType:
    """Classify based on keyword hits. First match wins.
    Rationale for ordering: migration before code_generation because a
    migration task will often mention 'implement' inside the description
    of a step — we want the outer classification to take priority."""
    haystack = (title + "\n" + body[:500]).lower()
    for task_type, keywords in _TYPE_KEYWORDS.items():
        if any(kw in haystack for kw in keywords):
            return task_type
    return TaskType.UNKNOWN


def _detect_step(title: str, body: str) -> tuple[int | None, int | None]:
    for pattern in STEP_PATTERNS:
        for source in (title, body):
            m = pattern.search(source)
            if m:
                try:
                    return int(m.group(1)), int(m.group(2))
                except (ValueError, IndexError):
                    continue
    return None, None


def _truncate(text: str, max_chars: int) -> str:
    """Truncate from the middle — keep the start and end of the body,
    drop the middle. Rationale: task descriptions often have the 'what'
    at the top and the 'acceptance criteria' at the bottom; losing the
    middle (usually verbose context) is less damaging than losing either
    end."""
    if len(text) <= max_chars:
        return text
    keep = (max_chars - len("\n\n... [truncated] ...\n\n")) // 2
    return text[:keep] + "\n\n... [truncated] ...\n\n" + text[-keep:]


def _build_preamble(
    task_type: TaskType,
    step_number: int | None,
    step_total: int | None,
    task_key: str | None,
    workspace_cwd: str | None,
) -> str:
    """The preamble tells Copilot *why*, not just *what*. This is the
    single biggest lever on output quality — an agent that knows it's
    step 3 of 12 in a migration behaves very differently from one that
    thinks it's a one-shot refactor."""
    lines = [
        "# Task Context",
        f"Task type: {task_type.value}",
    ]
    if task_key:
        lines.append(f"Paperclip task key: {task_key}")
    if workspace_cwd:
        lines.append(f"Workspace root: {workspace_cwd}")
    if step_number and step_total:
        lines.append(f"Migration step: {step_number} of {step_total}")
        lines.append(
            "You are ONE step of a larger migration. Do not attempt to "
            "complete the whole migration in this run — stay in scope, "
            "produce output for THIS step only, and leave the workspace "
            "in a state where step "
            f"{step_number + 1 if step_number < step_total else 'N/A'} "
            "can start cleanly."
        )
    lines.append("")
    lines.append("# Instructions")
    return "\n".join(lines)


def parse_from_environment(stdin_text: str | None = None) -> ParsedTask:
    """Read Paperclip's environment + stdin and produce a ParsedTask.

    We default to reading from ``sys.stdin`` if nothing was passed — this
    matches how Paperclip's ``process`` adapter invokes agents (renders
    the prompt via its template pipeline, pipes to stdin)."""

    if stdin_text is None:
        # Rationale: non-blocking check — if stdin is a tty (interactive
        # debugging), don't hang waiting for input; use an empty body.
        if sys.stdin.isatty():
            stdin_text = ""
        else:
            stdin_text = sys.stdin.read()

    env = os.environ
    agent_id = env.get("PAPERCLIP_AGENT_ID", "unknown-agent")
    run_id = env.get("PAPERCLIP_RUN_ID", "unknown-run")
    company_id = env.get("PAPERCLIP_COMPANY_ID", "unknown-company")
    task_key = env.get("PAPERCLIP_TASK_KEY") or None
    task_title = env.get("PAPERCLIP_TASK_TITLE") or None
    session_id = env.get("PAPERCLIP_SESSION_ID") or None
    workspace_cwd = env.get("PAPERCLIP_WORKSPACE_CWD") or None

    raw_body = stdin_text or ""

    # Secret gate — rationale: if the task body contains e.g. a leaked
    # AWS key, forwarding it to an LLM is worse than failing the task.
    # We do NOT silently redact and proceed: we log the violation and
    # let the caller decide.
    if contains_hard_secret(raw_body):
        log(
            "ERROR",
            "task.rejected.hard_secret_in_body",
            agent_id=agent_id,
            run_id=run_id,
            task_key=task_key,
        )
        raise ValueError(
            "Task body contains hard-pattern secrets (AWS/GH/Anthropic "
            "token). Refusing to forward to Copilot. Rotate the secret, "
            "scrub the task, and retry."
        )

    redacted_body = redact_for_prompt(raw_body)

    task_type = _detect_type(task_title or "", redacted_body)
    step_number, step_total = _detect_step(task_title or "", redacted_body)

    preamble = _build_preamble(
        task_type, step_number, step_total, task_key, workspace_cwd,
    )

    # Title line, then preamble, then body.
    title_line = f"# {task_title}\n\n" if task_title else ""
    draft = title_line + preamble + "\n" + redacted_body

    prompt = _truncate(draft, MAX_PROMPT_CHARS)

    return ParsedTask(
        agent_id=agent_id,
        run_id=run_id,
        company_id=company_id,
        task_key=task_key,
        task_title=task_title,
        session_id=session_id,
        workspace_cwd=workspace_cwd,
        task_type=task_type,
        step_number=step_number,
        step_total=step_total,
        raw_body=redacted_body,
        prompt=prompt,
    )
