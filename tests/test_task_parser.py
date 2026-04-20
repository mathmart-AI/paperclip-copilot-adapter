"""Tests for task_parser."""
from __future__ import annotations

import os
from unittest import mock

import pytest

from copilot_adapter.task_parser import (
    MAX_PROMPT_CHARS,
    ParsedTask,
    TaskType,
    _detect_step,
    _detect_type,
    parse_from_environment,
)


class TestDetectType:
    def test_migration_keyword(self) -> None:
        assert _detect_type("Helm v2 to v3 migration", "") == TaskType.MIGRATION

    def test_code_review_keyword(self) -> None:
        assert _detect_type("Review the PR", "") == TaskType.CODE_REVIEW

    def test_documentation_keyword(self) -> None:
        assert _detect_type("Write docstring", "") == TaskType.DOCUMENTATION

    def test_code_generation_keyword(self) -> None:
        assert _detect_type("Implement a retry wrapper", "") == TaskType.CODE_GENERATION

    def test_unknown_when_no_match(self) -> None:
        assert _detect_type("Refactor", "Some changes.") == TaskType.UNKNOWN

    def test_migration_beats_implement_in_body(self) -> None:
        # Rationale: order of detection matters — migration is more
        # specific than implement.
        title = "Step 2 of Helm migration"
        body = "Implement the new chart structure."
        assert _detect_type(title, body) == TaskType.MIGRATION


class TestDetectStep:
    @pytest.mark.parametrize("text,expected", [
        ("Step 3/12", (3, 12)),
        ("Step 5 of 10", (5, 10)),
        ("Migration task (7/15)", (7, 15)),
    ])
    def test_step_patterns(self, text: str, expected: tuple[int, int]) -> None:
        assert _detect_step(text, "") == expected

    def test_no_step_returns_none(self) -> None:
        assert _detect_step("Implement feature X", "") == (None, None)


class TestParseFromEnvironment:
    def _env(self, **overrides: str) -> dict[str, str]:
        base = {
            "PAPERCLIP_AGENT_ID": "agent-1",
            "PAPERCLIP_RUN_ID": "run-abc",
            "PAPERCLIP_COMPANY_ID": "co-1",
            "PAPERCLIP_TASK_KEY": "TASK-42",
            "PAPERCLIP_TASK_TITLE": "Migrate Helm v2 to v3 — step 2/10",
            "PAPERCLIP_WORKSPACE_CWD": "/tmp/workspace/repo-a",
        }
        base.update(overrides)
        return base

    def test_basic_parse(self) -> None:
        with mock.patch.dict(os.environ, self._env(), clear=True):
            task = parse_from_environment(stdin_text="Please migrate the chart.")
            assert task.agent_id == "agent-1"
            assert task.run_id == "run-abc"
            assert task.task_key == "TASK-42"
            assert task.task_type == TaskType.MIGRATION
            assert task.step_number == 2
            assert task.step_total == 10
            assert "Migrate Helm v2 to v3" in task.prompt
            assert "migration step: 2 of 10" in task.prompt.lower()

    def test_prompt_truncation(self) -> None:
        huge_body = "x" * (MAX_PROMPT_CHARS * 2)
        with mock.patch.dict(os.environ, self._env(), clear=True):
            task = parse_from_environment(stdin_text=huge_body)
            assert len(task.prompt) <= MAX_PROMPT_CHARS + 100  # tolerance for preamble
            assert "[truncated]" in task.prompt

    def test_hard_secret_rejected(self) -> None:
        # Rationale: this is the C6-spirit gate — refuse to forward
        # tokens to an external LLM.
        body = f"Use token sk-ant-api03-{'x' * 40} for this task"
        with mock.patch.dict(os.environ, self._env(), clear=True):
            with pytest.raises(ValueError, match="hard-pattern secrets"):
                parse_from_environment(stdin_text=body)

    def test_soft_secret_redacted_in_prompt(self) -> None:
        # Entropy-hinted patterns are NOT hard secrets; we still want
        # the prompt to go through (conservative prompt redaction).
        body = "Here is a config value: api_version=2"
        with mock.patch.dict(os.environ, self._env(), clear=True):
            task = parse_from_environment(stdin_text=body)
            # Not a hard pattern; body passes through.
            assert "api_version" in task.prompt

    def test_workspace_in_preamble(self) -> None:
        with mock.patch.dict(os.environ, self._env(), clear=True):
            task = parse_from_environment(stdin_text="Do the thing.")
            assert "/tmp/workspace/repo-a" in task.prompt

    def test_defaults_when_env_missing(self) -> None:
        # Rationale: adapter should not crash if Paperclip forgets to set
        # a var — it should proceed with placeholders and log a warning.
        with mock.patch.dict(os.environ, {}, clear=True):
            task = parse_from_environment(stdin_text="Hello.")
            assert task.agent_id == "unknown-agent"
            assert task.run_id == "unknown-run"
            assert task.task_type == TaskType.UNKNOWN
