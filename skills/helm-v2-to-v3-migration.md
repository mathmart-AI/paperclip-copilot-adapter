---
name: helm-v2-to-v3-migration
description: >
  Migrate a Helm chart from v2 (Helm 2.x) to v3 (Helm 3.x) syntax and
  conventions. Use when a Paperclip task asks to upgrade, port, or
  refactor a Helm chart away from Helm 2. Each step is a discrete,
  assignable Paperclip sub-task with measurable acceptance criteria;
  steps flagged [HUMAN-APPROVAL-REQUIRED] must pause for human sign-off.
  This skill is idempotent per step — rerunning a step must be safe.
---

# Helm v2 → v3 Chart Migration

This skill walks one Helm chart through the v2 → v3 migration. It is
designed to be injected into N parallel Paperclip agents, one per
target chart/repo, with no per-instance modification.

## Preconditions

Before step 1, confirm:

- `PAPERCLIP_WORKSPACE_CWD` points at a git worktree containing the
  chart root (expected: `Chart.yaml` at the root or under `charts/`).
- The worktree is on a fresh migration branch (Paperclip's
  `workspaceStrategy: git_worktree` creates this automatically).
- `helm` binary v3.14+ is on `PATH`. If not, stop and escalate.
- A baseline render exists: `helm template . > /tmp/pre-migration.yaml`
  completed without errors. **If `helm template` fails with the v2
  chart already, escalate — the chart is broken before we start.**

## Step 1 — Inventory scan [no approval needed]

**Task title template:** `Helm migration step 1/10: inventory scan for <chart>`

**Goal:** Produce a structured inventory of what will change.

**Actions:**
1. Read `Chart.yaml`. Record: `apiVersion`, `name`, `version`, `appVersion`.
2. List all template files under `templates/`.
3. `grep -rn 'tiller\|\.Release\.Time\|requirements\.yaml\|crd-install'`
   in the chart directory. Record each match with file + line.
4. Check for a `requirements.yaml` file and note its contents.

**Acceptance criteria (must all be true):**
- An inventory markdown file exists at
  `<workspace>/.migration/01-inventory.md` with sections:
  "chart metadata", "template files", "v2-only patterns found",
  "subchart dependencies".
- No chart files were modified in this step (`git diff --stat` shows 0).

**Output to Paperclip:** Post the inventory as a task comment via
the `paperclip` skill.

---

## Step 2 — Update `apiVersion` in Chart.yaml [no approval needed]

**Task title template:** `Helm migration step 2/10: bump Chart.yaml apiVersion to v2`

**Context:** In Helm 3, `Chart.yaml` uses `apiVersion: v2` (confusingly
named — v2 of the *schema*, for Helm *3*). This is the trigger for the
other v3 features.

**Actions:**
1. Edit `Chart.yaml`:
   - Change `apiVersion: v1` to `apiVersion: v2`.
   - If `requirements.yaml` exists (see step 3), its `dependencies:`
     block will be inlined into `Chart.yaml` there.
2. Add a `type: application` field if missing (v3 requires it for
   charts that produce Kubernetes manifests).

**Acceptance criteria:**
- `grep -c 'apiVersion: v2' Chart.yaml` returns 1.
- `helm lint .` exit code is 0 (warnings are OK at this stage).
- `git diff Chart.yaml` shows only the expected two-line change.

---

## Step 3 — Merge `requirements.yaml` into `Chart.yaml` [no approval needed]

**Task title template:** `Helm migration step 3/10: inline dependencies`

**Skip if:** no `requirements.yaml` in the chart.

**Actions:**
1. Read `requirements.yaml`. It has a top-level `dependencies:` array.
2. Append that same `dependencies:` key to `Chart.yaml`.
3. Delete `requirements.yaml` AND `requirements.lock`.
4. Run `helm dependency update` to regenerate `Chart.lock`.

**Acceptance criteria:**
- `test ! -f requirements.yaml && test ! -f requirements.lock`
- `test -f Chart.lock`
- `helm dependency list` shows the same dependencies that were in
  `requirements.yaml`.

---

## Step 4 — Remove v2-only template patterns [no approval needed]

**Task title template:** `Helm migration step 4/10: strip v2-only patterns`

**Actions:** For each match from the step-1 inventory:

| Pattern | Replacement |
|---------|-------------|
| `.Release.Time` references | Remove — not available in Helm 3. Find alternative or derive from an annotation. |
| `crd-install` hook | Move CRDs to `crds/` directory (Helm 3 installs them automatically before other resources). |
| Explicit Tiller ServiceAccount/RoleBinding | Delete — no Tiller in v3. |
| `.Capabilities.KubeVersion.GitVersion` | Replace with `.Capabilities.KubeVersion.Version`. |

**Acceptance criteria:**
- `grep -rn 'tiller\|\.Release\.Time\|crd-install\|KubeVersion\.GitVersion' .` returns no matches.
- `helm template .` renders without error.
- `helm template .` output has the same number of documents as the
  pre-migration baseline (or fewer by *exactly* the count of removed
  Tiller resources — document the diff).

---

## Step 5 — Namespace handling audit [no approval needed]

**Task title template:** `Helm migration step 5/10: namespace explicitness`

**Context:** Helm 2 injected the release namespace into all
resources silently. Helm 3 does not — any resource that doesn't set
`metadata.namespace` ends up in the install-command namespace, but
cluster-scoped resources MUST NOT set it.

**Actions:**
1. For every templated Kubernetes resource:
   - If cluster-scoped (CRD, ClusterRole, ClusterRoleBinding, Namespace,
     StorageClass, PV): ensure NO `metadata.namespace` field.
   - If namespaced: leave `metadata.namespace` unset, let Helm inject.
2. Document in `.migration/05-namespace-audit.md` any resource that
   needed a change.

**Acceptance criteria:**
- `helm template . --namespace testns | yq '.metadata.namespace' | sort -u`
  output does not contain `testns` on cluster-scoped kinds.
- `.migration/05-namespace-audit.md` exists.

---

## Step 6 — Dry-run install against ephemeral cluster [HUMAN-APPROVAL-REQUIRED]

**Task title template:** `Helm migration step 6/10: dry-run — REVIEW`

**Why human approval here:** the next step touches real cluster state
on a test environment. A human must eyeball the template diff to
catch subtle rendering drift (label changes, selector immutability,
etc.) that `helm lint` doesn't surface.

**Actions:**
1. `helm template . > /tmp/post-migration.yaml`
2. `diff -u /tmp/pre-migration.yaml /tmp/post-migration.yaml > /tmp/migration.diff`
3. Post `/tmp/migration.diff` as a Paperclip task comment.
4. Set task status to `needs_review` via the `paperclip` skill.
5. **Wait** — do not proceed until a human reviewer comments
   `/approve migration step 6`.

**Acceptance criteria:**
- Diff posted to the task.
- Task status = `needs_review`.
- Approval comment received.

---

## Step 7 — values.yaml refactor [no approval needed]

**Task title template:** `Helm migration step 7/10: values.yaml cleanup`

**Actions:**
1. Remove keys that were workarounds for Helm 2 limitations (e.g.
   `tiller.*`, explicit service-account settings that duplicate the
   new v3 defaults).
2. Promote any top-level scalar values the chart now expects
   (`image.tag`, `image.repository`) if they were nested under a
   legacy key.
3. Update `values.schema.json` if present.

**Acceptance criteria:**
- `helm lint .` exit code 0, no warnings.
- `helm template . -f values.yaml` produces the same output as
  step-6 baseline (byte-equal diff).

---

## Step 8 — CI pipeline update [HUMAN-APPROVAL-REQUIRED]

**Task title template:** `Helm migration step 8/10: CI — REVIEW`

**Why human approval:** CI changes affect the whole team. A human
owner for the repo should sign off.

**Actions:**
1. Locate CI config (`.github/workflows/*.yml`, `.gitlab-ci.yml`, or
   the project's standard).
2. Replace any `helm init`, `tiller` references with v3 equivalents.
3. Pin `helm` version to a v3.x line (e.g. `3.14.x`).
4. Post the proposed diff as a task comment.
5. Set status to `needs_review`.

---

## Step 9 — Live upgrade dry-run [HUMAN-APPROVAL-REQUIRED]

**Task title template:** `Helm migration step 9/10: live upgrade dry-run — REVIEW`

**Why human approval:** this is the last checkpoint before
`helm upgrade` hits any real cluster (even staging).

**Actions:**
1. Authenticate to the staging cluster (out-of-band; do NOT embed
   creds in the workspace).
2. `helm upgrade --dry-run --install <release> . --namespace <ns>`.
3. Capture and post the full output.
4. Set task status to `needs_review`.

---

## Step 10 — Record migration in repo [no approval needed]

**Task title template:** `Helm migration step 10/10: commit + tag`

**Actions:**
1. Write `.migration/COMPLETED.md` with: date, helm version used,
   list of all per-step artefacts under `.migration/`.
2. Commit all changes with message:
   `chore(helm): migrate to v3 — paperclip task <TASK_KEY>`
3. Create a PR. Title: `Helm v3 migration: <chart-name>`.

**Acceptance criteria:**
- PR exists and is linked on the Paperclip task.
- All previous steps marked `done`.

## Notes for parallel use

This skill is safe to inject into N agents working on different charts
in different repos simultaneously. Each agent's `PAPERCLIP_WORKSPACE_CWD`
isolates its file operations. Do NOT share state between instances via
environment variables or filesystem paths outside the workspace.
