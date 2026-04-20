"""
Main entry point.

Usage (Paperclip invokes us like this):

    paperclip-copilot-adapter [--config /etc/paperclip/copilot.yaml]

Paperclip (via its ``process`` adapter) sets ``PAPERCLIP_*`` env vars,
pipes the rendered prompt to our stdin, and captures our stdout/stderr.
Exit code signals success/failure to Paperclip.

Rationale for the minimal CLI surface: every option we expose is one
more thing that can be misconfigured. Operators configure the model,
timeout, etc. via the YAML config + env overrides — the CLI itself
has only one flag, ``--config``.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys

from .config import AdapterConfig
from .copilot_runner import run_task
from .log import log, log_exception
from .result_formatter import EXIT_HARD_SECRET, EXIT_INTERNAL_ERROR, format_and_emit
from .task_parser import parse_from_environment


def _install_signal_handlers() -> None:
    """Make sure SIGTERM/SIGINT produce a clean exit log line.

    Rationale: Paperclip's process adapter sends SIGTERM after the
    configured graceSec; we want the last log line to clearly say we
    were terminated, not just go silent."""
    def handler(signum, _frame):  # noqa: ANN001
        log("WARN", "adapter.signal_received", signum=signum)
        # Default behaviour (exit) is fine — we just want the log line.
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


async def _amain(config: AdapterConfig) -> int:
    try:
        task = parse_from_environment()
    except ValueError as exc:
        # Task rejected (hard secret). log + exit with the specific code.
        log_exception("adapter.task_rejected", exc)
        sys.stderr.write(f"{exc}\n")
        return EXIT_HARD_SECRET

    log(
        "INFO",
        "adapter.task_accepted",
        run_id=task.run_id,
        agent_id=task.agent_id,
        task_key=task.task_key,
        task_type=task.task_type.value,
        prompt_chars=len(task.prompt),
    )

    result = await run_task(
        task,
        model=config.model,
        timeout_sec=config.timeout_sec,
        max_attempts=config.max_attempts,
        skill_directories=config.skill_directories or None,
    )

    return format_and_emit(task, result)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="paperclip-copilot-adapter",
        description="Paperclip adapter that dispatches tasks to GitHub "
                    "Copilot via the official Python SDK.",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get(
            "PAPERCLIP_COPILOT_CONFIG",
            "/etc/paperclip/copilot-adapter.yaml",
        ),
        help="Path to YAML config file (default: "
             "/etc/paperclip/copilot-adapter.yaml)",
    )
    args = parser.parse_args()

    config = AdapterConfig.from_file(args.config)

    # Apply log level from config before the first log line that matters.
    os.environ.setdefault("PAPERCLIP_COPILOT_LOG_LEVEL", config.log_level)

    log(
        "INFO",
        "adapter.start",
        config_path=args.config,
        model=config.model,
        timeout_sec=config.timeout_sec,
    )

    _install_signal_handlers()

    try:
        return asyncio.run(_amain(config))
    except Exception as exc:  # noqa: BLE001 -- last-resort catch-all
        log_exception("adapter.uncaught", exc)
        return EXIT_INTERNAL_ERROR


if __name__ == "__main__":
    sys.exit(main())
