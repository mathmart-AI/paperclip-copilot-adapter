"""End-to-end smoke test: run main() with SDK fully mocked."""
from __future__ import annotations

import io
import os
import sys
from unittest import mock

# Mock the copilot SDK BEFORE importing any adapter code that imports it.
# Rationale: the SDK requires gh-auth and a running subprocess; neither
# is present in CI. We stub it out with just enough surface for the
# adapter to work.

fake_copilot = mock.MagicMock()


class FakeSession:
    async def send_and_wait(self, prompt, *, timeout=60.0):
        self._captured_prompt = prompt
        return None

    async def disconnect(self):
        pass


class FakeClient:
    def __init__(self, *args, **kwargs):
        self._session = None

    async def create_session(self, *args, **kwargs):
        self._session = FakeSession()
        # Fire an assistant message so the event handler populates output.
        on_event = kwargs.get("on_event")
        if on_event:
            fake_event = mock.MagicMock()
            fake_event.type = "assistant.message"
            fake_event.data.content = "Migration complete: values.yaml updated."
            on_event(fake_event)
        return self._session

    async def stop(self):
        pass


def test_main_e2e():
    with mock.patch.dict(sys.modules, {
        "copilot": mock.MagicMock(CopilotClient=FakeClient),
        "copilot.session": mock.MagicMock(),
    }):
        # Re-import after patching so copilot_runner picks up the fakes.
        import importlib
        import copilot_adapter.copilot_runner as cr
        importlib.reload(cr)
        import copilot_adapter.main as m
        importlib.reload(m)

        stdin = io.StringIO("Migrate the Helm chart values.")
        stdout = io.StringIO()
        stderr = io.StringIO()

        env = {
            "PAPERCLIP_AGENT_ID": "a1",
            "PAPERCLIP_RUN_ID": "r1",
            "PAPERCLIP_COMPANY_ID": "c1",
            "PAPERCLIP_TASK_KEY": "HELM-2",
            "PAPERCLIP_TASK_TITLE": "Helm v2 to v3 — step 2/10",
            "PAPERCLIP_WORKSPACE_CWD": "/tmp/w",
            "PAPERCLIP_COPILOT_LOG_LEVEL": "ERROR",  # quiet
        }
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(sys, "stdin", stdin), \
             mock.patch.object(sys, "stdout", stdout), \
             mock.patch.object(sys, "stderr", stderr), \
             mock.patch.object(sys, "argv", ["test", "--config", "/nonexistent"]):
            exit_code = m.main()

        assert exit_code == 0, f"stderr: {stderr.getvalue()}"
        assert "Migration complete" in stdout.getvalue()
        assert '"success": true' in stderr.getvalue()


if __name__ == "__main__":
    test_main_e2e()
    print("E2E smoke test passed.")
