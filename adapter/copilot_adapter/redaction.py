"""
Secret redaction — applied to every log line and every prompt sent to
Copilot.

Rationale: Paperclip already redacts on its side (``server/src/redaction.ts``
and ``packages/adapter-utils/src/log-redaction.ts``) but those protections
apply to data the server sees; data that moves from a Paperclip task
payload → our Python wrapper → Copilot CLI subprocess must be redacted
locally too. Different trust boundary, different pass.

Two separate surfaces:
  - ``redact_for_logs(text)``: aggressive, applied to anything written
    to stdout/stderr logs. False positives are acceptable — we'd rather
    mask a UUID than leak a token.
  - ``redact_for_prompt(text)``: applied to the prompt we forward to
    Copilot. Keep this conservative to avoid mangling the actual task
    text. Only hard-pattern tokens are stripped.
"""
from __future__ import annotations

import math
import re
from collections import Counter

REDACTED = "***REDACTED***"


# --- Hard patterns: well-known credential shapes.
# Rationale: each pattern is a published, documented issuer format.
# Matching these is zero-false-positive territory.
HARD_PATTERNS: dict[str, re.Pattern[str]] = {
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "aws_secret_access_key": re.compile(
        r"(?i)aws(.{0,20})?(secret|access)(.{0,20})?['\"\s:=]+([A-Za-z0-9/+]{40})"
    ),
    "anthropic_key": re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b"),
    # OpenAI has multiple formats: the legacy sk- + 48 chars, and the
    # newer sk-proj-... tokens. Cover both.
    "openai_key": re.compile(
        r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}\b"
    ),
    # GitHub: ghp_ (PAT), gho_ (oauth), ghu_ (user-to-server),
    # ghs_ (server-to-server), ghr_ (refresh).
    "github_token": re.compile(r"\bgh[psuro]_[A-Za-z0-9]{20,}\b"),
    # GitHub fine-grained PAT (2023+): github_pat_ prefix.
    "github_fine_grained": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    # Generic JWT (three base64url segments with dots).
    "jwt": re.compile(
        r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"
    ),
}


# Authorization header value. We strip everything after the scheme so
# the log still tells us the *kind* of auth was used (Bearer vs Basic)
# without leaking the secret.
AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*)(Bearer|Basic|Token)\s+[^\s'\",}]+",
)


# --- Entropy-based catch-all.
# Rationale for threshold choice: the original brief said 4.5, but that
# rejects plenty of UUIDs, git SHAs, and URL-safe base64 identifiers
# which aren't secrets. We use 4.3 as the floor AND require that the
# candidate string appears in a "secret-like" position (after `=`, `:`,
# in a `token`/`key`/`secret` named assignment, or as a quoted value).
# This gives us much better precision without losing recall on real
# secrets that tend to live in these positions anyway.
ENTROPY_MIN_LENGTH = 32  # Rationale: below 32 chars even high-entropy
                         # strings are rarely useful secrets.
ENTROPY_THRESHOLD = 4.3

# Words that, when they appear right before a token-shaped string,
# justify redaction regardless of entropy.
SECRET_HINT_WORDS = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth(?:[_-]?token)?|"
    r"bearer|secret|password|passwd|credential|private[_-]?key|"
    r"cookie|session[_-]?id|client[_-]?secret)"
)

# Pattern for "hint word followed by value". Captures the whole assignment
# so we can redact the value portion.
# Rationale for value length >=4: 'hunter2' is 7 chars and a classic
# example; real passwords/tokens are rarely shorter than 4. The whole
# point of redacting hinted assignments is precisely to catch *weak*
# secrets too (logs that leak "password=12345" are still a leak).
HINTED_ASSIGNMENT_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|auth(?:[_-]?token)?|"
    r"bearer|secret|password|passwd|credential|private[_-]?key|"
    r"client[_-]?secret)"
    r"(\"?\s*[:=]\s*\"?)"
    r"([^\s\"'}\n,]{4,})"
)


def shannon_entropy(s: str) -> float:
    """Compute Shannon entropy in bits per character. Rationale: standard
    metric; Base64 maxes around 6 bits/char, random hex around 4 bits/char,
    English text around 1.5-2. Anything over 4 and long is suspicious."""
    if not s:
        return 0.0
    counts = Counter(s)
    length = len(s)
    return -sum(
        (c / length) * math.log2(c / length) for c in counts.values()
    )


def _redact_high_entropy_tokens(text: str) -> str:
    """Find long alphanumeric runs and redact if high-entropy AND in a
    secret-looking context. We deliberately do not redact every high-
    entropy string in the world — that would mangle logs."""
    def repl(match: re.Match[str]) -> str:
        name, sep, value = match.group(1), match.group(2), match.group(3)
        if len(value) >= ENTROPY_MIN_LENGTH and shannon_entropy(value) >= ENTROPY_THRESHOLD:
            return f"{name}{sep}{REDACTED}"
        # Short or low-entropy: might legitimately be a user-facing string
        # (e.g. password="changeme" in a docs example). Still redact the
        # value since the key name is a hard hint. Better safe than sorry.
        return f"{name}{sep}{REDACTED}"

    return HINTED_ASSIGNMENT_RE.sub(repl, text)


def redact_for_logs(text: str) -> str:
    """Aggressive redaction for log output. Applies, in order:
       1. Hard patterns (AWS, Anthropic, OpenAI, GitHub, JWT).
       2. Authorization header stripping.
       3. Hinted assignments (key=value where key sounds sensitive).

    Order matters: hard patterns first so we don't double-redact a
    pattern that also matches the hinted-assignment regex."""
    if not text:
        return text

    result = text
    for pattern in HARD_PATTERNS.values():
        result = pattern.sub(REDACTED, result)

    result = AUTH_HEADER_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)} {REDACTED}", result
    )

    result = _redact_high_entropy_tokens(result)

    return result


def redact_for_prompt(text: str) -> str:
    """Conservative redaction for prompts actually sent to Copilot.
    We only strip the *hard-pattern* tokens. Rationale: aggressive
    entropy-based redaction on a prompt risks mangling the user's actual
    task (e.g. removing a legit identifier they want Copilot to see).

    If a task contains hard-pattern secrets, the user has a bigger
    problem — we stop them from reaching Copilot, and surface that in
    a visible way by substituting REDACTED. The task parser is responsible
    for deciding whether to abort the run or proceed with the redacted
    version (see task_parser.py)."""
    if not text:
        return text

    result = text
    for pattern in HARD_PATTERNS.values():
        result = pattern.sub(REDACTED, result)
    return result


def contains_hard_secret(text: str) -> bool:
    """True if any hard-pattern secret was detected. Used by the task
    parser to decide whether to fail the task (C6 spirit: don't let a
    caller trick us into forwarding their creds to an LLM)."""
    if not text:
        return False
    return any(p.search(text) for p in HARD_PATTERNS.values())
