"""Detached jobs: a wait is ended by the job itself, and the harness says when one ends unwatched."""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time

from fakes import RUNTIME, FakeResponses, call, developer_texts, load_runtime, make_session, say, transcript


def job(h, *args, env=None, timeout=30):
    return subprocess.run([sys.executable, str(RUNTIME / "jobs.py"), *args], capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, "FREEHAND_SESSION": str(h), **(env or {})})


def state(h, n=1):
    return json.loads((h / "jobs" / f"{n}.json").read_text())


def outputs(h):
    return [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]


def test_wait_returns_the_exit_code_and_the_end_of_the_log_when_the_job_ends(tmp_path):
    h = tmp_path / "s"
    started = job(h, "start", "echo one; sleep 0.6; echo two; exit 3")
    assert started.returncode == 0 and started.stdout == f"job 1 started; log: {h / 'jobs' / '1.log'}\n"
    assert state(h)["status"] == "running"
    t0 = time.time()
    waited = job(h, "wait")
    assert time.time() - t0 >= 0.4                       # `start` had returned with the job already under its lock
    assert waited.returncode == 1                        # the job failed, so does the wait
    assert waited.stdout.startswith("job 1: exit 3 after ") and waited.stdout.endswith("\none\ntwo\n")
    done = state(h)
    assert done["status"] == "done" and done["exit_code"] == 3 and done["signal"] is None
    assert job(h, "wait").stdout == "no job is running\n"
    assert job(h, "wait", "1", "--tail", "1").stdout.endswith("1.log\ntwo\n")    # a finished job can be read again


def test_wait_is_woken_by_the_job_and_does_not_poll_for_it(tmp_path):
    h = tmp_path / "s"
    job(h, "start", "sleep", "0.8")                      # separate arguments are one command too
    assert state(h)["command"] == "sleep 0.8"
    waited = job(h, "wait")
    woken = time.time()
    assert waited.returncode == 0
    assert woken - state(h)["ended"] < 0.4               # the interpreter's exit, not a polling interval


def test_wait_reports_what_still_runs_before_the_tool_would_kill_it(tmp_path):
    h = tmp_path / "s"
    job(h, "start", "sleep 30")
    t0 = time.time()
    waited = job(h, "wait", env={"FREEHAND_BASH_DEADLINE": f"{time.time() + 3:.3f}"})
    assert time.time() - t0 < 2.5
    assert waited.returncode == 124
    assert "job 1: still running after" in waited.stdout and "longer timeout_s" in waited.stdout
    assert job(h, "list").stdout.startswith("job 1: running for ")
    stopped = job(h, "stop", "1")
    assert stopped.stdout.startswith("job 1: killed by signal 15 after ")
    assert state(h)["status"] == "done" and state(h)["signal"] == signal.SIGTERM


def test_a_job_whose_supervisor_was_killed_is_reported_and_not_waited_for(tmp_path):
    h = tmp_path / "s"
    job(h, "start", "sleep 30")
    running = state(h)
    os.kill(running["supervisor"], signal.SIGKILL)
    try:
        waited = job(h, "wait", "1", timeout=10)
        assert waited.returncode == 1
        assert "job 1: ended without an exit code (its supervisor was killed)" in waited.stdout
        assert state(h)["status"] == "lost"
    finally:
        os.killpg(running["pid"], signal.SIGKILL)


def test_wait_follows_the_supervisor_where_the_mount_refuses_locks(tmp_path):
    h = tmp_path / "s"
    job(h, "start", "sleep 0.8; exit 4")
    path = h / "jobs" / "1.json"
    path.write_text(json.dumps({**state(h), "lock": False}))      # what the supervisor records without flock
    waited = job(h, "wait", "1")
    assert waited.returncode == 1 and waited.stdout.startswith("job 1: exit 4 after ")


def test_an_unknown_job_and_an_empty_command_are_refused(tmp_path):
    h = tmp_path / "s"
    assert job(h, "wait", "7").returncode == 2
    refused = job(h, "start")
    assert refused.returncode == 1 and "no command given" in refused.stderr
    assert job(h, "list").stdout == "no jobs\n"


# ---- in the loop -------------------------------------------------------------------------------------------------- #
def test_the_tool_description_names_the_job_command_unless_jobs_are_off(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1")
    mod = load_runtime(h)
    a = mod.Agent(h)
    a.log_to_stderr = False
    a.start()
    launcher = h / "bin" / "fh-job"
    assert a.job_command == shlex.quote(str(launcher)) and os.access(launcher, os.X_OK)
    description = a.tools[0]["description"]
    assert f"`{a.job_command} start CMD`" in description and f"`{a.job_command} wait` blocks" in description
    assert "nohup" not in description and "nohup" in mod.tool_specs("root")[0]["description"]
    (h / "config.json").write_text(json.dumps({**json.loads((h / "config.json").read_text()), "jobs": False}))
    a.start()
    assert a.job_command is None and a.tools == mod.tool_specs(a.user)


def test_the_model_waits_for_a_job_through_the_launcher_and_is_not_told_twice(tmp_path):
    fh = shlex.quote(str(tmp_path / "session" / "bin" / "fh-job"))     # where make_session puts the session
    srv = FakeResponses([
        [call("bash", 1, command=f"{fh} start 'sleep 0.5; echo built > out.txt; echo finished'")],
        [call("bash", 2, command=f"{fh} wait && cat out.txt")],
        [say("built")],
    ])
    try:
        h = make_session(tmp_path, srv.url + "/v1")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    first, second = outputs(h)
    assert "job 1 started; log: " in first and "[exit 0" in first
    assert "job 1: exit 0 after " in second and "finished\nbuilt\n[exit 0" in second
    assert not [t for t in developer_texts(transcript(h)) if "job 1" in t]      # its wait already showed the result


def test_a_job_that_ends_while_the_model_works_on_is_announced_once(tmp_path):
    fh = shlex.quote(str(tmp_path / "session" / "bin" / "fh-job"))     # where make_session puts the session
    srv = FakeResponses([
        [call("bash", 1, command=f"{fh} start 'echo hi; exit 2'")],
        [call("bash", 2, command="sleep 0.6; echo other work")],
        [call("bash", 3, command="true")],
        [say("done")],
    ])
    try:
        h = make_session(tmp_path, srv.url + "/v1")
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    notes = [t for t in developer_texts(transcript(h)) if t.startswith("[harness] job 1: ")]
    assert len(notes) == 1 and notes[0].startswith("[harness] job 1: exit 2 after ")
    assert notes[0].endswith(f"log: {h / 'jobs' / '1.log'}")
    journal = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()]
    ended = [e for e in journal if e.get("kind") == "job_end"]
    assert len(ended) == 1 and ended[0]["exit_code"] == 2


def test_a_job_outlives_the_command_that_started_it(tmp_path):
    h = make_session(tmp_path, "http://127.0.0.1:1")
    a = load_runtime(h).Agent(h)
    a.log_to_stderr = False
    a.start()
    out = a.tool_bash({"command": f"{a.job_command} start 'sleep 1.5; echo survived > kept.txt'; sleep 30",
                       "timeout_s": 1}, 1)
    assert "job 1 started" in out and "[killed after 1s timeout]" in out
    assert job(h, "wait", "1").returncode == 0
    assert (tmp_path / "work" / "kept.txt").read_text() == "survived\n"
