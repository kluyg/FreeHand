#!/usr/bin/env python3
"""Detached jobs for the model's shell: start one, go on working, and be woken the moment it ends.

    fh-job start CMD...      run CMD detached (bash -lc, in the current directory); prints the job's number and log file
    fh-job wait [ID...]      block until those jobs (default: every running one) have ended; prints each one's exit
                             code, duration and the end of its log
    fh-job list              every job of this session and its state
    fh-job stop ID...        end a job: SIGTERM to its process group, SIGKILL after a grace period

A job is watched by a small supervisor process that holds an exclusive lock on <id>.lock for as long as the job runs
and records the exit code when it ends. `wait` asks for the same lock, so the kernel wakes it when the supervisor
lets go: nothing polls, and nothing has to guess how long the job will take.

State lives in $FREEHAND_SESSION/jobs: <id>.json (state), <id>.log (output), <id>.lock, and <id>.seen once the result
has been shown to the model (by `wait`, or by the harness in a note).

Standard library only, Python 3.9+: the runtime is copied into task containers that only have a system python3.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:                    # not POSIX: the harness does not offer jobs there
    fcntl = None  # type: ignore[assignment]

TAIL_LINES = 20
STOP_GRACE_S = 5.0
POLL_S = 0.5                           # only where neither a lock nor a pidfd is available
TIMEOUT_MARGIN_S = 2.0                 # `wait` reports before the bash tool's own timeout would kill it silently
EXIT_STILL_RUNNING = 124               # as timeout(1)


def jobs_dir(session: str | os.PathLike[str] | None = None) -> Path:
    return Path(session or os.environ.get("FREEHAND_SESSION") or "/freehand") / "jobs"


def read_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(path: Path, state: dict[str, Any]) -> None:
    # Whole or not at all: a reader woken by the lock must never find half a file.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def all_states(root: Path) -> list[dict[str, Any]]:
    states = [s for s in (read_state(p) for p in root.glob("*.json")) if s and str(s.get("id", "")).isdigit()]
    return sorted(states, key=lambda s: int(s["id"]))


def duration(state: dict[str, Any]) -> float:
    return float(state.get("ended") or time.time()) - float(state.get("started") or time.time())


def outcome(state: dict[str, Any]) -> str:
    """How a job ended, in the words the model reads."""
    status = state.get("status")
    if status == "running":
        return "running"
    if status == "lost":
        return "ended without an exit code (its supervisor was killed)"
    if status == "failed":
        return f"could not start ({state.get('error')})"
    if state.get("signal"):
        return f"killed by signal {state['signal']}"
    return f"exit {state.get('exit_code')}"


def summary(state: dict[str, Any]) -> str:
    word = "for" if state.get("status") == "running" else "after"
    return f"job {state['id']}: {outcome(state)} {word} {duration(state):.0f}s; log: {state.get('log')}"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Timeout(Exception):
    pass


def _block_until_gone(state: dict[str, Any], root: Path, timeout: float | None) -> bool:
    """Wait for the job's supervisor to exit; False if *timeout* seconds passed first. Blocks in the kernel on the
    supervisor's lock; where the lock was not available to the supervisor (some network and bind mounts refuse flock)
    it waits on a pidfd, and only without either does it look every POLL_S seconds."""
    deadline = None if timeout is None else time.time() + max(timeout, 0)
    pid = int(state.get("supervisor") or 0)
    if state.get("lock") and fcntl is not None:
        def on_alarm(_sig: int, _frame: Any) -> None:
            raise _Timeout()
        fd = os.open(root / f"{state['id']}.lock", os.O_RDWR)
        previous = signal.signal(signal.SIGALRM, on_alarm)
        try:
            if deadline is not None:
                signal.setitimer(signal.ITIMER_REAL, max(deadline - time.time(), 0.001))
            fcntl.flock(fd, fcntl.LOCK_SH)
            return True
        except _Timeout:
            return False
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            os.close(fd)
    if not pid:
        return True
    if hasattr(os, "pidfd_open"):
        import select
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            return True
        except OSError:
            fd = -1
        if fd >= 0:
            try:
                ready, _, _ = select.select([fd], [], [], None if deadline is None else max(deadline - time.time(), 0))
                return bool(ready)
            finally:
                os.close(fd)
    while alive(pid):
        if deadline is not None and time.time() >= deadline:
            return False
        time.sleep(POLL_S)
    return True


def gone(root: Path, state: dict[str, Any]) -> bool:
    """Whether the job's supervisor has exited, without waiting for it. The lock says so even after the supervisor's
    pid has been given to another process."""
    if state.get("lock") and fcntl is not None:
        try:
            fd = os.open(root / f"{state['id']}.lock", os.O_RDWR)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)
    pid = int(state.get("supervisor") or 0)
    return not (pid and alive(pid))


def settle(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    """The job's state now that its supervisor is gone. A supervisor that was killed could not record an exit code:
    say so rather than leave the job "running" for ever."""
    fresh = read_state(root / f"{state['id']}.json") or state
    if fresh.get("status") == "running":
        fresh.update(status="lost", ended=time.time())
        write_state(root / f"{state['id']}.json", fresh)
    return fresh


def tail(path: str | None, lines: int) -> str:
    if not path or lines <= 0:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(size - 64_000, 0))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    kept = text.splitlines()[-lines:]
    return "\n".join(kept)


def mark_seen(root: Path, job_id: str) -> None:
    try:
        (root / f"{job_id}.seen").touch()
    except OSError:
        pass


def unseen_finished(root: Path) -> list[dict[str, Any]]:
    """Jobs that have ended and whose result the model has not been shown. A job whose supervisor is gone without a
    record is settled here, so the harness reports it instead of a job that looks as if it were still running."""
    if not root.is_dir():
        return []
    out = []
    for state in all_states(root):
        if (root / f"{state['id']}.seen").exists():
            continue
        if state.get("status") == "running":
            if not gone(root, state):
                continue
            state = settle(root, state)
        out.append(state)
    return out


# ---- start --------------------------------------------------------------------------------------------------------- #
def _new_id(root: Path) -> str:
    n = max([int(p.stem) for p in root.glob("*.json") if p.stem.isdigit()], default=0)
    while True:
        n += 1
        try:
            os.close(os.open(root / f"{n}.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return str(n)
        except FileExistsError:
            continue


def _supervise(root: Path, job_id: str, command: str, cwd: str, ready: int) -> None:
    """The supervisor: its own session, so the bash tool's process-group kill (a timeout, or the person's stop) ends
    the command that started the job and not the job."""
    os.setsid()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):                # the bash tool's output file must not stay open for the life of the job
        os.dup2(null, fd)
    state_path, log = root / f"{job_id}.json", root / f"{job_id}.log"
    state: dict[str, Any] = {"id": job_id, "command": command, "cwd": cwd, "log": str(log), "supervisor": os.getpid(),
                             "started": time.time(), "status": "running", "lock": False}
    try:
        lock = os.open(root / f"{job_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        if fcntl is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state["lock"] = True
            except OSError as exc:      # a mount without flock: waiters fall back to the supervisor's pid
                if exc.errno not in (errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL):
                    raise
        shell = shutil.which("bash") or shutil.which("sh") or "bash"
        env = dict(os.environ)
        env.pop("FREEHAND_BASH_DEADLINE", None)     # the deadline of the command that started the job, not the job's
        with open(log, "ab") as out:
            proc = subprocess.Popen([shell, "-lc", command], cwd=cwd, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True, env=env)
    except Exception as exc:  # noqa: BLE001
        state.update(status="failed", error=f"{exc.__class__.__name__}: {exc}", ended=time.time())
        write_state(state_path, state)
        os.write(ready, b"0")
        os._exit(1)

    def forward(sig: int, _frame: Any) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    state["pid"] = proc.pid
    write_state(state_path, state)
    os.write(ready, b"1")               # only now may `start` return: a `wait` right after it finds the lock held
    os.close(ready)
    rc = proc.wait()
    state.update(status="done", ended=time.time(), exit_code=rc if rc >= 0 else None, signal=-rc if rc < 0 else None)
    write_state(state_path, state)
    os._exit(0)                         # releases the lock: every waiter wakes


def start(root: Path, command: str, cwd: str | None = None) -> dict[str, Any]:
    if not command.strip():
        raise ValueError("no command given")
    root.mkdir(parents=True, exist_ok=True)
    job_id = _new_id(root)
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_end)
        try:
            if os.fork() > 0:           # forked twice: nobody's child, so the supervisor never lingers as a zombie
                os._exit(0)
            _supervise(root, job_id, command, cwd or os.getcwd(), write_end)
        finally:
            os._exit(1)
    os.close(write_end)
    os.waitpid(pid, 0)
    try:
        answer = os.read(read_end, 1)
    finally:
        os.close(read_end)
    state = read_state(root / f"{job_id}.json") or {"id": job_id, "status": "failed", "error": "no supervisor"}
    if answer != b"1":
        mark_seen(root, job_id)
        raise RuntimeError(f"job {job_id} {outcome(state)}")
    return state


# ---- commands ------------------------------------------------------------------------------------------------------ #
def default_timeout() -> float | None:
    """The bash tool tells its commands when it will kill them (FREEHAND_BASH_DEADLINE, epoch seconds); stopping just
    short of that lets `wait` say what is still running instead of being killed without a word."""
    try:
        deadline = float(os.environ.get("FREEHAND_BASH_DEADLINE") or 0)
    except ValueError:
        return None
    return max(deadline - TIMEOUT_MARGIN_S - time.time(), 0.5) if deadline > 0 else None


def cmd_start(root: Path, args: argparse.Namespace) -> int:
    command = args.command[0] if len(args.command) == 1 else " ".join(shlex.quote(a) for a in args.command)
    try:
        state = start(root, command)
    except (RuntimeError, ValueError) as exc:
        print(f"fh-job: {exc}", file=sys.stderr)
        return 1
    print(f"job {state['id']} started; log: {state['log']}")
    return 0


def _resolve(root: Path, ids: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    found, missing = [], []
    for job_id in ids:
        state = read_state(root / f"{job_id}.json") if job_id.isdigit() else None
        if state:
            found.append(state)
        else:
            missing.append(job_id)
    return found, missing


def cmd_wait(root: Path, args: argparse.Namespace) -> int:
    if args.ids:
        states, missing = _resolve(root, args.ids)
        if missing:
            print(f"fh-job: no such job: {', '.join(missing)}", file=sys.stderr)
            return 2
    else:
        states = [s for s in all_states(root) if s.get("status") == "running"]
        if not states:
            print("no job is running")
            return 0
    timeout = args.timeout if args.timeout is not None else default_timeout()
    deadline = None if timeout is None else time.time() + timeout
    code = 0
    pending: list[dict[str, Any]] = []
    for i, state in enumerate(states):
        if state.get("status") == "running":
            left = None if deadline is None else deadline - time.time()
            if not _block_until_gone(state, root, left):
                pending = [s for s in (read_state(root / f"{later['id']}.json") or later for later in states[i:])
                           if s.get("status") == "running"]
                break
            state = settle(root, state)
        print(summary(state))
        shown = tail(state.get("log"), args.tail)
        if shown:
            print(shown)
        mark_seen(root, str(state["id"]))
        if state.get("exit_code") != 0:
            code = 1
    if pending:
        for state in pending:
            print(f"job {state['id']}: still running after {duration(state):.0f}s; log: {state.get('log')}")
        print("wait again with a longer timeout_s to be woken when it ends")
        return EXIT_STILL_RUNNING
    return code


def cmd_list(root: Path, _args: argparse.Namespace) -> int:
    states = all_states(root)
    if not states:
        print("no jobs")
        return 0
    for state in states:
        if state.get("status") == "running" and gone(root, state):
            state = settle(root, state)
        command = str(state.get("command") or "")
        print(f"{summary(state)}; {command if len(command) <= 80 else command[:77] + '...'}")
    return 0


def cmd_stop(root: Path, args: argparse.Namespace) -> int:
    states, missing = _resolve(root, args.ids)
    if missing:
        print(f"fh-job: no such job: {', '.join(missing)}", file=sys.stderr)
        return 2
    for state in states:
        if state.get("status") == "running" and state.get("pid"):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(int(state["pid"]), sig)
                except (ProcessLookupError, PermissionError):
                    break
                if _block_until_gone(state, root, STOP_GRACE_S):
                    break
            state = settle(root, state)
        print(summary(state))
        mark_seen(root, str(state["id"]))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fh-job", description="Detached jobs that wake you when they end.")
    sub = parser.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("start", help="run a command detached; prints its job number and log file")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_start)
    p = sub.add_parser("wait", help="block until jobs have ended (default: every running job)")
    p.add_argument("ids", nargs="*")
    p.add_argument("--tail", type=int, default=TAIL_LINES, help="lines of each log to print (default 20)")
    p.add_argument("--timeout", type=float, default=None, help="seconds to wait before reporting what still runs")
    p.set_defaults(func=cmd_wait)
    p = sub.add_parser("list", help="every job and its state")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("stop", help="end jobs")
    p.add_argument("ids", nargs="+")
    p.set_defaults(func=cmd_stop)
    args = parser.parse_args(argv)
    if fcntl is None or not hasattr(os, "fork"):
        print("fh-job: jobs need a POSIX system", file=sys.stderr)
        return 2
    if args.verb == "start" and args.command and args.command[0] == "--":
        args.command = args.command[1:]
    return int(args.func(jobs_dir(), args))


if __name__ == "__main__":
    sys.exit(main())
