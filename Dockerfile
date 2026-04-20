# syntax=docker/dockerfile:1.7
#
# paperclip-copilot-adapter — static image.
#
# Rationale for design decisions:
#  - Multi-stage build so the final image doesn't carry build tools.
#  - Non-root user: reduces blast radius if the Copilot CLI ever parses
#    attacker-controlled content in an unsafe way.
#  - No entrypoint wrapper script: the adapter IS the entrypoint. Any
#    wrapper would just be another place for a mistake.
#  - We install the `@github/copilot` CLI globally because the SDK
#    expects it on PATH. We do NOT pin the CLI version here; operators
#    control it via the build arg GH_COPILOT_CLI_VERSION, which should
#    be set in the image-build pipeline to a known-good revision
#    (regulated envs must pin — this is just the default).
#  - We explicitly do not install gh (GitHub CLI): auth is handled
#    out-of-band by mounting ~/.copilot/ at runtime. Rationale: keeping
#    creds out of the image is mandatory.

ARG GH_COPILOT_CLI_VERSION=latest

# -------- Stage 1: build a wheel -------------------------------------
FROM python:3.11-slim AS builder

WORKDIR /build
COPY pyproject.toml ./
COPY adapter ./adapter
COPY README.md ./
RUN pip install --no-cache-dir build \
 && python -m build --wheel --outdir /wheels

# -------- Stage 2: runtime ------------------------------------------
FROM python:3.11-slim

# Install Node.js (required by the Copilot CLI) and the CLI itself.
# Rationale for node 20: LTS, what @github/copilot documents.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg \
 && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/*

ARG GH_COPILOT_CLI_VERSION
RUN npm install -g "@github/copilot@${GH_COPILOT_CLI_VERSION}" \
 && npm cache clean --force

# Non-root user.
RUN useradd --create-home --shell /bin/bash --uid 10001 adapter
USER adapter
WORKDIR /home/adapter

# Install the adapter wheel.
COPY --from=builder /wheels/*.whl /tmp/
RUN pip install --user --no-cache-dir /tmp/*.whl \
 && rm /tmp/*.whl

# Add user-installed scripts to PATH.
ENV PATH="/home/adapter/.local/bin:${PATH}"

# Default config path — operators mount a read-only config at this
# location. If not mounted, the adapter falls back to built-in defaults.
ENV PAPERCLIP_COPILOT_CONFIG=/etc/paperclip/copilot-adapter.yaml

# Paperclip will spawn us directly. Rationale for not using a shell
# form: avoids signal-forwarding issues (PID 1 quirks with shell ENTRYPOINT).
ENTRYPOINT ["paperclip-copilot-adapter"]
