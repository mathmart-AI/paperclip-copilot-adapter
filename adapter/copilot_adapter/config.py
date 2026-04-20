"""
Config loader.

Rationale for YAML + env override pattern: secrets never go in the
YAML file (C6 from the audit: loopback bind + no creds in config).
Every sensitive value must come from an env var; the YAML only holds
non-sensitive tuning.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class AdapterConfig:
    # Copilot session
    model: str = "gpt-5"
    timeout_sec: float = 300.0
    max_attempts: int = 3

    # Skills: directories containing Paperclip-style SKILL.md files
    # that Copilot can pick up at runtime.
    skill_directories: list[str] = field(default_factory=list)

    # SSRF allow-list (for any HTTP call the adapter might make later —
    # currently the adapter itself does not make HTTP calls, since
    # Paperclip invokes it over stdin/stdout and the Copilot SDK talks
    # to its local CLI via JSON-RPC. This is future-proofing.)
    allowed_hostnames: list[str] = field(default_factory=lambda: [
        "localhost", "127.0.0.1", "github.com", "api.github.com",
    ])

    # Log level
    log_level: str = "INFO"

    @classmethod
    def from_file(cls, path: str | Path) -> "AdapterConfig":
        """Load YAML config, then override any field from environment.

        Env var format: ``PAPERCLIP_COPILOT_<FIELD_UPPER>``.
        Example: ``PAPERCLIP_COPILOT_MODEL=claude-sonnet-4-5``.

        Rationale: Paperclip agent config can set per-agent env vars
        (see ``packages/adapter-utils/src/types.ts :: AdapterExecutionContext``),
        so the operator can tune per-instance behaviour without touching
        any YAML.
        """
        path = Path(path)
        if path.exists():
            with path.open() as f:
                raw = yaml.safe_load(f) or {}
        else:
            raw = {}

        # Overlay env vars.
        def env_override(field_name: str, current: object) -> object:
            env_key = f"PAPERCLIP_COPILOT_{field_name.upper()}"
            if env_key not in os.environ:
                return current
            raw_val = os.environ[env_key]
            # Type coercion based on current value's type.
            if isinstance(current, bool):
                return raw_val.lower() in ("1", "true", "yes", "on")
            if isinstance(current, int) and not isinstance(current, bool):
                return int(raw_val)
            if isinstance(current, float):
                return float(raw_val)
            if isinstance(current, list):
                # Comma-separated list in env.
                return [item.strip() for item in raw_val.split(",") if item.strip()]
            return raw_val

        defaults = cls()
        kwargs: dict[str, object] = {}
        for fname in (
            "model", "timeout_sec", "max_attempts",
            "skill_directories", "allowed_hostnames", "log_level",
        ):
            current = raw.get(fname, getattr(defaults, fname))
            kwargs[fname] = env_override(fname, current)

        return cls(**kwargs)  # type: ignore[arg-type]
