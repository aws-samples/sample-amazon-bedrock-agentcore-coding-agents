"""runtime_exec unit tests (offline): the CLI-level same-provider fallback.

The shipped path runs a role's coding-agent CLI inside its deployed runtime over
the command shell. codex's OpenAI-on-Bedrock model (gpt-5.5) can be de-registered
or have a transient backend outage; the CLI reports that as a nonzero exit with a
model-down signature in its output (it talks to the mantle endpoint itself, so
there is no HTTPError to classify). run_in_runtime then retries ONCE on the healthy
sibling model, the CLI-level analogue of llm._invoke_openai's HTTP fallback.

These tests stub the SHELL DISPATCH seam (_dispatch_once) and the artifact read,
so they run with no AWS, no runtime, no network.

    python3 -m pytest orchestrator/test_runtime_exec.py -v
"""

from __future__ import annotations

import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import runtime_exec  # noqa: E402

_GONE = ("stream error: ... status 404 Not Found: Engine not found "
         "for model openai.gpt-5.5")
_BACKEND = "codex: the server had an error processing your request (stream disconnected)"
_REAL_BUG = "error: AGENTS.md not found in workspace; nothing to build"


def _stub_dispatch(monkeypatch, scripted):
    """Replace the shell dispatch with a scripted (exit, transcript) per model.

    ``scripted`` maps a model id -> (exit_code, transcript_text). Records the
    sequence of models actually dispatched so the test can assert the retry."""
    calls: list[str] = []

    def fake_dispatch(runtime_arn, agent_id, prompt, run_subdir, artifact_rel,
                      model, region, on_line, timeout_s):
        calls.append(model)
        exit_code, transcript = scripted[model]
        if on_line:
            on_line(transcript)
        return {"exit": exit_code, "transcript": transcript, "session_id": "sid-" + model}

    monkeypatch.setattr(runtime_exec, "_dispatch_once", fake_dispatch)
    return calls


def _stub_artifact(monkeypatch, text="<html>ok</html>"):
    """Replace the atomic archive read-back so a green dispatch yields a body."""
    monkeypatch.setattr(
        runtime_exec, "read_tree_from_runtime",
        lambda *_args, **_kwargs: {"chatbot.html": text.encode()},
    )


def test_runtime_inference_profile_failure_does_not_retry_a_mantle_sibling(monkeypatch):
    model = "global.openai.gpt-5.6-sol"
    calls = _stub_dispatch(monkeypatch, {model: (1, _BACKEND)})
    with pytest.raises(runtime_exec.RoleExecutionError):
        runtime_exec.run_in_runtime(
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/codex-test",
            agent_id="codex", prompt="the supplied request", run_subdir="run1",
            artifact_rel=None, model=model)
    assert calls == [model]


def test_codex_model_gone_falls_back_to_sibling(monkeypatch):
    """gpt-5.5 de-registered (404 'Engine not found' in CLI text) -> retry once on
    the sibling, which succeeds; the run returns the sibling's artifact."""
    # The sibling fallback is opt-in (re:Invent may not use GPT-5.4/5.5 by default).
    import llm  # noqa: PLC0415
    monkeypatch.setattr(llm, "OPENAI_FALLBACK_MODEL", "openai.gpt-5.4")
    calls = _stub_dispatch(monkeypatch, {
        "openai.gpt-5.5": (1, _GONE),
        "openai.gpt-5.4": (0, "wrote chatbot.html"),
    })
    _stub_artifact(monkeypatch, "<html>built</html>")

    out = runtime_exec.run_in_runtime(
        runtime_arn="arn:aws:bedrock-agentcore:...:runtime/codex-xyz",
        agent_id="codex", prompt="build", run_subdir="run1",
        artifact_rel="chatbot.html", model="openai.gpt-5.5")

    assert out["exit"] == 0
    assert out["artifact"] == "<html>built</html>"
    assert calls == ["openai.gpt-5.5", "openai.gpt-5.4"]  # primary, then sibling


def test_codex_backend_outage_falls_back_to_sibling(monkeypatch):
    """A transient 5xx-style CLI failure ('server had an error / stream disconnected')
    also triggers the one-shot sibling retry."""
    # The sibling fallback is opt-in (re:Invent may not use GPT-5.4/5.5 by default).
    import llm  # noqa: PLC0415
    monkeypatch.setattr(llm, "OPENAI_FALLBACK_MODEL", "openai.gpt-5.4")
    calls = _stub_dispatch(monkeypatch, {
        "openai.gpt-5.5": (1, _BACKEND),
        "openai.gpt-5.4": (0, "ok"),
    })
    _stub_artifact(monkeypatch)

    out = runtime_exec.run_in_runtime(
        runtime_arn="arn:...:runtime/codex", agent_id="codex", prompt="build",
        run_subdir="run1", artifact_rel="chatbot.html", model="openai.gpt-5.5")

    assert out["exit"] == 0
    assert calls == ["openai.gpt-5.5", "openai.gpt-5.4"]


def test_codex_real_build_error_does_not_fall_back(monkeypatch):
    """A nonzero exit that is NOT a model-down signature fails loud with no retry:
    the fallback must not paper over a genuine build/config bug."""
    calls = _stub_dispatch(monkeypatch, {
        "openai.gpt-5.5": (1, _REAL_BUG),
    })
    _stub_artifact(monkeypatch)

    with pytest.raises(runtime_exec.RoleExecutionError):
        runtime_exec.run_in_runtime(
            runtime_arn="arn:...:runtime/codex", agent_id="codex", prompt="build",
            run_subdir="run1", artifact_rel="chatbot.html", model="openai.gpt-5.5")
    assert calls == ["openai.gpt-5.5"]  # no retry


def test_claude_role_does_not_fall_back(monkeypatch):
    """A non-OpenAI role (claude-code) has no sibling, so a failure never retries,
    even if the text happens to look like a backend error."""
    calls = _stub_dispatch(monkeypatch, {
        "global.anthropic.claude-sonnet-5": (1, "server had an error"),
    })
    _stub_artifact(monkeypatch)

    with pytest.raises(runtime_exec.RoleExecutionError):
        runtime_exec.run_in_runtime(
            runtime_arn="arn:...:runtime/claude", agent_id="claude-code",
            prompt="build", run_subdir="run1", artifact_rel="mcp_server.py",
            model="global.anthropic.claude-sonnet-5")
    assert calls == ["global.anthropic.claude-sonnet-5"]


def test_claude_daily_quota_fails_even_when_the_cli_exits_zero(monkeypatch):
    """Claude Code prints a 429 and exits zero when its daily allowance is spent.

    The empty checkout must be reported as model capacity, not as a builder that
    decided to write nothing, and an immediate second dispatch would be wasteful.
    """
    model = "global.anthropic.claude-sonnet-5"
    calls = _stub_dispatch(monkeypatch, {
        model: (
            0,
            "API Error: Request rejected (429) - Too many tokens per day, "
            "please wait before trying again.",
        ),
    })

    with pytest.raises(runtime_exec.ModelQuotaError) as excinfo:
        runtime_exec.run_in_runtime(
            runtime_arn="arn:...:runtime/claude",
            agent_id="claude-code", prompt="build", run_subdir="run1",
            artifact_rel=None, model=model)

    assert "MODEL_QUOTA_EXHAUSTED" in str(excinfo.value)
    assert calls == [model]


def test_fallback_disabled_fails_loud(monkeypatch):
    """With WORKSHOP_OPENAI_FALLBACK="" (sibling disabled), a model-down failure
    propagates as RoleExecutionError: the resilience is opt-outable."""
    import llm
    monkeypatch.setattr(llm, "OPENAI_FALLBACK_MODEL", "")
    calls = _stub_dispatch(monkeypatch, {
        "openai.gpt-5.5": (1, _GONE),
    })
    _stub_artifact(monkeypatch)

    with pytest.raises(runtime_exec.RoleExecutionError):
        runtime_exec.run_in_runtime(
            runtime_arn="arn:...:runtime/codex", agent_id="codex", prompt="build",
            run_subdir="run1", artifact_rel="chatbot.html", model="openai.gpt-5.5")
    assert calls == ["openai.gpt-5.5"]


def test_interactive_dispatch_keeps_local_worktree_and_archive_boundary(monkeypatch):
    """The restored TUI path must not regress to the Lab 1 shared NFS workspace."""
    spec = runtime_exec._interactive_dispatch_commands(
        "opencode", "run_1/work/frontend", "amazon-bedrock/model",
        "us-west-2", "mux123", "s3://bucket/run_1/work/frontend.tar.gz",
        "s3://bucket/run_1/skills.tar.gz")
    assert "/tmp/workshop-seed-mux123" in spec["launch"]
    assert "/tmp/workshop-mux123" in spec["launch"]
    assert "worktree-frontend" in spec["launch"]
    assert "WORKSHOP_AGENT_WORKDIR=/tmp/workshop-mux123" in spec["launch"]
    assert "/app/run.sh --model amazon-bedrock/model" in spec["launch"]
    assert "/mnt/s3files" not in spec["launch"]
    assert "tar -C /tmp/workshop-mux123" in spec["snapshot"]
    assert "aws s3api put-object --bucket bucket " \
           "--key runtime-exchange/roles/opencode/run_1/work/frontend/" in spec["snapshot"]
    assert "--body /tmp/workshop-result-mux123.tar.gz" in spec["snapshot"]
    assert "--checksum-algorithm SHA256 --if-none-match '*'" in spec["snapshot"]
    assert "s3://bucket/run_1/work/frontend.tar.gz" not in spec["snapshot"]


def test_console_dispatch_muxes_the_native_tui_and_uploads_a_snapshot(monkeypatch):
    import roles

    # Archive naming is part of preparation, even when shell transport is stubbed.
    # Supply its normal configuration seam so an offline test never asks STS for
    # an account ID and silently misses the console path it intends to exercise.
    monkeypatch.setenv("WORKSHOP_RUNTIME_BUCKET", "workshop-runtime-test")
    model = roles.get("claude-code").default_model

    class Session:
        session_id = "console-mux000000000000000000000000000000000"
        runtime_arn = ("arn:aws:bedrock-agentcore:us-west-2:111122223333:"
                       "runtime/claude_code-X")
        buffer = "TUI ready\n"
        alive = True
        busy = False

        def wait_ready(self, **_kwargs):
            return True

        def emit_banner(self, text):
            self.buffer += f"[orchestrator] {text}\n"

        def send_turn(self, text):
            self.sent = text
            self.buffer += "built the service\n"

        def wait_turn_idle(self, **_kwargs):
            return True

    session = Session()
    monkeypatch.setattr(
        runtime_exec, "_interactive_dispatch_commands",
        lambda *_args, **_kwargs: {
            "launch": "launch\n", "snapshot": "snapshot\n",
            "workdir": "/tmp/work", "user_id": "user", "nonce": "mux123",
            "handoff_id": "a" * 32})
    monkeypatch.setattr(runtime_exec, "_live_session_for", lambda *_args: session)
    monkeypatch.setattr(
        runtime_exec, "_dispatch_once",
        lambda *_args, **_kwargs: pytest.fail("console mux must not run headless"))

    async def snapshot(*_args, **_kwargs):
        assert session.busy, "the original mux keeps the turn busy through upload"
        return {"raw": ("__ROLE_RUN_BEGIN__-mux123\n"
                        "snapshot uploaded\n"
                        "__ROLE_RUN_END__-mux123\n"),
                "exit": 0, "session_id": "snap"}

    monkeypatch.setattr(runtime_exec, "_drive_shell", snapshot)
    accepted = []
    monkeypatch.setattr(runtime_exec, "_accept_result",
                        lambda *args: accepted.append(args) or {"sha256": "sealed"})
    out = runtime_exec.run_in_runtime(
        runtime_arn=session.runtime_arn, agent_id="claude-code",
        prompt="build it", run_subdir="run_1/work/backend",
        artifact_rel=None, model=model)
    assert session.sent == "build it"
    assert session.busy is False
    assert out["live_session"] is True
    assert out["session_id"] == session.session_id
    assert accepted == [("run_1/work/backend", "claude-code", "a" * 32, "us-west-2")]
    assert out["archive_receipt"]["sha256"] == "sealed"


class _MuxSession:
    """The RuntimeShellSession surface _run_in_muxed_pty touches, scripted."""
    session_id = "console-mux000000000000000000000000000000000"
    runtime_arn = "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/claude_code-X"
    alive = True
    busy = False

    def __init__(self, turn_output: str):
        self.buffer = "TUI ready\n"
        self.turn_output = turn_output

    def wait_ready(self, **_kwargs):
        return True

    def emit_banner(self, text):
        self.buffer += f"\n[orchestrator] {text}\n"

    def send_turn(self, text):
        self.sent = text
        self.buffer += self.turn_output

    def wait_turn_idle(self, **_kwargs):
        return True


def _mux_snapshot_ok(monkeypatch, seen_sessions=None):
    async def snapshot(*args, **_kwargs):
        if seen_sessions is not None:
            seen_sessions.append(args[5])          # session_id
        return {"raw": ("__ROLE_RUN_BEGIN__-mux123\nsnapshot uploaded\n"
                        "__ROLE_RUN_END__-mux123\n"), "exit": 0, "session_id": "snap"}
    monkeypatch.setattr(runtime_exec, "_drive_shell", snapshot)
    monkeypatch.setattr(runtime_exec, "_accept_result", lambda *_args: {})


def test_the_snapshot_runs_in_the_ptys_own_session(monkeypatch):
    """A runtimeSessionId IS a microVM. Measured on a live runtime: a marker created in
    session A is visible from a second SHELL of session A and absent from session B. So
    a snapshot opened under its own session id packed a worktree that existed only in
    the PTY's microVM -- and the empty result was then reported as the role having
    "changed nothing", which is how a live console build failed after doing real work."""
    sessions: list[str] = []
    _mux_snapshot_ok(monkeypatch, sessions)
    session = _MuxSession("built it\n")
    runtime_exec._run_in_muxed_pty(
        session, session.runtime_arn, "claude-code", "build it", "run_1/work/backend",
        None, "us-west-2", "snapshot\n", "mux123", None, 600.0, "a" * 32)
    assert sessions == [session.session_id], \
        "the snapshot must share the PTY's microVM, not open a fresh one"


def test_an_interactive_turn_reaches_the_watcher_inside_the_same_window(monkeypatch):
    """A console-dispatched role stayed invisible to the watcher: the transcript had
    no sentinels, so the engine's output window never opened."""
    _mux_snapshot_ok(monkeypatch)
    session = _MuxSession("Writing src/app.js\nWriting src/routes.js\n")
    seen: list[str] = []
    out = runtime_exec._run_in_muxed_pty(
        session, session.runtime_arn, "claude-code", "build it", "run_1/work/backend",
        None, "us-west-2", "snapshot\n", "mux123", seen.append, 600.0, "a" * 32)
    assert out["live_session"] is True
    markers = [runtime_exec.run_window_marker(l) for l in seen]
    assert markers[0] == "begin" and markers[-1] == "end"
    assert "Writing src/app.js" in seen and "Writing src/routes.js" in seen


def test_a_tui_that_quit_to_a_shell_is_a_launcher_failure_not_the_roles(monkeypatch):
    """Live: Claude Code's workspace-trust dialog took the pasted prompt's Enter as
    "No, exit", the TUI quit, and the empty snapshot was reported as the role having
    "finished but changed nothing". The shell prompt at the end of the transcript is
    the tell, and it must be named as OUR failure."""
    _mux_snapshot_ok(monkeypatch)
    dialog = ("Quick safety check: Is this a project you created or one you trust?\n"
              "  No, exit\n  Yes, I trust this folder\n"
              "agent@localhost:/tmp/workshop-7b18b8044156$ \n")
    session = _MuxSession(dialog)
    with pytest.raises(runtime_exec.RoleExecutionError) as excinfo:
        runtime_exec._run_in_muxed_pty(
            session, session.runtime_arn, "claude-code", "build it",
            "run_1/work/backend", None, "us-west-2", "snapshot\n", "mux123", None,
            600.0, "a" * 32)
    msg = str(excinfo.value)
    assert "exited to a shell prompt" in msg and "launcher or platform" in msg
    assert "Quick safety check" in msg, "the evidence must travel with the error"
    assert session.busy is False


def test_a_dollar_sign_inside_tui_output_is_not_a_shell_prompt():
    assert not runtime_exec._tui_exited_to_shell(
        "Total cost: $0.42\nnpm start binds PORT\n")
    assert runtime_exec._tui_exited_to_shell(
        "  No, exit\nagent@localhost:/tmp/workshop-abc$ \n"
        "[orchestrator] result snapshot uploaded; this PTY remains interactive\n"), \
        "the orchestrator's own banner follows the prompt and must be skipped"


# --- Dispatch env contract (Lab 3 telemetry seam) ---------------------------
# _build_command assembles the env prefix for every dispatched role. These
# tests pin each role's exporter settings and its correlation attributes.
# Known users receive a person label; anonymous requests remain unlabelled.

def _cmd_for(agent_id, monkeypatch, identity=None):
    import identity_baggage
    if identity is not None:
        identity_baggage.set_current_identity(identity)
    else:
        identity_baggage.set_current_identity(identity_baggage.ANONYMOUS)
    monkeypatch.delenv("PERUSER_ROLE_ARN", raising=False)
    return runtime_exec._build_command(
        agent_id, "do the thing", "run_test_001", "deliverable/out.md",
        "", "us-west-2", "cafe12345678")


def test_dispatch_enables_claude_code_telemetry(monkeypatch):
    cmd = _cmd_for("claude-code", monkeypatch)
    assert "CLAUDE_CODE_ENABLE_TELEMETRY=1" in cmd
    assert "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318" in cmd
    assert "OTEL_LOGS_EXPORTER=otlp" in cmd


def test_dispatch_enables_validator_telemetry(monkeypatch):
    cmd = _cmd_for("claude-code-validator", monkeypatch)
    assert "CLAUDE_CODE_ENABLE_TELEMETRY=1" in cmd


def test_dispatch_gives_opencode_endpoint_and_flush(monkeypatch):
    cmd = _cmd_for("opencode", monkeypatch)
    assert "OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318" in cmd
    # Short-lived CLI: without an immediate flush the batch span processor
    # dies with the process and the spans never leave the container.
    assert "OTEL_BSP_SCHEDULE_DELAY=1" in cmd


def test_dispatch_carries_run_ledger_identity(monkeypatch):
    from identity_baggage import UserIdentity
    ident = UserIdentity(user_id="sub-1", email="attendee@workshop.aws")
    cmd = _cmd_for("claude-code", monkeypatch, ident)
    assert "AGENTCORE_USER_EMAIL=attendee@workshop.aws" in cmd


def test_dispatch_telemetry_identity_follows_the_seam(monkeypatch):
    # Whatever to_otel_env() returns is what the dispatched process gets.
    # Shipped state: {} -> no user.id in the resource attributes (the Lab 3
    # gap); after the attendee's fix the user stamp must appear alongside the
    # always-on run/agent correlation stamp.
    from identity_baggage import UserIdentity
    ident = UserIdentity(user_id="sub-1", email="attendee@workshop.aws")
    cmd = _cmd_for("claude-code", monkeypatch, ident)
    stamp = ident.to_otel_env().get("OTEL_RESOURCE_ATTRIBUTES")
    if stamp is None:
        assert "user.id=" not in cmd
    else:
        assert "user.id=" in cmd


def test_dispatch_always_stamps_task_correlation(monkeypatch):
    # run.id + agent.id ride every dispatch, identity or not: one Logs
    # Insights query groups a task's cost across the fleet by run.id even
    # though the CLIs cannot join a shared trace tree.
    for agent_id in ("claude-code", "claude-code-validator", "opencode"):
        cmd = _cmd_for(agent_id, monkeypatch)
        assert "run.id=run_test_001" in cmd
        assert f"agent.id={agent_id}" in cmd


def test_dispatch_stamps_the_run_id_not_the_exchange_path(monkeypatch):
    cmd = runtime_exec._build_command(
        "claude-code", "build",
        "run_test_001/work/work_claude-code_123", None,
        "global.anthropic.claude-sonnet-5", "us-east-1", "abc123",
    )
    assert "run.id=run_test_001," in cmd
    assert "run.id=run_test_001/work/" not in cmd


def test_correlation_merges_with_identity_stamp(monkeypatch):
    # The correlation stamp must EXTEND the seam's resource attributes, never
    # clobber them: post-fix, one OTEL_RESOURCE_ATTRIBUTES value carries both.
    from identity_baggage import UserIdentity
    ident = UserIdentity(user_id="sub-1", email="attendee@workshop.aws")
    stamp = ident.to_otel_env().get("OTEL_RESOURCE_ATTRIBUTES")
    cmd = _cmd_for("claude-code", monkeypatch, ident)
    assert cmd.count("OTEL_RESOURCE_ATTRIBUTES=") == 1
    if stamp is not None:
        assert "user.id=" in cmd and "run.id=" in cmd


def test_anonymous_dispatch_never_stamps_identity(monkeypatch):
    cmd = _cmd_for("claude-code", monkeypatch)
    assert "AGENTCORE_USER_EMAIL" not in cmd
    assert "user.id=" not in cmd


def test_dispatch_uses_runtime_local_worktree_and_one_s3_archive(monkeypatch):
    assert runtime_exec.worktree_branch(
        "run_1/work/work_backend_a") == "worktree-work-backend-a"
    cmd = runtime_exec._build_command(
        "claude-code", "build", "run_1/work/backend", None,
        "global.anthropic.claude-sonnet-5", "us-east-1", "abc123",
        archive_uri="s3://bucket/run_1/work/backend.tar.gz",
        skills_uri="s3://bucket/run_1-skills.tar.gz",
    )
    assert "/tmp/workshop-seed-abc123" in cmd
    assert "git -C /tmp/workshop-seed-abc123 worktree add" in cmd
    assert "-b worktree-backend /tmp/workshop-abc123 HEAD" in cmd
    assert "aws s3 cp" in cmd
    assert "s3://bucket/run_1/work/backend.tar.gz" in cmd
    assert "--exclude=node_modules" in cmd
    assert "--exclude=.git" in cmd
    assert "/mnt/s3files/run_1/work/backend" not in cmd


def test_per_user_credentials_apply_only_to_the_agent_cli(monkeypatch):
    """Runtime transport keeps the execution role even for a signed-in user.

    The per-user role is intentionally narrower than the Runtime role and cannot
    read the exchange bucket. Its temporary credentials therefore belong inside
    the CLI subshell, after source download and before result upload.
    """
    import identity_baggage
    import peruser

    identity_baggage.set_current_identity(identity_baggage.UserIdentity(
        user_id="attendee-sub", email="attendee@workshop.aws"))
    monkeypatch.setenv(
        "PERUSER_ROLE_ARN",
        "arn:aws:iam::123456789012:role/workshop-per-user",
    )
    monkeypatch.setattr(
        peruser,
        "assume_as_user",
        lambda *_args: "__ASSUME_USER_CREDENTIALS__; ",
    )

    archive = "s3://bucket/run_1/work/backend.tar.gz"
    cmd = runtime_exec._build_command(
        "claude-code", "build", "run_1/work/backend", None,
        "global.anthropic.claude-sonnet-5", "us-east-1", "abc123",
        archive_uri=archive,
    )

    download = cmd.index(f"aws s3 cp {archive} /tmp/workshop-source-abc123.tar.gz")
    worktree = cmd.index(
        "git -C /tmp/workshop-seed-abc123 worktree add",
        download,
    )
    assume = cmd.index("__ASSUME_USER_CREDENTIALS__")
    subshell_end = cmd.index("); __rc=$?", assume)
    upload = cmd.index("aws s3api put-object --bucket bucket", subshell_end)
    assert download < worktree < assume < subshell_end < upload


# A new issue's build carries the identity ``github:<login>`` (chat.py), and
# the deployed coordinator always has PERUSER_ROLE_ARN (configure_deploy). That login
# labels the run and its telemetry only: no role command may change because of it.
# The headless prefix runs BEFORE the Kiro key fetch, so an assume-role there would
# fetch Kiro's key with the per-user role, which has no Token Vault grant.
_PERUSER = "arn:aws:iam::123456789012:role/cca-peruser"


def _dispatched(agent_id, monkeypatch, identity, peruser=_PERUSER):
    import identity_baggage
    identity_baggage.set_current_identity(identity)
    if peruser:
        monkeypatch.setenv("PERUSER_ROLE_ARN", peruser)
    else:
        monkeypatch.delenv("PERUSER_ROLE_ARN", raising=False)
    headless = runtime_exec._build_command(
        agent_id, "check the work", "run_1/work/validate", None, "m", "us-west-2", "n1",
        archive_uri="s3://bucket/run_1/work/validate.tar.gz",
        result_uri=f"s3://bucket/runtime-exchange/roles/{agent_id}/fixture.tar.gz")
    tui = runtime_exec._interactive_dispatch_commands(
        agent_id, "run_1/work/validate", "m", "us-west-2", "n1",
        "s3://bucket/run_1/work/validate.tar.gz")["launch"]
    return headless, tui


@pytest.mark.parametrize("agent_id", ["kiro", "claude-code", "codex"])
def test_a_github_identity_labels_the_dispatch_but_never_assumes_a_role(
        monkeypatch, agent_id):
    from identity_baggage import ANONYMOUS, UserIdentity
    github = UserIdentity(user_id="github:octocat", name="octocat")
    headless, tui = _dispatched(agent_id, monkeypatch, github)
    for cmd in (headless, tui):
        assert "sts assume-role" not in cmd and "cca-peruser" not in cmd
        assert "AGENTCORE_USER_ID=github:octocat" in cmd
        assert "user.id=github:octocat" in cmd
    # Apart from those labels, the command is exactly the one ./ask.sh's anonymous
    # build dispatches: same order, same credentials, same Kiro key fetch.
    plain_headless, plain_tui = _dispatched(agent_id, monkeypatch, ANONYMOUS, peruser="")

    def unlabeled(cmd):
        cmd = re.sub(r"AGENTCORE_USER_(ID|EMAIL|NAME)=\S* ", "", cmd)
        return cmd.replace("user.id=github:octocat,team.id=workshop,", "")
    assert unlabeled(headless) == plain_headless
    assert unlabeled(tui) == plain_tui


def test_a_github_identity_keeps_kiro_s_key_fetch_on_the_runtime_role(monkeypatch):
    from identity_baggage import UserIdentity
    headless, _tui = _dispatched(
        "kiro", monkeypatch, UserIdentity(user_id="github:mona_acme", name="mona_acme"))
    fetch = headless.index("export KIRO_API_KEY")
    cli = headless.index("); __rc=$?", fetch)
    assert "AWS_ACCESS_KEY_ID" not in headless[:cli]
    assert "get_resource_api_key" in headless


def test_a_signed_in_user_still_runs_under_the_per_user_role(monkeypatch):
    # The exception is scoped to label-only identities; Stage 3 attribution remains.
    from identity_baggage import UserIdentity
    cognito = UserIdentity(user_id="attendee-sub", email="attendee@workshop.aws")
    headless, tui = _dispatched("claude-code", monkeypatch, cognito)
    assert "sts assume-role" in headless and "sts assume-role" in tui
    assert "--role-session-name attendee-sub" in headless


def test_every_api_key_role_materializes_its_credential_on_dispatch():
    """A role whose credential is a VENDOR key must get that key on dispatch.

    This is the gap that shipped: ``_build_command`` runs each CLI DIRECTLY and
    never ``/app/run.sh``, and run.sh was the ONLY thing in the repo that fetched
    Kiro's key from the Token Vault. So the credential chain was coherent for the
    Lab 1 interactive shell and silently broken for every Lab 2 dispatch: the
    registry gives Kiro ``env={}``, so nothing at all exported KIRO_API_KEY and the
    CLI fell through to an interactive login picker.

    Written over the REGISTRY rather than over the id "kiro" so the next role added
    with ``credential="api-key"`` cannot reintroduce the same hole.
    """
    import roles

    brokered = [r for r in roles.REGISTRY if r.brokers_api_key]
    assert brokered, "no role brokers a vault key: the seam under test is gone"

    for role in brokered:
        cmd = runtime_exec._build_command(
            role.id, "check the work", "run_1/work/validate", None,
            role.default_model, "us-west-2", "n1")
        workload, provider = role.vault_names()

        # The key is EXPORTED for the CLI ...
        assert f"export {role.api_key_env}" in cmd
        # ... fetched from the Token Vault with the runtime's own role ...
        assert "get_workload_access_token" in cmd
        assert "get_resource_api_key" in cmd
        # ... naming the SAME workload/provider the provisioning side writes to ...
        assert workload in cmd
        assert provider in cmd
        # ... and it fails loud instead of hanging on a login prompt when empty.
        assert f'if [ -z "${role.api_key_env}" ]' in cmd

        # It belongs INSIDE the CLI subshell: the key must not outlive the CLI,
        # reach the archive upload, or be visible to the surrounding shell.
        fetch = cmd.index(f"export {role.api_key_env}")
        cd_workdir = cmd.index("cd /tmp/workshop-n1")
        subshell_end = cmd.index("); __rc=$?", fetch)
        upload = cmd.index("aws s3api put-object", subshell_end)
        assert cd_workdir < fetch < subshell_end < upload


def test_a_bedrock_native_role_gets_no_api_key_prelude():
    """The vault fetch is scoped to roles that need it, not added to every dispatch.

    A Bedrock-native CLI resolves the AWS chain itself, so an extra control-plane
    call on its dispatch would be latency and a confusing failure mode for nothing.
    """
    import roles

    for role in roles.REGISTRY:
        if role.brokers_api_key:
            continue
        cmd = runtime_exec._build_command(
            role.id, "build it", "run_1/work/backend", None,
            role.default_model, "us-west-2", "n2")
        assert "get_resource_api_key" not in cmd
        assert "get_workload_access_token" not in cmd


def test_the_dispatched_command_is_one_physical_shell_line():
    """The dispatch is echoed and run as ONE command; a newline would hang the PTY.

    The command is written into a PTY, so an embedded newline SUBMITS the partial
    line and leaves the shell at a PS2 continuation prompt: the run then produces no
    output and times out rather than failing. The vault prelude embeds a
    ``python3 -c`` payload, which is exactly the kind of thing that grows a newline,
    so this pins the property for every role.
    """
    import roles

    for role in roles.REGISTRY:
        cmd = runtime_exec._build_command(
            role.id, "build it", "run_1/work/backend", None,
            role.default_model, "us-west-2", "n3")
        # The single trailing newline the command ends with is the RETURN that
        # submits it; there must be no other.
        assert cmd.count("\n") <= 1, f"{role.id}: dispatch spans multiple lines"


def test_the_vault_prelude_python_payload_is_valid_python():
    """The fetch is generated source, so compile it rather than trusting the string."""
    import shlex

    import roles

    for role in roles.REGISTRY:
        if not role.brokers_api_key:
            continue
        prelude = runtime_exec._vault_key_prelude(role, "us-west-2")
        payload = prelude.split('"$(', 1)[1].split(')"', 1)[0]
        tokens = shlex.split(payload)
        source = tokens[tokens.index("-c") + 1]
        compile(source, f"<{role.id}-vault-fetch>", "exec")


def test_the_provisioning_side_and_the_dispatch_name_one_provider(monkeypatch):
    """kiro_config WRITES the key where runtime_exec READS it, under overrides too.

    These were two independent literals. An operator who renamed the provider with
    WORKSHOP_KIRO_PROVIDER moved only one of them, so the console reported the key
    stored while every dispatch fetched from the old name and failed.
    """
    import kiro_config
    import roles

    monkeypatch.setenv("WORKSHOP_KIRO_PROVIDER", "renamed-kiro-key")
    monkeypatch.setenv("WORKSHOP_KIRO_WORKLOAD", "renamed-kiro-workload")

    assert kiro_config._provider_name() == "renamed-kiro-key"
    assert kiro_config._workload_name() == "renamed-kiro-workload"

    cmd = runtime_exec._build_command(
        "kiro", "check", "run_1/work/validate", None, "", "us-west-2", "n4")
    assert "renamed-kiro-key" in cmd
    assert "renamed-kiro-workload" in cmd
    assert roles.get("kiro").vault_names() == (
        "renamed-kiro-workload", "renamed-kiro-key")


def test_the_prompt_crosses_the_typed_shell_as_base64_so_every_byte_survives(monkeypatch):
    """The command is typed into an interactive Runtime shell. Quoted text there went
    through readline: tabs completed filenames, CRLF doubled, and a Ctrl-C byte ran
    the rest of the request as shell."""
    import base64
    import identity_baggage
    identity_baggage.set_current_identity(identity_baggage.ANONYMOUS)
    monkeypatch.delenv("PERUSER_ROLE_ARN", raising=False)
    prompt = "keep\ttabs\r\nand 한글 🐌 and \x03 then `ls` $(rm -rf /)"
    cmd = runtime_exec._build_command(
        "claude-code", prompt, "run_test_001", "deliverable/out.md",
        "", "us-west-2", "cafe12345678")
    encoded = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    assert f'P="$(printf %s {encoded} | base64 -d)";' in cmd
    assert "\t" not in cmd and "\x03" not in cmd and "한글" not in cmd


@pytest.mark.parametrize("text,quota", [
    ("API Error: Request rejected (429) - Too many tokens per day, please wait", True),
    ("  ⎿  API Error: 429 Too many tokens per day", True),
    ("Summary: once the daily limit is exceeded the API returns 429", False),
    ("+    error: 'Daily limit exceeded'", False),
    ("Add a banner that says too many tokens per day", False),
])
def test_only_the_clis_own_429_line_means_the_quota_is_spent(text, quota):
    assert runtime_exec.model_quota_exhausted(text) is quota


# ------------------------------------------------- Python 3.10 handshake timeout
# October 19 (test event 5b5c823d): the host's Python 3.10 websockets raised
# asyncio.TimeoutError on a cold backend handshake. On 3.10 that class is not the
# built-in TimeoutError, so the connect retry treated it as fatal and the team build
# stopped at ROLE_EXECUTION_ERROR without the retry it was owed.
class _HandshakeSession:
    def __init__(self, outcome):
        self.outcome = outcome

    async def __aenter__(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def __aexit__(self, *exc):
        return None


class _HandshakeClient:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def open_shell(self, **kw):
        self.calls.append(kw)
        return _HandshakeSession(self.outcomes.pop(0))


def _open_through_retry(client):
    import asyncio
    import time

    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    async def go():
        async with runtime_exec._open_shell(
                client, "arn:rt", "s" * 36, "shell-1",
                time.monotonic() + 60.0, sleep=sleep) as shell:
            return shell
    return asyncio.run(go()), slept


def test_an_asyncio_handshake_timeout_is_retried_on_the_same_session():
    """Same session (the microVM the first attempt started); a NEW shell ID, because
    the abandoned upgrade can still arrive and kick a shell that shares its ID
    (November 18, team 8; see test_runtime_connect_retry.py)."""
    import asyncio

    client = _HandshakeClient(
        [asyncio.TimeoutError("timed out during opening handshake"), "SHELL"])
    shell, slept = _open_through_retry(client)
    assert shell == "SHELL" and slept == [2.0]
    assert [c["session_id"] for c in client.calls] == ["s" * 36] * 2
    assert client.calls[0]["shell_id"] == "shell-1" != client.calls[1]["shell_id"]


def test_the_python_310_asyncio_timeout_class_is_transient(monkeypatch):
    """Simulate 3.10, where asyncio.TimeoutError is its own Exception subclass."""
    import asyncio
    import types

    class Py310AsyncioTimeout(Exception):
        pass

    assert not issubclass(Py310AsyncioTimeout, TimeoutError)
    monkeypatch.setattr(runtime_exec, "asyncio", types.SimpleNamespace(
        TimeoutError=Py310AsyncioTimeout, sleep=asyncio.sleep))
    assert runtime_exec._transient_connect_error(Py310AsyncioTimeout())
    assert not runtime_exec._transient_connect_error(ValueError("region mismatch"))


def test_a_session_operation_in_progress_409_is_retried_on_a_new_shell():
    """November 27, V2: "HTTP 409 Conflict - Session operation in progress, please retry"
    failed the checker's first connect, and nothing retried it."""
    import types

    class InvalidStatus(Exception):
        def __init__(self, code):
            super().__init__(f"server rejected WebSocket connection: HTTP {code}")
            self.response = types.SimpleNamespace(status_code=code)

    assert runtime_exec._transient_connect_error(InvalidStatus(409))
    assert not runtime_exec._transient_connect_error(InvalidStatus(403))
    client = _HandshakeClient([InvalidStatus(409), InvalidStatus(409), "SHELL"])
    shell, slept = _open_through_retry(client)
    assert shell == "SHELL" and slept == [2.0, 4.0]
    ids = [c["shell_id"] for c in client.calls]
    assert ids[0] == "shell-1" and len(set(ids)) == 3


class _SlowStartShell:
    """A shell whose PTY prints its prompt only after a delay (a restored V2 microVM)."""

    def __init__(self, prompt_after_s, prompt=True):
        import asyncio
        self.events, self.sent = [], []
        self._queue = asyncio.Queue()
        self._prompt_after_s, self._prompt = prompt_after_s, prompt

    def __aiter__(self):
        import asyncio
        from bedrock_agentcore.runtime.shell import ShellChannel

        async def start():
            await asyncio.sleep(self._prompt_after_s)
            if self._prompt:
                self.events.append("prompt")
                await self._queue.put(type("F", (), {"channel": ShellChannel.STDOUT, "text": "$ "})())
        asyncio.get_running_loop().create_task(start())
        return self

    async def __anext__(self):
        return await self._queue.get()

    async def send(self, data):
        self.events.append("send")
        self.sent.append(data)


def test_the_command_is_typed_only_after_the_new_shell_prints_its_prompt():
    """November 27, V2: keystrokes typed before a restored session's PTY spawned never
    reached it; Codex's dispatch then waited 30 minutes beside an idle shell."""
    import asyncio
    import time

    async def go():
        shell = _SlowStartShell(0.3)
        reader = await runtime_exec._await_shell_ready(shell, time.monotonic() + 30)
        await shell.send("cmd")
        first = await reader.__anext__()
        return shell.events, first.text
    events, first = asyncio.run(go())
    assert events == ["prompt", "send"]
    assert first == "$ ", "the prompt frame is replayed to the reader, not lost"


def test_a_shell_that_never_prints_still_gets_its_command_after_the_wait():
    import asyncio
    import time

    async def go():
        shell = _SlowStartShell(10, prompt=False)
        t = time.monotonic()
        await runtime_exec._await_shell_ready(shell, time.monotonic() + 30, wait_s=0.2)
        return time.monotonic() - t
    assert asyncio.run(go()) < 2
