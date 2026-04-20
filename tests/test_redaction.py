"""Tests for redaction. Run with: pytest tests/test_redaction.py -v"""
from __future__ import annotations

import pytest

from copilot_adapter.redaction import (
    REDACTED,
    contains_hard_secret,
    redact_for_logs,
    redact_for_prompt,
    shannon_entropy,
)


class TestHardPatterns:

    @pytest.mark.parametrize("secret", [
        "AKIAIOSFODNN7EXAMPLE",  # AWS access key (well-known example)
        "ghp_" + "A" * 36,
        "ghs_" + "a" * 36,
        "github_pat_" + "9" * 82,
        "sk-ant-api03-" + "x" * 40,
        "sk-" + "a" * 48,
        "sk-proj-" + "x" * 40,
    ])
    def test_hard_secret_detected_and_redacted(self, secret: str) -> None:
        text = f"my token is {secret} please"
        redacted = redact_for_logs(text)
        assert secret not in redacted
        assert REDACTED in redacted
        assert contains_hard_secret(text) is True

    def test_jwt_redacted(self) -> None:
        jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        out = redact_for_logs(f"token={jwt}")
        assert jwt not in out

    def test_authorization_header_masked_preserves_scheme(self) -> None:
        # Rationale: we want to know *Bearer* was used but not the value.
        text = "Authorization: Bearer abc123xyz456secret"
        out = redact_for_logs(text)
        assert "Bearer" in out
        assert "abc123xyz456secret" not in out
        assert REDACTED in out


class TestHintedAssignments:

    def test_password_equals_redacted(self) -> None:
        out = redact_for_logs("password=hunter2")
        assert "hunter2" not in out
        assert REDACTED in out

    def test_api_key_json_style(self) -> None:
        out = redact_for_logs('"api_key": "super-secret-value-123456"')
        assert "super-secret-value-123456" not in out

    def test_benign_text_unchanged(self) -> None:
        # Rationale: we don't want to mangle logs that happen to say
        # the word "secret" in a non-assignment context.
        benign = "The secret to good code is readability."
        assert redact_for_logs(benign) == benign


class TestEntropyHeuristic:

    def test_entropy_of_random_base64_is_high(self) -> None:
        random_b64 = "xK9mQ2pR7vN4jL8wT3cY5fH1zB6eU0oP"
        assert shannon_entropy(random_b64) > 4.3

    def test_entropy_of_english_is_low(self) -> None:
        assert shannon_entropy("the quick brown fox jumps") < 4.3

    def test_entropy_of_uuid_not_redacted_without_hint(self) -> None:
        # UUIDs are high-entropy but NOT secrets. Key property: they
        # must survive log redaction when there's no hint word.
        # Rationale: if we redacted every UUID we'd destroy logs.
        text = "run_id=550e8400-e29b-41d4-a716-446655440000"
        # "run_id" is not in SECRET_HINT_WORDS so the UUID stays.
        out = redact_for_logs(text)
        assert "550e8400" in out


class TestPromptRedaction:

    def test_prompt_keeps_benign_text(self) -> None:
        # Prompts must be conservative — we don't want to strip normal
        # task descriptions.
        prompt = "Refactor the database connection pool."
        assert redact_for_prompt(prompt) == prompt

    def test_prompt_strips_hard_secrets(self) -> None:
        prompt = f"Please use API key sk-ant-api03-{'x' * 40} to do X"
        out = redact_for_prompt(prompt)
        assert "sk-ant-api03" not in out
        assert REDACTED in out

    def test_prompt_does_not_strip_ambient_entropy(self) -> None:
        # A task referring to a commit SHA or UUID must pass through.
        prompt = "Review commit 3f4a9c8e7d6b5a4938271605f4e3d2c1b0a9f8e7"
        assert redact_for_prompt(prompt) == prompt
