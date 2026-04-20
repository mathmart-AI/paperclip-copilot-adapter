"""Tests for copilot_runner. We mock the SDK completely — running the
real Copilot CLI requires an authenticated gh subscription, which
belongs in integration tests, not unit tests."""
from __future__ import annotations

import asyncio
from unittest import mock

import pytest

from copilot_adapter.copilot_runner import (
    AuthExpired,
    CopilotError,
    QuotaExceeded,
    RateLimited,
    TransientNetworkError,
    _backoff_delay,
    _classify_error,
    run_task,
)
from copilot_adapter.task_parser import ParsedTask, TaskType


def _fake_task() -> ParsedTask:
    return ParsedTask(
        agent_id="a", run_id="r", company_id="c",
        task_key="T1", task_title="title", session_id=None,
        workspace_cwd="/tmp/w", task_type=TaskType.CODE_GENERATION,
        step_number=None, step_total=None,
        raw_body="body", prompt="do the thing",
    )


class TestClassifyError:
    @pytest.mark.parametrize("msg,expected", [
        ("Not authenticated. Please run gh auth login", AuthExpired),
        ("401 Unauthorized", AuthExpired),
        ("Token expired", AuthExpired),
        ("Quota exceeded for this plan", QuotaExceeded),
        ("premium request limit reached", QuotaExceeded),
        ("429 Too Many Requests", RateLimited),
        ("Rate limit, retry-after 60", RateLimited),
        ("Connection reset by peer", TransientNetworkError),
        ("Request timed out", TransientNetworkError),
        ("Completely unknown error", CopilotError),
    ])
    def test_classification(self, msg: str, expected: type) -> None:
        assert _classify_error(Exception(msg)) is expected


class TestBackoff:
    def test_base_delay(self) -> None:
        # First attempt: ~2s ± jitter
        d = _backoff_delay(1)
        assert 1.5 <= d <= 2.5

    def test_caps_at_max(self) -> None:
        # Large attempt: capped at BACKOFF_MAX_SEC + jitter
        d = _backoff_delay(20)
        assert d <= 150  # 120 + 25% jitter


class TestRunTask:
    def test_success_path(self) -> None:
        task = _fake_task()

        # Mock the inner _run_once to return a canned success.
        with mock.patch(
            "copilot_adapter.copilot_runner._run_once",
            new=mock.AsyncMock(return_value=mock.MagicMock(
                success=True, output="result", exit_code=0,
                attempts=1, duration_sec=1.0, tool_calls=[],
                assistant_messages=["result"], error_message=None,
                error_code=None,
            )),
        ):
            result = asyncio.run(run_task(task, max_attempts=3))
            assert result.success is True
            assert result.output == "result"

    def test_retries_on_rate_limit(self) -> None:
        task = _fake_task()
        call_count = {"n": 0}

        async def fake_run_once(*_args, **_kwargs):
            call_count["n"] += 1
            if call_count["n"] < 3:
                raise Exception("429 too many requests")
            return mock.MagicMock(
                success=True, output="ok", exit_code=0,
                attempts=1, duration_sec=0.1, tool_calls=[],
                assistant_messages=["ok"],
                error_message=None, error_code=None,
            )

        with mock.patch(
            "copilot_adapter.copilot_runner._run_once",
            new=fake_run_once,
        ), mock.patch(
            "copilot_adapter.copilot_runner.asyncio.sleep",
            new=mock.AsyncMock(),  # skip real sleep in tests
        ):
            result = asyncio.run(run_task(task, max_attempts=5))
            assert result.success is True
            assert result.attempts == 3

    def test_no_retry_on_auth_error(self) -> None:
        # Rationale: auth failure must fail fast — retrying wastes the
        # operator's time and logs.
        task = _fake_task()

        async def fake_run_once(*_args, **_kwargs):
            raise Exception("401 unauthorized")

        with mock.patch(
            "copilot_adapter.copilot_runner._run_once",
            new=fake_run_once,
        ), mock.patch(
            "copilot_adapter.copilot_runner.asyncio.sleep",
            new=mock.AsyncMock(),
        ):
            result = asyncio.run(run_task(task, max_attempts=5))
            assert result.success is False
            assert result.error_code == "AuthExpired"
            assert result.attempts == 1  # no retries

    def test_no_retry_on_quota(self) -> None:
        task = _fake_task()

        async def fake_run_once(*_args, **_kwargs):
            raise Exception("Quota exceeded for premium requests")

        with mock.patch(
            "copilot_adapter.copilot_runner._run_once",
            new=fake_run_once,
        ), mock.patch(
            "copilot_adapter.copilot_runner.asyncio.sleep",
            new=mock.AsyncMock(),
        ):
            result = asyncio.run(run_task(task, max_attempts=5))
            assert result.success is False
            assert result.error_code == "QuotaExceeded"
            assert result.attempts == 1

    def test_gives_up_after_max_attempts(self) -> None:
        task = _fake_task()

        async def fake_run_once(*_args, **_kwargs):
            raise Exception("Connection reset")

        with mock.patch(
            "copilot_adapter.copilot_runner._run_once",
            new=fake_run_once,
        ), mock.patch(
            "copilot_adapter.copilot_runner.asyncio.sleep",
            new=mock.AsyncMock(),
        ):
            result = asyncio.run(run_task(task, max_attempts=3))
            assert result.success is False
            assert result.attempts == 3
            assert result.error_code == "TransientNetworkError"
