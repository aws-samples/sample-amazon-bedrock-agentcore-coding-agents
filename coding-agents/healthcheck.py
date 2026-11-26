"""The /ping a coding agent's microVM answers, shared by every role image.

    python3 /app/healthcheck.py --agent claude-code --busy claude

AgentCore Runtime reads /ping to decide whether a session is idle. `Healthy` means
ready for work, so after the Runtime's idle timeout (15 minutes by default) with no
request, the session ends. `HealthyBusy` means working, so the session is kept, up
to its maximum lifetime (8 hours by default). `time_of_last_update` is when the
status last CHANGED, exactly as the AgentCore SDK reports it; a timestamp that moved
on every ping would claim the agent had just changed state.

The agent is busy while its CLI (any process named in --busy) runs in this microVM.
That is the promise of a detached session: Claude Code keeps working with nobody
connected, and once it exits, the idle timeout applies again. A CLI left open at its
prompt therefore keeps the session until you exit it or stop the session, never past
the maximum lifetime.

POST /warmup is the platform V2 build hook (`hooksConfiguration.build.warmup`, sent by
runtime_deploy.py on V2 only). The platform calls it twice while it builds a Runtime,
naming the call in the X-Amzn-Bedrock-AgentCore-Runtime-Warmup-Type header:

  memory  on the build VM, just before the snapshot every V2 session restores.
  disk    on a validate VM that restores that snapshot and is not itself snapshotted.

The memory call maps every file the role's CLI starts from (--pin-command, --pin),
touches each page, and keeps the mappings open for the life of this process. Mapped
pages are RAM, so they are in the snapshot, and a restored session's CLI finds them in
memory instead of paying V2's slow first read from the image (Kiro reached its prompt
in 5.2 s on V1 and 95.4 s on V2, commit ca85669). The disk call reads the same files
and records how long that took: milliseconds when the pages survived the snapshot,
seconds when they did not. Both calls share a fixed 120 s platform budget and a
non-2xx answer fails the build, so the handler stops at its own deadline and always
answers 200; runtime_deploy.check_warmup reads the logged result instead. On V1 the
route is never called.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import mmap
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROC = "/proc"


# Programs that run a CLI's script: for these the script names the process.
INTERPRETERS = {"node", "bun", "deno", "python", "python3", "sh", "bash"}


def _names(pid: str, proc: str = PROC) -> set[str]:
    """What a process is called: its comm and its program's basename; for an interpreter,
    also its script's basename and the npm package the script belongs to
    (`node /usr/local/bin/claude`, `node .../@anthropic-ai/claude-code/cli.js`). Other
    arguments never count, so `tail -f /mnt/s3files/claude/log` is not Claude Code."""
    found: set[str] = set()
    try:
        with open(os.path.join(proc, pid, "comm")) as f:
            found.add(f.read().strip())
        with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
            argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return found
    if argv:
        found.add(os.path.basename(argv[0]))
    if len(argv) > 1 and os.path.basename(argv[0]) in INTERPRETERS:
        script = argv[1]
        found.add(os.path.basename(script))
        parts = script.split("/")
        # A scoped npm package: .../node_modules/@scope/<name>/...
        found.update(parts[i + 1] for i, part in enumerate(parts[:-1])
                     if part.startswith("@") and i + 1 < len(parts))
    return found


def _alive(pid: str, proc: str = PROC) -> bool:
    """A zombie has exited: it keeps its name until it is reaped, but it is not working."""
    try:
        with open(os.path.join(proc, pid, "stat")) as f:
            return f.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (OSError, IndexError):
        return False


def agent_running(busy: set[str], proc: str = PROC) -> bool:
    me = str(os.getpid())
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit() and p != me]
    except OSError:
        return False
    return any(_names(pid, proc) & busy and _alive(pid, proc) for pid in pids)


def reap() -> None:
    """As PID 1 the server inherits every orphan (a CLI started with nohup whose shell
    exited), so it collects them; otherwise they stay zombies for the session's life."""
    if os.getpid() != 1:
        return
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


class Status:
    """Healthy or HealthyBusy, and when that last changed."""

    def __init__(self, busy: set[str], clock=time.time, probe=agent_running):
        self.busy, self.clock, self.probe = busy, clock, probe
        self.lock = threading.Lock()
        self.status, self.changed = "Healthy", int(clock())

    def read(self) -> tuple[str, int]:
        reap()
        status = "HealthyBusy" if self.busy and self.probe(self.busy) else "Healthy"
        with self.lock:
            if status != self.status:
                self.status, self.changed = status, int(self.clock())
            return self.status, self.changed


WARMUP_PATH = "/warmup"
WARMUP_TYPE_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Warmup-Type"
# The platform's budget is 120 s for both calls; a timeout fails the whole build.
WARMUP_DEADLINE_S = 90


def _shared_libraries(path: str) -> list[str]:
    """The shared libraries an ELF executable loads, as ldd resolves them. On the first
    live V2 run node's own file was pinned but `node -e 1` still took 9.5 s, because
    it loads libnode.so (74 MB) from the image. Anything ldd cannot read adds nothing."""
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"\x7fELF":
                return []
        out = subprocess.run(["ldd", path], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        target = parts[2] if len(parts) > 2 and parts[1] == "=>" else parts[0] if parts else ""
        if target.startswith("/") and os.path.isfile(target):
            found.append(os.path.realpath(target))
    return found


def pin_roots(commands: list[str], paths: list[str]) -> list[str]:
    """What to pin: each command's npm tree (the outermost node_modules holding its
    real file, so a native optional dependency beside it counts) or the file itself,
    then the explicit paths, then the shared libraries every pinned executable loads.
    Missing entries are left out, never an error."""
    roots: list[str] = []
    for command in commands:
        found = shutil.which(command)
        if not found:
            continue
        real = os.path.realpath(found)
        parts = real.split(os.sep)
        roots.append(os.sep.join(parts[:parts.index("node_modules") + 1])
                     if "node_modules" in parts else real)
        roots.extend(_shared_libraries(real))
    for path in paths:
        if os.path.exists(path):
            real = os.path.realpath(path)
            roots.append(real)
            if os.path.isfile(real):
                roots.extend(_shared_libraries(real))
    # A library already inside a pinned tree is pinned once, by its tree.
    unique = list(dict.fromkeys(roots))
    trees = [r for r in unique if os.path.isdir(r)]
    return [r for r in unique if os.path.isdir(r)
            or not any(r.startswith(t + os.sep) for t in trees)]


def _files(roots: list[str]):
    """Each regular, non-empty file under roots once (hard links count once)."""
    seen: set[tuple[int, int]] = set()
    for root in roots:
        walk = [(os.path.dirname(root), [], [os.path.basename(root)])] \
            if os.path.isfile(root) else os.walk(root)
        for dirpath, _dirs, names in walk:
            for name in names:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size and (st.st_dev, st.st_ino) not in seen:
                    seen.add((st.st_dev, st.st_ino))
                    yield path, st.st_size


def _map(fd: int) -> mmap.mmap:
    """A read-only mapping that holds no file descriptor. By default Python's mmap keeps
    a duplicate descriptor per mapping, so a tree of more than about 1,000 files hit the
    open-file limit: the first live V2 build pinned 1,018 of Claude Code's 1,722 files
    and skipped its 289 MB binary. trackfd=False (Python 3.13) keeps only the pages."""
    try:
        return mmap.mmap(fd, 0, prot=mmap.PROT_READ, trackfd=False)
    except TypeError:  # Python before 3.13
        return mmap.mmap(fd, 0, prot=mmap.PROT_READ)


def _raise_open_file_limit() -> None:
    try:
        import resource  # noqa: PLC0415 - Unix only
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard == resource.RLIM_INFINITY or hard > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard if hard != resource.RLIM_INFINITY
                                                        else max(soft, 65536), hard))
    except (ImportError, ValueError, OSError):
        pass


class Warmup:
    """The two build-time calls, and the mappings that keep the pinned pages."""

    def __init__(self, roots: list[str] | None = None, clock=time.monotonic, *,
                 commands: list[str] | None = None, paths: list[str] | None = None):
        # Resolved on the first call, never at start-up: a V1 session starts this
        # server every time and must not pay for ldd, and V1 never calls /warmup.
        self._roots, self.clock = roots, clock
        self._request = (commands or [], paths or [])
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self._pins: list[mmap.mmap] = []  # closing one would let its pages go

    @property
    def roots(self) -> list[str]:
        if self._roots is None:
            self._roots = pin_roots(*self._request)
        return self._roots

    def _ms(self, start: float) -> int:
        return round((self.clock() - start) * 1000)

    def pin(self, deadline: float) -> dict:
        _raise_open_file_limit()
        start, files, size, complete, failed = self.clock(), 0, 0, True, []
        for path, length in _files(self.roots):
            if self.clock() > deadline:
                complete = False
                break
            try:
                with open(path, "rb") as f:
                    m = _map(f.fileno())
            except (OSError, ValueError) as exc:
                failed.append(f"{path}: {exc}"[:200])
                continue
            m.madvise(mmap.MADV_WILLNEED)
            for offset in range(0, length, mmap.PAGESIZE):
                m[offset]
            self._pins.append(m)
            files, size = files + 1, size + length
        result = {"files": files, "bytes": size, "ms": self._ms(start), "complete": complete,
                  "failed": len(failed), "first_failures": failed[:3]}
        # A non-root user usually gets ENOMEM here: the pages stay mapped, not locked.
        libc = ctypes.CDLL(None, use_errno=True)
        result["mlock"] = "ok" if libc.mlockall(1) == 0 else os.strerror(ctypes.get_errno())
        return result

    def read(self, deadline: float) -> dict:
        start, files, size, complete = self.clock(), 0, 0, True
        for path, _length in _files(self.roots):
            if self.clock() > deadline:
                complete = False
                break
            try:
                with open(path, "rb") as f:
                    while chunk := f.read(1 << 20):
                        size += len(chunk)
            except OSError:
                continue
            files += 1
        return {"files": files, "bytes": size, "ms": self._ms(start), "complete": complete}

    def call(self, kind: str) -> dict:
        start = self.clock()
        deadline = start + WARMUP_DEADLINE_S
        result: dict = {"event": "warmup", "type": kind}
        try:
            result["roots"] = self.roots
            result["pin" if kind == "memory" else "read"] = (
                self.pin(deadline) if kind == "memory" else self.read(deadline))
        except Exception as exc:  # noqa: BLE001 - recorded; a warmup must not fail a build
            result["error"] = f"{type(exc).__name__}: {exc}"[:300]
        result["total_ms"] = self._ms(start)
        with self.lock:
            self.calls.append(result)
        print(json.dumps(result), flush=True)
        return result

    def state(self) -> dict:
        with self.lock:
            return {"calls": list(self.calls), "pinned_files": len(self._pins)}


def make_handler(agent: str, status: Status, warmup: Warmup | None = None):
    warmup = warmup or Warmup([])

    class Handler(BaseHTTPRequestHandler):
        def _json(self, body: dict, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            if self.path == "/ping":
                state, changed = status.read()
                self._json({"status": state, "time_of_last_update": changed,
                            "agent": agent, "storage": "s3files"})
            elif self.path == "/warmup-state":
                # Calls this process saw: a session restored from the warmed snapshot
                # lists the memory call; the disk call ran on another VM.
                self._json(warmup.state())
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            if self.path == WARMUP_PATH:
                kind = self.headers.get(WARMUP_TYPE_HEADER)
                if kind not in ("memory", "disk"):
                    self._json({"error": f"{WARMUP_TYPE_HEADER} must be memory or disk"}, 400)
                    return
                self._json(warmup.call(kind))
            elif self.path == "/invocations":
                self._json({"message": "Use InvokeAgentRuntimeCommandShell "
                                       "(agentcore exec) or InvokeAgentRuntimeCommand"})
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    return Handler


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--agent", required=True, help="the role this image serves")
    ap.add_argument("--busy", action="append", default=[],
                    help="a process name that means the agent is working (repeatable)")
    ap.add_argument("--pin-command", action="append", default=[],
                    help="a CLI whose files the V2 warmup keeps in memory (repeatable)")
    ap.add_argument("--pin", action="append", default=[],
                    help="a file or directory the V2 warmup keeps in memory (repeatable)")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    status = Status(set(args.busy))
    warmup = Warmup(commands=args.pin_command, paths=args.pin)
    print(f"Health check server on :{args.port} ({args.agent}; busy while "
          f"{', '.join(sorted(status.busy)) or 'never'} runs)", flush=True)
    ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(args.agent, status, warmup)).serve_forever()


if __name__ == "__main__":
    main()
