"""Dispatch a role to its coding-agent deployed on AgentCore Runtime.

This is the shipped, real-only producer: it runs a role's coding-agent CLI INSIDE
the role's deployed AgentCore Runtime container, over the AgentCore command shell
(``AgentCoreRuntimeClient.open_shell`` → ``ShellSession``). There is no in-process
CLI runner on the shipped path; a role's CLI only ever runs in its deployed
Runtime, never on the orchestrator box:

  1. open a WebSocket shell on the role's runtime (SigV4, the server-side path);
  2. download the exact tracked checkout archive and expand it into a run-local
     Git seed on Runtime local disk;
  3. create the role's named Git worktree and run its native headless CLI there;
  4. exclude dependency/cache directories and upload one result archive;
  5. capture STDOUT between sentinels so prompt echo and ANSI noise never pollute
     the transcript.

The role prompts are identical to the in-process path; only WHERE the CLI runs
changes. A missing runtime, a nonzero exit, or a missing/empty artifact raises
``RoleExecutionError``; the run fails loud, it never degrades to a local build.

Why a sync wrapper around an async SDK: the engine drives roles on worker
threads. ``run_in_runtime`` owns its own event loop per call (``asyncio.run`` in
a private thread is unsafe to nest, so we run the coroutine on a fresh loop),
keeping the engine's threading model unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import shlex
import time
import uuid
from typing import Any, Callable
from urllib.parse import urlsplit

import roles as _roles
from pty_typing import frames, typeable

# Strip the VT/ANSI noise the PTY interleaves with output so sentinel lines
# compare cleanly. In order: OSC (ESC ] … BEL/ST, set-title etc.); CSI (ESC [,
# including private-mode markers ``<=>?`` before the params and intermediate
# bytes, e.g. ``ESC[>4m`` / ``ESC[?2004l``); the single-char Fe escapes
# (ESC 7, ESC 8, ESC = , ESC ( B …); BEL; and the remaining lone control bytes
# (keeping TAB and newline).
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*?(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_FE_RE = re.compile(r"\x1b[\x20-\x2f]*[0-9@-_a-z=>]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # keep \t (\x09) and \n (\x0a)


def _clean(text: str) -> str:
    text = _OSC_RE.sub("", text)
    text = _CSI_RE.sub("", text)
    text = _FE_RE.sub("", text)
    return _CTRL_RE.sub("", text)

# Sentinels delimit the CLI output and the artifact read-back inside the one
# shell transcript, so capture is exact regardless of prompt echo / ANSI control.
_RUN_BEGIN = "__ROLE_RUN_BEGIN__"
_RUN_END = "__ROLE_RUN_END__"


_RUN_MARKER_RE = re.compile(
    rf"^(?:{re.escape(_RUN_BEGIN)}|{re.escape(_RUN_END)})(?:-\S+)?$")


def run_window_marker(line: str) -> str | None:
    """``"begin"`` / ``"end"`` when this transcript line IS a run sentinel, else None.

    Public so a live watcher can show the same slice the engine captures, rather than
    the wrapper around it: before the first marker the transcript is archive download,
    worktree setup and the echoed dispatch command, which is scaffolding, not the role
    working.

    The whole-line rule is the one ``_slice`` documents and is load-bearing for the
    same reason: the command ECHO contains the sentinel VALUES mid-line (in the
    ``B1=...; E1=...`` assignment), so a substring match opens the window on the echo
    itself and the wrapper leaks in. Only the EXECUTED ``echo "$B1"`` puts a sentinel
    alone on its own line. Observed live: a watcher that matched the prefix showed the
    tar command's own arguments as the role's work.
    """
    stripped = _clean(line).strip()
    if not _RUN_MARKER_RE.match(stripped):
        return None
    return "begin" if stripped.startswith(_RUN_BEGIN) else "end"

# Directories a build creates that are not source. They are reproducible from the
# manifest the agent wrote and never cross the Runtime exchange boundary.
#
# `dist` and `build` are deliberately absent. Either can be an agent-authored
# deliverable, so the engine cannot classify those names as caches.
_TREE_EXCLUDES = ("node_modules", "__pycache__", ".git", ".venv", "venv",
                  ".pytest_cache", ".ruff_cache", ".mypy_cache", ".next",
                  ".cache")

# Per-role execution facts (the Bedrock env each CLI needs, the telemetry env that
# makes it emit, and the headless invocation itself) all come from the role
# REGISTRY (``roles.py``), which declares them once. They used to be three parallel
# dicts keyed by agent id here, which is three places to forget a role.
#
# Telemetry note (Lab 3): every agent image runs an OTel collector sidecar on
# 127.0.0.1:4318 (started at boot by entrypoint.sh); a role's telemetry_env makes
# its CLI emit to it. Enabling emission is only half the story: WHO ran it comes
# from identity.to_otel_env() merged in _build_command.


def _role(agent_id: str) -> "_roles.Role":
    """The registry entry for a dispatch target, or a loud failure. A role that is
    registered but NOT on the served roster still resolves here: the roster decides
    what is offered, while this is the executor being asked to run a specific id."""
    try:
        return _roles.get(agent_id)
    except _roles.UnknownRole:
        raise RoleExecutionError(f"unknown agent: {agent_id}") from None


def _cli_invocation(agent_id: str, prompt_var: str, model: str, workdir: str) -> str:
    """The headless CLI command for one agent, run DIRECTLY (not via /app/run.sh,
    which ``cd``s to ``$HOME`` and would move the artifact off the run workspace).

    ``prompt_var`` is a shell variable name holding the (already-safely-assigned)
    prompt, so the prompt text never needs re-quoting here. The command template and
    the default model are the role's own (registry), so each CLI's standard headless
    one-shot form lives with the role that needs it. ``workdir`` is the run workspace
    the caller has already cd'd into; some CLIs need it PASSED EXPLICITLY because
    they anchor their project at the nearest git root rather than process cwd.
    """
    return _role(agent_id).command(prompt_var, model, workdir)


class RoleExecutionError(RuntimeError):
    """A role's runtime dispatch failed (no runtime, nonzero exit, missing artifact)."""


class RemoteExecutionUnsettled(RoleExecutionError):
    """A command may still be executing. No retry or repository-claim release."""

    def __init__(self, runtime_arn: str, session_id: str, detail: str):
        self.runtime_arn = runtime_arn
        self.session_id = session_id
        super().__init__(
            "REMOTE_EXECUTION_UNSETTLED: " + detail
            + "; the owned Runtime session's termination has not been confirmed")


class ModelQuotaError(RoleExecutionError):
    """The CLI reached its model but the account's daily token allowance is spent."""


class RoleTurnLimitError(RoleExecutionError):
    """A native CLI exhausted its turn budget; a fresh dispatch restarts the task."""

    def __init__(self, agent_id: str, turn_limit: int, exit_code: int,
                 transcript: str):
        self.agent_id = agent_id
        self.turn_limit = turn_limit
        self.exit_code = exit_code
        super().__init__(
            f"ROLE_TURN_LIMIT: {agent_id} reached its {turn_limit}-turn CLI limit "
            f"and exited {exit_code}; transcript tail:\n{transcript[-600:]}")


_CLAUDE_TURN_LIMIT_RE = re.compile(r"Error: Reached max turns \(([1-9][0-9]*)\)")


# Only the CLI's own API error line counts. The transcript also carries the prompt
# and, in the console's PTY, whatever the TUI showed (edit diffs included): a
# generic "daily limit ... exceeded" pattern matched a participant's feature
# ("once the daily limit is exceeded the API returns 429") and discarded a
# successful build as MODEL_QUOTA_EXHAUSTED.
_DAILY_MODEL_QUOTA_RE = re.compile(
    r"^\W*API Error:[^\n]*\b429\b[^\n]*too many tokens per day",
    re.IGNORECASE | re.MULTILINE,
)


def model_quota_exhausted(output: str) -> bool:
    """Recognize the daily-limit error Claude Code can print while exiting zero."""
    return bool(_DAILY_MODEL_QUOTA_RE.search(output or ""))


def region_for(runtime_arn: str, fallback: str | None = None) -> str:
    """The region a runtime call MUST use: the one in the runtime's own ARN.

    An AgentCore ARN carries its region (``arn:aws:bedrock-agentcore:<region>:...``)
    and ``open_shell`` REJECTS a client whose region differs, so the ARN is the only
    authoritative source. A caller-supplied default is a guess, and a hardcoded
    default is a guess that is silently wrong in every other region: this file used
    to default to ``us-west-2``, and on a us-east-1 event box every workspace
    read-back raised "ARN region does not match client region" and was reported to
    the attendee as their agent having written nothing.

    Falls back (only for a non-ARN target, e.g. the local ``agentcore dev`` URI) to
    the caller's value, then the ambient region, and never to a literal region."""
    parts = (runtime_arn or "").split(":")
    if len(parts) > 3 and parts[3]:
        return parts[3]
    return (fallback or os.environ.get("WORKSHOP_BEDROCK_REGION")
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION") or "")


def _client(region: str):
    # Lazy import: the SDK is only needed when actually dispatching to a runtime,
    # mirroring llm.py / executor.py. Keeps unit tests import-light.
    from bedrock_agentcore.runtime import AgentCoreRuntimeClient  # noqa: PLC0415
    return AgentCoreRuntimeClient(region=region)


def _dispatch_env(role: "_roles.Role", region: str, run_subdir: str, agent_id: str,
                  model: str, extra: dict[str, str] | None = None) -> tuple[dict[str, str], Any]:
    """The environment every dispatched turn starts with, and the caller's identity.

    One copy for both the headless and the console-muxed dispatch (they had drifted):
    the Runtime's own region, the role's registry env and telemetry env, the model
    override for a CLI that reads it from the environment (``model_env``), the
    authenticated submitter's attribution and telemetry labels, and the run.id /
    agent.id correlation, merged (never overwritten) so the identity stamp survives.
    Every role of one run carries the same run.id, so one Logs Insights query can
    group a task's cost across the fleet although the CLIs share no trace tree.
    """
    env = {"AWS_REGION": region, "AWS_DEFAULT_REGION": region,
           **(extra or {}), **role.env, **role.telemetry_env}
    if role.model_env and model:
        env[role.model_env] = model
    identity = None
    try:
        from identity_baggage import get_current_identity
        identity = get_current_identity()
        if identity is not None and not identity.is_anonymous():
            env.update(identity.to_env())
            # Carry the known submitter into exported request events.
            env.update(identity.to_otel_env())
    except Exception:
        identity = None
    run_id = run_subdir.split("/", 1)[0]
    corr = f"run.id={run_id},agent.id={agent_id}"
    existing = env.get("OTEL_RESOURCE_ATTRIBUTES", "")
    env["OTEL_RESOURCE_ATTRIBUTES"] = f"{existing},{corr}" if existing else corr
    return env, identity


def _vault_key_prelude(role: "_roles.Role", region: str) -> str:
    """Shell that exports a role's VENDOR API key, fetched from the Token Vault.

    Returns "" for every role that authenticates with AWS credentials, so the
    default dispatch is byte-identical to before.

    Why this exists at all: ``_build_command`` runs each role's CLI DIRECTLY and
    deliberately not through ``/app/run.sh`` (which ``cd``s to ``$HOME`` and would
    move the artifact off the run workspace). ``run.sh`` is where the Lab 1
    interactive session gets its key, so a role whose only credential is a vendor
    key had NOTHING on the Lab 2 dispatch path: ``kiro-cli`` then falls through to an
    interactive "Select login method" picker and the headless PTY hangs or fails
    with no explanation.

    Three properties are deliberate, and they are the same ones ``run.sh`` has:

      * The key is fetched with the RUNTIME'S OWN role (``GetWorkloadAccessToken``
        then ``GetResourceApiKey``) at dispatch time, so it is never a runtime
        environment variable on the ARN, where anyone who can ``GetAgentRuntime``
        could read it.
      * It lives only in the CLI subshell's memory. The prelude is emitted INSIDE
        the ``( ... )`` that wraps the CLI, so it never reaches the surrounding
        shell, the archive upload, or the transcript.
      * It FAILS LOUD. An empty fetch prints one actionable line naming the
        provider to fix and returns nonzero WITHOUT running the CLI, rather than
        letting the CLI hang on a login prompt. That mirrors ``run.sh``'s own
        guard, which this path bypasses by never invoking run.sh.
    """
    if not role.brokers_api_key:
        return ""
    workload, provider = role.vault_names()
    key_env = role.api_key_env
    # The fetch is the same two Token Vault calls run.sh's fetch_api_key() makes.
    # It MUST render as a single physical line: the whole dispatch is one shell
    # command echoed back by the PTY, and an embedded newline would make the shell
    # sit at a PS2 continuation prompt instead of running. So there is no try/except
    # here (that needs newlines); a failed fetch prints boto3's own traceback on
    # stderr, which lands in the transcript for diagnosis, and the shell guard below
    # turns the resulting empty value into one actionable line. boto3 is in every
    # agent image (its Dockerfile pip-installs it for exactly this call).
    py = (
        "import boto3,warnings;warnings.filterwarnings('ignore');"
        "from botocore.config import Config;"
        f"c=boto3.client('bedrock-agentcore',region_name={region!r},"
        "config=Config(connect_timeout=5,read_timeout=10,"
        "retries={'max_attempts':2}));"
        f"t=c.get_workload_access_token(workloadName={workload!r})"
        "['workloadAccessToken'];"
        "print(c.get_resource_api_key(workloadIdentityToken=t,"
        f"resourceCredentialProviderName={provider!r})['apiKey'],end='')"
    )
    # AgentCore exec shells may omit the image's SDK environment from PATH.
    # Match run.sh's host fallback and keep selection inside this key fetch.
    fetch_command = (
        "__workshop_vault_python=/opt/workshop-python/bin/python3; "
        'if [ ! -x "$__workshop_vault_python" ]; then '
        "__workshop_vault_python=python3; fi; "
        f'"$__workshop_vault_python" -W ignore -c {shlex.quote(py)}'
    )
    missing = (
        f"[auth] ERROR: no {key_env} for role {role.id}: the Token Vault credential "
        f"provider {provider!r} on workload identity {workload!r} returned no key. "
        "Save it with the hidden key prompt (Lab 3, Check Kiro's API Key, In your "
        "account; Agent Studio: Settings > Kiro access); no redeploy is needed, then "
        "submit again.")
    return (
        f'{key_env}="$({fetch_command})"; '
        f"export {key_env}; "
        f"if [ -z \"${key_env}\" ]; then "
        f"echo {shlex.quote(missing)} >&2; "
        "exit 1; fi; "
    )


def _peruser_prefix(identity: Any, region: str) -> str:
    """The per-user role assumption to run before a role's CLI, or "".

    "" unless a per-user role is wired (``PERUSER_ROLE_ARN``) AND the submitter is a
    signed-in workshop user (``UserIdentity.attributes_cost``). A GitHub login from
    the new-issue event path labels the run and its telemetry but never selects
    credentials, so that dispatch is the one ``./ask.sh`` would make: no
    ``sts assume-role`` before the CLI, and the Kiro key fetched with the Runtime's
    own role. The assumption itself is ``peruser.assume_as_user``.
    """
    role_arn = os.environ.get("PERUSER_ROLE_ARN", "")
    try:
        if not role_arn or identity is None or not identity.attributes_cost():
            return ""
        from peruser import assume_as_user  # noqa: PLC0415
        return assume_as_user(identity.user_id, role_arn, region)
    except Exception:  # noqa: BLE001 (attribution never blocks a dispatch)
        return ""


def worktree_branch(run_subdir: str) -> str:
    """Derive the role's stable local worktree branch from its isolated work id."""
    leaf = run_subdir.replace("\\", "/").strip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"[^a-z0-9]+", "-", leaf.lower()).strip("-")
    return f"worktree-{slug or 'role'}"


def _result_destination(source_uri: str, run_subdir: str, agent_id: str,
                        handoff_id: str) -> str:
    """Derive a producer destination from coordinator configuration, without I/O."""
    import runtime_stage  # noqa: PLC0415
    source = urlsplit(source_uri)
    if source.scheme != "s3" or not source.netloc:
        raise RoleExecutionError("ARTIFACT_TRANSFER_ERROR: invalid source bucket")
    return (f"s3://{source.netloc}/"
            f"{runtime_stage.result_key(run_subdir, agent_id, handoff_id)}")


def _result_upload_command(result_uri: str, path: str, region: str) -> str:
    destination = urlsplit(result_uri)
    if destination.scheme != "s3" or not destination.netloc or not destination.path:
        raise RoleExecutionError("ARTIFACT_TRANSFER_ERROR: invalid result destination")
    # Single-part PutObject supplies a whole-object SHA-256. The role's IAM policy
    # requires If-None-Match: *; s3 cp can neither enforce this nor replace an input.
    return (
        f"aws s3api put-object --bucket {shlex.quote(destination.netloc)} "
        f"--key {shlex.quote(destination.path.lstrip('/'))} "
        f"--body {shlex.quote(path)} --content-type application/gzip "
        f"--checksum-algorithm SHA256 --if-none-match '*' "
        f"--region {shlex.quote(region)} >/dev/null"
    )


def _accept_result(run_subdir: str, agent_id: str, handoff_id: str,
                   region: str) -> dict[str, str]:
    import runtime_stage  # noqa: PLC0415
    try:
        return runtime_stage.accept_result(run_subdir, agent_id, handoff_id, region)
    except Exception as exc:
        raise RoleExecutionError(
            f"ARTIFACT_TRANSFER_ERROR: {agent_id}'s exact result archive could not "
            f"be verified and sealed: {exc}") from exc


def _build_command(agent_id: str, prompt: str, run_subdir: str,
                   artifact_rel: str | None, model: str, region: str,
                   nonce: str, archive_uri: str | None = None,
                   skills_uri: str | None = None,
                   result_uri: str | None = None) -> str:
    """The one shell line dispatched into the runtime.

    Downloads the exact tracked checkout archive, creates one linked Git worktree
    on Runtime-local disk, runs the agent there, then atomically uploads one result
    archive. No checkout or Git metadata traverses the S3 Files NFS surface.

    The PTY echoes the whole command line back before running it, so the literal
    sentinel strings would appear in the echo as well as in the real output. To
    capture exactly, the sentinels are assembled at run time from a per-call
    ``nonce`` held in shell variables: the command ECHO shows ``$B1``/``$E1``
    (the variable names), while only the EXECUTED ``echo "$B1"`` emits the
    expanded nonce value, so a search for the value matches real output only.
    ``set -o pipefail`` is intentionally NOT used: the artifact read-back must
    run regardless, and the captured exit code reflects the CLI itself.
    """
    # Fresh local paths per turn prevent files from a failed/previous shell leaking
    # into this attempt. Only the coordinator can advance the stable input object;
    # the role creates one new output and edits only its linked local worktree.
    workdir = f"/tmp/workshop-{nonce}"
    seed_dir = f"/tmp/workshop-seed-{nonce}"
    source_archive = f"/tmp/workshop-source-{nonce}.tar.gz"
    result_archive = f"/tmp/workshop-result-{nonce}.tar.gz"
    archive_uri = archive_uri or f"s3://workshop-runtime-exchange/{run_subdir}.tar.gz"
    result_uri = result_uri or _result_destination(
        archive_uri, run_subdir, agent_id, uuid.uuid4().hex)
    upload = _result_upload_command(result_uri, result_archive, region)
    branch = worktree_branch(run_subdir)
    # Every role uses the Runtime's own region, including Codex's Runtime
    # Responses provider. There is no Mantle-region override.
    cli_region = region
    role = _role(agent_id)
    env, identity = _dispatch_env(role, cli_region, run_subdir, agent_id, model)
    env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    cli = _cli_invocation(agent_id, "P", model, workdir)

    # Some providers sign with SigV4 but do NOT walk the AWS credential chain the
    # way boto3 does (opencode's kept Vercel AI SDK path is one such case): on
    # a runtime such a CLI only has the container role via
    # AWS_CONTAINER_CREDENTIALS_FULL_URI / IMDS, which it leaves unresolved, so it
    # errors "SigV4 authentication requires AWS credentials". Claude Code
    # (CLAUDE_CODE_USE_BEDROCK) and Codex resolve the chain. A role that needs
    # it declares needs_static_credentials, and we materialize its temporary keys
    # into the static env vars the SDK reads, using the awscli in the image.
    # Fail-soft: if the export cannot run, the CLI still tries the chain.
    cred_prelude = ""
    if role.needs_static_credentials:
        cred_prelude = (
            'eval "$(aws configure export-credentials --format env 2>/dev/null)" '
            '2>/dev/null || true; ')
    # A role whose CLI authenticates with a VENDOR key gets nothing at all from the
    # AWS chain, so its key must be brokered HERE. This is the seam that was missing:
    # ``/app/run.sh`` fetches the key for the Lab 1 interactive session, but the
    # dispatch deliberately runs the CLI directly (run.sh cd's to $HOME and would
    # move the artifact off the run workspace), so a dispatched Kiro ran with no
    # KIRO_API_KEY and dropped into an interactive login picker.
    cred_prelude += _vault_key_prelude(role, cli_region)

    # Per-user cost attribution (Stage 3): when a per-user role is wired
    # (PERUSER_ROLE_ARN) and a signed-in user asked, run the agent's CLI under a
    # session named for that user, so its Bedrock calls are logged as the user rather
    # than the shared runtime role. A label-only identity (a GitHub login) gets none.
    peruser_prefix = _peruser_prefix(identity, cli_region)
    tar_excludes = " ".join(
        f"--exclude={shlex.quote(name)} --exclude={shlex.quote('*/' + name)}"
        for name in _TREE_EXCLUDES
    )
    steering = role.steering_file.replace("\\", "/")
    steering_source = f"$HOME/{steering}"
    steering_target = os.path.join(workdir, *steering.split("/"))
    steering_parent = os.path.dirname(steering_target)
    skill_setup = ""
    if skills_uri:
        skill_archive = f"/tmp/workshop-skills-{nonce}.tar.gz"
        skill_setup = (
            f"if aws s3 cp {shlex.quote(skills_uri)} "
            f"{shlex.quote(skill_archive)} --region {shlex.quote(cli_region)} "
            "--only-show-errors 2>/dev/null; then "
            f"tar --no-same-owner --no-same-permissions --touch -xzf "
            f"{shlex.quote(skill_archive)} -C {shlex.quote(workdir)}; "
            f"rm -f {shlex.quote(skill_archive)}; "
            "fi; "
        )

    # The command is TYPED into an interactive Runtime shell, so the prompt crosses
    # readline as keystrokes: a tab in the participant's text was completed against
    # /app filenames, CRLF doubled, and a Ctrl-C byte ran the rest as shell. base64
    # has none of those bytes, so the CLI receives the participant's words exactly.
    encoded = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    # CLI and hydration errors may end stdout or stderr without a newline.
    # Start the end marker on a new line so _slice can recognize it after merging.
    return (
        f'P="$(printf %s {encoded} | base64 -d)"; '
        f"B1={_RUN_BEGIN}-{nonce}; E1={_RUN_END}-{nonce}; "
        f'echo "$B1"; '
        f"rm -rf {shlex.quote(workdir)} {shlex.quote(seed_dir)} "
        f"{shlex.quote(source_archive)} {shlex.quote(result_archive)}; "
        f"mkdir -p {shlex.quote(seed_dir)}; "
        f"aws s3 cp {shlex.quote(archive_uri)} "
        f"{shlex.quote(source_archive)} --region {shlex.quote(cli_region)} "
        "--only-show-errors; "
        f"__hydrate_rc=$?; "
        f"if [ $__hydrate_rc -eq 0 ]; then "
        f"tar --no-same-owner --no-same-permissions --touch -xzf "
        f"{shlex.quote(source_archive)} -C {shlex.quote(seed_dir)}; "
        f"__hydrate_rc=$?; fi; "
        f"rm -f {shlex.quote(source_archive)}; "
        f"if [ $__hydrate_rc -eq 0 ]; then "
        f"git -C {shlex.quote(seed_dir)} init -q -b workshop-base && "
        f"git -C {shlex.quote(seed_dir)} config user.name "
        f"{shlex.quote('Workshop Runtime')} && "
        f"git -C {shlex.quote(seed_dir)} config user.email "
        f"{shlex.quote('workshop-runtime@example.invalid')} && "
        f"git -C {shlex.quote(seed_dir)} add -A && "
        f"git -C {shlex.quote(seed_dir)} commit -qm "
        f"{shlex.quote('Seed tracked checkout')} --allow-empty && "
        f"git -C {shlex.quote(seed_dir)} worktree add -q -b "
        f"{shlex.quote(branch)} {shlex.quote(workdir)} HEAD; "
        f"__hydrate_rc=$?; fi; "
        f"if [ $__hydrate_rc -ne 0 ]; then printf '\\n%s\\n' \"$E1\"; "
        f"rm -rf {shlex.quote(workdir)} {shlex.quote(seed_dir)}; "
        f"exit $__hydrate_rc; fi; "
        f"{skill_setup}"
        f"mkdir -p {shlex.quote(steering_parent)}; "
        f"if test -f {steering_source}; then "
        f"cp {steering_source} {shlex.quote(steering_target)}; fi; "
        f"cd {shlex.quote(workdir)}; "
        f"({peruser_prefix}{cred_prelude}{env_prefix} {cli}); "
        f"__rc=$?; "
        f"tar -C {shlex.quote(workdir)} {tar_excludes} "
        f"-czf {shlex.quote(result_archive)} .; "
        f"__pack_rc=$?; "
        f"if [ $__pack_rc -eq 0 ]; then "
        f"{upload}; __pack_rc=$?; fi; "
        f"rm -f {shlex.quote(result_archive)}; "
        f"rm -rf {shlex.quote(workdir)} {shlex.quote(seed_dir)}; "
        f"printf '\\n%s\\n' \"$E1\"; "
        f"if [ $__rc -ne 0 ]; then exit $__rc; fi; "
        f"exit $__pack_rc\n"
    )


def _interactive_dispatch_commands(agent_id: str, run_subdir: str,
                                   model: str, region: str, nonce: str,
                                   archive_uri: str,
                                   skills_uri: str | None = None,
                                   handoff_id: str | None = None) -> dict[str, str]:
    """Build the two commands used by a console-muxed interactive dispatch.

    ``launch`` hydrates the same immutable source archive and named local Git
    worktree as the headless path, then starts the role's native interactive TUI.
    ``snapshot`` runs in a separate bounded shell after the TUI is idle, packs the
    worktree, and atomically uploads the result archive. This keeps the live PTY
    human-interactive without putting Git metadata or lock-heavy worktree lifecycle
    on S3 Files.
    """
    workdir = f"/tmp/workshop-{nonce}"
    seed_dir = f"/tmp/workshop-seed-{nonce}"
    source_archive = f"/tmp/workshop-source-{nonce}.tar.gz"
    result_archive = f"/tmp/workshop-result-{nonce}.tar.gz"
    handoff_id = handoff_id or uuid.uuid4().hex
    output = _result_destination(archive_uri, run_subdir, agent_id, handoff_id)
    upload = _result_upload_command(output, result_archive, region)
    branch = worktree_branch(run_subdir)
    role = _role(agent_id)

    env, identity = _dispatch_env(role, region, run_subdir, agent_id, model,
                                  extra={"WORKSHOP_AGENT_WORKDIR": workdir})
    user_id = (identity.user_id if identity is not None and not identity.is_anonymous()
               else "unknown")
    env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())

    # Fetch a vendor key under the Runtime role BEFORE the optional per-user role
    # is assumed. run.sh then sees KIRO_API_KEY already in memory and does not need
    # Token Vault permission on the attribution role.
    credential_prelude = _vault_key_prelude(role, region)
    peruser_prefix = _peruser_prefix(identity, region)

    steering = role.steering_file.replace("\\", "/")
    steering_source = f"$HOME/{steering}"
    steering_target = os.path.join(workdir, *steering.split("/"))
    steering_parent = os.path.dirname(steering_target)
    skill_setup = ""
    if skills_uri:
        skill_archive = f"/tmp/workshop-skills-{nonce}.tar.gz"
        skill_setup = (
            f"if aws s3 cp {shlex.quote(skills_uri)} "
            f"{shlex.quote(skill_archive)} --region {shlex.quote(region)} "
            "--only-show-errors 2>/dev/null; then "
            f"tar --no-same-owner --no-same-permissions --touch -xzf "
            f"{shlex.quote(skill_archive)} -C {shlex.quote(workdir)}; "
            f"rm -f {shlex.quote(skill_archive)}; fi; "
        )

    launch = (
        f"rm -rf {shlex.quote(workdir)} {shlex.quote(seed_dir)} "
        f"{shlex.quote(source_archive)}; "
        f"mkdir -p {shlex.quote(seed_dir)}; "
        f"aws s3 cp {shlex.quote(archive_uri)} {shlex.quote(source_archive)} "
        f"--region {shlex.quote(region)} --only-show-errors; "
        f"__hydrate_rc=$?; "
        f"if [ $__hydrate_rc -eq 0 ]; then tar --no-same-owner "
        f"--no-same-permissions --touch -xzf {shlex.quote(source_archive)} "
        f"-C {shlex.quote(seed_dir)}; __hydrate_rc=$?; fi; "
        f"rm -f {shlex.quote(source_archive)}; "
        f"if [ $__hydrate_rc -eq 0 ]; then "
        f"git -C {shlex.quote(seed_dir)} init -q -b workshop-base && "
        f"git -C {shlex.quote(seed_dir)} config user.name "
        f"{shlex.quote('Workshop Runtime')} && "
        f"git -C {shlex.quote(seed_dir)} config user.email "
        f"{shlex.quote('workshop-runtime@example.invalid')} && "
        f"git -C {shlex.quote(seed_dir)} add -A && "
        f"git -C {shlex.quote(seed_dir)} commit -qm "
        f"{shlex.quote('Seed tracked checkout')} --allow-empty && "
        f"git -C {shlex.quote(seed_dir)} worktree add -q -b "
        f"{shlex.quote(branch)} {shlex.quote(workdir)} HEAD; "
        f"__hydrate_rc=$?; fi; "
        f"if [ $__hydrate_rc -ne 0 ]; then echo "
        f"{shlex.quote('[orchestrator] failed to hydrate the isolated worktree')} "
        f">&2; exit $__hydrate_rc; fi; "
        f"{skill_setup}"
        f"mkdir -p {shlex.quote(steering_parent)}; "
        f"if test -f {steering_source}; then cp {steering_source} "
        f"{shlex.quote(steering_target)}; fi; "
        f"cd {shlex.quote(workdir)}; "
        f"{credential_prelude}{peruser_prefix}"
        f"{env_prefix} /app/run.sh --model {shlex.quote(model)}"
    )

    tar_excludes = " ".join(
        f"--exclude={shlex.quote(name)} --exclude={shlex.quote('*/' + name)}"
        for name in _TREE_EXCLUDES)
    snapshot = (
        f"B1={_RUN_BEGIN}-{nonce}; E1={_RUN_END}-{nonce}; echo \"$B1\"; "
        f"test -d {shlex.quote(workdir)}; __pack_rc=$?; "
        f"if [ $__pack_rc -eq 0 ]; then tar -C {shlex.quote(workdir)} "
        f"{tar_excludes} -czf {shlex.quote(result_archive)} .; "
        f"__pack_rc=$?; fi; "
        f"if [ $__pack_rc -eq 0 ]; then {upload}; "
        f"__pack_rc=$?; fi; rm -f {shlex.quote(result_archive)}; "
        f"echo \"$E1\"; exit $__pack_rc\n"
    )
    return {"launch": launch + "\n", "snapshot": snapshot,
            "workdir": workdir, "user_id": user_id, "nonce": nonce,
            "handoff_id": handoff_id}


# Opening a shell starts the session's microVM when it is new, and the SDK gives the
# WebSocket handshake websockets' default 10 s. A cold session can take longer (October
# 13: the first dispatch after a Runtime update failed `TimeoutError: timed out during
# opening handshake`, and the whole team build stopped with ROLE_EXECUTION_ERROR while
# the same Runtime answered in 4 s minutes later). Nothing has been typed into a shell
# that never opened, so a bounded retry on the SAME session and shell IDs is safe: it
# reaches the microVM the first attempt started. Any other error is raised at once.
#
# 409 is the service asking for exactly that retry: on November 27 a V2 team build's
# checker failed at once on "HTTP 409 Conflict - Session operation in progress, please
# retry" while its session was still busy, and the build lost its checker. The backoff
# (2, 4, 6, 8 s) stays inside the caller's deadline.
CONNECT_ATTEMPTS = 5
_RETRY_STATUS = {409, 429, 500, 502, 503, 504}


def _transient_connect_error(exc: BaseException) -> bool:
    # Python 3.10 keeps asyncio.TimeoutError distinct from the built-in TimeoutError,
    # and websockets raises the asyncio one when the opening handshake times out; the
    # workshop host runs 3.10 (October 19: a dispatch failed on it, not retried). On
    # 3.11+ the two names are one class. Read it at call time, not at import.
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) in _RETRY_STATUS


@contextlib.asynccontextmanager
async def _open_shell(client: Any, runtime_arn: str, session_id: str, shell_id: str,
                      deadline: float, sleep: Callable[[float], Any] = asyncio.sleep,
                      *, new_shell_on_retry: bool = True,
                      connected: Callable[[str], None] | None = None):
    """Open one shell, retrying a connect that never opened on the SAME session.

    A retry of the FIRST connect uses a NEW shell ID. November 18, team 8, in
    every canary round: a cold microVM took longer than the client's 10-second
    handshake limit, the abandoned upgrade still reached the microVM after the
    retry, and two connections on one shell ID kicked each other ("Kicked by new
    connection") until the engine's connection closed. Nothing was typed into the
    abandoned shell, so a fresh ID is safe and cannot collide with it. A RECONNECT
    to a shell that already holds a command keeps its ID (``new_shell_on_retry=
    False``): that PTY is the one to resume. ``connected`` receives the ID in use.
    """
    attempt = 0
    while True:
        attempt += 1
        session = client.open_shell(runtime_arn=runtime_arn, session_id=session_id,
                                    shell_id=shell_id)
        try:
            shell = await session.__aenter__()
        except Exception as exc:  # noqa: BLE001 (re-raised unless it is transient)
            wait = 2.0 * attempt
            if (attempt >= CONNECT_ATTEMPTS or not _transient_connect_error(exc)
                    or time.monotonic() + wait >= deadline):
                raise
            await sleep(wait)
            if new_shell_on_retry:
                shell_id = str(uuid.uuid4())
            continue
        if connected:
            connected(shell_id)
        try:
            yield shell
        finally:
            await session.__aexit__(None, None, None)
        return


async def _drive_shell(runtime_arn: str, command: str, region: str,
                       on_line: Callable[[str], None] | None,
                       timeout_s: float, session_id: str) -> dict[str, Any]:
    """Distinguish failure before delivery from unknown remote completion."""
    execution: dict[str, bool] = {}
    try:
        return await _drive_shell_connected(
            runtime_arn, command, region, on_line, timeout_s, session_id, execution)
    except BaseException as exc:
        if execution.get("attempted") and not execution.get("exited"):
            raise RemoteExecutionUnsettled(runtime_arn, session_id, str(exc)) from exc
        raise


# A connection that closes before the command's STATUS frame is not the end of the
# command: the PTY lives on in the microVM. November 18, team 8, every canary round:
# the Runtime logged "Kicked by new connection" 0.4 s after the shell started, the
# engine's connection closed with no exit code, and the engine stopped the build as
# REMOTE_EXECUTION_UNSETTLED, while the SAME PTY reconnected and the backend's command
# finished with exit 0 36 s later. The SDK's documented recovery is to reopen the same
# session and shell IDs; a resumed PTY replays its buffered output. A reconnect never
# types the command again, and one that lands on a NEW PTY proves nothing, so it ends
# exactly as before: completion unknown.
SHELL_RECONNECTS = 2


async def _drive_shell_connected(runtime_arn: str, command: str, region: str,
                                 on_line: Callable[[str], None] | None,
                                 timeout_s: float, session_id: str,
                                 execution: dict[str, bool]) -> dict[str, Any]:
    """Run in a PTY and capture the command's actual exit code."""
    client = _client(region)
    shell_id = str(uuid.uuid4())
    out: list[str] = []
    exit_code: int | None = None
    deadline = time.monotonic() + timeout_s
    reconnects = 0
    pending = [""]   # the half line a frame boundary cut in two

    status_seen = False
    live = [shell_id]   # the shell ID that holds the command once it is typed

    def _connected(used: str) -> None:
        live[0] = used

    while True:
        async with _open_shell(client, runtime_arn, session_id, live[0], deadline,
                               new_shell_on_retry=not execution.get("attempted"),
                               connected=_connected) as shell:
            reader = shell
            if not execution.get("attempted"):
                # Type only once the shell has started: see _await_shell_ready.
                reader = await _await_shell_ready(shell, deadline)
                # A failed send can be ambiguous: bytes may have reached the Runtime.
                execution["attempted"] = True
                for piece in frames(typeable(command)):
                    await asyncio.wait_for(shell.send(piece),
                                           timeout=max(1.0, deadline - time.monotonic()))
            elif getattr(shell, "reconnected", False) is not True:
                # A new PTY, not the one that ran the command: its result is unknown.
                break
            status_seen, exit_code = await _read_until_status(
                reader, out, pending, on_line, deadline, timeout_s)
            # SDK versions can consume the termination frame and expose its result
            # on the shell. CLOSE alone means eviction/disconnection, never success.
            if exit_code is None and type(getattr(shell, "exit_code", None)) is int:
                exit_code = shell.exit_code
        execution["exited"] = type(exit_code) is int
        # Reconnect only when the CONNECTION ended first. A STATUS frame, even one
        # whose code cannot be read, means the command ended; nothing is left to read.
        if status_seen or exit_code is not None or reconnects >= SHELL_RECONNECTS \
                or time.monotonic() >= deadline:
            break
        reconnects += 1
        if on_line:
            on_line("[runtime shell connection closed before the command finished; "
                    "reconnecting to the same shell]")
    # A shell can end without a trailing newline; flush what it left rather than
    # dropping the last thing the role said.
    if on_line and pending[0]:
        on_line(_clean(pending[0]))
    if exit_code is None:
        raise RoleExecutionError(
            "ROLE_EXECUTION_ERROR: runtime shell closed without a command exit code; "
            "execution success is unknown")
    return {"raw": "".join(out), "exit": exit_code,
            "session_id": session_id}


# Seconds to wait for a new shell's first output before typing into it anyway.
SHELL_READY_WAIT_S = 60.0


class _Replayed:
    """A shell whose frame stream starts with frames already read from it, then the
    read still in flight (never cancelled: a cancelled read can lose its data)."""

    def __init__(self, shell: Any, iterator: Any, frames: list[Any], pending: Any = None):
        self._shell, self._it, self._frames, self._pending = shell, iterator, frames, pending

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._frames:
            return self._frames.pop(0)
        if self._pending is not None:
            task, self._pending = self._pending, None
            return await task
        return await self._it.__anext__()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._shell, name)


async def _await_shell_ready(shell: Any, deadline: float,
                             wait_s: float | None = None) -> Any:
    """Wait for the shell's first output (its prompt) before the command is typed.

    November 27, platform V2: a team build's Codex dispatch opened a shell, typed
    its command at once, and then waited 30 minutes. The session held only an idle
    login shell: no Codex process and no work directory. A freshly restored V2
    microVM can take seconds to spawn its PTY ("PTY spawn failed: ... timed out
    after 5s" in the same build), and keystrokes sent before then never reached
    the shell. Frames read here are replayed to the reader, and a read still in
    flight when the wait ends is handed over, not cancelled, so none is lost.
    With no output within the wait (60 s, at most a tenth of the time left), the
    command is typed anyway, as before.
    """
    from bedrock_agentcore.runtime.shell import ShellChannel  # noqa: PLC0415
    it = shell.__aiter__()
    seen: list[Any] = []
    wait = SHELL_READY_WAIT_S if wait_s is None else wait_s
    now = time.monotonic()
    # Never spend more than a tenth of what is left: the command still needs it.
    until = min(deadline, now + min(wait, max(0.0, deadline - now) * 0.1))
    pending = None
    while True:
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        pending = asyncio.ensure_future(it.__anext__())
        done, _ = await asyncio.wait({pending}, timeout=remaining)
        if not done:
            break                      # still in flight: the reader awaits it
        task, pending = pending, None
        try:
            frame = task.result()
        except StopAsyncIteration:
            break
        seen.append(frame)
        if getattr(frame, "channel", None) in (
                ShellChannel.STDOUT, ShellChannel.STDERR, ShellChannel.STATUS,
                ShellChannel.CLOSE):
            break
    return _Replayed(shell, it, seen, pending)


async def _read_until_status(shell: Any, out: list[str], pending: list[str],
                             on_line: Callable[[str], None] | None,
                             deadline: float, timeout_s: float) -> tuple[bool, int | None]:
    """Read one connection's frames until the command's STATUS, or the connection ends.

    Returns (whether a STATUS frame arrived, the exit code it carried, if readable).

    asyncio.wait_for on EACH frame, not a check inside the loop body. The deadline
    used to be tested only after a frame arrived, so a shell that connected and then
    went silent blocked forever: `async for` simply never yielded, the check never
    ran, and the timeout was unreachable. Observed live twice on one box (a 600s
    dispatch sat 9m02s, a 180s probe 4m32s, both with zero output) until killed by
    hand. A run that hangs reports no verdict at all, which is worse than any red
    gate, so the wall clock -- not the peer -- has to decide when to give up.
    """
    from bedrock_agentcore.runtime.shell import ShellChannel  # noqa: PLC0415
    frames = shell.__aiter__()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: runtime dispatch exceeded {timeout_s:.0f}s")
        try:
            frame = await asyncio.wait_for(frames.__anext__(), timeout=remaining)
        except asyncio.TimeoutError as exc:
            # Silence past the deadline is the SAME failure as an overlong run,
            # and it must be reported, never waited out.
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: runtime dispatch exceeded "
                f"{timeout_s:.0f}s with no further output from the shell "
                f"(the session stopped sending frames)") from exc
        except StopAsyncIteration:
            return False, None
        ch = frame.channel
        if ch == ShellChannel.STDOUT:
            text = frame.text
            out.append(text)
            if on_line:
                # A frame boundary falls wherever the network put it, so the last
                # piece of a frame is usually HALF A LINE. Emitting it as a line
                # made one sentence arrive as a dozen one-word "lines", which is
                # what a live watcher then showed. Hold the tail until the next
                # frame completes it; `out` (and therefore `raw`) is untouched.
                #
                # Normalize CR the way _slice does, and for the same reason: the PTY
                # emits CRLF, and a TUI redraws a line with a bare CR. Splitting on
                # LF alone glues those redraws into one line -- observed live as
                # words losing their first letter, because the joined text then
                # looked like an escape sequence to the display filter.
                pending[0] += text.replace("\r\n", "\n").replace("\r", "\n")
                if "\n" in pending[0]:
                    *complete, pending[0] = pending[0].split("\n")
                    for line in complete:
                        # Clean PER LINE, the way the local-dev path already does.
                        # Buffering is what makes this possible AND necessary: a
                        # sequence split across two frames is whole here, and a bare
                        # ESC that reaches a display makes the terminal eat the
                        # characters after it (observed live: " - Completed" rendered
                        # as "ompleted").
                        on_line(_clean(line))
        elif ch == ShellChannel.STDERR:
            out.append(frame.text)
        elif ch == ShellChannel.STATUS:
            return True, _exit_from_status(frame)
        elif ch == ShellChannel.CLOSE:
            return False, None


def _exit_from_status(frame: Any) -> int | None:
    """Read the Runtime shell's metav1.Status, never inventing a zero exit."""
    for attr in ("exit_code", "exitCode"):
        v = getattr(frame, attr, None)
        if type(v) is int:
            return v
    try:
        payload = frame.payload
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8", "replace")
        if isinstance(payload, str) and payload.strip():
            data = json.loads(payload)
            # The wire protocol uses Kubernetes Status: non-zero exits live in
            # details.causes, not a top-level integer. A live Python import
            # failure was reported as success because that shape fell through.
            if data.get("metadata", {}).get("shellId"):
                return None  # connection confirmation, not process completion
            if data.get("status") == "Success":
                return 0
            for cause in data.get("details", {}).get("causes", []):
                if cause.get("reason") == "ExitCode":
                    return int(cause["message"])
            for k in ("exitCode", "exit_code", "status"):
                if type(data.get(k)) is int:
                    return data[k]
    except Exception:  # noqa: BLE001 (status parsing is best-effort)
        pass
    return None


def _slice(raw: str, begin: str, end: str) -> str:
    """Text strictly between the ``begin`` and ``end`` sentinels.

    The command echo prints the sentinel values mid-line (inside the assignment
    and the ``echo`` arguments); the EXECUTED ``echo`` prints each sentinel alone
    on its own line. So we match a sentinel only when it stands as its own line
    (optionally CR-terminated); that uniquely selects the real output and never
    the echo. Lines are split on CR or LF (the PTY emits CRLF)."""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    bi = ei = -1
    for i, ln in enumerate(lines):
        s = _clean(ln).strip()
        if s == begin and bi == -1:
            bi = i
        elif s == end and bi != -1:
            ei = i
            break
    if bi == -1 or ei == -1:
        return ""
    return "\n".join(_clean(ln) for ln in lines[bi + 1:ei]).strip("\n")


def _run_in_local_dev(dev_url: str, agent_id: str, prompt: str, run_subdir: str,
                      artifact_rel: str | None, model: str,
                      on_line: Callable[[str], None] | None,
                      timeout_s: float) -> dict[str, Any]:
    """TESTING dispatch: POST the prompt to a local ``agentcore dev`` endpoint's
    ``/invocations`` and read the artifact from the shared local workspace.

    ``agentcore dev`` serves the role's agent over HTTP on localhost against the
    same ``/mnt/s3files`` the deployed runtime would use, so the contract matches
    the shell path: drive the agent, then read the artifact file it wrote. Same
    fail-loud rules: a transport error or a missing/empty artifact raises.
    """
    import os
    import urllib.error
    import urllib.request

    url = dev_url.rstrip("/")
    if not url.endswith("/invocations"):
        url = url + "/invocations"
    body = json.dumps({"prompt": prompt, "model": model,
                       "run_subdir": run_subdir, "agent_id": agent_id}).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    transcript_parts: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            for raw in resp:  # the dev server streams SSE-ish lines; relay them
                # Clean PER LINE, not once at the end: `on_line` is what the engine
                # collects into the `tail:` of a role-failure message, so cleaning the
                # assembled transcript afterwards leaves the caller's copy raw. A real
                # opencode failure arrived wrapped in colour codes, and the diagnosis
                # ("AWS SigV4 requires credentials") was present but unreadable, with
                # truncation landing mid-escape-sequence.
                line = _clean(raw.decode("utf-8", "replace"))
                transcript_parts.append(line)
                if on_line:
                    on_line(line.rstrip("\n"))
    except (urllib.error.URLError, OSError) as exc:
        raise RoleExecutionError(
            f"ROLE_EXECUTION_ERROR: {agent_id} local dev dispatch to {url} "
            f"failed: {exc}") from exc
    transcript = "".join(transcript_parts)  # already cleaned per line above
    dev_exit = _dev_exit_code(transcript)

    # Read the artifact the dev server wrote to the shared local workspace. The
    # mount root is wirable (WORKSHOP_S3FILES_DIR; defaults to /mnt/s3files), and
    # the workdir also resolves off WORKSHOP_REPO_ROOT, mirroring the bundle.
    mnt = os.environ.get("WORKSHOP_S3FILES_DIR", "/mnt/s3files")
    repo_root = os.environ.get("WORKSHOP_REPO_ROOT", os.getcwd())

    # Defense-in-depth: only read a candidate that resolves INSIDE its base dir.
    # run_subdir is a server run id or governance-probe/<role> (role gated by the
    # resolve() allowlist) and artifact_rel is a fixed literal, so no traversal
    # string reaches here today; this keeps the read-back contained even if a
    # future caller feeds run_subdir a less-trusted value (py/path-injection).
    def _contained(base: str, *parts: str) -> str | None:
        full = os.path.realpath(os.path.join(base, *parts))
        base_real = os.path.realpath(base)
        return full if (full == base_real
                        or full.startswith(base_real + os.sep)) else None

    if not artifact_rel:
        # Builder dispatch: no named file to wait for; the caller reads the tree.
        return {"exit": dev_exit, "transcript": transcript, "artifact": "",
                "session_id": "local-dev"}
    candidates = [c for c in (
        _contained(mnt, run_subdir, artifact_rel),
        _contained(repo_root, ".runs", run_subdir, artifact_rel),
        _contained(repo_root, run_subdir, artifact_rel),
    ) if c]
    artifact = ""
    for _ in range(6):
        for path in candidates:
            try:
                with open(path, encoding="utf-8") as f:
                    artifact = f.read()
                if artifact:
                    break
            except OSError:
                continue
        if artifact:
            break
        time.sleep(2.0)
    if not artifact:
        raise RoleExecutionError(
            f"ROLE_EXECUTION_ERROR: {agent_id} local dev run finished but "
            f"{artifact_rel} is missing/empty under {run_subdir}; "
            f"transcript tail:\n{transcript[-600:]}")
    return {"exit": dev_exit, "transcript": transcript, "artifact": artifact,
            "session_id": "local-dev"}


# The trailer local_dev_runtime.py prints as its last line. Prefixed so it cannot be
# confused with the agent's own output.
_DEV_EXIT_MARKER = "__DEV_RUNTIME_EXIT__"


def _dev_exit_code(transcript: str) -> int:
    """The role CLI's REAL exit code from the local dev seam's transcript.

    This path used to return 0 unconditionally, which quietly disabled the engine's
    exit-code guard for the whole local seam. A live run had opencode fail on missing
    SigV4 credentials (exit 1, nothing written) and the engine still marked the role
    ``done`` with a file count borrowed from its teammates, because every role shares
    one workspace and the only remaining check was "the tree is not empty".

    An ABSENT marker returns 0 on purpose: it means the dev server predates the
    trailer, and inventing a failure for an old server would be worse than the status
    quo. A present marker is authoritative.
    """
    for line in reversed((transcript or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith(_DEV_EXIT_MARKER):
            try:
                return int(stripped[len(_DEV_EXIT_MARKER):].strip())
            except ValueError:
                return 0
    return 0


def _dispatch_once(runtime_arn: str, agent_id: str, prompt: str, run_subdir: str,
                   artifact_rel: str | None, model: str, region: str,
                   on_line: Callable[[str], None] | None,
                   timeout_s: float) -> dict[str, Any]:
    """One shell dispatch of the role's CLI; returns ``{exit, transcript, raw}``.
    The artifact read-back is done by the caller after a successful exit."""
    nonce = uuid.uuid4().hex[:12]
    import runtime_stage  # noqa: PLC0415
    archive_uri = runtime_stage.archive_uri(run_subdir, region)
    handoff_id = uuid.uuid4().hex
    output = _result_destination(archive_uri, run_subdir, agent_id, handoff_id)
    run_id = run_subdir.replace("\\", "/").split("/", 1)[0]
    skills_uri = runtime_stage.skills_archive_uri(run_id, agent_id, region)
    # runtimeSessionId must be >= 33 chars (AgentCore command-shell constraint);
    # a uuid4 hex is 32, so prefix it to clear the floor deterministically.
    session_id = "rex-" + uuid.uuid4().hex + uuid.uuid4().hex[:4]
    command = _build_command(
        agent_id, prompt, run_subdir, artifact_rel, model, region, nonce,
        archive_uri=archive_uri, skills_uri=skills_uri, result_uri=output)
    # asyncio.run needs no running loop; the engine calls this from a worker
    # thread that has none, so run directly.
    result = asyncio.run(_drive_shell(runtime_arn, command, region, on_line,
                                      timeout_s, session_id))
    transcript = _slice(result["raw"], f"{_RUN_BEGIN}-{nonce}", f"{_RUN_END}-{nonce}")
    receipt = {}
    if result["exit"] == 0:
        receipt = _accept_result(run_subdir, agent_id, handoff_id, region)
    return {"exit": result["exit"], "transcript": transcript,
            "session_id": result["session_id"], "archive_receipt": receipt}


# A bash prompt at the END of an interactive transcript means the role's TUI is no
# longer running: the launcher's shell got the terminal back. Matched on the shape the
# agent images print (`user@host:cwd$ `), anchored to the last non-empty line so a `$`
# inside the TUI's own output cannot trigger it.
_SHELL_PROMPT_RE = re.compile(r"^\S+@\S+:\S*\$\s*$")


def _tui_exited_to_shell(transcript: str) -> bool:
    lines = [ln.strip() for ln in transcript.splitlines() if ln.strip()]
    # The orchestrator's own banner is appended AFTER the shell prompt appears, so
    # skip trailing banner lines before looking for the prompt.
    while lines and lines[-1].startswith("[orchestrator]"):
        lines.pop()
    return bool(lines) and _SHELL_PROMPT_RE.match(lines[-1]) is not None


def _live_session_for(agent_id: str, runtime_arn: str, launch_command: str,
                      run_subdir: str, user_id: str) -> Any | None:
    """Open a console-registered PTY when this process hosts the Agents UI.

    The deployed coordinator package has no ``interactive-api`` module and falls
    through to the existing bounded headless path. The box-hosted console has it,
    so Chat dispatches appear automatically as live, writable Agents tabs.
    """
    try:
        import runtime_shell  # noqa: PLC0415 (console-only optional surface)
    except Exception:
        return None
    try:
        session = runtime_shell.ensure_dispatch_session(
            agent_id, instance_arn=runtime_arn,
            launch_command=launch_command, run_subdir=run_subdir,
            user_id=user_id)
    except Exception:
        return None
    if session is None or session.runtime_arn != runtime_arn:
        return None
    return session


def _run_in_muxed_pty(session: Any, runtime_arn: str, agent_id: str,
                      prompt: str, run_subdir: str, artifact_rel: str | None,
                      region: str, snapshot_command: str, nonce: str,
                      on_line: Callable[[str], None] | None,
                      timeout_s: float, handoff_id: str) -> dict[str, Any]:
    """Drive one native TUI turn, then seal and upload its isolated worktree."""
    session.busy = True
    transcript = ""
    turn_attempted, turn_settled = False, False
    try:
        if not session.wait_ready(timeout_s=min(120.0, timeout_s)):
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id} interactive dispatch session "
                f"{session.session_id} never connected and painted its TUI")
        start = len(session.buffer)
        session.emit_banner(
            f"run {run_subdir}: {prompt[:120]}"
            + ("..." if len(prompt) > 120 else ""))
        turn_attempted = True
        session.send_turn(prompt)
        quiet_s = float(os.environ.get("WORKSHOP_TURN_QUIET_S", "20"))
        if not session.wait_turn_idle(quiet_s=quiet_s, timeout_s=timeout_s):
            transcript = _clean(session.buffer[start:])
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id} interactive turn exceeded "
                f"{timeout_s:.0f}s; transcript tail:\n{transcript[-600:]}")
        if not session.alive:
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id} interactive terminal closed "
                "before its worktree snapshot upload finished")
        transcript = _clean(session.buffer[start:])
        if on_line:
            # Bracket the transcript with the same sentinels the headless path prints,
            # so the engine's watchable-window logic treats an interactive turn the
            # same way. Without them a console-dispatched role stayed invisible to the
            # watcher: the window never opened.
            on_line(f"{_RUN_BEGIN}-{nonce}")
            for line in transcript.splitlines():
                on_line(line)
            on_line(f"{_RUN_END}-{nonce}")
        if _tui_exited_to_shell(transcript):
            turn_settled = True  # the CLI exited; this is a known failed turn
            # The TUI is gone and a shell prompt is what went quiet. Whatever put it
            # there (a first-run dialog answered by the pasted prompt, a crash, a
            # CLI that refused to start) is the launcher's or the platform's failure,
            # not the request's, and it must be reported as such: the empty snapshot
            # that follows would otherwise be read as "the role finished but changed
            # nothing", which blames an agent that never got its turn. Observed
            # live: Claude Code's workspace-trust dialog took the prompt's Enter as
            # "No, exit".
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id}'s interactive TUI exited to a "
                "shell prompt before the turn ran; this is a launcher or platform "
                f"failure, not the request. Transcript tail:\n{transcript[-900:]}")
        turn_settled = True

        # The snapshot MUST run in the PTY's OWN session. A runtimeSessionId is a
        # microVM: a fresh session id gets a fresh /tmp, so a snapshot opened under its
        # own id packed a worktree that only ever existed somewhere else. Measured on a
        # live runtime: a marker created in session A is visible from a SECOND SHELL of
        # session A and absent from session B. A different shell_id within the session
        # is what keeps this legal (the SDK forbids two clients on one shell_id), and
        # _drive_shell already generates a fresh one per call.
        result = asyncio.run(_drive_shell(
            runtime_arn, snapshot_command, region, None,
            min(240.0, timeout_s), session.session_id))
        snapshot_transcript = _slice(
            result["raw"], f"{_RUN_BEGIN}-{nonce}", f"{_RUN_END}-{nonce}")
        if result["exit"] != 0:
            raise RoleExecutionError(
                f"ARTIFACT_TRANSFER_ERROR: {agent_id} finished its interactive "
                f"turn but the isolated worktree snapshot failed (exit "
                f"{result['exit']}):\n{snapshot_transcript[-600:]}")
        receipt = _accept_result(run_subdir, agent_id, handoff_id, region)
        session.busy = False
        session.emit_banner(
            "result snapshot verified and sealed; this PTY remains interactive")
    except BaseException as exc:
        session.busy = False
        if turn_attempted and not turn_settled:
            raise RemoteExecutionUnsettled(
                runtime_arn, session.session_id, str(exc)) from exc
        raise

    artifact = ""
    if artifact_rel:
        artifact = _read_artifact_from_runtime(
            runtime_arn, run_subdir, artifact_rel, region)
        if not artifact:
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id} interactive turn completed but "
                f"{artifact_rel} is missing/empty in its uploaded snapshot; "
                f"transcript tail:\n{transcript[-600:]}")
    return {"exit": 0, "transcript": transcript, "artifact": artifact,
            "session_id": session.session_id, "live_session": True,
            "archive_receipt": receipt}


def _read_artifact_from_runtime(runtime_arn: str, run_subdir: str,
                                artifact_rel: str | None, region: str) -> str:
    """Read a named file from the worktree's atomically uploaded result archive."""
    if not artifact_rel:
        return ""
    tree = read_tree_from_runtime(runtime_arn, run_subdir, ".", region)
    data = tree.get(artifact_rel.replace("\\", "/"))
    return data.decode("utf-8", errors="replace") if data is not None else ""


def list_tree_in_runtime(runtime_arn: str, run_subdir: str,
                         region: str | None = None) -> str:
    """List the worktree result archive without opening a Runtime shell."""
    try:
        import runtime_stage  # noqa: PLC0415
        return runtime_stage.list_archive(
            run_subdir, region_for(runtime_arn, region))
    except Exception:  # noqa: BLE001 (a probe that cannot run proves nothing)
        return ""


def read_tree_from_runtime(runtime_arn: str, run_subdir: str, tree_rel: str,
                           region: str | None = None) -> dict[str, bytes]:
    """Read source bytes uploaded from the Runtime-local role worktree."""
    import runtime_stage  # noqa: PLC0415
    tree = runtime_stage.read_archive(
        run_subdir, region_for(runtime_arn, region))
    normalized = (tree_rel or ".").replace("\\", "/").strip("/")
    if normalized in ("", "."):
        return tree
    prefix = normalized + "/"
    return {
        path[len(prefix):]: data
        for path, data in tree.items()
        if path.startswith(prefix)
    }


def clone_runtime_tree(runtime_arn: str, source_subdir: str, dest_subdir: str,
                       region: str | None = None) -> None:
    """Clone a worktree seed with one S3 server-side object copy."""
    for label, value in (("source", source_subdir), ("destination", dest_subdir)):
        if (not value or os.path.isabs(value)
                or ".." in value.replace("\\", "/").split("/")):
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: unsafe {label} Runtime subdirectory")
    try:
        import runtime_stage  # noqa: PLC0415
        runtime_stage.clone_archive(
            source_subdir, dest_subdir, region_for(runtime_arn, region))
    except Exception as exc:
        raise RoleExecutionError(
            "ROLE_EXECUTION_ERROR: the coordinator could not clone the tracked "
            f"checkout archive into {dest_subdir}: {exc}") from exc


def run_in_runtime(runtime_arn: str, agent_id: str, prompt: str, run_subdir: str,
                   artifact_rel: str | None, model: str, region: str | None = None,
                   on_line: Callable[[str], None] | None = None,
                   timeout_s: float = 600.0) -> dict[str, Any]:
    """Run ``agent_id``'s CLI inside its deployed runtime and read the artifact
    it wrote. Returns ``{exit, transcript, artifact, session_id}``.

    When the box-hosted console is serving this process, the role gets a fresh
    registered interactive PTY: the Agents tab and orchestrator share the native
    TUI and both may send input. The PTY still hydrates one immutable source
    archive into a Runtime-local named worktree; when the turn goes idle, a
    separate bounded shell uploads the result archive without closing the TUI.
    A deployed coordinator has no console registry and uses the existing bounded
    headless path.

    Raises ``RoleExecutionError`` on a nonzero exit or a missing/empty artifact:
    the same fail-loud contract the engine's ``_read_artifact`` enforced locally.

    SAME-PROVIDER RESILIENCE (legacy, now dormant): an OpenAI-on-Bedrock model
    could be de-registered or have a transient outage, surfaced as a nonzero exit
    with a model-down signature. ``llm.openai_sibling`` returns a healthy sibling
    ONLY for an ``openai.*`` model id, so this retry fires only for that provider.
    The served Codex frontend uses a ``global.openai.*`` Runtime inference profile,
    so ``openai_sibling`` returns None. Its errors remain failures; it must not
    silently switch to the legacy Mantle model family.

    TESTING SEAM: when ``runtime_arn`` is a local dev URI (``http(s)://…``, what
    ``agentcore dev`` serves), dispatch over HTTP to its ``/invocations`` instead
    of the command shell, so the orchestrator can be exercised end to end against
    a locally-running role WITHOUT a deployed runtime. This is the ONLY non-shell
    producer and it is gated strictly on the URI shape (never reachable for a real
    ARN), so it cannot become a silent local fallback.
    """
    if runtime_arn.startswith("http://") or runtime_arn.startswith("https://"):
        return _run_in_local_dev(runtime_arn, agent_id, prompt, run_subdir,
                                 artifact_rel, model, on_line, timeout_s)

    region = region_for(runtime_arn, region)

    # Console Chat path: auto-register a run-local interactive PTY so the native
    # The role's native UI appears on Agents without a manual + click.
    # Importing runtime_shell is intentionally optional; the deployed coordinator
    # package does not contain it and falls through to headless execution below.
    try:
        import runtime_stage  # noqa: PLC0415
        nonce = uuid.uuid4().hex[:12]
        archive_uri = runtime_stage.archive_uri(run_subdir, region)
        run_id = run_subdir.replace("\\", "/").split("/", 1)[0]
        skills_uri = runtime_stage.skills_archive_uri(run_id, agent_id, region)
        interactive = _interactive_dispatch_commands(
            agent_id, run_subdir, model, region, nonce, archive_uri, skills_uri)
        live = _live_session_for(
            agent_id, runtime_arn, interactive["launch"], run_subdir,
            interactive["user_id"])
    except Exception:
        live = None
        interactive = None
    if live is not None and interactive is not None:
        result = _run_in_muxed_pty(
            live, runtime_arn, agent_id, prompt, run_subdir, artifact_rel,
            region, interactive["snapshot"], interactive["nonce"], on_line,
            timeout_s, interactive["handoff_id"])
        if model_quota_exhausted(result["transcript"]):
            raise ModelQuotaError(
                f"MODEL_QUOTA_EXHAUSTED: {agent_id} could not start because the "
                f"account's daily token allowance for {model} is exhausted; "
                f"transcript tail:\n{result['transcript'][-600:]}")
        return result

    # The AgentCore client AND the dispatched command must use the RUNTIME's own
    # region (region_for: parsed from the ARN), never a caller default. Otherwise
    # open_shell raises a region mismatch on any runtime not in the default region
    # and the container never runs.
    import llm  # noqa: PLC0415 (lazy; only the dispatch path needs alias/fallback)

    run = _dispatch_once(runtime_arn, agent_id, prompt, run_subdir, artifact_rel,
                         model, region, on_line, timeout_s)
    transcript = run["transcript"]
    session_id = run["session_id"]
    # Claude Code currently exits 0 for this API rejection. Treat the transcript as
    # authoritative for the one known false-zero case, before an empty checkout is
    # mislabeled as work the builder chose not to do.
    if model_quota_exhausted(transcript):
        raise ModelQuotaError(
            f"MODEL_QUOTA_EXHAUSTED: {agent_id} could not start because the "
            f"account's daily token allowance for {model} is exhausted; "
            f"transcript tail:\n{transcript[-600:]}")
    if run["exit"] != 0:
        # Pinned Claude Code's text formatter ends a capped turn with this exact
        # line and a nonzero exit. Match the full CLI-only terminal line, before
        # display truncation, rather than quoted prose or an elapsed-time guess.
        # Read the CLI from the registry so the kept Claude checker works too.
        if (type(run["exit"]) is int
                and _role(agent_id).cli.split(maxsplit=1)[0] == "claude"):
            limit = _CLAUDE_TURN_LIMIT_RE.fullmatch(
                _clean(transcript).rstrip().rsplit("\n", 1)[-1])
            if limit:
                raise RoleTurnLimitError(
                    agent_id, int(limit.group(1)), run["exit"], transcript)
        sibling = llm.openai_sibling(model)
        if sibling and llm.cli_model_is_down(transcript):
            if on_line:
                on_line(f"[{agent_id}] model {model} is down "
                        f"(de-registered or backend outage); retrying once on {sibling}")
            model = sibling
            run = _dispatch_once(runtime_arn, agent_id, prompt, run_subdir,
                                 artifact_rel, model, region, on_line, timeout_s)
            transcript = run["transcript"]
            session_id = run["session_id"]
    if run["exit"] != 0:
        raise RoleExecutionError(
            f"ROLE_EXECUTION_ERROR: {agent_id} CLI exited {run['exit']} in its "
            f"runtime; transcript tail:\n{transcript[-600:]}")

    # Only the validator's authored check is named. The exact successful output
    # has already passed the authenticated archive handoff; read that sealed input,
    # never an old archive as a fallback when the new upload is missing.
    artifact = ""
    if artifact_rel:
        artifact = _read_artifact_from_runtime(runtime_arn, run_subdir,
                                               artifact_rel, region)
        if not artifact:
            raise RoleExecutionError(
                f"ROLE_EXECUTION_ERROR: {agent_id} finished but {artifact_rel} is "
                f"missing/empty in the runtime after retries; transcript tail:\n{transcript[-600:]}")
    return {"exit": run["exit"], "transcript": transcript, "artifact": artifact,
            "session_id": session_id, "archive_receipt": run.get("archive_receipt", {})}
