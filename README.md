# paperclip-copilot-adapter

A Paperclip adapter that dispatches tasks to GitHub Copilot via the
official Python SDK (`github-copilot-sdk`).

This is NOT a `gh copilot suggest` wrapper. `gh copilot suggest` is an
interactive shell-suggestion tool with no agentic loop, no tool calls,
no streaming, and no stable output format. The official Copilot SDK
exposes the same agentic runtime that powers Copilot CLI — with typed
sessions, tool hooks, MCP support, and streaming — and that is what we
wrap.

## Design decisions — the important ones up front

| Decision | Why |
|----------|-----|
| **Python, not TypeScript** | You requested it for compat with your existing MCP Axon proxy stack. The design would have been ~20% smaller as an in-tree TS adapter (mirroring `packages/adapters/claude-local`), but the portability to non-Paperclip deployments offsets that cost. |
| **Invoked by Paperclip's built-in `process` adapter, not a daemon** | Paperclip does not poll external services. Its `process` adapter (`server/src/adapters/process/execute.ts`) spawns child processes per run. We ARE the child process. No heartbeat loop, no Paperclip API client, no long-lived service. |
| **No Dockerfile "multi-instance" topology** | Paperclip supports N agents natively via its UI. `docker-compose.yml` therefore defines ONE reusable image; parallelism is achieved by creating N Paperclip agents that reference it. |
| **SSRF guard present even though we make no HTTP calls today** | The Copilot SDK supports MCP servers and custom tool handlers. The moment an operator enables one of those, the adapter becomes a potential HTTP client. Having the guard in place from day one (tested, 35 unit tests) means we don't retrofit it under pressure. Direct port of Paperclip's own `validateAndResolveFetchUrl`. |
| **Redaction runs even though Paperclip redacts on its side** | Different trust boundary. Paperclip redacts what the server sees; we redact at the agent-process edge. A regulated audit trail needs both. |

## Repository layout

```
paperclip-copilot-adapter/
├── adapter/copilot_adapter/
│   ├── main.py                # CLI entry point + signal handling
│   ├── config.py              # YAML + env override loader
│   ├── task_parser.py         # Paperclip env → structured ParsedTask
│   ├── copilot_runner.py      # SDK wrapper: session, retry, classify errors
│   ├── result_formatter.py    # RunResult → stdout/stderr/exit-code
│   ├── ssrf_guard.py          # Port of validateAndResolveFetchUrl
│   ├── redaction.py           # Hard patterns + entropy-hinted redaction
│   └── log.py                 # Structured JSON logging
├── config/config.yaml         # Default config (no secrets)
├── tests/                     # 87 tests, mocked SDK
├── skills/helm-v2-to-v3-migration.md
├── Dockerfile
├── docker-compose.yml
├── systemd/paperclip-copilot-adapter.service
├── pyproject.toml
└── README.md (this file)
```

## Addressed audit findings (April 2026)

### C4 — SSRF in HTTP adapter (CVSS 8.5)

`ssrf_guard.py` is a line-by-line Python port of Paperclip's
`validateAndResolveFetchUrl` (`server/src/services/plugin-host-services.ts`
lines 40–167). It blocks:

- RFC 1918 IPv4 (`10/8`, `172.16-31/12`, `192.168/16`)
- Loopback (`127/8`, `::1`)
- Link-local (`169.254/16`, `fe80::/10`) — including cloud metadata
- IPv6 ULA (`fc00::/7`)
- IPv4-mapped-in-IPv6 (`::ffff:x.x.x.x`) after unwrapping
- Non-http/https protocols
- DNS rebinding: resolve once, pin the IP, reject if resolution changes

`validate_and_resolve_fetch_url()` also takes an optional
`allowed_hostnames` argument. The adapter uses this to pin outbound
calls (if any) to `{localhost, 127.0.0.1, github.com, api.github.com}`.
Localhost is accepted ONLY when explicitly allow-listed — otherwise
it's rejected like any private IP.

35 tests cover the guard.

### C6 — `local_trusted` mode zero-auth (CVSS 9.8)

Not directly applicable to this adapter — we never call the Paperclip
API ourselves, it calls us. But the design assumes
`PAPERCLIP_DEPLOYMENT_MODE=authenticated`:

- When Paperclip's local-adapter JWT (`PAPERCLIP_API_KEY`) is injected
  into our env, it's passed straight to the Copilot process so its
  `paperclip` skill can authenticate API callbacks.
- We never read that JWT in the adapter itself (defense in depth —
  we don't need to see it, so we don't look at it).

### C7 — `/api/adapters/install` unauthenticated RCE (CVSS 9.9)

Mitigated by deployment pattern: the adapter is installed as a **static
binary** via `pip install` / Dockerfile / systemd unit. It is NEVER
installed via Paperclip's plugin install route. The systemd unit and
Dockerfile are both in this repo; operators deploy via their normal
config-management tooling (Ansible, Puppet, Nix, etc.).

## Integration with Paperclip — step by step

### 1. Build and install the adapter

```bash
pip install .
# or: docker build -t paperclip-copilot-adapter:1.0 .
```

### 2. Authenticate the host user to GitHub Copilot

The Copilot SDK inherits `gh auth` state. Run **once** on the host (or
mount credentials into the container):

```bash
npm install -g @github/copilot   # if not already installed
copilot    # launches interactive auth flow — or set COPILOT_GITHUB_TOKEN
```

### 3. Register the adapter as a Paperclip agent

In the Paperclip UI, create a new agent with:

- **Adapter type**: `process` (the built-in process adapter — we are
  a standard child process).
- **Command**: `paperclip-copilot-adapter` (or absolute path).
- **cwd**: the repo root the agent should operate on. For multiple
  agents, create multiple Paperclip agents each with a different cwd.
- **env** (optional):
  - `PAPERCLIP_COPILOT_CONFIG=/etc/paperclip/copilot-adapter.yaml`
  - `PAPERCLIP_COPILOT_MODEL=gpt-5` (override per agent)
  - `PAPERCLIP_COPILOT_LOG_LEVEL=INFO`
- **workspaceStrategy**: `{ type: "git_worktree" }` is recommended so
  multiple Paperclip runs don't collide on the same filesystem.

### 4. Install the skill pack

Copy `skills/helm-v2-to-v3-migration.md` into the directory listed in
`skill_directories` in `config.yaml` (default:
`/etc/paperclip/skills/`). If you also want the Paperclip-native
coordination skill, copy `skills/paperclip/` from the Paperclip repo
into the same directory.

### 5. Smoke test

```bash
PAPERCLIP_AGENT_ID=smoke \
PAPERCLIP_RUN_ID=test-1 \
PAPERCLIP_COMPANY_ID=co-dev \
PAPERCLIP_TASK_KEY=TEST-1 \
PAPERCLIP_TASK_TITLE="Smoke test" \
PAPERCLIP_WORKSPACE_CWD=/tmp/empty \
echo "What is 2+2?" | paperclip-copilot-adapter --config config/config.yaml
```

Expected: assistant answer on stdout, JSON summary line on stderr,
exit code 0.

## Configuration

See `config/config.yaml` for the full documented set. Every field can
be overridden via `PAPERCLIP_COPILOT_<FIELD_UPPER>` env var, so
per-agent tuning is done via Paperclip's own env-var injection.

**Secrets policy**: no secret may appear in `config.yaml`. The only
credential the adapter needs is the GitHub Copilot auth token, which
is inherited from `gh auth` state (file on disk, rotated by the user
— not by us). If you find yourself about to add a secret to the YAML,
stop and use an env var instead.

## Error handling — what Paperclip sees

Exit codes carry meaning:

| Code | Meaning | Paperclip retry? |
|------|---------|------------------|
| 0    | Success | — |
| 20   | Transient (rate limit, network) | Yes |
| 30   | Auth expired | No — operator action |
| 31   | Quota exceeded | No — billing action |
| 32   | Task rejected: hard-pattern secret in body | No — caller scrub |
| 40   | Internal adapter error | No — bug |

stdout carries the assistant's final message. stderr ends with one
JSON line:

```json
{"schema":"paperclip-copilot-adapter.summary/v1","run_id":"...","success":true,"attempts":1,"duration_sec":12.34,"tool_call_count":3,...}
```

## Observability

Every log line is one JSON object on stdout with schema
`{ts, level, event, pid, ...}`. Every value is run through
`redact_for_logs` — any AWS/GitHub/Anthropic/OpenAI/JWT token or
`Authorization: Bearer …` value is stripped before emission.

Events we emit:

- `adapter.start` — on process start
- `adapter.task_accepted` / `adapter.task_rejected`
- `copilot.run.start` / `copilot.run.retry` / `copilot.run.success` / `copilot.run.error`
- `copilot.permission_request` / `copilot.tool_call`
- `task.completed` — final summary

Ship these via journald (systemd unit) or Docker log driver to your
SIEM.

## Scaling to N agents

**The Paperclip-native way (recommended):** create N Paperclip agents
in the UI, each with a different `cwd`. Paperclip handles scheduling,
isolation, and retry. No containers needed.

**The literal-N-containers way (resource isolation use cases only):**

```bash
docker compose up --scale copilot-adapter=3
```

Each container is single-task; Paperclip must be configured to invoke
the adapter by a per-replica identifier. Complexity cost is high
(Paperclip cannot natively target "replica 2" of a compose service),
so this pattern is only worth it if you have per-agent memory/CPU caps
that the systemd unit's `MemoryMax=`/`CPUQuota=` can't express at your
granularity.

## Migrating to Claude Code

Claude Code replaces `@github/copilot` as the backend agent. Both are
CLI-first agentic runtimes with JSON-RPC / streaming interfaces, so
the migration surface is narrow but non-trivial.

### What changes (~2 files, ~60 lines)

**`copilot_runner.py`** — the SDK dependency. Replace the
`from copilot import CopilotClient` import and the `_run_once`
body with Claude Code's invocation. Claude Code does not yet have a
first-class Python SDK; today the integration is via `claude --print`
(headless mode, one prompt → one response on stdout), similar to what
`packages/adapters/claude-local` does. The wrapper becomes a
`subprocess.run` instead of an async SDK session.

**`config.py`** — add Claude-specific fields: `effort` (low/medium/
high reasoning effort), `dangerously_skip_permissions` (true by
default for headless agents, as in `claude-local`), `extra_args`. The
`model` field stays but its valid values change.

### What stays identical (~6 files)

| File | Why it's reusable |
|------|-------------------|
| `task_parser.py` | Paperclip env vars and the prompt shape are backend-agnostic. |
| `result_formatter.py` | stdout/stderr/exit-code contract is Paperclip's, not Copilot's. |
| `ssrf_guard.py` | Security primitive, agent-agnostic. |
| `redaction.py` | Security primitive, agent-agnostic. |
| `log.py` | Observability primitive, agent-agnostic. |
| `main.py` | Orchestration shell: parses → runs → formats. The "runs" step is the only variable, and it's abstracted behind `run_task()`. |

### Behavioural differences to plan for

| Aspect | Copilot SDK | Claude Code |
|--------|-------------|-------------|
| Interaction model | Session-based, streaming events, tool callbacks in Python | `--print` headless: one prompt, one complete response on stdout |
| Tool invocation | SDK `define_tool` + handler functions in-process | Claude's own tool use (Bash, Edit, etc.) runs inside the Claude process; we see results only in the final response |
| Permission prompts | Handled by `on_permission_request` callback (we approve all) | Controlled by `--dangerously-skip-permissions` flag |
| Rate limit signals | HTTP 429 in SDK exceptions | Visible in stderr as text |
| Model selection | `model=gpt-5` / `claude-sonnet-4-5` / etc. | `--model` flag |
| Authentication | `gh auth` state | `claude login` state OR `ANTHROPIC_API_KEY` env |

### Estimated effort

One senior engineer, one day:

- 2h: write the Claude Code branch of `copilot_runner.py` (mirror
  existing `claude-local` adapter's flag-handling logic).
- 2h: add `backend: copilot | claude_code` field to `config.py`,
  dispatch in `main.py`.
- 2h: update tests — the 35 SSRF + 18 redaction + 16 task_parser tests
  stay; the 9 runner tests need a parallel set for Claude Code.
- 1h: update this README with Claude Code examples.
- 1h: integration smoke test.

### Running both in parallel

Two options:

1. **Same binary, two agents**: set `backend: copilot` on one
   Paperclip agent and `backend: claude_code` on another, both
   pointing at this adapter. The adapter reads the backend field at
   startup and dispatches accordingly.
2. **Two binaries**: build two separate images (`paperclip-copilot-adapter`
   and `paperclip-claude-adapter`). Simpler ops story, redundant
   code. Prefer option 1.

## Known limitations

- **No streaming to Paperclip's UI**: the SDK gives us streaming events,
  but Paperclip's `process` adapter captures stdout in whole chunks,
  not line-by-line. The end-user experience is batch: "nothing, then
  everything". Fixing this requires a custom in-tree TS adapter that
  speaks to Paperclip's streaming callbacks directly.
- **`gh copilot` CLI version not pinned by default**: the Dockerfile's
  `GH_COPILOT_CLI_VERSION` build arg defaults to `latest`. In
  production you MUST pin a specific version in your build pipeline
  and have a promotion process for CLI upgrades.
- **No MCP server wiring by default**: the Copilot SDK supports MCP
  via `mcp_servers=` on `create_session`, but enabling that means
  re-validating the SSRF posture for whatever endpoints those servers
  expose. Left as an explicit opt-in.

## Testing

```bash
pip install -e '.[test]'
pytest -v
```

Expected: 87 passing, 0 failing, < 2s total. Real Copilot SDK calls
are mocked; the real backend is exercised only in the smoke-test
command above.
