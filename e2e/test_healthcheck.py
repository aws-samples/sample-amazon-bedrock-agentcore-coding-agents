"""The /ping every role image answers.

A detached session must keep working, and a finished one must be allowed to end. The
first health server answered `Healthy` with the current time on every ping, so it
never told the Runtime the agent was working, and its timestamp claimed a state change
on every ping. These tests pin the AgentCore SDK's contract instead: HealthyBusy while
the agent CLI runs, and a timestamp that moves only when the status changes.
"""
from __future__ import annotations

import importlib.util
import json
import mmap
import os
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("healthcheck", ROOT / "coding-agents" / "healthcheck.py")
healthcheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(healthcheck)

ROLES = ("claude-code", "claude-code-validator", "codex", "kiro", "opencode")


def _proc(tmp_path, processes):
    for pid, (comm, argv, *state) in processes.items():
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "comm").write_text(comm + "\n")
        (d / "stat").write_text(f"{pid} ({comm}) {state[0] if state else 'S'} 1 1 1\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (tmp_path / "self").mkdir()
    return str(tmp_path)


def test_the_agent_cli_is_found_by_name_or_by_the_script_node_runs(tmp_path):
    proc = _proc(tmp_path, {
        1: ("python3", ["python3", "/app/healthcheck.py"]),
        7: ("bash", ["bash", "/app/run.sh"]),
        9: ("node", ["node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"]),
    })
    assert healthcheck.agent_running({"claude", "claude-code"}, proc)
    assert not healthcheck.agent_running({"codex"}, proc)


def test_a_path_or_argument_that_merely_mentions_a_cli_is_not_busy(tmp_path):
    """Only the program, or an interpreter's script and its npm package, name a process."""
    proc = _proc(tmp_path, {
        3: ("tail", ["tail", "-f", "/mnt/s3files/claude/log"]),
        4: ("python3", ["python3", "/work/codex/run.py"]),
        5: ("bash", ["bash", "-c", "cd /mnt/s3files/codex && ls"]),
        6: ("grep", ["grep", "-r", "claude-code", "/home/agent"]),
    })
    assert not healthcheck.agent_running({"claude", "claude-code", "codex"}, proc)


def test_the_npm_launchers_of_each_cli_are_found(tmp_path):
    cases = {
        ("node", "/usr/local/bin/claude"): "claude",
        ("node", "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"): "claude-code",
        ("node", "/usr/lib/node_modules/@openai/codex/bin/codex.js"): "codex",
        ("/usr/bin/node", "/usr/local/bin/opencode"): "opencode",
    }
    for i, ((prog, script), name) in enumerate(cases.items()):
        proc = _proc(tmp_path / str(i), {40 + i: ("node", [prog, script])}) \
            if (tmp_path / str(i)).mkdir() is None else None
        assert healthcheck.agent_running({name}, proc), (prog, script)


def test_a_native_cli_and_a_vanished_process_are_handled(tmp_path):
    proc = _proc(tmp_path, {12: ("kiro-cli-chat", ["/home/agent/.local/bin/kiro-cli-chat", "chat"])})
    assert healthcheck.agent_running({"kiro-cli", "kiro-cli-chat"}, proc)
    (tmp_path / "12" / "cmdline").unlink()
    assert healthcheck.agent_running({"kiro-cli-chat"}, proc), "comm alone is enough"
    for f in (tmp_path / "12").iterdir():
        f.unlink()
    assert not healthcheck.agent_running({"kiro-cli-chat"}, proc), "an exited process is not busy"


def test_an_exited_cli_left_as_a_zombie_is_not_busy(tmp_path):
    """Live, October 13: Claude Code started with nohup exited, was reparented to the
    health server (PID 1), and stayed a zombie named claude, so /ping said HealthyBusy
    for as long as the session lived."""
    proc = _proc(tmp_path, {272: ("claude", [], "Z"), 7: ("otelcol-contrib", ["/usr/local/bin/otelcol-contrib"])})
    assert not healthcheck.agent_running({"claude", "claude-code"}, proc)
    proc2 = _proc(tmp_path / "live", {273: ("claude", ["claude", "--print"], "R")}) if (tmp_path / "live").mkdir() is None else None
    assert healthcheck.agent_running({"claude"}, proc2)


def test_reaping_is_only_for_pid_1():
    healthcheck.reap()  # not PID 1 here: a no-op, never an error


def test_the_timestamp_moves_only_when_the_status_changes():
    now = [1000.0]
    running = [False]
    status = healthcheck.Status({"claude"}, clock=lambda: now[0], probe=lambda busy: running[0])
    assert status.read() == ("Healthy", 1000)
    now[0] = 1600
    assert status.read() == ("Healthy", 1000), "an idle agent stays idle since it went idle"
    running[0] = True
    now[0] = 1700
    assert status.read() == ("HealthyBusy", 1700)
    now[0] = 2500
    assert status.read() == ("HealthyBusy", 1700)
    running[0] = False
    now[0] = 2600
    assert status.read() == ("Healthy", 2600)


def test_no_busy_names_means_never_busy():
    status = healthcheck.Status(set(), probe=lambda busy: True)
    assert status.read()[0] == "Healthy"


def test_the_server_answers_the_runtime_contract():
    status = healthcheck.Status({"claude"}, clock=lambda: 42, probe=lambda busy: True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), healthcheck.make_handler("claude-code", status))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        body = json.load(urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/ping"))
    finally:
        server.shutdown()
    assert body["status"] == "HealthyBusy"
    assert body["time_of_last_update"] == 42
    assert body["agent"] == "claude-code"


def test_every_role_image_runs_the_shared_server_with_its_own_cli():
    expected = {"claude-code": {"claude"}, "claude-code-validator": {"claude"},
                "codex": {"codex"}, "kiro": {"kiro-cli-chat"}, "opencode": {"opencode"}}
    for role in ROLES:
        text = (ROOT / "coding-agents" / role / "Dockerfile").read_text()
        assert "--from=toolchain healthcheck.py /app/healthcheck.py" in text, role
        assert not (ROOT / "coding-agents" / role / "healthcheck.py").exists(), \
            f"{role} must not carry its own copy of the health server"
        cmd = re.search(r'^CMD (\[.*\])$', text, re.M)
        argv = json.loads(cmd.group(1))
        assert argv[:4] == ["python3", "/app/healthcheck.py", "--agent", role], role
        busy = {argv[i + 1] for i, a in enumerate(argv) if a == "--busy"}
        assert expected[role] <= busy, (role, busy)


# --- The V2 build warmup hook (POST /warmup) ------------------------------------

def _post(port: int, kind: str | None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}/warmup", data=b"", method="POST")
    if kind is not None:
        request.add_header(healthcheck.WARMUP_TYPE_HEADER, kind)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def _serve(warmup):
    status = healthcheck.Status(set(), clock=lambda: 1, probe=lambda busy: False)
    server = ThreadingHTTPServer(("127.0.0.1", 0),
                                 healthcheck.make_handler("claude-code", status, warmup))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_command_is_pinned_with_its_whole_npm_tree_or_as_its_own_file(tmp_path, monkeypatch):
    """A native optional dependency beside the npm launcher must be pinned too."""
    tree = tmp_path / "lib" / "node_modules"
    cli = tree / "@anthropic-ai" / "claude-code" / "cli.js"
    native = tree / "@anthropic-ai" / "claude-code-linux-arm64" / "claude"
    for path in (cli, native):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 10)
    binary = tmp_path / "opt" / "kiro-cli"
    binary.parent.mkdir()
    binary.write_bytes(b"y" * 10)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, target in (("claude", cli), ("kiro-cli", binary)):
        (bindir / name).symlink_to(target)
        target.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    roots = healthcheck.pin_roots(["claude", "kiro-cli", "missing"], [str(tmp_path / "nope")])
    assert roots == [os.path.realpath(tree), os.path.realpath(binary)]
    files = {p for p, _ in healthcheck._files(roots)}
    assert files == {os.path.realpath(p) for p in (cli, native, binary)}


def test_the_memory_call_pins_every_file_and_the_disk_call_reads_them(tmp_path):
    for i in range(3):
        (tmp_path / f"f{i}").write_bytes(b"z" * (mmap.PAGESIZE * 2 + i))
    (tmp_path / "link").symlink_to(tmp_path / "f0")      # counted once
    (tmp_path / "empty").write_bytes(b"")                # nothing to map
    warmup = healthcheck.Warmup([str(tmp_path)])
    server = _serve(warmup)
    try:
        port = server.server_port
        code, memory = _post(port, "memory")
        assert code == 200 and memory["pin"]["files"] == 3 and memory["pin"]["complete"]
        code, disk = _post(port, "disk")
        assert code == 200 and disk["read"]["files"] == 3
        assert disk["read"]["bytes"] == memory["pin"]["bytes"]
        state = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/warmup-state"))
        assert [c["type"] for c in state["calls"]] == ["memory", "disk"]
        assert state["pinned_files"] == 3
    finally:
        server.shutdown()


def test_a_warmup_never_fails_the_build_except_for_a_malformed_call(tmp_path, monkeypatch):
    """A non-2xx answer fails the whole V2 build, so an error is recorded, not raised;
    only a call without the platform's type header is refused."""
    warmup = healthcheck.Warmup([str(tmp_path)])
    monkeypatch.setattr(warmup, "pin", lambda deadline: 1 / 0)
    server = _serve(warmup)
    try:
        code, body = _post(server.server_port, "memory")
        assert code == 200 and "ZeroDivisionError" in body["error"]
        assert _post(server.server_port, None)[0] == 400
        assert _post(server.server_port, "other")[0] == 400
    finally:
        server.shutdown()


def test_the_warmup_stops_at_its_own_deadline_inside_the_platform_budget(tmp_path):
    for i in range(3):
        (tmp_path / f"f{i}").write_bytes(b"z")
    ticks = iter(range(0, 1000, 60))                     # each read of the clock: +60 s
    warmup = healthcheck.Warmup([str(tmp_path)], clock=lambda: next(ticks))
    result = warmup.call("memory")
    assert result["pin"]["complete"] is False
    assert healthcheck.WARMUP_DEADLINE_S < 120


def test_every_role_image_pins_its_own_cli_for_the_v2_warmup():
    expected = {"claude-code": {"claude"}, "claude-code-validator": {"claude"},
                "codex": {"codex"}, "kiro": {"kiro-cli", "kiro-cli-chat"},
                "opencode": {"opencode"}}
    for role in ROLES:
        text = (ROOT / "coding-agents" / role / "Dockerfile").read_text()
        argv = json.loads(re.search(r'^CMD (\[.*\])$', text, re.M).group(1))
        pinned = {argv[i + 1] for i, a in enumerate(argv) if a == "--pin-command"}
        assert expected[role] | {"node"} <= pinned, (role, pinned)


def test_pinning_more_files_than_the_open_file_limit_keeps_every_file(tmp_path):
    """The first live V2 build pinned 1,018 of 1,722 files: each mapping held a file
    descriptor until the open-file limit, and the CLI's binary came after that."""
    import resource
    import subprocess
    import sys
    for i in range(300):
        (tmp_path / f"f{i:03}").write_bytes(b"z" * 10)
    script = (
        "import importlib.util, json, resource, sys\n"
        f"resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))\n"
        f"spec = importlib.util.spec_from_file_location('h', {str(ROOT / 'coding-agents' / 'healthcheck.py')!r})\n"
        "h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)\n"
        f"print(json.dumps(h.Warmup([{str(tmp_path)!r}]).pin(float('inf'))))\n"
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    result = json.loads(out.stdout)
    if sys.version_info >= (3, 13):
        assert result["files"] == 300 and result["failed"] == 0, result
    else:  # without trackfd the limit still bites, but every failure is reported
        assert result["files"] + result["failed"] == 300, result


def test_an_executable_is_pinned_with_the_shared_libraries_it_loads(tmp_path, monkeypatch):
    """node's own file was pinned but node still took 9.5 s on V2: libnode.so (74 MB)."""
    node = tmp_path / "node-22"
    node.write_bytes(b"\x7fELF" + b"\0" * 60)
    node.chmod(0o755)
    libnode = tmp_path / "libnode.so.127"
    libnode.write_bytes(b"x")
    ldd = (f"\tlinux-vdso.so.1 (0x0000)\n\tlibnode.so.127 => {libnode} (0x0000)\n"
           "\t/lib/ld-linux-aarch64.so.1 (0x0000)\n\tlibgone.so => not found\n")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return healthcheck.subprocess.CompletedProcess(argv, 0, stdout=ldd, stderr="")
    monkeypatch.setattr(healthcheck.subprocess, "run", fake_run)
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "node").symlink_to(node)
    roots = healthcheck.pin_roots(["node"], [])
    assert roots == [os.path.realpath(node), os.path.realpath(libnode)]
    assert calls == [["ldd", os.path.realpath(node)]]


def test_a_v1_session_resolves_nothing_until_a_warmup_call(monkeypatch):
    """V1 starts this server in every session and never calls /warmup."""
    monkeypatch.setattr(healthcheck, "pin_roots", lambda *a: (_ for _ in ()).throw(AssertionError))
    warmup = healthcheck.Warmup(commands=["claude"], paths=["/usr/lib64/python3.13"])
    assert warmup.state() == {"calls": [], "pinned_files": 0}
